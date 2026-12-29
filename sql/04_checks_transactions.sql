-- Transaction checks, then promotion.
SET search_path = aml, public;

CREATE TEMP TABLE t ON COMMIT DROP AS
SELECT s.source_row, s.malformed,
       nullif(btrim(s.txn_id), '')     AS txn_id,
       nullif(btrim(s.account_id), '') AS account_id,
       to_ts_safe(btrim(s.ts))         AS ts,
       -- At most 16 digits and 2 decimals, so NaN, Infinity and 1e9 are rejected
       CASE WHEN btrim(s.amount) ~ '^-?\d{1,16}(\.\d{1,2})?$'
            THEN btrim(s.amount)::numeric END AS amount,
       upper(btrim(s.currency))        AS currency,
       lower(btrim(s.direction))       AS direction,
       lower(btrim(s.channel))         AS channel,
       nullif(btrim(s.branch), '')     AS branch,
       nullif(btrim(s.counterparty), '') AS counterparty,
       row_number() OVER (PARTITION BY btrim(s.txn_id) ORDER BY s.source_row) AS copy_no
FROM stg_transactions s;
CREATE INDEX ON t (account_id);
ANALYZE t;

INSERT INTO dq_issues (table_name, record_id, source_row, check_name, severity, action, detail)
SELECT 'transactions', t.txn_id, t.source_row, i.*
FROM t
LEFT JOIN accounts a  ON a.account_id = t.account_id
LEFT JOIN fx_rates fx ON fx.currency = t.currency
CROSS JOIN LATERAL (
    -- Unusable rows
    SELECT 'MALFORMED_ROW', 'CRITICAL', 'QUARANTINE', 'Row has the wrong number of columns'
     WHERE malformed
    UNION ALL
    SELECT 'MISSING_TXN_ID', 'CRITICAL', 'QUARANTINE', 'Transaction ID is blank'
     WHERE txn_id IS NULL AND NOT malformed
    UNION ALL
    SELECT 'DUPLICATE_TXN_ID', 'CRITICAL', 'QUARANTINE',
           'Transaction ID was already used by an earlier row; the first row is kept'
     WHERE copy_no > 1 AND txn_id IS NOT NULL
    UNION ALL
    SELECT 'ORPHAN_TRANSACTION', 'CRITICAL', 'QUARANTINE',
           'Account ' || coalesce(t.account_id, '(blank)') || ' does not exist'
     WHERE a.account_id IS NULL AND NOT malformed
    UNION ALL
    SELECT 'INVALID_TIMESTAMP', 'CRITICAL', 'QUARANTINE', 'Timestamp is missing or invalid'
     WHERE ts IS NULL AND NOT malformed
    UNION ALL
    SELECT 'FUTURE_TRANSACTION', 'HIGH', 'QUARANTINE', 'Transaction is dated ' || ts::date
     WHERE ts::date > cfg_text('as_of_date')::date
    UNION ALL
    SELECT 'INVALID_AMOUNT', 'CRITICAL', 'QUARANTINE', 'Amount is missing or not a number'
     WHERE amount IS NULL AND NOT malformed
    UNION ALL
    SELECT 'NON_POSITIVE_AMOUNT', 'HIGH', 'QUARANTINE', 'Amount is ' || amount
     WHERE amount <= 0
    UNION ALL
    SELECT 'UNKNOWN_CURRENCY', 'HIGH', 'QUARANTINE',
           'No exchange rate for currency "' || coalesce(t.currency, '') || '"'
     WHERE fx.currency IS NULL AND NOT malformed
    UNION ALL
    SELECT 'INVALID_DIRECTION', 'CRITICAL', 'QUARANTINE',
           'Direction "' || coalesce(direction, '') || '" is not in or out'
     WHERE NOT malformed AND (direction IS NULL OR direction NOT IN ('in', 'out'))
    UNION ALL
    SELECT 'UNKNOWN_CHANNEL', 'HIGH', 'QUARANTINE',
           'Channel "' || coalesce(channel, '') || '" is not recognised'
     WHERE NOT malformed
       AND NOT EXISTS (SELECT 1 FROM ref_channels r WHERE r.channel = t.channel)
    -- Money that moved when it should not have. Kept, because hiding it would hide risk.
    UNION ALL
    SELECT 'TXN_ON_CLOSED_ACCOUNT', 'HIGH', 'FLAG',
           'Transaction on ' || ts::date || ' but the account closed on ' || a.closed_at
     WHERE ts::date > a.closed_at
    UNION ALL
    SELECT 'TXN_BEFORE_ACCOUNT_OPENED', 'HIGH', 'FLAG',
           'Transaction on ' || ts::date || ' but the account opened on ' || a.opened_at
     WHERE ts::date < a.opened_at
) AS i(check_name, severity, action, detail);

INSERT INTO dq_quarantine
SELECT 'transactions', s.source_row, s.txn_id, string_agg(i.check_name, ', '), to_jsonb(s)
FROM stg_transactions s
JOIN dq_issues i ON i.table_name = 'transactions' AND i.source_row = s.source_row
                AND i.action = 'QUARANTINE'
GROUP BY s.source_row, s.txn_id, to_jsonb(s);

INSERT INTO transactions
SELECT t.txn_id, t.account_id, t.ts, business_day(t.ts), t.amount, t.currency,
       round(t.amount * fx.to_base, 2), t.direction, t.channel, t.branch, t.counterparty
FROM t JOIN fx_rates fx USING (currency)
WHERE NOT EXISTS (SELECT 1 FROM dq_quarantine q
                   WHERE q.table_name = 'transactions' AND q.source_row = t.source_row);
ANALYZE transactions;
