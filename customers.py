"""
Customer Management Router
Customer CRUD, contact preferences, credit profiles
"""


import logging
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, EmailStr, model_validator, validator
from datetime import datetime
from typing import List, Optional
import re
from db import sessionLocal, get_db
from security import get_current_user as check_current_user
from models import Customer

router = APIRouter(prefix="/api/customers", tags=["customers"])


def _normalize_indian_mobile(value):
    """Accept common Indian mobile formats and store one canonical 10-digit value."""
    if value is None:
        return None
    digits = re.sub(r"\D", "", str(value))
    if len(digits) == 14 and digits.startswith("0091"):
        digits = digits[4:]
    elif len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits

# ==================== PYDANTIC MODELS ====================

class CustomerCreate(BaseModel):
    customer_name: str
    email: Optional[EmailStr] = None
    phone: str = Field(..., min_length=10, max_length=10, pattern=r"^[6-9]\d{9}$")
    whatsapp_number: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    credit_limit: float = 0
    payment_terms: Optional[str] = None
    contact_preference: str = "EMAIL"  # EMAIL, WHATSAPP, CALL, SMS

    @model_validator(mode="before")
    @classmethod
    def drop_blank_fields(cls, data):
        """Apps send empty strings or null for optional fields left blank."""
        if isinstance(data, dict):
            if not data.get("customer_name") and data.get("name"):
                data = {**data, "customer_name": data["name"]}
            return {
                key: value for key, value in data.items()
                if value is not None and not (isinstance(value, str) and not value.strip())
            }
        return data

    @validator("phone", pre=True, allow_reuse=True)
    def normalize_phone(cls, value):
        return _normalize_indian_mobile(value)

class CustomerUpdate(BaseModel):
    customer_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = Field(None, min_length=10, max_length=10, pattern=r"^[6-9]\d{9}$")
    whatsapp_number: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    credit_limit: Optional[float] = None
    payment_terms: Optional[str] = None
    contact_preference: Optional[str] = None

    @validator("phone", pre=True, allow_reuse=True)
    def normalize_phone(cls, value):
        return _normalize_indian_mobile(value)

class CustomerResponse(BaseModel):
    id: int
    customer_name: str
    email: Optional[str]
    phone: str
    whatsapp_number: Optional[str]
    address: Optional[str]
    city: Optional[str]
    state: Optional[str] = None
    postal_code: Optional[str] = None
    credit_limit: float
    payment_terms: Optional[str]
    contact_preference: str
    created_at: datetime

    class Config:
        from_attributes = True

# ==================== CRUD OPERATIONS ====================

