"""PostgreSQL integration test for the legacy universal transaction enum repair."""

import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic" / "versions" / "067_universal_transaction_enum_repair.py"


def test_migration_converts_legacy_tx_type_without_losing_journal_rows():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        pytest.skip("DATABASE_URL is required for this PostgreSQL migration integration test.")

    engine = create_engine(database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("This migration repair is PostgreSQL-specific.")

    schema = f"legacy_enum_repair_{uuid4().hex[:12]}"
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text(
                "CREATE TYPE tx_type AS ENUM ('INCOME', 'EXPENSE')"
            ))
            connection.execute(text("""
                CREATE TABLE universal_transactions (
                    id INTEGER PRIMARY KEY,
                    tx_type tx_type NOT NULL
                )
            """))
            connection.execute(text("""
                INSERT INTO universal_transactions (id, tx_type)
                VALUES (1, 'INCOME'), (2, 'EXPENSE')
            """))

            spec = importlib.util.spec_from_file_location(
                "universal_transaction_enum_repair_test",
                MIGRATION_PATH,
            )
            migration = importlib.util.module_from_spec(spec)
            assert spec and spec.loader
            spec.loader.exec_module(migration)

            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

            column = next(
                item
                for item in inspect(connection).get_columns("universal_transactions")
                if item["name"] == "tx_type"
            )
            assert column["type"].name == "universal_transaction_type"

            saved = connection.execute(text("""
                SELECT id, tx_type::text
                FROM universal_transactions
                ORDER BY id
            """)).all()
            assert saved == [(1, "INCOME"), (2, "EXPENSE")]
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
