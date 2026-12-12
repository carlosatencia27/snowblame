"""Formatos de salida. Todos parten del mismo dict que produce `engine.build_report`."""

from __future__ import annotations

import json
from html import escape
from typing import Any, Iterator

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

Report = dict[str, Any]

_RULE_NAMES = {
    "SB001": "Gasto sin dueño",
    "SB002": "Full scan medido",
    "SB003": "Derrame a disco remoto",
    "SB004": "Filtro que dificulta el pruning",
    "SB005": "Producto cartesiano implícito",
    "SB006": "Fallos que se pagan",
    "SB007": "Query demasiado frecuente",
    "SB008": "Warehouse ocioso",
}


def to_json(report: Report) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2) + "\n"


def to_ndjson(report: Report) -> str:
    """Un objeto por línea, con `type`, para ingerir directo en un warehouse."""

    def lines() -> Iterator[dict[str, Any]]:
        yield {"type": "summary", **report["scope"], **report["totals"]}
        for kind, key in (
            ("team", "teams"),
            ("warehouse", "warehouses"),
            ("finding", "findings"),
            ("query", "queries"),
        ):
            for item in report[key]:
                yield {"type": kind, **item}

    return "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines())


def to_sarif(report: Report, source: str) -> str:
    """SARIF 2.1.0. `source` es el archivo analizado: GitHub exige una ubicación física."""
    findings = report["findings"]
    rule_ids = sorted({f["rule_id"] for f in findings})
    results = []
    for finding in findings:
        subject = finding["fingerprint"] or finding["warehouse"] or "account"
        results.append(
            {
                "ruleId": finding["rule_id"],
                "level": finding["severity"],
                "message": {
                    "text": f"[{finding['team'] or finding['warehouse']}] {finding['message']}. {finding['fix']}"
                },
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": source},
                            "region": {"startLine": 1},
                        },
                        "logicalLocations": [{"name": subject}],
                    }
                ],
                "partialFingerprints": {
                    "snowblame/v1": f"{finding['rule_id']}:{subject}:{finding['team']}"
                },
            }
        )
    document = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": report["tool"]["name"],
                        "version": report["tool"]["version"],
                        "rules": [
                            {
                                "id": r,
                                "shortDescription": {"text": _RULE_NAMES.get(r, r)},
                            }
                            for r in rule_ids
                        ],
                    }
                },
                "results": results,
            }
        ],
    }
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def _usd(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


def _slack_text(text: str, limit: int = 300) -> str:
    # Escapar <, > y & también impide menciones como <!channel> escondidas en un nombre.
    short = text if len(text) <= limit else text[: limit - 1] + "…"
    return short.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _slack(title: str, subtitle: str, sections: list[tuple[str, list[str]]]) -> str:
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": _slack_text(subtitle)}],
        },
    ]
    for heading, lines in sections:
        if lines:
            body = f"*{heading}*\n" + "\n".join(lines)
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": body}})
    return (
        json.dumps({"text": title, "blocks": blocks}, ensure_ascii=False, indent=2)
        + "\n"
    )


def _slack_findings(report: Report) -> tuple[str, list[str]]:
    shown = report["findings"][:5]
    heading = f"Hallazgos ({len(shown)} de {len(report['findings'])})"
    return heading, [
        f"• `{f['rule_id']}` *{_slack_text(f['team'] or f['warehouse'] or '-', 80)}*: {_slack_text(f['message'])}"
        for f in shown
    ]


def to_slack(report: Report) -> str:
    """Mensaje de Slack (Block Kit). Sin usuarios ni SQL: sale a un servicio externo."""
    totals, scope = report["totals"], report["scope"]
    usd = f" ({_usd(totals['usd'])})" if totals["usd"] is not None else ""
    teams = [
        f"• *{_slack_text(t['team'], 80)}*: {t['credits']:,.2f} ({t['pct']:.1f}%)"
        for t in report["teams"][:5]
    ]
    return _slack(
        f"Snowflake: {totals['credits']:,.2f} créditos{usd}, {totals['orphan_pct']:.1f}% sin dueño",
        f"{', '.join(scope['warehouses'])} · {(scope['first_seen'] or '?')[:10]} a {(scope['last_seen'] or '?')[:10]}",
        [("Créditos por equipo", teams), _slack_findings(report)],
    )


