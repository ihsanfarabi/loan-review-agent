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


def test_report_shows_where_the_time_goes(full):
    out, report = full
    rows = {r["stage"]: r for r in report["metrics"]["stages"]}
    assert list(rows) == ["ingest", "extract", "one extract call", "check", "write_memo", "total"]
    assert rows["total"]["count"] == 32 * 3
    assert rows["one extract call"]["count"] >= 3 * rows["extract"]["count"]
    assert rows["write_memo"]["count"] < rows["total"]["count"]  # auto-approved runs write no memo
    assert all(r["p50"] <= r["p95"] for r in rows.values())
    text = (out / "runs" / "t.md").read_text()
    assert "## Where the time goes" in text and "| one extract call |" in text


def test_stage_times_come_from_the_spans_of_one_case():
    from types import SimpleNamespace as NS

    def span(name, start, end, trace=1, **attributes):
        return NS(name=name, start_time=start * 10**9, end_time=end * 10**9, context=NS(trace_id=trace), attributes=attributes)

    spans = [
        span("node extract", 0, 3, **{"loan.node": "extract"}),
        span("extract payslip", 0, 2, **{"gen_ai.usage.output_tokens": 900}),
        span("extract statement", 0, 3, **{"gen_ai.usage.output_tokens": 1200}),
        span("node extract", 5, 6, **{"loan.node": "extract"}),  # again, after a re-upload
        span("node extract", 0, 9, trace=2, **{"loan.node": "extract"}),  # another case
        span("node await_analyst", 6, 7, **{"loan.node": "await_analyst"}),
    ]
    stages = evals_run.stage_times(spans, 1)
    assert stages == {"extract": 4.0, "extract_calls": [2.0, 3.0], "extract_tokens": [900, 1200], "memo_tokens": []}


def test_p95_formula():
    assert evals_run.p95([float(i) for i in range(1, 21)]) == 19.0
    assert evals_run.p95([3.0]) == 3.0
    assert math.isclose(summarize([])["p95_seconds"], 0)
    assert evals_run.percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0


# --- judge ---------------------------------------------------------------------------------------

import yaml  # noqa: E402

from evals import judge as judge_module  # noqa: E402
from evals.check_judge import check_judge, load_judge_cases  # noqa: E402
from evals.judge import JUDGE_MODEL, JudgeError, judge_memo  # noqa: E402
from loan_agent.memo import memo_facts  # noqa: E402
from tests.fakes import FakeChat, say  # noqa: E402


def answer(faithful, covers, reason="r", finish="stop"):
    return say(json.dumps({"reason": reason, "faithful": faithful, "covers_failed_checks": covers}), finish)


def test_judge_memo_reads_the_structured_answer():
    client = FakeChat(answer(True, False, "misses dsr"))
    verdict = judge_memo(client, {"amount": 1}, ["The amount is Rp1."])
    assert (verdict.faithful, verdict.covers_failed_checks, verdict.reason) == (True, False, "misses dsr")
    assert verdict.usage["cost_usd"] == 0.01
    call = client.calls[0]
    assert call["model"] == JUDGE_MODEL
    assert call["schema"] == judge_module.SCHEMA
    assert "Rp1." in call["content"]


def test_judge_memo_gives_the_policy_to_the_judge_as_reference():
    from pathlib import Path

    import loan_agent

    policy = (Path(loan_agent.__file__).parent / "policy.md").read_text()
    client = FakeChat(answer(True, True))
    judge_memo(client, {}, ["s"])
    system = client.calls[0]["system"]
    assert policy in system
    assert "35%" in system and "Rp10,000,000" in system
    assert "follows from a failed check" in system  # faithful: policy meaning of a failed check
    assert "counts as saying why it matters" in system  # coverage: what the check found is enough


def test_judge_memo_rejects_unusable_answers():
    with pytest.raises(JudgeError):
        judge_memo(FakeChat(answer(True, True, finish="length")), {}, [])
    with pytest.raises(JudgeError):
        judge_memo(FakeChat(say("not json"), say("not json")), {}, [])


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
    assert check_judge(FakeChat(*right))
    wrong = list(right)
    wrong[0] = answer(False, False)
    assert not check_judge(FakeChat(*wrong))


