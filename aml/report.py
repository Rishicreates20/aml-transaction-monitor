"""Write the CTR report (CSV and Excel) and the alerts workbook."""

import csv
from datetime import date
from pathlib import Path

import pandas as pd
import psycopg
import xlsxwriter
from xlsxwriter.utility import xl_rowcol_to_cell

from aml.evaluate import RULES, query

BANDS = ["Mandatory", "High", "Medium", "Low"]
STATUSES = ["Open", "Escalated", "Closed"]
SEVERITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW"]

CTR_SQL = """
SELECT r.customer_id, r.name AS customer_name, r.accounts, r.period_start,
       CASE r.direction WHEN 'in' THEN 'Cash in' ELSE 'Cash out' END AS direction,
       r.total_cash, r.txn_count, r.branches, r.filing_due,
       r.filing_due - aml.cfg_text('as_of_date')::date AS days_left,
       CASE WHEN r.kyc_gaps <> '' THEN 'BLOCKED: KYC incomplete'
            ELSE 'Ready to file' END AS filing_status,
       CASE WHEN a.status = 'Closed' THEN 'Filed'
            WHEN r.filing_due < aml.cfg_text('as_of_date')::date THEN 'PAST DUE'
            WHEN r.filing_due <= aml.cfg_text('as_of_date')::date + 5 THEN 'Due soon'
            ELSE 'On time' END AS deadline,
       r.kyc_gaps, a.status AS review_status
FROM aml.v_r1_ctr r
JOIN aml.alerts a ON a.alert_id = 'R1-' || upper(left(md5(
     concat_ws('|', r.customer_id, r.period_start, r.direction)), 10))
ORDER BY r.filing_due, r.customer_id, r.direction
"""
LINES_SQL = """
SELECT customer_id, period_start,
       CASE direction WHEN 'in' THEN 'Cash in' ELSE 'Cash out' END AS direction,
       txn_id, account_id, ts AS timestamp, amount, branch
FROM aml.v_ctr_lines ORDER BY period_start, customer_id, direction, ts, txn_id
"""
ALERTS_SQL = """
SELECT a.alert_id, a.rule, a.risk_band, a.score, a.customer_id, c.name AS customer_name,
       a.account_id, a.reason, a.window_start, a.window_end, a.status
FROM aml.alerts a JOIN aml.customers c USING (customer_id)
ORDER BY a.score DESC NULLS LAST, a.window_start, a.alert_id
"""
DQ_SQL = """
SELECT severity, check_name, table_name, record_id, source_row, action, detail
FROM aml.dq_issues
ORDER BY array_position(ARRAY['CRITICAL','HIGH','MEDIUM','LOW'], severity), check_name, source_row
"""
WIDTHS = {
    "reason": 100,
    "detail": 70,
    "customer_name": 24,
    "accounts": 26,
    "branches": 22,
    "check_name": 30,
    "filing_status": 25,
    "kyc_gaps": 24,
    "rule": 17,
    "window_start": 17,
    "window_end": 17,
    "timestamp": 17,
    "alert_id": 15,
    "total_cash": 15,
    "amount": 15,
}


