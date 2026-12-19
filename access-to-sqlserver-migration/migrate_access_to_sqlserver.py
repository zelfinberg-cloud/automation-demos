#!/usr/bin/env python3
"""
MS Access -> SQL Server Migration & Validation Demo (Standard Library Only).

Takes raw MS Access CSV table exports (Customers, Orders, OrderItems) containing
real-world legacy data issues (mixed date formats, currency strings, null IDs,
duplicate primary keys, orphan foreign keys, negative quantities):
  1. Generates production-ready T-SQL (CREATE TABLE + CREATE VIEW management reports).
  2. Runs an idempotent staging-to-target migration into SQLite (dry-run engine).
  3. Quarantines invalid/duplicate/orphan rows with exact row numbers & reasons.
  4. Reconciles source vs. target row counts and SHA-256 column checksums.
  5. Outputs validation_summary.json, schema_and_views.sql, and validation_report.html.

Usage:
  python3 migrate_access_to_sqlserver.py --input sample_access_export --output output
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import html
import json
import re
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


DATE_FORMATS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d-%b-%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
)


def parse_date(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_currency(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    negative = text.startswith("(") and text.endswith(")")
    cleaned = re.sub(r"[^0-9.\-]", "", text)
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
        if negative:
            val = -abs(val)
        return f"{val.quantize(Decimal('0.01'))}"
    except InvalidOperation:
        return None


def parse_int(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def compute_table_checksum(rows: list[tuple[Any, ...]]) -> str:
    """Deterministic SHA-256 over sorted normalized rows (order-independent)."""
    normalized = sorted(
        "|".join("" if v is None else str(v) for v in row) for row in rows
    )
    h = hashlib.sha256()
    for line in normalized:
        h.update(line.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def generate_tsql_schema() -> str:
    return """-- Generated T-SQL Schema & Management Views (MS Access -> SQL Server)
-- Target: SQL Server 2019+ / Azure SQL Database

IF OBJECT_ID('dbo.vw_MonthlyCustomerRevenue', 'V') IS NOT NULL
    DROP VIEW dbo.vw_MonthlyCustomerRevenue;
GO
IF OBJECT_ID('dbo.vw_OrderFulfillmentSummary', 'V') IS NOT NULL
    DROP VIEW dbo.vw_OrderFulfillmentSummary;
GO

IF OBJECT_ID('dbo.OrderItems', 'U') IS NULL
BEGIN
    CREATE TABLE dbo.Customers (
        CustomerID   INT            NOT NULL PRIMARY KEY,
        CompanyName  NVARCHAR(200)  NOT NULL,
        ContactEmail NVARCHAR(200)  NOT NULL,
        Region       NVARCHAR(60)   NOT NULL,
        CreatedDate  DATE           NOT NULL,
        CreditLimit  DECIMAL(12, 2) NOT NULL CONSTRAINT DF_Customers_CreditLimit DEFAULT (0.00)
    );

    CREATE TABLE dbo.Orders (
        OrderID      INT            NOT NULL PRIMARY KEY,
        CustomerID   INT            NOT NULL,
        OrderDate    DATE           NOT NULL,
        Status       NVARCHAR(40)   NOT NULL,
        ShippingFee  DECIMAL(12, 2) NOT NULL CONSTRAINT DF_Orders_ShippingFee DEFAULT (0.00),
        CONSTRAINT FK_Orders_Customers FOREIGN KEY (CustomerID) REFERENCES dbo.Customers(CustomerID)
    );

    CREATE TABLE dbo.OrderItems (
        ItemID       INT            NOT NULL PRIMARY KEY,
        OrderID      INT            NOT NULL,
        SKU          NVARCHAR(60)   NOT NULL,
        Description  NVARCHAR(255)  NOT NULL,
        Quantity     INT            NOT NULL CHECK (Quantity > 0),
        UnitPrice    DECIMAL(12, 2) NOT NULL CHECK (UnitPrice >= 0),
        CONSTRAINT FK_OrderItems_Orders FOREIGN KEY (OrderID) REFERENCES dbo.Orders(OrderID)
    );

    CREATE INDEX IX_Orders_CustomerID_OrderDate ON dbo.Orders (CustomerID, OrderDate);
    CREATE INDEX IX_OrderItems_OrderID ON dbo.OrderItems (OrderID);
END;
GO

