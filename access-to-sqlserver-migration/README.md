# MS Access to SQL Server Migration & Validation Demo

Zero-dependency Python proof-of-concept showing how legacy MS Access tables and management reports are migrated to SQL Server **without silent data loss or duplicate records**.

## What It Demonstrates
- **Production T-SQL generation (`schema_and_views.sql`)**: Proper SQL Server data types, primary/foreign keys, indexes, and recreated management report views (`dbo.vw_MonthlyCustomerRevenue`, `dbo.vw_OrderFulfillmentSummary`).
- **Automated cleansing & quarantine**: Normalizes mixed Access date formats and currency strings while quarantining null IDs, duplicate primary keys, orphan foreign keys, and invalid quantities with exact source row numbers.
- **Mathematical reconciliation**: Compares source vs. target row counts and **SHA-256 column checksums** per table, and runs idempotently on retries.
- **Executive audit output**: Generates `validation_report.html` and `validation_summary.json`.

## Quickstart
```bash
python3 migrate_access_to_sqlserver.py --input sample_access_export --output output
python3 test_migration.py
```