class Workbook:
    """A thin layer over XlsxWriter so every sheet has the same look."""

    def __init__(self, path: Path, symbol: str):
        # Text that starts with "=" must stay text: names come from outside.
        self.book = xlsxwriter.Workbook(
            path, {"strings_to_formulas": False, "strings_to_urls": False}
        )
        add = self.book.add_format
        self.title = add({"bold": True, "font_size": 15, "font_color": "#1F3A5F"})
        self.note = add({"font_color": "#595959", "italic": True})
        self.head = add(
            {
                "bold": True,
                "font_color": "white",
                "bg_color": "#1F3A5F",
                "border": 1,
                "border_color": "#D9D9D9",
                "valign": "vcenter",
            }
        )
        self.label = add({"border": 1, "border_color": "#D9D9D9"})
        self.total = add({"bold": True, "top": 1, "bg_color": "#EEF2F7"})
        self.formats = {
            "date": add({"num_format": "yyyy-mm-dd"}),
            "time": add({"num_format": "yyyy-mm-dd hh:mm"}),
            "money": add({"num_format": f'"{symbol}"#,##0.00'}),
        }
        self.bands = {
            "High": add({"bg_color": "#F8CBAD", "font_color": "#7B2C0B"}),
            "Medium": add({"bg_color": "#FFE699", "font_color": "#6B5000"}),
            "Low": add({"bg_color": "#E2EFDA", "font_color": "#375623"}),
            "Mandatory": add({"bg_color": "#D6E4F5", "font_color": "#1F3A5F"}),
            "BLOCKED: KYC incomplete": add({"bg_color": "#F8CBAD", "font_color": "#7B2C0B"}),
            "PAST DUE": add({"bg_color": "#F8CBAD", "font_color": "#7B2C0B"}),
            "Due soon": add({"bg_color": "#FFE699", "font_color": "#6B5000"}),
            "CRITICAL": add({"bg_color": "#F8CBAD", "font_color": "#7B2C0B"}),
            "HIGH": add({"bg_color": "#FFE699", "font_color": "#6B5000"}),
        }

    def format_for(self, column: str):
        if column in ("period_start", "filing_due"):
            return self.formats["date"]
        if column in ("window_start", "window_end", "timestamp"):
            return self.formats["time"]
        return self.formats["money"] if column in ("total_cash", "amount") else None

    def table(self, name: str, df: pd.DataFrame, highlight: tuple[str, ...] = ()):
        sheet = self.book.add_worksheet(name)
        sheet.freeze_panes(1, 0)
        sheet.set_landscape()
        sheet.fit_to_pages(1, 0)
        sheet.repeat_rows(0)
        sheet.set_row(0, 20)
        for col, column in enumerate(df.columns):
            sheet.write_string(0, col, heading(column), self.head)
            fmt = self.format_for(column)
            sheet.set_column(col, col, WIDTHS.get(column, max(12, len(column) + 3)), fmt)
            for row, value in enumerate(df[column].tolist(), start=1):
                if pd.isna(value):
                    continue
                if isinstance(value, pd.Timestamp | date):
                    sheet.write_datetime(row, col, value, fmt)
                elif isinstance(value, str):
                    sheet.write_string(row, col, value)
                else:
                    sheet.write_number(row, col, float(value), fmt)
            if column in highlight and len(df):
                for text, style in self.bands.items():
                    sheet.conditional_format(
                        1,
                        col,
                        len(df),
                        col,
                        {"type": "cell", "criteria": "==", "value": f'"{text}"', "format": style},
                    )
        sheet.autofilter(0, 0, max(len(df), 1), len(df.columns) - 1)
        return sheet

    def cross_tab(
        self,
        sheet,
        row: int,
        title: str,
        df: pd.DataFrame,
        source: str,
        index: tuple[str, list],
        columns: tuple[str, list],
    ) -> int:
        """Live COUNTIFS table over a data sheet. Returns the next free row."""
        (row_field, row_values), (col_field, col_values) = index, columns

        def column_range(field: str) -> str:
            col = df.columns.get_loc(field)
            first = xl_rowcol_to_cell(1, col, row_abs=True, col_abs=True)
            last = xl_rowcol_to_cell(max(len(df), 1), col, row_abs=True, col_abs=True)
            return f"'{source}'!{first}:{last}"

        sheet.write_string(row, 0, title, self.head)
        for c, value in enumerate([*col_values, "Total"], start=1):
            sheet.write_string(row, c, value, self.head)
        for r, row_value in enumerate(row_values, start=row + 1):
            sheet.write_string(r, 0, row_value, self.label)
            for c, col_value in enumerate(col_values, start=1):
                # The value is stored too, so viewers that do not recalculate show it.
                count = int(((df[row_field] == row_value) & (df[col_field] == col_value)).sum())
                sheet.write_formula(
                    r,
                    c,
                    f"=COUNTIFS({column_range(row_field)},$A{r + 1},"
                    f"{column_range(col_field)},{xl_rowcol_to_cell(row, c, row_abs=True)})",
                    self.label,
                    count,
                )
            cells = f"{xl_rowcol_to_cell(r, 1)}:{xl_rowcol_to_cell(r, len(col_values))}"
            in_row = (df[row_field] == row_value) & df[col_field].isin(col_values)
            sheet.write_formula(
                r, len(col_values) + 1, f"=SUM({cells})", self.total, int(in_row.sum())
            )
        end = row + len(row_values) + 1
        sheet.write_string(end, 0, "Total", self.total)
        for c, value in enumerate([*col_values, None], start=1):
            known = df[row_field].isin(row_values) & df[col_field].isin(col_values)
            count = int((known & (df[col_field] == value)).sum() if value else known.sum())
            cells = f"{xl_rowcol_to_cell(row + 1, c)}:{xl_rowcol_to_cell(end - 1, c)}"
            formula = f"=SUM({cells})" if row_values else "=0"
            sheet.write_formula(end, c, formula, self.total, count)
        return end + 3


