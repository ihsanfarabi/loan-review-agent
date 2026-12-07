"""The review flow as a LangGraph graph: one thread per application.

loan.db holds what is known about an application; the checkpoint database only records where the flow is.
Every node may run again from its start after a crash, so every write is idempotent.
"""

import contextvars
import json
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt
from opentelemetry.trace import Status, StatusCode

from loan_agent import db, memo, review, rules
from loan_agent.documents import read_pdf
from loan_agent.model import (
    InvalidOutput,
    Model,
    ModelUnavailable,
    PayslipFields,
    StatementFields,
    to_payslip,
    to_statement,
    verify_quotes,
)
from loan_agent.telemetry import record_usage, traced, tracer


class LoanState(TypedDict):
    application_id: str
    route: str


@dataclass
class Deps:
    conn: sqlite3.Connection  # one per run, never shared across threads
    model: Model
    now: Callable[[], datetime]
    fault: Callable[[str], None] = lambda point: None


class SimulatedCrash(Exception):
    pass


FAULT_POINTS = ("extract:after_insert", "check:after_upsert", "auto_approve:after_decide", "disburse:after_insert")

# Fields the credit rules use. A failed field outside these changes no check.
PAYSLIP_FIELDS = ("employer", "period", "hire_date", "net_pay")
STATEMENT_FIELDS = ("period_start", "period_end", "salary_credits[", "installment_debits[")
INVALID = {"invalid": True}
EXTRACT_WORKERS = 4  # documents read at once; an application has at most 6


# --- Storage -----------------------------------------------------------------------------------


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("begin immediate")
    try:
        yield
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise


def _application(conn: sqlite3.Connection, application_id: str) -> rules.Application:
    row = conn.execute("select * from applications where id = ?", (application_id,)).fetchone()
    return rules.Application(
        row["amount"],
        row["tenor"],
        row["employer_declared"],
        row["declared_installments"],
        date.fromisoformat(row["applied_on"]),
    )


def _status(conn: sqlite3.Connection, application_id: str) -> str:
    return conn.execute("select status from applications where id = ?", (application_id,)).fetchone()[0]


def _decision(conn: sqlite3.Connection, application_id: str) -> str | None:
    row = conn.execute("select decision from decisions where application_id = ?", (application_id,)).fetchone()
    return row[0] if row else None


def _inputs(conn: sqlite3.Connection, app_id: str):
    """What run_checks needs, read from the stored documents and extractions.

    Payslips are numbered from 1 in period order; a payslip with no period goes last, ties by document id.
    When every payslip period is verified, only the latest document per month and the newest 3 months count.
    """
    rows = conn.execute(
        "select d.id, d.kind, d.path, d.readable, e.fields_json from documents d"
        " left join extractions e on e.document_id = d.id where d.application_id = ? order by d.rowid",
        (app_id,),
    ).fetchall()
    unreadable: list[str] = []
    slips: list[tuple[rules.Payslip, str, list[str]]] = []
    statement: rules.Statement | None = None
    statement_failed: list[str] = []
    slip_numbers: dict[str, int] = {}  # document id -> place among the payslips, from 1
    for row in rows:
        if row["kind"] == "payslip":
            slip_numbers[row["id"]] = len(slip_numbers) + 1
        if not row["readable"]:
            unreadable.append(f"{row['kind']} {Path(row['path']).name}")
            continue
        if row["fields_json"] is None:
            raise RuntimeError(f"document {row['id']} has not been extracted")
        stored = json.loads(row["fields_json"])
        if row["kind"] == "payslip":
            if stored == INVALID:
                slips.append((rules.Payslip(None, None, None, None), row["id"], list(PAYSLIP_FIELDS)))
            else:
                failed = [f for f in stored["failed"] if f in PAYSLIP_FIELDS]
                slips.append((to_payslip(PayslipFields.model_validate(stored["fields"])), row["id"], failed))
        elif stored == INVALID:  # the latest statement wins
            statement, statement_failed = rules.Statement(None, None, (), ()), ["period"]
        else:
            statement = to_statement(StatementFields.model_validate(stored["fields"]))
            statement_failed = [f for f in stored["failed"] if f.startswith(STATEMENT_FIELDS)]
    conflicts: list[str] = []
    if slips and all(s[0].period is not None for s in slips):
        # Every period is verified, so an upload can fix a gap or a stale month: per month the latest
        # document wins, and only the newest 3 months count. Otherwise all payslips go to the rules as they are.
        # Two slips for one month that differ in employer, net pay or hire date send the case to the analyst;
        # the dropped slip is named by its place among the uploaded payslips, as the review page numbers it.
        latest: dict[date, tuple] = {}
        for s in slips:  # rows are in document order, so a later upload replaces
            earlier = latest.get(s[0].period)
            if earlier is not None and earlier[0] != s[0]:
                conflicts.append(f"payslip:{slip_numbers[earlier[1]]}:period")
            latest[s[0].period] = s
        slips = sorted(latest.values(), key=lambda s: s[0].period)[-3:]
    slips.sort(key=lambda s: (s[0].period is None, s[0].period or date.min, s[1]))
    failed_fields = [f"payslip:{i}:{f}" for i, (_, _, names) in enumerate(slips, 1) for f in names]
    failed_fields += conflicts
    failed_fields += [f"statement:1:{f}" for f in statement_failed]
    return [s[0] for s in slips], statement, unreadable, failed_fields


