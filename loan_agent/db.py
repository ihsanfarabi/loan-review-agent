"""SQLite schema and small write helpers."""

import json
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from loan_agent import rules

SCHEMA = """
create table if not exists applications (
    id text primary key,
    name text not null,
    employer_declared text not null,
    amount integer not null,
    tenor integer not null,
    declared_installments integer not null,
    applied_on text not null,
    status text not null,
    created_at text not null
);
create table if not exists documents (
    id text primary key,
    application_id text not null references applications(id),
    kind text not null check (kind in ('payslip','statement')),
    path text not null,
    text text,
    readable integer
);
create table if not exists extractions (
    document_id text primary key references documents(id),
    fields_json text not null,
    model text,
    usage_json text
);
create table if not exists checks (
    application_id text primary key references applications(id),
    result_json text not null,
    dsr_bp integer
);
create table if not exists memos (
    application_id text primary key references applications(id),
    sentences_json text not null,
    dropped_json text,
    usage_json text
);
create table if not exists decisions (
    application_id text primary key references applications(id),
    decision text not null check (decision in ('approved','declined')),
    decided_by text not null,
    note text not null,
    decided_at text not null
);
create table if not exists disbursements (
    id integer primary key autoincrement,
    application_id text not null unique references applications(id),
    amount integer not null,
    created_at text not null
);
create table if not exists events (
    id integer primary key autoincrement,
    application_id text not null,
    kind text not null,
    payload_json text not null,
    at text not null
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=5000")
    conn.execute("pragma foreign_keys=on")
    conn.executescript(SCHEMA)
    return conn


def create_application(
    conn: sqlite3.Connection, app: rules.Application, name: str, now: datetime
) -> str:
    app_id = "APP-" + secrets.token_hex(3).upper()
    conn.execute(
        "insert into applications(id, name, employer_declared, amount, tenor,"
        " declared_installments, applied_on, status, created_at)"
        " values (?,?,?,?,?,?,?,?,?)",
        (
            app_id,
            name,
            app.employer_declared,
            app.amount,
            app.tenor,
            app.declared_installments,
            app.applied_on.isoformat(),
            "processing",
            now.isoformat(),
        ),
    )
    return app_id


def add_document(
    conn: sqlite3.Connection,
    application_id: str,
    kind: Literal["payslip", "statement"],
    path: Path,
) -> str:
    doc_id = "DOC-" + secrets.token_hex(4).upper()
    conn.execute(
        "insert into documents(id, application_id, kind, path) values (?,?,?,?)",
        (doc_id, application_id, kind, str(path)),
    )
    return doc_id


def set_status(conn: sqlite3.Connection, application_id: str, status: str) -> None:
    conn.execute("update applications set status = ? where id = ?", (status, application_id))


def log_event(conn: sqlite3.Connection, application_id: str, kind: str, payload: dict) -> None:
    conn.execute(
        "insert into events(application_id, kind, payload_json, at) values (?,?,?,?)",
        (application_id, kind, json.dumps(payload, default=str), datetime.now(timezone.utc).isoformat()),
    )
