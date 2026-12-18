-- SQL Server / Azure SQL Database version of the SCD Type 2 load implemented in scd2/dimension.py.
-- REFERENCE SCRIPT: not executed by this repo's tests or CI. Open it in SSMS, create dbo.stg_customer, run it.
-- Same algorithm and conventions as the Python code: half-open [valid_from, valid_to), open rows end at 9999-12-31.

IF OBJECT_ID('dbo.dim_customer') IS NULL
CREATE TABLE dbo.dim_customer (
    sk          BIGINT IDENTITY(1,1) PRIMARY KEY,
    customer_id INT           NOT NULL,
    name        NVARCHAR(200) NULL,
    email       NVARCHAR(200) NULL,
    city        NVARCHAR(100) NULL,
    segment     NVARCHAR(50)  NULL,
    row_hash    CHAR(32)      NOT NULL,
    valid_from  DATE          NOT NULL,
    valid_to    DATE          NOT NULL,
    is_current  BIT           NOT NULL
);
IF OBJECT_ID('dbo.dim_customer_load_log') IS NULL
CREATE TABLE dbo.dim_customer_load_log (as_of DATE PRIMARY KEY, loaded_at DATETIME2 DEFAULT SYSUTCDATETIME());
GO

CREATE OR ALTER PROCEDURE dbo.usp_load_dim_customer @as_of DATE
AS
BEGIN
    SET NOCOUNT ON; SET XACT_ABORT ON;

    IF EXISTS (SELECT 1 FROM dbo.dim_customer_load_log WHERE as_of = @as_of) RETURN;               -- idempotent re-run
    IF EXISTS (SELECT 1 FROM dbo.dim_customer_load_log WHERE as_of > @as_of)
        THROW 50001, 'Snapshot is older than the latest loaded snapshot; replay from the first affected date.', 1;
    IF EXISTS (SELECT customer_id FROM dbo.stg_customer GROUP BY customer_id HAVING COUNT(*) > 1 OR customer_id IS NULL)
        THROW 50002, 'Staging has duplicate or NULL business keys.', 1;

    BEGIN TRY
        BEGIN TRANSACTION;

        SELECT s.*, CONVERT(CHAR(32), HASHBYTES('MD5', CONCAT_WS('|', ISNULL(s.name,''), ISNULL(s.email,''), ISNULL(s.city,''), ISNULL(s.segment,''))), 2) AS row_hash
        INTO #stg FROM dbo.stg_customer s;

        -- 1. close versions that changed or whose key vanished
        UPDATE d SET valid_to = @as_of, is_current = 0
        FROM dbo.dim_customer d
        WHERE d.is_current = 1
          AND NOT EXISTS (SELECT 1 FROM #stg s WHERE s.customer_id = d.customer_id AND s.row_hash = d.row_hash);

        -- 2. open a current version for keys that have none now
        INSERT INTO dbo.dim_customer (customer_id, name, email, city, segment, row_hash, valid_from, valid_to, is_current)
        SELECT s.customer_id, s.name, s.email, s.city, s.segment, s.row_hash, @as_of, '9999-12-31', 1
        FROM #stg s
        WHERE NOT EXISTS (SELECT 1 FROM dbo.dim_customer d WHERE d.customer_id = s.customer_id AND d.is_current = 1);

        INSERT INTO dbo.dim_customer_load_log (as_of) VALUES (@as_of);
        COMMIT;
    END TRY
    BEGIN CATCH
        IF @@TRANCOUNT > 0 ROLLBACK;
        THROW;
    END CATCH
END
GO

-- EXEC dbo.usp_load_dim_customer @as_of = '2026-01-02';
-- Point-in-time join, usable as an SSRS dataset or a Power BI view:
-- SELECT d.city, SUM(f.amount) AS revenue FROM dbo.fact_orders f
-- JOIN dbo.dim_customer d ON d.customer_id = f.customer_id AND f.order_date >= d.valid_from AND f.order_date < d.valid_to GROUP BY d.city;
-- SQL Server also has system-versioned temporal tables (FOR SYSTEM_TIME AS OF). They record when a row changed in the
-- DATABASE, not the business effective date, so SCD2 is still the usual choice for dimensional history.
