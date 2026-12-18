import hashlib
import json
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db import Base
from models import Product, PurchaseOrder, PurchaseOrderStatus, StockMovement, PurchaseCostAllocation, User
from purchase_orders import POReceiptItem, POReceiptRequest, _receive_po_items, create_purchase_order, PurchaseOrderCreate


@pytest.fixture()
def shop_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    user = User(user_name="PO Tester", email="po-tester@example.com", password="hashed", user_type="OWNER")
    db.add(user)
    db.commit()
    db.refresh(user)
    product = Product(
        user_id=user.id, product_name="Rice", sku="RICE-1",
        current_stock=Decimal("3"), min_stock=2, unit_price=50, purchase_price=40, is_active=True,
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    yield db, user, product
    db.close()
    engine.dispose()


def _order(db, user, product, *, ordered="10", received="0", status=PurchaseOrderStatus.ORDERED):
    db.add(PurchaseOrder(
        shop_id=user.id,
        supplier_name="Supplier A",
        status=status,
        total_cost=Decimal("400"),
        idempotency_key=None,
        items_json=json.dumps([{
            "product_id": product.id,
            "product_name": product.product_name,
            "quantity": float(Decimal(ordered)),
            "unit_cost": 40.0,
            "received_quantity": float(Decimal(received)),
        }]),
    ))
    db.commit()
    return db.query(PurchaseOrder).filter_by(shop_id=user.id).one()


def test_partial_purchase_receipt_adds_only_received_quantity(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product)
    result = _receive_po_items(db, user.id, po.id, "receipt-key-0001", [{"item_index": 0, "quantity": Decimal("4")}])
    db.refresh(product)
    db.refresh(po)
    item = json.loads(po.items_json)[0]
    assert Decimal(str(product.current_stock)) == Decimal("7.000")
    assert Decimal(str(item["received_quantity"])) == Decimal("4.0")
    assert po.status == PurchaseOrderStatus.PARTIALLY_RECEIVED
    assert len(db.query(StockMovement).filter(StockMovement.reference_id.like(f"PO-{po.id}-R-%")).all()) == 1
    assert result["duplicate"] is False


def test_discounted_partial_receipt_updates_landed_and_weighted_average_cost(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product)
    items = json.loads(po.items_json)
    items[0]["discount_amount"] = 25.0
    po.items_json = json.dumps(items)
    db.commit()

    result = _receive_po_items(
        db,
        user.id,
        po.id,
        "receipt-discount-freight-0001",
        [{"item_index": 0, "quantity": Decimal("4")}],
        freight_cost=Decimal("20.00"),
        allocation_method="by_value",
    )

    db.refresh(product)
    allocation = db.query(PurchaseCostAllocation).filter_by(
        shop_id=user.id,
        purchase_order_id=po.id,
        idempotency_key="receipt-discount-freight-0001",
    ).one()
    allocation_row = json.loads(allocation.allocations_json)[0]

    # The ₹25 line discount is spread across all 10 ordered units:
    # ₹40 gross -> ₹37.50 net. ₹20 receipt freight adds ₹5/unit.
    # Four units at ₹42.50 are blended with three existing units at ₹40.
    assert result["duplicate"] is False
    assert Decimal(str(product.current_stock)) == Decimal("7.000")
    assert Decimal(str(product.purchase_price)) == Decimal("41.43")
    assert allocation_row["base_unit_cost"] == 40.0
    assert allocation_row["line_discount_amount"] == 25.0
    assert allocation_row["net_unit_cost"] == 37.5
    assert allocation_row["allocated_additional_cost"] == 20.0
    assert allocation_row["landed_unit_cost"] == 42.5


def test_discounted_partial_receipt_updates_landed_and_weighted_average_cost(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product)
    items = json.loads(po.items_json)
    items[0]["discount_amount"] = 25.0
    po.items_json = json.dumps(items)
    db.commit()

    result = _receive_po_items(
        db,
        user.id,
        po.id,
        "receipt-discount-freight-0001",
        [{"item_index": 0, "quantity": Decimal("4")}],
        freight_cost=Decimal("20.00"),
        allocation_method="by_value",
    )

    db.refresh(product)
    allocation = db.query(PurchaseCostAllocation).filter_by(
        shop_id=user.id,
        purchase_order_id=po.id,
        idempotency_key="receipt-discount-freight-0001",
    ).one()
    allocation_row = json.loads(allocation.allocations_json)[0]

    # The ₹25 discount is spread across all 10 ordered units:
    # ₹40 gross -> ₹37.50 net. ₹20 receipt freight adds ₹5/unit.
    # Four units at ₹42.50 are blended with three existing units at ₹40.
    assert result["duplicate"] is False
    assert Decimal(str(product.current_stock)) == Decimal("7.000")
    assert Decimal(str(product.purchase_price)) == Decimal("41.43")
    assert allocation_row["base_unit_cost"] == 40.0
    assert allocation_row["line_discount_amount"] == 25.0
    assert allocation_row["net_unit_cost"] == 37.5
    assert allocation_row["allocated_additional_cost"] == 20.0
    assert allocation_row["landed_unit_cost"] == 42.5


def test_replaying_same_receipt_key_does_not_add_stock_twice(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product)
    _receive_po_items(db, user.id, po.id, "receipt-key-0001", [{"item_index": 0, "quantity": Decimal("4")}])
    replay = _receive_po_items(db, user.id, po.id, "receipt-key-0001", [{"item_index": 0, "quantity": Decimal("4")}])
    db.refresh(product)
    assert Decimal(str(product.current_stock)) == Decimal("7.000")
    assert replay["duplicate"] is True
    assert db.query(StockMovement).count() == 1


def test_receipt_cannot_exceed_ordered_balance(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product, ordered="5", received="4")
    with pytest.raises(HTTPException) as exc:
        _receive_po_items(db, user.id, po.id, "receipt-key-0002", [{"item_index": 0, "quantity": Decimal("2")}])
    assert exc.value.status_code == 422
    db.refresh(product)
    assert Decimal(str(product.current_stock)) == Decimal("3.000")


def test_purchase_order_creation_uses_idempotency_key_and_conflict_guard(shop_db):
    db, user, product = shop_db
    data = PurchaseOrderCreate(
        supplier_name="Supplier A",
        items=[{"product_id": product.id, "product_name": "Rice", "quantity": 10, "unit_cost": 40}],
        idempotency_key="create-po-idempotency-key",
    )
    first = create_purchase_order(data, db=db, current_user={"user_id": user.id})
    second = create_purchase_order(data, db=db, current_user={"user_id": user.id})
    assert first["id"] == second["id"]
    assert second["duplicate"] is True
    assert db.query(PurchaseOrder).count() == 1

    changed = PurchaseOrderCreate(
        supplier_name="Supplier A",
        items=[{"product_id": product.id, "product_name": "Rice", "quantity": 8, "unit_cost": 40}],
        idempotency_key="create-po-idempotency-key",
    )
    with pytest.raises(HTTPException) as exc:
        create_purchase_order(changed, db=db, current_user={"user_id": user.id})
    assert exc.value.status_code == 409


def test_receipt_replay_with_changed_quantity_is_rejected_without_adding_stock(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product)
    _receive_po_items(db, user.id, po.id, "receipt-key-0002", [{"item_index": 0, "quantity": Decimal("4")}])

    with pytest.raises(HTTPException) as exc:
        _receive_po_items(db, user.id, po.id, "receipt-key-0002", [{"item_index": 0, "quantity": Decimal("5")}])

    db.refresh(product)
    db.refresh(po)
    assert exc.value.status_code == 409
    assert Decimal(str(product.current_stock)) == Decimal("7.000")
    assert Decimal(str(json.loads(po.items_json)[0]["received_quantity"])) == Decimal("4.0")
    assert db.query(StockMovement).count() == 1


def test_first_receipt_can_link_an_unmapped_po_line_by_unique_product_name(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product)
    items = json.loads(po.items_json)
    items[0]["product_id"] = None
    po.items_json = json.dumps(items)
    db.commit()

    result = _receive_po_items(
        db,
        user.id,
        po.id,
        "receipt-name-link-0001",
        [{"item_index": 0, "quantity": Decimal("4")}],
    )

    db.refresh(product)
    db.refresh(po)
    saved_item = json.loads(po.items_json)[0]
    assert result["duplicate"] is False
    assert saved_item["product_id"] == product.id
    assert Decimal(str(product.current_stock)) == Decimal("7.000")
    assert Decimal(str(saved_item["received_quantity"])) == Decimal("4.0")



def test_fractional_receipt_is_normalized_to_storage_precision_and_exact_retry_succeeds(shop_db):
    db, user, product = shop_db
    po = _order(db, user, product)

    first = _receive_po_items(
        db, user.id, po.id, "receipt-precision-0001",
        [{"item_index": 0, "quantity": Decimal("1.2345")}],
    )
    replay = _receive_po_items(
        db, user.id, po.id, "receipt-precision-0001",
        [{"item_index": 0, "quantity": Decimal("1.2345")}],
    )

    db.refresh(product)
    movement = db.query(StockMovement).one()
    db.refresh(po)
    saved_item = json.loads(po.items_json)[0]

    assert first["duplicate"] is False
    assert replay["duplicate"] is True
    assert Decimal(str(movement.quantity)) == Decimal("1.235")
    assert Decimal(str(product.current_stock)) == Decimal("4.235")
    assert Decimal(str(saved_item["received_quantity"])) == Decimal("1.235")


def test_name_only_legacy_purchase_order_receipt_replay_resolves_product_before_compare(shop_db):
    db, user, product = shop_db
    key = "legacy-name-receipt-0001"
    po = PurchaseOrder(
        shop_id=user.id,
        supplier_name="Supplier A",
        status=PurchaseOrderStatus.PARTIALLY_RECEIVED,
        total_cost=Decimal("400"),
        idempotency_key=None,
        items_json=json.dumps([{
            "product_id": None,
            "product_name": "Rice",
            "quantity": 10.0,
            "unit_cost": 40.0,
            "received_quantity": 4.0,
        }]),
    )
    db.add(po)
    db.commit()
    db.refresh(po)

    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:28]
    db.add(StockMovement(
        product_id=product.id,
        movement_type="IN",
        quantity=Decimal("4.000"),
        reason="Purchase Order Receipt",
        reference_id=f"PO-{po.id}-R-{digest}-0",
    ))
    db.commit()

    replay = _receive_po_items(
        db, user.id, po.id, key,
        [{"item_index": 0, "quantity": Decimal("4.000")}],
    )

    assert replay["duplicate"] is True
    assert replay["stock_updates"] == []
    assert db.query(StockMovement).count() == 1
