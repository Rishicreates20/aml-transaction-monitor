-- Store the current alerts. Existing alerts keep their status; alerts that the data no
-- longer supports are removed.
SET search_path = aml, public;

CREATE TEMP TABLE fresh ON COMMIT DROP AS SELECT * FROM v_alerts;

DELETE FROM alerts WHERE alert_id NOT IN (SELECT alert_id FROM fresh);

INSERT INTO alerts (alert_id, customer_id, account_id, rule, alert_type, score, risk_band,
                    reason, window_start, window_end)
SELECT alert_id, customer_id, account_id, rule, alert_type, score, risk_band,
       reason, window_start, window_end
FROM fresh
ON CONFLICT (alert_id) DO UPDATE SET
    score = excluded.score, risk_band = excluded.risk_band, reason = excluded.reason,
    window_start = excluded.window_start, window_end = excluded.window_end;
