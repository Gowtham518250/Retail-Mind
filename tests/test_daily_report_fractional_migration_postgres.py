"""PostgreSQL integration test for fractional daily-report quantity migration."""

import importlib.util
import os
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Numeric, create_engine, inspect, text


ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    ROOT / "alembic" / "versions" / "069_daily_report_fractional_top_product_qty.py"
)


def test_daily_report_top_product_quantity_migrates_without_losing_existing_values():
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        pytest.skip("DATABASE_URL is required for this PostgreSQL migration integration test.")

    engine = create_engine(database_url)
    if engine.dialect.name != "postgresql":
        engine.dispose()
        pytest.skip("This production migration is PostgreSQL-specific.")

    schema = f"daily_report_qty_{uuid4().hex[:12]}"
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text("""
                CREATE TABLE daily_reports (
                    id INTEGER PRIMARY KEY,
                    top_product_qty INTEGER NOT NULL DEFAULT 0
                )
            """))
            connection.execute(text("""
                INSERT INTO daily_reports (id, top_product_qty)
                VALUES (1, 4), (2, 0)
            """))

            spec = importlib.util.spec_from_file_location(
                "daily_report_fractional_quantity_migration_test",
                MIGRATION_PATH,
            )
            migration = importlib.util.module_from_spec(spec)
            assert spec and spec.loader
            spec.loader.exec_module(migration)

            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

            column = next(
                item
                for item in inspect(connection).get_columns("daily_reports")
                if item["name"] == "top_product_qty"
            )
            assert isinstance(column["type"], Numeric)
            assert column["type"].precision == 12
            assert column["type"].scale == 3

            saved = connection.execute(text("""
                SELECT id, top_product_qty
                FROM daily_reports
                ORDER BY id
            """)).all()
            assert saved == [
                (1, Decimal("4.000")),
                (2, Decimal("0.000")),
            ]
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()
