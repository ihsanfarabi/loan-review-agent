import json
import math

import pytest

from evals import run as evals_run
from evals.run import is_complete, main, summarize
from loan_agent import synth
from loan_agent.model import RecordedModel

CASES = {t.case_id: t for t in synth.make_cases()}


@pytest.fixture(scope="module")
def full(tmp_path_factory):
    out = tmp_path_factory.mktemp("full")
    report = main(["--fake", "--reps", "3", "--name", "t", "--out", str(out), "--export-recordings"])
    return out, report


def test_fake_run_meets_targets(full):
    out, report = full
    m = report["metrics"]
    assert report["runs_total"] == 32 * 3 and report["errors"] == 0
    assert m["critical_field_accuracy"] >= 0.97
    assert m["quotes_ok_rate"] == 1.0
    assert m["wrong_auto_approvals"] == 0
    assert m["route_accuracy"] == 1.0
    assert m["planted_detected"] >= 0.95
    assert m["false_flag_rate"] <= 0.05
    assert m["unsupported_memo_sentences"] == 0
    assert m["judge"] is None
    assert m["cost_per_application"] == 0
    assert m["p95_seconds"] >= 0
    text = (out / "runs" / "t.md").read_text()
    assert "| Measure | Result | Target |" in text
    assert "not run (fake)" in text
    for target in ("≥ 97%", "100%", "0 (critical)", "≥ 95%", "≤ 5%", "≥ 90%", "≤ US$0.01", "≤ 30 seconds"):
        assert target in text
    assert len(list((out / "results" / "runs").glob("*.jsonl"))) == 1


def test_latest_json_only_when_complete(full, tmp_path):
    out, _ = full
    assert json.loads((out / "results" / "latest.json").read_text())["reps"] == 3
    small = tmp_path / "small"
    main(["--fake", "--reps", "1", "--cases", "clean_small-1,two_payslips-1", "--name", "s", "--out", str(small)])
    assert not (small / "results" / "latest.json").exists()
    assert (small / "runs" / "s.md").exists()
    two = tmp_path / "two"
    main(["--fake", "--reps", "2", "--name", "s", "--out", str(two)])
    assert not (two / "results" / "latest.json").exists()
    runs = [{}] * 10
    assert is_complete(None, 3, {"errors": 1, "runs": runs})
    assert not is_complete(None, 3, {"errors": 2, "runs": runs})
    assert not is_complete(["a"], 3, {"errors": 0, "runs": runs})
    assert not is_complete(None, 2, {"errors": 0, "runs": runs})


def test_report_is_never_overwritten(tmp_path):
    main(["--fake", "--reps", "1", "--cases", "clean_small-1", "--name", "r", "--out", str(tmp_path)])
    with pytest.raises(SystemExit):
        main(["--fake", "--reps", "1", "--cases", "clean_small-1", "--name", "r", "--out", str(tmp_path)])


def test_export_recordings_roundtrip(full, tmp_path):
    out, _ = full
    path = out / "recordings.json"
    data = json.loads(path.read_text())
    assert data["extract"] and data["memo"]
    entry = next(iter(data["extract"].values()))
    assert set(entry) == {"kind", "fields", "usage"}
    assert set(next(iter(data["memo"].values()))) == {"memo", "usage"}
    for case_id, truth in CASES.items():
        result = evals_run.run_case(truth, 1, lambda t, docs: RecordedModel(path))
        assert result["status"] == "scored", (case_id, result["error"])
        assert result["route"] == truth.expected_route, case_id
        assert result["passed"], (case_id, result["critical"], result["failures"])


def test_p95_formula():
    assert evals_run.p95([float(i) for i in range(1, 21)]) == 19.0
    assert evals_run.p95([3.0]) == 3.0
    assert math.isclose(summarize([])["p95_seconds"], 0)


# --- judge ---------------------------------------------------------------------------------------

import yaml  # noqa: E402

from evals.check_judge import check_judge, load_judge_cases  # noqa: E402
from evals.judge import JUDGE_MODEL, JudgeError, judge_memo  # noqa: E402
from loan_agent.memo import memo_facts  # noqa: E402
from tests.fakes import FakeAnthropic, say  # noqa: E402


def answer(faithful, covers, reason="r"):
    return say(json.dumps({"reason": reason, "faithful": faithful, "covers_failed_checks": covers}))


def test_judge_memo_reads_the_structured_answer():
    client = FakeAnthropic(answer(True, False, "misses dsr"))
    verdict = judge_memo(client, {"amount": 1}, ["The amount is Rp1."])
    assert (verdict.faithful, verdict.covers_failed_checks, verdict.reason) == (True, False, "misses dsr")
    assert verdict.usage["cost_usd"] == 0.01
    call = client.calls[0]
    assert call["model"] == JUDGE_MODEL
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert "Rp1." in call["messages"][0]["content"]


def test_judge_memo_rejects_unusable_answers():
    stopped = answer(True, True)
    stopped.stop_reason = "max_tokens"
    with pytest.raises(JudgeError):
        judge_memo(FakeAnthropic(stopped), {}, [])
    with pytest.raises(JudgeError):
        judge_memo(FakeAnthropic(say("not json")), {}, [])


def test_judge_cases_are_balanced_and_use_real_facts():
    cases = load_judge_cases()
    assert len(cases) == 10 and [c["label"] for c in cases].count("good") == 5
    app, payslips, statement, _ = synth.truth_inputs(CASES["hidden_installment-1"])
    from loan_agent import rules

    keys = set(memo_facts(app, rules.run_checks(app, payslips, statement, [], []), payslips, statement))
    assert all(set(c["facts"]) == keys and c["sentences"] for c in cases)
    assert yaml.safe_load((evals_run.HERE / "judge_cases.yaml").read_text())


def test_check_judge_passes_only_when_every_memo_is_labelled_right():
    cases = load_judge_cases()
    right = [answer(c["label"] == "good", c["label"] == "good") for c in cases]
    assert check_judge(FakeAnthropic(*right))
    wrong = list(right)
    wrong[0] = answer(False, False)
    assert not check_judge(FakeAnthropic(*wrong))
