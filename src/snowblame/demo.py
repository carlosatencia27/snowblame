"""Datos sintéticos y deterministas: una empresa ficticia, una semana, dos warehouses."""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_START = datetime(2026, 11, 2, tzinfo=timezone.utc)
_GIB = 2**30

CONFIG = """\
# Config del demo (datos sintéticos)
warehouses = ["BI_WH", "TRANSFORM_WH"]
credit_price_usd = 3.0   # pon aquí TU precio por crédito

[[teams]]
team = "finance"
match = { dbt_node = "model.finance.*" }

[[teams]]
team = "marketing"
match = { user = "SVC_LOOKER_MKT" }
"""

_DBT_REVENUE = (
    "create or replace table analytics.finance.fct_revenue as "
    "select order_id, sum(amount) as revenue from raw.shop.orders where order_date >= '2026-11-{day:02d}' "
    "group by order_id "
    '/* {{"app": "dbt", "dbt_version": "1.10.0", "node_id": "model.finance.fct_revenue"}} */'
)

# (sql, user, role, warehouse, size, tag, corridas/día, créditos, particiones leídas/total, GiB spill, % fallos)
_WORKLOADS: list[tuple] = [
    (_DBT_REVENUE, "SVC_DBT", "TRANSFORMER", "TRANSFORM_WH", "Medium", "", 24, 0.45, 900, 4000, 0, 0.0),
    (
        "select user_id, event, count(*) from raw.web.events group by 1, 2 order by 3 desc",
        "SVC_FEATURES", "ML_ROLE", "TRANSFORM_WH", "Medium", '{"team": "ml"}', 4, 2.10, 5200, 5400, 6, 0.0,
    ),
    (
        "merge into analytics.ops.inventory t using raw.erp.stock s on t.sku = s.sku "
        "when matched then update set t.qty = s.qty",
        "SVC_AIRFLOW", "LOADER", "TRANSFORM_WH", "Medium", '{"team": "ops"}', 12, 0.30, 200, 800, 0, 0.55,
    ),
    (
        "select channel, sum(spend) from analytics.marketing.ads where campaign_id = {day} group by channel",
        "SVC_LOOKER_MKT", "REPORTER", "BI_WH", "Small", "", 60, 0.02, 12, 300, 0, 0.0,
    ),
    # Tableau corre sin tag: es el gasto que nadie reconoce.
    (
        "select region, sum(revenue) from analytics.finance.fct_revenue where upper(region) = 'LATAM' "
        "and customer_email like '%@example.com' group by region",
        "SVC_TABLEAU", "REPORTER", "BI_WH", "Small", "", 96, 0.14, 3900, 4000, 0, 0.0,
    ),
    # ...salvo este extract, que sí viene marcado: es la pista para inferir el dueño.
    (
        "select * from analytics.finance.fct_revenue where order_date = '2026-11-{day:02d}'",
        "SVC_TABLEAU", "REPORTER", "BI_WH", "Small", '{"team": "finance"}', 2, 0.10, 40, 4000, 0, 0.0,
    ),
    (
        "select c.name, o.total from raw.crm.customers c, raw.shop.orders o where o.status = 'open'",
        "ana.perez@example.com", "ANALYST", "BI_WH", "Small", "", 1, 1.60, 700, 900, 2, 0.0,
    ),
]  # fmt: skip


def rows(previous: bool = False) -> list[dict[str, Any]]:
    """Una semana de ejecuciones. `previous=True`: la semana anterior, con menos gasto."""
    rng = random.Random(42)
    result: list[dict[str, Any]] = []
    week = _START - timedelta(days=7) if previous else _START
    for (
        sql,
        user,
        role,
        warehouse,
        size,
        tag,
        per_day,
        credits,
        scanned,
        total,
        spill,
        fail,
    ) in _WORKLOADS:
        if previous:
            if user == "ana.perez@example.com":
                continue  # consulta nueva de esta semana
            if user == "SVC_TABLEAU" and not tag:
                per_day //= 2  # esta semana alguien duplicó el refresco del dashboard
            if user == "SVC_FEATURES":
                credits *= 0.6  # esta semana cada corrida lee más datos
        for day in range(7):
            for run in range(per_day):
                noise = rng.uniform(0.85, 1.15)
                start = week + timedelta(days=day, seconds=run * 86400 // per_day)
                result.append(
                    {
                        "query_id": f"demo-{len(result):05d}",
                        "query_text": sql.format(day=day + 2) if "{day" in sql else sql,
                        "user_name": user,
                        "role_name": role,
                        "warehouse_name": warehouse,
                        "warehouse_size": size,
                        "query_tag": tag,
                        "execution_status": "fail"
                        if rng.random() < fail
                        else "success",
                        "start_time": start.isoformat(),
                        "execution_time": round(credits * noise * 1_000_000),
                        "credits_attributed_compute": round(credits * noise, 4),
                        "partitions_scanned": round(scanned * noise)
                        if scanned < total * 0.8
                        else scanned,
                        "partitions_total": total,
                        "bytes_spilled_to_remote_storage": round(spill * _GIB * noise),
                    }
                )
    return result


METERING = [
    {"warehouse_name": "BI_WH", "credits_used_compute": 260.0},
    {"warehouse_name": "TRANSFORM_WH", "credits_used_compute": 175.0},
]


def write(directory: Path) -> list[Path]:
    """Escribe los exports de dos semanas, el metering y snowblame.toml. No pisa archivos existentes."""
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        "queries.ndjson": "".join(json.dumps(row) + "\n" for row in rows()),
        "previous-week.ndjson": "".join(
            json.dumps(row) + "\n" for row in rows(previous=True)
        ),
        "metering.ndjson": "".join(json.dumps(row) + "\n" for row in METERING),
        "snowblame.toml": CONFIG,
    }
    existing = [name for name in files if (directory / name).exists()]
    if existing:
        raise FileExistsError(", ".join(existing))
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8", newline="\n")
    return [directory / name for name in files]