-- Recreated Legacy MS Access Report: Monthly Customer Revenue
CREATE VIEW dbo.vw_MonthlyCustomerRevenue AS
SELECT
    FORMAT(o.OrderDate, 'yyyy-MM') AS OrderMonth,
    c.CustomerID,
    c.CompanyName,
    c.Region,
    COUNT(DISTINCT o.OrderID)      AS OrderCount,
    SUM(oi.Quantity * oi.UnitPrice) AS MerchandiseRevenue,
    SUM(DISTINCT o.ShippingFee)    AS ShippingTotal
FROM dbo.Customers c
INNER JOIN dbo.Orders o      ON o.CustomerID = c.CustomerID
INNER JOIN dbo.OrderItems oi ON oi.OrderID   = o.OrderID
WHERE o.Status = 'Completed'
GROUP BY FORMAT(o.OrderDate, 'yyyy-MM'), c.CustomerID, c.CompanyName, c.Region;
GO

-- Recreated Legacy MS Access Report: Order Fulfillment Summary
CREATE VIEW dbo.vw_OrderFulfillmentSummary AS
SELECT
    o.OrderID,
    o.OrderDate,
    c.CompanyName,
    o.Status,
    COUNT(oi.ItemID)                AS LineItems,
    SUM(oi.Quantity * oi.UnitPrice) AS ItemsSubtotal,
    o.ShippingFee,
    SUM(oi.Quantity * oi.UnitPrice) + o.ShippingFee AS OrderGrandTotal
FROM dbo.Orders o
INNER JOIN dbo.Customers c   ON c.CustomerID = o.CustomerID
INNER JOIN dbo.OrderItems oi ON oi.OrderID   = o.OrderID
GROUP BY o.OrderID, o.OrderDate, c.CompanyName, o.Status, o.ShippingFee;
GO
"""


def init_sqlite_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS Customers (
            CustomerID   INTEGER PRIMARY KEY,
            CompanyName  TEXT NOT NULL,
            ContactEmail TEXT NOT NULL,
            Region       TEXT NOT NULL,
            CreatedDate  TEXT NOT NULL,
            CreditLimit  TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS Orders (
            OrderID      INTEGER PRIMARY KEY,
            CustomerID   INTEGER NOT NULL,
            OrderDate    TEXT NOT NULL,
            Status       TEXT NOT NULL,
            ShippingFee  TEXT NOT NULL,
            FOREIGN KEY (CustomerID) REFERENCES Customers(CustomerID)
        );

        CREATE TABLE IF NOT EXISTS OrderItems (
            ItemID       INTEGER PRIMARY KEY,
            OrderID      INTEGER NOT NULL,
            SKU          TEXT NOT NULL,
            Description  TEXT NOT NULL,
            Quantity     INTEGER NOT NULL CHECK (Quantity > 0),
            UnitPrice    TEXT NOT NULL,
            FOREIGN KEY (OrderID) REFERENCES Orders(OrderID)
        );

        CREATE TABLE IF NOT EXISTS Quarantine (
            TableName    TEXT NOT NULL,
            SourceRowNum INTEGER NOT NULL,
            Reason       TEXT NOT NULL,
            RawJson      TEXT NOT NULL,
            PRIMARY KEY (TableName, SourceRowNum)
        );

        DROP VIEW IF EXISTS vw_MonthlyCustomerRevenue;
        CREATE VIEW vw_MonthlyCustomerRevenue AS
        SELECT
            substr(o.OrderDate, 1, 7) AS OrderMonth,
            c.CustomerID,
            c.CompanyName,
            c.Region,
            COUNT(DISTINCT o.OrderID) AS OrderCount,
            ROUND(SUM(oi.Quantity * CAST(oi.UnitPrice AS REAL)), 2) AS MerchandiseRevenue
        FROM Customers c
        INNER JOIN Orders o      ON o.CustomerID = c.CustomerID
        INNER JOIN OrderItems oi ON oi.OrderID   = o.OrderID
        WHERE o.Status = 'Completed'
        GROUP BY substr(o.OrderDate, 1, 7), c.CustomerID, c.CompanyName, c.Region
        ORDER BY OrderMonth, c.CustomerID;
        """
    )
    conn.commit()


