"""Rules R1 to R5 on hand-made transactions. As-of date: 2026-12-28 (a Monday)."""

from datetime import date, datetime, timedelta

import pytest


def cash(ts, amount, **extra):
    return {"ts": ts, "amount": str(amount), "channel": "cash", **extra}


def quiet_baseline(days=35, amount=50, start="2026-10-01"):
    """One small card payment a day, so there is a history to compare with."""
    first = datetime.fromisoformat(start + " 12:00:00")
    return [
        {
            "ts": str(first + timedelta(days=d)),
            "amount": str(amount + d % 3),
            "channel": "card",
            "direction": "out",
        }
        for d in range(days)
    ]


# -- R1 CTR -------------------------------------------------------------------------------
def test_ctr_needs_more_than_the_limit(pipe):
    assert pipe.run(txns=[cash("2026-10-07 10:00:00", 10000)]).alerts("R1") == []
    assert len(pipe.run(txns=[cash("2026-10-07 10:00:00", 10000.01)]).alerts("R1")) == 1


def test_ctr_adds_up_accounts_and_branches(pipe):
    pipe.run(
        accounts=[{}, {"account_id": "A2"}],
        txns=[
            cash("2026-10-07 10:00:00", 6000),
            cash("2026-10-07 15:00:00", 5000, account_id="A2", branch="BR002"),
        ],
    )
    assert pipe.rows(
        "SELECT total_cash, txn_count, accounts, branches, filing_due FROM aml.v_r1_ctr"
    ) == [(11000, 2, "A1, A2", "BR001, BR002", date(2026, 10, 22))]


def test_ctr_never_nets_or_pools_cash_in_and_cash_out(pipe):
    pipe.run(
        txns=[cash("2026-10-07 10:00:00", 6000), cash("2026-10-07 11:00:00", 6000, direction="out")]
    )
    assert pipe.alerts("R1") == []
    pipe.run(
        txns=[
            cash("2026-10-07 10:00:00", 12000),
            cash("2026-10-07 11:00:00", 11000, direction="out"),
        ]
    )
    assert pipe.rows("SELECT direction, total_cash FROM aml.v_r1_ctr ORDER BY 1") == [
        ("in", 12000),
        ("out", 11000),
    ]


@pytest.mark.parametrize(
    ("ts", "expected"),
    [
        ("2026-10-07 17:59:00", date(2026, 10, 7)),  # Wednesday, before the cutoff
        ("2026-10-07 18:00:00", date(2026, 10, 8)),  # after the cutoff
        ("2026-10-10 10:00:00", date(2026, 10, 13)),  # Saturday, and Monday is Columbus Day
        ("2026-12-24 19:00:00", date(2026, 12, 28)),  # Christmas Eve night: Fri holiday, weekend
    ],
)
def test_business_day_rolls_forward(pipe, ts, expected):
    pipe.run(txns=[cash(ts, 100)])
    assert pipe.rows("SELECT business_date FROM aml.transactions") == [(expected,)]


def test_ctr_joins_weekend_and_monday_deposits(pipe):
    pipe.run(txns=[cash("2026-10-17 10:00:00", 6000), cash("2026-10-19 10:00:00", 6000)])
    assert len(pipe.alerts("R1")) == 1


def test_ctr_sees_one_person_behind_two_customer_records(pipe):
    pipe.run(
        customers=[{}, {"customer_id": "C2", "name": "ANA DIAZ"}],
        accounts=[{}, {"account_id": "A2", "customer_id": "C2"}],
        txns=[
            cash("2026-10-07 10:00:00", 6000),
            cash("2026-10-07 11:00:00", 6000, account_id="A2"),
        ],
    )
    assert [a[0] for a in pipe.alerts("R1")] == ["C1"]


def test_ctr_with_missing_kyc_is_listed_but_blocked(pipe):
    pipe.run(
        customers=[{"address": "", "id_number": "bad"}], txns=[cash("2026-10-07 10:00:00", 12000)]
    )
    assert pipe.rows("SELECT kyc_gaps FROM aml.v_r1_ctr") == [("id_number (invalid), address",)]


