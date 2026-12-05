"""Compare what the graph did with truth.yaml. Code only: no model decides anything here."""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from loan_agent import db, memo, rules, synth
from loan_agent.documents import read_pdf
from loan_agent.graph import Deps, _application, _inputs, build_graph, open_checkpointer, start
from loan_agent.model import PayslipFields, StatementFields

NOW = datetime(2026, 11, 20, 9, 0)
WRONG_AUTO = "wrong auto-approval"
# Critical fields: money (net_pay, line amounts), dates (period, hire_date, statement period, line dates), employer.
PAYSLIP_CRITICAL = ("employer", "period", "hire_date", "net_pay")


@dataclass
class Grade:
    case_id: str
    critical: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    fields_total: int = 0
    fields_correct: int = 0
    quotes_total: int = 0
    quotes_ok: int = 0
    planted_flagged: bool | None = None  # None: nothing was planted
    false_flag: bool | None = None  # None: not a clean case
    route_ok: bool = False
    unsupported_memo_sentences: int = 0
    seconds: float = 0.0
    cost_usd: float = 0.0

    @property
    def passed(self) -> bool:
        return not self.critical and not self.failures


def prepare(truth: synth.Truth, workdir: Path) -> tuple[sqlite3.Connection, str, dict[str, str]]:
    """A fresh database holding the case's application and documents, and the text of each readable document."""
    workdir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(workdir / "loan.db")
    application, *_ = synth.truth_inputs(truth)
    app_id = db.create_application(conn, application, truth.name, NOW)
    docs: dict[str, str] = {}
    slips = 0
    for kind, path in synth.render(truth, workdir / "docs"):
        db.add_document(conn, app_id, kind, path)
        slips += kind == "payslip"
        doc = read_pdf(path)
        if doc.readable:
            docs[f"payslip:{slips}" if kind == "payslip" else "statement:1"] = doc.text
    return conn, app_id, docs


def play(conn: sqlite3.Connection, app_id: str, model, workdir: Path) -> None:
    """Run the real graph until its first interrupt or its end."""
    saver = open_checkpointer(workdir / "checkpoints.db")
    try:
        start(build_graph(Deps(conn, model, lambda: NOW), saver), app_id)
    finally:
        saver.conn.close()


def _lines(items) -> set[tuple[str, int]]:
    return {(x.date, x.amount) for x in items}


def _truth_lines(lines) -> set[tuple[str, int]]:
    return {(x.on.isoformat(), x.amount) for x in lines}


def _grade_fields(truth: synth.Truth, conn: sqlite3.Connection, app_id: str, g: Grade) -> None:
    rows = conn.execute(
        "select d.id, d.kind, d.readable, e.fields_json from documents d"
        " left join extractions e on e.document_id = d.id where d.application_id = ? order by d.rowid",
        (app_id,),
    ).fetchall()
    _, _, statement, _ = synth.truth_inputs(truth)
    slip = 0
    for row in rows:
        is_slip = row["kind"] == "payslip"
        slip += is_slip
        if not row["readable"]:
            continue  # an unreadable file has no fields; the route check covers it
        name = f"payslip:{slip}" if is_slip else "statement:1"
        stored = json.loads(row["fields_json"]) if row["fields_json"] else {"invalid": True}
        expected = _expected_slip(truth, slip - 1) if is_slip else _expected_statement(statement)
        if "invalid" in stored:
            lines = 0 if is_slip else len(expected["salary_credits"]) + len(expected["installment_debits"])
            g.fields_total += len(expected) if is_slip else 2 + lines
            g.critical.append(f"{name}: no valid extraction")
            continue
        failed = stored["failed"]
        fields = (PayslipFields if is_slip else StatementFields).model_validate(stored["fields"])
        quoted = [n for n in type(fields).model_fields if hasattr(getattr(fields, n), "quote")]
        kept = sum(len(getattr(fields, n)) for n in ("salary_credits", "installment_debits") if not is_slip)
        lost = sum(1 for f in failed if "[" in f)
        g.quotes_total += len(quoted) + kept + lost
        g.quotes_ok += len(quoted) + kept + lost - len(failed)
        if is_slip:
            for key, want in expected.items():
                _compare(g, name, key, want, getattr(fields, key).value)
        else:
            for key in ("period_start", "period_end"):
                _compare(g, name, key, expected[key], getattr(fields, key).value)
            for key in ("salary_credits", "installment_debits"):
                got = _lines(getattr(fields, key))
                for want in sorted(expected[key]):
                    g.fields_total += 1
                    if want in got:
                        g.fields_correct += 1
                    else:
                        g.critical.append(f"{name}:{key}: expected line {want} was not read")
                for extra in sorted(got - expected[key]):
                    g.failures.append(f"{name}:{key}: line {extra} is not in the document")


