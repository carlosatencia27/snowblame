"""Sin cuenta de Snowflake: el SQL se ejecuta traducido a DuckDB y la conexión es un doble."""

import json
from datetime import date
from decimal import Decimal

import pytest
import sqlglot

from snowblame import snowflake_source as sf
from snowblame.config import Config
from snowblame.errors import SnowblameError

PLAN = sf.PullPlan(("etl_wh",), date(2026, 11, 1), date(2026, 12, 1))


class FakeCursor:
    """Responde según el texto de la consulta y recuerda todo lo que se ejecutó."""

    def __init__(self, region="AWS_US_EAST_1", size="X-Small", queries=()):
        self.executed, self._rows, self.description = [], [], []
        self._answers = {
            "CURRENT_REGION": (["CURRENT_REGION()"], [(f"PUBLIC.{region}",)]),
            "SHOW WAREHOUSES": (
                ["name", "size"],
                [("ADMINXWH", "6X-Large"), ("ADMIN_WH", size)],
            ),
            "warehouse_metering_history": (
                ["WAREHOUSE_NAME", "CREDITS_USED_COMPUTE"],
                [("ETL_WH", Decimal("9.5"))],
            ),
            "query_attribution_history": (
                ["QUERY_TEXT", "USER_NAME", "WAREHOUSE_NAME", "CREDITS"],
                list(queries),
            ),
        }

    def execute(self, sql):
        self.executed.append(sql)
        columns, self._rows = next(
            value for key, value in self._answers.items() if key in sql
        )
        self.description = [(name,) for name in columns]

    def fetchone(self):
        return self._rows[0]

    def fetchall(self):
        return self._rows

    def fetchmany(self, size):
        batch, self._rows = self._rows[:size], self._rows[size:]
        return batch


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE x",
        "DELETE FROM x",
        "UPDATE x SET a = 1",
        "TRUNCATE TABLE x",
        "ALTER TABLE x ADD c INT",
        "MERGE INTO x USING y ON x.a = y.a WHEN MATCHED THEN DELETE",
        "INSERT INTO x SELECT 1",
        "CREATE TABLE x AS SELECT 1",
        "SELECT 1; DROP TABLE x",
        "WITH a AS (SELECT 1) DELETE FROM x",
        "CALL p()",
        "GRANT ROLE a TO ROLE b",
        "ALTER SESSION SET QUERY_TAG = 'x'",
        "",
    ],
)
def test_anything_but_a_select_is_refused(sql):
    with pytest.raises(SnowblameError):
        sf.assert_read_only(sql)


def test_own_statements_are_read_only():
    for sql in PLAN.statements().values():
        sf.assert_read_only(sql)


@pytest.mark.parametrize("name", ["a'; drop table x; --", "a b", "*", "", "ETL_*"])
def test_warehouse_names_cannot_inject(name):
    with pytest.raises(SnowblameError):
        sf.PullPlan((name,), date(2026, 11, 1), date(2026, 12, 1))


def test_dates_must_be_ordered():
    with pytest.raises(SnowblameError):
        sf.PullPlan(("A",), date(2026, 12, 1), date(2026, 12, 1))


def test_ceiling_is_the_real_worst_case():
    """2 consultas × 300 s + 60 s de arranque, en XS (1 crédito/h)."""
    assert PLAN.credit_ceiling(1) == pytest.approx(660 / 3600)


def test_verify_accepts_the_declared_session():
    sf.verify_session(FakeCursor(), "aws_us_east_1", "admin_wh", 1, Config())


@pytest.mark.parametrize(
    "cursor, warehouse, message",
    [
        (FakeCursor(region="AZURE_WESTEUROPE"), "ADMIN_WH", "región"),
        (FakeCursor(size="Large"), "ADMIN_WH", "más grande"),
        (FakeCursor(), "OTHER_WH", "no existe"),
    ],
)
def test_verify_stops_before_spending(cursor, warehouse, message):
    with pytest.raises(SnowblameError, match=message):
        sf.verify_session(cursor, "AWS_US_EAST_1", warehouse, 1, Config())
    assert not any("account_usage" in sql for sql in cursor.executed)


def test_export_redacts_and_is_idempotent(tmp_path):
    rows = [('select \'SECRET\' /* {"team": "ml"} */', "U", "ETL_WH", Decimal("1.25"))]
    contents = []
    for _ in range(2):
        files = sf.export(FakeCursor(queries=rows), PLAN, tmp_path, Config())
        contents.append({name: path.read_bytes() for name, path in files.items()})
    assert contents[0] == contents[1]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "metering.ndjson",
        "queries.ndjson",
    ]
    record = json.loads(contents[0]["queries"])
    assert (
        "SECRET" not in record["query_text"] and '"team": "ml"' in record["query_text"]
    )
    assert record["credits"] == 1.25


