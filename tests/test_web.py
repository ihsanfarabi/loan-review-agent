from concurrent.futures import Executor, Future
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loan_agent import db, synth
from loan_agent.model import NOT_RECORDED, RecordedModel
from loan_agent.web import create_app
from tests.conftest import NOW
from tests.fakes import FakeModel
from tests.test_graph import CASES, fake_for, files


class SyncExecutor(Executor):
    """Runs every job in the calling thread so tests see the finished state."""

    def __init__(self):
        self.submitted = 0

    def submit(self, fn, /, *args, **kwargs):
        self.submitted += 1
        future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as error:
            future.set_exception(error)
        return future


class IdleExecutor(SyncExecutor):
    """Counts jobs but never runs them, so applications stay in processing."""

    def submit(self, fn, /, *args, **kwargs):
        self.submitted += 1
        return Future()


def merged(dataset, *case_ids) -> FakeModel:
    by_text = {}
    for case_id in case_ids:
        by_text.update(fake_for(CASES[case_id], dataset).by_text)
    return FakeModel(by_text)


def make(tmp_path, model, executor=None):
    executor = executor or SyncExecutor()
    app = create_app(tmp_path / "loan.db", tmp_path / "ckpt.db", tmp_path / "uploads", model, executor=executor, now=lambda: NOW)
    return app, TestClient(app), executor


def form(truth: synth.Truth) -> dict:
    return {
        "name": truth.name,
        "employer": truth.employer_declared or truth.employer,
        "amount": truth.amount,
        "tenor": truth.tenor,
        "declared_installments": truth.declared_installments,
    }


def pdfs(items: list[tuple[str, object]]) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [(field, (path.name, path.read_bytes(), "application/pdf")) for field, path in items]


def upload_fields(dataset, truth, skip: tuple[int, ...] = ()) -> list:
    out = []
    for i, (kind, path) in enumerate(files(dataset, truth), 1):
        if i not in skip:
            out.append(("payslips" if kind == "payslip" else "statement", path))
    return pdfs(out)


def status(client, app_id) -> dict:
    response = client.get(f"/api/applications/{app_id}")
    assert response.status_code == 200
    return response.json()


def test_demo_example_a_disbursed(tmp_path, dataset):
    app, client, _ = make(tmp_path, merged(dataset, "clean_small-1"))
    response = client.post("/api/demo/clean_small-1")
    assert response.status_code == 202
    body = status(client, response.json()["id"])
    assert body["status"] == "disbursed"
    assert body["decision"]["by"] == "system" and body["model_mode"] == "live"
    assert all(row["passed"] for row in body["checks"])
    assert body["fields"] and all(f["quote"] for f in body["fields"] if f["value"] is not None)
    assert client.get("/api/queue").json() == []
    assert client.post("/api/demo/nope-1").status_code == 404


def test_demo_example_b_in_queue_then_approve(tmp_path, dataset):
    app, client, executor = make(tmp_path, merged(dataset, "clean_large-1"))
    app_id = client.post("/api/demo/clean_large-1").json()["id"]
    body = status(client, app_id)
    assert body["status"] == "in_review" and body["memo"]["kept"]
    assert [q["id"] for q in client.get("/api/queue").json()] == [app_id]
    response = client.post(f"/api/applications/{app_id}/decision", json={"approve": True, "note": "ok"})
    assert response.status_code == 200
    body = status(client, app_id)
    assert body["status"] == "disbursed" and body["decision"]["by"] == "analyst"
    assert client.get("/api/queue").json() == []


def test_second_decision_409(tmp_path, dataset):
    app, client, executor = make(tmp_path, merged(dataset, "clean_large-1"))
    app_id = client.post("/api/demo/clean_large-1").json()["id"]
    url = f"/api/applications/{app_id}/decision"
    assert client.post(url, json={"approve": True, "note": ""}).status_code == 200
    submitted = executor.submitted
    assert client.post(url, json={"approve": False, "note": ""}).status_code == 409
    assert executor.submitted == submitted
    conn = db.connect(tmp_path / "loan.db")
    assert conn.execute("select count(*) from disbursements").fetchone()[0] == 1
    assert conn.execute("select decision from decisions").fetchone()[0] == "approved"


def test_decision_before_in_review_409(tmp_path, dataset):
    app, client, executor = make(tmp_path, merged(dataset, "clean_small-1"))
    truth = CASES["clean_small-1"]
    app_id = client.post("/api/applications", data=form(truth), files=upload_fields(dataset, truth, skip=(3,))).json()["id"]
    assert status(client, app_id)["status"] == "awaiting_documents"
    submitted = executor.submitted
    response = client.post(f"/api/applications/{app_id}/decision", json={"approve": True, "note": ""})
    assert response.status_code == 409
    assert executor.submitted == submitted
    assert client.post("/api/applications/APP-NOPE/decision", json={"approve": True, "note": ""}).status_code == 404
    conn = db.connect(tmp_path / "loan.db")
    assert conn.execute("select count(*) from decisions").fetchone()[0] == 0


