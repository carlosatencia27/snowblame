import random

import pytest

from snowblame import demo
from snowblame.config import Config, TeamRule, load_config
from snowblame.engine import analyze, build_report, should_fail
from snowblame.errors import SnowblameError
from snowblame.models import UNKNOWN, QueryRow
from snowblame.render import to_json


def teams(analysis):
    return {g.team: g.credits for g in analysis.groups}


def test_scope_is_mandatory(row):
    with pytest.raises(SnowblameError, match="alcance"):
        analyze([row()], Config())


def test_rows_outside_scope_are_excluded_and_counted(row):
    result = analyze(
        [row(warehouse_name="ETL_A"), row(warehouse_name="BI")],
        Config(warehouses=["etl_*"]),
    )
    assert result.credits == 10
    assert result.stats["rows_out_of_scope"] == 1


def test_empty_scope_is_an_error_not_a_clean_report(row):
    """En CI, un warehouse mal escrito no puede pasar como 'sin hallazgos'."""
    with pytest.raises(SnowblameError) as exc:
        analyze([row(warehouse_name="BI")], Config(warehouses=["B1"]))
    assert "BI" in exc.value.hint


def test_owner_precedence_tag_then_comment_then_rule(row):
    rules = [
        TeamRule(team="Rule", match={"user": "SVC_*"}),
        TeamRule(team="late", match={"user": "*"}),
    ]
    config = Config(warehouses=["*"], teams=rules)
    comment = """select 1 /* {"team": "Comment"} */"""
    both = analyze(
        [row(comment, user_name="SVC_A", query_tag='{"team": "Tag"}')], config
    )
    only_comment = analyze([row(comment, user_name="SVC_A")], config)
    only_rule = analyze([row(user_name="svc_a")], config)
    assert [teams(r) for r in (both, only_comment, only_rule)] == [
        {"tag": 10},
        {"comment": 10},
        {"rule": 10},
    ]


def test_rule_needs_every_key_and_accepts_lists(row):
    rule = TeamRule(team="bi", match={"user": "A", "role": ["R1", "R2"]})
    config = Config(warehouses=["*"], teams=[rule])
    result = analyze(
        [
            row(user_name="A", role_name="R2"),
            row("select a", user_name="A", role_name="R3"),
        ],
        config,
    )
    assert teams(result) == {"bi": 10, UNKNOWN: 10}


def test_credits_prefer_attributed_over_estimated(row, config):
    """1 hora en Medium (4 créditos/h)."""
    attributed = analyze(
        [row(credits=1.5, warehouse_size="Medium", execution_time=3_600_000)], config
    )
    estimated = analyze(
        [row(credits=None, warehouse_size="Medium", execution_time=3_600_000)], config
    )
    assert (attributed.credits, attributed.groups[0].credits_estimated) == (1.5, 0)
    assert (estimated.credits, estimated.groups[0].credits_estimated) == (4, 4)


def test_unknown_cost_is_reported_not_invented(row, config):
    result = analyze([row(credits=None, execution_time=3_600_000)], config)
    assert result.credits == 0
    assert result.stats["rows_without_cost"] == 1


def test_custom_rate(row):
    config = Config(warehouses=["*"], credits_per_hour={"X-Small": 1.35})
    result = analyze(
        [row(credits=None, warehouse_size="x-small", execution_time=3_600_000)], config
    )
    assert result.credits == pytest.approx(1.35)


def test_report_is_identical_whatever_the_row_order():
    rows = [
        QueryRow.model_validate(
            {
                **r,
                "credits": r["credits_attributed_compute"],
                "first_seen": r["start_time"],
            }
        )
        for r in demo.rows()
    ]
    shuffled = rows[:]
    random.Random(1).shuffle(shuffled)
    config = Config(warehouses=["*"], credit_price_usd=3)
    first, second = (
        to_json(build_report(analyze(r, config), config)) for r in (rows, shuffled)
    )
    assert first == second


def test_team_totals_add_up(row, config):
    rows = [
        row(f"select c{i} from t", credits=i, query_tag=f"team=t{i % 3}")
        for i in range(1, 30)
    ]
    report = build_report(analyze(rows, config), config, top=5)
    assert sum(t["credits"] for t in report["teams"]) == pytest.approx(
        report["totals"]["credits"]
    )
    assert sum(t["pct"] for t in report["teams"]) == pytest.approx(100, abs=0.1)
    assert len(report["queries"]) == 5


def test_orphan_suggestion_uses_evidence_and_never_moves_money(row, config):
    rows = [
        row(
            "select a from fin.rev",
            user_name="SVC_TABLEAU",
            role_name="BI",
            query_tag="team=finance",
        ),
        row("select b from fin.rev", user_name="SVC_TABLEAU", role_name="BI"),
    ]
    result = analyze(rows, config)
    hint = result.suggestions["SVC_TABLEAU", "BI"]
    assert hint.team == "finance"
    assert hint.evidence == ("same_role", "same_tables", "same_user")
    assert teams(result) == {"finance": 10, UNKNOWN: 10}


def test_no_evidence_no_suggestion(row, config):
    rows = [
        row("select a from x", user_name="A", query_tag="team=t"),
        row("select b from y", user_name="B"),
    ]
    assert analyze(rows, config).suggestions == {}


def test_emails_are_masked_unless_asked(row, config):
    result = analyze([row(user_name="ana@example.com")], config)
    assert "ana@example.com" not in to_json(build_report(result, config))
    assert "ana@example.com" in to_json(build_report(result, config, show_users=True))


def test_usd_only_with_a_declared_price(row, config):
    result = analyze([row()], config)
    assert build_report(result, config)["totals"]["usd"] is None
    config.credit_price_usd = 2.5
    assert build_report(result, config)["totals"]["usd"] == 25


@pytest.mark.parametrize(
    "fail_on, expected",
    [
        (["error"], True),
        (["warning"], True),
        (["note"], True),
        (["none"], False),
        (["SB001"], True),
        (["sb002"], False),
    ],
)
def test_fail_on(row, config, fail_on, expected):
    assert should_fail(analyze([row()], config), fail_on) is expected


def test_fail_on_orphan_pct(row, config):
    result = analyze([row(credits=0.4), row(credits=0.6, query_tag="team=a")], config)
    assert result.findings == []
    assert should_fail(result, ["error"], max_orphan_pct=39) is True
    assert should_fail(result, ["error"], max_orphan_pct=41) is False


@pytest.mark.parametrize(
    "text, message",
    [
        ("warehoses = ['A']", "warehoses"),
        ("[[teams]]\nteam = 'a'\nmatch = { usr = 'x' }", "usr"),
        ("[[teams]]\nteam = 'a'\nmatch = {}", "match"),
        ("warehouses = [", "TOML inválido"),
    ],
)
def test_config_mistakes_are_explained(tmp_path, text, message):
    path = tmp_path / "c.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SnowblameError, match=message):
        load_config(path)
