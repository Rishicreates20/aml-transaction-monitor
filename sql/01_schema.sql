-- Tables for the staging -> quarantine -> curated flow, plus the config helpers.
-- Safe to run again: nothing here deletes data.

CREATE SCHEMA IF NOT EXISTS aml;
CREATE EXTENSION IF NOT EXISTS pg_trgm  SCHEMA public;
CREATE EXTENSION IF NOT EXISTS unaccent SCHEMA public;
SET search_path = aml, public;

-- 1. Staging: every column is text and there are no keys, so any CSV row can land.
CREATE TABLE IF NOT EXISTS stg_customers (
    source_row int, malformed boolean,
    customer_id text, name text, dob text, id_number text, address text, occupation text,
    country text, risk_rating text, created_at text, last_kyc_review text
);
CREATE TABLE IF NOT EXISTS stg_accounts (
    source_row int, malformed boolean,
    account_id text, customer_id text, type text, status text, opened_at text, closed_at text
);
CREATE TABLE IF NOT EXISTS stg_transactions (
    source_row int, malformed boolean,
    txn_id text, account_id text, ts text, amount text, currency text, direction text,
    channel text, branch text, counterparty text
);

-- 2. Data quality results.
CREATE TABLE IF NOT EXISTS dq_issues (
    issue_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    table_name text NOT NULL,
    record_id  text,
    source_row int,                       -- line in the CSV file, header = 1
    check_name text NOT NULL,
    severity   text NOT NULL CHECK (severity IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')),
    action     text NOT NULL CHECK (action IN ('QUARANTINE', 'FLAG')),
    detail     text NOT NULL
);
CREATE INDEX IF NOT EXISTS dq_issues_row_idx ON dq_issues (table_name, source_row);
CREATE TABLE IF NOT EXISTS dq_quarantine (
    table_name text NOT NULL,
    source_row int  NOT NULL,
    record_id  text,
    reasons    text NOT NULL,
    raw        jsonb NOT NULL,            -- the row exactly as it arrived
    PRIMARY KEY (table_name, source_row)
);

-- 3. Curated tables: typed, keyed, and the only tables the rules read.
CREATE TABLE IF NOT EXISTS customers (
    customer_id     text PRIMARY KEY,
    person_id       text NOT NULL,        -- same value for duplicate records of one person
    name            text,
    name_norm       text,                 -- lower case, no accents or punctuation
    dob             date,
    id_number       text,
    address         text,
    occupation      text,
    country         text,
    risk_rating     text,
    created_at      date,
    last_kyc_review date
);
CREATE INDEX IF NOT EXISTS customers_name_trgm_idx
    ON customers USING gin (name_norm public.gin_trgm_ops);
CREATE TABLE IF NOT EXISTS accounts (
    account_id  text PRIMARY KEY,
    customer_id text NOT NULL REFERENCES customers,
    type        text,
    status      text NOT NULL,
    opened_at   date NOT NULL,
    closed_at   date
);
CREATE TABLE IF NOT EXISTS transactions (
    txn_id        text PRIMARY KEY,
    account_id    text NOT NULL REFERENCES accounts,
    ts            timestamp NOT NULL,     -- local branch time
    business_date date NOT NULL,          -- after the cutoff, weekend and holiday roll
    amount        numeric(18, 2) NOT NULL CHECK (amount > 0),
    currency      text NOT NULL,
    amount_base   numeric(18, 2) NOT NULL,
    direction     text NOT NULL CHECK (direction IN ('in', 'out')),
    channel       text NOT NULL,
    branch        text,
    counterparty  text
);
CREATE INDEX IF NOT EXISTS transactions_account_ts_idx ON transactions (account_id, ts);

-- 4. Alerts. The id is a hash of what the alert is about, so a re-run keeps the
--    analyst's status instead of creating the alert again.
CREATE TABLE IF NOT EXISTS alerts (
    alert_id     text PRIMARY KEY,
    customer_id  text NOT NULL,
    account_id   text,
    rule         text NOT NULL,
    alert_type   text NOT NULL CHECK (alert_type IN ('REGULATORY', 'SUSPICION')),
    score        int CHECK (score BETWEEN 0 AND 100),
    risk_band    text NOT NULL,
    reason       text NOT NULL,
    window_start timestamp NOT NULL,
    window_end   timestamp NOT NULL,
    status       text NOT NULL DEFAULT 'Open' CHECK (status IN ('Open', 'Escalated', 'Closed'))
);

-- 5. Configuration, filled from config.yaml.
CREATE TABLE IF NOT EXISTS rule_config (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS holidays (day date PRIMARY KEY);
CREATE TABLE IF NOT EXISTS fx_rates (currency text PRIMARY KEY, to_base numeric NOT NULL);
CREATE TABLE IF NOT EXISTS ref_channels (channel text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS ref_countries (code text PRIMARY KEY);

-- A missing key raises an error. A NULL threshold would silently switch a rule off.
CREATE OR REPLACE FUNCTION cfg_text(p_key text) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE v text;
BEGIN
    SELECT value INTO v FROM aml.rule_config WHERE key = p_key;
    IF v IS NULL THEN RAISE EXCEPTION 'rule_config has no key "%"', p_key; END IF;
    RETURN v;
END $$;

CREATE OR REPLACE FUNCTION cfg(p_key text) RETURNS numeric
LANGUAGE sql STABLE AS $$ SELECT aml.cfg_text(p_key)::numeric $$;

-- Not called money(): that name is a built-in PostgreSQL type and would win.
CREATE OR REPLACE FUNCTION fmt_money(p numeric) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT aml.cfg_text('symbol') || to_char(p, 'FM999,999,999,999,990') $$;

-- The business day a transaction counts towards: after the cutoff it is the next day,
-- and weekends and holidays roll forward (31 CFR 1010.313).
CREATE OR REPLACE FUNCTION business_day(p_ts timestamp) RETURNS date
LANGUAGE plpgsql STABLE AS $$
DECLARE d date := p_ts::date;
BEGIN
    IF p_ts::time >= aml.cfg_text('business_day.cutoff')::time THEN d := d + 1; END IF;
    WHILE extract(isodow FROM d) > 5 OR EXISTS (SELECT 1 FROM aml.holidays WHERE day = d) LOOP
        d := d + 1;
    END LOOP;
    RETURN d;
END $$;

CREATE OR REPLACE FUNCTION norm_name(p text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT nullif(btrim(regexp_replace(
        lower(public.unaccent(p)), '[^a-z0-9]+', ' ', 'g')), '') $$;

-- Text to date, or NULL when it is not a real ISO date.
CREATE OR REPLACE FUNCTION to_date_safe(p text) RETURNS date
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN p ~ '^\d{4}-\d{2}-\d{2}$' AND pg_input_is_valid(p, 'date')
                THEN p::date END $$;
CREATE OR REPLACE FUNCTION to_ts_safe(p text) RETURNS timestamp
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN p ~ '^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?$'
                 AND pg_input_is_valid(p, 'timestamp')
                THEN p::timestamp END $$;
