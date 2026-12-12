import json
from pathlib import Path

import pytest

from snowblame import demo
from snowblame.cli import main
from snowblame.compare import compare
from snowblame.config import Config
from snowblame.engine import analyze

WEEK_1 = {"first_seen": "2026-11-02", "last_seen": "2026-11-08T23:00:00Z"}
WEEK_2 = {"first_seen": "2026-11-09", "last_seen": "2026-11-15T23:00:00Z"}


@pytest.fixture
def diff(row, config):
    def run(before, after, **kwargs):
        rows = [
            [
                row(sql, query_tag="team=a", **{**period, **values})
                for sql, values in side
            ]
            for side, period in ((before, WEEK_1), (after, WEEK_2))
        ]
        return compare(
            analyze(rows[0], config), analyze(rows[1], config), config, **kwargs
        )

    return run


def ids(findings):
    return [f.rule_id for f in findings]


def test_no_change_is_silent(diff):
    report, findings = diff([("select a", {})], [("select a", {})])
    assert findings == []
    assert report["totals"]["change_pct"] == 0
    assert report["scope"]["base"]["days"] == report["scope"]["new"]["days"] == 7


@pytest.mark.parametrize(
    "executions, credits, cause",
    [
        (20, 20, "more_runs"),  # el doble de corridas, mismo costo por corrida
        (10, 20, "costlier_runs"),  # mismas corridas, el doble de costo
        (20, 40, "both"),
    ],
)
def test_growth_is_explained(diff, executions, credits, cause):
    report, findings = diff(
        [("select a", {"executions": 10, "credits": 10})],
        [("select a", {"executions": executions, "credits": credits})],
    )
    assert report["queries"][0]["cause"] == cause
    assert ids(findings) == ["SB101", "SB102"]


def test_new_query(diff):
    report, findings = diff(
        [("select a", {"credits": 100})],
        [("select a", {"credits": 100}), ("select b", {"credits": 5})],
    )
    assert ids(findings) == ["SB103"]
    assert report["queries"][0]["change_pct"] is None
    json.dumps(report, allow_nan=False)  # ni infinito ni NaN


def test_removed_query_is_a_saving_not_an_alarm(diff):
    report, findings = diff(
        [("select a", {}), ("select b", {"credits": 5})], [("select a", {})]
    )
    assert findings == []
    assert report["queries"][0]["extra_credits"] == pytest.approx(-5)


def test_small_growth_is_ignored(diff):
    assert (
        diff([("select a", {"credits": 100})], [("select a", {"credits": 110})])[1]
        == []
    )
    cheap = diff([("select a", {"credits": 0.1})], [("select a", {"credits": 0.9})])
    assert cheap[1] == []


def test_threshold_is_configurable(diff):
    args = ([("select a", {"credits": 100})], [("select a", {"credits": 110})])
    assert ids(diff(*args, max_increase_pct=5)[1]) == ["SB101", "SB102"]


def test_different_lengths_compare_per_day(row, config):
    """Un mes con 4 veces el gasto de una semana no es crecimiento."""
    week = analyze([row(credits=70, **WEEK_1)], config)
    month = analyze(
        [row(credits=280, first_seen="2026-10-01", last_seen="2026-10-28T12:00:00Z")],
        config,
    )
    report, findings = compare(week, month, config)
    assert findings == [] and report["totals"]["change_pct"] == 0


def test_days_can_be_forced(row, config):
    side = analyze([row(credits=70)], config)  # export sin fechas
    report, _ = compare(side, side, config, base_days=7, new_days=14)
    assert (report["totals"]["base_per_day"], report["totals"]["new_per_day"]) == (
        10,
        5,
    )


def test_query_that_changes_owner_is_not_new(row, config):
    base = analyze([row("select a", query_tag="team=a", **WEEK_1)], config)
    new = analyze([row("select a", query_tag="team=b", **WEEK_2)], config)
    report, _ = compare(base, new, config)
    assert len(report["queries"]) == 1
    assert report["queries"][0]["team"] == "b" and report["queries"][0]["cause"] is None


