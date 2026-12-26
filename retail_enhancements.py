"""Additive, owner-confirmed retail workflows for landed cost, returns and AI-assisted intake.

These endpoints deliberately keep OCR/photo recognition in preview mode. Inventory,
supplier balances and refunds are changed only after an authenticated owner confirms.
"""
from __future__ import annotations

import base64
import io
import hashlib
import json
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from db import get_db
from models import (
    Invoice, InvoiceLineItem, Product, PurchaseInvoiceImport, PurchaseOrder,
    SalesReturn, StockMovement, StockMovementType, Worker, WorkerRolePolicy,
)
from security import owner_only, resolve_shop_id
from inventory import _inventory_import_groq_json

router = APIRouter(prefix="/api/retail", tags=["Retail Enhancements"])
_CENT = Decimal("0.01")
_MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _money(value: Any) -> Decimal:
    try:
        result = Decimal(str(value if value is not None else 0))
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Invalid monetary value.")
    if not result.is_finite() or result < 0:
        raise HTTPException(status_code=422, detail="Monetary values must be finite and non-negative.")
    return result.quantize(_CENT, rounding=ROUND_HALF_UP)


def _number(value: Any, field: str, *, positive: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(status_code=422, detail=f"{field} must be a valid number.")
    if not result.is_finite() or result < 0 or (positive and result <= 0):
        raise HTTPException(status_code=422, detail=f"{field} must be finite and {'greater than zero' if positive else 'non-negative'}.")
    return result


def _iso(value):
    return value.isoformat() if value else None


class ProductPriceChange(BaseModel):
    product_id: int = Field(..., gt=0)
    unit_price: Optional[Decimal] = Field(None, ge=0)
    wholesale_price: Optional[Decimal] = Field(None, ge=0)
    purchase_price: Optional[Decimal] = Field(None, ge=0)
    hsn_code: Optional[str] = Field(None, max_length=16)
    barcode: Optional[str] = Field(None, max_length=50)


class BulkPriceUpdate(BaseModel):
    items: list[ProductPriceChange] = Field(..., min_length=1, max_length=500)

    @field_validator("items")
    @classmethod
    def unique_products(cls, value):
        ids = [item.product_id for item in value]
        if len(ids) != len(set(ids)):
            raise ValueError("Each product may appear only once in a bulk update.")
        return value


@router.post("/products/bulk-prices")
def bulk_update_product_prices(
    request: BulkPriceUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Atomically update approved catalog prices/codes for one shop."""
    shop_id = resolve_shop_id(current_user)
    changed = []
    try:
        products = {
            product.id: product
            for product in db.query(Product).filter(
                Product.user_id == shop_id,
                Product.is_active.is_(True),
                Product.id.in_([item.product_id for item in request.items]),
            ).with_for_update().all()
        }
        missing = sorted(set(item.product_id for item in request.items) - set(products))
        if missing:
            raise HTTPException(status_code=404, detail={"message": "One or more products were not found in this shop.", "product_ids": missing})

        for update in request.items:
            product = products[update.product_id]
            before = {
                "unit_price": float(product.unit_price or 0),
                "wholesale_price": float(product.wholesale_price or 0),
                "purchase_price": float(product.purchase_price or 0),
                "hsn_code": product.hsn_code,
                "barcode": product.barcode,
            }
            for field in ("unit_price", "wholesale_price", "purchase_price"):
                value = getattr(update, field)
                if value is not None:
                    setattr(product, field, _money(value))
            if update.hsn_code is not None:
                cleaned_hsn = re.sub(r"\s+", "", update.hsn_code).upper()
                if cleaned_hsn and not re.fullmatch(r"[A-Z0-9]{4,16}", cleaned_hsn):
                    raise HTTPException(status_code=422, detail="HSN/SAC code must contain 4–16 letters or digits.")
                product.hsn_code = cleaned_hsn or None
            if update.barcode is not None:
                product.barcode = re.sub(r"\s+", "", update.barcode) or None
            changed.append({
                "product_id": product.id,
                "product_name": product.product_name,
                "before": before,
                "after": {
                    "unit_price": float(product.unit_price or 0),
                    "wholesale_price": float(product.wholesale_price or 0),
                    "purchase_price": float(product.purchase_price or 0),
                    "hsn_code": product.hsn_code,
                    "barcode": product.barcode,
                },
            })
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Bulk price update failed; no changes were saved.") from exc
    return {"success": True, "updated_count": len(changed), "items": changed}


@router.get("/inventory/valuation.csv")
def inventory_valuation_csv(
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Download stock valuation with SKU, HSN and barcode identifiers."""
    import csv
    from io import StringIO

    valuation = inventory_valuation(db=db, current_user=current_user)
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Product", "SKU", "Barcode", "HSN/SAC", "Quantity", "Unit",
        "Purchase Cost / Unit", "Selling Price", "Wholesale Price",
        "Stock Cost Value", "Stock Retail Value",
    ])
    for item in valuation["items"]:
        writer.writerow([
            item["product_name"], item["sku"], item["barcode"] or "",
            item["hsn_code"] or "", item["quantity"], item["unit"],
            item["purchase_cost_per_unit"], item["selling_price"],
            item["wholesale_price"], item["stock_cost_value"],
            item["stock_retail_value"],
        ])
    return Response(
        output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="retail-mind-stock-valuation.csv"'},
    )


