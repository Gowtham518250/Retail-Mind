"""PostgreSQL integration test for legacy enum names used by Retail Mind ORM."""

import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic" / "versions" / "068_legacy_postgres_enum_name_repair.py"


def test_migration_converts_legacy_enum_columns_and_adds_missing_gift_card_status():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        pytest.skip("DATABASE_URL is required for this PostgreSQL migration integration test.")

    engine = create_engine(database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("This migration repair is PostgreSQL-specific.")

    schema = f"legacy_enum_names_{uuid4().hex[:12]}"
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))

            enum_specs = {
                "escalation_priority": ("LOW", "MEDIUM", "HIGH", "CRITICAL"),
                "escalation_status": ("PENDING", "IN_PROGRESS", "RESOLVED", "FAILED"),
                "recon_status": ("MATCHED", "DISCREPANCY", "PENDING"),
                "credit_badge": ("CAUTION", "REGULAR", "TRUSTED"),
                "order_status": ("PENDING", "ACCEPTED", "DISPATCHED", "DELIVERED", "CANCELLED", "RETURNED", "REJECTED"),
                "po_status": ("DRAFT", "SENT", "DELIVERED", "CANCELLED", "ORDERED", "PENDING", "PARTIALLY_RECEIVED", "RECEIVED"),
            }
            for type_name, labels in enum_specs.items():
                label_sql = ", ".join("'" + label + "'" for label in labels)
                connection.execute(text(f"CREATE TYPE {type_name} AS ENUM ({label_sql})"))

            connection.execute(text("""
                CREATE TABLE agent_escalations (
                    id INTEGER PRIMARY KEY,
                    priority escalation_priority DEFAULT 'MEDIUM',
                    status escalation_status DEFAULT 'PENDING'
                )
            """))
            connection.execute(text("""
                CREATE TABLE bank_reconciliations (
                    id INTEGER PRIMARY KEY,
                    status recon_status DEFAULT 'PENDING'
                )
            """))
            connection.execute(text("""
                CREATE TABLE customer_credit_scores (
                    id INTEGER PRIMARY KEY,
                    score_badge credit_badge DEFAULT 'REGULAR'
                )
            """))
            connection.execute(text("""
                CREATE TABLE online_orders (
                    id INTEGER PRIMARY KEY,
                    created_at TIMESTAMP,
                    payment_method VARCHAR(20),
                    payment_status VARCHAR(24),
                    order_status order_status DEFAULT 'PENDING'
                )
            """))
            connection.execute(text("""
                CREATE INDEX ix_online_orders_upi_pending_reservation
                ON online_orders (created_at)
                WHERE payment_method = 'UPI'
                  AND payment_status = 'PENDING'
                  AND order_status IN ('PENDING'::order_status, 'ACCEPTED'::order_status)
            """))
            connection.execute(text("""
                CREATE TABLE purchase_orders (
                    id INTEGER PRIMARY KEY,
                    status po_status DEFAULT 'DRAFT'
                )
            """))
            connection.execute(text("""
                CREATE TABLE gift_cards (
                    id INTEGER PRIMARY KEY,
                    card_code VARCHAR(50) NOT NULL
                )
            """))

            connection.execute(text("INSERT INTO agent_escalations (id) VALUES (1)"))
            connection.execute(text("INSERT INTO bank_reconciliations (id) VALUES (1)"))
            connection.execute(text("INSERT INTO customer_credit_scores (id) VALUES (1)"))
            connection.execute(text("INSERT INTO online_orders (id) VALUES (1)"))
            connection.execute(text("INSERT INTO purchase_orders (id) VALUES (1)"))
            connection.execute(text("INSERT INTO gift_cards (id, card_code) VALUES (1, 'TEST-CARD')"))

            spec = importlib.util.spec_from_file_location(
                "legacy_enum_names_repair_test",
                MIGRATION_PATH,
            )
            migration = importlib.util.module_from_spec(spec)
            assert spec and spec.loader
            spec.loader.exec_module(migration)

            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

            expected = {
                "agent_escalations": {"priority": "task_priority", "status": "task_status"},
                "bank_reconciliations": {"status": "bank_reconciliation_status"},
                "customer_credit_scores": {"score_badge": "score_badge"},
                "online_orders": {"order_status": "online_order_status"},
                "purchase_orders": {"status": "purchase_order_status"},
                "gift_cards": {"status": "gift_card_status"},
            }
            inspector = inspect(connection)
            for table, columns in expected.items():
                actual_columns = {
                    item["name"]: item
                    for item in inspector.get_columns(table)
                }
                for column_name, type_name in columns.items():
                    assert column_name in actual_columns
                    assert actual_columns[column_name]["type"].name == type_name

            online_order_indexes = {
                item["name"] for item in inspector.get_indexes("online_orders")
            }
            assert "ix_online_orders_upi_pending_reservation" in online_order_indexes

            # Do not infer a historical lifecycle state or issue timestamp.
            legacy_card = connection.execute(text(
                "SELECT status::text, issued_date FROM gift_cards WHERE id=1"
            )).one()
            assert legacy_card.status is None
            assert legacy_card.issued_date is None
            connection.execute(text(
                "INSERT INTO gift_cards (id, card_code) VALUES (2, 'NEW-CARD')"
            ))
            new_card = connection.execute(text(
                "SELECT status::text, issued_date FROM gift_cards WHERE id=2"
            )).one()
            assert new_card.status == "ACTIVE"
            assert new_card.issued_date is not None
            assert connection.execute(text(
                "SELECT priority::text || ':' || status::text FROM agent_escalations WHERE id=1"
            )).scalar_one() == "MEDIUM:PENDING"
            assert connection.execute(text(
                "SELECT status::text FROM purchase_orders WHERE id=1"
            )).scalar_one() == "DRAFT"
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