def load_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def run_migration(input_dir: Path, output_dir: Path, db_path: Path | None = None) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    target_db = db_path or (output_dir / "migrated_dryrun.sqlite")

    tsql_path = output_dir / "schema_and_views.sql"
    tsql_path.write_text(generate_tsql_schema(), encoding="utf-8")

    conn = sqlite3.connect(str(target_db))
    init_sqlite_db(conn)

    quarantine_rows: list[dict[str, Any]] = []

    def record_quarantine(table: str, row_num: int, reason: str, raw: dict[str, str]) -> None:
        entry = {
            "table": table,
            "source_row": row_num,
            "reason": reason,
            "raw": raw,
        }
        quarantine_rows.append(entry)
        conn.execute(
            """
            INSERT OR REPLACE INTO Quarantine (TableName, SourceRowNum, Reason, RawJson)
            VALUES (?, ?, ?, ?)
            """,
            (table, row_num, reason, json.dumps(raw, sort_keys=True)),
        )

    # 1. Migrate Customers
    raw_customers = load_csv(input_dir / "Customers.csv")
    seen_customer_ids: set[int] = set()
    valid_customers: list[tuple[Any, ...]] = []

    for idx, row in enumerate(raw_customers, start=2):
        cid = parse_int(row.get("CustomerID", ""))
        if cid is None or cid <= 0:
            record_quarantine("Customers", idx, "Missing or invalid CustomerID", row)
            continue
        if cid in seen_customer_ids:
            record_quarantine("Customers", idx, f"Duplicate primary key CustomerID={cid}", row)
            continue
        created = parse_date(row.get("CreatedDate", ""))
        if not created:
            record_quarantine("Customers", idx, f"Unparseable CreatedDate: {row.get('CreatedDate')!r}", row)
            continue
        credit = parse_currency(row.get("CreditLimit", ""))
        if credit is None:
            record_quarantine("Customers", idx, f"Invalid CreditLimit: {row.get('CreditLimit')!r}", row)
            continue
        seen_customer_ids.add(cid)
        rec = (
            cid,
            row.get("CompanyName", "").strip(),
            row.get("ContactEmail", "").strip().lower(),
            row.get("Region", "").strip(),
            created,
            credit,
        )
        valid_customers.append(rec)
        conn.execute(
            """
            INSERT INTO Customers (CustomerID, CompanyName, ContactEmail, Region, CreatedDate, CreditLimit)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(CustomerID) DO UPDATE SET
                CompanyName=excluded.CompanyName,
                ContactEmail=excluded.ContactEmail,
                Region=excluded.Region,
                CreatedDate=excluded.CreatedDate,
                CreditLimit=excluded.CreditLimit
            """,
            rec,
        )

    # 2. Migrate Orders
    raw_orders = load_csv(input_dir / "Orders.csv")
    seen_order_ids: set[int] = set()
    valid_orders: list[tuple[Any, ...]] = []

    for idx, row in enumerate(raw_orders, start=2):
        oid = parse_int(row.get("OrderID", ""))
        if oid is None or oid <= 0:
            record_quarantine("Orders", idx, "Missing or invalid OrderID", row)
            continue
        if oid in seen_order_ids:
            record_quarantine("Orders", idx, f"Duplicate primary key OrderID={oid}", row)
            continue
        cid = parse_int(row.get("CustomerID", ""))
        if cid is None or cid not in seen_customer_ids:
            record_quarantine("Orders", idx, f"Orphan foreign key CustomerID={row.get('CustomerID')!r}", row)
            continue
        odate = parse_date(row.get("OrderDate", ""))
        if not odate:
            record_quarantine("Orders", idx, f"Unparseable OrderDate: {row.get('OrderDate')!r}", row)
            continue
        ship = parse_currency(row.get("ShippingFee", ""))
        if ship is None:
            record_quarantine("Orders", idx, f"Invalid ShippingFee: {row.get('ShippingFee')!r}", row)
            continue
        seen_order_ids.add(oid)
        rec = (oid, cid, odate, row.get("Status", "").strip(), ship)
        valid_orders.append(rec)
        conn.execute(
            """
            INSERT INTO Orders (OrderID, CustomerID, OrderDate, Status, ShippingFee)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(OrderID) DO UPDATE SET
                CustomerID=excluded.CustomerID,
                OrderDate=excluded.OrderDate,
                Status=excluded.Status,
                ShippingFee=excluded.ShippingFee
            """,
            rec,
        )

    # 3. Migrate OrderItems
    raw_items = load_csv(input_dir / "OrderItems.csv")
    seen_item_ids: set[int] = set()
    valid_items: list[tuple[Any, ...]] = []

    for idx, row in enumerate(raw_items, start=2):
        iid = parse_int(row.get("ItemID", ""))
        if iid is None or iid <= 0:
            record_quarantine("OrderItems", idx, "Missing or invalid ItemID", row)
            continue
        if iid in seen_item_ids:
            record_quarantine("OrderItems", idx, f"Duplicate primary key ItemID={iid}", row)
            continue
        oid = parse_int(row.get("OrderID", ""))
        if oid is None or oid not in seen_order_ids:
            record_quarantine("OrderItems", idx, f"Orphan foreign key OrderID={row.get('OrderID')!r}", row)
            continue
        qty = parse_int(row.get("Quantity", ""))
        if qty is None or qty <= 0:
            record_quarantine("OrderItems", idx, f"Invalid non-positive Quantity={row.get('Quantity')!r}", row)
            continue
        price = parse_currency(row.get("UnitPrice", ""))
        if price is None or Decimal(price) < 0:
            record_quarantine("OrderItems", idx, f"Invalid UnitPrice={row.get('UnitPrice')!r}", row)
            continue
        seen_item_ids.add(iid)
        rec = (
            iid,
            oid,
            row.get("SKU", "").strip(),
            row.get("Description", "").strip(),
            qty,
            price,
        )
        valid_items.append(rec)
        conn.execute(
            """
            INSERT INTO OrderItems (ItemID, OrderID, SKU, Description, Quantity, UnitPrice)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(ItemID) DO UPDATE SET
                OrderID=excluded.OrderID,
                SKU=excluded.SKU,
                Description=excluded.Description,
                Quantity=excluded.Quantity,
                UnitPrice=excluded.UnitPrice
            """,
            rec,
        )

    conn.commit()

    def reconcile(table: str, source_total: int, source_valid_rows: list[tuple[Any, ...]], select_sql: str) -> dict[str, Any]:
        target_rows = conn.execute(select_sql).fetchall()
        src_hash = compute_table_checksum(source_valid_rows)
        tgt_hash = compute_table_checksum(target_rows)
        quarantined_count = sum(1 for q in quarantine_rows if q["table"] == table)
        return {
            "table": table,
            "source_rows": source_total,
            "valid_rows": len(source_valid_rows),
            "target_rows": len(target_rows),
            "quarantined_rows": quarantined_count,
            "count_reconciled": (source_total == len(target_rows) + quarantined_count),
            "source_sha256": src_hash,
            "target_sha256": tgt_hash,
            "checksum_match": (src_hash == tgt_hash),
        }

    reconciliation = [
        reconcile(
            "Customers",
            len(raw_customers),
            valid_customers,
            "SELECT CustomerID, CompanyName, ContactEmail, Region, CreatedDate, CreditLimit FROM Customers",
        ),
        reconcile(
            "Orders",
            len(raw_orders),
            valid_orders,
            "SELECT OrderID, CustomerID, OrderDate, Status, ShippingFee FROM Orders",
        ),
        reconcile(
            "OrderItems",
            len(raw_items),
            valid_items,
            "SELECT ItemID, OrderID, SKU, Description, Quantity, UnitPrice FROM OrderItems",
        ),
    ]

    report_rows = [
        {
            "order_month": r[0],
            "customer_id": r[1],
            "company_name": r[2],
            "region": r[3],
            "order_count": r[4],
            "merchandise_revenue": round(float(r[5]), 2),
        }
        for r in conn.execute("SELECT * FROM vw_MonthlyCustomerRevenue").fetchall()
    ]
    conn.close()

    all_passed = all(r["count_reconciled"] and r["checksum_match"] for r in reconciliation)

    summary = {
        "status": "PASS" if all_passed else "FAIL",
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "tsql_file": str(tsql_path.name),
        "totals": {
            "source_rows": sum(r["source_rows"] for r in reconciliation),
            "migrated_rows": sum(r["target_rows"] for r in reconciliation),
            "quarantined_rows": sum(r["quarantined_rows"] for r in reconciliation),
        },
        "tables": reconciliation,
        "quarantine": quarantine_rows,
        "rebuilt_management_report": report_rows,
    }

    (output_dir / "validation_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    (output_dir / "validation_report.html").write_text(
        render_html_report(summary), encoding="utf-8"
    )
    return summary