@router.get("/inventory/valuation")
def inventory_valuation(
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Show stock value at weighted-average purchase cost and current retail price."""
    shop_id = resolve_shop_id(current_user)
    products = db.query(Product).filter(
        Product.user_id == shop_id,
        Product.is_active.is_(True),
    ).order_by(Product.product_name.asc()).all()
    rows = []
    cost_total = Decimal("0")
    retail_total = Decimal("0")
    for product in products:
        quantity = Decimal(str(product.current_stock or 0))
        cost = _money(product.purchase_price or 0)
        retail = _money(product.unit_price or 0)
        cost_value = (quantity * cost).quantize(_CENT, rounding=ROUND_HALF_UP)
        retail_value = (quantity * retail).quantize(_CENT, rounding=ROUND_HALF_UP)
        cost_total += cost_value
        retail_total += retail_value
        rows.append({
            "product_id": product.id,
            "product_name": product.product_name,
            "sku": product.sku,
            "barcode": product.barcode,
            "hsn_code": product.hsn_code,
            "quantity": float(quantity),
            "unit": product.unit or "pcs",
            "purchase_cost_per_unit": float(cost),
            "selling_price": float(retail),
            "wholesale_price": float(product.wholesale_price or 0),
            "stock_cost_value": float(cost_value),
            "stock_retail_value": float(retail_value),
        })
    return {
        "basis": "weighted_average_purchase_cost",
        "product_count": len(rows),
        "stock_cost_value": float(cost_total.quantize(_CENT)),
        "stock_retail_value": float(retail_total.quantize(_CENT)),
        "potential_gross_margin": float((retail_total - cost_total).quantize(_CENT)),
        "items": rows,
        "note": "Values are estimates based on each product's recorded weighted-average purchase_price. They exclude tax and selling expenses.",
    }


class ReturnLineCreate(BaseModel):
    invoice_line_item_id: int = Field(..., gt=0)
    quantity: Decimal = Field(..., gt=0)
    restock: bool = True
    condition: str = Field("SELLABLE", max_length=24)


class SalesReturnCreate(BaseModel):
    invoice_id: int = Field(..., gt=0)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    reason: str = Field(..., min_length=2, max_length=200)
    items: list[ReturnLineCreate] = Field(..., min_length=1, max_length=100)

    @field_validator("items")
    @classmethod
    def unique_invoice_lines(cls, value):
        ids = [item.invoice_line_item_id for item in value]
        if len(ids) != len(set(ids)):
            raise ValueError("Each invoice line may appear only once in a return.")
        return value


def _returned_quantities(db: Session, shop_id: int, invoice_id: int) -> dict[int, Decimal]:
    records = db.query(SalesReturn).filter(
        SalesReturn.shop_id == shop_id,
        SalesReturn.invoice_id == invoice_id,
        SalesReturn.status != "CANCELLED",
    ).all()
    totals: dict[int, Decimal] = {}
    for record in records:
        try:
            lines = json.loads(record.lines_json or "[]")
        except (TypeError, ValueError):
            raise HTTPException(status_code=409, detail="Existing return history needs manual reconciliation.")
        for line in lines:
            line_id = int(line.get("invoice_line_item_id") or 0)
            totals[line_id] = totals.get(line_id, Decimal("0")) + Decimal(str(line.get("quantity") or 0))
    return totals


@router.post("/returns")
def create_sales_return(
    request: SalesReturnCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Issue a server-persisted credit note and optionally restock sellable goods."""
    shop_id = resolve_shop_id(current_user)
    existing = db.query(SalesReturn).filter(
        SalesReturn.shop_id == shop_id,
        SalesReturn.idempotency_key == request.idempotency_key,
    ).first()
    if existing:
        return {
            "success": True,
            "duplicate": True,
            "return_id": existing.id,
            "credit_note_number": existing.credit_note_number,
            "total_amount": float(existing.total_amount),
            "refund_status": existing.refund_status,
        }

    invoice = db.query(Invoice).filter(
        Invoice.id == request.invoice_id,
        Invoice.user_id == shop_id,
    ).with_for_update().first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Original invoice was not found for this shop.")
    if str(getattr(invoice.status, "value", invoice.status)).upper() == "CANCELLED":
        raise HTTPException(status_code=409, detail="A cancelled invoice cannot be returned.")

    previously_returned = _returned_quantities(db, shop_id, invoice.id)
    line_ids = [item.invoice_line_item_id for item in request.items]
    invoice_lines = db.query(InvoiceLineItem).filter(
        InvoiceLineItem.invoice_id == invoice.id,
        InvoiceLineItem.id.in_(line_ids),
    ).with_for_update().all()
    line_by_id = {line.id: line for line in invoice_lines}
    missing = sorted(set(line_ids) - set(line_by_id))
    if missing:
        raise HTTPException(status_code=422, detail={"message": "A return line does not belong to the original invoice.", "line_ids": missing})

    lines_out = []
    subtotal_returned = Decimal("0")
    stock_updates = []
    try:
        for requested in request.items:
            line = line_by_id[requested.invoice_line_item_id]
            original_qty = Decimal(str(line.quantity or 0))
            prior_qty = previously_returned.get(line.id, Decimal("0"))
            quantity = requested.quantity.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            if quantity <= 0 or quantity > original_qty - prior_qty:
                raise HTTPException(status_code=422, detail=f"Return quantity for {line.description} exceeds the unreturned sold quantity.")
            if requested.condition.upper() not in {"SELLABLE", "DAMAGED", "EXPIRED", "OPENED"}:
                raise HTTPException(status_code=422, detail="Unsupported returned-item condition.")
            net_line_total = Decimal(str(line.line_total or 0))
            line_net = (net_line_total / original_qty * quantity) if original_qty > 0 else Decimal("0")
            subtotal_returned += line_net
            restock = bool(requested.restock) and requested.condition.upper() == "SELLABLE"
            product = None
            if restock and line.product_id:
                product = db.query(Product).filter(
                    Product.id == line.product_id,
                    Product.user_id == shop_id,
                    Product.is_active.is_(True),
                ).with_for_update().first()
                if product is not None:
                    product.current_stock = Decimal(str(product.current_stock or 0)) + quantity
                    movement_key = f"return:{shop_id}:{request.idempotency_key}:{line.id}"
                    db.add(StockMovement(
                        product_id=product.id,
                        movement_type=StockMovementType.IN,
                        quantity=quantity,
                        reason="Sales return - sellable goods",
                        reference_id=f"RETURN-INVOICE-{invoice.id}",
                        idempotency_key=movement_key,
                    ))
                    stock_updates.append({"product_id": product.id, "quantity_added": float(quantity)})
                else:
                    restock = False
            lines_out.append({
                "invoice_line_item_id": line.id,
                "product_id": line.product_id,
                "product_name": line.description,
                "quantity": float(quantity),
                "condition": requested.condition.upper(),
                "restocked": restock,
                "credit_amount": float(line_net.quantize(_CENT, rounding=ROUND_HALF_UP)),
            })

        invoice_subtotal = Decimal(str(invoice.subtotal or 0))
        tax_ratio = (Decimal(str(invoice.tax or 0)) / invoice_subtotal) if invoice_subtotal > 0 else Decimal("0")
        tax_credit = (subtotal_returned * tax_ratio).quantize(_CENT, rounding=ROUND_HALF_UP)
        total = (subtotal_returned + tax_credit).quantize(_CENT, rounding=ROUND_HALF_UP)

        record = SalesReturn(
            shop_id=shop_id,
            invoice_id=invoice.id,
            credit_note_number="CN-PENDING-" + hashlib.sha256(request.idempotency_key.encode("utf-8")).hexdigest()[:20],
            status="ISSUED",
            reason=request.reason.strip(),
            total_amount=total,
            refund_status="NOT_REFUNDED",
            lines_json=json.dumps(lines_out, separators=(",", ":")),
            idempotency_key=request.idempotency_key,
        )
        db.add(record)
        db.flush()
        record.credit_note_number = f"CN-{invoice.invoice_number}-{record.id}"
        db.commit()
        db.refresh(record)
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="The return could not be saved; stock changes were rolled back.") from exc

    return {
        "success": True,
        "duplicate": False,
        "return_id": record.id,
        "credit_note_number": record.credit_note_number,
        "invoice_id": invoice.id,
        "total_amount": float(total),
        "tax_credit": float(tax_credit),
        "refund_status": record.refund_status,
        "stock_updates": stock_updates,
        "items": lines_out,
        "message": "Credit note issued. Any cash refund must be confirmed after the customer is actually paid.",
    }


