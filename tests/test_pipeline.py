"""Generator, reports, evaluation, and one small end-to-end run."""

import csv

import openpyxl
import pandas as pd
import psycopg
import pytest

from aml.config import ROOT, load_config, rule_rows
from aml.evaluate import evaluate, score_rules
from aml.generate_data import generate
from aml.load import apply_rules, load
from aml.report import write_reports


@pytest.fixture
def small(pipe):
    pipe.cfg["data"].update(customers=250, accounts=500, transactions=16000)
    generate(pipe.cfg, pipe.path)
    return pipe.reload()


def test_same_seed_gives_the_same_files(pipe, tmp_path):
    pipe.cfg["data"].update(customers=250, accounts=500, transactions=16000)
    for name in ("a", "b"):
        generate(pipe.cfg, tmp_path / name)
    for file in (tmp_path / "a").iterdir():
        assert file.read_bytes() == (tmp_path / "b" / file.name).read_bytes()


def test_end_to_end(small):
    rules, checks = evaluate(small.conn, small.path)
    rules = rules.set_index("rule")
    assert rules.loc["R1 CTR", ["precision", "recall"]].tolist() == [1, 1]
    assert (rules["recall"] >= 0.6).all()
    assert (checks["found"] == checks["planted"]).all()


def test_reports(small, tmp_path):
    out = tmp_path / "out"
    counts = write_reports(small.conn, small.cfg, out)
    with (out / "ctr_report.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == counts["ctr"] > 0
    assert {
        "customer_id",
        "accounts",
        "period_start",
        "total_cash",
        "txn_count",
        "branches",
    } <= set(rows[0])
    assert any(r["filing_status"].startswith("BLOCKED") for r in rows)

    book = openpyxl.load_workbook(out / "alerts_workbook.xlsx")
    assert book.sheetnames == ["Summary", "Alerts", "Data quality"]
    assert book["Alerts"].max_row == counts["alerts"] + 1
    assert book["Summary"]["B5"].value.startswith("=COUNTIFS(")
    cached = openpyxl.load_workbook(out / "alerts_workbook.xlsx", data_only=True)["Summary"]
    assert cached["F10"].value == counts["alerts"]


def test_reports_with_no_alerts(pipe, tmp_path):
    assert write_reports(pipe.run().conn, pipe.cfg, tmp_path / "out") == {"ctr": 0, "alerts": 0}


def test_formula_in_a_name_stays_text(pipe, tmp_path):
    pipe.run(customers=[{"name": "=1+1"}], txns=[{"amount": "12000"}])
    write_reports(pipe.conn, pipe.cfg, tmp_path / "out")
    sheet = openpyxl.load_workbook(tmp_path / "out" / "alerts_workbook.xlsx")["Alerts"]
    assert (sheet["F2"].value, sheet["F2"].data_type) == ("=1+1", "s")
    assert "'=1+1" in (tmp_path / "out" / "ctr_report.csv").read_text(encoding="utf-8-sig")


def test_score_rules_arithmetic():
    truth = pd.DataFrame(
        {"customer_id": ["A", "B", "C"], "pattern": ["R2 Structuring"] * 2 + ["R5 Dormant"]}
    )
    alerts = pd.DataFrame({"customer_id": ["A", "C", "X"], "rule": ["R2 Structuring"] * 3})
    row = score_rules(truth, alerts).set_index("rule").loc["R2 Structuring"]
    assert (row["caught"], row["missed"], row["other_pattern"], row["false_positives"]) == (
        1,
        1,
        1,
        1,
    )
    assert (row["precision"], row["recall"]) == (1 / 3, 1 / 2)


def test_rules_never_read_the_answers():
    for path in (ROOT / "sql").glob("*.sql"):
        assert "truth" not in path.read_text().lower()


def test_missing_threshold_is_an_error_not_a_silent_pass(pipe):
    pipe.run(txns=[{}])
    pipe.conn.execute("DELETE FROM aml.rule_config WHERE key = 'r2.min_count'")
    with pytest.raises(psycopg.errors.RaiseException, match="r2.min_count"):
        apply_rules(pipe.conn)


@pytest.mark.parametrize("profile", ["US", "IN"])
def test_every_threshold_used_in_sql_exists_in_the_config(profile):
    import re

    keys = {k for k, _ in rule_rows(load_config(profile))}
    sql = "".join(p.read_text() for p in (ROOT / "sql").glob("*.sql"))
    used = set(re.findall(r"cfg(?:_text)?\('([^']+)'\)", sql))
    assert used <= keys


def test_failed_load_changes_nothing(pipe):
    pipe.run(txns=[{}])
    pipe.conn.commit()
    (pipe.path / "accounts.csv").unlink()
    with pytest.raises(FileNotFoundError):
        load(pipe.conn, pipe.cfg, pipe.path)
    assert pipe.rows("SELECT count(*) FROM aml.customers") == [(1,)]


def test_ctr_deadline(pipe, tmp_path):
    """As-of date 2026-12-28: one report is late, one is due in 3 days, one has time."""
    days = ("2026-10-07", "2026-12-16", "2026-12-23")
    pipe.run(txns=[{"ts": f"{day} 10:00:00", "amount": "12000"} for day in days])
    write_reports(pipe.conn, pipe.cfg, tmp_path / "out")
    with (tmp_path / "out" / "ctr_report.csv").open(encoding="utf-8-sig") as f:
        assert [r["deadline"] for r in csv.DictReader(f)] == ["PAST DUE", "Due soon", "On time"]