def render_html_report(summary: dict[str, Any]) -> str:
    table_rows_html = "\n".join(
        f"""
        <tr>
          <td><strong>{html.escape(t['table'])}</strong></td>
          <td>{t['source_rows']}</td>
          <td>{t['target_rows']}</td>
          <td>{t['quarantined_rows']}</td>
          <td><code>{t['target_sha256'][:16]}...</code></td>
          <td><span class="badge {'pass' if t['checksum_match'] and t['count_reconciled'] else 'fail'}">
            {'MATCH' if t['checksum_match'] and t['count_reconciled'] else 'MISMATCH'}
          </span></td>
        </tr>
        """
        for t in summary["tables"]
    )

    quarantine_html = "\n".join(
        f"""
        <tr>
          <td>{html.escape(q['table'])}</td>
          <td>Row {q['source_row']}</td>
          <td>{html.escape(q['reason'])}</td>
          <td><code>{html.escape(json.dumps(q['raw']))}</code></td>
        </tr>
        """
        for q in summary["quarantine"]
    )

    report_html = "\n".join(
        f"""
        <tr>
          <td>{html.escape(r['order_month'])}</td>
          <td>{html.escape(r['company_name'])}</td>
          <td>{html.escape(r['region'])}</td>
          <td>{r['order_count']}</td>
          <td>${r['merchandise_revenue']:,.2f}</td>
        </tr>
        """
        for r in summary["rebuilt_management_report"]
    )

    totals = summary["totals"]
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>MS Access -> SQL Server Migration Validation Report</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 32px; color: #111827; background: #f9fafb; }}
  .container {{ max-width: 1080px; margin: 0 auto; background: #fff; padding: 28px 32px; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,0.06); }}
  h1 {{ margin-top: 0; font-size: 24px; }}
  h2 {{ margin-top: 28px; font-size: 18px; border-bottom: 1px solid #e5e7eb; padding-bottom: 6px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin: 18px 0; }}
  .kpi {{ background: #f3f4f6; border-radius: 8px; padding: 14px 16px; }}
  .kpi .label {{ font-size: 12px; color: #6b7280; text-transform: uppercase; }}
  .kpi .val {{ font-size: 24px; font-weight: 700; margin-top: 4px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 14px; }}
  th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid #e5e7eb; vertical-align: top; }}
  th {{ background: #f9fafb; font-weight: 600; color: #374151; }}
  .badge {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }}
  .badge.pass {{ background: #dcfce7; color: #166534; }}
  .badge.fail {{ background: #fee2e2; color: #991b1b; }}
  code {{ font-size: 12px; background: #f3f4f6; padding: 2px 5px; border-radius: 4px; }}
</style>
</head>
<body>
  <div class="container">
    <h1>MS Access &rarr; SQL Server Migration Validation Report</h1>
    <p>Status: <span class="badge {'pass' if summary['status'] == 'PASS' else 'fail'}">{summary['status']}</span> &middot; Generated {html.escape(summary['generated_at_utc'])}</p>

    <div class="kpis">
      <div class="kpi"><div class="label">Source Rows</div><div class="val">{totals['source_rows']}</div></div>
      <div class="kpi"><div class="label">Migrated Clean</div><div class="val">{totals['migrated_rows']}</div></div>
      <div class="kpi"><div class="label">Quarantined</div><div class="val">{totals['quarantined_rows']}</div></div>
      <div class="kpi"><div class="label">Checksum Audit</div><div class="val">{summary['status']}</div></div>
    </div>

    <h2>1. Table Reconciliation &amp; SHA-256 Checksums</h2>
    <table>
      <thead><tr><th>Table</th><th>Source</th><th>Target</th><th>Quarantined</th><th>SHA-256</th><th>Audit</th></tr></thead>
      <tbody>{table_rows_html}</tbody>
    </table>

    <h2>2. Quarantined Rows (Blocked from Corrupting SQL Server)</h2>
    <table>
      <thead><tr><th>Table</th><th>Line</th><th>Reason</th><th>Raw Source Row</th></tr></thead>
      <tbody>{quarantine_html}</tbody>
    </table>

    <h2>3. Rebuilt Management Report (dbo.vw_MonthlyCustomerRevenue)</h2>
    <table>
      <thead><tr><th>Month</th><th>Company</th><th>Region</th><th>Completed Orders</th><th>Merchandise Revenue</th></tr></thead>
      <tbody>{report_html}</tbody>
    </table>
  </div>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="MS Access -> SQL Server migration & validation demo")
    parser.add_argument("--input", default="sample_access_export", help="Folder with Customers.csv, Orders.csv, OrderItems.csv")
    parser.add_argument("--output", default="output", help="Folder for T-SQL, JSON summary, and HTML report")
    args = parser.parse_args()

    summary = run_migration(Path(args.input), Path(args.output))
    print(f"Migration status: {summary['status']}")
    print(f"Source: {summary['totals']['source_rows']} | Migrated: {summary['totals']['migrated_rows']} | Quarantined: {summary['totals']['quarantined_rows']}")
    print(f"Report written to: {Path(args.output) / 'validation_report.html'}")


if __name__ == "__main__":
    main()
