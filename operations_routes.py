import logging
import hashlib
from datetime import datetime
from datetime_utils import utc_now_naive
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import text
from typing import Optional, Dict, Any, List
import uuid as uuid_lib

from db import get_db
from models import User, ShopProfile
from security import get_current_user, owner_only

router = APIRouter()
logger = logging.getLogger(__name__)

# ============================================
# OPERATION MODELS
# ============================================

class OperationRequest(BaseModel):
    operation_id: str  # UUID with prefix (e.g., "create_sale_abc123")
    operation_type: str  # e.g., "create_sale", "update_stock"
    payload: Dict[str, Any]
    entity_id: Optional[str] = None  # UUID of affected entity
    device_id: str
    user_id: int
    timestamp: str  # ISO 8601 format

class OperationResponse(BaseModel):
    operation_id: str
    status: str  # "success", "duplicate", "error"
    message: str
    data: Optional[Dict[str, Any]] = None

class BatchOperationRequest(BaseModel):
    operations: List[OperationRequest]

class BatchOperationResponse(BaseModel):
    results: List[OperationResponse]
    summary: Dict[str, int]

# ============================================
# IDEMPOTENT OPERATION PROCESSING
# ============================================

@router.post("/operations", response_model=OperationResponse)
async def process_operation(
    operation: OperationRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Retired safely until its handlers are implemented against the real models."""
    raise HTTPException(
        status_code=501,
        detail="Generic operation writes are temporarily disabled; use the versioned sync endpoints.",
    )

@router.post("/operations/batch", response_model=BatchOperationResponse)
async def process_batch_operations(
    batch: BatchOperationRequest,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Retired safely until its handlers are implemented against the real models."""
    raise HTTPException(
        status_code=501,
        detail="Generic operation writes are temporarily disabled; use the versioned sync endpoints.",
    )

@router.get("/operations/{operation_id}", response_model=OperationResponse)
async def get_operation_status(
    operation_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Return only operation metadata belonging to the authenticated shop."""
    user_id = int(current_user["user_id"])
    operation_data = _get_operation_record(db, operation_id, user_id)
    if not operation_data:
        return OperationResponse(
            operation_id=operation_id,
            status="not_found",
            message="Operation not found in processed records",
            data=None,
        )
    return OperationResponse(
        operation_id=operation_id,
        status="processed",
        message="Operation has been processed",
        data={"processed_at": operation_data.get("processed_at")},
    )


# ============================================
# RETIRED OPERATION HANDLERS (not exposed by the API)
# ============================================

async def _process_operation_by_type(
    db: Session, 
    operation: OperationRequest, 
    current_user: User
) -> Dict[str, Any]:
    """
    Route operation to appropriate handler based on type.
    """
    operation_type = operation.operation_type
    
    if operation_type == "create_sale":
        return await _handle_create_sale(db, operation, current_user)
    elif operation_type == "update_sale":
        return await _handle_update_sale(db, operation, current_user)
    elif operation_type == "delete_sale":
        return await _handle_delete_sale(db, operation, current_user)
    elif operation_type == "create_customer":
        return await _handle_create_customer(db, operation, current_user)
    elif operation_type == "update_customer":
        return await _handle_update_customer(db, operation, current_user)
    elif operation_type == "delete_customer":
        return await _handle_delete_customer(db, operation, current_user)
    elif operation_type == "update_stock":
        return await _handle_update_stock(db, operation, current_user)
    elif operation_type == "create_invoice":
        return await _handle_create_invoice(db, operation, current_user)
    elif operation_type == "update_invoice":
        return await _handle_update_invoice(db, operation, current_user)
    elif operation_type == "delete_invoice":
        return await _handle_delete_invoice(db, operation, current_user)
    elif operation_type == "create_expense":
        return await _handle_create_expense(db, operation, current_user)
    elif operation_type == "update_expense":
        return await _handle_update_expense(db, operation, current_user)
    elif operation_type == "delete_expense":
        return await _handle_delete_expense(db, operation, current_user)
    elif operation_type == "create_supplier":
        return await _handle_create_supplier(db, operation, current_user)
    elif operation_type == "update_supplier":
        return await _handle_update_supplier(db, operation, current_user)
    elif operation_type == "delete_supplier":
        return await _handle_delete_supplier(db, operation, current_user)
    elif operation_type == "return_product":
        return await _handle_return_product(db, operation, current_user)
    elif operation_type == "edit_invoice":
        return await _handle_edit_invoice(db, operation, current_user)
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown operation type: {operation_type}"
        )

# ============================================
# SPECIFIC OPERATION HANDLERS
# ============================================

async def _handle_create_sale(
    db: Session, 
    operation: OperationRequest, 
    current_user: User
) -> Dict[str, Any]:
    """Handle sale creation with proper error handling and transaction safety."""
    from models import Sale
    
    try:
        # Check if sale with this UUID already exists
        sale_uuid = operation.payload.get('uuid')
        if sale_uuid and db.query(Sale).filter(Sale.uuid == sale_uuid).first():
            logger.info(f"Sale with UUID {sale_uuid} already exists")
            return {"uuid": sale_uuid, "status": "already_exists"}
        
        # Create sale record
        sale = Sale(
            uuid=sale_uuid or str(uuid_lib.uuid4()),
            user_id=current_user.id,
            shop_id=current_user.id,  # Assuming shop_id = user_id for owners
            invoice_number=operation.payload.get('invoice_number'),
            total_amount=operation.payload.get('total_amount', 0),
            payment_method=operation.payload.get('payment_method'),
            customer_id=operation.payload.get('customer_id'),
            items=operation.payload.get('items', []),
            created_at=utc_now_naive(),
            updated_at=utc_now_naive(),
            version=operation.payload.get('version', 1),
            device_id=operation.device_id,
            sync_status='synced'
        )
        
        db.add(sale)
        db.commit()
        db.refresh(sale)
        
        logger.info(f"Sale created successfully: {sale.uuid}")
        return {"uuid": sale.uuid, "invoice_number": sale.invoice_number}
        
    except Exception as e:
        db.rollback()
        logger.exception(f"Failed to create sale: {e}")
        logging.getLogger(__name__).exception('Sale creation failed')
        raise HTTPException(status_code=500, detail="Sale creation failed. Please try again.")

async def _handle_update_sale(
    db: Session, 
    operation: OperationRequest, 
    current_user: User
) -> Dict[str, Any]:
    """Handle sale update with version checking."""
    from models import Sale
    
    sale_uuid = operation.entity_id or operation.payload.get('uuid')
    if not sale_uuid:
        raise HTTPException(status_code=400, detail="Sale UUID required")
    
    sale = db.query(Sale).filter(Sale.uuid == sale_uuid).first()
    if not sale:
        raise HTTPException(status_code=404, detail="Sale not found")
    
    # Version check for conflict detection
    incoming_version = operation.payload.get('version', 1)
    if sale.version > incoming_version:
        logger.warning(f"Version conflict for sale {sale_uuid}: local={sale.version}, incoming={incoming_version}")
        # Could implement conflict resolution here
    
    # Update sale fields
    for key, value in operation.payload.items():
        if key not in ['uuid', 'version', 'created_at', 'metadata']:
            setattr(sale, key, value)
    
    sale.updated_at = utc_now_naive()
    sale.version = incoming_version + 1
    sale.sync_status = 'synced'
    
    try:
        db.commit()
        db.refresh(sale)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Sale update failed')
        raise HTTPException(status_code=500, detail="Sale update failed. Please try again.")
    
    return {"uuid": sale.uuid, "version": sale.version}

async def _handle_delete_sale(
    db: Session, 
    operation: OperationRequest, 
    current_user: User
) -> Dict[str, Any]:
    """Handle soft delete of sale."""
    from models import Sale
    
    sale_uuid = operation.entity_id or operation.payload.get('uuid')
    if not sale_uuid:
        raise HTTPException(status_code=400, detail="Sale UUID required")
    
    sale = db.query(Sale).filter(Sale.uuid == sale_uuid).first()
    if not sale:
        raise HTTPException(status_code=404, detail="Sale not found")
    
    # Soft delete
    sale.deleted = True
    sale.deleted_at = utc_now_naive()
    sale.sync_status = 'synced'
    
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Sale deletion failed')
        raise HTTPException(status_code=500, detail="Sale deletion failed. Please try again.")
    
    return {"uuid": sale.uuid, "deleted": True}

async def _handle_update_stock(
    db: Session, 
    operation: OperationRequest, 
    current_user: User
) -> Dict[str, Any]:
    """Handle stock update with inventory management."""
    from models import Product
    
    product_uuid = operation.entity_id or operation.payload.get('uuid')
    if not product_uuid:
        raise HTTPException(status_code=400, detail="Product UUID required")
    
    # Use row-level lock to prevent concurrent stock updates
    product = db.query(Product).filter(Product.uuid == product_uuid).with_for_update().first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Update stock
    old_quantity = product.stock_quantity
    new_quantity = operation.payload.get('quantity', old_quantity)
    
    product.stock_quantity = new_quantity
    product.updated_at = utc_now_naive()
    product.sync_status = 'synced'
    
    try:
        db.commit()
        db.refresh(product)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Stock update failed')
        raise HTTPException(status_code=500, detail="Stock update failed. Please try again.")
    
    logger.info(f"Stock updated: {product_uuid} from {old_quantity} to {new_quantity}")
    
    return {
        "uuid": product.uuid,
        "old_quantity": old_quantity,
        "new_quantity": new_quantity
    }

async def _handle_create_customer(
    db: Session, 
    operation: OperationRequest, 
    current_user: User
) -> Dict[str, Any]:
    """Handle customer creation."""
    from models import Customer
    
    customer_uuid = operation.payload.get('uuid') or str(uuid_lib.uuid4())
    
    # Check for duplicates
    if db.query(Customer).filter(Customer.uuid == customer_uuid).first():
        return {"uuid": customer_uuid, "status": "already_exists"}
    
    customer = Customer(
        uuid=customer_uuid,
        user_id=current_user.id,
        name=operation.payload.get('name'),
        phone=operation.payload.get('phone'),
        email=operation.payload.get('email'),
        address=operation.payload.get('address'),
        created_at=utc_now_naive(),
        updated_at=utc_now_naive(),
        version=1,
        device_id=operation.device_id,
        sync_status='synced'
    )
    
    db.add(customer)
    try:
        db.commit()
        db.refresh(customer)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Customer creation failed')
        raise HTTPException(status_code=500, detail="Customer creation failed. Please try again.")
    
    return {"uuid": customer.uuid, "name": customer.name}

# Placeholder handlers for other operation types
async def _handle_update_customer(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    # Implementation similar to update_sale
    return {"status": "not_implemented"}

async def _handle_delete_customer(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    # Implementation similar to delete_sale
    return {"status": "not_implemented"}

async def _handle_create_invoice(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_update_invoice(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_delete_invoice(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_create_expense(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_update_expense(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_delete_expense(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_create_supplier(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_update_supplier(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_delete_supplier(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_return_product(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

async def _handle_edit_invoice(db: Session, operation: OperationRequest, current_user: User) -> Dict[str, Any]:
    return {"status": "not_implemented"}

# ============================================
# OPERATION RECORD MANAGEMENT
# ============================================

def _operation_storage_key(user_id: int, operation_id: str) -> str:
    """Hash tenant ID + client operation ID to make the storage key tenant-local."""
    return hashlib.sha256(f"{int(user_id)}:{operation_id}".encode("utf-8")).hexdigest()


def _is_operation_processed(db: Session, operation_id: str, user_id: int) -> bool:
    try:
        result = db.execute(
            text("SELECT 1 FROM processed_operations WHERE operation_id = :op_id AND user_id = :user_id"),
            {"op_id": _operation_storage_key(user_id, operation_id), "user_id": user_id},
        ).fetchone()
        return result is not None
    except Exception:
        logger.exception("Could not read tenant-scoped operation idempotency record")
        raise HTTPException(status_code=503, detail="Operation status is temporarily unavailable.")


def _record_operation(db: Session, operation: OperationRequest, user_id: int):
    try:
        db.execute(
            text("""
                INSERT INTO processed_operations
                (operation_id, operation_type, user_id, device_id, processed_at)
                VALUES (:op_id, :op_type, :user_id, :device_id, :processed_at)
                ON CONFLICT (operation_id) DO NOTHING
            """),
            {
                "op_id": _operation_storage_key(user_id, operation.operation_id),
                "op_type": operation.operation_type,
                "user_id": user_id,
                "device_id": operation.device_id,
                "processed_at": utc_now_naive(),
            },
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Could not persist tenant-scoped operation idempotency record")
        raise HTTPException(status_code=503, detail="Operation could not be recorded safely.")


def _get_operation_record(db: Session, operation_id: str, user_id: int) -> Optional[Dict[str, Any]]:
    try:
        result = db.execute(
            text("""
                SELECT user_id, device_id, processed_at
                FROM processed_operations
                WHERE operation_id = :op_id AND user_id = :user_id
            """),
            {"op_id": _operation_storage_key(user_id, operation_id), "user_id": user_id},
        ).fetchone()
        if result:
            return {
                "user_id": result[0],
                "device_id": result[1],
                "processed_at": result[2].isoformat() if result[2] else None,
            }
        return None
    except Exception:
        logger.exception("Could not read tenant-scoped operation status")
        raise HTTPException(status_code=503, detail="Operation status is temporarily unavailable.")


def _is_valid_operation_id(operation_id: str) -> bool:
    """Validate operation ID format (UUID with optional prefix)."""
    try:
        # Extract base UUID if there's a prefix
        if '_' in operation_id:
            base_uuid = operation_id.split('_')[-1]
        else:
            base_uuid = operation_id
        
        # Validate UUID format
        uuid_lib.UUID(base_uuid)
        return True
    except ValueError:
        return False