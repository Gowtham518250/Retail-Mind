"""
Batch Operations System
Bulk import, export, and update functionality with progress tracking

Hardening notes
---------------
* Every operation is owned by a user: status/download endpoints require auth and
  filter by ``BatchOperation.user_id`` (RM-01).
* Uploads are size- and row-limited before any parsing (RM-08).
* Background tasks open their own DB session instead of reusing the request
  session, which FastAPI closes when the response is sent.
* Exports are stored on the operation row (``operation_metadata``) and served
  from ``GET /api/batch/download/{id}`` (RM-07).
"""

import csv
import io
import json
import logging
import os
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import List

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from db import SessionLocal, get_db
from models import BatchOperation
from security import get_current_user

logger = logging.getLogger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


MAX_IMPORT_BYTES = _int_env("BATCH_IMPORT_MAX_BYTES", 5 * 1024 * 1024)
MAX_IMPORT_ROWS = _int_env("BATCH_IMPORT_MAX_ROWS", 10_000)
MAX_EXPORT_ROWS = _int_env("BATCH_EXPORT_MAX_ROWS", 20_000)
_COMMIT_EVERY = 200


# ====================== REQUEST/RESPONSE MODELS ======================

class BulkProductImportRequest(BaseModel):
    """Bulk product import request"""
    products: List[dict]
    overwrite: bool = False


class BulkProductExportResponse(BaseModel):
    """Bulk product export response"""
    operation_id: int
    status: str
    total_records: int
    download_url: str


class BatchOperationStatus(BaseModel):
    """Batch operation status response"""
    operation_id: int
    status: str
    progress_percent: int
    processed: int
    total: int
    errors: List[str] = []


# ====================== HELPERS ======================

def _csv_safe(value):
    """Neutralise spreadsheet formula injection, including leading whitespace."""
    if isinstance(value, str):
        probe = value.lstrip(" \t\r\n")
        if probe[:1] in ("=", "+", "-", "@"):
            return "'" + value
    return value


def _to_decimal(raw, default="0") -> Decimal:
    text = str(raw if raw not in (None, "") else default).strip()
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError(f"Invalid number: {text!r}")
    if not value.is_finite():
        raise ValueError(f"Invalid number: {text!r}")
    return value


async def _read_csv_rows(file: UploadFile) -> List[dict]:
    """Read an upload with hard size and row caps, returning parsed rows."""
    content = await file.read(MAX_IMPORT_BYTES + 1)
    if len(content) > MAX_IMPORT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File too large. Maximum size is {MAX_IMPORT_BYTES // (1024 * 1024)} MB.",
        )
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="File must be UTF-8 encoded CSV.")

    rows: List[dict] = []
    for row in csv.DictReader(io.StringIO(text)):
        if not any(str(value or "").strip() for value in row.values()):
            continue
        rows.append(row)
        if len(rows) > MAX_IMPORT_ROWS:
            raise HTTPException(
                status_code=413,
                detail=f"Too many rows. Maximum is {MAX_IMPORT_ROWS} rows per import.",
            )
    return rows


def _get_owned_operation(db: Session, operation_id: int, user_id: int) -> BatchOperation:
    batch_op = db.query(BatchOperation).filter(
        BatchOperation.id == operation_id,
        BatchOperation.user_id == user_id,
    ).first()
    # 404 (not 403) so operation IDs of other users are not confirmable.
    if not batch_op:
        raise HTTPException(status_code=404, detail="Operation not found")
    return batch_op


# ====================== BATCH OPERATIONS ROUTER ======================
router = APIRouter(prefix="/api/batch", tags=["Batch Operations"])


@router.post("/products/import")
async def bulk_import_products(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    overwrite: bool = False,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user),
):
    """
    Bulk import products from CSV file

    CSV Format:
        product_name, sku, description, current_stock, unit_price, category
    """
    rows = await _read_csv_rows(file)
    try:
        batch_op = BatchOperation(
            user_id=user_id,
            operation_type="IMPORT",
            entity_type="PRODUCT",
            status="PROCESSING",
            total_records=len(rows),
        )
        db.add(batch_op)
        db.commit()
        db.refresh(batch_op)
        operation_id = batch_op.id
    except Exception as e:
        db.rollback()
        logger.error(f"Import failed: {e}")
        raise HTTPException(status_code=400, detail="Import could not be started.")

    background_tasks.add_task(_process_product_import, operation_id, user_id, rows, overwrite)

    return {
        "operation_id": operation_id,
        "status": "PROCESSING",
        "total_records": len(rows),
        "message": "Import started, check status with /api/batch/status/{operation_id}",
    }