def _change(item: dict[str, Any]) -> str:
    return "nuevo" if item["change_pct"] is None else f"{item['change_pct']:+.1f}%"


def to_slack_diff(report: Report) -> str:
    totals, scope = report["totals"], report["scope"]
    grew = [t for t in report["teams"] if t["extra_credits"] > 0][:5]
    teams = [
        f"• *{_slack_text(t['team'], 80)}*: {t['extra_credits']:+,.2f} ({_change(t)})"
        for t in grew
    ]
    return _slack(
        f"Snowflake: {totals['new_per_day']:,.2f} créditos por día ({_change(totals)})",
        f"{', '.join(scope['warehouses'])} · base {(scope['base']['first_seen'] or '?')[:10]} "
        f"vs. nuevo {(scope['new']['first_seen'] or '?')[:10]}",
        [
            ("Equipos que más crecieron (créditos extra)", teams),
            _slack_findings(report),
        ],
    )


_STYLE = """
:root{--bg:#f7f8fa;--card:#fff;--ink:#17202b;--soft:#5b6876;--line:#dfe4ea;--bar:#2f6fb3;--orphan:#c2410c}
@media(prefers-color-scheme:dark){:root{--bg:#10161d;--card:#18212b;--ink:#e6ebf1;--soft:#97a5b4;--line:#2a3643;--bar:#5b9bdc;--orphan:#fb923c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
main{max-width:1040px;margin:0 auto;padding:32px 16px}h1{margin:0;font-size:26px}h2{font-size:17px;margin:32px 0 8px}
p{margin:4px 0;color:var(--soft)}.scroll{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:8px}
table{border-collapse:collapse;width:100%}th,td{padding:8px 12px;text-align:left;vertical-align:top;border-top:1px solid var(--line)}
thead th{border-top:0;color:var(--soft);font-weight:600;white-space:nowrap}.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.bar{height:8px;border-radius:4px;background:var(--bar);min-width:2px}.orphan .bar{background:var(--orphan)}.orphan td:first-child{color:var(--orphan);font-weight:600}
.big{font-size:20px;color:var(--ink)}code{font:13px/1.4 ui-monospace,Consolas,monospace;overflow-wrap:anywhere}small{color:var(--soft)}.msg{min-width:260px}
"""


def to_html(report: Report) -> str:
    """Reporte autocontenido (sin JS ni recursos externos): sirve adjunto o en un bucket."""
    totals = report["totals"]
    teams = "".join(
        f"<tr{' class=orphan' if t['team'] == 'UNKNOWN' else ''}><td>{escape(t['team'])}</td>"
        f"<td class=n>{t['credits']:,.2f}</td><td class=n>{t['pct']:.1f}%</td><td class=n>{_usd(t['usd'])}</td>"
        f"<td style='width:35%'><div class=bar style='width:{t['pct']:.1f}%'></div></td></tr>"
        for t in report["teams"]
    )
    findings = "".join(
        f"<tr><td><code>{escape(f['rule_id'])}</code><br><small>{escape(f['severity'])}</small></td>"
        f"<td>{escape(f['team'] or f['warehouse'] or '-')}</td><td class=n>{f['credits']:,.2f}</td>"
        f"<td class=msg>{escape(f['message'])}<br><small>{escape(f['fix'])}</small></td>"
        f"<td><code>{escape(f['fingerprint'] or '-')}</code></td></tr>"
        for f in report["findings"]
    )
    queries = "".join(
        f"<tr><td><code>{escape(q['fingerprint'])}</code></td><td>{escape(q['team'])}</td>"
        f"<td class=n>{q['credits']:,.2f}</td><td class=n>{q['executions']:,}</td>"
        f"<td><code>{escape(q['sql'][:300])}</code></td></tr>"
        for q in report["queries"]
    )
    scope = report["scope"]
    empty = "<tr><td colspan=5>Sin hallazgos.</td></tr>"
    return f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>snowblame</title><style>{_STYLE}</style></head><body><main>