def _result_json(result: rules.CheckResult) -> str:
    return json.dumps(
        {
            "route": result.route,
            "checks": rules.check_rows(result),
            "missing": list(result.missing),
            "extraction_failed": list(result.extraction_failed),
            "verified_income": result.verified_income,
            "existing_installments": result.existing_installments,
            "new_installment": result.new_installment,
            "dsr_bp": result.dsr_bp,
        }
    )


def _model_failed(deps: Deps, app_id: str, node: str, error: ModelUnavailable) -> None:
    with _tx(deps.conn):
        db.set_status(deps.conn, app_id, "error")
        db.log_event(deps.conn, app_id, "error", {"node": node, "message": error.message})


def _read_document(deps: Deps, doc: dict) -> tuple[dict, dict, dict]:
    """Extract one document and check its quotes. Runs on a worker thread, so it must not use deps.conn.

    Returns what to store, the usage, and the event to log. ModelUnavailable is raised to the caller.
    """
    event = {"node": "extract", "document_id": doc["id"], "kind": doc["kind"]}
    try:
        with _model_span(deps, f"extract {doc['kind']}", document_id=doc["id"], kind=doc["kind"]) as span:
            try:
                fields, usage = deps.model.extract(doc["kind"], doc["text"])
            except InvalidOutput as error:
                record_usage(span, error.usage)
                raise
            record_usage(span, usage)
    except InvalidOutput as error:
        return INVALID, error.usage or {}, {**event, "invalid": True}
    checked, failed = verify_quotes(fields, doc["text"])
    return {"fields": checked.model_dump(mode="json"), "failed": failed}, usage, {**event, "failed": failed}


def _clear_error(conn: sqlite3.Connection, app_id: str) -> None:
    conn.execute("update applications set status = 'processing' where id = ? and status = 'error'", (app_id,))


@contextmanager
def _model_span(deps: Deps, name: str, *, document_id: str | None = None, kind: str | None = None):
    """A span around one model task. An answer that stays invalid after the retry is marked, not an error."""
    attributes = {"gen_ai.request.model": deps.model.name}
    if document_id is not None:
        attributes |= {"loan.document_id": document_id, "loan.document_kind": kind}
    with tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as span:
        try:
            yield span
        except InvalidOutput:
            span.set_attribute("loan.invalid_output", True)
            raise
        except BaseException as error:
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            raise


# --- Graph -------------------------------------------------------------------------------------


