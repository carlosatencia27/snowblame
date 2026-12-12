import json
import tomllib
from pathlib import Path

import pytest
from conftest import FIXTURES

from snowblame import demo
from snowblame import snowflake_source as sf
from snowblame.cli import main

CSV = str(FIXTURES / "snowsight_export.csv")
PULL = [
    "pull", "--profile", "prod", "--region", "AWS_US_EAST_1", "--warehouse", "ETL_WH",
    "--run-warehouse", "ADMIN_WH", "--start-date", "2026-11-01", "--end-date", "2026-12-01",
]  # fmt: skip


@pytest.mark.parametrize(
    "args, code",
    [
        (["--version"], 0),
        (["--help"], 0),
        (["scan", CSV, "-w", "ML_WH"], 0),
        (["scan", CSV, "-w", "*"], 2),
        (["scan", CSV, "-w", "*", "--fail-on", "none"], 0),
        (["scan", CSV, "-w", "*", "--fail-on", "SB002"], 0),
        (["scan", CSV, "-w", "*", "--fail-on", "none", "--max-orphan-pct", "10"], 2),
        (["scan"], 1),
        (["scan", CSV], 1),
        (["scan", CSV, "-w", "NOPE"], 1),
        (["scan", "no.csv", "-w", "*"], 1),
        (["scan", CSV, "-w", "*", "--fail-on", "eror"], 1),
        (["scan", CSV, "-w", "*", "--no-such-flag"], 1),
        (["scan", CSV, "-w", "*", "--credit-price", "0"], 1),
        (["demo"], 2),
    ],
)
def test_exit_codes(args, code):
    assert main(args) == code


def test_stdout_is_pure_json_and_logs_go_to_stderr(capsys):
    main(["--log-level", "info", "scan", CSV, "-w", "*"])
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["totals"]["rows_invalid"] == 1
    events = [json.loads(line)["event"] for line in captured.err.splitlines()]
    assert events == ["scan.start", "scan.invalid_rows", "scan.done"]


def test_literals_never_reach_any_output(tmp_path, capsys):
    for fmt in ("json", "ndjson", "sarif", "html"):
        main(
            [
                "--log-level",
                "debug",
                "scan",
                CSV,
                "-w",
                "*",
                "--format",
                fmt,
                "--pretty",
                "--out",
                "r.out",
            ]
        )
        captured = capsys.readouterr()
        everything = (
            captured.out
            + captured.err
            + (tmp_path / "r.out").read_text(encoding="utf-8")
        )
        assert "ana@example.com" not in everything
        assert "select" in everything or fmt == "sarif"


def test_ndjson(capsys):
    main(["demo", "--format", "ndjson"])
    kinds = [json.loads(line)["type"] for line in capsys.readouterr().out.splitlines()]
    assert kinds[0] == "summary" and set(kinds) == {
        "summary",
        "team",
        "warehouse",
        "finding",
        "query",
    }


def test_sarif_has_what_github_requires(capsys):
    main(["demo", "--format", "sarif"])
    document = json.loads(capsys.readouterr().out)
    run = document["runs"][0]
    declared = {rule["id"] for rule in run["tool"]["driver"]["rules"]}
    assert document["version"] == "2.1.0" and run["results"]
    for result in run["results"]:
        assert result["ruleId"] in declared
        assert result["level"] in ("error", "warning", "note")
        assert result["message"]["text"]
        assert result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
    prints = [r["partialFingerprints"]["snowblame/v1"] for r in run["results"]]
    assert len(prints) == len(set(prints))


def test_html_escapes_everything(tmp_path):
    record = {
        "query_text": "select <script>alert(1)</script> from t",
        "user_name": "U",
        "warehouse_name": "WH",
        "credits": 5,
        "query_tag": '{"team": "<img src=x>"}',
    }
    Path("q.ndjson").write_text(json.dumps(record), encoding="utf-8")
    main(["scan", "q.ndjson", "-w", "*", "--format", "html", "--out", "r.html"])
    page = Path("r.html").read_text(encoding="utf-8")
    assert "<script" not in page and "<img" not in page and "&lt;img" in page


def test_pretty_survives_markup_in_names(capsys):
    record = {
        "query_text": "select 1", "user_name": "U", "warehouse_name": "WH", "credits": 5, "query_tag": "team=[/bold]x",
    }  # fmt: skip
    Path("q.ndjson").write_text(json.dumps(record), encoding="utf-8")
    assert main(["scan", "q.ndjson", "-w", "*", "--pretty"]) == 0
    assert "[/bold]x" in capsys.readouterr().out


