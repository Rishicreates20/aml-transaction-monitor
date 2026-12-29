"""Database connection and SQL file helpers."""

import os

import psycopg

from aml.config import ROOT, rule_rows

DEFAULT_URL = "postgresql://aml:aml@localhost:5432/aml"  # matches docker-compose.yml


def connect(url: str | None = None) -> psycopg.Connection:
    conn = psycopg.connect(url or os.environ.get("DATABASE_URL", DEFAULT_URL))
    if conn.info.server_version < 160000:
        conn.close()
        raise RuntimeError("PostgreSQL 16 or newer is required")
    return conn


def run_sql(conn: psycopg.Connection, filename: str) -> None:
    conn.execute((ROOT / "sql" / filename).read_text(encoding="utf-8"))


def sync_config(conn: psycopg.Connection, cfg: dict) -> None:
    """Replace the config tables with the chosen profile."""
    conn.execute("TRUNCATE rule_config, holidays, fx_rates, ref_channels, ref_countries")
    countries = (ROOT / "reference" / "iso_countries.csv").read_text().split()[1:]
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO rule_config VALUES (%s, %s)", rule_rows(cfg))
        cur.executemany(
            "INSERT INTO holidays VALUES (%s)", [(d,) for d in cfg["business_day"]["holidays"]]
        )
        cur.executemany("INSERT INTO fx_rates VALUES (%s, %s)", list(cfg["fx_to_base"].items()))
        cur.executemany("INSERT INTO ref_channels VALUES (%s)", [(c,) for c in cfg["channels"]])
        cur.executemany("INSERT INTO ref_countries VALUES (%s)", [(c,) for c in countries])