# ------------------------------------------------------------------ CLI


@pytest.fixture
def demo_dir():
    demo.write(Path("d"))
    return ["d/previous-week.ndjson", "d/queries.ndjson", "-c", "d/snowblame.toml"]


@pytest.mark.parametrize(
    "extra, code",
    [
        ([], 2),
        (["--fail-on", "none"], 0),
        (["--fail-on", "SB103"], 2),
        (["--max-increase-pct", "500", "--fail-on", "SB102"], 0),
        (["--base-days", "0"], 1),
        (["--format", "sarif"], 1),
    ],
)
def test_diff_exit_codes(demo_dir, extra, code):
    assert main(["diff", *demo_dir, *extra]) == code


def test_diff_finds_what_the_demo_planted(demo_dir, capsys):
    main(["diff", *demo_dir])
    report = json.loads(capsys.readouterr().out)
    causes = {
        q["cause"]: q["team"] for q in report["queries"] if q["extra_credits"] > 1
    }
    assert causes == {"more_runs": "UNKNOWN", "costlier_runs": "ml", "new": "UNKNOWN"}


def test_diff_of_a_file_with_itself_is_clean(demo_dir, capsys):
    same = [demo_dir[1], demo_dir[1], *demo_dir[2:]]
    assert main(["diff", *same, "--pretty"]) == 0
    assert "Sin hallazgos" in capsys.readouterr().out


def test_diff_is_deterministic(demo_dir):
    for name in ("a.json", "b.json"):
        main(["diff", *demo_dir, "--out", name])
    assert Path("a.json").read_bytes() == Path("b.json").read_bytes()


# ---------------------------------------------------------------- Slack


def check_slack(text):
    """Límites que impone Slack; si se pasan, rechaza el mensaje entero."""
    message = json.loads(text)
    assert message["text"] and len(message["blocks"]) <= 50
    for block in message["blocks"]:
        if block["type"] == "header":
            assert (
                block["text"]["type"] == "plain_text"
                and len(block["text"]["text"]) <= 150
            )
        elif block["type"] == "section":
            assert 0 < len(block["text"]["text"]) <= 3000
        else:
            assert block["type"] == "context" and block["elements"]
    return message


def test_slack_messages_are_valid(demo_dir, capsys):
    for args in (["scan", "d", "-c", "d/snowblame.toml"], ["diff", *demo_dir]):
        main([*args, "--format", "slack"])
        text = capsys.readouterr().out
        check_slack(text)
        assert "ana.perez" not in text and "select" not in text


def test_slack_resists_hostile_and_huge_names(capsys):
    records = [
        {
            "query_text": f"select c{i}x from t",
            "user_name": "U",
            "warehouse_name": "WH",
            "credits": 50,
            "query_tag": json.dumps({"team": f"<!channel> & {'x' * 5000}{i}"}),
            "partitions_scanned": 5000,
            "partitions_total": 5000,
        }
        for i in range(30)
    ]
    Path("q.ndjson").write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
    main(["scan", "q.ndjson", "-w", "*", "--format", "slack"])
    text = capsys.readouterr().out
    check_slack(text)
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text


def test_rates_when_base_is_empty_for_a_team(row):
    config = Config(warehouses=["*"], credit_price_usd=2)
    base = analyze([row("select a", query_tag="team=a", **WEEK_1)], config)
    new = analyze([row("select b", query_tag="team=b", **WEEK_2)], config)
    report, findings = compare(base, new, config)
    by_team = {t["team"]: t for t in report["teams"]}
    assert by_team["b"]["change_pct"] is None and by_team["b"]["extra_usd"] == 20
    assert by_team["a"]["change_pct"] == -100
    assert ids(findings) == ["SB101", "SB103"]
