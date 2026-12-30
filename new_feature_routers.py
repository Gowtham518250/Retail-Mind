from fastapi import APIRouter, Depends, HTTPException, Body, Query, Header
from sqlalchemy.orm import Session
from datetime import date, datetime, timedelta
from datetime_utils import utc_now_naive
from zoneinfo import ZoneInfo
from pydantic import BaseModel, Field
from typing import Optional, List
from uuid import uuid4
import logging

logger = logging.getLogger(__name__)

# Core Database Access
from db import get_db

# Import all the new Service classes you built!
from loyalty_service import LoyaltyService
from delivery_service import DeliveryService
from counter_service import CounterService
from festival_service import FestivalService
from credit_score_service import CreditScoreService
from occasion_service import OccasionService
from report_service import ReportService
from upi_ledger_service import UpiLedgerService
# Auth & Models
from security import get_current_user as check_current_user, resolve_shop_id
from models import (
    User, ShopProfile, sales, Invoice, InvoiceLineItem, 
    Payment, KhataBalance, KhataHistory, ShopExpense, Worker, Product
)
from durable_sync import append_sync_event
from realtime import publish_realtime_event
from staff_sales import get_billing_actor

router = APIRouter(prefix="/api", tags=["New Features"])

def _shop_profile_for_owner(db: Session, owner_id: int) -> ShopProfile:
    profile = db.query(ShopProfile).filter(ShopProfile.shop_id == owner_id).first()
    if profile is None:
        raise HTTPException(status_code=404, detail="Shop profile not found.")
    return profile



async def get_user_shop_id(user_id: int, db: Session) -> int:
    """Helper to get shop_id for a user"""
    profile = db.query(ShopProfile).filter(ShopProfile.shop_id == user_id).first()
    if not profile:
        # Auto-create if missing (failsafe)
        profile = ShopProfile(shop_id=user_id, shop_name="My Shop", shop_type="Retail", phone="")
        db.add(profile)
        db.commit()
        db.refresh(profile)
    return profile.id

# ==========================================
# 1. COUNTER / STAFF MANAGEMENT (FEATURE 11)
# ==========================================
class CounterAuthRequest(BaseModel):
    billing_pin: str