def test_upload_when_not_awaiting_409(tmp_path, dataset):
    app, client, executor = make(tmp_path, merged(dataset, "clean_small-1"))
    truth = CASES["clean_small-1"]
    app_id = client.post("/api/demo/clean_small-1").json()["id"]
    submitted = executor.submitted
    response = client.post(f"/api/applications/{app_id}/documents", files=upload_fields(dataset, truth, skip=(2, 3, 4)))
    assert response.status_code == 409
    assert executor.submitted == submitted
    assert client.post(f"/api/applications/{app_id}/retry").status_code == 409
    assert len(list((tmp_path / "uploads" / app_id).iterdir())) == 4  # nothing was stored by the rejected upload


def test_upload_missing_docs_resumes(tmp_path, dataset):
    app, client, _ = make(tmp_path, merged(dataset, "clean_small-1"))
    truth = CASES["clean_small-1"]
    response = client.post("/api/applications", data=form(truth), files=upload_fields(dataset, truth, skip=(3,)))
    assert response.status_code == 202
    app_id = response.json()["id"]
    body = status(client, app_id)
    assert body["status"] == "awaiting_documents" and body["missing"]
    response = client.post(f"/api/applications/{app_id}/documents", files=pdfs([("payslips", files(dataset, truth)[2][1])]))
    assert response.status_code == 202
    assert status(client, app_id)["status"] == "disbursed"
    stored = list((tmp_path / "uploads" / app_id).iterdir())
    assert len(stored) == 4 and all(p.name.endswith(".pdf") and "clean_small" not in p.name for p in stored)


def test_reupload_replaces_unreadable_document(tmp_path, dataset):
    app, client, _ = make(tmp_path, merged(dataset, "clean_small-1"))
    truth = CASES["clean_small-1"]
    fields = upload_fields(dataset, truth, skip=(3,)) + [("payslips", ("../../evil.pdf", b"not a pdf", "application/pdf"))]
    app_id = client.post("/api/applications", data=form(truth), files=fields).json()["id"]
    assert status(client, app_id)["status"] == "awaiting_documents"
    assert not (tmp_path / "evil.pdf").exists() and not any("evil" in p.name for p in (tmp_path / "uploads" / app_id).iterdir())
    client.post(f"/api/applications/{app_id}/documents", files=pdfs([("payslips", files(dataset, truth)[2][1])]))
    assert status(client, app_id)["status"] == "disbursed"
    conn = db.connect(tmp_path / "loan.db")
    assert conn.execute("select count(*) from documents where readable = 0").fetchone()[0] == 0


def test_form_validation_and_file_limits(tmp_path, dataset):
    app, client, _ = make(tmp_path, merged(dataset, "clean_small-1"))
    truth = CASES["clean_small-1"]
    ok = upload_fields(dataset, truth)
    assert client.post("/api/applications", data={**form(truth), "amount": 4_999_999}, files=ok).status_code == 422
    assert client.post("/api/applications", data={**form(truth), "amount": 50_000_001}, files=ok).status_code == 422
    assert client.post("/api/applications", data={**form(truth), "tenor": 5}, files=ok).status_code == 422
    assert client.post("/api/applications", data={**form(truth), "name": ""}, files=ok).status_code == 422
    assert client.post("/api/applications", data={**form(truth), "employer": "x" * 101}, files=ok).status_code == 422
    assert client.post("/api/applications", data={**form(truth), "declared_installments": -1}, files=ok).status_code == 422
    pdf = files(dataset, truth)[0][1]
    seven = pdfs([("payslips", pdf)] * 6 + [("statement", pdf)])
    assert client.post("/api/applications", data=form(truth), files=seven).status_code == 422
    big = [("payslips", ("big.pdf", b"%PDF" + b"0" * (2 * 1024 * 1024 - 3), "application/pdf"))]
    assert client.post("/api/applications", data=form(truth), files=big).status_code in (413, 422)
    txt = [("payslips", ("slip.txt", b"hello", "text/plain"))]
    assert client.post("/api/applications", data=form(truth), files=txt).status_code == 422
    exact = [("payslips", ("max.pdf", b"%PDF" + b"0" * (2 * 1024 * 1024 - 4), "application/pdf"))]
    assert client.post("/api/applications", data=form(truth), files=exact).status_code == 202
    conn = db.connect(tmp_path / "loan.db")
    assert conn.execute("select count(*) from applications").fetchone()[0] == 1  # rejected requests stored nothing


