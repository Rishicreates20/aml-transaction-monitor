"""Load the raw CSVs: staging, checks, quarantine, curated tables. One transaction."""

import csv
import io
import logging
from pathlib import Path

import psycopg

from aml.db import run_sql, sync_config

log = logging.getLogger(__name__)

COLUMNS = {
    "customers": [
        "customer_id",
        "name",
        "dob",
        "id_number",
        "address",
        "occupation",
        "country",
        "risk_rating",
        "created_at",
        "last_kyc_review",
    ],
    "accounts": ["account_id", "customer_id", "type", "status", "opened_at", "closed_at"],
    "transactions": [
        "txn_id",
        "account_id",
        "ts",
        "amount",
        "currency",
        "direction",
        "channel",
        "branch",
        "counterparty",
    ],
}


def read_text(path: Path) -> str:
    """UTF-8 (with or without BOM), else Latin-1, which older exports still use."""
    raw = path.read_bytes().replace(b"\x00", b"")  # PostgreSQL text cannot hold NUL
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        log.warning("%s is not UTF-8; reading it as Latin-1", path.name)
        return raw.decode("latin-1")


def stage(conn: psycopg.Connection, table: str, path: Path) -> int:
    """Copy one CSV into its staging table. Returns the number of data rows."""
    expected = COLUMNS[table]
    reader = csv.reader(io.StringIO(read_text(path), newline=""))  # RFC 4180 quoting
    header = [h.strip().lower() for h in next(reader, [])]
    if header and (missing := [c for c in expected if c not in header]):
        raise ValueError(f"{path.name} is missing columns: {', '.join(missing)}")

    rows = 0
    copy = f"COPY stg_{table} (source_row, malformed, {', '.join(expected)}) FROM STDIN"
    with conn.cursor().copy(copy) as out:
        for row_no, row in enumerate(reader, start=2):
            if not row:  # blank line
                continue
            record = dict(zip(header, row, strict=False))
            out.write_row([row_no, len(row) != len(header), *(record.get(c) for c in expected)])
            rows += 1
    if rows == 0:
        log.warning("%s has no data rows", path.name)
        conn.execute(
            """INSERT INTO dq_issues (table_name, check_name, severity, action, detail)
               VALUES (%s, 'EMPTY_FILE', 'CRITICAL', 'FLAG', %s)""",
            (table, f"{path.name} has no data rows"),
        )
    return rows


def load(conn: psycopg.Connection, cfg: dict, data_dir: Path) -> dict[str, int]:
    """Full refresh. Running it twice gives the same tables; an error changes nothing."""
    with conn.transaction():
        run_sql(conn, "01_schema.sql")
        sync_config(conn, cfg)
        conn.execute(
            """TRUNCATE stg_customers, stg_accounts, stg_transactions, dq_issues, dq_quarantine,
                        customers, accounts, transactions RESTART IDENTITY"""
        )
        counts = {t: stage(conn, t, data_dir / f"{t}.csv") for t in COLUMNS}
        for step in ("02_checks_customers", "03_checks_accounts", "04_checks_transactions"):
            run_sql(conn, f"{step}.sql")
    return counts


def apply_rules(conn: psycopg.Connection) -> int:
    """Create the rule views and refresh the alerts table. Returns the alert count."""
    with conn.transaction():
        run_sql(conn, "05_rules.sql")
        run_sql(conn, "06_refresh_alerts.sql")
        return conn.execute("SELECT count(*) FROM alerts").fetchone()[0]
