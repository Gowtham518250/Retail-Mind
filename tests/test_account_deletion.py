"""Account deletion follows the real workers.shopkeeper_id ownership schema."""
from sqlalchemy import Column, ForeignKey, Integer, MetaData, String, Table, create_engine, event, func, select
from sqlalchemy.orm import Session

from account_deletion import delete_shop_data


def test_deletes_only_one_shop_and_its_workers_and_fk_children():
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    metadata = MetaData()
    users = Table(
        "user_details", metadata,
        Column("id", Integer, primary_key=True),
        Column("user_type", String),
    )
    workers = Table(
        "workers", metadata,
        Column("id", Integer, primary_key=True),
        Column("shopkeeper_id", ForeignKey("user_details.id", ondelete="CASCADE")),
        Column("name", String),
    )
    invoices = Table(
        "invoices", metadata,
        Column("id", Integer, primary_key=True),
        Column("user_id", ForeignKey("user_details.id", ondelete="CASCADE")),
    )
    lines = Table(
        "invoice_line_items", metadata,
        Column("id", Integer, primary_key=True),
        Column("invoice_id", ForeignKey("invoices.id", ondelete="CASCADE")),
    )
    events = Table(
        "sync_events", metadata,
        Column("id", Integer, primary_key=True),
        Column("shop_id", Integer),
    )
    metadata.create_all(engine)

    with Session(engine) as db:
        db.execute(users.insert(), [
            {"id": 1, "user_type": "OWNER"},
            {"id": 2, "user_type": "OWNER"},
        ])
        db.execute(workers.insert(), [
            {"id": 11, "shopkeeper_id": 1, "name": "Shop 1 worker"},
            {"id": 22, "shopkeeper_id": 2, "name": "Shop 2 worker"},
        ])
        db.execute(invoices.insert(), [{"id": 101, "user_id": 1}, {"id": 202, "user_id": 2}])
        db.execute(lines.insert(), [{"id": 1001, "invoice_id": 101}, {"id": 2002, "invoice_id": 202}])
        db.execute(events.insert(), [{"id": 1, "shop_id": 1}, {"id": 2, "shop_id": 2}])
        db.commit()

        delete_shop_data(db, 1)

        assert db.execute(select(users.c.id)).scalars().all() == [2]
        assert db.execute(select(workers.c.id)).scalars().all() == [22]
        assert db.execute(select(invoices.c.id)).scalars().all() == [202]
        assert db.execute(select(lines.c.id)).scalars().all() == [2002]
        assert db.execute(select(events.c.id)).scalars().all() == [2]
