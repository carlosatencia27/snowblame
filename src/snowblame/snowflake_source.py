"""Única pieza que habla con Snowflake. Solo SELECT, con alcance, tope de costo y redacción al guardar."""

from __future__ import annotations

import json
import os
import re
import warnings
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator

import sqlglot
from sqlglot import exp

from snowblame.config import Config, size_key
from snowblame.errors import SnowblameError
from snowblame.sqltext import redact_for_storage

# Lo que gasta snowblame aparece en sus propios reportes como el equipo "snowblame", no como huérfano.
OWN_QUERY_TAG = '{"app": "snowblame", "team": "snowblame"}'
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_WRITES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Command,
)

_QUERIES_SQL = """\
WITH q AS (
    SELECT query_id, query_parameterized_hash, query_text, user_name, role_name, warehouse_name,
           warehouse_size, database_name, schema_name, query_tag, execution_status, start_time,
           execution_time, partitions_scanned, partitions_total, bytes_spilled_to_remote_storage
    FROM snowflake.account_usage.query_history
    WHERE start_time >= '{start}'::TIMESTAMP_TZ
      AND start_time < '{end}'::TIMESTAMP_TZ
      AND warehouse_name IN ({warehouses})
      AND execution_time > 0
), a AS (
    SELECT query_id,
           SUM(credits_attributed_compute + COALESCE(credits_used_query_acceleration, 0)) AS credits
    FROM snowflake.account_usage.query_attribution_history
    WHERE start_time >= '{start}'::TIMESTAMP_TZ
      AND start_time < '{end}'::TIMESTAMP_TZ
      AND warehouse_name IN ({warehouses})
    GROUP BY query_id
)
SELECT
    q.query_parameterized_hash AS query_hash,
    MIN_BY(q.query_text, q.query_id) AS query_text,
    q.user_name,
    q.role_name,
    q.warehouse_name,
    q.warehouse_size,
    q.database_name,
    q.schema_name,
    q.query_tag,
    COUNT(*) AS executions,
    COUNT_IF(q.execution_status NOT ILIKE 'success%') AS failures,
    SUM(q.execution_time) AS execution_time,
    SUM(a.credits) AS credits,
    SUM(IFF(q.execution_status NOT ILIKE 'success%', a.credits, 0)) AS failed_credits,
    SUM(q.partitions_scanned) AS partitions_scanned,
    SUM(q.partitions_total) AS partitions_total,
    SUM(q.bytes_spilled_to_remote_storage) AS bytes_spilled_to_remote_storage,
    DATE_PART(EPOCH_SECOND, MIN(q.start_time)) AS first_seen,
    DATE_PART(EPOCH_SECOND, MAX(q.start_time)) AS last_seen
FROM q
LEFT JOIN a ON a.query_id = q.query_id
GROUP BY q.query_parameterized_hash, q.user_name, q.role_name, q.warehouse_name, q.warehouse_size,
         q.database_name, q.schema_name, q.query_tag
ORDER BY credits DESC NULLS LAST, execution_time DESC, query_hash
LIMIT {max_rows}"""

_METERING_SQL = """\
SELECT warehouse_name, SUM(credits_used_compute) AS credits_used_compute
FROM snowflake.account_usage.warehouse_metering_history
WHERE start_time >= '{start}'::TIMESTAMP_TZ
  AND start_time < '{end}'::TIMESTAMP_TZ
  AND warehouse_name IN ({warehouses})
GROUP BY warehouse_name
ORDER BY warehouse_name"""


def _warehouse(name: str) -> str:
    if not _IDENTIFIER.match(name):
        raise SnowblameError(
            f"Nombre de warehouse no válido: {name!r}",
            "Usa el nombre exacto; en este comando no se aceptan globs.",
        )
    return name.upper()


@dataclass(frozen=True)
class PullPlan:
    """Qué se va a consultar, dónde y con qué tope."""

    warehouses: tuple[str, ...]
    start: date
    end: date
    max_rows: int = 50_000
    timeout_seconds: int = 300

    def __post_init__(self) -> None:
        if self.start >= self.end:
            raise SnowblameError(
                "--start-date debe ser anterior a --end-date",
                "El día final no se incluye.",
            )
        if not self.warehouses:
            raise SnowblameError(
                "Falta --warehouse", "Indica al menos un warehouse a analizar."
            )
        object.__setattr__(
            self, "warehouses", tuple(sorted({_warehouse(w) for w in self.warehouses}))
        )

    def statements(self) -> dict[str, str]:
        values = {
            "start": f"{self.start.isoformat()}T00:00:00+00:00",
            "end": f"{self.end.isoformat()}T00:00:00+00:00",
            "warehouses": ", ".join(f"'{name}'" for name in self.warehouses),
            "max_rows": int(self.max_rows),
        }
        sql = {
            "queries": _QUERIES_SQL.format(**values),
            "metering": _METERING_SQL.format(**values),
        }
        for statement in sql.values():
            assert_read_only(statement)
        return sql

    def credit_ceiling(self, rate: float) -> float:
        """Peor caso real: el timeout de sesión corta cada query, más 60 s mínimos por reanudar."""
        return rate * (len(self.statements()) * self.timeout_seconds + 60) / 3600


