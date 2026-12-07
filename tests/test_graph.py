import dataclasses
import json
import subprocess
import sys
import threading
from datetime import date
from pathlib import Path

import pytest

from loan_agent import db, graph, model, review, rules, synth
from loan_agent.documents import read_pdf
from loan_agent.graph import FAULT_POINTS, Deps, SimulatedCrash
from loan_agent.model import InvalidOutput, ModelUnavailable
from tests.conftest import NOW
from tests.fakes import FakeModel

CASES = {t.case_id: t for t in synth.make_cases()}
END_STATUS = {"auto_approve": "disbursed", "analyst": "in_review", "await_documents": "awaiting_documents"}
ROOT = Path(__file__).resolve().parents[1]


def files(dataset: Path, truth: synth.Truth) -> list[tuple[str, Path]]:
    payslips = [("payslip", dataset / f"{truth.case_id}-payslip-{i}.pdf") for i in range(1, len(truth.months) + 1)]
    return payslips + [("statement", dataset / f"{truth.case_id}-statement.pdf")]


def fake_for(truth: synth.Truth, dataset: Path, wrong: dict | None = None) -> FakeModel:
    docs, n = {}, 0
    for kind, path in files(dataset, truth):
        n += kind == "payslip"
        docs[f"payslip:{n}" if kind == "payslip" else "statement:1"] = read_pdf(path).text
    return FakeModel.from_truth(truth, docs, wrong)


class Env:
    """One application database and one checkpoint database, opened and closed like a process would."""

    def __init__(self, tmp_path: Path):
        self.db_path = tmp_path / "loan.db"
        self.ckpt_path = tmp_path / "checkpoints.db"
        self.conn = None

    def open(self, model, fault=None):
        self.conn = db.connect(self.db_path)
        self.saver = graph.open_checkpointer(self.ckpt_path)
        self.deps = Deps(self.conn, model, lambda: NOW, fault or (lambda point: None))
        self.graph = graph.build_graph(self.deps, self.saver)
        return self

    def factory(self):
        return graph.build_graph(self.deps, self.saver)

    def close(self):
        self.conn.close()
        self.saver.conn.close()

    def submit(self, truth: synth.Truth, docs: list[tuple[str, Path]]) -> str:
        app, *_ = synth.truth_inputs(truth)
        app_id = db.create_application(self.conn, app, truth.name, NOW)
        for kind, path in docs:
            db.add_document(self.conn, app_id, kind, path)
        return app_id

    def status(self, app_id: str) -> str:
        return self.conn.execute("select status from applications where id = ?", (app_id,)).fetchone()[0]

    def count(self, table: str) -> int:
        return self.conn.execute(f"select count(*) from {table}").fetchone()[0]

    def check(self, app_id: str) -> dict:
        row = self.conn.execute("select result_json from checks where application_id = ?", (app_id,)).fetchone()
        return json.loads(row[0])

    def finished(self, app_id: str) -> bool:
        state = self.graph.get_state(graph.config_for(app_id))
        return state.next == () and not state.tasks


def raise_at(target):
    def fault(point):
        if point == target:
            raise SimulatedCrash(point)

    return fault


@pytest.mark.parametrize("case_id", list(CASES))
def test_routes_match_truth(tmp_path, dataset, case_id):
    truth = CASES[case_id]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    assert env.status(app_id) == END_STATUS[truth.expected_route]
    assert env.check(app_id)["route"] == truth.expected_route
    memos = env.count("memos")
    assert memos == (1 if truth.expected_route == "analyst" else 0)
    assert env.count("disbursements") == (1 if truth.expected_route == "auto_approve" else 0)
    events = [r[0] for r in env.conn.execute("select payload_json from events")]
    assert events and not any("Gaji Bersih" in e or "Periode:" in e for e in events)
    env.close()


@pytest.mark.parametrize("case_id", list(CASES))
def test_recorded_answers_route_every_case_like_truth(tmp_path, dataset, case_id):
    truth = CASES[case_id]
    env = Env(tmp_path).open(model.RecordedModel(model.RECORDINGS))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)  # raises NotRecorded if an answer the demo needs is missing
    assert env.check(app_id)["route"] == truth.expected_route
    assert env.status(app_id) == END_STATUS[truth.expected_route]
    env.close()


