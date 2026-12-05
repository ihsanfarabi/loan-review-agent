"""The only module that writes decisions and disbursements, each at most once."""

import sqlite3
from datetime import datetime

from loan_agent import db


def _in_transaction(conn: sqlite3.Connection, work) -> bool:
    conn.execute("begin immediate")
    try:
        result = work()
        conn.execute("commit")
        return result
    except BaseException:
        conn.execute("rollback")
        raise


def decide(
    conn: sqlite3.Connection, application_id: str, approve: bool, by: str, note: str, now: datetime
) -> bool:
    """Record the decision once. True only for the caller that wrote it."""
    if by == "system" and not approve:
        raise ValueError("the system never declines")
    decision = "approved" if approve else "declined"

    def work() -> bool:
        cur = conn.execute(
            "insert into decisions(application_id, decision, decided_by, note, decided_at)"
            " values (?,?,?,?,?) on conflict(application_id) do nothing",
            (application_id, decision, by, note, now.isoformat()),
        )
        if cur.rowcount != 1:
            return False
        db.set_status(conn, application_id, decision)
        db.log_event(conn, application_id, "decision", {"decision": decision, "by": by})
        return True

    return _in_transaction(conn, work)


def disburse(conn: sqlite3.Connection, application_id: str, now: datetime) -> bool:
    """Pay out an approved application once. True only for the caller that wrote it."""
    row = conn.execute(
        "select decision from decisions where application_id = ?", (application_id,)
    ).fetchone()
    if row is None or row["decision"] != "approved":
        raise ValueError("only an approved application can be disbursed")

    def work() -> bool:
        cur = conn.execute(
            "insert into disbursements(application_id, amount, created_at)"
            " select id, amount, ? from applications where id = ?"
            " on conflict(application_id) do nothing",
            (now.isoformat(), application_id),
        )
        if cur.rowcount != 1:
            return False
        db.set_status(conn, application_id, "disbursed")
        db.log_event(conn, application_id, "disbursement", {})
        return True

    return _in_transaction(conn, work)
