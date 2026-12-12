"""Interfaz de línea de comandos. Exit codes: 0 ok · 1 error · 2 hallazgos."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console

from snowblame import __version__, demo, log, render
from snowblame import snowflake_source as sf
from snowblame.config import Config, load_config, size_key
from snowblame.compare import compare
from snowblame.engine import (
    Analysis,
    analyze,
    build_report,
    findings_fail,
    should_fail,
    suggest_rules_toml,
)
from snowblame.errors import SnowblameError
from snowblame.rules import SEVERITIES
from snowblame.readers import QueryReader, read_metering

EXIT_OK, EXIT_ERROR, EXIT_FINDINGS = 0, 1, 2
# Typer ya usa 2 para errores de uso; los hallazgos viajan con otro código hasta `main`.
_FINDINGS_INTERNAL = 102

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="git blame para tu factura de Snowflake: qué equipo gasta cada crédito, y qué arreglar.",
)


class Format(str, Enum):
    json = "json"
    ndjson = "ndjson"
    sarif = "sarif"
    html = "html"
    slack = "slack"


class DiffFormat(str, Enum):
    json = "json"
    slack = "slack"


class Kind(str, Enum):
    queries = "queries"
    metering = "metering"


class LogLevel(str, Enum):
    debug = "debug"
    info = "info"
    warning = "warning"
    error = "error"


Inputs = Annotated[
    list[Path],
    typer.Argument(
        help="Exports (.csv/.tsv/.ndjson/.json/.parquet, .gz) o la carpeta de `pull`."
    ),
]
Metering = Annotated[
    Optional[Path],
    typer.Option(
        help="Export de WAREHOUSE_METERING_HISTORY (detecta warehouses ociosos)."
    ),
]
ScanWarehouses = Annotated[
    Optional[list[str]],
    typer.Option(
        "--warehouse",
        "-w",
        envvar="SNOWBLAME_WAREHOUSES",
        help="Alcance. Repetible; acepta globs.",
    ),
]
ConfigPath = Annotated[
    Optional[Path],
    typer.Option(
        "--config", "-c", envvar="SNOWBLAME_CONFIG", help="Por defecto ./snowblame.toml"
    ),
]
OutputFormat = Annotated[
    Format, typer.Option("--format", "-f", envvar="SNOWBLAME_FORMAT")
]
Out = Annotated[
    Optional[Path],
    typer.Option("--out", "-o", help="Archivo de salida (por defecto stdout)."),
]
Pretty = Annotated[
    bool, typer.Option("--pretty", help="Resumen legible en la terminal.")
]
FailOn = Annotated[
    Optional[str],
    typer.Option(
        envvar="SNOWBLAME_FAIL_ON",
        help="Qué devuelve exit 2: none | note | warning | error | SB001,SB002... (por defecto: error)",
    ),
]
MaxOrphanPct = Annotated[
    Optional[float],
    typer.Option(min=0, max=100, help="Exit 2 si el gasto sin dueño supera este %."),
]
CreditPrice = Annotated[
    Optional[float],
    typer.Option(
        envvar="SNOWBLAME_CREDIT_PRICE",
        help="USD por crédito. Sin esto no se muestra USD.",
    ),
]
Top = Annotated[int, typer.Option(min=1, help="Cuántas queries incluir en el reporte.")]
ShowUsers = Annotated[
    bool, typer.Option(help="Muestra correos reales en vez de un alias.")
]
TargetWarehouses = Annotated[
    list[str],
    typer.Option(
        "--warehouse", "-w", help="Warehouse a ANALIZAR. Repetible, nombre exacto."
    ),
]
StartDate = Annotated[
    datetime, typer.Option(formats=["%Y-%m-%d"], help="Desde (UTC, incluido).")
]
EndDate = Annotated[
    datetime, typer.Option(formats=["%Y-%m-%d"], help="Hasta (UTC, NO incluido).")
]
MaxRows = Annotated[int, typer.Option(min=1, help="Tope de filas agregadas.")]


def _version(value: bool) -> None:
    if value:
        sys.stdout.write(f"snowblame {__version__}\n")
        raise typer.Exit()


@app.callback()
def _root(
    log_level: Annotated[
        LogLevel, typer.Option(envvar="SNOWBLAME_LOG_LEVEL")
    ] = LogLevel.warning,
    audit_log: Annotated[
        Optional[Path],
        typer.Option(
            envvar="SNOWBLAME_AUDIT_LOG", help="Agrega el rastro de auditoría aquí."
        ),
    ] = None,
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True)
    ] = False,
) -> None:
    log.setup(log_level.value, audit_log)


@app.command()
def scan(
    inputs: Inputs,
    warehouse: ScanWarehouses = None,
    metering: Metering = None,
    config: ConfigPath = None,
    format: OutputFormat = Format.json,
    out: Out = None,
    pretty: Pretty = False,
    fail_on: FailOn = None,
    max_orphan_pct: MaxOrphanPct = None,
    credit_price: CreditPrice = None,
    top: Top = 50,
    show_users: ShowUsers = False,
) -> None:
    """Analiza un export. 100% offline: no se conecta a nada."""
    settings = _settings(config, warehouse, credit_price, fail_on)
    _scan(
        inputs, metering, settings, format, out, pretty, max_orphan_pct, top, show_users
    )


@app.command("demo")
def demo_command(
    format: OutputFormat = Format.json,
    pretty: Pretty = False,
    out: Out = None,
    write: Annotated[
        Optional[Path],
        typer.Option(
            help="No analiza: solo guarda los datos de ejemplo en esta carpeta."
        ),
    ] = None,
) -> None:
    """Prueba la herramienta con datos sintéticos (sin Snowflake)."""
    if write is not None:
        try:
            files = demo.write(write)
        except FileExistsError as exc:
            raise SnowblameError(
                f"Ya existen en {write}: {exc}", "Elige otra carpeta."
            ) from exc
        sys.stdout.write("".join(f"{path}\n" for path in files))
        return
    with tempfile.TemporaryDirectory() as folder:
        demo.write(Path(folder))
        settings = load_config(Path(folder) / "snowblame.toml")
        _scan([Path(folder)], None, settings, format, out, pretty, None, 50, False)


@app.command()
def diff(
    base: Annotated[Path, typer.Argument(help="Export del periodo anterior.")],
    new: Annotated[Path, typer.Argument(help="Export del periodo nuevo.")],
    warehouse: ScanWarehouses = None,
    config: ConfigPath = None,
    format: Annotated[DiffFormat, typer.Option("--format", "-f")] = DiffFormat.json,
    out: Out = None,
    pretty: Pretty = False,
    fail_on: FailOn = None,
    max_increase_pct: Annotated[
        float,
        typer.Option(min=0, help="Crecimiento diario (%) a partir del cual se alerta."),
    ] = 20.0,
    base_days: Annotated[
        Optional[float],
        typer.Option(
            min=0.01, help="Días del periodo anterior (por defecto, según fechas)."
        ),
    ] = None,
    new_days: Annotated[
        Optional[float], typer.Option(min=0.01, help="Días del periodo nuevo.")
    ] = None,
    credit_price: CreditPrice = None,
    top: Top = 20,
) -> None:
    """Compara dos periodos: qué equipo o consulta creció, y por qué. 100% offline."""
    settings = _settings(config, warehouse, credit_price, fail_on)
    before, _, _ = _analyze([base], None, settings)
    after, _, _ = _analyze([new], None, settings)
    report, findings = compare(
        before,
        after,
        settings,
        max_increase_pct=max_increase_pct,
        base_days=base_days,
        new_days=new_days,
        top=top,
    )
    text = (
        render.to_json(report)
        if format is DiffFormat.json
        else render.to_slack_diff(report)
    )
    if out or not pretty:
        _emit(text, out)
    if pretty:
        render.print_pretty_diff(report, Console(file=sys.stdout))
    failed = findings_fail(findings, settings.fail_on)
    log.event(
        "diff.done", **report["totals"], exit_code=EXIT_FINDINGS if failed else EXIT_OK
    )
    if failed:
        raise typer.Exit(_FINDINGS_INTERNAL)


@app.command("suggest-rules")
def suggest_rules(
    inputs: Inputs,
    warehouse: ScanWarehouses = None,
    config: ConfigPath = None,
    out: Out = None,
) -> None:
    """Propone reglas [[teams]] para el gasto huérfano (TOML para revisar y pegar)."""
    settings = _settings(config, warehouse, None, None)
    analysis, _, _ = _analyze(inputs, None, settings)
    _emit(suggest_rules_toml(analysis), out)


@app.command()
def sql(
    warehouse: TargetWarehouses,
    start_date: StartDate,
    end_date: EndDate,
    kind: Annotated[Kind, typer.Option(help="Qué export generar.")] = Kind.queries,
    max_rows: MaxRows = 50_000,
    out: Out = None,
) -> None:
    """Imprime el SELECT para pegar en Snowsight y descargar el CSV. No necesita credenciales."""
    plan = sf.PullPlan(tuple(warehouse), start_date.date(), end_date.date(), max_rows)
    _warn_if_recent(plan.end)
    _emit(plan.statements()[kind.value] + ";\n", out)


@app.command()
def pull(
    profile: Annotated[
        str, typer.Option(help="Conexión de ~/.snowflake/connections.toml")
    ],
    region: Annotated[
        str, typer.Option(help="Región esperada (p. ej. AWS_US_EAST_1); se verifica.")
    ],
    warehouse: TargetWarehouses,
    run_warehouse: Annotated[
        str, typer.Option(help="Warehouse donde CORRE la consulta (usa uno XS).")
    ],
    start_date: StartDate,
    end_date: EndDate,
    run_warehouse_size: Annotated[
        str, typer.Option(help="Tamaño del anterior; se verifica.")
    ] = "XSMALL",
    max_credits: Annotated[
        float, typer.Option(min=0, help="Aborta si el peor caso lo supera.")
    ] = 0.5,
    timeout_seconds: Annotated[
        int, typer.Option(min=10, help="Tope por consulta.")
    ] = 300,
    max_rows: MaxRows = 50_000,
    out_dir: Annotated[Path, typer.Option(help="Carpeta destino.")] = Path(
        "snowblame-export"
    ),
    config: ConfigPath = None,
    execute: Annotated[
        bool,
        typer.Option(
            "--execute/--dry-run",
            help="Por defecto solo muestra el plan y el SQL exacto.",
        ),
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", help="No preguntar (para CI/orquestadores).")
    ] = False,
) -> None:
    """Descarga el historial con un SELECT. Sin --execute es un dry-run que no se conecta."""
    settings = load_config(config)
    plan = sf.PullPlan(
        tuple(warehouse), start_date.date(), end_date.date(), max_rows, timeout_seconds
    )
    _warn_if_recent(plan.end)
    rate = settings.rate(run_warehouse_size)
    if rate is None:
        raise SnowblameError(
            f"Tamaño desconocido: {run_warehouse_size}",
            "Ejemplos: XSMALL, SMALL, MEDIUM.",
        )
    ceiling = plan.credit_ceiling(rate)
    statements = plan.statements()
    summary = {
        "mode": "execute" if execute else "dry-run",
        "profile": profile,
        "region": region,
        "run_warehouse": run_warehouse,
        "run_warehouse_size": size_key(run_warehouse_size),
        "warehouses": list(plan.warehouses),
        "start_date": str(plan.start),
        "end_date": str(plan.end),
        "max_credits": max_credits,
        "worst_case_credits": round(ceiling, 4),
    }
    log.event("pull.plan", **summary)
    if not execute:
        _emit(render.to_json({**summary, "sql": statements}), None)
    if ceiling > max_credits:
        raise SnowblameError(
            f"El peor caso ({ceiling:.3f} créditos) supera --max-credits {max_credits}",
            "Baja --timeout-seconds, usa un warehouse más chico, o sube --max-credits.",
        )
    if not execute:
        return
    if not yes:
        question = (
            f"¿Ejecutar 2 SELECT en {run_warehouse}? Peor caso: {ceiling:.3f} créditos"
        )
        if not typer.confirm(question, err=True):
            raise SnowblameError("Cancelado", "No se ejecutó nada.")

    connection = sf.connect(profile, run_warehouse, timeout_seconds)
    try:
        cursor = connection.cursor()
        sf.verify_session(cursor, region, run_warehouse, rate, settings)
        hashes = {
            name: hashlib.sha256(text.encode()).hexdigest()[:16]
            for name, text in statements.items()
        }
        files = sf.export(
            cursor,
            plan,
            out_dir,
            settings,
            on_done=lambda **info: log.event(
                "pull.executed", sql_sha256=hashes[info["statement"]], **info
            ),
        )
    finally:
        connection.close()
    _emit(
        render.to_json({**summary, "files": {k: str(v) for k, v in files.items()}}),
        None,
    )


# ---------------------------------------------------------------- internos


def _settings(
    config: Path | None,
    warehouses: list[str] | None,
    price: float | None,
    fail_on: str | None,
) -> Config:
    settings = load_config(config)
    if warehouses:
        settings.warehouses = list(warehouses)
    if price is not None:
        if price <= 0:
            raise SnowblameError("--credit-price debe ser mayor que 0")
        settings.credit_price_usd = price
    if fail_on is not None:
        settings.fail_on = fail_on.split(",")
    for item in settings.fail_on:
        if item.strip().lower() not in ("none", *SEVERITIES) and not re.fullmatch(
            r"[A-Za-z]+\d+", item.strip()
        ):
            raise SnowblameError(
                f"--fail-on no reconoce '{item}'",
                "Usa none, note, warning, error, o IDs como SB001.",
            )
    return settings


def _analyze(
    inputs: list[Path], metering: Path | None, settings: Config
) -> tuple[Analysis, list[Path], QueryReader]:
    files: list[Path] = []
    for path in inputs:
        if path.is_dir():  # carpeta creada por `pull` o `demo --write`
            files.append(path / "queries.ndjson")
            found = path / "metering.ndjson"
            if metering is None and found.is_file():
                metering = found
        else:
            files.append(path)
    reader = QueryReader(files)
    log.event(
        "scan.start", files=[f.name for f in files], warehouses=settings.warehouses
    )
    analysis = analyze(reader, settings, read_metering(metering) if metering else None)
    analysis.stats.update(rows_read=reader.read, rows_invalid=reader.invalid)
    if reader.invalid:
        log.event(
            "scan.invalid_rows",
            logging.WARNING,
            rows=reader.invalid,
            fields=sorted(reader.invalid_fields),
            hint="Filas ignoradas: el total de créditos puede quedar corto.",
        )
    if analysis.stats["rows_without_cost"]:
        log.event(
            "scan.rows_without_cost",
            logging.WARNING,
            rows=analysis.stats["rows_without_cost"],
            hint="Sin créditos ni tamaño de warehouse: cuentan como 0.",
        )
    return analysis, files, reader


def _scan(
    inputs: list[Path],
    metering: Path | None,
    settings: Config,
    format: Format,
    out: Path | None,
    pretty: bool,
    max_orphan_pct: float | None,
    top: int,
    show_users: bool,
) -> None:
    analysis, files, _ = _analyze(inputs, metering, settings)
    report = build_report(analysis, settings, top=top, show_users=show_users)
    text = {
        Format.json: lambda: render.to_json(report),
        Format.ndjson: lambda: render.to_ndjson(report),
        Format.sarif: lambda: render.to_sarif(report, files[0].as_posix()),
        Format.html: lambda: render.to_html(report),
        Format.slack: lambda: render.to_slack(report),
    }[format]()
    if out or not pretty:
        _emit(text, out)
    if pretty:
        render.print_pretty(report, Console(file=sys.stdout))
    failed = should_fail(analysis, settings.fail_on, max_orphan_pct)
    log.event(
        "scan.done", **report["totals"], exit_code=EXIT_FINDINGS if failed else EXIT_OK
    )
    if failed:
        raise typer.Exit(_FINDINGS_INTERNAL)


def _emit(text: str, out: Path | None) -> None:
    if out is None:
        sys.stdout.write(text)
        sys.stdout.flush()
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.name + ".partial")
    partial.write_text(text, encoding="utf-8", newline="\n")
    os.replace(partial, out)


def _warn_if_recent(end: date) -> None:
    if end >= (datetime.now(timezone.utc) + timedelta(hours=16)).date():
        log.event(
            "window.too_recent",
            logging.WARNING,
            hint="Snowflake tarda hasta 8 h en atribuir créditos: el último día puede salir estimado.",
        )


def main(argv: list[str] | None = None) -> int:
    """Ejecuta la CLI y devuelve el exit code (0, 1 o 2). Importable desde orquestadores."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    log.setup("warning")
    try:
        app(args=argv, prog_name="snowblame")
    except SystemExit as exc:
        if exc.code in (None, 0):
            return EXIT_OK
        return {_FINDINGS_INTERNAL: EXIT_FINDINGS, 130: 130}.get(exc.code, EXIT_ERROR)  # type: ignore[arg-type]
    except SnowblameError as exc:
        log.event("error", logging.ERROR, message=str(exc), hint=exc.hint)
        return EXIT_ERROR
    except Exception as exc:
        # El mensaje podría contener SQL o datos: por defecto solo se muestra el tipo.
        log.event(
            "error.unexpected",
            logging.ERROR,
            type=type(exc).__name__,
            hint="Repite con --log-level debug",
        )
        if logging.getLogger("snowblame").handlers[0].level <= logging.DEBUG:
            raise
        return EXIT_ERROR
    return EXIT_OK


def entrypoint() -> None:
    sys.exit(main())