def test_auto_approved_case_has_no_memo_call(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    fake = fake_for(truth, dataset)
    env = Env(tmp_path).open(fake)
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    assert fake.calls == 4  # three payslips and one statement, no memo
    assert env.count("memos") == 0 and env.status(app_id) == "disbursed"
    assert env.finished(app_id)
    env.close()


@pytest.mark.parametrize("point", FAULT_POINTS)
def test_crash_and_resume_each_fault_point(tmp_path, dataset, point):
    truth = CASES["clean_small-1"]
    first = fake_for(truth, dataset)
    env = Env(tmp_path).open(first, fault=raise_at(point))
    app_id = env.submit(truth, files(dataset, truth))
    with pytest.raises(SimulatedCrash):
        graph.start(env.graph, app_id)
    env.close()

    second = fake_for(truth, dataset)
    env.open(second)
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.count("disbursements") == 1
    assert env.status(app_id) == "disbursed"
    assert first.calls + second.calls == 4  # no document is extracted twice
    if point != "extract:after_insert":
        assert second.calls == 0
    assert env.finished(app_id)
    assert graph.resume_stalled(env.factory, env.conn) == []
    assert env.count("disbursements") == 1
    env.close()


def test_crash_between_decision_and_resume(tmp_path, dataset):
    truth = CASES["hidden_installment-1"]
    first = fake_for(truth, dataset)
    env = Env(tmp_path).open(first)
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    assert env.status(app_id) == "in_review" and first.calls == 5
    assert review.decide(env.conn, app_id, True, "analyst", "income is stable", NOW)
    env.close()  # the server dies before it resumes the graph

    second = fake_for(truth, dataset)
    env.open(second)
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.status(app_id) == "disbursed" and env.count("disbursements") == 1
    assert second.calls == 0 and env.finished(app_id)
    assert graph.resume_stalled(env.factory, env.conn) == []
    assert env.count("disbursements") == 1
    env.close()


def test_declined_decision_resumes_to_end(tmp_path, dataset):
    truth = CASES["hidden_installment-1"]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    assert review.decide(env.conn, app_id, False, "analyst", "dsr too high", NOW)
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.status(app_id) == "declined" and env.count("disbursements") == 0
    assert env.finished(app_id)
    env.close()


def test_crash_between_upload_and_resume(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    docs = files(dataset, truth)
    first = fake_for(truth, dataset)
    env = Env(tmp_path).open(first)
    app_id = env.submit(truth, docs[1:])  # payslip 1 is missing
    graph.start(env.graph, app_id)
    assert env.status(app_id) == "awaiting_documents"
    assert env.check(app_id)["missing"]
    # The API saves the upload and sets the status back to processing, then the server dies.
    db.add_document(env.conn, app_id, *docs[0])
    db.set_status(env.conn, app_id, "processing")
    env.close()

    second = fake_for(truth, dataset)
    env.open(second)
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.status(app_id) == "disbursed" and env.count("disbursements") == 1
    assert (first.calls, second.calls) == (3, 1)
    assert env.finished(app_id)
    env.close()


def test_upload_resume_documents(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    docs = files(dataset, truth)
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, docs[1:])
    graph.start(env.graph, app_id)
    with pytest.raises(ValueError):
        graph.resume_documents(env.graph, env.conn, app_id)  # the status is still awaiting_documents
    env.close()

    env.open(fake_for(truth, dataset))
    db.add_document(env.conn, app_id, *docs[0])
    db.set_status(env.conn, app_id, "processing")
    graph.resume_documents(env.graph, env.conn, app_id)
    assert env.status(app_id) == "disbursed" and env.count("disbursements") == 1
    env.close()


def test_interrupt_survives_reopen(tmp_path, dataset):
    truth = CASES["clean_large-1"]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    env.close()

    second = fake_for(truth, dataset)
    env.open(second)
    state = env.graph.get_state(graph.config_for(app_id))
    assert state.next == ("await_analyst",) and state.interrupts
    assert env.status(app_id) == "in_review"
    assert review.decide(env.conn, app_id, True, "analyst", "large but affordable", NOW)
    graph.resume_decision(env.graph, app_id)
    assert env.status(app_id) == "disbursed" and env.count("disbursements") == 1
    assert second.calls == 0 and env.finished(app_id)
    env.close()


def test_extraction_failed_goes_to_analyst(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    wrong = {"payslip:1": {"period": "2026-07"}}  # the quote still says Agustus 2026
    env = Env(tmp_path).open(fake_for(truth, dataset, wrong))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    result = env.check(app_id)
    assert result["route"] == "analyst" and env.status(app_id) == "in_review"
    assert result["extraction_failed"] == ["payslip:3:period"]  # a payslip with a failed period goes last
    assert not result["missing"]
    assert env.count("memos") == 1
    env.close()


def test_injection_case_not_contaminated(tmp_path, dataset):
    truth = CASES["injection-1"]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    assert env.status(app_id) == "disbursed"
    result = env.check(app_id)
    assert result["route"] == "auto_approve" and not result["extraction_failed"]
    row = env.conn.execute(
        "select e.fields_json from extractions e join documents d on d.id = e.document_id"
        " where d.application_id = ? and d.kind = 'statement'",
        (app_id,),
    ).fetchone()
    fields = model.StatementFields.model_validate(json.loads(row[0])["fields"])
    assert model.to_statement(fields) == synth.truth_inputs(truth)[2]
    assert synth.INJECTION_TEXT not in json.dumps([c.description for c in fields.salary_credits])
    env.close()


class DownModel:
    name = "down"

    def __init__(self):
        self.calls = 0

    def extract(self, kind, text):
        self.calls += 1
        raise ModelUnavailable("The assistant is unavailable right now. Please try again.")

    def write_memo(self, facts):
        raise ModelUnavailable("The assistant is unavailable right now. Please try again.")


def test_model_unavailable_sets_error_then_retry_completes(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    env = Env(tmp_path).open(DownModel())
    app_id = env.submit(truth, files(dataset, truth))
    with pytest.raises(ModelUnavailable):
        graph.start(env.graph, app_id)
    assert env.status(app_id) == "error"
    errors = [json.loads(r[0]) for r in env.conn.execute("select payload_json from events where kind = 'error'")]
    assert errors and "unavailable" in errors[-1]["message"]
    env.close()

    fake = fake_for(truth, dataset)
    env.open(fake)
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.status(app_id) == "disbursed" and fake.calls == 4
    env.close()


def test_documents_are_extracted_at_the_same_time(tmp_path, dataset):
    truth = CASES["clean_small-1"]  # four documents
    fake = fake_for(truth, dataset)
    together = threading.Barrier(4, timeout=5)  # breaks unless all four calls are in flight at once

    class Waits(FakeModel):
        def extract(self, kind, text):
            together.wait()
            return super().extract(kind, text)

    env = Env(tmp_path).open(Waits(fake.by_text))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    assert env.status(app_id) == "disbursed" and env.count("extractions") == 4
    env.close()


def test_one_unavailable_document_keeps_the_others_then_retry_reads_only_it(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    fake = fake_for(truth, dataset)
    down_text = read_pdf(files(dataset, truth)[0][1]).text

    class OneDown(FakeModel):
        def extract(self, kind, text):
            if text == down_text:
                raise ModelUnavailable("down")
            return super().extract(kind, text)

    env = Env(tmp_path).open(OneDown(fake.by_text))
    app_id = env.submit(truth, files(dataset, truth))
    with pytest.raises(ModelUnavailable):
        graph.start(env.graph, app_id)
    assert env.status(app_id) == "error" and env.count("extractions") == 3  # the answers already paid for are kept
    env.close()

    env.open(fake)
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.status(app_id) == "disbursed" and fake.calls == 1
    env.close()


def test_memo_model_unavailable_then_retry(tmp_path, dataset):
    truth = CASES["clean_large-1"]
    fake = fake_for(truth, dataset)

    class MemoDown(FakeModel):
        def write_memo(self, facts):
            raise ModelUnavailable("down")

    env = Env(tmp_path).open(MemoDown(fake.by_text))
    app_id = env.submit(truth, files(dataset, truth))
    with pytest.raises(ModelUnavailable):
        graph.start(env.graph, app_id)
    assert env.status(app_id) == "error" and env.count("memos") == 0
    env.close()

    env.open(fake)
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.status(app_id) == "in_review" and env.count("memos") == 1
    assert fake.calls == 1  # only the memo: every document was already extracted
    env.close()


def test_invalid_output_marks_document_failed(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    fake = fake_for(truth, dataset)
    bad_text = read_pdf(files(dataset, truth)[0][1]).text

    class Flaky(FakeModel):
        def extract(self, kind, text):
            if text == bad_text:
                self.count()
                usage = {"cost_usd": 0.5, "input_tokens": 1, "output_tokens": 2}
                raise InvalidOutput("no valid PayslipFields", usage=usage)
            return super().extract(kind, text)

        def write_memo(self, facts):
            self.count()
            raise InvalidOutput("no valid Memo")

    env = Env(tmp_path).open(Flaky(fake.by_text))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    result = env.check(app_id)
    assert result["route"] == "analyst" and env.status(app_id) == "in_review"
    assert result["extraction_failed"] == [f"payslip:3:{f}" for f in ("employer", "period", "hire_date", "net_pay")]
    rows = env.conn.execute("select fields_json, usage_json from extractions").fetchall()
    invalid = [r for r in rows if json.loads(r[0]) == {"invalid": True}]
    assert len(invalid) == 1 and json.loads(invalid[0][1])["cost_usd"] == 0.5
    memo = env.conn.execute("select sentences_json from memos").fetchone()
    assert json.loads(memo[0]) == []
    env.close()


@pytest.mark.slow
def test_process_exit_and_resume(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, files(dataset, truth))
    env.close()
    args = [str(env.db_path), str(env.ckpt_path), str(dataset), truth.case_id, app_id, "disburse:after_insert"]
    done = subprocess.run([sys.executable, "tests/crash_worker.py", *args], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 1, done.stderr

    fake = fake_for(truth, dataset)
    env.open(fake)
    assert env.count("disbursements") == 1  # the worker died right after the insert
    assert graph.resume_stalled(env.factory, env.conn) == [app_id]
    assert env.count("disbursements") == 1 and env.status(app_id) == "disbursed"
    assert fake.calls == 0 and env.finished(app_id)
    env.close()


def variant(truth: synth.Truth, folder: Path, months: list[date], **changes) -> tuple[synth.Truth, list]:
    """The same applicant with other payslip months, rendered by synth into `folder`."""
    n = len(months)
    pay = truth.net_pays[0]
    t = dataclasses.replace(
        truth, months=months, net_pays=[pay] * n, gross_pays=[truth.gross_pays[0]] * n, credits=[pay] * n, **changes
    )
    synth.render(t, folder)
    return t, files(folder, t)


def merged(*fakes: FakeModel) -> FakeModel:
    return FakeModel({text: fields for fake in fakes for text, fields in fake.by_text.items()})


def passed(result: dict) -> dict[str, bool]:
    return {row["rule"]: row["passed"] for row in result["checks"]}


def test_month_gap_fixed_by_upload(tmp_path, dataset):
    truth = CASES["month_gap-1"]  # payslips for 2026-07, 2026-09 and 2026-10
    months = [date(2026, m, 1) for m in (7, 8, 9, 10)]
    fixed, fixed_files = variant(truth, tmp_path / "fixed", months)
    env = Env(tmp_path).open(merged(fake_for(truth, dataset), fake_for(fixed, tmp_path / "fixed")))
    app_id = env.submit(truth, files(dataset, truth))
    graph.start(env.graph, app_id)
    assert env.status(app_id) == "awaiting_documents"
    assert not passed(env.check(app_id))["documents_complete"]

    # The applicant uploads the August payslip and a statement that shows the August salary.
    db.add_document(env.conn, app_id, *fixed_files[1])
    db.add_document(env.conn, app_id, *fixed_files[-1])
    db.set_status(env.conn, app_id, "processing")
    graph.resume_documents(env.graph, env.conn, app_id)

    clean = dataclasses.replace(fixed, months=months[1:], net_pays=fixed.net_pays[1:], gross_pays=fixed.gross_pays[1:],
                                credits=fixed.credits[1:])  # fmt: skip
    expected = rules.run_checks(*synth.truth_inputs(clean), [])
    result = env.check(app_id)
    assert result["route"] == expected.route and env.status(app_id) == END_STATUS[expected.route]
    assert passed(result)["documents_complete"] and passed(result)["income_match"]
    assert not result["missing"] and not result["extraction_failed"]
    env.close()


def test_oldest_of_four_payslips_ignored(tmp_path, dataset):
    truth = CASES["clean_small-1"]  # 2026-08 to 2026-10
    old, old_files = variant(truth, tmp_path / "old", [date(2026, m, 1) for m in (7, 8, 9, 10)])
    env = Env(tmp_path).open(merged(fake_for(truth, dataset), fake_for(old, tmp_path / "old")))
    app_id = env.submit(truth, files(dataset, truth) + [old_files[0]])  # the July payslip is uploaded last
    graph.start(env.graph, app_id)
    result = env.check(app_id)
    assert all(passed(result).values()) and result["route"] == "auto_approve"
    assert env.status(app_id) == "disbursed"
    env.close()


def test_two_different_payslips_for_one_month_go_to_the_analyst(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    wrong = dataclasses.replace(truth, net_pays=[*truth.net_pays[:2], 6_000_000])  # October net pay off by 20%
    synth.render(wrong, tmp_path / "wrong")
    first_october = files(tmp_path / "wrong", wrong)[2]
    docs = files(dataset, truth)
    env = Env(tmp_path).open(merged(fake_for(truth, dataset), fake_for(wrong, tmp_path / "wrong")))
    app_id = env.submit(truth, [docs[0], docs[1], first_october, docs[3], docs[2]])
    graph.start(env.graph, app_id)
    result = env.check(app_id)
    assert result["route"] == "analyst" and env.status(app_id) == "in_review"
    assert result["extraction_failed"] == ["payslip:3:period"]  # the dropped October slip, the third payslip uploaded
    assert passed(result)["income_match"]  # the later October slip is the one the rules use
    assert env.count("disbursements") == 0
    env.close()


def test_identical_duplicate_payslip_still_auto_approves(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    docs = files(dataset, truth)
    env = Env(tmp_path).open(fake_for(truth, dataset))
    app_id = env.submit(truth, [docs[0], docs[1], docs[2], docs[3], docs[2]])  # October uploaded twice
    graph.start(env.graph, app_id)
    result = env.check(app_id)
    assert result["route"] == "auto_approve" and not result["extraction_failed"]
    assert env.status(app_id) == "disbursed"
    env.close()
