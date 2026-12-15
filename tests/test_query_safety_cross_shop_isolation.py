"""Cross-shop regression tests for tenant-scoped SQL CTEs.

SQLite is used as a lightweight two-tenant fixture so these tests do not need a
production database. The SQL validator is the production validator; execution
then verifies that the bound tenant ID cannot see the other shop's rows.
"""
import sqlite3

from query_safety import validate_read_only_tenant_sql


CATALOG = {
    "invoices": {
        "content": "TABLE: invoices\nCOLUMNS:\n- user_id (integer): tenant scope"
    },
    "invoice_line_items": {
        "content": "TABLE: invoice_line_items\nRELATIONSHIPS:\n- invoice_id -> invoices.id"
    },
}

TENANT_SCOPED_CTE_SQL = (
    "WITH tenant_items AS ("
    " SELECT li.id, i.user_id"
    " FROM invoice_line_items li"
    " JOIN invoices i ON li.invoice_id = i.id"
    " WHERE i.user_id = :user_id"
    ") "
    "SELECT id FROM tenant_items ORDER BY id"
)


def _two_shop_database():
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE invoices (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL)"
    )
    db.execute(
        "CREATE TABLE invoice_line_items (id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL)"
    )
    db.executemany(
        "INSERT INTO invoices (id, user_id) VALUES (?, ?)",
        [(101, 1001), (202, 2002)],
    )
    db.executemany(
        "INSERT INTO invoice_line_items (id, invoice_id) VALUES (?, ?)",
        [(10001, 101), (10002, 101), (20001, 202)],
    )
    return db


def test_tenant_scoped_cte_isolated_between_two_shops():
    valid, reason = validate_read_only_tenant_sql(TENANT_SCOPED_CTE_SQL, CATALOG)
    assert (valid, reason) == (True, "ok")

    db = _two_shop_database()
    try:
        shop_one_rows = db.execute(
            TENANT_SCOPED_CTE_SQL, {"user_id": 1001}
        ).fetchall()
        shop_two_rows = db.execute(
            TENANT_SCOPED_CTE_SQL, {"user_id": 2002}
        ).fetchall()
    finally:
        db.close()

    assert shop_one_rows == [(10001,), (10002,)]
    assert shop_two_rows == [(20001,)]
    assert set(shop_one_rows).isdisjoint(set(shop_two_rows))


def test_cte_shadowing_indirect_table_is_rejected_before_execution():
    # Without validation, this CTE could return line items from both shops.
    # The validator must reject the ambiguous physical-table/CTE name collision.
    sql = (
        "WITH invoice_line_items AS ("
        " SELECT li.id FROM invoice_line_items li"
        ") "
        "SELECT id FROM invoice_line_items"
    )
    valid, reason = validate_read_only_tenant_sql(sql, CATALOG)
    assert valid is False
    assert reason == "cte_shadows_tenant_table"