def test_ctr_converts_foreign_cash(pipe):
    pipe.run(txns=[cash("2026-10-07 10:00:00", 9500, currency="EUR")])  # 9,500 x 1.10
    assert pipe.rows("SELECT total_cash FROM aml.v_r1_ctr") == [(10450,)]


def test_india_ctr_is_monthly_and_leaves_small_entries_out_of_the_lines(pipe):
    pipe.use("IN")
    inr = {"currency": "INR"}
    pipe.run(
        customers=[{"id_number": "ABCDE1234F", "country": "IN"}],
        txns=[
            cash("2026-10-05 10:00:00", 600000, **inr),
            cash("2026-10-20 10:00:00", 380000, **inr),
            cash("2026-10-31 20:00:00", 40000, **inr),
            cash("2026-11-02 10:00:00", 900000, **inr),
        ],
    )
    assert pipe.rows("SELECT total_cash, txn_count, filing_due FROM aml.v_r1_ctr") == [
        (1020000, 3, date(2026, 11, 15))
    ]
    assert pipe.rows("SELECT count(*) FROM aml.v_ctr_lines") == [(2,)]
    assert "₹1,020,000" in pipe.alerts("R1")[0][2]


# -- R2 structuring -----------------------------------------------------------------------
def test_structuring_reason_is_plain_english(pipe):
    pipe.run(
        txns=[
            cash(f"2026-10-{d:02d} 10:00:00", a)
            for d, a in [(5, 9200), (6, 9500), (7, 9900), (9, 9400)]
        ]
    )
    [(customer, score, reason)] = pipe.alerts("R2")
    assert (customer, score) == ("C1", 70)
    assert reason == (
        "4 cash deposits of $9,200-$9,900 in 5 day(s), $38,000 in total, "
        "each at or under the $10,000 CTR limit"
    )


@pytest.mark.parametrize(
    ("days", "amounts", "count"),
    [
        ([5, 6], [9500, 9500], 0),  # only two
        ([5, 6, 11], [9500, 9500, 9500], 1),  # day 1 to day 7
        ([5, 6, 12], [9500, 9500, 9500], 0),  # the third is on day 8
        ([5, 6, 7], [5000, 10000, 9500], 1),  # both ends of the band count
        ([5, 6, 7], [4999.99, 9500, 9500], 0),  # just under the band
        ([5, 6, 7, 26, 27, 28], [9500] * 6, 2),  # two separate episodes
    ],
)
def test_structuring_boundaries(pipe, days, amounts, count):
    pipe.run(
        txns=[cash(f"2026-10-{d:02d} 10:00:00", a) for d, a in zip(days, amounts, strict=True)]
    )
    assert len(pipe.alerts("R2")) == count


def test_structuring_merges_a_long_run_into_one_alert(pipe):
    pipe.run(txns=[cash(f"2026-10-{d:02d} 10:00:00", 9000) for d in range(1, 15)])
    [(_, score, reason)] = pipe.alerts("R2")
    assert reason.startswith("14 cash deposits") and score == 100


def test_structuring_ignores_withdrawals_and_wires(pipe):
    pipe.run(
        txns=[cash(f"2026-10-0{d} 10:00:00", 9500, direction="out") for d in (5, 6, 7)]
        + [{"ts": f"2026-10-0{d} 10:00:00", "amount": "9500", "channel": "wire"} for d in (5, 6, 7)]
    )
    assert pipe.alerts("R2") == []


# -- R3 velocity --------------------------------------------------------------------------
def spike(day, amount):
    return {"ts": f"{day} 11:00:00", "amount": str(amount), "channel": "wire", "direction": "out"}


def test_velocity_spike(pipe):
    pipe.run(txns=[*quiet_baseline(), spike("2026-11-05", 15000)])
    [(_, _, reason)] = pipe.alerts("R3")
    assert reason.startswith(
        "$15,000 moved on 2026-11-05 in 1 transaction(s), against a daily average of $51"
    )