def test_busy_application_409(tmp_path, dataset):
    app, client, executor = make(tmp_path, merged(dataset, "clean_small-1", "clean_large-1"))
    truth = CASES["clean_small-1"]
    waiting = client.post("/api/applications", data=form(truth), files=upload_fields(dataset, truth, skip=(3,))).json()["id"]
    in_review = client.post("/api/demo/clean_large-1").json()["id"]
    submitted = executor.submitted
    lock = app.state.lock_for(waiting)
    assert lock.acquire(blocking=False)
    response = client.post(f"/api/applications/{waiting}/documents", files=pdfs([("payslips", files(dataset, truth)[2][1])]))
    assert response.status_code == 409
    assert status(client, waiting)["status"] == "awaiting_documents"
    lock.release()
    other = app.state.lock_for(in_review)
    assert other.acquire(blocking=False)
    body = {"approve": True, "note": ""}
    assert client.post(f"/api/applications/{in_review}/decision", json=body).status_code == 409
    other.release()
    assert executor.submitted == submitted
    # the lock is free again, so the same requests now work
    assert client.post(f"/api/applications/{in_review}/decision", json=body).status_code == 200
    assert not app.state.lock_for(in_review).locked()


def test_recorded_mode_unknown_pdf_sets_error_message(tmp_path):
    app, client, executor = make(tmp_path, RecordedModel(tmp_path / "missing.json"))
    app_id = client.post("/api/demo/clean_small-1").json()["id"]
    body = status(client, app_id)
    assert body["status"] == "error" and body["error"] == NOT_RECORDED and body["model_mode"] == "recorded"
    assert not app.state.lock_for(app_id).locked()
    assert client.post(f"/api/applications/{app_id}/retry").status_code == 202  # runs again, fails the same way
    assert status(client, app_id)["status"] == "error"


def test_retry_continues_after_the_model_comes_back(tmp_path, dataset):
    app, client, _ = make(tmp_path, RecordedModel(tmp_path / "missing.json"))
    app_id = client.post("/api/demo/clean_small-1").json()["id"]
    assert status(client, app_id)["status"] == "error"
    app.state.model = merged(dataset, "clean_small-1")
    assert client.post(f"/api/applications/{app_id}/retry").status_code == 202
    assert status(client, app_id)["status"] == "disbursed"


def test_startup_recovers_unstarted_application(tmp_path, dataset):
    truth = CASES["clean_small-1"]
    conn = db.connect(tmp_path / "loan.db")
    app_obj, *_ = synth.truth_inputs(truth)
    app_id = db.create_application(conn, app_obj, truth.name, NOW)
    for kind, path in files(dataset, truth):
        db.add_document(conn, app_id, kind, path)
    conn.close()
    app, client, _ = make(tmp_path, merged(dataset, "clean_small-1"))
    with client:  # runs the startup recovery
        assert status(client, app_id)["status"] == "disbursed"


