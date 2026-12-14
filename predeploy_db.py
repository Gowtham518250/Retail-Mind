"""Run schema migrations and legacy compatibility DDL once before a Render deploy.

Configure this script as the web service's Render pre-deploy command. Do not use
it as the web process entrypoint: Render runs pre-deploy once per deploy, before
new instances receive traffic, while all web instances then start production_app:app.
"""
import os


_PREDEPLOY_LOCK_ID = 7412061214


def main() -> None:
    # Refuse to run against a local fallback database by accident. Render injects
    # DATABASE_URL for the configured PostgreSQL database.
    if not os.environ.get("DATABASE_URL", "").strip():
        raise RuntimeError(
            "DATABASE_URL is required for the pre-deploy database bootstrap; "
            "refusing to use fallback database settings."
        )

    from db import engine

    # EB executes platform hooks on every instance. Serialize the migration and
    # compatibility bootstrap so parallel instances cannot race Alembic.
    if engine.dialect.name != "postgresql":
        _bootstrap()
        return

    lock_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        print("[PREDEPLOY] Waiting for the cross-instance bootstrap lock.", flush=True)
        lock_conn.exec_driver_sql("SELECT pg_advisory_lock(%s)", (_PREDEPLOY_LOCK_ID,))
        print("[PREDEPLOY] Bootstrap lock acquired.", flush=True)
        _bootstrap()
    finally:
        try:
            lock_conn.exec_driver_sql("SELECT pg_advisory_unlock(%s)", (_PREDEPLOY_LOCK_ID,))
        finally:
            lock_conn.close()


def _bootstrap() -> None:
    from production_boot import (
        _ensure_online_delivery_payment_trigger,
        _ensure_online_order_status_enum,
        _ensure_sales_reference_order_id,
        _ensure_shift_table,
        _ensure_workers_table_schema,
        _run_database_migrations,
    )

    print("[PREDEPLOY] Starting database migration and compatibility checks.", flush=True)
    _run_database_migrations()
    _ensure_online_order_status_enum()
    _ensure_sales_reference_order_id()
    _ensure_online_delivery_payment_trigger()
    _ensure_workers_table_schema()
    _ensure_shift_table()

    # Do not let a deployment go live with an incomplete schema. This catches
    # models added without a corresponding Alembic migration on a fresh DB.
    from sqlalchemy import inspect
    from db import engine
    from models import Base

    inspector = inspect(engine)
    expected_tables = set(Base.metadata.tables.keys())
    actual_tables = set(inspector.get_table_names())
    missing_tables = sorted(expected_tables - actual_tables)
    if missing_tables:
        raise RuntimeError(
            "Database schema is incomplete after migrations; missing model tables: "
            + ", ".join(missing_tables)
        )

    # Verify all mapped columns as well. A present table can still be unusable
    # when a legacy database is missing a column that SQLAlchemy selects.
    missing_columns = {}
    for table_name, model_table in Base.metadata.tables.items():
        actual_columns = {
            column["name"] for column in inspector.get_columns(table_name)
        }
        absent = sorted(set(model_table.columns.keys()) - actual_columns)
        if absent:
            missing_columns[table_name] = absent
    if missing_columns:
        raise RuntimeError(
            "Database schema is incomplete after migrations; missing model columns: "
            + "; ".join(
                f"{table}: {', '.join(columns)}"
                for table, columns in sorted(missing_columns.items())
            )
        )

    print(
        f"[PREDEPLOY] Database bootstrap completed; verified "
        f"{len(expected_tables)} model tables and all mapped columns.",
        flush=True,
    )


if __name__ == "__main__":
    main()
