from query_safety import validate_read_only_tenant_sql

CATALOG = {
    "invoices": {"content": "TABLE: invoices\nCOLUMNS:\n- user_id (integer): tenant scope"},
    "customers": {"content": "TABLE: customers\nCOLUMNS:\n- user_id (integer): tenant scope"},
    "invoice_line_items": {"content": "TABLE: invoice_line_items\nRELATIONSHIPS:\n- invoice_id -> invoices.id"},
}


def test_nested_cte_cannot_hide_unscoped_tenant_table():
    sql = (
        "WITH scoped AS (SELECT i.id FROM invoices i WHERE i.user_id=:user_id), "
        "leak AS (SELECT c.email FROM customers c) "
        "SELECT scoped.id FROM scoped CROSS JOIN leak"
    )
    assert not validate_read_only_tenant_sql(sql, CATALOG)[0]


def test_union_branches_are_independently_tenant_scoped():
    valid = (
        "SELECT i.id FROM invoices i WHERE i.user_id=:user_id "
        "UNION ALL SELECT c.id FROM customers c WHERE c.user_id=:user_id"
    )
    invalid = (
        "SELECT i.id FROM invoices i WHERE i.user_id=:user_id "
        "UNION ALL SELECT c.id FROM customers c"
    )
    assert validate_read_only_tenant_sql(valid, CATALOG) == (True, "ok")
    assert not validate_read_only_tenant_sql(invalid, CATALOG)[0]
