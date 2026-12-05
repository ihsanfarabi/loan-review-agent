import threading

import pytest

from loan_agent import db, review


def test_decide_only_once(conn, app_id, now):
    assert review.decide(conn, app_id, True, "analyst", "ok", now) is True
    assert review.decide(conn, app_id, False, "analyst2", "no", now) is False
    rows = conn.execute("select * from decisions").fetchall()
    assert len(rows) == 1 and rows[0]["decision"] == "approved"
    status = conn.execute("select status from applications where id=?", (app_id,)).fetchone()
    assert status["status"] == "approved"


def test_decide_concurrent(tmp_path, app_id, conn, now):
    path = conn.execute("pragma database_list").fetchone()["file"]
    conns = [db.connect(path), db.connect(path)]
    barrier = threading.Barrier(2)
    results = []

    def run(c, approve, by):
        barrier.wait()
        results.append(review.decide(c, app_id, approve, by, "", now))

    threads = [
        threading.Thread(target=run, args=(conns[0], True, "a")),
        threading.Thread(target=run, args=(conns[1], False, "b")),
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [False, True]
    assert conn.execute("select count(*) n from decisions").fetchone()["n"] == 1
    [c.close() for c in conns]


def test_system_cannot_decline(conn, app_id, now):
    with pytest.raises(ValueError):
        review.decide(conn, app_id, False, "system", "", now)
    assert conn.execute("select count(*) n from decisions").fetchone()["n"] == 0


def test_disburse_once_and_requires_approval(conn, app_id, now):
    with pytest.raises(ValueError):
        review.disburse(conn, app_id, now)
    review.decide(conn, app_id, True, "system", "auto", now)
    assert review.disburse(conn, app_id, now) is True
    assert review.disburse(conn, app_id, now) is False
    rows = conn.execute("select * from disbursements").fetchall()
    assert len(rows) == 1 and rows[0]["amount"] == 8_000_000
    status = conn.execute("select status from applications where id=?", (app_id,)).fetchone()
    assert status["status"] == "disbursed"


def test_disburse_declined_raises(conn, app_id, now):
    review.decide(conn, app_id, False, "analyst", "no", now)
    with pytest.raises(ValueError):
        review.disburse(conn, app_id, now)
