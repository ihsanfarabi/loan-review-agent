"""The web app: applicants upload documents, analysts decide. The graph runs on worker threads.

loan.db is the source of truth. Each job opens its own connections, takes the application's lock
(acquired by the request handler) and releases it when the job ends.
"""

import json
import logging
import os
import secrets
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from datetime import datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from opentelemetry import context as otel_context
from pydantic import BaseModel, Field

from loan_agent import db, graph, review, rules, synth, telemetry
from loan_agent.model import RECORDINGS, Model, ModelUnavailable, RecordedModel, default_model

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
MAX_FILES = 6
MAX_BYTES = 2 * 1024 * 1024
CASES = {t.case_id: t for t in synth.make_cases()}


class Decision(BaseModel):
    approve: bool
    note: Annotated[str, Field(max_length=500)] = ""


def _read_uploads(payslips: list[UploadFile], statement: UploadFile | None) -> list[tuple[str, bytes]]:
    """Validate the files and return (kind, content) pairs. Nothing is stored here."""
    items = [("payslip", f) for f in payslips if f.filename]
    if statement is not None and statement.filename:
        items.append(("statement", statement))
    if len(items) > MAX_FILES:
        raise HTTPException(422, f"Upload at most {MAX_FILES} files.")
    out = []
    for kind, upload in items:
        if not upload.filename.lower().endswith(".pdf"):
            raise HTTPException(422, "Only PDF files are accepted.")
        content = upload.file.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise HTTPException(413, "Each file must be 2 MB or smaller.")
        out.append((kind, content))
    return out


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("begin immediate")


