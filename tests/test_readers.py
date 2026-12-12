import gzip
import json
from datetime import datetime, timezone

import pytest
from conftest import FIXTURES

from snowblame.errors import SnowblameError
from snowblame.models import parse_time
from snowblame.readers import QueryReader, iter_records, read_metering

RECORD = {
    "QUERY_TEXT": "select 'ñ'",
    "USER_NAME": "U",
    "WAREHOUSE_NAME": "WH",
    "CREDITS_ATTRIBUTED_COMPUTE": 2,
}


def test_snowsight_csv():
    reader = QueryReader([FIXTURES / "snowsight_export.csv"])
    rows = list(reader)
    assert (reader.read, reader.invalid, reader.invalid_fields) == (
        3,
        1,
        {"executions"},
    )
    assert rows[0].query_text.startswith('select "id",\n')
    assert (rows[0].credits, rows[0].executions) == (4.5, 10)
    assert rows[1].credits is None
    assert rows[1].first_seen == datetime(2026, 11, 1, 18, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-01T18:00:00Z",
        "2026-11-01 10:00:00.000 -0800",
        "2026-11-01T10:00:00-08:00",
        1793556000,
        "1793556000",
    ],
)
def test_time_formats(value):
    assert parse_time(value) == datetime(2026, 11, 1, 18, tzinfo=timezone.utc)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
@pytest.mark.parametrize(
    "name, text",
    [
        ("q.ndjson", json.dumps(RECORD, ensure_ascii=False) + "\n\n"),
        ("q.json", json.dumps([RECORD], ensure_ascii=False)),
        ("q.csv", "query_text,user_name,warehouse_name,credits\nselect 'ñ',U,WH,2\n"),
        (
            "q.tsv",
            "query_text\tuser_name\twarehouse_name\tcredits\nselect 'ñ'\tU\tWH\t2\n",
        ),
    ],
)
def test_formats_and_windows_encodings(tmp_path, name, text, encoding):
    path = tmp_path / name
    path.write_text(text, encoding=encoding)
    (row,) = QueryReader([path])
    assert (row.query_text, row.credits) == ("select 'ñ'", 2)


def test_gzip(tmp_path):
    path = tmp_path / "q.ndjson.gz"
    path.write_bytes(gzip.compress(json.dumps(RECORD).encode()))
    assert len(list(QueryReader([path]))) == 1


def test_parquet(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "q.parquet"
    duckdb.sql(
        f"COPY (SELECT 'select 1' AS QUERY_TEXT, 'U' AS USER_NAME, 'WH' AS WAREHOUSE_NAME, 1.5 AS CREDITS) "
        f"TO '{path.as_posix()}' (FORMAT parquet)"
    )
    (row,) = QueryReader([path])
    assert row.credits == 1.5


def test_huge_query_text(tmp_path):
    path = tmp_path / "q.csv"
    path.write_text(
        f'query_text,user_name,warehouse_name\n"{"x" * 200_000}",U,WH\n',
        encoding="utf-8",
    )
    assert len(list(QueryReader([path]))) == 1


@pytest.mark.parametrize(
    "name, text, message",
    [
        ("q.csv", "a,b\n1,2\n", "no trae las columnas"),
        ("q.ndjson", "{SECRET\n", "JSON inválido"),
        ("q.xlsx", "x", "Formato no soportado"),
    ],
)
def test_bad_files_explain_themselves_without_leaking(tmp_path, name, text, message):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SnowblameError, match=message) as exc:
        list(QueryReader([path]))
    assert "SECRET" not in str(exc.value)


def test_missing_file(tmp_path):
    with pytest.raises(SnowblameError, match="No existe"):
        list(iter_records(tmp_path / "no.csv"))


def test_metering_sums_hourly_rows(tmp_path):
    path = tmp_path / "m.csv"
    path.write_text(
        "WAREHOUSE_NAME,CREDITS_USED_COMPUTE\nwh,1.5\nWH,2\n", encoding="utf-8"
    )
    assert read_metering(path) == {"WH": 3.5}
