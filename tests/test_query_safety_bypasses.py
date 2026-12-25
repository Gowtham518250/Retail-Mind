"""AI-written SQL must not be able to reach another shop's rows."""
import pytest

from query_safety import validate_read_only_tenant_sql


CATALOG = {name: {"content": f"TABLE: {name}"} for name in ("invoices", "invoice_line_items")}


@pytest.mark.parametrize("sql", [
    'SELECT li.* FROM invoices i JOIN invoice_line_items li ON li.invoice_id = i.id OR 1=1 WHERE i.user_id = :user_id',
    'SELECT li.* FROM invoices i JOIN invoice_line_items li ON NOT (li.invoice_id = i.id) WHERE i.user_id = :user_id',
    "SELECT query_to_xml('select * from users', true, true, '') FROM invoices WHERE user_id = :user_id",
    'SELECT "pg_read_file"(\'x\') FROM invoices WHERE user_id = :user_id',
])
def test_bypass_is_rejected(sql):
    assert validate_read_only_tenant_sql(sql, CATALOG)[0] is False


def test_normal_join_is_allowed():
    sql = "SELECT li.* FROM invoices i JOIN invoice_line_items li ON li.invoice_id = i.id WHERE i.user_id = :user_id"
    assert validate_read_only_tenant_sql(sql, CATALOG) == (True, "ok")
