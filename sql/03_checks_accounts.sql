-- Account checks, then promotion.
SET search_path = aml, public;

CREATE TEMP TABLE a ON COMMIT DROP AS
SELECT source_row, malformed,
       nullif(btrim(account_id), '')  AS account_id,
       nullif(btrim(customer_id), '') AS customer_id,
       nullif(btrim(type), '')        AS type,
       lower(nullif(btrim(status), '')) AS status,
       to_date_safe(btrim(opened_at)) AS opened_at,
       nullif(btrim(closed_at), '')   AS closed_raw,
       to_date_safe(btrim(closed_at)) AS closed_at,
       row_number() OVER (PARTITION BY btrim(account_id) ORDER BY source_row) AS copy_no
FROM stg_accounts;

INSERT INTO dq_issues (table_name, record_id, source_row, check_name, severity, action, detail)
SELECT 'accounts', a.account_id, a.source_row, i.*
FROM a CROSS JOIN LATERAL (
    SELECT 'MALFORMED_ROW', 'CRITICAL', 'QUARANTINE', 'Row has the wrong number of columns'
     WHERE malformed
    UNION ALL
    SELECT 'MISSING_ACCOUNT_ID', 'CRITICAL', 'QUARANTINE', 'Account ID is blank'
     WHERE account_id IS NULL AND NOT malformed
    UNION ALL
    SELECT 'DUPLICATE_ACCOUNT_ID', 'CRITICAL', 'QUARANTINE',
           'Account ID was already used by an earlier row; the first row is kept'
     WHERE copy_no > 1 AND account_id IS NOT NULL
    UNION ALL
    SELECT 'ORPHAN_ACCOUNT', 'CRITICAL', 'QUARANTINE',
           'Customer ' || coalesce(customer_id, '(blank)') || ' does not exist'
     WHERE NOT malformed
       AND NOT EXISTS (SELECT 1 FROM customers c WHERE c.customer_id = a.customer_id)
    UNION ALL
    SELECT 'INVALID_OPENED_DATE', 'CRITICAL', 'QUARANTINE', 'Opening date is missing or invalid'
     WHERE opened_at IS NULL AND NOT malformed
    UNION ALL
    SELECT 'INVALID_ACCOUNT_STATUS', 'MEDIUM', 'FLAG',
           'Status "' || coalesce(status, '') || '" is not active or closed'
     WHERE NOT malformed AND (status IS NULL OR status NOT IN ('active', 'closed'))
    UNION ALL
    SELECT 'CLOSED_BEFORE_OPENED', 'HIGH', 'FLAG',
           'Closed on ' || closed_at || ' but opened on ' || opened_at
     WHERE closed_at < opened_at
    UNION ALL
    SELECT 'STATUS_DATE_MISMATCH', 'MEDIUM', 'FLAG',
           CASE WHEN status = 'closed' THEN 'Account is closed but has no valid closing date'
                ELSE 'Account is not closed but has a closing date' END
     WHERE NOT malformed AND ((status = 'closed' AND closed_at IS NULL)
                           OR (status = 'active' AND closed_raw IS NOT NULL))
) AS i(check_name, severity, action, detail);

INSERT INTO dq_quarantine
SELECT 'accounts', s.source_row, s.account_id, string_agg(i.check_name, ', '), to_jsonb(s)
FROM stg_accounts s
JOIN dq_issues i ON i.table_name = 'accounts' AND i.source_row = s.source_row
                AND i.action = 'QUARANTINE'
GROUP BY s.source_row, s.account_id, to_jsonb(s);

INSERT INTO accounts
SELECT account_id, customer_id, type, coalesce(status, 'unknown'), opened_at, closed_at
FROM a
WHERE NOT EXISTS (SELECT 1 FROM dq_quarantine q
                   WHERE q.table_name = 'accounts' AND q.source_row = a.source_row);
