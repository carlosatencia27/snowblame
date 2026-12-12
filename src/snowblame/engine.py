"""Orquesta el análisis: filas -> grupos -> dueños -> hallazgos -> reporte determinista."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Iterable

from snowblame import __version__
from snowblame.config import Config
from snowblame.errors import SnowblameError
from snowblame.models import (
    UNKNOWN,
    Finding,
    Group,
    QueryRow,
    Suggestion,
    WarehouseUsage,
    mask_user,
)
from snowblame.owners import OwnerResolver, suggest_owners, suggestion_for
from snowblame.rules import SEVERITIES, RuleContext, load_rules, run_rules
from snowblame.sqltext import fingerprint, normalize, redact

_MS_PER_HOUR = 3_600_000
_MAX_LINEAGE = 500  # parsear es lo caro: el linaje solo mira las queries más costosas


@dataclass
class Analysis:
    groups: list[Group]
    warehouses: list[WarehouseUsage]
    findings: list[Finding]
    suggestions: dict[tuple[str, str], Suggestion]
    scope: list[str]
    window: tuple[str | None, str | None]
    window_days: float | None = None  # None: el export no trae fechas
    stats: dict[str, int] = field(default_factory=dict)

    @property
    def credits(self) -> float:
        return sum(g.credits for g in self.groups)

    @property
    def orphan_credits(self) -> float:
        return sum(g.credits for g in self.groups if g.team == UNKNOWN)

    @property
    def orphan_pct(self) -> float:
        return 100 * self.orphan_credits / self.credits if self.credits else 0.0


def row_cost(row: QueryRow, config: Config) -> tuple[float, bool] | None:
    """(créditos, es_estimado). None si no hay forma de saberlo: no se inventa un número."""
    if row.credits is not None:
        return row.credits, False
    rate = config.rate(row.warehouse_size) if row.warehouse_size else None
    if rate is None:
        return None
    return row.execution_time / _MS_PER_HOUR * rate, True


def analyze(
    rows: Iterable[QueryRow], config: Config, metering: dict[str, float] | None = None
) -> Analysis:
    """Punto de entrada importable (ver README: uso desde Airflow/Dagster)."""
    if not config.warehouses:
        raise SnowblameError(
            "Falta el alcance: no dijiste qué warehouses analizar",
            "Usa --warehouse NOMBRE (acepta globs como 'ETL_*') o `warehouses = [...]` en snowblame.toml.",
        )
    patterns = [pattern.upper() for pattern in config.warehouses]
    in_scope: dict[str, bool] = {}
    resolver = OwnerResolver(config)
    groups: dict[tuple[str, str], Group] = {}
    usage: dict[str, WarehouseUsage] = {}
    text_cache: dict[str, tuple[str, str]] = {}
    stats = {"rows_out_of_scope": 0, "rows_without_cost": 0}
    first = last = None

    for row in rows:
        warehouse = row.warehouse_name.upper()
        if warehouse not in in_scope:
            in_scope[warehouse] = any(
                fnmatchcase(warehouse, pattern) for pattern in patterns
            )
        if not in_scope[warehouse]:
            stats["rows_out_of_scope"] += 1
            continue

        cost = row_cost(row, config)
        if cost is None:
            stats["rows_without_cost"] += 1
        credits, estimated = cost or (0.0, False)

        if row.query_text not in text_cache:
            normalized = normalize(row.query_text)
            text_cache[row.query_text] = (fingerprint(normalized), normalized)
        key, text = text_cache[row.query_text]
        team, source = resolver.resolve(row)

        group = groups.get((key, team))
        if group is None:
            group = groups[key, team] = Group(key, team, text, redact(row.query_text))
        group.query_hash = min(
            (h for h in (group.query_hash, row.query_hash) if h), default=""
        )
        group.executions += row.executions
        group.failures += row.failed
        group.credits += credits
        if row.failed_credits is not None:
            group.failed_credits += row.failed_credits
        else:
            group.failed_credits += credits * row.failed / row.executions
        group.spill_bytes += row.bytes_spilled_to_remote_storage
        group.partitions_scanned += row.partitions_scanned
        group.partitions_total += row.partitions_total
        group.sources[source] += int(row.executions)
        group.warehouses[warehouse] += credits
        group.identities[row.user_name, row.role_name] += credits

        wh = usage.setdefault(warehouse, WarehouseUsage(warehouse))
        wh.credits += credits
        if estimated:
            group.credits_estimated += credits
            wh.credits_estimated += credits
        if row.first_seen and (first is None or row.first_seen < first):
            first = row.first_seen
        if row.last_seen and (last is None or row.last_seen > last):
            last = row.last_seen

    if not groups:
        seen = ", ".join(sorted(in_scope)[:10]) or "ninguno"
        raise SnowblameError(
            f"Ninguna query coincide con los warehouses {config.warehouses}",
            f"Warehouses en el archivo: {seen}",
        )

    for name, credits in (metering or {}).items():
        if any(fnmatchcase(name, pattern) for pattern in patterns):
            usage.setdefault(name, WarehouseUsage(name)).metered = credits

    ordered = sorted(groups.values(), key=lambda g: (-g.credits, g.fingerprint, g.team))
    warehouses = sorted(usage.values(), key=lambda w: w.name)
    # Días calendario (UTC): los exports de `sql` y `pull` siempre son de días completos.
    window_days = (
        float((last.date() - first.date()).days + 1) if first and last else 1.0
    )

    ctx = RuleContext(ordered, warehouses, window_days, config)
    lineage = {g.fingerprint for g in ordered[:_MAX_LINEAGE]}
    ctx.suggestions = suggest_owners(
        ordered, lambda g: ctx.tables(g) if g.fingerprint in lineage else frozenset()
    )
    findings = run_rules(load_rules(config), ctx)
    stats["parse_failures"] = len(ctx.parse_failures)

    return Analysis(
        groups=ordered,
        warehouses=warehouses,
        findings=findings,
        suggestions=ctx.suggestions,
        scope=sorted(config.warehouses),
        window=(
            first.isoformat() if first else None,
            last.isoformat() if last else None,
        ),
        window_days=window_days if first and last else None,
        stats=stats,
    )


def _by_credits(counter: dict) -> list:
    return [
        key for key, _ in sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    ]


def build_report(
    analysis: Analysis, config: Config, *, top: int = 50, show_users: bool = False
) -> dict[str, Any]:
    """Reporte serializable. Sin reloj ni azar: mismas entradas => mismos bytes."""
    price = config.credit_price_usd
    total = analysis.credits

    def money(credits: float) -> float | None:
        return round(credits * price, 2) if price else None

    def user(name: str) -> str:
        return name if show_users else mask_user(name)

    teams: dict[str, dict[str, Any]] = {}
    for group in analysis.groups:
        team = teams.setdefault(
            group.team,
            {"credits": 0.0, "executions": 0.0, "queries": 0, "sources": Counter()},
        )
        team["credits"] += group.credits
        team["executions"] += group.executions
        team["queries"] += 1
        team["sources"] += group.sources

    queries = []
    for group in analysis.groups[:top]:
        hint = suggestion_for(group, analysis.suggestions)
        identities = _by_credits(group.identities)
        queries.append(
            {
                "fingerprint": group.fingerprint,
                "query_parameterized_hash": group.query_hash or None,
                "team": group.team,
                "attributed_by": sorted(group.sources),
                "suggested_owner": {
                    "team": hint.team,
                    "score": hint.score,
                    "confidence": hint.confidence,
                    "evidence": list(hint.evidence),
                }
                if hint
                else None,
                "credits": round(group.credits, 4),
                "credits_estimated": round(group.credits_estimated, 4),
                "usd": money(group.credits),
                "executions": int(group.executions),
                "failures": int(group.failures),
                "scan_ratio": round(group.scan_ratio, 4)
                if group.partitions_total
                else None,
                "remote_spill_bytes": int(group.spill_bytes),
                "warehouses": _by_credits(group.warehouses),
                "users": list(dict.fromkeys(user(u) for u, _ in identities)),
                "roles": list(dict.fromkeys(r for _, r in identities if r)),
                "sql": group.sql[:2000],
            }
        )

    return {
        "schema_version": "1",
        "tool": {"name": "snowblame", "version": __version__},
        "scope": {
            "warehouses": analysis.scope,
            "first_seen": analysis.window[0],
            "last_seen": analysis.window[1],
        },
        "totals": {
            "credits": round(total, 4),
            "credits_estimated": round(
                sum(g.credits_estimated for g in analysis.groups), 4
            ),
            "orphan_credits": round(analysis.orphan_credits, 4),
            "orphan_pct": round(analysis.orphan_pct, 2),
            "usd": money(total),
            "executions": int(sum(g.executions for g in analysis.groups)),
            "queries": len(analysis.groups),
            "findings": len(analysis.findings),
            **dict(sorted(analysis.stats.items())),
        },
        "teams": [
            {
                "team": name,
                "credits": round(data["credits"], 4),
                "pct": round(100 * data["credits"] / total, 2) if total else 0.0,
                "usd": money(data["credits"]),
                "executions": int(data["executions"]),
                "queries": data["queries"],
                "attributed_by": dict(sorted(data["sources"].items())),
            }
            for name, data in sorted(
                teams.items(), key=lambda item: (-item[1]["credits"], item[0])
            )
        ],
        "warehouses": [
            {
                "warehouse": w.name,
                "credits": round(w.credits, 4),
                "credits_estimated": round(w.credits_estimated, 4),
                "metered_credits": round(w.metered, 4)
                if w.metered is not None
                else None,
            }
            for w in analysis.warehouses
        ],
        "findings": [
            {
                "rule_id": f.rule_id,
                "severity": f.severity,
                "message": f.message,
                "fix": f.fix,
                "credits": round(f.credits, 4),
                "usd": money(f.credits),
                "team": f.team or None,
                "fingerprint": f.fingerprint or None,
                "warehouse": f.warehouse or None,
            }
            for f in analysis.findings
        ],
        "queries": queries,
    }


def should_fail(
    analysis: Analysis, fail_on: list[str], max_orphan_pct: float | None = None
) -> bool:
    """¿Hay algo que deba devolver exit code 2?

    `fail_on` mezcla severidades mínimas ("warning" incluye "error") e IDs de regla ("SB002").
    """
    if max_orphan_pct is not None and analysis.orphan_pct > max_orphan_pct:
        return True
    return findings_fail(analysis.findings, fail_on)


def findings_fail(findings: list[Finding], fail_on: list[str]) -> bool:
    wanted = {item.strip().upper() for item in fail_on}
    levels = [level for level, name in enumerate(SEVERITIES) if name.upper() in wanted]
    minimum = min(levels, default=len(SEVERITIES))
    return any(
        SEVERITIES.index(f.severity) >= minimum or f.rule_id.upper() in wanted
        for f in findings
    )


def suggest_rules_toml(analysis: Analysis) -> str:
    """Reglas [[teams]] listas para revisar y pegar. Usa nombres reales: las reglas los necesitan."""
    spend: defaultdict[tuple[str, str], float] = defaultdict(float)
    for group in analysis.groups:
        if group.team == UNKNOWN:
            for identity, credits in group.identities.items():
                spend[identity] += credits

    lines = [
        "# Generado por `snowblame suggest-rules`. Son PISTAS: confirma cada una con el equipo.",
        "# Contiene nombres de usuario reales; no lo publiques fuera de tu organización.",
        "",
    ]
    for user, role in _by_credits(spend):
        hint = analysis.suggestions.get((user, role))
        body = ", ".join(
            f"{k} = {_toml_glob(v)}" for k, v in (("user", user), ("role", role)) if v
        )
        lines.append(f"# {spend[user, role]:.2f} créditos sin dueño")
        if hint and hint.confidence != "low":
            lines.append(
                f"# puntaje {hint.score:.2f} ({hint.confidence}); pistas: {', '.join(hint.evidence)}"
            )
            lines += [
                "[[teams]]",
                f"team = {_toml_string(hint.team)}",
                f"match = {{ {body} }}",
                "",
            ]
        else:
            weak = f" (pista débil: {hint.team})" if hint else ""
            lines.append(
                f"# Sin pistas suficientes{weak}. Completa el equipo y descomenta:"
            )
            lines += ["# [[teams]]", '# team = "TODO"', f"# match = {{ {body} }}", ""]
    return "\n".join(lines)


def _toml_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


def _toml_glob(value: str) -> str:
    # Un nombre real con *, ? o [ debe comparar literal, no como glob.
    return _toml_string("".join(f"[{c}]" if c in "[*?" else c for c in value))