def test_precedence_cli_env_toml(capsys, monkeypatch):
    Path("snowblame.toml").write_text(
        "warehouses = ['ML_WH']\ncredit_price_usd = 1", encoding="utf-8"
    )

    def scope(*args):
        main(["scan", CSV, *args])
        return json.loads(capsys.readouterr().out)["scope"]["warehouses"]

    assert scope() == ["ML_WH"]
    monkeypatch.setenv("SNOWBLAME_WAREHOUSES", "BI_WH ML_WH")
    assert scope() == ["BI_WH", "ML_WH"]
    assert scope("-w", "BI_WH") == ["BI_WH"]


def test_two_runs_are_byte_identical():
    for name in ("a.json", "b.json"):
        main(["demo", "--out", name])
    assert Path("a.json").read_bytes() == Path("b.json").read_bytes()


def test_audit_log_appends_without_sql():
    for _ in range(2):
        main(["--audit-log", "audit.jsonl", "scan", CSV, "-w", "*"])
    text = Path("audit.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    assert [e["event"] for e in events].count("scan.done") == 2
    assert events[-1]["exit_code"] == 2 and "select" not in text


def test_demo_write_then_scan_folder(capsys):
    assert main(["demo", "--write", "d"]) == 0
    assert main(["demo", "--write", "d"]) == 1  # no pisa archivos
    assert main(["scan", "d", "--config", "d/snowblame.toml"]) == 2


def test_suggested_rules_close_the_loop(tmp_path, capsys):
    """Pegar lo que propone `suggest-rules` reduce de verdad el gasto huérfano."""
    demo.write(tmp_path / "d")
    config = tmp_path / "d" / "snowblame.toml"
    assert main(["suggest-rules", "d", "-c", str(config), "--out", "rules.toml"]) == 0
    proposed = Path("rules.toml").read_text(encoding="utf-8")
    assert tomllib.loads(proposed)["teams"] == [
        {"team": "finance", "match": {"user": "SVC_TABLEAU", "role": "REPORTER"}}
    ]

    def orphan_pct():
        capsys.readouterr()
        main(["scan", "d", "-c", str(config)])
        return json.loads(capsys.readouterr().out)["totals"]["orphan_pct"]

    before = orphan_pct()
    config.write_text(
        config.read_text(encoding="utf-8") + "\n" + proposed, encoding="utf-8"
    )
    assert before > 35 and orphan_pct() < 5


def test_sql_command(capsys):
    args = [
        "sql",
        "-w",
        "etl_wh",
        "--start-date",
        "2026-11-01",
        "--end-date",
        "2026-12-01",
    ]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert "warehouse_name IN ('ETL_WH')" in out and out.rstrip().endswith(";")


# ------------------------------------------------------------------ pull


@pytest.fixture
def no_connection(monkeypatch):
    def explode(*args):
        raise AssertionError("no debía conectarse")

    monkeypatch.setattr(sf, "connect", explode)


def test_pull_is_dry_run_by_default(no_connection, capsys):
    assert main(PULL) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["mode"] == "dry-run"
    assert plan["worst_case_credits"] == 0.1833
    assert "query_history" in plan["sql"]["queries"]
    assert list(Path().iterdir()) == []


@pytest.mark.parametrize(
    "missing",
    [
        "--profile",
        "--region",
        "--warehouse",
        "--run-warehouse",
        "--start-date",
        "--end-date",
    ],
)
def test_pull_requires_explicit_scope(no_connection, missing):
    index = PULL.index(missing)
    assert main(PULL[:index] + PULL[index + 2 :]) == 1


@pytest.mark.parametrize(
    "extra", [["--max-credits", "0.1"], ["--run-warehouse-size", "LARGE"]]
)
def test_pull_aborts_over_budget(no_connection, extra):
    assert main([*PULL, *extra, "--execute", "--yes"]) == 1


def test_pull_asks_before_running(no_connection, monkeypatch):
    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.StringIO("n\n"))
    assert main([*PULL, "--execute"]) == 1


def test_pull_then_scan(monkeypatch, capsys):
    from test_snowflake_source import FakeCursor

    cursor = FakeCursor(queries=[("select 'SECRET'", "U", "ETL_WH", 5.0)])

    class Connection:
        closed = False

        def cursor(self):
            return cursor

        def close(self):
            self.closed = True

    connection = Connection()
    monkeypatch.setattr(sf, "connect", lambda *args: connection)
    assert main(["--audit-log", "audit.jsonl", *PULL, "--execute", "--yes"]) == 0
    assert connection.closed
    executed = [
        json.loads(line)
        for line in Path("audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [e["event"] for e in executed] == [
        "pull.plan",
        "pull.executed",
        "pull.executed",
    ]
    assert executed[1]["rows"] == 1 and executed[1]["sql_sha256"]

    capsys.readouterr()
    assert main(["scan", "snowblame-export", "-w", "ETL_WH"]) == 2
    report = capsys.readouterr().out
    assert json.loads(report)["warehouses"][0]["metered_credits"] == 9.5
    assert "SECRET" not in report
