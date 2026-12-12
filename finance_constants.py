"""Shared accounting constants so every report/AI query agrees on what 'revenue' is."""

# INCOME rows in universal_transactions that are NOT sales revenue:
#   PAYMENT          - cash-receipt evidence for an invoice, not a second sale
#   REFUND_REQUIRED  - audit row for a cancelled/refunded online order
#   SALE_REVERSAL    - reversal of an earlier sale
#   KHATA_REPAY      - a customer settling credit already given
#   KHATA_CREDIT     - credit extended to a customer (a receivable, not income)
NON_REVENUE_INCOME_CATEGORIES = (
    "PAYMENT",
    "REFUND_REQUIRED",
    "SALE_REVERSAL",
    "KHATA_REPAY",
)


def non_revenue_sql_list() -> str:
    """Quoted list for raw SQL, built from the constants above (never user input)."""
    return ", ".join("'" + c + "'" for c in NON_REVENUE_INCOME_CATEGORIES)