def heading(column: str) -> str:
    """customer_id becomes Customer ID."""
    words = column.replace("_", " ").title()
    return words.replace("Id", "ID").replace("Kyc", "KYC")


def safe_csv(value):
    """Stop spreadsheet programs from running a cell that starts like a formula."""
    text = isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r"))
    return "'" + value if text else value


def write_ctr(conn: psycopg.Connection, cfg: dict, out_dir: Path) -> int:
    ctr, lines = query(conn, CTR_SQL), query(conn, LINES_SQL)
    with (out_dir / "ctr_report.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(ctr.columns)
        writer.writerows([safe_csv(v) for v in row] for row in ctr.itertuples(index=False))

    wb = Workbook(out_dir / "ctr_report.xlsx", cfg["symbol"])
    wb.table("CTR report", ctr, highlight=("filing_status", "deadline"))
    wb.table("Cash transactions", lines)
    wb.book.close()
    return len(ctr)


def write_alerts(conn: psycopg.Connection, cfg: dict, out_dir: Path) -> int:
    alerts, dq = query(conn, ALERTS_SQL), query(conn, DQ_SQL)
    wb = Workbook(out_dir / "alerts_workbook.xlsx", cfg["symbol"])
    summary = wb.book.add_worksheet("Summary")
    summary.hide_gridlines(2)
    summary.fit_to_pages(1, 1)
    summary.set_column(0, 0, 32)
    summary.set_column(1, 6, 13)
    summary.write_string(0, 0, "AML alerts for review", wb.title)
    summary.write_string(
        1,
        0,
        f"Data to {cfg['data']['as_of_date']}. Synthetic data. The counts "
        "are live formulas over the other sheets.",
        wb.note,
    )
    row = wb.cross_tab(
        summary,
        3,
        "Alerts by rule and risk band",
        alerts,
        "Alerts",
        ("rule", RULES),
        ("risk_band", BANDS),
    )
    row = wb.cross_tab(
        summary,
        row,
        "Alerts by rule and status",
        alerts,
        "Alerts",
        ("rule", RULES),
        ("status", STATUSES),
    )
    wb.cross_tab(
        summary,
        row,
        "Data quality issues by check",
        dq,
        "Data quality",
        ("check_name", sorted(dq["check_name"].unique())),
        ("severity", SEVERITIES),
    )

    sheet = wb.table("Alerts", alerts, highlight=("risk_band",))
    if len(alerts):
        col = alerts.columns.get_loc("status")
        sheet.data_validation(1, col, len(alerts), col, {"validate": "list", "source": STATUSES})
    wb.table("Data quality", dq, highlight=("severity",))
    wb.book.close()
    return len(alerts)


def write_reports(conn: psycopg.Connection, cfg: dict, out_dir: Path) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    return {"ctr": write_ctr(conn, cfg, out_dir), "alerts": write_alerts(conn, cfg, out_dir)}