def test_velocity_needs_a_full_baseline(pipe):
    # 2026-10-30 is the 30th day, so only 29 earlier days exist
    pipe.run(txns=[*quiet_baseline(29), spike("2026-10-30", 15000)])
    assert pipe.alerts("R3") == []
    pipe.run(txns=[*quiet_baseline(30), spike("2026-10-31", 15000)])
    assert len(pipe.alerts("R3")) == 1


def test_velocity_ignores_small_spikes_and_normal_variation(pipe):
    assert pipe.run(txns=[*quiet_baseline(), spike("2026-11-05", 9900)]).alerts("R3") == []
    busy = [t | {"amount": str(5000 + 6000 * (i % 2))} for i, t in enumerate(quiet_baseline(60))]
    assert pipe.run(txns=busy).alerts("R3") == []


def test_velocity_merges_consecutive_days(pipe):
    pipe.run(txns=[*quiet_baseline(), spike("2026-11-05", 15000), spike("2026-11-06", 90000)])
    assert len(pipe.alerts("R3")) == 1


# -- R4 pass-through ----------------------------------------------------------------------
def wire(ts, amount, direction):
    return {"ts": ts, "amount": str(amount), "channel": "wire", "direction": direction}


@pytest.mark.parametrize(
    ("inflow", "outflow", "out_ts", "count"),
    [
        (20000, 16000, "2026-10-22 10:00:00", 1),  # exactly 80% at exactly 48 hours
        (20000, 15999, "2026-10-21 10:00:00", 0),  # under 80%
        (20000, 19000, "2026-10-22 10:00:01", 0),  # one second too late
        (4999, 4999, "2026-10-21 10:00:00", 0),  # under the minimum inflow
        (20000, 19000, "2026-10-20 09:00:00", 0),  # the money left before it came in
    ],
)
def test_pass_through_boundaries(pipe, inflow, outflow, out_ts, count):
    pipe.run(
        txns=[
            *quiet_baseline(1),
            wire("2026-10-20 10:00:00", inflow, "in"),
            wire(out_ts, outflow, "out"),
        ]
    )
    assert len(pipe.alerts("R4")) == count


def test_pass_through_split_payments_give_one_alert(pipe):
    pipe.run(
        txns=[
            *quiet_baseline(1),
            wire("2026-10-20 10:00:00", 9000, "in"),
            wire("2026-10-20 12:00:00", 9000, "in"),
            wire("2026-10-21 09:00:00", 8000, "out"),
            wire("2026-10-21 10:00:00", 9000, "out"),
        ]
    )
    [(_, _, reason)] = pipe.alerts("R4")
    assert reason == "$18,000 came in and $17,000 (94%) went out within 24 hours"


def test_pass_through_ignores_ordinary_turnover(pipe):
    txns = []
    for week in range(8):  # a shop banks 6,000 and pays suppliers 5,500 every week
        day = date(2026, 10, 5) + timedelta(weeks=week)
        txns += [
            wire(f"{day} 10:00:00", 6000, "in"),
            wire(f"{day + timedelta(days=1)} 10:00:00", 5500, "out"),
        ]
    assert pipe.run(txns=txns).alerts("R4") == []


def test_pass_through_watches_a_new_account_from_day_one(pipe):
    txns = [wire("2026-10-02 10:00:00", 20000, "in"), wire("2026-10-03 10:00:00", 19000, "out")]
    assert (
        pipe.run(txns=[*quiet_baseline(1), *txns]).alerts("R4") == []
    )  # old account, no history yet
    pipe.run(
        accounts=[{}, {"account_id": "A2", "opened_at": "2026-10-02"}],
        txns=[*quiet_baseline(1), *[t | {"account_id": "A2"} for t in txns]],
    )
    assert len(pipe.alerts("R4")) == 1


