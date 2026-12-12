import time

import pytest

from snowblame.sqltext import (
    comment_metadata,
    fingerprint,
    normalize,
    redact,
    redact_for_storage,
    tag_metadata,
)

SECRET_SQL = [
    "select * from t where email = 'SECRET'",
    "select * from t where name = 'O''SECRET'",
    r"select * from t where name = 'it\'s SECRET'",
    "select $$SECRET$$",
    "select 1 -- SECRET",
    "select 1 // SECRET",
    "select 1 /* SECRET */",
    # Truncados a 100K: el literal queda sin cerrar.
    "select * from t where email = 'SECRET",
    "select * from t where x = 'SECRET\\",
    "select 1 /* SECRET",
    "select $$SECRET",
    'select "SECRET',
]


@pytest.mark.parametrize("sql", SECRET_SQL)
@pytest.mark.parametrize("function", [redact, normalize, redact_for_storage])
def test_literals_never_survive(function, sql):
    assert "secret" not in function(sql).lower()


def test_numbers_are_redacted_but_identifiers_are_not():
    assert (
        redact("select col1 from t2 where ssn = 123456789")
        == "select col1 from t2 where ssn = 0"
    )


@pytest.mark.parametrize(
    "a, b",
    [
        ("select * from t where id = 1", "SELECT *  FROM t\nWHERE id = 2;"),
        ("select * from t where id in (1,2,3)", "select * from t where id in ('x')"),
        ("insert into t values (1,'a'),(2,'b')", "insert into t values (3,'c')"),
        ("select * from tmp_20261201", "select * from tmp_20261202"),
        ('select 1 /* {"node_id": "a"} */', "select 2"),
    ],
)
def test_same_query_same_fingerprint(a, b):
    assert fingerprint(normalize(a)) == fingerprint(normalize(b))


@pytest.mark.parametrize(
    "a, b",
    [
        ("select a from t", "select b from t"),
        ('select "A" from t', 'select "a" from t'),
        ("select * from t where n like 'x%'", "select * from t where n like '%x'"),
    ],
)
def test_different_query_different_fingerprint(a, b):
    assert fingerprint(normalize(a)) != fingerprint(normalize(b))


@pytest.mark.parametrize(
    "sql", [*SECRET_SQL, "select 1.5e3, 'x' from t where a like '%z' and b in (1, 2)"]
)
def test_fingerprint_survives_pull_redaction(sql):
    """Lo que guarda `pull` debe agrupar igual que el SQL original."""
    assert fingerprint(normalize(redact_for_storage(sql))) == fingerprint(
        normalize(sql)
    )


def test_dbt_comment_is_read_even_at_the_end():
    sql = 'select 1 /* {"app": "dbt", "node_id": "model.finance.x", "node_meta": {"owner": "Finance"}} */'
    assert comment_metadata(sql) == {
        "app": "dbt",
        "node_id": "model.finance.x",
        "owner": "Finance",
    }


def test_sqlcommenter_comment():
    assert comment_metadata("select 1 /*team='data%20eng',dag_id='daily'*/") == {
        "team": "data eng",
        "dag_id": "daily",
    }


def test_comment_inside_a_string_is_not_metadata():
    assert comment_metadata("""select '/* {"team": "fake"} */'""") == {}


@pytest.mark.parametrize(
    "tag, expected",
    [
        ('{"team": "ml"}', {"team": "ml"}),
        ("team=ml;env=prod", {"team": "ml", "env": "prod"}),
        ("team: ml", {"team": "ml"}),
        ("texto libre", {}),
        ("[1, 2]", {}),
        ("", {}),
    ],
)
def test_query_tag(tag, expected):
    assert tag_metadata(tag) == expected


def test_storage_keeps_owner_and_drops_other_comment_data():
    sql = """select 'SECRET' /* {"team": "ml", "requested_by": "SECRET"} */"""
    stored = redact_for_storage(sql)
    assert "SECRET" not in stored
    assert comment_metadata(stored) == {"team": "ml"}


@pytest.mark.parametrize(
    "sql", ["'" * 100_001, "'\\" * 50_000, "/*" * 50_000, '"' * 100_001, "(?," * 30_000]
)
def test_pathological_100k_text_is_fast(sql):
    start = time.perf_counter()
    normalize(sql)
    assert time.perf_counter() - start < 5
