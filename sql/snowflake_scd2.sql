-- Snowflake version of the SCD Type 2 load implemented in scd2/dimension.py.
-- REFERENCE SCRIPT: it is not executed by this repo's tests or CI (they run on SQLite, no Snowflake account needed).
-- Same algorithm, same conventions: half-open [valid_from, valid_to), open rows end at 9999-12-31, hash of tracked columns.
--
-- Usage (Snowsight worksheet or SnowSQL):
--   1. Load the day's FULL snapshot into STG_CUSTOMER (COPY INTO from your stage, or a view over the bronze table).
--   2. SET as_of = '2026-01-02';   then run everything below.

CREATE TABLE IF NOT EXISTS dim_customer (
    sk          NUMBER AUTOINCREMENT START 1 INCREMENT 1,
    customer_id NUMBER       NOT NULL,
    name        VARCHAR,
    email       VARCHAR,
    city        VARCHAR,
    segment     VARCHAR,
    row_hash    VARCHAR(32)  NOT NULL,
    valid_from  DATE         NOT NULL,
    valid_to    DATE         NOT NULL,
    is_current  BOOLEAN      NOT NULL
);
CREATE TABLE IF NOT EXISTS dim_customer_load_log (as_of DATE, loaded_at TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP());

SET as_of = '2026-01-02';

-- Guard rails (run as separate checks; abort the load if any returns rows)
SELECT 'already loaded' AS problem FROM dim_customer_load_log WHERE as_of = $as_of::DATE;
SELECT 'older than latest load' AS problem WHERE (SELECT MAX(as_of) FROM dim_customer_load_log) > $as_of::DATE;
SELECT customer_id, COUNT(*) AS n FROM stg_customer GROUP BY customer_id HAVING COUNT(*) > 1 OR customer_id IS NULL;

BEGIN TRANSACTION;

CREATE OR REPLACE TEMPORARY TABLE _stg AS
SELECT s.*, MD5(CONCAT_WS('|', COALESCE(s.name, ''), COALESCE(s.email, ''), COALESCE(s.city, ''), COALESCE(s.segment, ''))) AS row_hash
FROM stg_customer s;

-- 1. close versions that changed or whose key vanished from the snapshot
UPDATE dim_customer d
SET valid_to = $as_of::DATE, is_current = FALSE
WHERE d.is_current
  AND NOT EXISTS (SELECT 1 FROM _stg s WHERE s.customer_id = d.customer_id AND s.row_hash = d.row_hash);

-- 2. open a current version for every key that has none now (new keys + the ones just closed)
INSERT INTO dim_customer (customer_id, name, email, city, segment, row_hash, valid_from, valid_to, is_current)
SELECT s.customer_id, s.name, s.email, s.city, s.segment, s.row_hash, $as_of::DATE, '9999-12-31'::DATE, TRUE
FROM _stg s
WHERE NOT EXISTS (SELECT 1 FROM dim_customer d WHERE d.customer_id = s.customer_id AND d.is_current);

INSERT INTO dim_customer_load_log (as_of) VALUES ($as_of::DATE);
COMMIT;

-- Point-in-time join (what the Python demo calls the "as-of join")
-- SELECT d.city, SUM(f.amount) FROM fact_orders f
-- JOIN dim_customer d ON d.customer_id = f.customer_id AND f.order_date >= d.valid_from AND f.order_date < d.valid_to
-- GROUP BY 1;

-- Snowflake-specific notes ---------------------------------------------------------------------------------------
-- Time Travel complements SCD2 but does not replace it: it only reaches back DATA_RETENTION_TIME_IN_DAYS (1 day by
-- default, up to 90 on Enterprise edition). SCD2 history is permanent and queryable with plain SQL.
--   SELECT * FROM dim_customer AT (TIMESTAMP => DATEADD(hour, -2, CURRENT_TIMESTAMP()));   -- inspect/recover after a bad load
--
-- Automating with a stream and a task (reads only the rows that changed in the staging table):
--   CREATE STREAM stg_customer_stream ON TABLE stg_customer;
--   CREATE TASK load_dim_customer WAREHOUSE = my_wh SCHEDULE = 'USING CRON 0 2 * * * UTC'
--     WHEN SYSTEM$STREAM_HAS_DATA('stg_customer_stream') AS CALL sp_load_dim_customer();   -- wrap the steps above
--   ALTER TASK load_dim_customer RESUME;