# -- R5 dormant ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("wake", "amount", "count"),
    [
        ("2026-11-30 10:00:00", 6000, 1),  # exactly 60 days
        ("2026-11-29 10:00:00", 6000, 0),  # 59 days
        ("2026-11-30 10:00:00", 5000, 0),  # not over the limit
    ],
)
def test_dormant_boundaries(pipe, wake, amount, count):
    pipe.run(txns=[wire("2026-10-01 10:00:00", 50, "in"), wire(wake, amount, "out")])
    assert len(pipe.alerts("R5")) == count


def test_dormant_small_test_payment_does_not_hide_the_large_one(pipe):
    pipe.run(
        txns=[
            wire("2026-10-01 10:00:00", 50, "in"),
            wire("2026-12-05 10:00:00", 1, "in"),
            wire("2026-12-08 10:00:00", 9000, "out"),
        ]
    )
    assert pipe.alerts("R5")[0][2] == "No activity for 65 days, then $9,000 went out on 2026-12-08"


def test_dormant_first_transaction_ever(pipe):
    other = {"account_id": "A2", "opened_at": "2026-12-01"}
    start = wire("2026-10-01 10:00:00", 50, "in") | {"account_id": "A3"}
    pipe.run(
        accounts=[{}, other, {"account_id": "A3"}],
        txns=[
            start,
            wire("2026-12-10 10:00:00", 9000, "in"),
            wire("2026-12-10 10:00:00", 9000, "in") | {"account_id": "A2"},
        ],
    )
    # A1 (opened in 2020) was silent for 70 days of data. A2 is simply new.
    assert pipe.rows("SELECT account_id FROM aml.alerts WHERE rule LIKE 'R5%'") == [("A1",)]


# -- alerts table -------------------------------------------------------------------------
def test_high_risk_customers_score_higher(pipe):
    txns = [cash(f"2026-10-0{d} 10:00:00", 9500) for d in (5, 6, 7)]
    low = pipe.run(txns=txns).alerts("R2")[0][1]
    high = pipe.run(customers=[{"risk_rating": "HIGH"}], txns=txns).alerts("R2")[0][1]
    assert (low, high) == (60, 70)


def test_rerun_is_idempotent_and_keeps_the_analyst_status(pipe):
    pipe.run(txns=[cash("2026-10-07 10:00:00", 12000)])
    pipe.conn.execute("UPDATE aml.alerts SET status = 'Escalated'")
    tables = ("customers", "accounts", "transactions", "dq_issues", "dq_quarantine", "alerts")
    before = [pipe.rows(f"SELECT * FROM aml.{t}") for t in tables]
    pipe.reload()
    assert [pipe.rows(f"SELECT * FROM aml.{t}") for t in tables] == before
    assert pipe.rows("SELECT status FROM aml.alerts") == [("Escalated",)]


def test_alert_disappears_when_the_data_is_corrected(pipe):
    pipe.run(txns=[cash("2026-10-07 10:00:00", 12000)])
    assert pipe.run(txns=[cash("2026-10-07 10:00:00", 1200)]).alerts("R1") == []


def test_threshold_comes_from_the_config(pipe):
    pipe.cfg["ctr"]["threshold"] = 3000
    assert len(pipe.run(txns=[cash("2026-10-07 10:00:00", 3500)]).alerts("R1")) == 1


def test_velocity_alone_never_rates_high(pipe):
    pipe.run(txns=[*quiet_baseline(), spike("2026-11-05", 500000)])
    assert pipe.rows("SELECT score, risk_band FROM aml.alerts WHERE rule = 'R3 Velocity'") == [
        (70, "Medium")
    ]


def test_refresh_updates_the_whole_alert_window(pipe):
    pipe.run(txns=[cash("2026-10-07 12:00:00", 12000)])
    pipe.run(txns=[cash("2026-10-07 12:00:00", 12000), cash("2026-10-07 09:00:00", 500)])
    assert pipe.rows("SELECT window_start, window_end FROM aml.alerts") == [
        (datetime(2026, 10, 7, 9), datetime(2026, 10, 7, 12))
    ]