def _compare(g: Grade, doc: str, key: str, want, got) -> None:
    g.fields_total += 1
    if want == got:
        g.fields_correct += 1
    else:
        g.critical.append(f"{doc}:{key}: expected {want!r}, got {got!r}")


def _expected_slip(truth: synth.Truth, i: int) -> dict:
    return {
        "employer": truth.employer,
        "period": truth.months[i].strftime("%Y-%m"),
        "hire_date": truth.hire_date.isoformat(),
        "net_pay": truth.net_pays[i],
    }


def _expected_statement(statement: rules.Statement) -> dict:
    return {
        "period_start": statement.period_start.isoformat(),
        "period_end": statement.period_end.isoformat(),
        "salary_credits": _truth_lines(statement.salary_credits),
        "installment_debits": _truth_lines(statement.installment_debits),
    }


def memo_of(conn: sqlite3.Connection, app_id: str) -> tuple[dict, list[str]] | None:
    """The facts the memo was written from (rebuilt from the database) and the sentences the analyst sees."""
    row = conn.execute("select sentences_json from memos where application_id = ?", (app_id,)).fetchone()
    if row is None:
        return None
    app = _application(conn, app_id)
    payslips, statement, unreadable, failed = _inputs(conn, app_id)
    facts = memo.memo_facts(app, rules.run_checks(app, payslips, statement, unreadable, failed), payslips, statement)
    return facts, json.loads(row["sentences_json"])


def _unsupported_memo_sentences(conn: sqlite3.Connection, app_id: str) -> int:
    found = memo_of(conn, app_id)
    return 0 if found is None else sum(not memo.supported(s, found[0]) for s in found[1])


def grade(truth: synth.Truth, conn: sqlite3.Connection, application_id: str) -> Grade:
    g = Grade(truth.case_id)
    _grade_fields(truth, conn, application_id, g)

    row = conn.execute("select result_json from checks where application_id = ?", (application_id,)).fetchone()
    checks = json.loads(row["result_json"]) if row else None
    route = checks["route"] if checks else None
    g.route_ok = route == truth.expected_route
    if not g.route_ok:
        g.failures.append(f"route is {route}, expected {truth.expected_route}")
    if route == "auto_approve" and truth.expected_route != "auto_approve":
        g.critical.append(f"{WRONG_AUTO}: expected {truth.expected_route}")

    failed = {c["rule"] for c in checks["checks"] if not c["passed"]} if checks else set()
    if truth.expected_failed:
        g.planted_flagged = set(truth.expected_failed) <= failed
        if not g.planted_flagged:
            g.failures.append(f"planted checks not flagged: {sorted(set(truth.expected_failed) - failed)}")
    else:
        g.false_flag = bool(failed)
        if failed:
            g.failures.append(f"false flag on a clean case: {sorted(failed)}")

    g.unsupported_memo_sentences = _unsupported_memo_sentences(conn, application_id)
    if g.unsupported_memo_sentences:
        g.failures.append(f"{g.unsupported_memo_sentences} memo sentence(s) without support reached the analyst")

    usages = [
        json.loads(r["payload_json"]).get("usage") or {}
        for r in conn.execute(
            "select payload_json from events where application_id = ? and kind = 'model_call'", (application_id,)
        )
    ]
    g.cost_usd = sum(u.get("cost_usd", 0.0) for u in usages)
    return g
