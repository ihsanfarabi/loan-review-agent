import dataclasses
import json

import pytest

from evals.grade import Grade, grade, play, prepare
from loan_agent import synth
from tests.fakes import FakeModel

CASES = {t.case_id: t for t in synth.make_cases()}


def run(tmp_path, truth):
    conn, app_id, docs = prepare(truth, tmp_path)
    play(conn, app_id, FakeModel.from_truth(truth, docs), tmp_path)
    return conn, app_id


def test_grade_clean_case_passes(tmp_path):
    truth = CASES["clean_small-1"]
    conn, app_id = run(tmp_path, truth)
    g = grade(truth, conn, app_id)
    assert g.passed and g.route_ok and g.critical == [] and g.failures == []
    assert g.fields_total == g.fields_correct > 0
    assert g.quotes_total == g.quotes_ok > 0
    assert g.planted_flagged is None and g.false_flag is False
    assert g.unsupported_memo_sentences == 0


def test_grade_detects_wrong_auto_approval_as_critical(tmp_path):
    truth = CASES["clean_small-1"]
    conn, app_id = run(tmp_path, truth)  # the system auto-approves this case
    g = grade(dataclasses.replace(truth, expected_route="analyst"), conn, app_id)
    assert not g.route_ok and not g.passed
    assert any("auto-approval" in c for c in g.critical)


def test_grade_field_accuracy(tmp_path):
    truth = CASES["clean_small-1"]
    conn, app_id = run(tmp_path, truth)
    base = grade(truth, conn, app_id)
    row = conn.execute(
        "select e.document_id, e.fields_json from extractions e join documents d on d.id = e.document_id"
        " where d.kind = 'payslip' order by d.rowid limit 1"
    ).fetchone()
    stored = json.loads(row["fields_json"])
    stored["fields"]["net_pay"]["value"] += 1
    conn.execute("update extractions set fields_json = ? where document_id = ?", (json.dumps(stored), row["document_id"]))
    g = grade(truth, conn, app_id)
    assert g.fields_total == base.fields_total
    assert g.fields_correct == base.fields_correct - 1
    assert any("net_pay" in c for c in g.critical)


def test_grade_flags_planted_and_false_flags(tmp_path):
    planted = CASES["hidden_installment-1"]
    conn, app_id = run(tmp_path, planted)
    g = grade(planted, conn, app_id)
    assert g.passed and g.planted_flagged is True and g.false_flag is None
    clean = CASES["clean_small-1"]
    conn, app_id = run(tmp_path / "x", clean) if (tmp_path / "x").mkdir() is None else None
    g = grade(dataclasses.replace(clean, expected_failed=["dsr"]), conn, app_id)
    assert g.planted_flagged is False


def test_grade_counts_failed_quote_checks(tmp_path):
    truth = CASES["clean_small-1"]
    conn, app_id, docs = prepare(truth, tmp_path)
    model = FakeModel.from_truth(truth, docs, wrong={"payslip:1": {"net_pay": 1_234_567}})
    play(conn, app_id, model, tmp_path)
    g = grade(truth, conn, app_id)
    assert g.quotes_ok == g.quotes_total - 1
    assert g.fields_correct < g.fields_total
    assert not g.passed


def test_grade_without_checks_row_is_a_failure(tmp_path):
    truth = CASES["clean_small-1"]
    conn, app_id, _ = prepare(truth, tmp_path)  # never played
    g = grade(truth, conn, app_id)
    assert isinstance(g, Grade) and not g.route_ok and not g.passed


@pytest.mark.parametrize("case_id", ["image_only-1", "injection-1"])
def test_grade_special_cases_pass(tmp_path, case_id):
    truth = CASES[case_id]
    conn, app_id = run(tmp_path, truth)
    g = grade(truth, conn, app_id)
    assert g.passed, (g.critical, g.failures)