def assert_read_only(sql: str) -> None:
    """Rechaza todo lo que no sea exactamente un SELECT."""
    try:
        statements = sqlglot.parse(sql, dialect="snowflake")
    except Exception as exc:
        raise SnowblameError(
            "SQL interno no parseable; se aborta por seguridad"
        ) from exc
    if (
        len(statements) != 1
        or not isinstance(statements[0], exp.Query)
        or statements[0].find(*_WRITES)
    ):
        raise SnowblameError("Solo se permite un SELECT; se aborta por seguridad")


def connect(profile: str, run_warehouse: str, timeout_seconds: int) -> Any:
    """Abre la conexión con el perfil de ~/.snowflake/connections.toml (aquí nunca se piden claves)."""
    try:
        import snowflake.connector
    except ImportError as exc:
        raise SnowblameError(
            "Falta el conector de Snowflake",
            "Instálalo en el mismo entorno: pip install snowflake-connector-python",
        ) from exc
    try:
        with warnings.catch_warnings():
            # El conector 5.x avisa en texto suelto sobre un parámetro de logout: ensucia el log JSON.
            warnings.filterwarnings(
                "ignore", message=".*enable_server_session_keep_alive_auto_detection.*"
            )
            return snowflake.connector.connect(
                connection_name=profile,
                warehouse=run_warehouse,
                session_parameters={
                    "QUERY_TAG": OWN_QUERY_TAG,
                    "STATEMENT_TIMEOUT_IN_SECONDS": timeout_seconds,
                },
            )
    except Exception as exc:
        raise SnowblameError(
            f"No se pudo conectar con el perfil '{profile}' ({type(exc).__name__})",
            "Revisa ese perfil en connections.toml (guía: docs/prueba-con-cuenta-real.md).",
        ) from exc


def verify_session(
    cursor: Any, region: str, run_warehouse: str, declared_rate: float, config: Config
) -> None:
    """Antes de gastar: ¿es la cuenta correcta y el warehouse cuesta lo que se estimó? No usa cómputo."""
    cursor.execute("SELECT CURRENT_REGION()")
    actual = str(cursor.fetchone()[0]).split(".")[-1]
    if actual.upper() != region.upper():
        raise SnowblameError(
            f"El perfil apunta a la región {actual}, no a {region}",
            "Corrige --region o usa otro --profile.",
        )
    cursor.execute(f"SHOW WAREHOUSES LIKE '{_warehouse(run_warehouse)}'")
    names = [column[0].lower() for column in cursor.description]
    # En LIKE el '_' es comodín: se exige igualdad exacta.
    rows = [dict(zip(names, row)) for row in cursor.fetchall()]
    found = next(
        (row for row in rows if str(row["name"]).upper() == run_warehouse.upper()), None
    )
    if found is None:
        raise SnowblameError(
            f"El warehouse {run_warehouse} no existe o tu rol no lo ve",
            "Revisa --run-warehouse y el rol.",
        )
    rate = config.rate(str(found["size"]))
    if rate is None or rate > declared_rate:
        raise SnowblameError(
            f"{run_warehouse} es {found['size']}, más grande que lo declarado: la estimación no vale",
            f"Corre de nuevo con --run-warehouse-size {size_key(str(found['size']))}.",
        )


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _fetch(cursor: Any, sql: str) -> Iterator[dict[str, Any]]:
    assert_read_only(sql)
    cursor.execute(sql)
    names = [column[0].lower() for column in cursor.description]
    while batch := cursor.fetchmany(2000):
        for row in batch:
            yield {name: _json_value(value) for name, value in zip(names, row)}


def export(
    cursor: Any,
    plan: PullPlan,
    out_dir: Path,
    config: Config,
    on_done: Callable[..., None] | None = None,
) -> dict[str, Path]:
    """Ejecuta el plan y guarda NDJSON. Idempotente: reemplaza los dos archivos de forma atómica."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for name, sql in plan.statements().items():
        target = out_dir / f"{name}.ndjson"
        partial = target.with_suffix(".ndjson.partial")
        count = 0
        try:
            with partial.open("w", encoding="utf-8", newline="\n") as handle:
                for record in _fetch(cursor, sql):
                    if record.get("query_text"):
                        record["query_text"] = redact_for_storage(
                            record["query_text"], config.team_keys
                        )
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                    count += 1
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
        written[name] = target
        if on_done:
            on_done(
                statement=name,
                rows=count,
                query_id=getattr(cursor, "sfqid", None),
                file=str(target),
            )
    return written