# --- fix round 1 ---------------------------------------------------------------------------------


def test_fake_run_never_writes_the_default_latest_json(tmp_path, monkeypatch):
    monkeypatch.setattr(evals_run, "HERE", tmp_path)  # stands in for the repo's evals/ folder
    main(["--fake", "--reps", "3", "--name", "d"])
    assert not (tmp_path / "results" / "latest.json").exists()
    assert (tmp_path / "runs" / "d.md").exists()


def test_records_and_latest_carry_the_mode(full):
    out, report = full
    assert report["mode"] == "fake"
    assert json.loads((out / "results" / "latest.json").read_text())["mode"] == "fake"
    log = out / report["log"]
    assert {json.loads(line)["mode"] for line in log.read_text().splitlines()} == {"fake"}


def test_export_refuses_a_fake_log_without_explicit_out(full, tmp_path):
    out, _ = full
    with pytest.raises(SystemExit, match="fake"):
        evals_run.export_recordings(out, tmp_path / "r.json", explicit_root=False)
    assert not (tmp_path / "r.json").exists()


def test_a_grading_crash_becomes_an_error_run(tmp_path, monkeypatch):
    def boom(*args):
        raise KeyError("failed")

    monkeypatch.setattr(evals_run, "grade", boom)
    report = main(["--fake", "--reps", "1", "--cases", "clean_small-1", "--name", "g", "--out", str(tmp_path)])
    assert report["errors"] == 1
    run = report["runs"][0]
    assert run["status"] == "error" and "KeyError" in run["error"] and not run["passed"]
    assert (tmp_path / "runs" / "g.md").exists()


def _log(tmp_path, runs):
    log = tmp_path / "results" / "runs" / "x.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("".join(json.dumps(r) + "\n" for r in runs))
    (tmp_path / "results" / "latest.json").write_text(json.dumps({"log": "results/runs/x.jsonl"}))


def _entry(tag):
    return {"kind": "payslip", "fields": {"tag": tag}, "usage": {}}


def test_export_prefers_passed_runs(tmp_path):
    def run(passed, status, tag, extra=()):
        recordings = {"extract": {"k": _entry(tag), **{e: _entry(tag) for e in extra}}, "memo": {}}
        return {"mode": "live", "status": status, "passed": passed, "recordings": recordings}

    _log(tmp_path, [
        run(False, "scored", "bad", extra=("only-failed",)),
        run(False, "error", "error-run", extra=("only-error",)),
        run(True, "scored", "good"),
    ])
    dest = tmp_path / "rec.json"
    evals_run.export_recordings(tmp_path, dest, explicit_root=False)
    extract = json.loads(dest.read_text())["extract"]
    assert extract["k"]["fields"]["tag"] == "good"
    assert extract["only-failed"]["fields"]["tag"] == "bad"
    assert "only-error" not in extract


def test_export_only_makes_no_model_calls(full, tmp_path, monkeypatch):
    out, _ = full
    def forbidden(*args, **kwargs):
        raise AssertionError("a model was used")

    monkeypatch.setattr(evals_run, "default_model", forbidden)
    monkeypatch.setattr(evals_run, "run_case", forbidden)
    monkeypatch.setattr(evals_run.synth, "make_cases", forbidden)
    (out / "recordings.json").unlink()
    assert main(["--export-recordings", "--out", str(out)]) == {}
    assert json.loads((out / "recordings.json").read_text())["extract"]


def test_judge_retries_once_on_invalid_output():
    client = FakeChat(say("not json"), answer(True, True))
    verdict = judge_memo(client, {}, ["s"])
    assert verdict.faithful and len(client.calls) == 2
    assert verdict.usage["cost_usd"] == 0.02
    client = FakeChat(say("not json"), say('{"reason": "r"}'), answer(True, True))
    with pytest.raises(JudgeError):
        judge_memo(client, {}, ["s"])
    assert len(client.calls) == 2
