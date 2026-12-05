from datetime import date, datetime

import pytest

from loan_agent import db, rules, synth

NOW = datetime(2026, 11, 20, 9, 0)


@pytest.fixture
def now():
    return NOW


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "loan.db")
    yield c
    c.close()


@pytest.fixture
def app_id(conn):
    app = rules.Application(8_000_000, 12, "PT Sinar Jaya Abadi", 0, date(2026, 11, 20))
    return db.create_application(conn, app, "Ayu Lestari", NOW)


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    return synth.write_dataset(tmp_path_factory.mktemp("dataset"))