@router.get("/returns")
def list_sales_returns(
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    shop_id = resolve_shop_id(current_user)
    limit = max(1, min(int(limit), 250))
    records = db.query(SalesReturn).filter(
        SalesReturn.shop_id == shop_id,
    ).order_by(SalesReturn.created_at.desc()).limit(limit).all()
    return [{
        "id": item.id,
        "invoice_id": item.invoice_id,
        "credit_note_number": item.credit_note_number,
        "status": item.status,
        "reason": item.reason,
        "total_amount": float(item.total_amount),
        "refund_status": item.refund_status,
        "refund_method": item.refund_method,
        "refund_amount": float(item.refund_amount or 0),
        "refunds": json.loads(item.refunds_json or "[]"),
        "created_at": _iso(item.created_at),
        "items": json.loads(item.lines_json or "[]"),
    } for item in records]


class RefundRecordedRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    amount: Decimal = Field(..., gt=0)
    method: str = Field(..., min_length=2, max_length=40)
    reference: Optional[str] = Field(None, max_length=120)


@router.post("/returns/{return_id}/refund-recorded")
def mark_return_refund_recorded(
    return_id: int,
    request: RefundRecordedRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    shop_id = resolve_shop_id(current_user)
    record = db.query(SalesReturn).filter(
        SalesReturn.id == return_id,
        SalesReturn.shop_id == shop_id,
    ).with_for_update().first()
    if not record:
        raise HTTPException(status_code=404, detail="Credit note not found.")
    try:
        refunds = json.loads(record.refunds_json or "[]")
    except (TypeError, ValueError):
        raise HTTPException(status_code=409, detail="Refund history is invalid and needs manual reconciliation.")
    if not isinstance(refunds, list):
        raise HTTPException(status_code=409, detail="Refund history is invalid and needs manual reconciliation.")
    if any(
        isinstance(entry, dict) and str(entry.get("idempotency_key") or "") == request.idempotency_key
        for entry in refunds
    ):
        return {
            "success": True,
            "duplicate": True,
            "return_id": record.id,
            "refund_status": record.refund_status,
            "refund_amount": float(record.refund_amount or 0),
        }
    amount = _money(request.amount)
    already_refunded = sum(
        (_money(entry.get("amount") or 0) for entry in refunds if isinstance(entry, dict)),
        Decimal("0"),
    )
    new_total = already_refunded + amount
    credit_total = Decimal(str(record.total_amount))
    if new_total > credit_total:
        raise HTTPException(status_code=422, detail="Cumulative refunds cannot exceed the credit note total.")
    refunds.append({
        "idempotency_key": request.idempotency_key,
        "amount": float(amount),
        "method": request.method.strip().upper(),
        "reference": request.reference.strip() if request.reference else None,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    })
    record.refunds_json = json.dumps(refunds, separators=(",", ":"))
    record.refund_amount = new_total
    record.refund_status = "REFUNDED" if new_total >= credit_total else "PARTIAL"
    record.refund_method = request.method.strip().upper()
    record.refund_reference = request.reference.strip() if request.reference else None
    record.refund_recorded_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    return {
        "success": True,
        "duplicate": False,
        "return_id": record.id,
        "refund_status": record.refund_status,
        "refund_amount": float(record.refund_amount),
        "remaining_refund": float(max(Decimal("0"), credit_total - new_total)),
    }


class PurchaseInvoiceConfirmRequest(BaseModel):
    import_id: int = Field(..., gt=0)
    idempotency_key: str = Field(..., min_length=8, max_length=128)
    supplier_name: Optional[str] = Field(None, max_length=100)
    expected_delivery: Optional[date] = None
    reviewed_items: Optional[list[dict[str, Any]]] = Field(None, max_length=200)
    freight_cost: Optional[Decimal] = Field(None, ge=0)
    other_charges: Optional[Decimal] = Field(None, ge=0)


@router.post("/purchase-invoices/preview")
async def preview_purchase_invoice(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Extract supplier invoice fields from a photo; never creates stock or a purchase automatically."""
    shop_id = resolve_shop_id(current_user)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
        raise HTTPException(status_code=415, detail="Upload a JPG, PNG, WEBP or BMP purchase-invoice photo.")
    raw = await file.read(_MAX_IMAGE_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=422, detail="The selected image is empty.")
    if len(raw) > _MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="The invoice image exceeds 10 MB.")
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Purchase-invoice AI scanning is not configured.")
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.thumbnail((2600, 2600))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=88, optimize=True)
            data_url = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Could not read this image. Try a clearer photo.") from exc

    model = (os.getenv("GROQ_INVENTORY_MODEL") or "qwen/qwen3.8-27b").strip()
    prompt = (
        "Read this supplier purchase invoice. Return JSON only with keys supplier_name, invoice_number, "
        "invoice_date, currency, items, freight_cost, other_charges, subtotal, tax, total, notes. "
        "Each items entry must contain product_name, hsn_code, quantity, unit, unit_cost, gst_percent, "
        "discount_amount. Never invent unreadable fields or amounts: use null or empty text and explain "
        "uncertain values in notes. Keep the original invoice currency and preserve all visible decimal places."
    )
    from inventory import _inventory_import_groq_json
    extracted = await _inventory_import_groq_json(
        api_key, model,
        [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}],
        max_tokens=5000,
    )
    items = extracted.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=422, detail="No purchase line items could be read. Please enter them manually.")
    safe_items = []
    warnings = []
    for index, item in enumerate(items[:200]):
        if not isinstance(item, dict):
            continue
        name = str(item.get("product_name") or "").strip()[:100]
        qty_raw = item.get("quantity")
        cost_raw = item.get("unit_cost")
        try:
            if cost_raw is None or str(cost_raw).strip() == "":
                raise HTTPException(status_code=422, detail="Unit cost is missing.")
            qty = _number(qty_raw, f"Item {index + 1} quantity", positive=True)
            unit_cost = _money(cost_raw)
        except HTTPException:
            warnings.append(f"Item {index + 1} needs quantity or unit-cost review.")
            qty, unit_cost = None, None
        safe_items.append({
            "product_name": name,
            "hsn_code": str(item.get("hsn_code") or "")[:16] or None,
            "quantity": float(qty) if qty is not None else None,
            "unit": str(item.get("unit") or "pcs")[:20],
            "unit_cost": float(unit_cost) if unit_cost is not None else None,
            "gst_percent": item.get("gst_percent"),
            "discount_amount": item.get("discount_amount"),
            "needs_review": not name or qty is None or unit_cost is None,
        })
    extracted["items"] = safe_items
    extracted["freight_cost"] = float(_money(extracted.get("freight_cost") or 0))
    extracted["other_charges"] = float(_money(extracted.get("other_charges") or 0))
    raw_notes = extracted.get("notes") or []
    if not isinstance(raw_notes, list):
        raw_notes = [raw_notes]
    extracted["warnings"] = warnings + [str(note)[:200] for note in raw_notes[:8] if note]
    import_row = PurchaseInvoiceImport(
        shop_id=shop_id,
        supplier_name=str(extracted.get("supplier_name") or "")[:100] or None,
        invoice_number=str(extracted.get("invoice_number") or "")[:80] or None,
        status="PREVIEW",
        extracted_json=json.dumps(extracted, ensure_ascii=False, separators=(",", ":"), default=str),
    )
    db.add(import_row)
    db.commit()
    db.refresh(import_row)
    return {"success": True, "import_id": import_row.id, "provider": "Groq", "model": model, "preview": extracted, "requires_owner_confirmation": True}


@router.post("/purchase-invoices/confirm")
def confirm_purchase_invoice(
    request: PurchaseInvoiceConfirmRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Convert a reviewed OCR preview into a draft PO; receiving remains a separate owner action."""
    shop_id = resolve_shop_id(current_user)
    existing = db.query(PurchaseInvoiceImport).filter(
        PurchaseInvoiceImport.shop_id == shop_id,
        PurchaseInvoiceImport.idempotency_key == request.idempotency_key,
    ).first()
    if existing and existing.purchase_order_id:
        return {"success": True, "duplicate": True, "purchase_order_id": existing.purchase_order_id}
    preview = db.query(PurchaseInvoiceImport).filter(
        PurchaseInvoiceImport.id == request.import_id,
        PurchaseInvoiceImport.shop_id == shop_id,
    ).with_for_update().first()
    if not preview:
        raise HTTPException(status_code=404, detail="Purchase invoice preview not found.")
    if preview.status == "CONFIRMED" and preview.purchase_order_id:
        return {"success": True, "duplicate": True, "purchase_order_id": preview.purchase_order_id}
    payload = json.loads(preview.extracted_json or "{}")
    supplier = (request.supplier_name or preview.supplier_name or "").strip()
    if not supplier:
        raise HTTPException(status_code=422, detail="Confirm the supplier name before creating a draft purchase order.")
    # Owner-reviewed values override AI extraction. Only reviewed data creates the draft PO.
    reviewed_rows = request.reviewed_items if request.reviewed_items is not None else payload.get("items") or []
    items = []
    base_total = Decimal("0")
    for index, row in enumerate(reviewed_rows):
        if not isinstance(row, dict) or not str(row.get("product_name") or "").strip():
            raise HTTPException(status_code=422, detail=f"Resolve product name for item {index + 1} before confirming this invoice.")
        quantity = _number(row.get("quantity"), f"Item {index + 1} quantity", positive=True).quantize(Decimal("0.001"))
        unit_cost = _money(row.get("unit_cost"))
        product = db.query(Product).filter(
            Product.user_id == shop_id,
            Product.is_active.is_(True),
            Product.product_name.ilike(str(row["product_name"]).strip()),
        ).order_by(Product.id).limit(2).all()
        product_id = product[0].id if len(product) == 1 else None
        items.append({
            "product_id": product_id,
            "product_name": str(row["product_name"])[:100],
            "quantity": float(quantity),
            "unit_cost": float(unit_cost),
            "discount_amount": float(_money(row.get("discount_amount") or 0)),
            "received_quantity": 0.0,
            "hsn_code": str(row.get("hsn_code") or "")[:16] or None,
            "unit": str(row.get("unit") or "pcs")[:20],
        })
        line_discount = _money(row.get("discount_amount") or 0)
        if line_discount > quantity * unit_cost:
            raise HTTPException(status_code=422, detail=f"Discount for item {index + 1} cannot exceed its line purchase amount.")
        base_total += max(Decimal("0"), quantity * unit_cost - line_discount)
    freight = _money(request.freight_cost if request.freight_cost is not None else payload.get("freight_cost") or 0)
    other = _money(request.other_charges if request.other_charges is not None else payload.get("other_charges") or 0)
    order = PurchaseOrder(
        shop_id=shop_id,
        supplier_name=supplier,
        status="DRAFT",
        total_cost=base_total.quantize(_CENT),
        items_json=json.dumps(items, separators=(",", ":"), ensure_ascii=False),
        idempotency_key=request.idempotency_key,
        expected_delivery=request.expected_delivery,
    )
    try:
        db.add(order)
        db.flush()
        preview.status = "CONFIRMED"
        preview.purchase_order_id = order.id
        preview.idempotency_key = request.idempotency_key
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="Could not create the draft purchase order.") from exc
    return {
        "success": True,
        "duplicate": False,
        "purchase_order_id": order.id,
        "status": "DRAFT",
        "supplier_name": supplier,
        "freight_cost_for_receipt": float(freight),
        "other_costs_for_receipt": float(other),
        "message": "Draft PO created. Confirm receipt quantities and landed costs separately before stock is updated.",
    }


@router.post("/products/photo-identify")
async def identify_product_from_photo(
    file: UploadFile = File(...),
    current_user: dict = Depends(owner_only),
):
    """Return candidate product identities only; never creates or prices stock."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".bmp"}:
        raise HTTPException(status_code=415, detail="Upload a JPG, PNG, WEBP or BMP product photo.")
    raw = await file.read(_MAX_IMAGE_BYTES + 1)
    if not raw or len(raw) > _MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="The product photo must be non-empty and no larger than 10 MB.")
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Product photo recognition is not configured.")
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.thumbnail((1800, 1800))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=86)
            data_url = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Could not read this product photo.") from exc
    model = (os.getenv("GROQ_INVENTORY_MODEL") or "qwen/qwen3.8-27b").strip()
    prompt = (
        "Identify visible retail product candidates from this photo. Return JSON only with keys candidates "
        "(array of {name, brand, pack_size, barcode, hsn_code, confidence, visible_evidence}) and notes. "
        "Do not guess hidden product details, prices, barcodes or HSN codes. Use null when unreadable. "
        "Set confidence as a number from 0 to 1 and return at most 5 candidates."
    )
    extracted = await _inventory_import_groq_json(
        api_key, model,
        [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}],
        max_tokens=1800,
    )
    candidates = extracted.get("candidates") if isinstance(extracted.get("candidates"), list) else []
    cleaned = []
    for item in candidates[:5]:
        if not isinstance(item, dict):
            continue
        try:
            confidence = float(item.get("confidence") or 0)
        except (ValueError, TypeError):
            confidence = 0
        cleaned.append({
            "name": str(item.get("name") or "")[:100],
            "brand": str(item.get("brand") or "")[:80] or None,
            "pack_size": str(item.get("pack_size") or "")[:40] or None,
            "barcode": str(item.get("barcode") or "")[:50] or None,
            "hsn_code": str(item.get("hsn_code") or "")[:16] or None,
            "confidence": max(0.0, min(1.0, confidence)),
            "visible_evidence": str(item.get("visible_evidence") or "")[:180],
        })
    return {"success": True, "candidates": cleaned, "notes": [str(n)[:180] for n in (extracted.get("notes") or [])[:5]], "requires_owner_confirmation": True}


class WorkerRoleUpdate(BaseModel):
    role_code: str = Field(..., pattern=r"^(OWNER_ASSISTANT|MANAGER|CASHIER|STOCK_MANAGER|ACCOUNTANT|CUSTOM)$")
    permissions: list[str] = Field(default_factory=list, max_length=40)


_ROLE_TEMPLATES = {
    "MANAGER": ["sales.read", "sales.create", "sales.return", "inventory.read", "inventory.adjust", "purchases.read", "purchases.receive", "reports.read", "workers.read"],
    "CASHIER": ["sales.read", "sales.create", "customers.read", "khata.read"],
    "STOCK_MANAGER": ["inventory.read", "inventory.adjust", "purchases.read", "purchases.receive"],
    "ACCOUNTANT": ["sales.read", "purchases.read", "expenses.read", "reports.read", "gst.read", "khata.read"],
    "OWNER_ASSISTANT": ["sales.read", "sales.create", "inventory.read", "purchases.read", "reports.read"],
}


@router.put("/workers/{worker_id}/permissions")
def set_worker_permissions(
    worker_id: int,
    request: WorkerRoleUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Save a shop-scoped role preset for a roster worker; does not create a login account."""
    shop_id = resolve_shop_id(current_user)
    worker = db.query(Worker).filter(
        Worker.id == worker_id,
        Worker.shopkeeper_id == shop_id,
    ).first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found.")
    allowed = set(_ROLE_TEMPLATES.get(request.role_code, []))
    permissions = sorted(set(request.permissions)) if request.role_code == "CUSTOM" else sorted(allowed)
    if request.role_code == "CUSTOM" and (not permissions or len(permissions) > 40):
        raise HTTPException(status_code=422, detail="A custom role needs at least one permission.")
    policy = db.query(WorkerRolePolicy).filter(
        WorkerRolePolicy.shop_id == shop_id,
        WorkerRolePolicy.worker_id == worker_id,
    ).with_for_update().first()
    if policy is None:
        policy = WorkerRolePolicy(shop_id=shop_id, worker_id=worker_id)
        db.add(policy)
    policy.role_code = request.role_code
    policy.permissions_json = json.dumps(permissions)
    db.commit()
    return {"success": True, "worker_id": worker_id, "role_code": policy.role_code, "permissions": permissions, "note": "This is a saved permissions profile for the staff roster. It does not provision individual staff login credentials."}


@router.get("/workers/role-templates")
def worker_role_templates(current_user: dict = Depends(owner_only)):
    return {"templates": _ROLE_TEMPLATES, "note": "Role templates are permissions presets; individual worker authentication must be provisioned before using them as an access-control boundary."}


class ZakatEstimateRequest(BaseModel):
    eligible_inventory_value: Decimal = Field(..., ge=0)
    cash_and_bank: Decimal = Field(Decimal("0"), ge=0)
    receivables_expected: Decimal = Field(Decimal("0"), ge=0)
    short_term_liabilities: Decimal = Field(Decimal("0"), ge=0)
    nisab_threshold: Decimal = Field(..., gt=0)
    rate_percent: Decimal = Field(Decimal("2.5"), gt=0, le=100)


@router.post("/zakat/estimate")
def estimate_zakat(request: ZakatEstimateRequest, current_user: dict = Depends(owner_only)):
    """Informational estimate; the owner selects the valuation basis and Nisab threshold."""
    eligible = _money(request.eligible_inventory_value) + _money(request.cash_and_bank) + _money(request.receivables_expected)
    liabilities = _money(request.short_term_liabilities)
    net_assets = max(Decimal("0"), eligible - liabilities)
    threshold = _money(request.nisab_threshold)
    due = (net_assets * request.rate_percent / Decimal("100")).quantize(_CENT, rounding=ROUND_HALF_UP) if net_assets >= threshold else Decimal("0")
    return {
        "net_eligible_assets": float(net_assets),
        "nisab_threshold": float(threshold),
        "nisab_reached": net_assets >= threshold,
        "rate_percent": float(request.rate_percent),
        "estimated_zakat": float(due),
        "currency": "INR",
        "disclaimer": "Informational estimate only. Confirm eligible assets, liabilities, Nisab, lunar-year timing and applicable guidance with a qualified adviser.",
    }
