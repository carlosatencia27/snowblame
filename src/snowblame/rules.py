"""Reglas de hallazgos. Cada una exige evidencia de ejecución, no solo 'olor' en el SQL.

Extensión: publica un paquete con el entry point `snowblame.rules` apuntando a una instancia con
los atributos `id`, `severity` y el método `check(ctx)`. Ver README.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import ClassVar, Iterator, Protocol, cast

import sqlglot
from sqlglot import exp

from snowblame.config import Config
from snowblame.errors import SnowblameError
from snowblame.models import UNKNOWN, Finding, Group, Suggestion, WarehouseUsage
from snowblame.owners import suggestion_for

SEVERITIES = ("note", "warning", "error")


@dataclass
class RuleContext:
    """Todo lo que una regla puede mirar."""

    groups: list[Group]
    warehouses: list[WarehouseUsage]
    window_days: float
    config: Config
    suggestions: dict[tuple[str, str], Suggestion] = field(default_factory=dict)
    parse_failures: set[str] = field(default_factory=set)
    _trees: dict[str, exp.Expression | None] = field(default_factory=dict)

    @property
    def costly(self) -> list[Group]:
        return [
            g for g in self.groups if g.credits >= self.config.thresholds.min_credits
        ]

    def tree(self, group: Group) -> exp.Expression | None:
        """AST de la query, o None si sqlglot no la entiende (queda contada en parse_failures)."""
        if group.fingerprint not in self._trees:
            try:
                tree = cast(
                    exp.Expression,
                    sqlglot.parse_one(group.lint_sql, dialect="snowflake"),
                )
            except (
                Exception
            ):  # sqlglot lanza varios tipos y su mensaje contiene SQL: no loguearlo
                tree = None
            if tree is None or isinstance(tree, exp.Command):
                tree = None
                self.parse_failures.add(group.fingerprint)
            self._trees[group.fingerprint] = tree
        return self._trees[group.fingerprint]

    def tables(self, group: Group) -> frozenset[str]:
        """Tablas que toca la query (sin CTEs)."""
        tree = self.tree(group)
        if tree is None:
            return frozenset()
        ctes = {cte.alias_or_name.upper() for cte in tree.find_all(exp.CTE)}
        return frozenset(
            ".".join(part.name for part in table.parts).upper()
            for table in tree.find_all(exp.Table)
            if isinstance(table.this, exp.Identifier)
            and (table.db or table.name.upper() not in ctes)
        )


class Rule(Protocol):
    id: str
    severity: str

    def check(self, ctx: RuleContext) -> Iterator[Finding]: ...


def _finding(
    rule: Rule, group: Group, message: str, fix: str, credits: float | None = None
) -> Finding:
    return Finding(
        rule_id=rule.id,
        severity=rule.severity,
        message=message,
        fix=fix,
        credits=group.credits if credits is None else credits,
        team=group.team,
        fingerprint=group.fingerprint,
    )


class OrphanSpend:
    """Gasto sin equipo responsable."""

    id, severity = "SB001", "error"

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        for group in ctx.costly:
            if group.team != UNKNOWN:
                continue
            fix = "Agrega QUERY_TAG con el equipo, o una regla [[teams]] (ver `snowblame suggest-rules`)."
            hint = suggestion_for(group, ctx.suggestions)
            if hint:
                clues = ", ".join(hint.evidence) or "parciales"
                fix = (
                    f"Dueño probable: '{hint.team}' (confianza {hint.confidence}; pistas: {clues}). "
                    f"Confírmalo con el equipo. {fix}"
                )
            yield _finding(
                self, group, f"{group.credits:.2f} créditos sin equipo responsable", fix
            )


class PoorPruning:
    """Full scans medidos (no supuestos)."""

    id, severity = "SB002", "warning"

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        limits = ctx.config.thresholds
        for group in ctx.costly:
            big = group.partitions_per_run >= limits.pruning_min_partitions
            if big and group.scan_ratio >= limits.pruning_ratio:
                yield _finding(
                    self,
                    group,
                    f"Full scan: lee {group.scan_ratio:.0%} de ~{group.partitions_per_run:,.0f} "
                    "particiones por ejecución",
                    "Filtra por la columna de clustering/fecha, o evalúa un clustering key en la tabla.",
                )


class RemoteSpill:
    """Falta de memoria: Snowflake escribe a disco remoto, lento y caro."""

    id, severity = "SB003", "warning"

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        for group in ctx.costly:
            gib = group.spill_bytes / 2**30
            if gib >= ctx.config.thresholds.spill_gib:
                yield _finding(
                    self,
                    group,
                    f"Derrama {gib:,.1f} GiB a disco remoto (no le alcanza la memoria)",
                    "Reduce columnas/joins antes de ordenar o agregar, parte el trabajo, o usa un warehouse mayor.",
                )


class NonSargablePredicate:
    """Función sobre columna en el WHERE, reportada solo si el pruning medido es realmente malo."""

    id, severity = "SB004", "warning"
    # DATE_TRUNC y los CAST a fecha quedan fuera a propósito: Snowflake sí puede podar con ellos.
    _functions: ClassVar[frozenset[str]] = frozenset(
        {
            "Upper",
            "Lower",
            "Trim",
            "Substring",
            "Concat",
            "ToChar",
            "Coalesce",
            "Replace",
            "RegexpReplace",
        }
    )
    _min_ratio, _min_partitions = 0.5, 100

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        for group in ctx.costly:
            if (
                group.scan_ratio < self._min_ratio
                or group.partitions_per_run < self._min_partitions
            ):
                continue
            tree = ctx.tree(group)
            culprits = sorted(self._culprits(tree)) if tree is not None else []
            if culprits:
                yield _finding(
                    self,
                    group,
                    f"Filtro que dificulta el pruning ({', '.join(culprits)}); "
                    f"lee {group.scan_ratio:.0%} de las particiones",
                    "Compara la columna sin envolverla, o guarda el valor ya transformado en la tabla.",
                )

    def _culprits(self, tree: exp.Expression) -> set[str]:
        found: set[str] = set()
        comparisons = (
            exp.EQ,
            exp.GT,
            exp.GTE,
            exp.LT,
            exp.LTE,
            exp.In,
            exp.Like,
            exp.ILike,
        )
        for where in tree.find_all(exp.Where):
            for node in where.find_all(*comparisons):
                right = node.args.get("expression")
                for side in (node.this, right):
                    if (
                        side is not None
                        and type(side).__name__ in self._functions
                        and side.find(exp.Column)
                    ):
                        found.add(type(side).__name__.upper())
                wildcard = isinstance(right, exp.Literal) and right.name.startswith("%")
                if isinstance(node, (exp.Like, exp.ILike)) and wildcard:
                    found.add("LIKE '%...'")
        return found


class ImplicitCartesian:
    """`FROM a, b` sin condición que las una. Un CROSS JOIN explícito se respeta."""

    id, severity = "SB005", "warning"

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        for group in ctx.costly:
            tree = ctx.tree(group)
            tables = sorted(self._unjoined(tree)) if tree is not None else []
            if tables:
                yield _finding(
                    self,
                    group,
                    f"Posible producto cartesiano: {', '.join(tables)} no tiene condición de join",
                    "Agrega JOIN ... ON, o escribe CROSS JOIN si es intencional.",
                )

    @staticmethod
    def _unjoined(tree: exp.Expression) -> set[str]:
        ctes = {cte.alias_or_name.upper() for cte in tree.find_all(exp.CTE)}
        found: set[str] = set()
        for select in tree.find_all(exp.Select):
            where = select.args.get("where")
            columns = list(where.find_all(exp.Column)) if where else []
            if any(not column.table for column in columns):
                continue  # columnas sin alias: no se puede saber, mejor callar
            linked = {column.table.upper() for column in columns}
            for join in select.args.get("joins") or []:
                table = join.this
                is_plain = isinstance(table, exp.Table) and isinstance(
                    table.this, exp.Identifier
                )
                has_condition = any(
                    join.args.get(k) for k in ("on", "using", "kind", "method", "side")
                )
                if not is_plain or has_condition or table.name.upper() in ctes:
                    continue
                # Se considera unida si el WHERE la menciona junto con al menos otra tabla.
                if not (table.alias_or_name.upper() in linked and len(linked) > 1):
                    found.add(table.name.lower())
        return found


class PaidFailures:
    """Queries que fallan repetidamente y aun así se cobran."""

    id, severity = "SB006", "warning"

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        limits = ctx.config.thresholds
        for group in ctx.groups:
            if (
                group.failed_credits < limits.min_credits
                or group.failures < limits.failure_min
            ):
                continue
            ratio = group.failures / group.executions
            if ratio >= limits.failure_ratio:
                yield _finding(
                    self,
                    group,
                    f"{group.failures:,.0f} de {group.executions:,.0f} ejecuciones fallan ({ratio:.0%}) "
                    f"y cuestan {group.failed_credits:.2f} créditos",
                    "Corrige la causa y limita los reintentos del orquestador.",
                    credits=group.failed_credits,
                )


class ChattyQuery:
    """Queries que se repiten demasiado (dashboards con refresco agresivo)."""

    id, severity = "SB007", "note"

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        for group in ctx.costly:
            per_day = group.executions / ctx.window_days
            if per_day >= ctx.config.thresholds.chatty_per_day:
                yield _finding(
                    self,
                    group,
                    f"Se ejecuta ~{per_day:,.0f} veces por día",
                    "Baja la frecuencia de refresco, o materializa el resultado (dynamic table / extract del BI).",
                )


class IdleWarehouse:
    """Solo con metering y costo 100% atribuido: con estimaciones, la resta no significa nada."""

    id, severity = "SB008", "warning"

    def check(self, ctx: RuleContext) -> Iterator[Finding]:
        limits = ctx.config.thresholds
        for usage in ctx.warehouses:
            if not usage.metered or usage.credits_estimated:
                continue
            idle = usage.metered - usage.credits
            if (
                idle >= limits.min_credits
                and 100 * idle / usage.metered >= limits.idle_pct
            ):
                yield Finding(
                    rule_id=self.id,
                    severity=self.severity,
                    message=f"{usage.name}: {idle:.2f} de {usage.metered:.2f} créditos facturados "
                    "no corresponden a las queries analizadas (idle, o queries fuera del export)",
                    fix="Baja AUTO_SUSPEND (p. ej. 60 s) o consolida cargas en menos warehouses.",
                    credits=idle,
                    warehouse=usage.name,
                )


BUILTIN: list[Rule] = [
    OrphanSpend(),
    PoorPruning(),
    RemoteSpill(),
    NonSargablePredicate(),
    ImplicitCartesian(),
    PaidFailures(),
    ChattyQuery(),
    IdleWarehouse(),
]


def load_rules(config: Config) -> list[Rule]:
    """Reglas incluidas + plugins instalados, menos las deshabilitadas."""
    rules = list(BUILTIN)
    for entry in sorted(entry_points(group="snowblame.rules"), key=lambda e: e.name):
        try:
            rules.append(entry.load())
        except Exception as exc:
            raise SnowblameError(
                f"No se pudo cargar el plugin '{entry.name}': {type(exc).__name__}",
                "Reinstálalo o desinstálalo.",
            ) from exc
    disabled = {rule_id.upper() for rule_id in config.disabled_rules}
    return [rule for rule in rules if rule.id.upper() not in disabled]


def run_rules(rules: list[Rule], ctx: RuleContext) -> list[Finding]:
    findings: list[Finding] = []
    for rule in rules:
        try:
            findings.extend(rule.check(ctx))
        except Exception as exc:
            raise SnowblameError(
                f"La regla {rule.id} falló: {type(exc).__name__}",
                f"Desactívala con disabled_rules = ['{rule.id}'].",
            ) from exc
    return sort_findings(findings)


def sort_findings(findings: list[Finding]) -> list[Finding]:
    """Primero lo más grave y lo más caro. El orden es total: no depende de la entrada."""
    return sorted(
        findings,
        key=lambda f: (
            -SEVERITIES.index(f.severity),
            -f.credits,
            f.rule_id,
            f.fingerprint,
            f.team,
            f.warehouse,
        ),
    )
