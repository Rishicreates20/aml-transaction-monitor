"""Create synthetic customers, accounts and transactions with planted cases.

Some planted cases are deliberately evasive (they sit just outside a threshold), and some
normal customers do unusual but legitimate things. Without both, precision and recall
would be 100% by construction and would say nothing.

Outputs: customers.csv, accounts.csv, transactions.csv, and two answer files that only
evaluate.py reads: ground_truth.csv (suspicious customers) and dq_truth.csv (bad records).
"""

from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from faker import Faker

PLANTED = {
    "R1 CTR": 15,
    "R2 Structuring": 15,
    "R3 Velocity": 15,
    "R4 Pass-through": 12,
    "R5 Dormant": 12,
}
EVASIVE_SHARE = 0.2
SEGMENTS = {"salaried": 0.60, "business": 0.15, "student": 0.12, "retired": 0.13}
OCCUPATIONS = {
    "salaried": ["Teacher", "Nurse", "Engineer", "Accountant", "Driver", "Sales manager"],
    "business": ["Restaurant owner", "Shop owner", "Contractor", "Salon owner"],
    "student": ["Student"],
    "retired": ["Retired"],
}


class Generator:
    def __init__(self, cfg: dict):
        self.cfg, self.data = cfg, cfg["data"]
        self.rng = np.random.default_rng(self.data["seed"])
        self.fake = Faker("en_US" if cfg["profile"] == "US" else "en_IN")
        self.fake.seed_instance(self.data["seed"])
        self.scale = cfg["amount_scale"]
        self.end = pd.Timestamp(self.data["as_of_date"])
        self.start = self.end - pd.Timedelta(days=self.data["days"] - 1)
        self.transfer = next(c for c in cfg["channels"] if c in ("ach", "upi"))
        self.branches = [f"BR{n:03d}" for n in range(1, 13)]
        self.txns: list[tuple] = []
        self.truth: list[tuple] = []
        self.dq_truth: list[tuple] = []
        self.quiet: dict[str, tuple] = {}  # account -> (from, to) with no background activity

    # -- small helpers ------------------------------------------------------------------
    def uniform(self, low, high):
        return float(self.rng.uniform(low, high))

    def day(self, low: int, high: int) -> pd.Timestamp:
        return self.start + pd.Timedelta(days=int(self.rng.integers(low, high + 1)))

    def weekday(self, low: int, high: int) -> pd.Timestamp:
        """A normal business day, so a planted case does not depend on the calendar."""
        holidays = {pd.Timestamp(h) for h in self.cfg["business_day"]["holidays"]}
        while True:
            day = self.day(low, high)
            if day.weekday() < 5 and day not in holidays:
                return day

    def at(self, day: pd.Timestamp, low: float = 9, high: float = 17) -> pd.Timestamp:
        return day.normalize() + pd.Timedelta(seconds=int(self.uniform(low, high) * 3600))

    def add(self, account, ts, amount, direction, channel, counterparty=None, branch=None):
        if ts >= self.end + pd.Timedelta(days=1):
            return
        if channel == "cash" and branch is None:
            branch = str(self.rng.choice(self.branches))
        self.txns.append(
            (
                account,
                ts.floor("s"),
                round(max(amount, 0.01), 2),
                direction,
                channel,
                branch,
                counterparty or self.fake_party(),
            )
        )

    def fake_party(self) -> str:
        return str(self.rng.choice(self.parties))

    # -- customers and accounts ---------------------------------------------------------
    def id_number(self) -> str:
        r = self.rng
        if self.cfg["profile"] == "US":  # 9xx-00..49 was never issued as an SSN or ITIN
            return f"9{r.integers(0, 100):02d}-{r.integers(1, 50):02d}-{r.integers(1, 10000):04d}"
        letters = "".join(r.choice(list("ABCDEFGHJKLMNPQRSTUVWXYZ"), 5))
        return f"{letters}{r.integers(1, 10000):04d}{r.choice(list('ABCDEFGHJK'))}"

    def build_customers(self) -> None:
        n, r = self.data["customers"], self.rng
        self.parties = [self.fake.company() for _ in range(200)]
        home = "US" if self.cfg["profile"] == "US" else "IN"
        segments = r.choice(list(SEGMENTS), n, p=list(SEGMENTS.values()))
        rows = []
        for i, segment in enumerate(segments, start=1):
            low, high = {"student": (18, 25), "retired": (62, 88)}.get(segment, (24, 62))
            risk = str(r.choice(["LOW", "MEDIUM", "HIGH"], p=[0.70, 0.22, 0.08]))
            created = self.start - pd.Timedelta(days=int(r.integers(200, 3000)))
            months = self.cfg["kyc_review_months"][risk]
            reviewed = max(created, self.end - pd.Timedelta(days=int(r.integers(5, months * 29))))
            rows.append(
                {
                    "customer_id": f"C{i:05d}",
                    "name": self.fake.name(),
                    "dob": (
                        self.end - pd.Timedelta(days=int(r.integers(low, high) * 365.25))
                    ).date(),
                    "id_number": self.id_number(),
                    "address": self.fake.address().replace("\n", ", "),
                    "occupation": str(r.choice(OCCUPATIONS[segment])),
                    "country": home
                    if r.random() < 0.95
                    else str(r.choice(["CA", "GB", "DE", "SG"])),
                    "risk_rating": risk,
                    "created_at": created.date(),
                    "last_kyc_review": reviewed.date(),
                }
            )
        self.customers = pd.DataFrame(rows)
        self.segment = dict(zip(self.customers["customer_id"], segments, strict=True))

        # Everyone gets one checking account; the rest are spread at random.
        ids = self.customers["customer_id"].tolist()
        extra = r.choice(ids, self.data["accounts"] - n).tolist()
        created = dict(zip(ids, pd.to_datetime(self.customers["created_at"]), strict=True))
        accounts = []
        for i, cid in enumerate(ids + extra, start=1):
            primary = i <= n
            span = (self.start - created[cid]).days
            opened = created[cid] + pd.Timedelta(days=0 if primary else int(r.integers(0, span)))
            accounts.append(
                {
                    "account_id": f"A{i:06d}",
                    "customer_id": cid,
                    "type": "checking"
                    if primary
                    else str(r.choice(["savings", "checking"], p=[0.7, 0.3])),
                    "status": "active",
                    "opened_at": opened.date(),
                    "closed_at": None,
                }
            )
        self.accounts = pd.DataFrame(accounts)
        self.primary = dict(zip(ids, self.accounts["account_id"][:n], strict=True))
        self.extra = self.accounts[n:].groupby("customer_id")["account_id"].apply(list).to_dict()

    # -- normal behaviour ---------------------------------------------------------------
    def background(self) -> None:
        r, s, days = self.rng, self.scale, self.data["days"]
        for cid, segment in self.segment.items():
            acct = self.primary[cid]
            if segment in ("salaried", "retired"):
                pay = self.uniform(1400, 4200) if segment == "salaried" else self.uniform(900, 2200)
                for offset in range(int(r.integers(0, 14)), days, 14):
                    day = self.start + pd.Timedelta(days=offset)
                    self.add(acct, self.at(day), pay * s, "in", self.transfer, "Payroll")
            if segment != "student":
                rent = self.uniform(700, 2200)
                for offset in range(int(r.integers(0, 28)), days, 30):
                    day = self.start + pd.Timedelta(days=offset)
                    self.add(acct, self.at(day), rent * s, "out", self.transfer, "Landlord")
            if segment == "business":
                self.business(acct)
            for other in self.extra.get(cid, []):  # small, irregular transfers
                for _ in range(int(r.poisson(5))):
                    self.add(
                        other,
                        self.at(self.day(0, days - 1)),
                        self.uniform(50, 900) * s,
                        str(r.choice(["in", "out"], p=[0.7, 0.3])),
                        self.transfer,
                    )

    def business(self, acct: str) -> None:
        r, s, days = self.rng, self.scale, self.data["days"]
        daily = self.uniform(300, 1800)
        takings = self.uniform(600, 5200)  # a few cash-heavy shops reach the R2 band honestly
        for d in range(days):
            day = self.start + pd.Timedelta(days=d)
            if day.weekday() < 6:
                self.add(acct, self.at(day), daily * r.lognormal(0, 0.4) * s, "in", "card")
            if day.weekday() in (0, 3):
                self.add(acct, self.at(day), takings * self.uniform(0.7, 1.25) * s, "in", "cash")
            if day.weekday() == 4:
                self.add(acct, self.at(day), daily * self.uniform(2, 5) * s, "out", "wire")

    def legitimate_oddities(self, clean: list[str]) -> None:
        """Honest customers whose activity looks like a pattern: likely false positives."""
        s, picks = self.scale, iter(clean)
        for _ in range(8):  # one-off large purchase, such as a car or tuition fees
            acct = self.primary[next(picks)]
            self.add(acct, self.at(self.day(35, 88)), self.uniform(8000, 35000) * s, "out", "wire")
        for _ in range(3):  # house sale money moved straight to the next purchase
            acct, day = self.primary[next(picks)], self.day(35, 85)
            amount = self.uniform(25000, 60000) * s
            self.add(acct, self.at(day), amount, "in", "wire", "Escrow agent")
            self.add(acct, self.at(day + timedelta(days=1)), amount * 0.95, "out", "wire")
        for _ in range(3):  # a savings account untouched until a planned withdrawal
            cid = next(c for c in picks if c in self.extra)
            acct, day = self.extra[cid][0], self.day(66, 88)
            self.quiet[acct] = (self.start, self.end + timedelta(days=1))
            self.add(acct, self.at(day), self.uniform(5500, 9000) * s, "out", self.transfer)

    # -- planted cases ------------------------------------------------------------------
    def plant(self) -> None:
        pool = [c for c in self.segment if self.segment[c] != "business"]
        with_two = [c for c in pool if c in self.extra]
        self.rng.shuffle(pool)
        self.rng.shuffle(with_two)
        used: set[str] = set()
        makers = {
            "R1 CTR": self.plant_ctr,
            "R2 Structuring": self.plant_structuring,
            "R3 Velocity": self.plant_velocity,
            "R4 Pass-through": self.plant_pass_through,
            "R5 Dormant": self.plant_dormant,
        }
        for pattern in reversed(PLANTED):  # R5 first: it needs customers with a second account
            count = PLANTED[pattern]
            source = with_two if pattern == "R5 Dormant" else pool
            chosen = [c for c in source if c not in used][:count]
            used.update(chosen)
            evasive = 0 if pattern == "R1 CTR" else round(count * EVASIVE_SHARE)
            for i, cid in enumerate(chosen):
                makers[pattern](cid, i, i < evasive)
                self.truth.append((cid, pattern, "planted"))
        self.legitimate_oddities([c for c in pool if c not in used])
        self.used = used

    def plant_ctr(self, cid, i, _evasive) -> None:
        limit, acct = self.cfg["ctr"]["threshold"], self.primary[cid]
        total, direction = limit * self.uniform(1.05, 2.5), "in" if i % 3 else "out"
        parts = self.rng.dirichlet(np.ones(int(self.rng.integers(1, 4))) * 5) * total
        day = self.weekday(5, 80)
        for part in parts:  # several branches or accounts, one business day
            account = str(self.rng.choice([acct, *self.extra.get(cid, [])]))
            self.add(account, self.at(day), part, direction, "cash")

    def plant_structuring(self, cid, i, evasive) -> None:
        r2, acct = self.cfg["r2"], self.primary[cid]
        low, high = r2["min_amount"], r2["max_amount"]
        day = self.weekday(5, 60)
        count = int(self.rng.integers(r2["min_count"], 7))
        for k in range(count):
            if evasive and i % 2:  # spread out: never three deposits in one window
                ts = self.at(day + timedelta(days=5 * k))
                amount = self.uniform(0.8, 0.99) * high
            elif evasive:  # smaller deposits, under the band
                ts, amount = self.at(day + timedelta(days=k)), self.uniform(0.7, 0.98) * low
            else:
                ts, amount = self.at(day + timedelta(days=k)), self.uniform(0.72, 0.995) * high
            self.add(acct, ts, amount, "in", "cash")

    def plant_velocity(self, cid, i, evasive) -> None:
        acct, floor = self.primary[cid], self.cfg["r3"]["min_total"]
        total = floor * (self.uniform(0.5, 0.95) if evasive else self.uniform(1.2, 4))
        day = self.day(35, 88)
        for part in self.rng.dirichlet(np.ones(int(self.rng.integers(3, 9))) * 4) * total:
            channel = str(self.rng.choice(["wire", self.transfer]))
            self.add(acct, self.at(day, 8, 21), part, "in" if i % 2 else "out", channel)

    def plant_pass_through(self, cid, i, evasive) -> None:
        acct, floor = self.primary[cid], self.cfg["r4"]["min_inflow"]
        total, start = floor * self.uniform(1.5, 7), self.at(self.day(10, 84))
        for k, part in enumerate(self.rng.dirichlet(np.ones(int(self.rng.integers(1, 4))) * 5)):
            self.add(acct, start + pd.Timedelta(hours=k), part * total, "in", "wire")
        slow = evasive and i % 2
        share = self.uniform(0.5, 0.72) if evasive and not slow else self.uniform(0.84, 0.99)
        first = 55 if slow else 5  # hours until the money starts to leave
        for part in self.rng.dirichlet(np.ones(int(self.rng.integers(2, 5))) * 5):
            ts = start + pd.Timedelta(hours=self.uniform(first, first + 38))
            self.add(acct, ts, part * share * total, "out", self.transfer)

    def plant_dormant(self, cid, i, evasive) -> None:
        r5, acct = self.cfg["r5"], self.extra[cid][0]
        quiet_days = int(self.rng.integers(40, 58)) if evasive else int(self.rng.integers(61, 80))
        last = self.day(0, self.data["days"] - quiet_days - 6)
        wake = last + timedelta(days=quiet_days + 1)
        self.quiet[acct] = (last + timedelta(days=1), self.end + timedelta(days=1))
        self.add(acct, self.at(last), self.uniform(20, 200) * self.scale, "in", self.transfer)
        amount = r5["min_amount"] * self.uniform(1.2, 4)
        if i % 3 == 2:  # a small test payment first
            self.add(acct, self.at(wake), self.uniform(1, 20) * self.scale, "in", self.transfer)
            wake += timedelta(days=2)
        self.add(acct, self.at(wake), amount, "in" if i % 2 else "out", "wire")

    def split_identities(self) -> None:
        """Enter some customers twice. Three of them hide a CTR by splitting the cash."""
        ctr = [c for c, p, _ in self.truth if p == "R1 CTR"][:3]
        others = [c for c in self.segment if c not in self.used][:7]
        for k, cid in enumerate(ctr + others):
            row = self.customers[self.customers["customer_id"] == cid].iloc[0].copy()
            row["customer_id"] = f"C{90000 + k}"
            row["name"] = f"  {row['name'].upper()} " if k % 2 else row["name"].replace(" ", "  ")
            self.customers.loc[len(self.customers)] = row
            acct = f"A{900000 + k}"
            self.accounts.loc[len(self.accounts)] = [
                acct,
                row["customer_id"],
                "checking",
                "active",
                row["created_at"],
                None,
            ]
            self.dq_truth.append(("customers", row["customer_id"], "DUPLICATE_CUSTOMER"))
            if cid in ctr:
                limit, day = self.cfg["ctr"]["threshold"], self.weekday(5, 80)
                for account in (self.primary[cid], acct):
                    self.add(account, self.at(day), limit * self.uniform(0.55, 0.9), "in", "cash")

    # -- assemble -----------------------------------------------------------------------
    def fill(self) -> pd.DataFrame:
        """Drop activity in quiet periods, then add everyday spending up to the target size."""
        columns = ["account_id", "ts", "amount", "direction", "channel", "branch", "counterparty"]
        planted = self.txns
        self.txns = []
        self.background()
        kept = [
            t
            for t in self.txns
            if not (t[0] in self.quiet and self.quiet[t[0]][0] <= t[1] < self.quiet[t[0]][1])
        ]
        need = self.data["transactions"] - len(planted) - len(kept)
        if need < 0:
            raise ValueError("data.transactions is too small for this many customers")
        r = self.rng
        owners = r.choice(list(self.primary.values()), need)
        seconds = r.integers(0, self.data["days"], need) * 86400 + (
            r.uniform(8, 22, need) * 3600
        ).astype(int)
        cash = r.random(need) < 0.06
        amounts = (
            np.where(
                cash,
                r.choice([20, 40, 60, 100, 200], need),
                np.clip(r.lognormal(3.4, 0.9, need), 1, 900),
            )
            * self.scale
        )
        everyday = pd.DataFrame(
            {
                "account_id": owners,
                "ts": self.start + pd.to_timedelta(seconds, unit="s"),
                "amount": amounts.round(2),
                "direction": "out",
                "channel": np.where(
                    cash, "cash", r.choice(["card", self.transfer], need, p=[0.8, 0.2])
                ),
                "branch": np.where(cash, r.choice(self.branches, need), None),
                "counterparty": r.choice(self.parties, need),
            }
        )
        df = pd.concat([pd.DataFrame(planted + kept, columns=columns), everyday])
        df = df.sort_values(["ts", "account_id"], kind="stable").reset_index(drop=True)
        df.insert(0, "txn_id", [f"T{i:07d}" for i in range(1, len(df) + 1)])
        df.insert(4, "currency", self.cfg["currency"])
        return df

    def label_incidental_ctrs(self, df: pd.DataFrame) -> None:
        """Label every other customer who really is over the CTR limit.

        A cash-heavy shop over the limit needs a CTR although nobody planted it. This is
        worked out here in pandas, separately from the SQL, so the two check each other.
        """
        cfg = self.cfg
        cash = df[df["channel"] == "cash"].copy()
        if cfg["ctr"]["period"] == "month":
            cash["period"] = cash["ts"].dt.strftime("%Y-%m")
        else:
            late = cash["ts"].dt.strftime("%H:%M") >= cfg["business_day"]["cutoff"]
            days = cash["ts"].dt.normalize() + pd.to_timedelta(late.astype(int), unit="D")
            holidays = np.array(cfg["business_day"]["holidays"], dtype="datetime64[D]")
            cash["period"] = np.busday_offset(
                days.to_numpy().astype("datetime64[D]"), 0, roll="forward", holidays=holidays
            )
        owner = dict(zip(self.accounts["account_id"], self.accounts["customer_id"], strict=True))
        # Second identities (C9....) belong to the original customer with the same ID number.
        first = self.customers.groupby("id_number")["customer_id"].transform("min")
        person = dict(zip(self.customers["customer_id"], first, strict=True))
        cash["person"] = cash["account_id"].map(owner).map(person)
        totals = cash.groupby(["person", "period", "direction"])["amount"].sum()
        over = totals[totals > cfg["ctr"]["threshold"]].index.get_level_values("person").unique()
        planted = {c for c, p, _ in self.truth if p == "R1 CTR"}
        self.truth += [(c, "R1 CTR", "incidental") for c in sorted(over) if c not in planted]

    # -- dirty data ---------------------------------------------------------------------
    def make_dirty(self, df: pd.DataFrame) -> pd.DataFrame:
        """Damage some records and write down which, so the checks can be measured too."""
        r, cust = self.rng, self.customers.astype(object)
        clean = [
            i
            for i in cust.index[: self.data["customers"]]
            if cust.at[i, "customer_id"] not in self.used
        ]
        # Skip the originals of the duplicated customers: changing them would unlink the pair.
        copied = set(cust["id_number"][self.data["customers"] :])
        clean = [i for i in clean if cust.at[i, "id_number"] not in copied]
        r.shuffle(clean)
        future = (self.end + timedelta(days=400)).date()
        damage = [
            ("id_number", None, "MISSING_ID_NUMBER", 12),
            ("dob", None, "MISSING_DOB", 8),
            ("address", None, "MISSING_ADDRESS", 10),
            ("occupation", None, "MISSING_OCCUPATION", 14),
            ("id_number", "12-ABC", "INVALID_ID_NUMBER", 8),
            ("dob", future, "FUTURE_DOB", 4),
            ("dob", "1990-02-31", "INVALID_DOB", 4),
            ("country", "UK", "INVALID_COUNTRY", 5),
            ("last_kyc_review", (self.end - timedelta(days=3700)).date(), "KYC_REVIEW_OVERDUE", 15),
        ]
        for column, value, check, count in damage:
            for _ in range(count):
                i = clean.pop()
                cust.at[i, column] = value
                self.dq_truth.append(("customers", cust.at[i, "customer_id"], check))
        # Two flagged CTR customers also lack an address, so their report is blocked.
        for cid in [c for c, p, _ in self.truth if p == "R1 CTR"][3:5]:
            cust.loc[cust["customer_id"] == cid, "address"] = None
            self.dq_truth.append(("customers", cid, "MISSING_ADDRESS"))
        self.customers = cust

        acc = self.accounts.astype(object)
        spare = [
            i
            for i in acc.index[self.data["customers"] : self.data["accounts"]]
            if acc.at[i, "customer_id"] not in self.used
            and acc.at[i, "account_id"] not in self.quiet
        ]
        r.shuffle(spare)
        for _ in range(12):  # closed, but still moving money
            i = spare.pop()
            own = df[df["account_id"] == acc.at[i, "account_id"]]
            if len(own) < 3:
                continue
            closed = own["ts"].iloc[-3].date()
            acc.at[i, "status"], acc.at[i, "closed_at"] = "closed", closed
            late = own[own["ts"].dt.date > closed]
            self.dq_truth += [("transactions", t, "TXN_ON_CLOSED_ACCOUNT") for t in late["txn_id"]]
        for _ in range(4):
            i = spare.pop()
            acc.at[i, "customer_id"] = "C99999"
            self.dq_truth.append(("accounts", acc.at[i, "account_id"], "ORPHAN_ACCOUNT"))
            orphans = df.loc[df["account_id"] == acc.at[i, "account_id"], "txn_id"]
            self.dq_truth += [("transactions", t, "ORPHAN_TRANSACTION") for t in orphans]
        for _ in range(4):
            i = spare.pop()
            own = df[df["account_id"] == acc.at[i, "account_id"]]
            if len(own) < 2:
                continue
            opened = own["ts"].iloc[1].date()
            acc.at[i, "opened_at"] = opened
            early = own[own["ts"].dt.date < opened]
            self.dq_truth += [
                ("transactions", t, "TXN_BEFORE_ACCOUNT_OPENED") for t in early["txn_id"]
            ]
        self.accounts = acc

        # Only everyday card payments are damaged, so no planted case is touched.
        df = df.astype({"amount": object, "ts": object})
        rows = r.permutation(df.index[df["channel"] == "card"].to_numpy()).tolist()
        for column, value, check, count in [
            ("amount", 0, "NON_POSITIVE_AMOUNT", 15),
            ("amount", "-45.00", "NON_POSITIVE_AMOUNT", 15),
            ("amount", "N/A", "INVALID_AMOUNT", 8),
            ("currency", "XYZ", "UNKNOWN_CURRENCY", 20),
            ("ts", "2026-13-45 10:00:00", "INVALID_TIMESTAMP", 6),
        ]:
            for _ in range(count):
                i = rows.pop()
                df.at[i, column] = value
                self.dq_truth.append(("transactions", df.at[i, "txn_id"], check))
        copies = df.loc[[rows.pop() for _ in range(40)]]
        self.dq_truth += [("transactions", t, "DUPLICATE_TXN_ID") for t in copies["txn_id"]]
        return pd.concat([df, copies])


def generate(cfg: dict, out_dir: Path) -> dict[str, int]:
    g = Generator(cfg)
    g.build_customers()
    g.plant()
    g.split_identities()
    df = g.fill()
    g.label_incidental_ctrs(df)
    df = g.make_dirty(df)

    out_dir.mkdir(parents=True, exist_ok=True)
    frames = {
        "customers": g.customers,
        "accounts": g.accounts,
        "transactions": df,
        "ground_truth": pd.DataFrame(g.truth, columns=["customer_id", "pattern", "origin"]),
        "dq_truth": pd.DataFrame(g.dq_truth, columns=["table_name", "record_id", "check_name"]),
    }
    for name, frame in frames.items():
        frame.to_csv(out_dir / f"{name}.csv", index=False, encoding="utf-8", lineterminator="\n")
    return {name: len(frame) for name, frame in frames.items()}
