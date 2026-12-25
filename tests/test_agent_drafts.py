import os
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models
from agentic import drafts
from agentic.drafts import DraftError, build_draft_for_tool, submit_draft

SHOP, OTHER_SHOP = 1, 2
CONV = "11111111-1111-4111-8111-111111111111"


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    tables = [
        models.Product.__table__, models.Worker.__table__, models.OnlineOrder.__table__,
        models.Invoice.__table__, models.AgentPendingAction.__table__,
        models.Attendance.__table__, models.Customer.__table__, models.AgentDraft.__table__, models.AgentDraftAudit.__table__,
    ]
    models.Base.metadata.create_all(engine, tables=tables)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _product(db, shop, name, stock=10):
    row = models.Product(user_id=shop, product_name=name, sku=name[:3].upper() + str(shop),
                         current_stock=stock, unit="kg", unit_price=50, is_active=True)
    db.add(row)
    db.commit()
    return row


def test_unknown_tool_gets_no_draft(db):
    assert build_draft_for_tool(db, SHOP, "search_inventory", {}) is None


def test_inventory_draft_lists_only_this_shops_products(db):
    mine = _product(db, SHOP, "Rice")
    _product(db, OTHER_SHOP, "Secret Sugar")
    draft = build_draft_for_tool(db, SHOP, "prepare_inventory_stock_movement", {"quantity": "5"})
    product_field = next(f for f in draft["fields"] if f["key"] == "product_id")
    assert [o["value"] for o in product_field["options"]] == [str(mine.id)]
    assert set(draft["missing_fields"]) == {"product_id", "movement_type"}


def test_model_supplied_foreign_product_id_is_not_prefilled(db):
    other = _product(db, OTHER_SHOP, "Secret Sugar")
    draft = build_draft_for_tool(db, SHOP, "prepare_inventory_stock_movement", {"product_id": other.id})
    assert "product_id" in draft["missing_fields"]


def test_inventory_submit_creates_pending_preview(db):
    product = _product(db, SHOP, "Rice", stock=10)
    result = submit_draft(db, SHOP, CONV, "INVENTORY_STOCK", {
        "product_id": str(product.id), "movement_type": "IN", "quantity": "5", "reason": ""})
    assert result["success"] and result["status"] == "PENDING" and result["preview_hash"]
    # Same form again must not create a second action.
    again = submit_draft(db, SHOP, CONV, "INVENTORY_STOCK", {
        "product_id": str(product.id), "movement_type": "IN", "quantity": "5", "reason": ""})
    assert again["action_id"] == result["action_id"]


def test_submit_rejects_other_shops_product(db):
    other = _product(db, OTHER_SHOP, "Secret Sugar")
    with pytest.raises(DraftError):
        submit_draft(db, SHOP, CONV, "INVENTORY_STOCK", {
            "product_id": str(other.id), "movement_type": "IN", "quantity": "1"})
    assert db.query(models.AgentPendingAction).count() == 0


def test_submit_validation_errors_name_the_fields(db):
    with pytest.raises(DraftError) as err:
        submit_draft(db, SHOP, CONV, "KHATA_LEDGER", {"operation": "CREDIT", "amount": "-5", "customer_name": "Ravi"})
    assert "amount" in err.value.field_errors


def test_unknown_draft_type_rejected(db):
    with pytest.raises(DraftError):
        submit_draft(db, SHOP, CONV, "DROP_TABLE", {})


def test_attendance_submit_blocks_future_date(db):
    worker = models.Worker(shopkeeper_id=SHOP, name="Anil", join_date=datetime(2026, 1, 1).date())
    db.add(worker)
    db.commit()
    with pytest.raises(DraftError):
        submit_draft(db, SHOP, CONV, "ATTENDANCE_RECORD", {
            "worker_id": str(worker.id), "attendance_date": "2999-01-01", "status": "PRESENT"})


def test_attendance_draft_defaults_to_today(db):
    draft = build_draft_for_tool(db, SHOP, "prepare_attendance_record", {"status": "late"})
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    date_field = next(f for f in draft["fields"] if f["key"] == "attendance_date")
    assert date_field["value"] == today
    assert "status" not in draft["missing_fields"]


def test_khata_name_or_phone_required_flags(db):
    draft = build_draft_for_tool(db, SHOP, "prepare_khata_ledger_movement", {"amount": 500, "operation": "credit"})
    assert set(draft["missing_fields"]) == {"customer_name", "customer_phone"}
    draft = build_draft_for_tool(db, SHOP, "prepare_khata_ledger_movement",
                                 {"amount": 500, "operation": "credit", "customer_name": "Ganesh"})
    assert draft["missing_fields"] == []


def test_dispatch_attaches_draft_when_tool_args_are_incomplete(db):
    import asyncio
    from agentic.tools import dispatch_tool

    models.AgentToolExecution.__table__.create(db.get_bind(), checkfirst=True)
    product = _product(db, SHOP, "Rice")
    context = {"db": db, "shop_id": SHOP, "request_id": "req-1", "conversation_id": CONV, "user_text": "add stock"}
    result = asyncio.run(dispatch_tool(
        "prepare_inventory_stock_movement", '{"product_id": %d, "movement_type": "IN"}' % product.id, context))
    assert result["success"] is False
    assert result["draft"]["draft_type"] == "INVENTORY_STOCK"
    assert result["draft"]["missing_fields"] == ["quantity"]
