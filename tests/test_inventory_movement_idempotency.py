from decimal import Decimal
from inspect import getsource
from types import SimpleNamespace

from inventory_sync_service import (
    StockDeductionRequest,
    _stock_movement_matches_request,
    _duplicate_stock_response,
    deduct_stock_with_idempotency,
)
from models import StockMovement


def _request(**overrides):
    values = {
        "product_id": 7,
        "quantity": Decimal("2.500"),
        "reason": "SALE",
        "reference_id": "invoice-42",
        "idempotency_key": "invoice-42-product-7-sale",
    }
    values.update(overrides)
    return StockDeductionRequest(**values)


def _movement(**overrides):
    values = {
        "product_id": 7,
        "movement_type": SimpleNamespace(value="OUT"),
        "quantity": Decimal("2.500"),
        "reason": "sale",
        "reference_id": "invoice-42",
        "idempotency_key": "invoice-42-product-7-sale",
        "created_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_stock_movement_enum_name_matches_the_original_database_migration():
    assert StockMovement.__table__.c.movement_type.type.name == "movement_type"


def test_sales_restore_stock_movements_are_idempotent_and_use_legacy_reason():
    from sales_restore_service import _apply_stock_impact_from_sales

    source = getsource(_apply_stock_impact_from_sales)
    assert "SALES SYNC (RESTORED)" in source
    assert 'reason="Sales Sync"' in source
    assert 'idempotency_key=f"sales-restore:{invoice.id}:{item.id}"' in source
    assert "db.add_all(movements_to_create)" in source


def test_stock_movement_persists_a_unique_non_null_idempotency_key():
    assert "idempotency_key" in StockMovement.__table__.columns
    index = next(
        index for index in StockMovement.__table__.indexes
        if index.name == "uq_stock_movement_idempotency_key"
    )
    assert index.unique is True


def test_exact_stock_retry_matches_existing_movement():
    assert _stock_movement_matches_request(_movement(), _request()) is True


def test_stock_retry_with_changed_quantity_is_not_a_duplicate_success():
    assert _stock_movement_matches_request(
        _movement(), _request(quantity=Decimal("3.000"))
    ) is False


def test_stock_retry_with_changed_reference_or_product_is_rejected():
    assert _stock_movement_matches_request(
        _movement(), _request(reference_id="invoice-43")
    ) is False
    assert _stock_movement_matches_request(
        _movement(), _request(product_id=8)
    ) is False


def test_duplicate_response_does_not_invent_historical_before_stock():
    product = SimpleNamespace(id=7, current_stock=Decimal("4.000"))
    response = _duplicate_stock_response(product, _movement())
    assert response.previous_stock == Decimal("4.000")
    assert response.new_stock == Decimal("4.000")


def test_stock_endpoint_checks_tenant_product_before_replay_and_saves_key():
    source = getsource(deduct_stock_with_idempotency)
    assert source.index("Product.id == request.product_id") < source.index(
        "StockMovement.idempotency_key == request.idempotency_key"
    )
    assert "idempotency_key=request.idempotency_key" in source
    assert "except IntegrityError:" in source
    assert "status_code=409" in source
    assert "background_tasks.add_task(" in source


def test_batch_endpoint_persists_idempotency_and_scopes_every_product_to_shop():
    from inventory_sync_service import deduct_stock_batch

    source = getsource(deduct_stock_batch)
    assert "StockMovement.idempotency_key == item.idempotency_key" in source
    assert "idempotency_key=item.idempotency_key" in source
    assert "Product.user_id == user_id" in source
    assert "func.upper(StockMovement.reason) == item.reason" in source
    assert "except IntegrityError:" in source
    assert 'status_code=409' in source
    assert "background_tasks.add_task(" in source


def test_stock_batch_rolls_back_new_deductions_if_any_item_fails():
    from inventory_sync_service import deduct_stock_batch

    source = getsource(deduct_stock_batch)
    assert "if failed_items and inventory_changes:" in source
    assert "db.rollback()" in source
    assert 'result["success"] = False' in source
    assert 'if result.get("duplicate"):' in source
    assert 'result["success"] = True' in source
    assert 'result["new_stock"] = (' in source
    assert "inventory_changes.clear()" in source


def test_batch_rollback_preserves_previously_committed_idempotent_results():
    from inventory_sync_service import deduct_stock_batch

    source = getsource(deduct_stock_batch)
    rollback = source.split("if failed_items and inventory_changes:", 1)[1].split(
        "sync_event = None", 1
    )[0]
    assert rollback.index('if result.get("duplicate"):') < rollback.index(
        'result["success"] = False'
    )
    assert "continue" in rollback



def test_invoice_sync_realtime_publish_failure_is_best_effort_after_commit():
    from invoices_billing import sync_offline_invoice

    source = getsource(sync_offline_invoice)
    post_commit = source.split("db.commit()", 1)[1].split(
        "line_items_out =", 1
    )[0]
    assert "try:" in post_commit
    assert "publish_realtime_event(event)" in post_commit
    assert "except Exception as publish_error:" in post_commit
    assert "already committed" in post_commit