def test_public_demo_only_accepts_synthetic_cases(tmp_path, monkeypatch):
    monkeypatch.setenv("LOAN_PUBLIC_DEMO", "1")
    monkeypatch.setenv("LOAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "unused-test-key")
    truth = CASES["clean_small-1"]
    with closing(db.connect(tmp_path / "loan.db")) as local_db:
        application, *_ = synth.truth_inputs(truth)
        local_id = db.create_application(local_db, application, truth.name, NOW)

    with TestClient(create_app(executor=SyncExecutor(), now=lambda: NOW)) as client:
        page = client.get("/")
        assert page.headers["X-Model-Mode"] == "recorded"
        assert "Public demo with synthetic applicants and recorded model responses." in page.text
        assert "Hidden installment" in page.text and '<form' not in page.text and 'type="file"' not in page.text
        assert client.get(f"/api/applications/{local_id}").status_code == 404
        paths = client.get("/openapi.json").json()["paths"]
        assert "/api/applications" not in paths and "/api/applications/{app_id}/documents" not in paths

        pdf = {"statement": ("synthetic.pdf", b"%PDF example", "application/pdf")}
        assert client.post("/api/applications", data=form(truth), files=pdf).status_code == 404
        assert client.post("/api/demo/unknown-case").status_code == 404
        storage = tmp_path / "public-demo"
        assert not list((storage / "uploads").iterdir())
        with closing(db.connect(storage / "loan.db")) as public_db:
            assert public_db.execute("select count(*) from applications").fetchone()[0] == 0

        waiting_id = client.post("/api/demo/two_payslips-1").json()["id"]
        assert status(client, waiting_id)["status"] == "awaiting_documents"
        assert client.post(f"/api/applications/{waiting_id}/documents", files=pdf).status_code == 404
        assert status(client, waiting_id)["status"] == "awaiting_documents"

        review_id = client.post("/api/demo/hidden_installment-1").json()["id"]
        assert status(client, review_id)["status"] == "in_review"
        assert [row["id"] for row in client.get("/api/queue").json()] == [review_id]
        clean_id = client.post("/api/demo/clean_small-1").json()["id"]
        assert status(client, clean_id)["status"] == "disbursed"


def test_invalid_public_demo_setting_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("LOAN_DATA_DIR", str(tmp_path))
    for bad in ("", "true", "2"):
        monkeypatch.setenv("LOAN_PUBLIC_DEMO", bad)
        with pytest.raises(ValueError, match="LOAN_PUBLIC_DEMO must be 0 or 1"):
            create_app(executor=SyncExecutor(), now=lambda: NOW)


def test_pages_are_served(tmp_path):
    app, client, _ = make(tmp_path, RecordedModel(tmp_path / "missing.json"))
    page = client.get("/")
    assert "text/html" in page.headers["content-type"]
    assert '<div class="banner">Recorded model responses</div>' in page.text
    assert '<form id="form"' in page.text and '<form id="more"' in page.text
    assert "text/html" in client.get("/review").headers["content-type"]
    assert client.get("/api/applications/APP-NOPE").status_code == 404
    assert client.get("/api/queue").headers["X-Model-Mode"] == "recorded"
    assert "innerHTML" not in (Path(__file__).parents[1] / "loan_agent/static/apply.html").read_text()
    assert "innerHTML" not in (Path(__file__).parents[1] / "loan_agent/static/review.html").read_text()

    _, live_client, _ = make(tmp_path / "live", FakeModel({}))
    live_page = live_client.get("/")
    assert live_page.headers["X-Model-Mode"] == "live"
    assert '<div class="banner">' not in live_page.text


def test_repeated_demo_409_while_processing(tmp_path, dataset):
    app, client, executor = make(tmp_path, merged(dataset, "clean_small-1"), IdleExecutor())
    first = client.post("/api/demo/clean_small-1")
    assert first.status_code == 202 and status(client, first.json()["id"])["status"] == "processing"
    assert executor.submitted == 1
    assert client.post("/api/demo/clean_small-1").status_code == 409
    assert executor.submitted == 1
    conn = db.connect(tmp_path / "loan.db")
    assert conn.execute("select count(*) from applications").fetchone()[0] == 1
    assert client.post("/api/demo/clean_large-1").status_code == 202  # another case is independent


def test_demo_again_after_final_status(tmp_path, dataset):
    app, client, _ = make(tmp_path, merged(dataset, "clean_small-1"))
    first = client.post("/api/demo/clean_small-1").json()["id"]
    assert status(client, first)["status"] == "disbursed"
    second = client.post("/api/demo/clean_small-1")
    assert second.status_code == 202 and second.json()["id"] != first


def fail_disburse_once(monkeypatch):
    from loan_agent import review

    real = review.disburse
    calls = []

    def flaky(conn, app_id, now):
        calls.append(app_id)
        if len(calls) == 1:
            raise RuntimeError("disk full")
        return real(conn, app_id, now)

    monkeypatch.setattr(review, "disburse", flaky)
    return calls


def disbursements(tmp_path) -> int:
    conn = db.connect(tmp_path / "loan.db")
    try:
        return conn.execute("select count(*) from disbursements").fetchone()[0]
    finally:
        conn.close()


def test_failed_decision_job_shows_error_and_retry_disburses(tmp_path, dataset, monkeypatch):
    app, client, _ = make(tmp_path, merged(dataset, "clean_large-1"))
    app_id = client.post("/api/demo/clean_large-1").json()["id"]
    fail_disburse_once(monkeypatch)
    assert client.post(f"/api/applications/{app_id}/decision", json={"approve": True, "note": "ok"}).status_code == 200
    body = status(client, app_id)
    assert body["status"] == "error" and body["error"] and body["decision"]["decision"] == "approved"
    assert disbursements(tmp_path) == 0 and not app.state.lock_for(app_id).locked()
    assert client.post(f"/api/applications/{app_id}/retry").status_code == 202
    assert status(client, app_id)["status"] == "disbursed" and disbursements(tmp_path) == 1
    assert client.post(f"/api/applications/{app_id}/retry").status_code == 409


def test_failed_decision_job_is_disbursed_once_by_startup_recovery(tmp_path, dataset, monkeypatch):
    app, client, _ = make(tmp_path, merged(dataset, "clean_large-1"))
    app_id = client.post("/api/demo/clean_large-1").json()["id"]
    fail_disburse_once(monkeypatch)
    client.post(f"/api/applications/{app_id}/decision", json={"approve": True, "note": "ok"})
    assert status(client, app_id)["status"] == "error" and disbursements(tmp_path) == 0
    for _ in range(2):  # restart twice: the second start finds nothing to do
        app, client, _ = make(tmp_path, merged(dataset, "clean_large-1"))
        with client:
            assert status(client, app_id)["status"] == "disbursed"
        assert disbursements(tmp_path) == 1
