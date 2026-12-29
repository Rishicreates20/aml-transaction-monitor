-- AML rules R1 to R5, one view each. Thresholds come from rule_config through cfg().
-- R1, R2 and R3 look at a person across all their accounts. R4 and R5 look at one account.
-- Overlapping hits are merged, so one episode gives one alert.
SET search_path = aml, public;

DROP VIEW IF EXISTS v_alerts, v_r5_dormant, v_r4_pass_through, v_r3_velocity,
                    v_r2_structuring, v_ctr_lines, v_r1_ctr, v_cash, v_txn;

CREATE VIEW v_txn AS
SELECT t.txn_id, t.account_id, c.person_id AS customer_id, t.ts, t.ts::date AS txn_date,
       t.business_date, t.amount_base AS amount, t.direction, t.channel, t.branch
FROM transactions t
JOIN accounts a  USING (account_id)
JOIN customers c USING (customer_id);

-- ---------------------------------------------------------------------------------------
-- R1 CTR. Cash in and cash out are added up separately and never netted.
-- US: over $10,000 per business day. India: over 10 lakh per calendar month.
-- This is a mandatory report, not a sign of suspicion, so it has no risk score.
CREATE VIEW v_cash AS
SELECT *, CASE cfg_text('ctr.period') WHEN 'month' THEN date_trunc('month', ts)::date
                                      ELSE business_date END AS period_start
FROM v_txn WHERE channel = 'cash';

CREATE VIEW v_r1_ctr AS
WITH totals AS (
    SELECT customer_id, period_start, direction,
           sum(amount) AS total_cash, count(*) AS txn_count,
           string_agg(DISTINCT account_id, ', ') AS accounts,
           string_agg(DISTINCT coalesce(branch, 'unknown'), ', ') AS branches,
           min(ts) AS window_start, max(ts) AS window_end
    FROM v_cash
    GROUP BY customer_id, period_start, direction
    HAVING sum(amount) > cfg('ctr.threshold')
)
SELECT t.*, c.name,
       CASE cfg_text('ctr.period')
            WHEN 'month' THEN (t.period_start + interval '1 month')::date + cfg('ctr.filing_days')::int - 1
            ELSE t.period_start + cfg('ctr.filing_days')::int END AS filing_due,
       concat_ws(', ',
            CASE WHEN c.name IS NULL       THEN 'name' END,
            CASE WHEN c.id_number IS NULL  THEN 'id_number'
                 WHEN c.id_number !~ cfg_text('id_pattern') THEN 'id_number (invalid)' END,
            CASE WHEN c.dob IS NULL        THEN 'dob'
                 WHEN c.dob > cfg_text('as_of_date')::date THEN 'dob (invalid)' END,
            CASE WHEN c.address IS NULL    THEN 'address' END,
            CASE WHEN c.occupation IS NULL THEN 'occupation' END) AS kyc_gaps
FROM totals t JOIN customers c USING (customer_id);

-- The transactions behind each CTR. India leaves entries under 50,000 out of this list,
-- although they still count in the total above.
CREATE VIEW v_ctr_lines AS
SELECT r.customer_id, r.period_start, r.direction, x.txn_id, x.account_id, x.ts, x.amount, x.branch
FROM v_r1_ctr r JOIN v_cash x USING (customer_id, period_start, direction)
WHERE x.amount >= cfg('ctr.line_item_min');