# Accept both URL forms so older clients posting to /api/customers do not
# receive a 307 redirect for a write request.
@router.post("", response_model=CustomerResponse)
@router.post("/", response_model=CustomerResponse)
def create_customer(
    customer: CustomerCreate,
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Create a new customer.

    FIX: previously returned a hard 400 "Customer with this phone number
    already exists" whenever the phone was already registered - including
    when it was silently auto-created by a prior invoice/sale for the same
    customer (invoices_billing.py's create/sync endpoints already
    get-or-create a Customer row from customer_phone). That meant simply
    trying to bill a repeat customer again (whose record already existed
    from their first purchase) could surface as "conflicting/failed to
    create invoice" - a false error for completely normal, expected usage.
    Every other create-endpoint in this codebase (invoice creation, khata
    balances) is already correctly idempotent (get-or-create); this one is
    now consistent with that pattern instead of being the odd one out.
    """
    existing = db.query(Customer).filter(
        Customer.user_id == user_id,
        Customer.phone == customer.phone
    ).first()

    if existing:
        return existing
    
    # Normalize contact_preference to uppercase (DB enum requires uppercase)
    VALID_PREFS = {"EMAIL", "WHATSAPP", "CALL", "SMS"}
    PREF_MAP = {"email": "EMAIL", "whatsapp": "WHATSAPP", "call": "CALL", "sms": "SMS"}
    contact_pref = customer.contact_preference.upper() if customer.contact_preference else "EMAIL"
    if contact_pref not in VALID_PREFS:
        contact_pref = PREF_MAP.get(customer.contact_preference.lower(), "EMAIL")
    
    customer_data = customer.dict()
    customer_data["contact_preference"] = contact_pref
    
    db_customer = Customer(
        user_id=user_id,
        **customer_data
    )
    
    db.add(db_customer)
    try:
        db.commit()
        db.refresh(db_customer)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Customer creation failed')
        raise HTTPException(status_code=500, detail="Customer creation failed. Please try again.")
    
    return db_customer

@router.get("", response_model=List[CustomerResponse])
@router.get("/", response_model=List[CustomerResponse])
def get_customers(
    user_id: int = Depends(check_current_user),
    city: Optional[str] = None,
    skip: int = Query(0),
    limit: int = Query(100),
    db: Session = Depends(get_db)
):
    """Get all customers — only active (non-deleted)"""
    query = db.query(Customer).filter(
        Customer.user_id == user_id,
        Customer.is_active == True  # Soft-delete filter
    )
    
    if city:
        query = query.filter(Customer.city == city)
    
    return query.offset(skip).limit(limit).all()

@router.get("/{customer_id}", response_model=CustomerResponse)
def get_customer(
    customer_id: int,
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Get customer details"""
    customer = db.query(Customer).filter(
        Customer.id == customer_id,
        Customer.user_id == user_id
    ).first()
    
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    return customer

@router.put("/{customer_id}", response_model=CustomerResponse)
def update_customer(
    customer_id: int,
    customer_update: CustomerUpdate,
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Update customer — account-scoped"""
    db_customer = db.query(Customer).filter(
        Customer.id == customer_id,
        Customer.user_id == user_id
    ).first()
    
    if not db_customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    update_data = customer_update.dict(exclude_unset=True)
    
    for field, value in update_data.items():
        setattr(db_customer, field, value)
    
    db.add(db_customer)
    try:
        db.commit()
        db.refresh(db_customer)
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Customer update failed')
        raise HTTPException(status_code=500, detail="Customer update failed. Please try again.")
    
    return db_customer

@router.delete("/{customer_id}")
def delete_customer(
    customer_id: int,
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Soft-delete customer — archives them, preserving all Khata and invoice history"""
    customer = db.query(Customer).filter(
        Customer.id == customer_id,
        Customer.user_id == user_id
    ).first()
    
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    customer.is_active = False  # Soft delete — preserves all transaction history
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Customer archive failed')
        raise HTTPException(status_code=500, detail="Customer archive failed. Please try again.")
    
    return {"message": f"Customer '{customer.customer_name}' archived. Khata and invoice history preserved."}

@router.post("/{customer_id}/set-contact-preference")
def set_contact_preference(
    customer_id: int,
    preference: str = Query(...),  # EMAIL, WHATSAPP, CALL, SMS
    user_id: int = Depends(check_current_user),  # 🔒 SECURITY FIX: Add authentication
    db: Session = Depends(get_db)
):
    """Set preferred contact method for customer"""
    customer = db.query(Customer).filter(
        Customer.id == customer_id,
        Customer.user_id == user_id  # 🔒 SECURITY FIX: Verify customer belongs to user
    ).first()
    
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    if preference not in ["EMAIL", "WHATSAPP", "CALL", "SMS"]:
        raise HTTPException(status_code=400, detail="Invalid contact preference")
    
    customer.contact_preference = preference
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Failed to update contact preference')
        raise HTTPException(status_code=500, detail="Failed to update contact preference. Please try again.")
    
    return {"message": f"Contact preference set to {preference}"}

@router.get("/search/by-phone")
def search_by_phone(
    phone: str = Query(..., min_length=10, max_length=10, pattern=r"^[6-9]\d{9}$"),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Search customer by phone number — active customers only"""
    customer = db.query(Customer).filter(
        Customer.user_id == user_id,
        Customer.phone == phone,
        Customer.is_active == True
    ).first()
    
    if not customer:
        return []
    
    return [customer]

@router.get("/search/by-name")
def search_by_name(
    name: str = Query(...),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Search customers by name (partial match) — active customers only"""
    customers = db.query(Customer).filter(
        Customer.user_id == user_id,
        Customer.customer_name.ilike(f"%{name}%"),
        Customer.is_active == True
    ).all()
    
    return {
        "search_term": name,
        "results": customers,
        "count": len(customers)
    }
