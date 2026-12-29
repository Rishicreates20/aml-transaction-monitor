-- Client data verification, then promotion to the curated customers table.
-- FLAG keeps the record: an incomplete customer must still be monitored.
-- QUARANTINE is only for rows that cannot be used at all.
SET search_path = aml, public;

CREATE TEMP TABLE c ON COMMIT DROP AS
SELECT source_row, malformed,
       nullif(btrim(customer_id), '') AS customer_id,
       nullif(btrim(name), '')        AS name,
       norm_name(name)                AS name_norm,
       nullif(btrim(dob), '')         AS dob_raw,
       to_date_safe(btrim(dob))       AS dob,
       nullif(btrim(id_number), '')   AS id_number,
       nullif(btrim(address), '')     AS address,
       nullif(btrim(occupation), '')  AS occupation,
       nullif(btrim(country), '')     AS country,
       upper(nullif(btrim(risk_rating), '')) AS risk_rating,
       to_date_safe(btrim(created_at))       AS created_at,
       to_date_safe(btrim(last_kyc_review))  AS last_kyc_review,
       row_number() OVER (PARTITION BY btrim(customer_id) ORDER BY source_row) AS copy_no
FROM stg_customers;

INSERT INTO dq_issues (table_name, record_id, source_row, check_name, severity, action, detail)
SELECT 'customers', c.customer_id, c.source_row, i.*
FROM c CROSS JOIN LATERAL (
    -- Unusable rows
    SELECT 'MALFORMED_ROW', 'CRITICAL', 'QUARANTINE', 'Row has the wrong number of columns'
     WHERE malformed
    UNION ALL
    SELECT 'MISSING_CUSTOMER_ID', 'CRITICAL', 'QUARANTINE', 'Customer ID is blank'
     WHERE customer_id IS NULL AND NOT malformed
    UNION ALL
    SELECT 'DUPLICATE_CUSTOMER_ID', 'CRITICAL', 'QUARANTINE',
           'Customer ID was already used by an earlier row; the first row is kept'
     WHERE copy_no > 1 AND customer_id IS NOT NULL
    -- Missing KYC fields
    UNION ALL
    SELECT 'MISSING_' || f.field, f.severity, 'FLAG', 'KYC field ' || lower(f.field) || ' is blank'
      FROM (VALUES ('NAME', 'HIGH', name), ('ID_NUMBER', 'HIGH', id_number),
                   ('DOB', 'HIGH', dob_raw), ('ADDRESS', 'HIGH', address),
                   ('OCCUPATION', 'MEDIUM', occupation), ('COUNTRY', 'MEDIUM', country)
           ) AS f(field, severity, value)
     WHERE f.value IS NULL AND NOT malformed
    -- Invalid formats
    UNION ALL
    SELECT 'INVALID_ID_NUMBER', 'HIGH', 'FLAG', 'ID number does not match the expected pattern'
     WHERE id_number !~ cfg_text('id_pattern')
    UNION ALL
    SELECT 'INVALID_DOB', 'HIGH', 'FLAG', 'Date of birth "' || dob_raw || '" is not a valid date'
     WHERE dob_raw IS NOT NULL AND dob IS NULL
    UNION ALL
    SELECT 'FUTURE_DOB', 'HIGH', 'FLAG', 'Date of birth ' || dob || ' is in the future'
     WHERE dob > cfg_text('as_of_date')::date
    UNION ALL
    SELECT 'INVALID_COUNTRY', 'MEDIUM', 'FLAG', '"' || country || '" is not an ISO country code'
     WHERE country IS NOT NULL AND NOT EXISTS (SELECT 1 FROM ref_countries r WHERE r.code = country)
    UNION ALL
    SELECT 'INVALID_RISK_RATING', 'MEDIUM', 'FLAG',
           'Risk rating "' || coalesce(risk_rating, '') || '" is not HIGH, MEDIUM or LOW'
     WHERE NOT malformed AND (risk_rating IS NULL OR risk_rating NOT IN ('HIGH', 'MEDIUM', 'LOW'))
    -- Periodic review: an unknown rating gets the strictest cycle
    UNION ALL
    SELECT 'KYC_REVIEW_OVERDUE', 'MEDIUM', 'FLAG',
           CASE WHEN last_kyc_review IS NULL THEN 'No valid KYC review date on file'
                ELSE 'Last KYC review was ' || last_kyc_review || ', past the '
                     || m.months || '-month cycle' END
      FROM (SELECT cfg('kyc_review_months.' ||
                CASE WHEN risk_rating IN ('MEDIUM', 'LOW') THEN risk_rating ELSE 'HIGH' END
            )::int AS months) AS m
     WHERE NOT malformed
       AND (last_kyc_review IS NULL
            OR last_kyc_review + make_interval(months => m.months) < cfg_text('as_of_date')::date)
) AS i(check_name, severity, action, detail);

-- Same person entered twice: same normalised name and date of birth.
INSERT INTO dq_issues (table_name, record_id, source_row, check_name, severity, action, detail)
SELECT 'customers', b.customer_id, b.source_row, 'DUPLICATE_CUSTOMER', 'HIGH', 'FLAG',
       'Same name and date of birth as ' || min(a.customer_id)
FROM c a JOIN c b ON a.name_norm = b.name_norm AND a.dob = b.dob
                 AND a.customer_id < b.customer_id
WHERE a.copy_no = 1 AND b.copy_no = 1 AND NOT a.malformed AND NOT b.malformed
GROUP BY b.customer_id, b.source_row;

-- Probably the same person: same date of birth and a similar spelling (trigrams).
INSERT INTO dq_issues (table_name, record_id, source_row, check_name, severity, action, detail)
SELECT 'customers', b.customer_id, b.source_row, 'POSSIBLE_DUPLICATE_CUSTOMER', 'MEDIUM', 'FLAG',
       'Same date of birth and similar name to ' || min(a.customer_id)
FROM c a JOIN c b ON a.dob = b.dob AND a.customer_id < b.customer_id
                 AND a.name_norm <> b.name_norm AND similarity(a.name_norm, b.name_norm) >= 0.6
WHERE a.copy_no = 1 AND b.copy_no = 1 AND NOT a.malformed AND NOT b.malformed
GROUP BY b.customer_id, b.source_row;

INSERT INTO dq_quarantine
SELECT 'customers', s.source_row, s.customer_id, string_agg(i.check_name, ', '), to_jsonb(s)
FROM stg_customers s
JOIN dq_issues i ON i.table_name = 'customers' AND i.source_row = s.source_row
                AND i.action = 'QUARANTINE'
GROUP BY s.source_row, s.customer_id, to_jsonb(s);

-- person_id links duplicate records so that cash is added up per person, not per record.
-- Records with the same name and date of birth but different ID numbers stay separate.
INSERT INTO customers
SELECT customer_id,
       CASE WHEN name_norm IS NULL OR dob IS NULL THEN customer_id
            WHEN ids_in_group <= 1
            THEN min(customer_id) OVER (PARTITION BY name_norm, dob)
            ELSE min(customer_id) OVER (PARTITION BY name_norm, dob,
                                                     coalesce(id_number, customer_id)) END,
       name, name_norm, dob, id_number, address, occupation, country, risk_rating,
       created_at, last_kyc_review
FROM (
    SELECT c.*, (SELECT count(DISTINCT x.id_number) FROM c x
                  WHERE x.name_norm = c.name_norm AND x.dob = c.dob) AS ids_in_group
    FROM c
    WHERE NOT EXISTS (SELECT 1 FROM dq_quarantine q
                       WHERE q.table_name = 'customers' AND q.source_row = c.source_row)
) AS ok;