def test_failed_export_keeps_the_previous_file(tmp_path):
    class Dies(FakeCursor):
        def fetchmany(self, size):
            raise ConnectionError

    (tmp_path / "queries.ndjson").write_text("anterior")
    with pytest.raises(ConnectionError):
        sf.export(Dies(), PLAN, tmp_path, Config())
    assert [p.name for p in tmp_path.iterdir()] == ["queries.ndjson"]
    assert (tmp_path / "queries.ndjson").read_text() == "anterior"


@pytest.fixture
def account_usage():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    con.execute("ATTACH ':memory:' AS snowflake")
    con.execute("CREATE SCHEMA snowflake.account_usage")
    con.execute(
        """CREATE TABLE snowflake.account_usage.query_history (
            query_id TEXT, query_parameterized_hash TEXT, query_text TEXT, user_name TEXT, role_name TEXT,
            warehouse_name TEXT, warehouse_size TEXT, database_name TEXT, schema_name TEXT, query_tag TEXT,
            execution_status TEXT, start_time TIMESTAMPTZ, execution_time BIGINT, partitions_scanned BIGINT,
            partitions_total BIGINT, bytes_spilled_to_remote_storage BIGINT)"""
    )
    con.execute(
        """CREATE TABLE snowflake.account_usage.query_attribution_history (
            query_id TEXT, warehouse_name TEXT, start_time TIMESTAMPTZ,
            credits_attributed_compute DOUBLE, credits_used_query_acceleration DOUBLE)"""
    )
    con.execute(
        """CREATE TABLE snowflake.account_usage.warehouse_metering_history (
            warehouse_name TEXT, start_time TIMESTAMPTZ, credits_used_compute DOUBLE)"""
    )

    def query(
        qid,
        when="2026-11-10",
        wh="ETL_WH",
        status="success",
        credits=1.0,
        accel=None,
        ms=1000,
    ):
        con.execute(
            "INSERT INTO snowflake.account_usage.query_history VALUES "
            "(?, 'h1', 'select 1', 'U', 'R', ?, 'Small', 'D', 'S', '', ?, ?, ?, 5, 10, 0)",
            [qid, wh, status, when, ms],
        )
        if credits is not None:
            con.execute(
                "INSERT INTO snowflake.account_usage.query_attribution_history VALUES (?, ?, ?, ?, ?)",
                [qid, wh, when, credits, accel],
            )

    def run(name):
        sql = sqlglot.transpile(
            PLAN.statements()[name], read="snowflake", write="duckdb"
        )[0]
        cursor = con.execute(sql)
        columns = [c[0] for c in cursor.description]
        return [dict(zip(columns, r)) for r in cursor.fetchall()]

    yield con, query, run
    con.close()


def test_export_sql_aggregates_and_respects_scope(account_usage):
    _, query, run = account_usage
    query("a")
    query("b", status="fail", credits=2.0, accel=0.5)
    query("c", credits=None)  # muy corta: Snowflake no la atribuye
    query("otro_wh", wh="BI_WH")
    query("antes", when="2026-10-31 23:59:59")
    query("despues", when="2026-12-01 00:00:00")
    query("sin_computo", ms=0)
    (row,) = run("queries")
    assert row["executions"] == 3
    assert row["failures"] == 1
    assert row["credits"] == 3.5
    assert row["failed_credits"] == 2.5
    assert row["execution_time"] == 3000
    assert (row["partitions_scanned"], row["partitions_total"]) == (15, 30)
    assert row["first_seen"] == 1794268800  # 2026-11-10 UTC


def test_metering_sql(account_usage):
    con, _, run = account_usage
    con.execute(
        "INSERT INTO snowflake.account_usage.warehouse_metering_history VALUES "
        "('ETL_WH', '2026-11-02', 1.5), ('ETL_WH', '2026-11-03', 2), ('BI_WH', '2026-11-03', 9)"
    )
    assert run("metering") == [
        {"warehouse_name": "ETL_WH", "credits_used_compute": 3.5}
    ]


def test_own_queries_are_attributed_to_snowblame():
    """Lo que gasta la herramienta no debe aparecer como gasto huérfano en el reporte siguiente."""
    from snowblame.engine import analyze
    from snowblame.models import QueryRow

    row = QueryRow(
        query_text="select 1",
        user_name="U",
        warehouse_name="WH",
        credits=1,
        query_tag=sf.OWN_QUERY_TAG,
    )
    assert analyze([row], Config(warehouses=["*"])).groups[0].team == "snowblame"