@router.post("/products/export")
async def bulk_export_products(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user),
):
    """Export all products to CSV"""
    try:
        from models import Product

        batch_op = BatchOperation(
            user_id=user_id,
            operation_type="EXPORT",
            entity_type="PRODUCT",
            status="PROCESSING",
        )
        db.add(batch_op)
        db.flush()

        total = db.query(Product).filter(Product.user_id == user_id).count()
        batch_op.total_records = min(total, MAX_EXPORT_ROWS)
        db.commit()
        db.refresh(batch_op)
        operation_id = batch_op.id
    except Exception as e:
        db.rollback()
        logger.error(f"Export failed: {e}")
        raise HTTPException(status_code=400, detail="Export could not be started.")

    background_tasks.add_task(_process_product_export, operation_id, user_id)

    return {
        "operation_id": operation_id,
        "status": "PROCESSING",
        "total_records": min(total, MAX_EXPORT_ROWS),
        "download_url": f"/api/batch/download/{operation_id}",
        "message": "Export started, check status with /api/batch/status/{operation_id}",
    }


@router.post("/customers/import")
async def bulk_import_customers(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user),
):
    """
    Bulk import customers from CSV file

    CSV Format:
        customer_name, email, phone, address, city
    """
    rows = await _read_csv_rows(file)
    try:
        batch_op = BatchOperation(
            user_id=user_id,
            operation_type="IMPORT",
            entity_type="CUSTOMER",
            status="PROCESSING",
            total_records=len(rows),
        )
        db.add(batch_op)
        db.commit()
        db.refresh(batch_op)
        operation_id = batch_op.id
    except Exception as e:
        db.rollback()
        logger.error(f"Customer import failed: {e}")
        raise HTTPException(status_code=400, detail="Import could not be started.")

    background_tasks.add_task(_process_customer_import, operation_id, user_id, rows)

    return {
        "operation_id": operation_id,
        "status": "PROCESSING",
        "total_records": len(rows),
    }


@router.get("/status/{operation_id}")
async def get_batch_status(
    operation_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user),
):
    """Get status of a batch operation owned by the caller"""
    batch_op = _get_owned_operation(db, operation_id, user_id)
    return batch_op.to_dict()


@router.get("/download/{operation_id}")
async def download_batch_export(
    operation_id: int,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user),
):
    """Download the CSV produced by a completed export operation"""
    batch_op = _get_owned_operation(db, operation_id, user_id)
    if batch_op.operation_type != "EXPORT":
        raise HTTPException(status_code=400, detail="Operation is not an export.")
    if batch_op.status != "COMPLETED":
        raise HTTPException(status_code=409, detail=f"Export is {batch_op.status}.")
    try:
        meta = json.loads(batch_op.operation_metadata or "{}")
    except ValueError:
        meta = {}
    csv_text = meta.get("csv")
    if csv_text is None:
        raise HTTPException(status_code=404, detail="Export file is not available.")
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="products_export_{operation_id}.csv"'},
    )


@router.get("/history")
async def get_batch_history(
    limit: int = 50,
    db: Session = Depends(get_db),
    user_id: int = Depends(get_current_user),
):
    """Get batch operation history for user"""
    limit = max(1, min(int(limit), 200))
    operations = db.query(BatchOperation).filter(
        BatchOperation.user_id == user_id
    ).order_by(
        BatchOperation.started_at.desc()
    ).limit(limit).all()

    return [op.to_dict() for op in operations]


# ====================== BACKGROUND PROCESSORS ======================
# Each processor owns its session; the request-scoped session is already
# closed by the time a BackgroundTask runs.

def _process_product_import(operation_id: int, user_id: int, rows: List[dict], overwrite: bool):
    """Process product import in background"""
    from models import Product, StockMovement

    db = SessionLocal()
    batch_op = None
    try:
        batch_op = db.query(BatchOperation).filter(BatchOperation.id == operation_id).first()
        if batch_op is None:
            return

        failed_items = []
        seen_skus = set()
        processed = 0
        failed = 0

        for idx, row in enumerate(rows):
            try:
                with db.begin_nested():
                    name = (row.get("product_name") or "").strip()
                    if not name:
                        continue
                    sku = (row.get("sku") or "").strip()
                    if not sku:
                        raise ValueError("sku is required")
                    if sku in seen_skus:
                        raise ValueError(f"Duplicate sku {sku} in file")
                    seen_skus.add(sku)

                    stock = _to_decimal(row.get("current_stock"), "0")
                    price = _to_decimal(row.get("unit_price"), "0")
                    if stock < 0 or price < 0:
                        raise ValueError("current_stock and unit_price must not be negative")

                    existing = db.query(Product).filter(
                        Product.sku == sku,
                        Product.user_id == user_id,
                        Product.is_active == True,  # noqa: E712
                    ).with_for_update().first()

                    if existing and not overwrite:
                        raise ValueError(f"Product {sku} already exists")

                    if existing:
                        old_stock = Decimal(str(existing.current_stock or 0))
                        existing.product_name = name
                        existing.description = row.get("description")
                        existing.current_stock = stock
                        existing.unit_price = price
                        existing.category = row.get("category")
                        if stock != old_stock:
                            db.add(StockMovement(
                                product_id=existing.id,
                                movement_type="ADJUSTMENT",
                                quantity=abs(stock - old_stock),
                                reason="Bulk CSV import (overwrite)",
                                reference_id=f"BATCH_{operation_id}",
                            ))
                    else:
                        db.add(Product(
                            user_id=user_id,
                            product_name=name,
                            sku=sku,
                            description=row.get("description"),
                            current_stock=stock,
                            unit_price=price,
                            category=row.get("category"),
                        ))
                    db.flush()
                processed += 1
            except Exception as e:
                failed_items.append({"row": idx + 2, "error": "Unable to process this row. Check the supplied values."})  # +2: header + 1-based
                failed += 1

            if (idx + 1) % _COMMIT_EVERY == 0:
                batch_op.processed_records = processed
                batch_op.failed_records = failed
                db.commit()

        batch_op.processed_records = processed
        batch_op.failed_records = failed
        batch_op.status = "COMPLETED"
        batch_op.completed_at = datetime.now()
        batch_op.errors = json.dumps(failed_items[:10])
        db.commit()

    except Exception as e:
        db.rollback()
        logger.error(f"Product import failed: {e}")
        _mark_failed(db, operation_id, e)
    finally:
        db.close()


