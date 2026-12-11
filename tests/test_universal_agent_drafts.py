import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models
from agentic.drafts import (
    DraftError,
    approve_persistent_draft,
    build_draft_for_tool,
    cancel_persistent_draft,
    create_persistent_draft,
    execute_persistent_draft,
    get_persistent_draft,
    list_persistent_drafts,
    submit_draft,
    update_persistent_draft,
    validate_persistent_draft,
)

SHOP, OTHER_SHOP = 1, 2
CONV = "11111111-1111-4111-8111-111111111111"
USER_1 = {"id": SHOP, "role": "owner", "user_id": SHOP}


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    tables = [
        models.User.__table__,
        models.AgentConversation.__table__,
        models.AgentMessage.__table__,
        models.AgentPendingAction.__table__,
        models.AgentDraft.__table__,
        models.AgentDraftAudit.__table__,
        models.Product.__table__,
        models.Customer.__table__,
        models.Invoice.__table__,
        models.InvoiceLineItem.__table__,
        models.Payment.__table__,
        models.StockMovement.__table__,
        models.KhataBalance.__table__,
        models.KhataHistory.__table__,
        models.PurchaseOrder.__table__,
        models.ShopExpense.__table__,
        models.UniversalTransaction.__table__,
        models.Worker.__table__,
        models.Attendance.__table__,
        models.OnlineOrder.__table__,
    ]
    models.Base.metadata.create_all(engine, tables=tables)
    session = sessionmaker(bind=engine)()
    session.add(models.AgentConversation(id=CONV, user_id=SHOP, title="Test"))
    session.commit()
    yield session
    session.close()