def build_graph(deps: Deps, checkpointer) -> CompiledStateGraph:
    conn = deps.conn

    def ingest(state: LoanState) -> dict:
        app_id = state["application_id"]
        rows = conn.execute(
            "select id, path from documents where application_id = ? and readable is null order by rowid",
            (app_id,),
        ).fetchall()
        for row in rows:
            doc = read_pdf(Path(row["path"]))
            conn.execute(
                "update documents set text = ?, readable = ? where id = ?", (doc.text, int(doc.readable), row["id"])
            )
        db.log_event(conn, app_id, "node", {"node": "ingest", "read": len(rows)})
        return {}

    def extract(state: LoanState) -> dict:
        app_id = state["application_id"]
        _clear_error(conn, app_id)
        rows = conn.execute(
            "select d.id, d.kind, d.text from documents d left join extractions e on e.document_id = d.id"
            " where d.application_id = ? and d.readable = 1 and e.document_id is null order by d.rowid",
            (app_id,),
        ).fetchall()
        # 1. Read every document at once. The worker threads only call the model; they never touch the database.
        docs = [dict(row) for row in rows]
        results: list[tuple[dict, dict, dict, dict]] = []
        failure: BaseException | None = None
        if docs:
            with ThreadPoolExecutor(max_workers=min(EXTRACT_WORKERS, len(docs))) as pool:
                # Each task gets its own copy of the context, so its spans stay under this node's span.
                futures = [pool.submit(contextvars.copy_context().run, _read_document, deps, doc) for doc in docs]
            for doc, future in zip(docs, futures):
                try:
                    results.append((doc, *future.result()))
                except Exception as error:
                    failure = failure or error
        # 2. Keep every answer that came back, paid for already, in one transaction in document order.
        if results:
            with _tx(conn):
                for doc, stored, usage, event in results:
                    conn.execute(
                        "insert into extractions(document_id, fields_json, model, usage_json) values (?,?,?,?)"
                        " on conflict(document_id) do nothing",
                        (doc["id"], json.dumps(stored), deps.model.name, json.dumps(usage)),
                    )
                    db.log_event(conn, app_id, "model_call", {**event, "model": deps.model.name, "usage": usage})
            deps.fault("extract:after_insert")
        # 3. A document that could not be read stops the run here; Retry reads only the documents still missing.
        if isinstance(failure, ModelUnavailable):
            _model_failed(deps, app_id, "extract", failure)
        if failure is not None:
            raise failure
        db.log_event(conn, app_id, "node", {"node": "extract", "extracted": len(rows)})
        return {}

    def check(state: LoanState) -> dict:
        app_id = state["application_id"]
        payslips, statement, unreadable, failed = _inputs(conn, app_id)
        result = rules.run_checks(_application(conn, app_id), payslips, statement, unreadable, failed)
        with _tx(conn):
            conn.execute(
                "insert into checks(application_id, result_json, dsr_bp) values (?,?,?)"
                " on conflict(application_id) do update set result_json = excluded.result_json,"
                " dsr_bp = excluded.dsr_bp",
                (app_id, _result_json(result), result.dsr_bp),
            )
            if result.route == "await_documents":
                db.set_status(conn, app_id, "awaiting_documents")
            db.log_event(conn, app_id, "node", {"node": "check", "route": result.route, "missing": result.missing})
        deps.fault("check:after_upsert")
        return {"route": result.route}

    def await_documents(state: LoanState) -> dict:
        # Only the interrupt: check already set the status, and the upload sets it back to processing.
        missing = json.loads(
            conn.execute(
                "select result_json from checks where application_id = ?", (state["application_id"],)
            ).fetchone()[0]
        )["missing"]
        interrupt({"missing": missing})
        return {}

    def write_memo(state: LoanState) -> dict:
        app_id = state["application_id"]
        _clear_error(conn, app_id)
        if conn.execute("select 1 from memos where application_id = ?", (app_id,)).fetchone():
            db.log_event(conn, app_id, "node", {"node": "write_memo", "skipped": True})
            return {}
        app = _application(conn, app_id)
        payslips, statement, unreadable, failed = _inputs(conn, app_id)
        result = rules.run_checks(app, payslips, statement, unreadable, failed)
        facts = memo.memo_facts(app, result, payslips, statement)
        try:
            with _model_span(deps, "write_memo") as span:
                try:
                    answer, usage = deps.model.write_memo(facts)
                except InvalidOutput as error:
                    record_usage(span, error.usage)
                    raise
                record_usage(span, usage)
            kept, dropped = memo.filter_memo(answer, facts)
            event = {"node": "write_memo", "kept": len(kept), "dropped": len(dropped)}
        except InvalidOutput as error:
            kept, dropped, usage = [], [], error.usage or {}
            event = {"node": "write_memo", "invalid": True}
        except ModelUnavailable as error:
            _model_failed(deps, app_id, "write_memo", error)
            raise
        with _tx(conn):
            conn.execute(
                "insert into memos(application_id, sentences_json, dropped_json, usage_json) values (?,?,?,?)"
                " on conflict(application_id) do nothing",
                (app_id, json.dumps(kept), json.dumps(dropped), json.dumps(usage)),
            )
            db.log_event(conn, app_id, "model_call", {**event, "model": deps.model.name, "usage": usage})
        return {}

    def await_analyst(state: LoanState) -> dict:
        # Runs again on every resume, so the only write is a compare-and-set, and its event is logged once.
        app_id = state["application_id"]
        with _tx(conn):
            cur = conn.execute(
                "update applications set status = 'in_review' where id = ? and status <> 'in_review'"
                " and not exists (select 1 from decisions where application_id = ?)",
                (app_id, app_id),
            )
            if cur.rowcount == 1:
                db.log_event(conn, app_id, "node", {"node": "await_analyst"})
        interrupt({"application_id": app_id})
        return {}

    def auto_approve(state: LoanState) -> dict:
        app_id = state["application_id"]
        review.decide(conn, app_id, True, "system", "all checks passed", deps.now())
        deps.fault("auto_approve:after_decide")
        return {}

    def after_decision(state: LoanState) -> dict:
        app_id = state["application_id"]
        db.log_event(conn, app_id, "node", {"node": "after_decision", "decision": _decision(conn, app_id)})
        return {}

    def disburse(state: LoanState) -> dict:
        app_id = state["application_id"]
        review.disburse(conn, app_id, deps.now())
        deps.fault("disburse:after_insert")
        db.log_event(conn, app_id, "node", {"node": "disburse"})
        return {}

    def route(state: LoanState) -> str:
        return {"auto_approve": "auto_approve", "analyst": "write_memo"}.get(state["route"], "await_documents")

    def decided(state: LoanState) -> str:
        decision = _decision(conn, state["application_id"])
        if decision is None:
            return "await_analyst"  # resumed without a recorded decision: wait again
        return "disburse" if decision == "approved" else END

    g = StateGraph(LoanState)
    nodes = (ingest, extract, check, await_documents, write_memo, await_analyst, auto_approve, after_decision, disburse)
    for node in nodes:
        g.add_node(node.__name__, traced(node))
    g.add_edge(START, "ingest")
    g.add_edge("ingest", "extract")
    g.add_edge("extract", "check")
    g.add_conditional_edges("check", route, ["auto_approve", "write_memo", "await_documents"])
    g.add_edge("await_documents", "ingest")
    g.add_edge("write_memo", "await_analyst")
    g.add_edge("await_analyst", "after_decision")
    g.add_edge("auto_approve", "after_decision")
    g.add_conditional_edges("after_decision", decided, ["disburse", "await_analyst", END])
    g.add_edge("disburse", END)
    return g.compile(checkpointer=checkpointer)


