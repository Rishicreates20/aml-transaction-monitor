# AML transaction monitor

A pipeline that cleans client and transaction data, flags activity that needs a review, and prepares Currency Transaction Reports (CTRs). It uses Python 3.12, PostgreSQL 16 and Excel. All data is synthetic.

On the default dataset of 510 customers and 50,040 transactions it:

- runs **37 data quality checks** and found all 238 planted data errors
- lists **27 CTRs**, of which 2 are blocked because the customer's KYC record is incomplete
- caught **47 of 54 planted suspicious customers** (87% recall, 62% precision) with four SQL rules

![Summary sheet of the alerts workbook](docs/summary.png)

![Alerts sheet, one plain-English reason per alert](docs/alerts.png)

## Run it

```bash
docker compose up -d --wait                 # PostgreSQL 16
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m aml run                           # US rules, writes to output/US
python -m aml run --profile IN              # India rules, writes to output/IN
```

To use a database you already have, set `DATABASE_URL`. You can also run one step at a time: `generate`, `load`, `rules`, `report` or `evaluate`.

Run the tests against a separate database:

```bash
docker compose exec db createdb -U aml aml_test
pytest
```

## How it works

```
generate_data.py → CSV files → staging → checks → curated tables → rules → alerts → Excel, CSV
                                            └→ dq_issues, dq_quarantine             └→ evaluate.py
```

1. **Staging.** Every column loads as text with no keys, so a bad row cannot stop the load.
2. **Checks.** Each problem becomes a row in `dq_issues` with a severity and a plain description. A row that cannot be used (duplicate ID, invalid amount, unknown account) goes to `dq_quarantine` with its original content. An incomplete customer is flagged but **kept**, because dropping them would also stop the monitoring of their money.
3. **Rules.** Each rule is a SQL view in [`sql/05_rules.sql`](sql/05_rules.sql). Thresholds are in [`config.yaml`](config.yaml) and reach the views through the `rule_config` table.
4. **Alerts.** Overlapping hits become one alert. Running the pipeline again gives the same alerts and keeps the status an analyst set in the database.

The whole load is one database transaction: if it fails, the previous data stays.

## Rules and why each threshold was picked

| Rule | Fires when | Why |
|---|---|---|
| **R1 CTR** | One person's cash in, or cash out, is **over $10,000** in one business day | The US legal limit. Cash in and cash out are never netted or pooled. Weekend, holiday and after-hours cash counts on the next business day. |
| **R2 Structuring** | 3 or more cash deposits of **$5,000 to $10,000** in 7 days | Several deposits just under the limit suggest someone avoiding a CTR. Exactly $10,000 is included because the law says "more than". |
| **R3 Velocity** | A day's total is above the customer's own 30-day **mean + 3 standard deviations**, and at least $10,000 | Compares customers with themselves. The floor removes small spikes, and 30 days of history are required, so new customers are not judged on their first deposits. |
| **R4 Pass-through** | **80%** of incoming money leaves within **48 hours**, the inflow is at least $5,000 and 4 times the account's usual inflow | Mule accounts empty quickly. The "usual inflow" test keeps out shops that bank takings and pay suppliers every week (such a shop reaches about 3.5 times). |
| **R5 Dormant** | **60 days** without activity, then over $5,000 within a week of waking up | The one-week window catches a small test payment followed by the real one. |

R1 is a legal report, not a suspicion, so it has no risk score. R2 to R5 get a score from 0 to 100: High from 75, Medium from 50. A customer already rated high risk gets 10 extra points. R3 alone is capped at 70, so it reaches High only for those customers, because an unusual day is weak evidence. The scores only sort the review queue. They are not calibrated probabilities.

R1 to R3 look at a **person**, not a customer record. Two records with the same name and date of birth, and no conflicting ID number, count as one person. In the test data, three people split their cash across two records to stay under the limit, and R1 finds all three.

### US and India CTRs

| | US (default) | India (`--profile IN`) |
|---|---|---|
| Limit | Over $10,000 in cash | Over ₹10 lakh in cash |
| Period | One business day | One calendar month |
| Due | 15 days after the transaction | The 15th of the next month |
| Line items | All | ₹50,000 and above; smaller ones still count in the total |

Sources: [31 CFR 1010.313](https://www.law.cornell.edu/cfr/text/31/1010.313), the [FFIEC BSA/AML manual](https://bsaaml.ffiec.gov/manual/AssessingComplianceWithBSARegulatoryRequirements/05), the [FIU-IND brochure](https://fiuindia.gov.in/pdfs/downloads/Brochures%20on%20FIU.pdf) and the [RBI KYC Direction](https://www.rbi.org.in/Scripts/BS_ViewMasDirections.aspx?id=11566) (KYC review cycles). The other India thresholds are illustrative.

## Results

The generator plants suspicious customers and records them in `ground_truth.csv`, which only `evaluate.py` reads. About 20% of the cases for R2 to R5 are evasive and sit just outside a threshold. Fourteen honest customers do something unusual, such as buying a house.

| Rule | Labelled | Alerted | Caught | Another pattern | False positives | Precision | Recall |
|---|---|---|---|---|---|---|---|
| R1 CTR | 23 | 23 | 23 | 0 | 0 | 100% | 100% |
| R2 Structuring | 15 | 12 | 12 | 0 | 0 | 100% | 80% |
| R3 Velocity | 15 | 57 | 12 | 32 | 13 | 21% | 80% |
| R4 Pass-through | 12 | 14 | 11 | 0 | 3 | 79% | 92% |
| R5 Dormant | 12 | 15 | 10 | 2 | 3 | 67% | 83% |
| **R2 to R5 combined** | **54** | **76** | **47** | **13** | **16** | **62%** | **87%** |

"Another pattern" means the customer was labelled for a different rule. R3 has many of these because a large cash or pass-through payment is also an unusual day.

**Is it tuned to one dataset?** The rules were adjusted while looking at seed 42. The first R4 also alerted on 53 honest customers, nearly all small businesses, so it now compares each inflow with the account's usual level. On ten other seeds that were not used for tuning, the combined result was 63% precision and 87% recall. Check any seed with `python -m aml run --seed 7`.

## Limits

- The data is synthetic, and the same project defines both the planted cases and the rules. The results show that the logic works. They do not predict performance on real bank data.
- R1 finds the account holder. A real CTR also names the person who handed over the cash.
- The ₹50,000 line-item rule is older RBI reporting guidance. I did not confirm it in a current official text.
- Exchange rates are fixed values in the config. KYC review cycles for the US profile are an example policy.
- Changing a status in the Excel file does not update the database.
- Machine learning, sanctions screening, SAR filing and logins are out of scope.
