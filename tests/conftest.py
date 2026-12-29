"""Small hand-made fixtures. Each test builds its own few rows and runs the real SQL."""

import copy
import csv
import os

import pytest

from aml.config import load_config
from aml.db import connect
from aml.load import COLUMNS, apply_rules, load

TEST_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://aml:aml@localhost:5432/aml_test")

CUSTOMER = dict(
    customer_id="C1",
    name="Ana Diaz",
    dob="1980-05-01",
    id_number="900-11-2222",
    address="1 Main St",
    occupation="Teacher",
    country="US",
    risk_rating="LOW",
    created_at="2020-01-01",
    last_kyc_review="2026-01-10",
)
ACCOUNT = dict(
    account_id="A1",
    customer_id="C1",
    type="checking",
    status="active",
    opened_at="2020-01-01",
    closed_at="",
)
TXN = dict(
    account_id="A1",
    ts="2026-10-07 10:00:00",
    amount="100.00",
    currency="USD",
    direction="in",
    channel="cash",
    branch="BR001",
    counterparty="Someone",
)


@pytest.fixture(scope="session")
def database():
    conn = connect(TEST_URL)
    # The tests drop the schema, so refuse to touch anything but a test database.
    assert "test" in conn.info.dbname, "TEST_DATABASE_URL must point to a database named *test*"
    yield conn
    conn.close()


class Pipeline:
    """Run the load and the rules on a handful of rows."""

    def __init__(self, conn, path):
        self.conn, self.path = conn, path
        self.cfg = copy.deepcopy(load_config("US"))

    def use(self, profile):
        self.cfg = copy.deepcopy(load_config(profile))

    def write(self, table, rows):
        with (self.path / f"{table}.csv").open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, COLUMNS[table])
            writer.writeheader()
            writer.writerows(rows)

    def run(self, customers=None, accounts=None, txns=()):
        """Rows are overrides on top of the valid defaults above."""
        self.write("customers", [CUSTOMER | c for c in (customers or [{}])])
        self.write("accounts", [ACCOUNT | a for a in (accounts or [{}])])
        self.write("transactions", [{"txn_id": f"T{i}"} | TXN | t for i, t in enumerate(txns, 1)])
        return self.reload()

    def reload(self):
        load(self.conn, self.cfg, self.path)
        apply_rules(self.conn)
        return self

    def rows(self, sql):
        return self.conn.execute(sql).fetchall()

    def alerts(self, rule):
        """[(customer_id, score, reason)] for one rule, such as 'R2'."""
        return self.rows(f"""SELECT customer_id, score, reason FROM aml.alerts
                             WHERE rule LIKE '{rule}%' ORDER BY window_start""")

    def checks(self, record_id=None):
        rows = self.rows("SELECT record_id, check_name FROM aml.dq_issues ORDER BY 2")
        return [c for r, c in rows if record_id in (None, r)]


@pytest.fixture
def pipe(database, tmp_path):
    database.rollback()
    database.execute("DROP SCHEMA IF EXISTS aml CASCADE")
    database.commit()
    return Pipeline(database, tmp_path)