@router.post("/counter/authenticate")
def authenticate_counter(req: CounterAuthRequest, db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    result = CounterService.authenticate_counter(db, req.billing_pin, current_user)
    if not result:
        raise HTTPException(status_code=401, detail="Invalid PIN")
    return {"status": "success", "staff": result}

# ==========================================
# 2. DELIVERY TRACKING (FEATURE 10)
# ==========================================
class DeliveryCreateReq(BaseModel):
    customer_id: int
    invoice_id: int
    delivery_address: str
    delivery_date: Optional[str] = None
    special_instructions: Optional[str] = None

@router.post("/delivery/create")
def create_delivery(req: DeliveryCreateReq, db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    from models import Customer
    profile = _shop_profile_for_owner(db, current_user)
    customer = db.query(Customer).filter(
        Customer.id == req.customer_id,
        Customer.user_id == current_user,
    ).first()
    invoice = db.query(Invoice).filter(
        Invoice.id == req.invoice_id,
        Invoice.user_id == current_user,
        Invoice.customer_id == req.customer_id,
    ).first()
    if not customer or not invoice:
        raise HTTPException(status_code=404, detail="Customer or invoice not found for this shop.")
    d_date = date.fromisoformat(req.delivery_date) if req.delivery_date else None
    return DeliveryService.create_delivery(
        db, shop_id=profile.id, customer_id=req.customer_id, invoice_id=req.invoice_id,
        delivery_address=req.delivery_address, delivery_date=d_date,
        special_instructions=req.special_instructions
    )


@router.get("/delivery/today")
def get_today_deliveries(db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    profile = _shop_profile_for_owner(db, current_user)
    return {"deliveries": DeliveryService.get_today_deliveries(db, shop_id=profile.id)}

@router.post("/delivery/{delivery_id}/update-status")
def update_delivery(delivery_id: int, status: str = Body(embed=True), notes: Optional[str] = Body(default=None, embed=True), current_user: int = Depends(check_current_user), db: Session = Depends(get_db)):
    profile = _shop_profile_for_owner(db, current_user)
    result = DeliveryService.update_status(db, delivery_id, status, notes=notes, shop_id=profile.id)
    if "error" in result:
        code = 404 if result.get("code") == "not_found" else 409
        raise HTTPException(status_code=code, detail=result["error"])
    return result


# ==========================================
# 3. LOYALTY POINTS (FEATURE 7)
# ==========================================
@router.post("/loyalty/earn")
def earn_points(customer_id: int = Body(...), invoice_id: int = Body(...), amount: float = Body(...), current_user: int = Depends(check_current_user), db: Session = Depends(get_db)):
    from models import Customer
    customer = db.query(Customer.id).filter(Customer.id == customer_id, Customer.user_id == current_user).first()
    invoice = db.query(Invoice.id).filter(
        Invoice.id == invoice_id, Invoice.user_id == current_user, Invoice.customer_id == customer_id
    ).first()
    if not customer or not invoice:
        raise HTTPException(status_code=404, detail="Customer or invoice not found for this shop.")
    result = LoyaltyService.earn_points(db, customer_id, invoice_id, amount)
    if isinstance(result, dict) and result.get("error"):
        raise HTTPException(status_code=409, detail=result["error"])
    return result


@router.post("/loyalty/redeem")
def redeem_points(customer_id: int = Body(...), points: int = Body(...), invoice_id: int = Body(...), current_user: int = Depends(check_current_user), db: Session = Depends(get_db)):
    from models import Customer
    customer = db.query(Customer.id).filter(Customer.id == customer_id, Customer.user_id == current_user).first()
    invoice = db.query(Invoice.id).filter(
        Invoice.id == invoice_id, Invoice.user_id == current_user, Invoice.customer_id == customer_id
    ).first()
    if not customer or not invoice:
        raise HTTPException(status_code=404, detail="Customer or invoice not found for this shop.")
    result = LoyaltyService.redeem_points(db, customer_id, points, invoice_id)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "Failed to redeem"))
    return result


# ==========================================
# 4. FESTIVAL PREDICTOR (FEATURE 3)
# ==========================================
@router.get("/festivals/upcoming")
def get_upcoming_festivals(db: Session = Depends(get_db)):
    return {"festivals": FestivalService.get_upcoming_festivals(db)}


# ==========================================
# 5. OCCASIONS & BIRTHDAYS (FEATURE 14)
# ==========================================
@router.get("/occasions/today")
def get_today_occasions(db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    return {"occasions": OccasionService.get_today_occasions(db, user_id=current_user)}

# ==========================================
# 6. UPI LEDGER (FEATURE 8)
# ==========================================
@router.get("/collections/today-summary")
def get_upi_summary(db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    profile = _shop_profile_for_owner(db, current_user)
    try:
        return UpiLedgerService.get_today_upi_summary(db, shop_id=profile.id)
    except Exception:
        logging.getLogger(__name__).exception("UPI summary failed for shop_profile_id=%s", profile.id)
        raise HTTPException(status_code=500, detail="Unable to load today's UPI summary.")

# ==========================================
# 7. SAVED BILL TEMPLATES (FEATURE 9)
# ==========================================
from template_service import TemplateService

@router.get("/templates")
def get_templates(db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    return {"templates": TemplateService.get_all_templates(db, user_id=current_user)}

@router.post("/templates/save")
def save_template(template_name: str = Body(...), template_items: list = Body(...), db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    return TemplateService.save_template(db, user_id=current_user, template_name=template_name, template_items=template_items)

# ==========================================
# 8. CUSTOMER CREDIT SCORING (FEATURE 13)
# ==========================================
from credit_score_service import CreditScoreService

@router.get("/credit-score/{customer_id}")
def get_credit_score(customer_id: int, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    from models import Customer
    customer = db.query(Customer).filter(
        Customer.id == customer_id,
        Customer.user_id == user_id
    ).first()
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    return CreditScoreService.calculate_credit_score(db, customer_id)

# ==========================================
# 9. DAILY WHATSAPP REPORT (FEATURE 16)
# ==========================================
from report_service import ReportService

@router.get("/reports/staff-leaderboard")
def get_staff_leaderboard(
    days: int = Query(default=7, ge=1, le=365),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Compatibility leaderboard; only verified staff invoices count as a worker sale."""
    from models import Invoice, InvoiceStatus, Worker
    from sqlalchemy import and_, or_
    from sqlalchemy import func as sqlfunc
    from sales_recognition import recognized_invoice_filters

    cutoff = datetime.now(ZoneInfo("Asia/Kolkata")) - timedelta(days=days)

    rows = db.query(
        Worker.id,
        Worker.name,
        sqlfunc.count(Invoice.id).label("bill_count"),
        sqlfunc.coalesce(sqlfunc.sum(Invoice.total_amount), 0).label("total_sales"),
    ).join(
        Invoice,
        and_(
            Invoice.sold_by_worker_id == Worker.id,
            Invoice.seller_attribution_source == "AUTHENTICATED_WORKER",
        ),
    ).filter(
        Worker.shopkeeper_id == user_id,
        Invoice.user_id == user_id,
        Invoice.created_at >= cutoff,
        Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
        *recognized_invoice_filters(),
    ).group_by(Worker.id, Worker.name).order_by(
        sqlfunc.sum(Invoice.total_amount).desc()
    ).all()

    # Old records whose worker ID came from the former client-side selector
    # are intentionally kept in this transparent bucket, not ranked.
    unattributed = db.query(
        sqlfunc.count(Invoice.id),
        sqlfunc.coalesce(sqlfunc.sum(Invoice.total_amount), 0),
    ).filter(
        Invoice.user_id == user_id,
        Invoice.created_at >= cutoff,
        Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
        or_(
            Invoice.seller_attribution_source.is_(None),
            Invoice.seller_attribution_source != "AUTHENTICATED_WORKER",
        ),
        *recognized_invoice_filters(),
    ).first()

    return {
        "period_days": days,
        "ranking_basis": "authenticated worker attribution only; legacy seller IDs remain unattributed",
        "leaderboard": [
            {
                "worker_id": r[0],
                "worker_name": r[1],
                "bill_count": r[2],
                "total_sales": float(r[3]),
            }
            for r in rows
        ],
        "unattributed": {
            "bill_count": unattributed[0] or 0,
            "total_sales": float(unattributed[1] or 0),
        },
    }


@router.get("/reports/daily")
def generate_daily_report(
    report_date: Optional[date] = Query(default=None),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db),
):
    """Recompute the requested India business date from invoice/payment ledgers."""
    return {
        "report": ReportService.generate_daily_report(
            db, user_id=user_id, report_date=report_date
        )
    }


@router.get("/reports/daily-close")
def get_daily_closeout(
    report_date: Optional[date] = Query(default=None),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db),
):
    """Live closeout with payment provenance and invoice-to-payment reconciliation."""
    report = ReportService.generate_daily_report(
        db, user_id=user_id, report_date=report_date
    )
    return {
        "closeout": report,
        "is_finalized": False,
        "notice": "Live reconciliation. Resolve unmatched or owner-reported receipts before treating this as a verified close.",
    }


@router.get("/reports/daily/whatsapp-message")
def get_daily_report_whatsapp_message(
    report_date: Optional[date] = Query(default=None),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db),
):
    """FEATURE (daily owner summary): expose the ready-to-share WhatsApp
    text that ReportService already builds (format_whatsapp_message /
    send_daily_report_whatsapp existed but were never reachable via any
    route - only the raw-numbers /reports/daily endpoint above was wired
    up). Returns the message text and the shop's registered phone (if
    any) so the frontend can hand both straight to the app's existing
    WhatsApp-launcher (WhatsAppMessageService), same one already used for
    Khata reminders.
    """
    from models import ShopProfile
    report_data = ReportService.generate_daily_report(
        db, user_id=user_id, report_date=report_date
    )
    if "error" in report_data:
        raise HTTPException(status_code=400, detail=report_data["error"])

    shop = db.query(ShopProfile).filter(ShopProfile.shop_id == user_id).first()
    shop_name = shop.shop_name if shop and shop.shop_name else "Your Shop"
    shop_phone = shop.phone if shop and shop.phone else None

    message = ReportService.format_whatsapp_message(report_data, shop_name)
    return {"message": message, "phone": shop_phone, "report": report_data}


# =========================================================
# 🔥 NEW MASSIVE RETAIL PREMIUM FEATURES (JUST ADDED!) 🔥
# =========================================================
from advanced_retail_services import AdvancedRetailServices

@router.post("/flash-sale/setup")
def setup_flash_sale(category: str = Body(...), discount_pct: float = Body(...), hours: int = Body(...), user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Feature 17: Set up a timed flash sale across an entire category"""
    return AdvancedRetailServices.setup_flash_sale(db, category, discount_pct, hours, user_id)

@router.get("/flash-sale/active")
def get_active_flash_sale(user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Feature 17b: Get active timed flash sale details"""
    res = AdvancedRetailServices.get_active_flash_sale(db, user_id)
    if res is None:
        raise HTTPException(status_code=404, detail="No active flash sale found")
    return res

@router.get("/analytics/churn-risk")
def get_churn_risk(days: int = 30, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Feature 18: Identify customers who haven't returned recently so you can send them WhatsApp coupons"""
    return AdvancedRetailServices.get_churn_risk_customers(db, days, user_id)

@router.get("/inventory/generate-purchase-orders")
def get_supplier_pos(user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Feature 19: One-click auto-generation of Purchase Orders broken down by Supplier"""
    return AdvancedRetailServices.generate_supplier_purchase_order(db, user_id)

# ==========================================
# KHATA / LEDGER MANAGEMENT
# ==========================================
class KhataBalanceUpdate(BaseModel):
    customer_phone: str = Field(..., min_length=10, max_length=10, pattern=r"^\d{10}$")
    amount: float
    transaction_type: str  # 'invoice' or 'payment'
    reference_id: str  # invoice_number or payment_id

@router.get("/khata/{customer_phone}")
def get_khata_balance(customer_phone: str, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Get customer's khata (credit) balance"""
    try:
        from models import Customer
        customer = db.query(Customer).filter(Customer.phone == customer_phone, Customer.user_id == user_id).first()
        if not customer:
            return {"customer_phone": customer_phone, "khata_balance": 0, "status": "no_customer"}
        
        khata_balance = customer.khata_balance if hasattr(customer, 'khata_balance') else 0
        return {
            "customer_phone": customer_phone,
            "customer_name": customer.name,
            "khata_balance": khata_balance,
            "status": "success"
        }
    except Exception as e:
        return {"status": "error", "detail": str(e)}


@router.get("/khata/customers")
def get_khata_customers(user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Get all customers with khata (credit) balances"""
    try:
        from models import KhataBalance, Customer
        
        # Get all khata balances for this shop
        khata_balances = db.query(KhataBalance).filter(
            KhataBalance.shop_id == user_id
        ).all()
        
        customers_with_khata = []
        for khata in khata_balances:
            # Try to get customer details
            customer = db.query(Customer).filter(
                Customer.phone == khata.customer_phone,
                Customer.user_id == user_id
            ).first()
            
            customers_with_khata.append({
                "customer_phone": khata.customer_phone,
                "customer_name": customer.customer_name if customer else khata.customer_name or "Unknown",
                "khata_balance": float(khata.khata_balance) if khata.khata_balance else 0,
                "last_transaction": khata.last_transaction.isoformat() if khata.last_transaction else None,
                "is_active": customer.is_active if customer else True
            })
        
        # Sort by balance (highest first)
        customers_with_khata.sort(key=lambda x: x["khata_balance"], reverse=True)
        
        return {
            "status": "success",
            "customers": customers_with_khata,
            "total_customers": len(customers_with_khata),
            "total_outstanding": sum(c["khata_balance"] for c in customers_with_khata)
        }
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@router.post("/khata/update")
def update_khata_balance(req: KhataBalanceUpdate, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Update customer khata balance when invoice is created or payment received - stores transaction history"""
    try:
        from models import KhataBalance, KhataHistory
        from datetime import datetime
        from decimal import Decimal
        
        # Get or create khata record
        khata = db.query(KhataBalance).filter(
            KhataBalance.customer_phone == req.customer_phone,
            KhataBalance.shop_id == user_id
        ).first()
        
        if not khata:
            khata = KhataBalance(
                shop_id=user_id,
                customer_phone=req.customer_phone,
                customer_name="Unknown",
                khata_balance=0
            )
            db.add(khata)
            db.flush()  # Get khata.id before creating history
        
        # Update khata balance using Decimal to avoid mixed-type arithmetic
        current = Decimal(str(khata.khata_balance or 0))
        amount = Decimal(str(req.amount))
        if req.transaction_type.lower() in ('invoice', 'credit', 'debit'):
            new_balance = current + amount
        elif req.transaction_type.lower() in ('payment', 'repayment'):
            new_balance = current - amount
            if new_balance < Decimal('0'):
                new_balance = Decimal('0')
        else:
            # default adjustment
            new_balance = current + amount
        khata.khata_balance = new_balance
        
        khata.last_transaction = datetime.now()
        
        # Map transaction_type to valid KhataHistory enum values:
        # KhataHistory accepts: INVOICE, PAYMENT, ADJUSTMENT
        TXTYPE_MAP = {
            'credit': 'INVOICE', 'invoice': 'INVOICE', 'debit': 'INVOICE',
            'payment': 'PAYMENT', 'repayment': 'PAYMENT',
            'adjustment': 'ADJUSTMENT'
        }
        valid_tx_type = TXTYPE_MAP.get(req.transaction_type.lower(), 'ADJUSTMENT')
        
        # ✅ STORE TRANSACTION HISTORY
        history_entry = KhataHistory(
            khata_id=khata.id,
            transaction_type=valid_tx_type,
            amount=Decimal(str(req.amount)),
            reference_id=req.reference_id,
            description=f"{req.transaction_type} - {req.reference_id}"
        )
        db.add(history_entry)
        
        db.commit()
        
        return {
            "status": "success",
            "customer_phone": req.customer_phone,
            "new_balance": float(khata.khata_balance),
            "transaction_type": req.transaction_type,
            "amount": float(req.amount),
            "transaction_id": history_entry.id
        }
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

# ==========================================
# EXPENSE MANAGEMENT
# ==========================================
class ExpenseCreate(BaseModel):
    category: str  # rent, utilities, salary, supplies, etc
    amount: float
    description: str
    date: Optional[str] = None

@router.post("/expenses/create")
def create_expense(req: ExpenseCreate, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Create a shop expense record"""
    try:
        from models import ShopExpense
        from datetime import datetime
        
        expense = ShopExpense(
            shop_id=user_id,
            category=req.category,
            amount=req.amount,
            description=req.description,
            expense_date=datetime.fromisoformat(req.date) if req.date else datetime.now()
        )
        db.add(expense)
        db.commit()
        db.refresh(expense)
        
        return {
            "status": "success",
            "expense_id": expense.id,
            "amount": expense.amount,
            "category": expense.category
        }
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

@router.get("/expenses")
def get_expenses(skip: int = 0, limit: int = 100, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Get all shop expenses"""
    try:
        from models import ShopExpense
        expenses = db.query(ShopExpense).filter(ShopExpense.shop_id == user_id).offset(skip).limit(limit).all()
        return {"status": "success", "expenses": [{"id": e.id, "category": e.category, "amount": e.amount, "description": e.description, "date": e.expense_date.isoformat() if hasattr(e, 'expense_date') else None} for e in expenses]}
    except Exception as e:
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

# ==========================================
# TRANSACTION HISTORY
# ==========================================

@router.get("/khata-history")
def get_all_khata_history(skip: int = 0, limit: int = 500, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """All khata entries for this shop, newest first."""
    from models import KhataBalance, KhataHistory

    rows = (
        db.query(KhataHistory, KhataBalance.customer_phone)
        .join(KhataBalance, KhataHistory.khata_id == KhataBalance.id)
        .filter(KhataBalance.shop_id == user_id)
        .order_by(KhataHistory.transaction_date.desc(), KhataHistory.id.desc())
        .offset(max(skip, 0))
        .limit(min(max(limit, 1), 1000))
        .all()
    )
    return {"status": "success", "history": [
        {
            "id": entry.id,
            "transaction_type": entry.transaction_type,
            "amount": float(entry.amount),
            "customer_phone": phone,
            "description": entry.description,
            "date": entry.transaction_date.isoformat() if entry.transaction_date else None,
        }
        for entry, phone in rows
    ]}


@router.get("/khata-history/{customer_phone}")
def get_khata_transaction_history(customer_phone: str, skip: int = 0, limit: int = 100, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Get transaction history for a khata customer (invoices, payments, adjustments)"""
    try:
        from models import Customer, KhataBalance, KhataHistory
        
        # Get khata record
        khata = db.query(KhataBalance).filter(
            KhataBalance.customer_phone == customer_phone,
            KhataBalance.shop_id == user_id
        ).first()
        if not khata:
            return {"status": "no_khata", "customer_phone": customer_phone, "transactions": []}
        
        # Get transaction history
        history = db.query(KhataHistory).filter(
            KhataHistory.khata_id == khata.id
        ).order_by(KhataHistory.transaction_date.desc()).offset(skip).limit(limit).all()
        
        transactions = [
            {
                "id": t.id,
                "type": t.transaction_type,
                "amount": float(t.amount),
                "reference_id": t.reference_id,
                "description": t.description,
                "date": t.transaction_date.isoformat() if hasattr(t, 'transaction_date') else None
            }
            for t in history
        ]
        
        return {
            "status": "success",
            "customer_phone": customer_phone,
            "current_balance": float(khata.khata_balance),
            "transaction_count": len(transactions),
            "transactions": transactions
        }
    except Exception as e:
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

@router.get("/expenses/history")
def get_expense_history(category: Optional[str] = None, skip: int = 0, limit: int = 100, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Get expense transaction history with optional category filter"""
    try:
        from models import ShopExpense
        
        query = db.query(ShopExpense).filter(ShopExpense.shop_id == user_id)
        
        if category:
            query = query.filter(ShopExpense.category == category)
        
        expenses = query.order_by(ShopExpense.expense_date.desc()).offset(skip).limit(limit).all()
        
        total_amount = sum(float(e.amount) for e in expenses)
        
        return {
            "status": "success",
            "category_filter": category,
            "total_amount": total_amount,
            "count": len(expenses),
            "expenses": [
                {
                    "id": e.id,
                    "category": e.category,
                    "amount": float(e.amount),
                    "description": e.description,
                    "date": e.expense_date.isoformat() if hasattr(e, 'expense_date') else None,
                    "payment_method": e.payment_method
                }
                for e in expenses
            ]
        }
    except Exception as e:
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

@router.get("/transactions/recent")
def get_recent_transactions(limit: int = 50, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Get recent transactions across all types (invoices, payments, expenses) - for Recent Transactions screen"""
    try:
        from models import Invoice, KhataHistory
        from datetime import datetime, timedelta
        
        # Get recent paid invoices - filtered by user_id to prevent IDOR
        recent_invoices = db.query(Invoice).filter(
            Invoice.user_id == user_id,
            Invoice.payment_status == 'PAID',
            Invoice.updated_at >= datetime.now() - timedelta(days=30)
        ).order_by(Invoice.updated_at.desc()).limit(limit).all()
        
        transactions = []
        for inv in recent_invoices:
            transactions.append({
                "type": "UPI" if inv.payment_method and 'upi' in inv.payment_method.lower() else "CASH",
                "customer_name": inv.customer_name if hasattr(inv, 'customer_name') else "Unknown",
                "customer_phone": inv.customer_phone if hasattr(inv, 'customer_phone') else "",
                "amount": float(inv.total_amount),
                "date": inv.updated_at.isoformat() if hasattr(inv, 'updated_at') else None,
                "reference_id": inv.invoice_number,
                "payment_status": "PAID"
            })
        
        return {
            "status": "success",
            "count": len(transactions),
            "transactions": sorted(transactions, key=lambda x: x.get('date', ''), reverse=True)[:limit]
        }
    except Exception as e:
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

@router.get("/transactions/online-payments")
def get_online_payments(days: int = 30, limit: int = 100, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Fetch online (UPI/digital) payments only for last N days"""
    try:
        from models import Invoice
        from datetime import datetime, timedelta
        
        # Get UPI/online payments from invoices - filtered by user_id to prevent IDOR
        online_invoices = db.query(Invoice).filter(
            Invoice.user_id == user_id,
            Invoice.payment_status == 'PAID',
            Invoice.payment_method != None,
            (Invoice.payment_method.ilike('%upi%')) | 
            (Invoice.payment_method.ilike('%online%')) |
            (Invoice.payment_method.ilike('%gpay%')) |
            (Invoice.payment_method.ilike('%card%')) |
            (Invoice.payment_method.ilike('%bank%')),
            Invoice.updated_at >= datetime.now() - timedelta(days=days)
        ).order_by(Invoice.updated_at.desc()).limit(limit).all()
        
        transactions = []
        for inv in online_invoices:
            transactions.append({
                "transactionId": str(inv.id),
                "type": "UPI",  # Mark as UPI for online
                "customerName": inv.customer_name if hasattr(inv, 'customer_name') else "Unknown",
                "customerPhone": inv.customer_phone if hasattr(inv, 'customer_phone') else "",
                "amount": float(inv.total_amount),
                "timestamp": inv.updated_at.isoformat() if hasattr(inv, 'updated_at') else None,
                "referenceId": inv.invoice_number,
                "paymentMethod": inv.payment_method if hasattr(inv, 'payment_method') else 'UPI'
            })
        
        return {
            "status": "success",
            "online_count": len(transactions),
            "transactions": transactions
        }
    except Exception as e:
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

# ==========================================
# DATA BACKUP & VERIFICATION
# ==========================================

@router.get("/data/backup/export")
def export_data_backup(user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Export all shop data for backup (invoices, khata, expenses, inventory)"""
    try:
        from models import Invoice, KhataBalance, ShopExpense, Product
        from datetime import datetime
        
        backup = {
            "backup_timestamp": datetime.now().isoformat(),
            "user_id": user_id,
            "invoices": len(db.query(Invoice).filter(Invoice.user_id == user_id).all()),
            "khata_customers": len(db.query(KhataBalance).filter(KhataBalance.shop_id == user_id).all()),
            "expenses": len(db.query(ShopExpense).filter(ShopExpense.shop_id == user_id).all()),
            "products": len(db.query(Product).filter(Product.user_id == user_id, Product.is_active == True).all()),
        }
        
        return {"status": "success", "backup_summary": backup}
    except Exception as e:
        logging.getLogger(__name__).exception('Internal server error')
        raise HTTPException(status_code=500, detail="Internal server error. Please try again.")

@router.get("/data/integrity-check")
def verify_data_integrity(user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Verify data integrity across all critical tables"""
    try:
        from models import Invoice, KhataBalance, KhataHistory, ShopExpense
        
        issues = []
        
        # Check 1: Negative khata balances (data corruption indicator)
        # KhataBalance primary key is 'id', not 'khata_id'
        all_khata = db.query(KhataBalance).filter(
            KhataBalance.shop_id == user_id
        ).limit(500).all()
        shop_khata_ids = [row.id for row in all_khata]
        for khata in all_khata:
            if khata.khata_balance is not None and float(khata.khata_balance) < 0:
                issues.append(f"Negative balance for customer {khata.customer_phone}")
        
        # Link history via this shop's KhataBalance IDs so a different shop's
        # invoice number cannot satisfy or influence this shop's integrity report.
        invoices_with_no_history = 0
        shop_invoices = db.query(Invoice).filter(
            Invoice.user_id == user_id
        ).limit(500).all()
        for inv in shop_invoices:
            history_exists = False
            if shop_khata_ids:
                history_exists = db.query(KhataHistory.id).filter(
                    KhataHistory.reference_id == inv.invoice_number,
                    KhataHistory.khata_id.in_(shop_khata_ids),
                ).first() is not None
            if inv.payment_status == 'PAID' and not history_exists:
                invoices_with_no_history += 1
        
        if invoices_with_no_history > 0:
            issues.append(f"{invoices_with_no_history} paid invoices missing history records")
        
        return {
            "status": "success" if not issues else "warning",
            "integrity_issues": issues,
            "issue_count": len(issues)
        }
    except Exception:
        logger.exception("Shop data integrity check failed for user_id=%s", user_id)
        raise HTTPException(status_code=500, detail="Unable to complete the data integrity check.")

# ==========================================
# BATCH SYNC ENDPOINTS (for app resilience)
# ==========================================
# Every endpoint here is retry-safe:
#   * sales / expenses carry a per-item idempotency key (client supplied, batch
#     derived, or - for legacy clients - a content fingerprint).
#   * invoices dedupe on invoice number but now *compare* the replay with the
#     stored invoice and report a conflict instead of silently dropping changes.
#   * khata balances are applied as ledger adjustments with an optimistic check.
from decimal import Decimal
from fastapi import Header
from sqlalchemy.exc import IntegrityError
from sync_helpers import (
    ItemKeyer, MAX_CHUNK_ITEMS, MAX_SYNC_ITEMS, canonical_checksum, clean_key,
    fingerprint, to_decimal,
)

_MONEY = Decimal("0.01")
_SYNC_LOG = logging.getLogger(__name__)


def _sync_items(payload: dict, limit: int) -> list:
    items = payload.get("data", [])
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="'data' must be a list.")
    if len(items) > limit:
        raise HTTPException(status_code=413, detail=f"Too many items. Maximum is {limit} per request.")
    for entry in items:
        if not isinstance(entry, dict):
            raise HTTPException(status_code=400, detail="Every item in 'data' must be an object.")
    return items


def _batch_key(payload: dict, header_key: Optional[str]) -> Optional[str]:
    return header_key or payload.get("batch_id") or payload.get("sync_id")


def _parse_iso_date(raw, field: str = "date") -> date:
    if not raw:
        return datetime.now(ZoneInfo("Asia/Kolkata")).date()
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} must be an ISO date (YYYY-MM-DD).")


def _money_for_sync(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(_MONEY)


def _assert_sale_replay_matches(
    existing, sale_date, product_name, price, quantity, total,
    seller_source="OWNER", seller_worker_id=None,
) -> None:
    stored_worker_id = existing.sold_by_worker_id_snapshot or existing.sold_by_worker_id
    if not (
        existing.sale_date == sale_date
        and str(existing.product_name or "").strip().casefold() == product_name.strip().casefold()
        and _money_for_sync(existing.price) == _money_for_sync(price)
        and int(existing.quantity or 0) == int(quantity)
        and _money_for_sync(existing.total) == _money_for_sync(total)
        and str(existing.seller_attribution_source or "OWNER").upper() == seller_source
        and stored_worker_id == seller_worker_id
    ):
        raise HTTPException(status_code=409, detail="Idempotency key was already used for a different sale or seller.")


def _assert_expense_replay_matches(existing, expense_date, category, amount, description) -> None:
    if not (
        existing.expense_date == expense_date
        and str(existing.category or "").strip().casefold() == category.strip().casefold()
        and _money_for_sync(existing.amount) == _money_for_sync(amount)
        and str(existing.description or "").strip() == description.strip()
    ):
        raise HTTPException(status_code=409, detail="Idempotency key was already used for a different expense payload.")


@router.post("/sync/sales")
async def sync_sales_batch(
    payload: dict = Body(...),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    actor: dict = Depends(get_billing_actor),
    db: Session = Depends(get_db),
):
    """Bulk sync sales records from a validated owner or worker billing session."""
    try:
        user_id = resolve_shop_id(actor)
        seller_worker_id = actor.get("worker_id")
        seller_source = "OWNER"
        seller_worker_name = None
        if seller_worker_id:
            seller_worker_id = int(seller_worker_id)
            worker = db.query(Worker).filter(
                Worker.id == seller_worker_id,
                Worker.shopkeeper_id == user_id,
            ).with_for_update().first()
            if worker is None or str(worker.status or "active").strip().casefold() != "active":
                raise HTTPException(status_code=401, detail="Worker billing access is no longer active.")
            seller_source = "AUTHENTICATED_WORKER"
            seller_worker_name = str(worker.name or actor.get("worker_name") or "Worker")[:100]
        else:
            seller_worker_id = None
        sales_items = _sync_items(payload, MAX_SYNC_ITEMS)
        keyer = ItemKeyer("sale", _batch_key(payload, idempotency_key))
        synced_count = 0
        duplicate_count = 0

        for index, item in enumerate(sales_items):
            sale_date = _parse_iso_date(item.get("sale_date"), "sale_date")
            price = to_decimal(item.get("price"), "price")
            quantity = to_decimal(item.get("quantity"), "quantity")
            if quantity <= 0:
                raise HTTPException(status_code=400, detail="sales.quantity must be greater than zero.")
            if quantity != quantity.to_integral_value():
                raise HTTPException(status_code=400, detail="sales.quantity must be a whole number.")
            total = to_decimal(item.get("total"), "total")
            product_name = str(item.get("product_name") or "Unknown")[:100]

            key = keyer.key_for(item, index, sale_date, product_name, price, quantity, total)
            exists = db.query(sales).filter(
                sales.shopkeeper_id == user_id, sales.idempotency_key == key
            ).first()
            if exists:
                _assert_sale_replay_matches(exists, sale_date, product_name, price, quantity, total)
                duplicate_count += 1
                continue
            try:
                with db.begin_nested():
                    db.add(sales(
                        shopkeeper_id=user_id,
                        product_name=product_name,
                        price=price,
                        quantity=int(quantity),
                        total=total,
                        sale_date=sale_date,
                        idempotency_key=key,
                        seller_attribution_source=seller_source,
                        sold_by_worker_id=seller_worker_id,
                        sold_by_worker_id_snapshot=seller_worker_id,
                        sold_by_worker_name_snapshot=seller_worker_name,
                    ))
                    db.flush()
                synced_count += 1
            except IntegrityError:
                existing = db.query(sales).filter(
                    sales.shopkeeper_id == user_id, sales.idempotency_key == key
                ).first()
                if existing is None:
                    raise
                _assert_sale_replay_matches(existing, sale_date, product_name, price, quantity, total, seller_source, seller_worker_id)
                duplicate_count += 1

        db.commit()
        return {
            "status": "success",
            "synced_count": synced_count,
            "skipped_duplicates": duplicate_count,
            "legacy_fingerprint_dedupe": keyer.used_legacy_fallback,
            "user_id": user_id,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        _SYNC_LOG.exception("Sales sync failed")
        raise HTTPException(status_code=500, detail="Sales sync failed. Please try again.")


def _normalise_invoice_text(value) -> str:
    return " ".join(str(value or "").split()).casefold()


def _invoice_payload_facts(db: Session, user_id: int, inv: dict) -> dict:
    invoice_number = str(inv.get("invoice_number") or "").strip()
    if not invoice_number or len(invoice_number) > 50:
        raise HTTPException(status_code=400, detail="invoice_number is required and must be at most 50 characters.")
    line_items = inv.get("line_items", []) or []
    if not isinstance(line_items, list):
        raise HTTPException(status_code=400, detail="line_items must be a list.")
    if len(line_items) > 500:
        raise HTTPException(status_code=413, detail="An invoice cannot contain more than 500 line items.")
    invoice_date = _parse_iso_date(inv.get("invoice_date"), "invoice_date")
    total_amount = to_decimal(inv.get("total_amount"), "total_amount").quantize(_MONEY)

    customer_id = inv.get("customer_id")
    if customer_id is not None:
        try:
            customer_id = int(customer_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="customer_id must be an integer.")
        from models import Customer
        customer = db.query(Customer.id).filter(
            Customer.id == customer_id, Customer.user_id == user_id
        ).first()
        if not customer:
            raise HTTPException(status_code=404, detail="Customer not found for this shop.")

    normalised_lines = []
    for item in line_items:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Every invoice line item must be an object.")
        qty = to_decimal(item.get("qty", item.get("quantity", 1)), "quantity")
        if qty <= 0:
            raise HTTPException(status_code=400, detail="Line quantity must be greater than zero.")
        price = to_decimal(item.get("price", item.get("unit_price", 0)), "price").quantize(_MONEY)
        line_total = to_decimal(item.get("total", qty * price), "line_total").quantize(_MONEY)
        product_id = item.get("product_id")
        if product_id is not None:
            try:
                product_id = int(product_id)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="product_id must be an integer.")
            owned_product = db.query(Product.id).filter(
                Product.id == product_id,
                Product.user_id == user_id,
            ).first()
            if not owned_product:
                raise HTTPException(status_code=404, detail=f"Product {product_id} not found for this shop.")
        description = str(
            item.get("item", item.get("product_name", item.get("product", item.get("itemName", item.get("description", "Unknown Product")))))
            or "Unknown Product"
        ).strip()[:255]
        line_key = (
            product_id if product_id is not None else -1,
            _normalise_invoice_text(description),
            qty.quantize(Decimal("0.001")),
            price,
            line_total,
        )
        normalised_lines.append({
            "product_id": product_id, "description": description,
            "quantity": qty, "unit_price": price, "line_total": line_total,
            "_sort": line_key,
        })

    normalised_lines.sort(key=lambda row: row["_sort"])
    return {
        "invoice_number": invoice_number,
        "invoice_date": invoice_date,
        "total_amount": total_amount,
        "customer_id": customer_id,
        "customer_name": _normalise_invoice_text(inv.get("customer_name")),
        "customer_phone": _normalise_invoice_text(inv.get("customer_phone")),
        "lines": tuple(row["_sort"] for row in normalised_lines),
        "line_items": normalised_lines,
    }


def _invoice_payment_facts(inv: dict, facts: dict) -> dict:
    """Validate mutable payment state separately from immutable invoice facts.

    An invoice replay must not silently discard a changed payment state.
    Payment changes belong to the dedicated payment-write flow, which has its
    own idempotency and ledger protections.
    """
    payment_status = str(inv.get("payment_status", "PAID") or "PAID").upper()
    if payment_status not in {"UNPAID", "PARTIAL", "PAID", "OVERDUE"}:
        raise HTTPException(status_code=400, detail="Invalid payment_status.")
    paid_default = facts["total_amount"] if payment_status == "PAID" else Decimal("0")
    paid_amount = to_decimal(
        inv.get("paid_amount"), "paid_amount", default=paid_default
    ).quantize(_MONEY)
    if paid_amount < 0 or paid_amount > facts["total_amount"]:
        raise HTTPException(
            status_code=400,
            detail="paid_amount must be between zero and total_amount.",
        )
    payment_method = str(inv.get("payment_method", "CASH") or "CASH").upper()[:50]
    return {
        "payment_status": payment_status,
        "paid_amount": paid_amount,
        "payment_method": payment_method,
    }


def _invoice_payment_snapshot_matches(existing: Invoice, payment_facts: dict) -> bool:
    saved_status = getattr(existing.payment_status, "value", existing.payment_status)
    saved_method = str(existing.payment_method or "CASH").upper()[:50]
    saved_paid = _money_for_sync(existing.paid_amount)
    return (
        str(saved_status or "").upper() == payment_facts["payment_status"]
        and saved_paid == payment_facts["paid_amount"]
        and saved_method == payment_facts["payment_method"]
    )


def _invoice_matches_payload(db: Session, existing: Invoice, facts: dict) -> bool:
    if (
        str(existing.invoice_number or "").strip() != facts["invoice_number"]
        or existing.invoice_date != facts["invoice_date"]
        or _money_for_sync(existing.total_amount) != facts["total_amount"]
        or existing.customer_id != facts["customer_id"]
        or _normalise_invoice_text(existing.customer_name) != facts["customer_name"]
        or _normalise_invoice_text(existing.customer_phone) != facts["customer_phone"]
    ):
        return False
    stored_lines = db.query(InvoiceLineItem).filter(InvoiceLineItem.invoice_id == existing.id).all()
    signature = [
        (
            int(line.product_id) if line.product_id is not None else -1,
            _normalise_invoice_text(line.description),
            Decimal(str(line.quantity or 0)).quantize(Decimal("0.001")),
            _money_for_sync(line.unit_price),
            _money_for_sync(line.line_total),
        )
        for line in stored_lines
    ]
    return tuple(sorted(signature)) == facts["lines"]


def _apply_synced_invoice(db: Session, user_id: int, inv: dict) -> str:
    facts = _invoice_payload_facts(db, user_id, inv)
    payment_facts = _invoice_payment_facts(inv, facts)
    existing = db.query(Invoice).filter(
        Invoice.user_id == user_id,
        Invoice.invoice_number == facts["invoice_number"],
    ).first()
    if existing:
        if not _invoice_matches_payload(db, existing, facts):
            return "conflict"
        return (
            "duplicate"
            if _invoice_payment_snapshot_matches(existing, payment_facts)
            else "payment_conflict"
        )

    new_invoice = Invoice(
        user_id=user_id,
        invoice_number=facts["invoice_number"],
        invoice_date=facts["invoice_date"],
        total_amount=facts["total_amount"],
        paid_amount=payment_facts["paid_amount"],
        payment_status=payment_facts["payment_status"],
        payment_method=payment_facts["payment_method"],
        customer_id=facts["customer_id"],
        customer_name=str(inv.get("customer_name") or "")[:100] or None,
        customer_phone=str(inv.get("customer_phone") or "")[:20] or None,
        created_at=utc_now_naive(),
    )
    db.add(new_invoice)
    db.flush()

    from models import StockMovement
    for line_index, item in enumerate(facts["line_items"]):
        product = None
        if item["product_id"] is not None:
            product = db.query(Product).filter(
                Product.id == item["product_id"],
                Product.user_id == user_id,
                Product.is_active == True,  # noqa: E712
            ).with_for_update().first()
            if product is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Product {item['product_id']} not found for this shop.",
                )
        db.add(InvoiceLineItem(
            invoice_id=new_invoice.id,
            product_id=item["product_id"],
            description=item["description"],
            quantity=item["quantity"],
            unit_price=item["unit_price"],
            line_total=item["line_total"],
        ))
        if product is not None and product.current_stock is not None:
            available = Decimal(str(product.current_stock))
            if available < item["quantity"]:
                raise HTTPException(
                    status_code=409,
                    detail=f"Insufficient stock for product ID {product.id} while syncing invoice {facts['invoice_number']}. Available: {available}, Required: {item['quantity']}",
                )
            product.current_stock = available - item["quantity"]
            db.add(StockMovement(
                product_id=product.id,
                movement_type="OUT",
                quantity=item["quantity"],
                reason="Offline invoice sync",
                reference_id=facts["invoice_number"],
                idempotency_key=f"sync-invoice:{user_id}:{facts['invoice_number']}:{line_index}"[:128],
            ))
    return "created"


def _sync_invoice_outcome(db: Session, user_id: int, inv: dict) -> str:
    try:
        with db.begin_nested():
            result = _apply_synced_invoice(db, user_id, inv)
            db.flush()
        return result
    except IntegrityError:
        facts = _invoice_payload_facts(db, user_id, inv)
        existing = db.query(Invoice).filter(
            Invoice.user_id == user_id,
            Invoice.invoice_number == facts["invoice_number"],
        ).first()
        if existing and _invoice_matches_payload(db, existing, facts):
            payment_facts = _invoice_payment_facts(inv, facts)
            if _invoice_payment_snapshot_matches(existing, payment_facts):
                return "duplicate"
            return "payment_conflict"
        raise HTTPException(status_code=409, detail="Invoice sync conflicts with an existing database record.")


@router.post("/sync/invoices")
async def sync_invoices_batch(payload: dict = Body(...), user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Bulk sync invoices with line items from mobile app - retry-safe."""
    try:
        invoices_data = _sync_items(payload, MAX_SYNC_ITEMS)
        synced_count = 0
        skipped_count = 0
        conflicts = []
        conflict_details = []
        for inv in invoices_data:
            outcome = _sync_invoice_outcome(db, user_id, inv)
            if outcome == "created":
                synced_count += 1
            elif outcome == "duplicate":
                skipped_count += 1
            else:
                invoice_number = str(inv.get("invoice_number"))
                conflicts.append(invoice_number)
                reason = (
                    "invoice_payment_state_mismatch_use_payment_write"
                    if outcome == "payment_conflict"
                    else "invoice_payload_mismatch"
                )
                conflict_details.append({"invoice_number": invoice_number, "reason": reason})

        db.commit()
        return {
            "status": "partial" if conflicts else "success",
            "synced_count": synced_count,
            "skipped_duplicates": skipped_count,
            "conflicts": conflicts,
            "conflict_details": conflict_details,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        _SYNC_LOG.exception("Invoices sync failed")
        raise HTTPException(status_code=500, detail="Invoices sync failed. Please try again.")


def _legacy_khata_overwrite_allowed() -> bool:
    import os
    return os.getenv("KHATA_SYNC_ALLOW_LEGACY_OVERWRITE", "false").strip().lower() in {"1", "true", "yes"}


@router.post("/sync/khata-balances")
async def sync_khata_batch(
    payload: dict = Body(...),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db),
):
    """Sync khata balances from the mobile app.

    A client balance is never written over the server balance blindly:
      * new customers are created with an opening-balance ledger entry;
      * existing customers need ``previous_balance`` (the balance the client last
        saw). If it still matches, the difference is applied as an ADJUSTMENT
        ledger row; if not, the item is returned in ``conflicts``.
    ``KHATA_SYNC_ALLOW_LEGACY_OVERWRITE=true`` re-enables overwrite for clients
    that cannot send ``previous_balance`` yet (the ledger row is still written).
    """
    try:
        khata_data = _sync_items(payload, MAX_SYNC_ITEMS)
        synced_count = 0
        duplicate_count = 0
        conflicts = []
        batch_key = clean_key(_batch_key(payload, idempotency_key))

        for index, k_item in enumerate(khata_data):
            customer_phone = k_item.get('customer_phone')
            if not customer_phone:
                continue
            new_balance = to_decimal(k_item.get('balance'), "balance").quantize(_MONEY)

            khata = db.query(KhataBalance).filter(
                KhataBalance.customer_phone == customer_phone,
                KhataBalance.shop_id == user_id,
            ).with_for_update().first()

            raw_key = clean_key(k_item.get("idempotency_key")) or (f"{batch_key}:{index}" if batch_key else None)

            is_new = khata is None
            if is_new:
                khata = KhataBalance(
                    shop_id=user_id,
                    customer_phone=customer_phone,
                    customer_name=k_item.get('customer_name', 'Unknown'),
                    khata_balance=Decimal("0"),
                )
                db.add(khata)
                db.flush()
                current = Decimal("0")
            else:
                current = Decimal(str(khata.khata_balance or 0)).quantize(_MONEY)

            scoped_key = None
            if raw_key:
                import hashlib
                scoped_key = "sync-khata:" + hashlib.sha256(
                    f"{user_id}:{khata.id}:{raw_key}".encode("utf-8")
                ).hexdigest()
                sync_payload_hash = fingerprint(customer_phone, new_balance, k_item.get("previous_balance"))
                sync_reference = f"SYNC-{khata.id}:{sync_payload_hash}"
                existing_sync = db.query(KhataHistory).filter(
                    KhataHistory.idempotency_key == scoped_key
                ).first()
                if existing_sync:
                    if existing_sync.reference_id != sync_reference:
                        raise HTTPException(status_code=409, detail="Khata idempotency key was reused with a different balance payload.")
                    duplicate_count += 1
                    continue
            else:
                sync_reference = f"SYNC-{khata.id}"

            if new_balance == current:
                continue

            if not is_new:
                previous = k_item.get("previous_balance")
                if previous is not None:
                    prev_dec = to_decimal(previous, "previous_balance", allow_negative=True).quantize(_MONEY)
                    if prev_dec != current:
                        conflicts.append({
                            "customer_phone": customer_phone,
                            "server_balance": float(current),
                            "client_previous_balance": float(prev_dec),
                            "reason": "balance_changed_on_server",
                        })
                        continue
                elif not _legacy_khata_overwrite_allowed():
                    conflicts.append({
                        "customer_phone": customer_phone,
                        "server_balance": float(current),
                        "reason": "previous_balance_required",
                    })
                    continue

            delta = new_balance - current
            khata.khata_balance = new_balance
            khata.last_transaction = utc_now_naive()
            db.add(KhataHistory(
                khata_id=khata.id,
                transaction_type="ADJUSTMENT",
                amount=abs(delta),
                reference_id=sync_reference,
                description=f"App sync adjustment {'+' if delta > 0 else '-'}{abs(delta)} (balance {current} -> {new_balance})"[:200],
                idempotency_key=scoped_key,
            ))
            synced_count += 1

        db.commit()
        return {
            "status": "partial" if conflicts else "success",
            "synced_count": synced_count,
            "skipped_duplicates": duplicate_count,
            "conflicts": conflicts,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        _SYNC_LOG.exception("Khata sync failed")
        raise HTTPException(status_code=500, detail="Khata sync failed. Please try again.")


@router.post("/sync/expenses")
async def sync_expenses_batch(
    payload: dict = Body(...),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db),
):
    """Bulk sync expenses from mobile app - retry-safe."""
    try:
        expenses_data = _sync_items(payload, MAX_SYNC_ITEMS)
        keyer = ItemKeyer("expense", _batch_key(payload, idempotency_key))
        synced_count = 0
        duplicate_count = 0

        for index, exp in enumerate(expenses_data):
            amount = to_decimal(exp.get('amount'), "amount")
            if amount <= 0:
                raise HTTPException(status_code=400, detail="expense amount must be greater than zero.")
            expense_date = _parse_iso_date(exp.get('date'), "date")
            category = str(exp.get('category', 'Supplies'))[:50]
            description = str(exp.get('description', ''))[:200]

            key = keyer.key_for(exp, index, expense_date, category, amount, description)
            exists = db.query(ShopExpense).filter(
                ShopExpense.shop_id == user_id, ShopExpense.idempotency_key == key
            ).first()
            if exists:
                _assert_expense_replay_matches(exists, expense_date, category, amount, description)
                duplicate_count += 1
                continue
            try:
                with db.begin_nested():
                    db.add(ShopExpense(
                        shop_id=user_id,
                        category=category,
                        amount=amount,
                        description=description,
                        expense_date=expense_date,
                        idempotency_key=key,
                    ))
                    db.flush()
                synced_count += 1
            except IntegrityError:
                existing = db.query(ShopExpense).filter(
                    ShopExpense.shop_id == user_id,
                    ShopExpense.idempotency_key == key,
                ).first()
                if existing is None:
                    raise
                _assert_expense_replay_matches(existing, expense_date, category, amount, description)
                duplicate_count += 1

        db.commit()
        return {
            "status": "success",
            "synced_count": synced_count,
            "skipped_duplicates": duplicate_count,
            "legacy_fingerprint_dedupe": keyer.used_legacy_fallback,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        _SYNC_LOG.exception("Expenses sync failed")
        raise HTTPException(status_code=500, detail="Expenses sync failed. Please try again.")


# ==========================================
# CHUNKED SYNC - handles massive offline vaults
# ==========================================


@router.post("/sync/invoices/chunked")
async def sync_invoices_chunked(
    payload: dict = Body(...),
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Chunked invoice sync - safe for large offline vaults.

    Send chunks of up to 100 invoices with a stable ``sync_id``, a 0-based
    ``chunk_index``, ``total_chunks`` and (recommended) ``checksum`` =
    sha256 of the canonical JSON of ``data`` (sorted keys, compact separators).
    Each accepted chunk stores a receipt; ``is_complete`` is true only when
    receipts exist for every chunk index.
    """
    from models import SyncChunkReceipt
    try:
        chunk = _sync_items(payload, MAX_CHUNK_ITEMS)
        try:
            chunk_index = int(payload.get('chunk_index', 0))
            total_chunks = int(payload.get('total_chunks', 1))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="chunk_index and total_chunks must be integers.")
        if total_chunks < 1 or total_chunks > 10_000 or not (0 <= chunk_index < total_chunks):
            raise HTTPException(status_code=400, detail="chunk_index must be within 0..total_chunks-1.")

        checksum = canonical_checksum(chunk)
        client_checksum = payload.get("checksum")
        if client_checksum is not None and str(client_checksum).lower() != checksum:
            raise HTTPException(status_code=422, detail="Chunk checksum mismatch; resend the chunk.")

        sync_id = clean_key(payload.get("sync_id"))
        receipts_enabled = sync_id is not None
        if receipts_enabled:
            prior_sync = db.query(SyncChunkReceipt).filter(
                SyncChunkReceipt.shop_id == user_id, SyncChunkReceipt.sync_id == sync_id
            ).first()
            if prior_sync and prior_sync.total_chunks != total_chunks:
                raise HTTPException(status_code=409, detail="total_chunks cannot change within one sync_id.")
            receipt = db.query(SyncChunkReceipt).filter(
                SyncChunkReceipt.shop_id == user_id,
                SyncChunkReceipt.sync_id == sync_id,
                SyncChunkReceipt.chunk_index == chunk_index,
            ).first()
            if receipt:
                if receipt.checksum != checksum or receipt.total_chunks != total_chunks:
                    raise HTTPException(status_code=409, detail="This chunk index was already accepted with different content.")
                received = db.query(SyncChunkReceipt).filter(
                    SyncChunkReceipt.shop_id == user_id, SyncChunkReceipt.sync_id == sync_id
                ).count()
                return {
                    "status": "success",
                    "chunk_index": chunk_index,
                    "total_chunks": total_chunks,
                    "synced_count": 0,
                    "skipped_duplicates": 0,
                    "accepted_item_count": receipt.item_count,
                    "conflicts": [],
                    "already_received": True,
                    "chunks_received": received,
                    "is_complete": received >= total_chunks,
                }

        synced_count = 0
        skipped_count = 0
        conflicts = []
        conflict_details = []
        for inv in chunk:
            outcome = _sync_invoice_outcome(db, user_id, inv)
            if outcome == "created":
                synced_count += 1
            elif outcome == "duplicate":
                skipped_count += 1
            else:
                invoice_number = str(inv.get("invoice_number"))
                conflicts.append(invoice_number)
                reason = (
                    "invoice_payment_state_mismatch_use_payment_write"
                    if outcome == "payment_conflict"
                    else "invoice_payload_mismatch"
                )
                conflict_details.append({"invoice_number": invoice_number, "reason": reason})

        chunks_received = None
        if receipts_enabled and not conflicts:
            db.add(SyncChunkReceipt(
                shop_id=user_id, sync_id=sync_id, chunk_index=chunk_index,
                total_chunks=total_chunks, item_count=len(chunk), checksum=checksum,
            ))
        db.commit()
        if receipts_enabled:
            chunks_received = db.query(SyncChunkReceipt).filter(
                SyncChunkReceipt.shop_id == user_id, SyncChunkReceipt.sync_id == sync_id
            ).count()

        return {
            "status": "partial" if conflicts else "success",
            "chunk_index": chunk_index,
            "total_chunks": total_chunks,
            "synced_count": synced_count,
            "skipped_duplicates": skipped_count,
            "conflicts": conflicts,
            "conflict_details": conflict_details,
            "checksum": checksum,
            "receipts": receipts_enabled,
            "chunks_received": chunks_received,
            # With receipts this is proven; without a sync_id it is only index arithmetic.
            "is_complete": bool(receipts_enabled and not conflicts and chunks_received >= total_chunks),
            "completion_verifiable": receipts_enabled,
        }
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Chunk is being processed concurrently; retry shortly.")
    except Exception:
        db.rollback()
        _SYNC_LOG.exception("Chunked sync failed")
        raise HTTPException(status_code=500, detail="Chunked sync failed. Please try again.")


# ==========================================
# SOFT DELETE ENDPOINTS
# ==========================================

@router.delete("/products/{product_id}")
def soft_delete_product(product_id: int, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Soft-delete a product (marks it inactive, preserves history on all old invoices)"""
    product = db.query(Product).filter(
        Product.id == product_id,
        Product.user_id == user_id,
        Product.is_active.is_(True),
    ).with_for_update().first()
    if not product:
        raise HTTPException(status_code=404, detail="Active product not found")
    product.is_active = False
    event = append_sync_event(db, {
        "event_id": str(uuid4()),
        "type": "inventory.changed",
        "shop_id": int(user_id),
        "change": "product_archived",
        "product_id": int(product.id),
    })
    db.commit()
    publish_realtime_event(event)
    return {"status": "success", "message": f"Product '{product.product_name}' archived. Historical invoices preserved."}


@router.delete("/customers/{customer_id}")
def soft_delete_customer(customer_id: int, user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Soft-delete a customer (archives them, preserves all their invoice history)"""
    from models import Customer
    customer = db.query(Customer).filter(Customer.id == customer_id, Customer.user_id == user_id).first()
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    customer.is_active = False
    db.commit()
    return {"status": "success", "message": f"Customer '{customer.customer_name}' archived. All Khata and invoice history preserved."}
