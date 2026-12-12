"""Comparación entre dos periodos: qué equipo o consulta creció, y por qué."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from snowblame import __version__
from snowblame.config import Config
from snowblame.engine import Analysis
from snowblame.rules import sort_findings
from snowblame.models import Finding

_CAUSES = {
    "new": "no existía en el periodo base",
    "more_runs": "corre más veces",
    "costlier_runs": "cada corrida cuesta más",
    "both": "corre más veces y cada corrida cuesta más",
}


@dataclass
class _Usage:
    credits: float = 0.0
    executions: float = 0.0
    teams: defaultdict[str, float] = field(default_factory=lambda: defaultdict(float))
    sql: str = ""


def _by_team(analysis: Analysis) -> dict[str, _Usage]:
    result: dict[str, _Usage] = {}
    for group in analysis.groups:
        usage = result.setdefault(group.team, _Usage())
        usage.credits += group.credits
        usage.executions += group.executions
    return result


def _by_query(analysis: Analysis) -> dict[str, _Usage]:
    result: dict[str, _Usage] = {}
    for group in analysis.groups:
        usage = result.setdefault(group.fingerprint, _Usage(sql=group.sql))
        usage.credits += group.credits
        usage.executions += group.executions
        usage.teams[group.team] += group.credits
    return result


def _cause(base: _Usage, new: _Usage, base_days: float, new_days: float) -> str | None:
    """Reparte el crecimiento entre 'más corridas' y 'corridas más caras' (en escala logarítmica)."""
    if not base.credits:
        return "new" if new.credits else None
    growth = (new.credits / new_days) / (base.credits / base_days)
    if growth <= 1:
        return None
    runs = (new.executions / new_days) / (base.executions / base_days)
    share = math.log(runs) / math.log(growth)
    return (
        "more_runs" if share >= 0.75 else "costlier_runs" if share <= 0.25 else "both"
    )


def _pct(base: float, new: float) -> float | None:
    """None cuando el base es cero: un porcentaje infinito no informa nada."""
    return round(100 * (new - base) / base, 1) if base else None


def compare(
    base: Analysis,
    new: Analysis,
    config: Config,
    *,
    max_increase_pct: float = 20.0,
    base_days: float | None = None,
    new_days: float | None = None,
    top: int = 20,
) -> tuple[dict[str, Any], list[Finding]]:
    """Compara créditos POR DÍA, así dos periodos de distinta duración son comparables."""
    days_base = base_days or base.window_days or 1.0
    days_new = new_days or new.window_days or 1.0
    price = config.credit_price_usd
    minimum = config.thresholds.min_credits
    findings: list[Finding] = []

    def change(before: _Usage, after: _Usage) -> dict[str, Any]:
        rate_base, rate_new = before.credits / days_base, after.credits / days_new
        extra = (rate_new - rate_base) * days_new
        return {
            "base_per_day": round(rate_base, 4),
            "new_per_day": round(rate_new, 4),
            "change_pct": _pct(rate_base, rate_new),
            "extra_credits": round(extra, 4),
            "extra_usd": round(extra * price, 2) if price else None,
        }

    def alarming(item: dict[str, Any]) -> bool:
        grew = item["change_pct"] is None or item["change_pct"] >= max_increase_pct
        return grew and item["extra_credits"] >= minimum

    def describe(item: dict[str, Any]) -> str:
        size = "nuevo" if item["change_pct"] is None else f"{item['change_pct']:+.1f}%"
        return f"{item['extra_credits']:+,.2f} créditos frente al periodo base ({size})"

    teams = []
    team_base, team_new = _by_team(base), _by_team(new)
    for name in sorted({*team_base, *team_new}):
        item = {
            "team": name,
            **change(team_base.get(name, _Usage()), team_new.get(name, _Usage())),
        }
        teams.append(item)
        if alarming(item):
            findings.append(
                Finding(
                    "SB101",
                    "error",
                    f"Gasta {describe(item)}",
                    "Mira las consultas SB102/SB103 de este equipo.",
                    item["extra_credits"],
                    team=name,
                )
            )

    queries = []
    query_base, query_new = _by_query(base), _by_query(new)
    for key in sorted({*query_base, *query_new}):
        before, after = query_base.get(key, _Usage()), query_new.get(key, _Usage())
        owners = after.teams or before.teams
        team = min(owners.items(), key=lambda pair: (-pair[1], pair[0]))[0]
        cause = _cause(before, after, days_base, days_new)
        item = {
            "fingerprint": key,
            "team": team,
            **change(before, after),
            "cause": cause,
            "sql": (after.sql or before.sql)[:2000],
        }
        queries.append(item)
        if alarming(item) and cause:
            is_new = cause == "new"
            findings.append(
                Finding(
                    "SB103" if is_new else "SB102",
                    "note" if is_new else "warning",
                    f"{describe(item)}: {_CAUSES[cause]}",
                    "Confirma que sea esperada y que tenga dueño."
                    if is_new
                    else "Revisa frecuencia de ejecución, volumen de datos y últimos cambios.",
                    item["extra_credits"],
                    team=team,
                    fingerprint=key,
                )
            )

    teams.sort(key=lambda t: (-t["extra_credits"], t["team"]))
    queries.sort(key=lambda q: (-abs(q["extra_credits"]), q["fingerprint"]))
    findings = sort_findings(findings)
    total = change(_Usage(base.credits), _Usage(new.credits))

    def window(analysis: Analysis, days: float) -> dict[str, Any]:
        return {
            "first_seen": analysis.window[0],
            "last_seen": analysis.window[1],
            "days": round(days, 2),
        }

    report = {
        "schema_version": "1",
        "kind": "diff",
        "tool": {"name": "snowblame", "version": __version__},
        "scope": {
            "warehouses": new.scope,
            "base": window(base, days_base),
            "new": window(new, days_new),
        },
        "totals": {
            "base_credits": round(base.credits, 4),
            "new_credits": round(new.credits, 4),
            **total,
            "findings": len(findings),
        },
        "teams": teams,
        "findings": [
            {
                "rule_id": f.rule_id,
                "severity": f.severity,
                "message": f.message,
                "fix": f.fix,
                "credits": round(f.credits, 4),
                "usd": round(f.credits * price, 2) if price else None,
                "team": f.team or None,
                "fingerprint": f.fingerprint or None,
                "warehouse": None,
            }
            for f in findings
        ],
        "queries": queries[:top],
    }
    return report, findings
