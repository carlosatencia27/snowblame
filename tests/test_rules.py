import logging

import pytest

from snowblame.config import Config
from snowblame.engine import analyze
from snowblame.errors import SnowblameError
from snowblame.rules import BUILTIN, RuleContext, run_rules

SCAN = {"partitions_scanned": 900, "partitions_total": 1000}


def ids(rows, config=None, metering=None):
    config = config or Config(warehouses=["*"])
    return {f.rule_id for f in analyze(rows, config, metering).findings} - {"SB001"}


def test_orphan_spend(row, config):
    assert [f.rule_id for f in analyze([row()], config).findings] == ["SB001"]
    assert analyze([row(query_tag="team=a")], config).findings == []


def test_cheap_queries_make_no_noise(row, config):
    assert analyze([row(credits=0.5, **SCAN)], config).findings == []


@pytest.mark.parametrize(
    "scanned, total, expected",
    [(900, 1000, {"SB002"}), (700, 1000, set()), (90, 100, set())],
)
def test_poor_pruning(row, scanned, total, expected):
    assert ids([row(partitions_scanned=scanned, partitions_total=total)]) == expected


def test_pruning_uses_partitions_per_run_not_the_sum(row):
    """100 corridas sobre una tabla de 100 particiones no son un full scan grande."""
    assert (
        ids([row(executions=100, partitions_scanned=9000, partitions_total=10_000)])
        == set()
    )


def test_remote_spill(row):
    assert ids([row(bytes_spilled_to_remote_storage=2 * 2**30)]) == {"SB003"}
    assert ids([row(bytes_spilled_to_remote_storage=2**20)]) == set()


@pytest.mark.parametrize(
    "where",
    [
        "upper(name) = 'X'",
        "substr(code, 1, 3) = 'abc'",
        "name like '%x'",
        "coalesce(a, 0) > 1",
        "'X' = lower(name)",
    ],
)
def test_non_sargable(row, where):
    assert "SB004" in ids([row(f"select * from t where {where}", **SCAN)])


@pytest.mark.parametrize(
    "where",
    [
        "name = 'X'",
        "name like 'x%'",
        "date_trunc('month', ts) >= '2026-01-01'",
        "ts::date = '2026-01-01'",
        "name = upper('x')",
    ],
)
def test_sargable_is_not_flagged(row, where):
    assert "SB004" not in ids([row(f"select * from t where {where}", **SCAN)])


def test_non_sargable_without_bad_pruning_is_ignored(row):
    sql = "select * from t where upper(name) = 'X'"
    assert ids([row(sql, partitions_scanned=10, partitions_total=1000)]) == set()


@pytest.mark.parametrize(
    "sql", ["select * from a, b", "select a.x from a, b where a.x = 1"]
)
def test_implicit_cartesian(row, sql):
    assert ids([row(sql)]) == {"SB005"}


@pytest.mark.parametrize(
    "sql",
    [
        "select * from a, b where a.id = b.id",
        "select * from a cross join b",
        "select * from a join b on a.id = b.id",
        "select * from a natural join b",
        "select * from a, lateral flatten(input => a.x) f",
        "select * from a, table(flatten(input => a.x)) f",
        "with p as (select 1 as d) select * from a, p",
        "select * from a, b where id = other_id",
        "select * from a asof join b match_condition(a.t >= b.t) on a.id = b.id",
    ],
)
def test_not_a_cartesian(row, sql):
    assert ids([row(sql)]) == set()


def test_paid_failures_charge_only_the_failed_part(row, config):
    rows = [row(credits=2, execution_status="fail")] * 3 + [
        row(credits=2, execution_status="success")
    ] * 3
    finding = next(f for f in analyze(rows, config).findings if f.rule_id == "SB006")
    assert finding.credits == 6


def test_aggregated_failures_use_the_exported_amount(row, config):
    rows = [row(credits=10, executions=10, failures=5, failed_credits=2)]
    finding = next(f for f in analyze(rows, config).findings if f.rule_id == "SB006")
    assert finding.credits == 2


def test_chatty_query(row):
    assert ids([row(executions=500)]) == {"SB007"}
    spread = row(executions=500, first_seen="2026-11-01", last_seen="2026-12-01")
    assert ids([spread]) == set()


def test_idle_warehouse(row):
    assert ids([row()], metering={"WH": 30}) == {"SB008"}
    assert ids([row()], metering={"WH": 12}) == set()


def test_idle_is_not_claimed_on_estimated_costs(row):
    estimated = row(credits=None, warehouse_size="Medium", execution_time=3_600_000)
    assert ids([estimated], metering={"WH": 30}) == set()


def test_rules_can_be_disabled(row):
    config = Config(warehouses=["*"], disabled_rules=["sb001"])
    assert analyze([row()], config).findings == []


def test_unparseable_sql_is_counted_and_never_logged(row, config, caplog):
    with caplog.at_level(logging.DEBUG):
        result = analyze(
            [row("selec ((( SECRET from 'SECRET"), row("call SECRET('SECRET')")], config
        )
    assert result.stats["parse_failures"] == 2
    assert "SECRET" not in caplog.text


def test_broken_plugin_is_reported_by_name(config):
    class Broken:
        id, severity = "XX001", "note"

        def check(self, ctx):
            raise ZeroDivisionError

    with pytest.raises(SnowblameError, match="XX001"):
        run_rules([Broken()], RuleContext([], [], 1, config))


def test_plugin_entry_point(row, config, monkeypatch):
    from snowblame import rules
    from snowblame.models import Finding

    class Custom:
        id, severity = "XX002", "note"

        def check(self, ctx):
            yield Finding(self.id, self.severity, "hola", "nada", 1.0)

    class Entry:
        name = "custom"

        @staticmethod
        def load():
            return Custom()

    monkeypatch.setattr(rules, "entry_points", lambda group: [Entry()])
    assert "XX002" in {f.rule_id for f in analyze([row()], config).findings}


def test_rule_ids_are_unique():
    assert len({r.id for r in BUILTIN}) == len(BUILTIN)