-- ---------------------------------------------------------------------------------------
-- R2 Structuring: several cash deposits just under the CTR limit in a few days.
CREATE VIEW v_r2_structuring AS
WITH deposits AS (
    SELECT * FROM v_txn
    WHERE channel = 'cash' AND direction = 'in'
      AND amount BETWEEN cfg('r2.min_amount') AND cfg('r2.max_amount')
), windowed AS (
    SELECT customer_id, ts AS end_ts, min(ts) OVER w AS start_ts, count(*) OVER w AS n
    FROM deposits
    WINDOW w AS (PARTITION BY customer_id ORDER BY txn_date      -- 7 calendar days, both ends included
                 RANGE BETWEEN make_interval(days => cfg('r2.window_days')::int - 1) PRECEDING
                           AND CURRENT ROW)
), marked AS (      -- a hit starts a new episode when it does not overlap the earlier ones
    SELECT *, start_ts > max(end_ts) OVER (PARTITION BY customer_id ORDER BY end_ts
                                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS is_new
    FROM windowed WHERE n >= cfg('r2.min_count')
), numbered AS (
    SELECT *, count(*) FILTER (WHERE is_new) OVER (PARTITION BY customer_id ORDER BY end_ts) AS episode
    FROM marked
), episodes AS (
    SELECT customer_id, min(start_ts) AS window_start, max(end_ts) AS window_end
    FROM numbered GROUP BY customer_id, episode
)
SELECT e.customer_id, NULL::text AS account_id, e.window_start, e.window_end,
       count(*) AS deposits, sum(d.amount) AS total,
       least(100, 60 + 10 * (count(*) - cfg('r2.min_count'))) AS score,
       format('%s cash deposits of %s-%s in %s day(s), %s in total, each at or under the %s CTR limit',
              count(*), fmt_money(min(d.amount)), fmt_money(max(d.amount)),
              e.window_end::date - e.window_start::date + 1,
              fmt_money(sum(d.amount)), fmt_money(cfg('ctr.threshold'))) AS reason
FROM episodes e
JOIN deposits d ON d.customer_id = e.customer_id AND d.ts BETWEEN e.window_start AND e.window_end
GROUP BY e.customer_id, e.window_start, e.window_end;

-- ---------------------------------------------------------------------------------------
-- R3 Velocity: a day far above the customer's own previous 30 days.
-- Days without activity count as zero. A full baseline is required, so the first weeks
-- of a new customer are never judged.
CREATE VIEW v_r3_velocity AS
WITH daily AS (
    SELECT customer_id, txn_date, sum(amount) AS total, count(*) AS n
    FROM v_txn GROUP BY customer_id, txn_date
), calendar AS (
    SELECT f.customer_id, g::date AS day
    FROM (SELECT customer_id, min(txn_date) AS first_day FROM daily GROUP BY customer_id) f
    CROSS JOIN generate_series(f.first_day, cfg_text('as_of_date')::date, interval '1 day') g
), stats AS (
    SELECT c.customer_id, c.day, coalesce(d.total, 0) AS total, d.n,
           avg(coalesce(d.total, 0))         OVER w AS mean,
           stddev_samp(coalesce(d.total, 0)) OVER w AS sd,
           count(*)                          OVER w AS baseline_days,
           count(d.total)                    OVER w AS active_days
    FROM calendar c LEFT JOIN daily d ON d.customer_id = c.customer_id AND d.txn_date = c.day
    WINDOW w AS (PARTITION BY c.customer_id ORDER BY c.day
                 ROWS BETWEEN cfg('r3.baseline_days')::int PRECEDING AND 1 PRECEDING)
), hits AS (
    SELECT *, (total - mean) / nullif(sd, 0) AS z,
           day - lag(day) OVER (PARTITION BY customer_id ORDER BY day) AS gap
    FROM stats
    WHERE baseline_days >= cfg('r3.baseline_days')
      AND active_days >= cfg('r3.min_active_days')
      AND total >= cfg('r3.min_total')
      AND total > mean + cfg('r3.sigma') * sd
), numbered AS (
    SELECT *, count(*) FILTER (WHERE gap > cfg('r3.merge_gap_days'))
                       OVER (PARTITION BY customer_id ORDER BY day) AS episode
    FROM hits
), peak AS (        -- describe the episode by its strongest day
    SELECT DISTINCT ON (customer_id, episode) *,
           min(day) OVER (PARTITION BY customer_id, episode) AS first_hit,
           max(day) OVER (PARTITION BY customer_id, episode) AS last_hit
    FROM numbered ORDER BY customer_id, episode, z DESC NULLS LAST, day
)
SELECT customer_id, NULL::text AS account_id, first_hit::timestamp AS window_start,
       last_hit + time '23:59:59' AS window_end, total, z,
       -- Capped at 70, under the High band: an unusual day alone is weak evidence.
       -- Only the 10 extra points for a HIGH risk customer (v_alerts) can lift it over 75.
       least(70, 40 + (coalesce(z, 100) - cfg('r3.sigma'))) AS score,
       format('%s moved on %s in %s transaction(s), against a daily average of %s over %s days (%s std devs above)',
              fmt_money(total), day, n, fmt_money(mean), baseline_days, round(z, 1)) AS reason
FROM peak;

-- ---------------------------------------------------------------------------------------
-- R4 Pass-through: most of the money that comes in leaves again within 48 hours.
-- For each incoming transaction, running totals are kept over what follows it.
-- The inflow must also be unusual for the account: a shop that banks its takings and pays
-- its suppliers every week turns over most of its money too, and that is ordinary trade.
CREATE VIEW v_r4_pass_through AS
WITH bounds AS (
    SELECT min(ts) AS data_start FROM transactions
), usual AS (       -- average inflow per 48 hours over the 30 days before each inflow
    SELECT x.txn_id, x.prior_inflow * cfg('r4.window_hours') / 24
                     / least(cfg('r4.baseline_days'), greatest(cfg('r4.warmup_days'), extract(epoch FROM
                         x.ts - greatest(a.opened_at::timestamp, b.data_start)) / 86400)) AS usual_inflow
    FROM (
        SELECT txn_id, account_id, ts, direction,
               coalesce(sum(amount) FILTER (WHERE direction = 'in') OVER (
                   PARTITION BY account_id ORDER BY ts
                   RANGE BETWEEN make_interval(days => cfg('r4.baseline_days')::int) PRECEDING
                             AND interval '1 microsecond' PRECEDING), 0) AS prior_inflow
        FROM v_txn
    ) x JOIN accounts a USING (account_id) CROSS JOIN bounds b
    WHERE x.direction = 'in'
      -- An old account has no visible history in the first days of the data, so it is not
      -- judged yet. An account opened during the period is watched from its first day.
      AND (a.opened_at >= b.data_start::date
           OR x.ts >= b.data_start + make_interval(days => cfg('r4.warmup_days')::int))
), running AS (
    SELECT i.account_id, i.customer_id, i.txn_id AS anchor, i.ts AS start_ts, e.ts AS end_ts,
           sum(e.amount) FILTER (WHERE e.direction = 'in')  OVER w AS inflow,
           sum(e.amount) FILTER (WHERE e.direction = 'out') OVER w AS outflow
    FROM v_txn i
    JOIN v_txn e ON e.account_id = i.account_id
                AND e.ts BETWEEN i.ts AND i.ts + make_interval(hours => cfg('r4.window_hours')::int)
    WHERE i.direction = 'in'
    WINDOW w AS (PARTITION BY i.txn_id ORDER BY e.ts)
), hits AS (        -- the largest qualifying total for each incoming transaction
    SELECT DISTINCT ON (anchor) *, least(outflow / inflow, 1) AS ratio
    FROM running JOIN usual ON usual.txn_id = anchor
    WHERE inflow >= greatest(cfg('r4.min_inflow'), cfg('r4.inflow_multiple') * usual_inflow)
      AND outflow >= cfg('r4.ratio') * inflow
    ORDER BY anchor, inflow DESC, outflow DESC
), marked AS (
    SELECT *, start_ts > max(end_ts) OVER (PARTITION BY account_id ORDER BY start_ts, anchor
                                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS is_new
    FROM hits
), numbered AS (
    SELECT *, count(*) FILTER (WHERE is_new)
                       OVER (PARTITION BY account_id ORDER BY start_ts, anchor) AS episode
    FROM marked
), best AS (
    SELECT DISTINCT ON (account_id, episode) *,
           min(start_ts) OVER (PARTITION BY account_id, episode) AS window_start,
           max(end_ts)   OVER (PARTITION BY account_id, episode) AS window_end
    FROM numbered ORDER BY account_id, episode, inflow DESC, start_ts
)
SELECT customer_id, account_id, window_start, window_end, inflow, outflow, ratio,
       least(100, 50 + 100 * (ratio - cfg('r4.ratio')) + 5 * (inflow / cfg('r4.min_inflow') - 1)) AS score,
       format('%s came in and %s (%s%%) went out within %s hours',
              fmt_money(inflow), fmt_money(outflow), round(100 * outflow / inflow),
              greatest(1, ceil(extract(epoch FROM end_ts - start_ts) / 3600))) AS reason
FROM best;

-- ---------------------------------------------------------------------------------------
-- R5 Dormant reactivation: 60+ quiet days, then a large transaction. A small "test"
-- payment does not reset the clock: the first week after the wake-up is watched.
CREATE VIEW v_r5_dormant AS
WITH bounds AS (
    SELECT min(ts) AS data_start FROM transactions
), gaps AS (        -- with no earlier transaction, count from opening or the start of the data
    SELECT t.*, coalesce(lag(t.ts) OVER (PARTITION BY t.account_id ORDER BY t.ts, t.txn_id),
                         greatest(a.opened_at::timestamp, b.data_start)) AS last_seen
    FROM v_txn t JOIN accounts a USING (account_id) CROSS JOIN bounds b
), wakes AS (
    SELECT account_id, customer_id, ts AS wake_ts, last_seen
    FROM gaps WHERE ts - last_seen >= make_interval(days => cfg('r5.dormant_days')::int)
), hits AS (
    SELECT DISTINCT ON (w.account_id, w.wake_ts) w.*, t.ts, t.amount, t.direction
    FROM wakes w
    JOIN v_txn t ON t.account_id = w.account_id
                AND t.ts BETWEEN w.wake_ts AND w.wake_ts + make_interval(days => cfg('r5.wake_days')::int)
    WHERE t.amount > cfg('r5.min_amount')
    ORDER BY w.account_id, w.wake_ts, t.amount DESC, t.ts
)
SELECT customer_id, account_id, wake_ts AS window_start, ts AS window_end, amount,
       least(100, 40 + 10 * amount / cfg('r5.min_amount')) AS score,
       format('No activity for %s days, then %s %s on %s', wake_ts::date - last_seen::date,
              fmt_money(amount), CASE direction WHEN 'in' THEN 'came in' ELSE 'went out' END,
              ts::date) AS reason
FROM hits;

-- ---------------------------------------------------------------------------------------
-- All alerts in one shape. Customers already rated HIGH risk get 10 extra points.
CREATE VIEW v_alerts AS
WITH suspicion AS (
    SELECT 'R2 Structuring' AS rule, customer_id, account_id, window_start, window_end, score, reason
      FROM v_r2_structuring
    UNION ALL SELECT 'R3 Velocity', customer_id, account_id, window_start, window_end, score, reason
      FROM v_r3_velocity
    UNION ALL SELECT 'R4 Pass-through', customer_id, account_id, window_start, window_end, score, reason
      FROM v_r4_pass_through
    UNION ALL SELECT 'R5 Dormant', customer_id, account_id, window_start, window_end, score, reason
      FROM v_r5_dormant
), scored AS (
    SELECT s.rule, s.customer_id, s.account_id, s.window_start, s.window_end, s.reason,
           least(100, round(s.score + CASE WHEN c.risk_rating = 'HIGH' THEN 10 ELSE 0 END))::int AS score
    FROM suspicion s JOIN customers c USING (customer_id)
)
SELECT 'R1-' || upper(left(md5(concat_ws('|', customer_id, period_start, direction)), 10)) AS alert_id,
       customer_id, NULL::text AS account_id, 'R1 CTR' AS rule, 'REGULATORY' AS alert_type,
       NULL::int AS score, 'Mandatory' AS risk_band,
       format('Cash %s of %s in %s transaction(s) %s %s, over the %s limit', direction,
              fmt_money(total_cash), txn_count,
              CASE cfg_text('ctr.period') WHEN 'month' THEN 'in the month of'
                                          ELSE 'on business day' END,
              CASE cfg_text('ctr.period') WHEN 'month' THEN to_char(period_start, 'YYYY-MM')
                                          ELSE period_start::text END,
              fmt_money(cfg('ctr.threshold'))) AS reason,
       window_start, window_end
FROM v_r1_ctr
UNION ALL
SELECT left(rule, 2) || '-' || upper(left(md5(concat_ws('|', customer_id, account_id, window_start)), 10)),
       customer_id, account_id, rule, 'SUSPICION', score,
       CASE WHEN score >= cfg('bands.high') THEN 'High'
            WHEN score >= cfg('bands.medium') THEN 'Medium' ELSE 'Low' END,
       reason, window_start, window_end
FROM scored;