def create_app(
    db_path: Path | None = None,
    ckpt_path: Path | None = None,
    upload_dir: Path | None = None,
    model: Model | None = None,
    *,
    executor: Executor | None = None,
    now: Callable[[], datetime] = datetime.now,
) -> FastAPI:
    telemetry.setup()  # exports spans only when OTEL_EXPORTER_OTLP_ENDPOINT is set
    data_dir = Path(os.environ.get("LOAN_DATA_DIR", "data"))
    demo_setting = os.environ.get("LOAN_PUBLIC_DEMO", "0")
    if demo_setting not in {"0", "1"}:
        raise ValueError("LOAN_PUBLIC_DEMO must be 0 or 1.")
    public_demo = demo_setting == "1"
    if public_demo:
        data_dir = data_dir / "public-demo"
    db_path = Path(db_path or data_dir / "loan.db")
    ckpt_path = Path(ckpt_path or data_dir / "checkpoints.db")
    upload_dir = Path(upload_dir or data_dir / "uploads")
    for path in (db_path.parent, ckpt_path.parent, upload_dir):
        path.mkdir(parents=True, exist_ok=True)
    own_executor = executor is None
    executor = executor or ThreadPoolExecutor(max_workers=2)

    locks: dict[str, threading.Lock] = {}
    locks_guard = threading.Lock()

    def lock_for(app_id: str) -> threading.Lock:
        with locks_guard:
            return locks.setdefault(app_id, threading.Lock())

    def run_job(
        app_id: str,
        name: str,
        work: Callable[[graph.CompiledStateGraph, sqlite3.Connection], None],
        parent: otel_context.Context | None = None,
    ) -> None:
        """Run `work` with its own connections. The caller holds the application's lock; it is released here.

        `parent` is the trace context of the request that started the job, so one trace covers both.
        """
        span = telemetry.tracer.start_as_current_span(
            f"job {name}", context=parent, attributes={"loan.application_id": app_id}
        )
        try:
            with span, closing(db.connect(db_path)) as conn:
                saver = graph.open_checkpointer(ckpt_path)
                try:
                    deps = graph.Deps(conn, app.state.model, now)
                    work(graph.build_graph(deps, saver), conn)
                except ModelUnavailable:
                    pass  # the node set the status to error and logged why
                except Exception:
                    log.exception("Job for %s failed", app_id)
                    _fail(conn, app_id)
                finally:
                    saver.conn.close()
        except Exception:
            log.exception("Job for %s could not start", app_id)
        finally:
            lock_for(app_id).release()

    def _fail(conn: sqlite3.Connection, app_id: str) -> None:
        try:
            # An approved application whose decision job failed is not disbursed yet: show it, so Retry can finish it.
            conn.execute(
                "update applications set status = 'error' where id = ? and status in ('processing', 'approved')",
                (app_id,),
            )
            db.log_event(conn, app_id, "error", {"node": "job", "message": "Something went wrong. Please retry."})
        except Exception:
            log.exception("Could not record the failure of %s", app_id)

    def submit(app_id: str, name: str, work) -> None:
        """Hand a job to the executor. The lock is already held and the job releases it."""
        try:
            executor.submit(run_job, app_id, name, work, otel_context.get_current())
        except BaseException:
            lock_for(app_id).release()
            raise

    def recover() -> None:
        with closing(db.connect(db_path)) as conn:
            ids = [r[0] for r in conn.execute("select id from applications order by created_at, id")]
        for app_id in ids:
            if not lock_for(app_id).acquire(blocking=False):
                continue

            def work(g, conn, app_id=app_id):
                graph.resume_stalled(lambda: g, conn, only=[app_id])
                row = conn.execute("select status from applications where id = ?", (app_id,)).fetchone()
                if row[0] == "processing" and g.get_state(graph.config_for(app_id)).created_at is None:
                    graph.start(g, app_id)

            run_job(app_id, "recover", work)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        executor.submit(recover)
        yield
        if own_executor:
            executor.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="KTA loan review", lifespan=lifespan)
    app.state.model = RecordedModel(RECORDINGS) if public_demo else (model or default_model())
    app.state.lock_for = lock_for
    app.state.demos = {}  # case_id -> application id of the latest demo started for it
    demos_guard = threading.Lock()

    @app.middleware("http")
    async def mark_model_mode(request, call_next):
        response = await call_next(request)
        response.headers["X-Model-Mode"] = "recorded" if isinstance(app.state.model, RecordedModel) else "live"
        return response

    def connect() -> sqlite3.Connection:
        return db.connect(db_path)

    def new_file(app_id: str, kind: str) -> Path:
        folder = upload_dir / app_id
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{kind}-{secrets.token_hex(6)}.pdf"  # the client's file name is never used

    def store(conn: sqlite3.Connection, app_id: str, uploads: list[tuple[str, bytes]], written: list[Path]) -> None:
        for kind, content in uploads:
            path = new_file(app_id, kind)
            path.write_bytes(content)
            written.append(path)
            db.add_document(conn, app_id, kind, path)

    # --- Pages -----------------------------------------------------------------------------

    page = (STATIC / "apply.html").read_text()
    for slot, filename in (("application form", "application-form.html"), ("replacement form", "replacement-form.html")):
        fragment = "" if public_demo else (STATIC / filename).read_text()
        page = page.replace(f"<!-- {slot} -->", fragment)
    banner = ""
    if public_demo:
        banner = "Public demo with synthetic applicants and recorded model responses."
    elif isinstance(app.state.model, RecordedModel):
        banner = "Recorded model responses"
    page = page.replace("<!-- model mode -->", f'<div class="banner">{banner}</div>' if banner else "")

    @app.get("/", response_class=HTMLResponse)
    def apply_page():
        return HTMLResponse(page, headers={"Cache-Control": "no-cache"})

    @app.get("/review")
    def review_page():
        return FileResponse(STATIC / "review.html", headers={"Cache-Control": "no-cache"})

    # --- Applicant API -----------------------------------------------------------------------

    uploads_router = APIRouter()

    @uploads_router.post("/api/applications", status_code=202)
    def create(
        name: Annotated[str, Form(min_length=1, max_length=100)],
        employer: Annotated[str, Form(min_length=1, max_length=100)],
        amount: Annotated[int, Form(ge=5_000_000, le=50_000_000)],
        tenor: Annotated[int, Form(ge=6, le=36)],
        declared_installments: Annotated[int, Form(ge=0)] = 0,
        payslips: Annotated[list[UploadFile], File()] = [],
        statement: Annotated[UploadFile | None, File()] = None,
    ):
        uploads = _read_uploads(payslips, statement)
        application = rules.Application(amount, tenor, employer, declared_installments, now().date())
        written: list[Path] = []
        with closing(connect()) as conn:
            _begin(conn)
            try:
                app_id = db.create_application(conn, application, name, now())
                store(conn, app_id, uploads, written)
                conn.execute("commit")
            except BaseException:
                conn.execute("rollback")
                for path in written:
                    path.unlink(missing_ok=True)
                raise
        lock_for(app_id).acquire()  # a new id: nobody else can hold it
        submit(app_id, "start", lambda g, c: graph.start(g, app_id))
        return {"id": app_id}

    @app.post("/api/demo/{case_id}", status_code=202)
    def demo(case_id: str):
        truth = CASES.get(case_id)
        if truth is None:
            raise HTTPException(404, "Unknown demo case.")
        application, *_ = synth.truth_inputs(truth)  # dated like the case: every date rule starts from applied_on
        with demos_guard:  # check and update together, so two requests cannot both pass
            with closing(connect()) as conn:
                previous = app.state.demos.get(case_id)
                if previous is not None:
                    row = conn.execute("select status from applications where id = ?", (previous,)).fetchone()
                    if row is not None and row["status"] == "processing":
                        raise HTTPException(409, "This demo is already running.")
                _begin(conn)
                try:
                    app_id = db.create_application(conn, application, truth.name, now())
                    for kind, path in synth.render(truth, upload_dir / app_id):
                        db.add_document(conn, app_id, kind, path)
                    conn.execute("commit")
                except BaseException:
                    conn.execute("rollback")
                    raise
            app.state.demos[case_id] = app_id
        lock_for(app_id).acquire()
        submit(app_id, "start", lambda g, c: graph.start(g, app_id))
        return {"id": app_id}

    @uploads_router.post("/api/applications/{app_id}/documents", status_code=202)
    def add_documents(
        app_id: str,
        payslips: Annotated[list[UploadFile], File()] = [],
        statement: Annotated[UploadFile | None, File()] = None,
    ):
        uploads = _read_uploads(payslips, statement)
        if not uploads:
            raise HTTPException(422, "Choose at least one PDF.")
        if not lock_for(app_id).acquire(blocking=False):
            raise HTTPException(409, "This application is being processed. Try again in a moment.")
        written: list[Path] = []
        try:
            with closing(connect()) as conn:
                _begin(conn)
                try:
                    row = conn.execute("select status from applications where id = ?", (app_id,)).fetchone()
                    if row is None:
                        raise HTTPException(404, "Unknown application.")
                    if row["status"] != "awaiting_documents":
                        raise HTTPException(409, "This application is not waiting for documents.")
                    # An unreadable file is replaced by the new upload; it never has an extraction row.
                    conn.execute("delete from documents where application_id = ? and readable = 0", (app_id,))
                    store(conn, app_id, uploads, written)
                    db.set_status(conn, app_id, "processing")
                    db.log_event(conn, app_id, "upload", {"files": len(uploads)})
                    conn.execute("commit")
                except BaseException:
                    conn.execute("rollback")
                    for path in written:
                        path.unlink(missing_ok=True)
                    raise
        except BaseException:
            lock_for(app_id).release()
            raise
        submit(app_id, "resume_documents", lambda g, c: graph.resume_documents(g, c, app_id))
        return {"id": app_id}

    if not public_demo:
        app.include_router(uploads_router)

    @app.post("/api/applications/{app_id}/retry", status_code=202)
    def retry(app_id: str):
        if not lock_for(app_id).acquire(blocking=False):
            raise HTTPException(409, "This application is being processed. Try again in a moment.")
        try:
            with closing(connect()) as conn:
                row = conn.execute("select status from applications where id = ?", (app_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "Unknown application.")
            if row["status"] != "error":
                raise HTTPException(409, "Only an application with an error can be retried.")
        except BaseException:
            lock_for(app_id).release()
            raise
        def work(g, c):
            if c.execute("select 1 from decisions where application_id = ?", (app_id,)).fetchone():
                # The decision job failed: continue it like startup recovery, which resumes the decision.
                graph.resume_stalled(lambda: g, c, only=[app_id])
            else:
                graph.retry(g, app_id)

        submit(app_id, "retry", work)
        return {"id": app_id}

    @app.get("/api/applications/{app_id}")
    def get_application(app_id: str):
        with closing(connect()) as conn:
            row = conn.execute("select * from applications where id = ?", (app_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "Unknown application.")
            return _detail(conn, row)

    def _detail(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        app_id = row["id"]
        check = conn.execute("select result_json from checks where application_id = ?", (app_id,)).fetchone()
        result = json.loads(check[0]) if check else {}
        memo = conn.execute("select sentences_json, dropped_json from memos where application_id = ?", (app_id,)).fetchone()
        decision = conn.execute("select * from decisions where application_id = ?", (app_id,)).fetchone()
        events = conn.execute(
            "select kind, payload_json, at from events where application_id = ? order by id desc limit 10", (app_id,)
        ).fetchall()
        error = conn.execute(
            "select payload_json from events where application_id = ? and kind = 'error' order by id desc limit 1",
            (app_id,),
        ).fetchone()
        return {
            "id": app_id,
            "name": row["name"],
            "employer": row["employer_declared"],
            "amount": row["amount"],
            "tenor": row["tenor"],
            "declared_installments": row["declared_installments"],
            "applied_on": row["applied_on"],
            "status": row["status"],
            "missing": result.get("missing", []) if row["status"] == "awaiting_documents" else [],
            "checks": result.get("checks", []),
            "route": result.get("route"),
            "fields": _fields(conn, app_id),
            "memo": {
                "kept": json.loads(memo["sentences_json"]) if memo else [],
                "dropped": json.loads(memo["dropped_json"] or "[]") if memo else [],
            },
            "decision": decision
            and {"decision": decision["decision"], "by": decision["decided_by"], "note": decision["note"], "at": decision["decided_at"]},
            "events_tail": [
                {"kind": e["kind"], "payload": json.loads(e["payload_json"]), "at": e["at"]} for e in reversed(events)
            ],
            "model_mode": "recorded" if isinstance(app.state.model, RecordedModel) else "live",
            "error": json.loads(error[0]).get("message") if error and row["status"] == "error" else None,
        }

    def _fields(conn: sqlite3.Connection, app_id: str) -> list[dict]:
        """One entry per extracted value, with the quote it was read from. A failed value is None."""
        docs = conn.execute(
            "select d.kind, d.readable, e.fields_json from documents d left join extractions e on e.document_id = d.id"
            " where d.application_id = ? order by d.rowid",
            (app_id,),
        ).fetchall()
        out: list[dict] = []
        count = {"payslip": 0, "statement": 0}
        for doc in docs:
            count[doc["kind"]] += 1
            label = f"{doc['kind']} {count[doc['kind']]}"
            if not doc["readable"]:
                out.append({"document": label, "name": "file", "value": None, "quote": "", "note": "unreadable"})
                continue
            if doc["fields_json"] is None:
                continue
            stored = json.loads(doc["fields_json"])
            if stored.get("invalid"):
                out.append({"document": label, "name": "all fields", "value": None, "quote": "", "note": "invalid model output"})
                continue
            for name, item in stored["fields"].items():
                if isinstance(item, list):
                    for i, line in enumerate(item):
                        value = f"{line['date']}  Rp{line['amount']:,}  {line['description']}".replace(",", ".")
                        out.append({"document": label, "name": f"{name}[{i}]", "value": value, "quote": line["quote"]})
                else:
                    out.append({"document": label, "name": name, "value": item["value"], "quote": item["quote"]})
            for name in stored["failed"]:
                if "[" in name:
                    out.append({"document": label, "name": name, "value": None, "quote": "", "note": "not backed by the document"})
        return out

    # --- Analyst API -------------------------------------------------------------------------

    @app.get("/api/queue")
    def queue():
        with closing(connect()) as conn:
            rows = conn.execute(
                "select id, name, amount, tenor, applied_on, created_at from applications"
                " where status = 'in_review' order by created_at, id"
            ).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/applications/{app_id}/decision")
    def decide(app_id: str, body: Decision):
        if not lock_for(app_id).acquire(blocking=False):
            raise HTTPException(409, "This application is being processed. Try again in a moment.")
        try:
            with closing(connect()) as conn:
                row = conn.execute("select status from applications where id = ?", (app_id,)).fetchone()
                if row is None:
                    raise HTTPException(404, "Unknown application.")
                if row["status"] != "in_review":
                    raise HTTPException(409, "This application is not waiting for a decision.")
                won = review.decide(conn, app_id, body.approve, "analyst", body.note, now())
            if not won:
                raise HTTPException(409, "This application was already decided.")
        except BaseException:
            lock_for(app_id).release()
            raise
        submit(app_id, "resume_decision", lambda g, c: graph.resume_decision(g, app_id))
        return {"id": app_id}

    return app
