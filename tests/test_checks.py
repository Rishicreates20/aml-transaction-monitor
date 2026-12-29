"""One test per data quality check, plus the staging and quarantine behaviour."""

import pytest


def test_clean_data_has_no_issues(pipe):
    assert pipe.run(txns=[{}]).checks() == []


@pytest.mark.parametrize(
    ("override", "check"),
    [
        ({"name": ""}, "MISSING_NAME"),
        ({"id_number": " "}, "MISSING_ID_NUMBER"),
        ({"dob": ""}, "MISSING_DOB"),
        ({"address": ""}, "MISSING_ADDRESS"),
        ({"occupation": ""}, "MISSING_OCCUPATION"),
        ({"country": ""}, "MISSING_COUNTRY"),
        ({"id_number": "12-ABC"}, "INVALID_ID_NUMBER"),
        ({"dob": "1990-02-31"}, "INVALID_DOB"),
        ({"dob": "2027-01-01"}, "FUTURE_DOB"),
        ({"country": "UK"}, "INVALID_COUNTRY"),
        ({"risk_rating": "SEVERE"}, "INVALID_RISK_RATING"),
        ({"last_kyc_review": "2022-01-01"}, "KYC_REVIEW_OVERDUE"),
        ({"last_kyc_review": ""}, "KYC_REVIEW_OVERDUE"),
    ],
)
def test_customer_check_flags_but_keeps_the_customer(pipe, override, check):
    pipe.run(customers=[override], txns=[{}])
    assert pipe.checks() == [check]
    assert pipe.rows("SELECT count(*) FROM aml.transactions") == [(1,)]


@pytest.mark.parametrize(("rating", "overdue"), [("HIGH", True), ("MEDIUM", False), ("LOW", False)])
def test_kyc_cycle_depends_on_the_risk_rating(pipe, rating, overdue):
    pipe.run(customers=[{"risk_rating": rating, "last_kyc_review": "2025-10-01"}])
    assert ("KYC_REVIEW_OVERDUE" in pipe.checks()) is overdue


@pytest.mark.parametrize(
    ("override", "check"),
    [
        ({"account_id": ""}, "MISSING_ACCOUNT_ID"),
        ({"customer_id": "C404"}, "ORPHAN_ACCOUNT"),
        ({"opened_at": "soon"}, "INVALID_OPENED_DATE"),
        ({"status": "frozen"}, "INVALID_ACCOUNT_STATUS"),
        ({"status": "closed", "closed_at": "2019-01-01"}, "CLOSED_BEFORE_OPENED"),
        ({"status": "closed"}, "STATUS_DATE_MISMATCH"),
        ({"closed_at": "2026-01-01"}, "STATUS_DATE_MISMATCH"),
    ],
)
def test_account_check(pipe, override, check):
    pipe.run(accounts=[override])
    assert [c for c in pipe.checks() if c != "EMPTY_FILE"] == [check]


@pytest.mark.parametrize(
    ("override", "check"),
    [
        ({"txn_id": ""}, "MISSING_TXN_ID"),
        ({"account_id": "A404"}, "ORPHAN_TRANSACTION"),
        ({"ts": "2026-13-45 10:00:00"}, "INVALID_TIMESTAMP"),
        ({"ts": "2026-12-29 10:00:00"}, "FUTURE_TRANSACTION"),
        ({"amount": "N/A"}, "INVALID_AMOUNT"),
        ({"amount": "NaN"}, "INVALID_AMOUNT"),
        ({"amount": "0"}, "NON_POSITIVE_AMOUNT"),
        ({"amount": "-45.00"}, "NON_POSITIVE_AMOUNT"),
        ({"currency": "XYZ"}, "UNKNOWN_CURRENCY"),
        ({"direction": "sideways"}, "INVALID_DIRECTION"),
        ({"channel": "pigeon"}, "UNKNOWN_CHANNEL"),
    ],
)
def test_unusable_transaction_is_quarantined(pipe, override, check):
    pipe.run(txns=[override])
    assert pipe.checks() == [check]
    assert pipe.rows("SELECT count(*) FROM aml.transactions") == [(0,)]
    assert pipe.rows("SELECT table_name, reasons FROM aml.dq_quarantine") == [
        ("transactions", check)
    ]


@pytest.mark.parametrize(
    ("account", "check"),
    [
        ({"status": "closed", "closed_at": "2026-10-01"}, "TXN_ON_CLOSED_ACCOUNT"),
        ({"opened_at": "2026-10-08"}, "TXN_BEFORE_ACCOUNT_OPENED"),
    ],
)
def test_out_of_lifecycle_transaction_is_flagged_and_still_monitored(pipe, account, check):
    pipe.run(accounts=[account], txns=[{"amount": "12000"}])
    assert pipe.checks() == [check]
    assert len(pipe.alerts("R1")) == 1


