"""Compare the alerts and data quality issues with the planted answers."""

from pathlib import Path

import pandas as pd
import psycopg

RULES = ["R1 CTR", "R2 Structuring", "R3 Velocity", "R4 Pass-through", "R5 Dormant"]


def ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def score_rules(truth: pd.DataFrame, alerts: pd.DataFrame) -> pd.DataFrame:
    """Customer level: a rule is right when it alerts on a customer labelled for that rule."""
    suspicious = set(truth["customer_id"])
    rows = []
    for rule in RULES:
        labelled = set(truth.loc[truth["pattern"] == rule, "customer_id"])
        alerted = set(alerts.loc[alerts["rule"] == rule, "customer_id"])
        hit = labelled & alerted
        rows.append(
            {
                "rule": rule,
                "labelled": len(labelled),
                "alerted": len(alerted),
                "caught": len(hit),
                "missed": len(labelled - alerted),
                "other_pattern": len((alerted - labelled) & suspicious),
                "false_positives": len(alerted - suspicious),
                "precision": ratio(len(hit), len(alerted)),
                "recall": ratio(len(hit), len(labelled)),
            }
        )
    # R1 is a legal reporting duty, so the overall suspicion figure leaves it out.
    planted = set(truth.loc[truth["pattern"] != "R1 CTR", "customer_id"])
    alerted = set(alerts.loc[alerts["rule"] != "R1 CTR", "customer_id"])
    hit = planted & alerted
    rows.append(
        {
            "rule": "R2-R5 combined",
            "labelled": len(planted),
            "alerted": len(alerted),
            "caught": len(hit),
            "missed": len(planted - alerted),
            "other_pattern": len((alerted - planted) & suspicious),
            "false_positives": len(alerted - suspicious),
            "precision": ratio(len(hit), len(alerted)),
            "recall": ratio(len(hit), len(planted)),
        }
    )
    return pd.DataFrame(rows)


def score_checks(truth: pd.DataFrame, issues: pd.DataFrame) -> pd.DataFrame:
    keys = ["table_name", "record_id", "check_name"]
    truth, issues = truth[keys].drop_duplicates(), issues[keys].drop_duplicates()
    found = truth.merge(issues, on=keys)
    out = pd.DataFrame(
        {
            "planted": truth.groupby("check_name").size(),
            "found": found.groupby("check_name").size(),
            "reported": issues.groupby("check_name").size(),
        }
    )
    return out[out["planted"].notna()].fillna(0).astype(int).reset_index()


def query(conn: psycopg.Connection, sql: str) -> pd.DataFrame:
    cur = conn.execute(sql)
    return pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])


def evaluate(conn: psycopg.Connection, data_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    truth = pd.read_csv(data_dir / "ground_truth.csv")
    person = query(conn, "SELECT customer_id, person_id FROM aml.customers")
    person = dict(zip(person["customer_id"], person["person_id"], strict=True))
    truth["customer_id"] = truth["customer_id"].map(lambda c: person.get(c, c))
    rules = score_rules(truth, query(conn, "SELECT customer_id, rule FROM aml.alerts"))
    issues = query(conn, "SELECT table_name, record_id, check_name FROM aml.dq_issues")
    return rules, score_checks(pd.read_csv(data_dir / "dq_truth.csv"), issues)


def to_markdown(df: pd.DataFrame) -> str:
    def cell(column, value):
        if column in ("precision", "recall"):
            return "n/a" if pd.isna(value) else f"{value:.0%}"
        return str(value)

    lines = [
        "| " + " | ".join(c.replace("_", " ") for c in df.columns) + " |",
        "|" + "---|" * len(df.columns),
    ]
    for row in df.to_dict("records"):
        lines.append("| " + " | ".join(cell(c, v) for c, v in row.items()) + " |")
    return "\n".join(lines)