def _process_product_export(operation_id: int, user_id: int):
    """Process product export in background and store the CSV on the operation"""
    from models import Product

    db = SessionLocal()
    try:
        batch_op = db.query(BatchOperation).filter(BatchOperation.id == operation_id).first()
        if batch_op is None:
            return

        products = db.query(Product).filter(
            Product.user_id == user_id
        ).order_by(Product.id).limit(MAX_EXPORT_ROWS + 1).all()
        truncated = len(products) > MAX_EXPORT_ROWS
        products = products[:MAX_EXPORT_ROWS]

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "product_name", "sku", "description", "current_stock",
            "min_stock", "unit_price", "category",
        ])

        count = 0
        for product in products:
            writer.writerow([
                _csv_safe(product.product_name),
                _csv_safe(product.sku),
                _csv_safe(product.description or ""),
                product.current_stock,
                product.min_stock,
                float(product.unit_price or 0),
                _csv_safe(product.category or ""),
            ])
            count += 1

        csv_text = output.getvalue()
        batch_op.processed_records = count
        batch_op.status = "COMPLETED"
        batch_op.completed_at = datetime.now()
        # The model column is ``operation_metadata`` (Text) - store JSON.
        batch_op.operation_metadata = json.dumps({
            "file_size": len(csv_text.encode("utf-8")),
            "export_timestamp": datetime.now().isoformat(),
            "truncated": truncated,
            "csv": csv_text,
        })
        db.commit()

    except Exception as e:
        db.rollback()
        logger.error(f"Product export failed: {e}")
        _mark_failed(db, operation_id, e)
    finally:
        db.close()


def _process_customer_import(operation_id: int, user_id: int, rows: List[dict]):
    """Process customer import in background"""
    from models import Customer

    db = SessionLocal()
    try:
        batch_op = db.query(BatchOperation).filter(BatchOperation.id == operation_id).first()
        if batch_op is None:
            return

        failed_items = []
        seen_phones = set()
        processed = 0
        failed = 0

        for idx, row in enumerate(rows):
            try:
                with db.begin_nested():
                    name = (row.get("customer_name") or "").strip()
                    phone = (row.get("phone") or "").strip()
                    if not name or not phone:
                        raise ValueError("customer_name and phone are required")
                    if phone in seen_phones:
                        raise ValueError(f"Duplicate phone {phone} in file")
                    seen_phones.add(phone)

                    exists = db.query(Customer.id).filter(
                        Customer.user_id == user_id, Customer.phone == phone
                    ).first()
                    if exists:
                        raise ValueError(f"Customer with phone {phone} already exists")

                    db.add(Customer(
                        user_id=user_id,
                        customer_name=name,
                        email=row.get("email"),
                        phone=phone,
                        address=row.get("address"),
                        city=row.get("city"),
                    ))
                    db.flush()
                processed += 1
            except Exception as e:
                failed_items.append({"row": idx + 2, "error": "Unable to process this row. Check the supplied values."})
                failed += 1

            if (idx + 1) % _COMMIT_EVERY == 0:
                batch_op.processed_records = processed
                batch_op.failed_records = failed
                db.commit()

        batch_op.processed_records = processed
        batch_op.failed_records = failed
        batch_op.status = "COMPLETED"
        batch_op.completed_at = datetime.now()
        batch_op.errors = json.dumps(failed_items[:10])
        db.commit()

    except Exception as e:
        db.rollback()
        logger.error(f"Customer import failed: {e}")
        _mark_failed(db, operation_id, e)
    finally:
        db.close()


def _mark_failed(db: Session, operation_id: int, error: Exception) -> None:
    """Record a failure on a fresh transaction (the failed one was rolled back)."""
    try:
        batch_op = db.query(BatchOperation).filter(BatchOperation.id == operation_id).first()
        if batch_op is not None:
            batch_op.status = "FAILED"
            batch_op.completed_at = datetime.now()
            batch_op.errors = json.dumps([{"error": "Operation failed. See server logs."}])
            db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not mark batch operation %s as FAILED", operation_id)