def test_customer_without_an_id_is_quarantined(pipe):
    pipe.run(customers=[{}, {"customer_id": "", "name": "No Id", "dob": "1970-01-01"}])
    assert "MISSING_CUSTOMER_ID" in pipe.checks()
    assert pipe.rows("SELECT count(*) FROM aml.customers") == [(1,)]


def test_duplicate_ids_keep_the_first_row(pipe):
    pipe.run(
        customers=[{}, {"name": "Other", "dob": "1970-01-01"}],
        accounts=[{}, {}],
        txns=[{"txn_id": "T1", "amount": "10"}, {"txn_id": "T1", "amount": "99"}],
    )
    assert pipe.checks() == ["DUPLICATE_ACCOUNT_ID", "DUPLICATE_CUSTOMER_ID", "DUPLICATE_TXN_ID"]
    assert pipe.rows("SELECT name FROM aml.customers") == [("Ana Diaz",)]
    assert pipe.rows("SELECT amount FROM aml.transactions") == [(10,)]


def test_duplicate_customer_ignores_case_accents_and_spacing(pipe):
    pipe.run(customers=[{"name": "José O'Neil"}, {"customer_id": "C2", "name": " JOSE  O NEIL"}])
    assert pipe.checks("C2") == ["DUPLICATE_CUSTOMER"]
    assert pipe.rows("SELECT DISTINCT person_id FROM aml.customers") == [("C1",)]


def test_same_name_and_dob_with_different_ids_are_not_merged(pipe):
    pipe.run(customers=[{}, {"customer_id": "C2", "id_number": "900-33-4444"}])
    assert pipe.checks("C2") == ["DUPLICATE_CUSTOMER"]
    assert pipe.rows("SELECT count(DISTINCT person_id) FROM aml.customers") == [(2,)]


def test_similar_name_is_reported_as_a_possible_duplicate(pipe):
    pipe.run(
        customers=[
            {"name": "Katherine Johnson"},
            {"customer_id": "C2", "name": "Katherine Jonson", "id_number": "900-33-4444"},
        ]
    )
    assert pipe.checks("C2") == ["POSSIBLE_DUPLICATE_CUSTOMER"]


@pytest.mark.parametrize("content", ["", "header"])
def test_empty_file_is_reported_and_does_not_crash(pipe, content):
    pipe.run()
    path = pipe.path / "transactions.csv"
    path.write_text(path.read_text().splitlines()[0] if content else "")
    pipe.reload()
    assert pipe.checks() == ["EMPTY_FILE"]


def test_missing_column_fails_and_leaves_the_old_data(pipe):
    pipe.run(txns=[{}])
    pipe.conn.commit()
    (pipe.path / "transactions.csv").write_text("txn_id,amount\nT1,5\n")
    with pytest.raises(ValueError, match="missing columns: account_id"):
        pipe.reload()
    assert pipe.rows("SELECT count(*) FROM aml.transactions") == [(1,)]


def test_row_with_wrong_column_count_is_quarantined(pipe):
    pipe.run(txns=[{}])
    with (pipe.path / "transactions.csv").open("a") as f:
        f.write("T9,A1\n")
    assert pipe.reload().checks() == ["MALFORMED_ROW"]


def test_quoted_fields_and_latin1_files(pipe):
    pipe.run(customers=[{"name": 'Zoë "Zo" Núñez, Jr', "address": "1 Main St\nFlat 2"}])
    path = pipe.path / "customers.csv"
    path.write_bytes(path.read_text(encoding="utf-8").encode("latin-1"))
    pipe.reload()
    assert pipe.rows("SELECT name, name_norm FROM aml.customers") == [
        ('Zoë "Zo" Núñez, Jr', "zoe zo nunez jr")
    ]


def test_repeated_column_name_fails(pipe):
    pipe.run(txns=[{}])
    path = pipe.path / "transactions.csv"
    header, row = path.read_text().splitlines()
    path.write_text(f"{header},amount\n{row},99\n")
    with pytest.raises(ValueError, match="repeats columns: amount"):
        pipe.reload()


def test_blank_first_line_fails(pipe):
    pipe.run(txns=[{}])
    path = pipe.path / "transactions.csv"
    path.write_text("\n" + path.read_text())
    with pytest.raises(ValueError, match="missing columns"):
        pipe.reload()


def test_source_row_is_the_line_in_the_file(pipe):
    pipe.run(customers=[{"address": "1 Main St\nFlat 2"}, {"customer_id": "C2", "country": "UK"}])
    # The header is line 1, the first customer fills lines 2 and 3
    assert pipe.rows(
        "SELECT source_row FROM aml.dq_issues WHERE check_name = 'INVALID_COUNTRY'"
    ) == [(4,)]