# --- Running -----------------------------------------------------------------------------------


def open_checkpointer(path: Path) -> SqliteSaver:
    conn = sqlite3.connect(str(path), check_same_thread=False)  # SqliteSaver serializes access with a lock
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=5000")
    return SqliteSaver(conn)


def config_for(application_id: str) -> dict:
    return {"configurable": {"thread_id": application_id}}


def _invoke(graph: CompiledStateGraph, value, application_id: str) -> None:
    # "sync" writes each checkpoint before the next node starts, so a crash re-runs as little as possible.
    graph.invoke(value, config_for(application_id), durability="sync")


def start(graph: CompiledStateGraph, application_id: str) -> None:
    _invoke(graph, {"application_id": application_id, "route": ""}, application_id)


def resume_documents(graph: CompiledStateGraph, conn: sqlite3.Connection, application_id: str) -> None:
    """Continue after an upload. The caller saved the documents and set the status to processing."""
    if _status(conn, application_id) != "processing":
        raise ValueError("documents can only be resumed once the upload set the status to processing")
    _invoke(graph, Command(resume={"documents": True}), application_id)


def resume_decision(graph: CompiledStateGraph, application_id: str) -> None:
    """Continue after review.decide recorded the decision. The graph reads it from loan.db."""
    _invoke(graph, Command(resume={"decided": True}), application_id)


def retry(graph: CompiledStateGraph, application_id: str) -> None:
    """Run an application again from where it stopped, or from the beginning if it never got a checkpoint."""
    if graph.get_state(config_for(application_id)).created_at is None:
        start(graph, application_id)
    else:
        _invoke(graph, None, application_id)


def resume_stalled(
    graph_factory: Callable[[], CompiledStateGraph], conn: sqlite3.Connection, only: list[str] | None = None
) -> list[str]:
    """Continue every thread that stopped where nothing will wake it. Returns the ids it continued.

    1. A thread that died or failed inside a node (no interrupt, but a pending task) is run again.
    2. A thread paused at await_analyst whose decision is already recorded is resumed with the decision.
    3. A thread paused at await_documents whose upload already set the status to processing is resumed.
    The application's own tables decide this; `.next` is not reliable after a crash.
    `only` limits the check to those application ids.
    """
    ids = [r[0] for r in conn.execute("select id from applications order by created_at, id")]
    if only is not None:
        ids = [i for i in ids if i in only]
    if not ids:
        return []
    graph = graph_factory()
    resumed: list[str] = []
    for app_id in ids:
        config = config_for(app_id)
        try:
            state = graph.get_state(config)
            if not state.interrupts and state.tasks:
                resumed.append(app_id)
                _invoke(graph, None, app_id)
                state = graph.get_state(config)
            if not state.interrupts:
                continue
            node = state.tasks[0].name
            if node == "await_analyst" and _decision(conn, app_id) is not None:
                resumed.append(app_id)
                resume_decision(graph, app_id)
            elif node == "await_documents" and _status(conn, app_id) == "processing":
                resumed.append(app_id)
                resume_documents(graph, conn, app_id)
        except ModelUnavailable:
            continue  # the node set the status to error and logged why; Retry or the next start picks it up
    return list(dict.fromkeys(resumed))