<h1>¿Quién gasta los créditos?</h1>
<p>{escape(", ".join(scope["warehouses"]))} · {escape((scope["first_seen"] or "?")[:10])} a {escape((scope["last_seen"] or "?")[:10])} (UTC)</p>
<p class="big">{totals["credits"]:,.2f} créditos · {totals["orphan_pct"]:.1f}% sin dueño</p>
<h2>Gasto por equipo</h2><div class="scroll"><table><thead><tr><th>Equipo</th><th class=n>Créditos</th><th class=n>%</th><th class=n>USD</th><th></th></tr></thead><tbody>{teams}</tbody></table></div>
<h2>Hallazgos ({totals["findings"]})</h2><div class="scroll"><table><thead><tr><th>Regla</th><th>Equipo</th><th class=n>Créditos</th><th>Qué pasa y cómo arreglarlo</th><th>Query</th></tr></thead><tbody>{findings or empty}</tbody></table></div>
<h2>Queries más caras</h2><div class="scroll"><table><thead><tr><th>Huella</th><th>Equipo</th><th class=n>Créditos</th><th class=n>Ejecuciones</th><th>SQL (sin valores)</th></tr></thead><tbody>{queries}</tbody></table></div>
</main></body></html>
"""


def print_pretty_diff(report: Report, console: Console) -> None:
    """Resumen para humanos de la comparación."""
    totals, scope = report["totals"], report["scope"]
    console.print(
        f"[bold]{totals['base_per_day']:,.2f}[/] -> [bold]{totals['new_per_day']:,.2f}[/] créditos por día "
        f"({_change(totals)})"
    )
    if abs(scope["base"]["days"] - scope["new"]["days"]) > 0.1 * scope["base"]["days"]:
        console.print(
            f"[yellow]Los periodos duran distinto ({scope['base']['days']} y {scope['new']['days']} días); "
            "se compara el promedio diario[/]"
        )
    table = Table(title="Cambio por equipo", title_justify="left")
    table.add_column("Equipo")
    for header in ("Antes/día", "Ahora/día", "Cambio", "Créditos extra", "USD extra"):
        table.add_column(header, justify="right")
    for team in report["teams"]:
        table.add_row(
            rich_escape(team["team"]),
            f"{team['base_per_day']:,.2f}",
            f"{team['new_per_day']:,.2f}",
            _change(team),
            f"{team['extra_credits']:+,.2f}",
            _usd(team["extra_usd"]),
        )
    console.print(table)
    _print_findings(report, console)


def print_pretty(report: Report, console: Console) -> None:
    """Resumen para humanos."""
    totals = report["totals"]
    console.print(
        f"[bold]{totals['credits']:,.2f}[/] créditos · "
        f"[bold]{totals['orphan_pct']:.1f}%[/] sin dueño · {totals['queries']} queries distintas"
    )
    if totals["credits_estimated"]:
        console.print(
            f"[yellow]{totals['credits_estimated']:,.2f} créditos son estimados, no atribuidos[/]"
        )

    table = Table(title="Gasto por equipo", title_justify="left")
    table.add_column("Equipo")
    for header in ("Créditos", "%", "USD", "Queries"):
        table.add_column(header, justify="right")
    for team in report["teams"]:
        table.add_row(
            rich_escape(team["team"]),
            f"{team['credits']:,.2f}",
            f"{team['pct']:.1f}",
            _usd(team["usd"]),
            str(team["queries"]),
            style="bold red" if team["team"] == "UNKNOWN" else None,
        )
    console.print(table)
    _print_findings(report, console)


def _print_findings(report: Report, console: Console) -> None:
    if not report["findings"]:
        console.print("[green]Sin hallazgos.[/]")
        return
    table = Table(
        title=f"Hallazgos ({len(report['findings'])})",
        title_justify="left",
        show_lines=True,
    )
    table.add_column("Regla", no_wrap=True)
    table.add_column("Equipo")
    table.add_column("Créditos", justify="right")
    table.add_column("Qué pasa y cómo arreglarlo")
    colors = {"error": "red", "warning": "yellow", "note": "cyan"}
    for finding in report["findings"][:20]:
        subject = finding["team"] or finding["warehouse"] or "-"
        query = (
            f"\n[dim]query {finding['fingerprint']}[/]"
            if finding["fingerprint"]
            else ""
        )
        table.add_row(
            f"[{colors[finding['severity']]}]{finding['rule_id']}[/]",
            rich_escape(subject),
            f"{finding['credits']:,.2f}",
            f"{rich_escape(finding['message'])}\n[dim]{rich_escape(finding['fix'])}[/]{query}",
        )
    console.print(table)
    if len(report["findings"]) > 20:
        console.print(f"... y {len(report['findings']) - 20} más (usa --format json)")