def _product(db, shop, name, price=50, stock=10):
    row = models.Product(
        user_id=shop,
        product_name=name,
        sku=f"{name[:3].upper()}-{shop}-{abs(hash(name)) % 999}",
        current_stock=stock,
        unit="kg",
        unit_price=price,
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def _customer(db, shop, name, phone):
    row = models.Customer(
        user_id=shop,
        customer_name=name,
        phone=phone,
        whatsapp_number=phone,
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def test_missing_fields_invoice_draft_persists_and_restores(db):
    draft = create_persistent_draft(
        db,
        shop_id=SHOP,
        workflow="create_invoice",
        values={"customer_name": "Gowtham"},
        items=[{"product_name": "Mango", "quantity": 10}],
        conversation_id=CONV,
        source_channel="voice",
    )
    assert draft["status"] == "needs_input"
    assert "unit_price" in draft["missing_fields"]
    assert draft["source_channel"] == "voice"

    restored = list_persistent_drafts(db, shop_id=SHOP)
    assert any(d["draft_id"] == draft["draft_id"] for d in restored)


def test_ambiguous_customer_and_product_detection(db):
    _customer(db, SHOP, "Gowtham", "9876543210")
    _customer(db, SHOP, "Gowtham Rao", "9876543211")
    draft = build_draft_for_tool(
        db,
        SHOP,
        "prepare_khata_ledger_movement",
        {"operation": "CREDIT", "customer_name": "Gowtham", "amount": 500},
    )
    assert draft["status"] == "needs_input"
    assert any(a["field"] == "customer_name" for a in draft["ambiguous_fields"])

    _product(db, SHOP, "Alphonso Mango", price=120)
    _product(db, SHOP, "Banganapalli Mango", price=90)
    stock_draft = build_draft_for_tool(
        db,
        SHOP,
        "prepare_inventory_stock_movement",
        {"product_name": "Mango", "movement_type": "IN", "quantity": 10},
    )
    assert stock_draft["status"] == "needs_input"
    assert any(a["field"] == "product_id" for a in stock_draft["ambiguous_fields"])


def test_invalid_phone_price_and_quantity_states(db):
    draft = create_persistent_draft(
        db,
        shop_id=SHOP,
        workflow="create_customer",
        values={"customer_name": "Ravi", "phone": "123"},
        conversation_id=CONV,
    )
    assert draft["status"] == "needs_input"
    assert any(e["field"] == "phone" for e in draft["validation_errors"])

    prod_draft = create_persistent_draft(
        db,
        shop_id=SHOP,
        workflow="create_product",
        values={"product_name": "Sugar", "unit_price": -10},
        conversation_id=CONV,
    )
    assert any(e["field"] == "unit_price" for e in prod_draft["validation_errors"])


def test_full_draft_lifecycle_create_update_validate_approve_execute_and_idempotency(db):
    draft = create_persistent_draft(
        db,
        shop_id=SHOP,
        workflow="create_expense",
        values={"category": "Rent"},
        conversation_id=CONV,
    )
    assert draft["status"] == "needs_input"

    # Cannot execute before approval
    with pytest.raises(HTTPException) as exc_info:
        execute_persistent_draft(db, shop_id=SHOP, current_user=USER_1, draft_id=draft["draft_id"])
    assert exc_info.value.status_code == 409

    updated = update_persistent_draft(
        db,
        shop_id=SHOP,
        draft_id=draft["draft_id"],
        values={"amount": "1500", "payment_method": "UPI", "description": "Shop rent"},
    )
    assert updated["status"] == "ready"

    validated = validate_persistent_draft(db, shop_id=SHOP, draft_id=draft["draft_id"])
    assert validated["status"] == "ready"

    approved = approve_persistent_draft(db, shop_id=SHOP, draft_id=draft["draft_id"])
    assert approved["status"] == "approved"
    assert approved["pending_action_id"] is not None

    executed = execute_persistent_draft(
        db,
        shop_id=SHOP,
        current_user=USER_1,
        draft_id=draft["draft_id"],
        idempotency_key="exec-exp-1",
    )
    assert executed["success"] is True
    assert executed["duplicate"] is False
    assert executed["draft"]["status"] == "executed"
    assert db.query(models.ShopExpense).count() == 1

    # Duplicate execution is idempotent
    dup = execute_persistent_draft(
        db,
        shop_id=SHOP,
        current_user=USER_1,
        draft_id=draft["draft_id"],
        idempotency_key="exec-exp-1",
    )
    assert dup["duplicate"] is True
    assert db.query(models.ShopExpense).count() == 1


def test_cross_shop_draft_access_denied(db):
    draft = create_persistent_draft(
        db,
        shop_id=SHOP,
        workflow="create_expense",
        values={"category": "Supplies", "amount": "200"},
        conversation_id=CONV,
    )
    with pytest.raises(HTTPException) as exc:
        get_persistent_draft(db, shop_id=OTHER_SHOP, draft_id=draft["draft_id"])
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc2:
        cancel_persistent_draft(db, shop_id=OTHER_SHOP, draft_id=draft["draft_id"])
    assert exc2.value.status_code == 404


def test_expired_draft_handling(db):
    draft = create_persistent_draft(
        db,
        shop_id=SHOP,
        workflow="create_expense",
        values={"category": "Transport", "amount": "300"},
        conversation_id=CONV,
    )
    row = db.query(models.AgentDraft).filter(models.AgentDraft.id == draft["draft_id"]).first()
    row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    db.commit()

    fetched = get_persistent_draft(db, shop_id=SHOP, draft_id=draft["draft_id"])
    assert fetched["status"] == "expired"
    with pytest.raises(HTTPException) as exc:
        approve_persistent_draft(db, shop_id=SHOP, draft_id=draft["draft_id"])
    assert exc.value.status_code == 409


def test_multi_action_atomic_execution_and_rollback(db):
    draft = create_persistent_draft(
        db,
        shop_id=SHOP,
        workflow="multi_action",
        steps=[
            {"workflow": "create_product", "values": {"product_name": "Mango", "unit_price": "80", "current_stock": "20"}},
            {"workflow": "create_expense", "values": {"category": "Transport", "amount": "250"}},
        ],
        conversation_id=CONV,
    )
    assert draft["status"] == "ready"
    approve_persistent_draft(db, shop_id=SHOP, draft_id=draft["draft_id"])
    res = execute_persistent_draft(db, shop_id=SHOP, current_user=USER_1, draft_id=draft["draft_id"])
    assert res["success"] is True
    assert db.query(models.Product).count() == 1
    assert db.query(models.ShopExpense).count() == 1
