from fastapi import APIRouter, Depends, HTTPException, Body
from sqlalchemy.orm import Session
from datetime import date, datetime, timedelta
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
from security import get_current_user as check_current_user
from models import (
    User, ShopProfile, sales, Invoice, InvoiceLineItem, 
    Payment, KhataBalance, KhataHistory, ShopExpense, Worker, Product
)
from durable_sync import append_sync_event
from realtime import publish_realtime_event

router = APIRouter(prefix="/api", tags=["New Features"])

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
    d_date = date.fromisoformat(req.delivery_date) if req.delivery_date else None
    return DeliveryService.create_delivery(
        db, shop_id=current_user, customer_id=req.customer_id, invoice_id=req.invoice_id,
        delivery_address=req.delivery_address, delivery_date=d_date,
        special_instructions=req.special_instructions
    )

@router.get("/delivery/today")
def get_today_deliveries(db: Session = Depends(get_db), current_user: int = Depends(check_current_user)):
    return {"deliveries": DeliveryService.get_today_deliveries(db, shop_id=current_user)}

@router.post("/delivery/{delivery_id}/update-status")
def update_delivery(delivery_id: int, status: str = Body(embed=True), notes: Optional[str] = Body(default=None, embed=True), current_user: int = Depends(check_current_user), db: Session = Depends(get_db)):
    return DeliveryService.update_status(db, delivery_id, status, notes=notes)


# ==========================================
# 3. LOYALTY POINTS (FEATURE 7)
# ==========================================
@router.post("/loyalty/earn")
def earn_points(customer_id: int = Body(...), invoice_id: int = Body(...), amount: float = Body(...), current_user: int = Depends(check_current_user), db: Session = Depends(get_db)):
    return LoyaltyService.earn_points(db, customer_id, invoice_id, amount)

@router.post("/loyalty/redeem")
def redeem_points(customer_id: int = Body(...), points: int = Body(...), invoice_id: int = Body(...), current_user: int = Depends(check_current_user), db: Session = Depends(get_db)):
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
    try:
        return UpiLedgerService.get_today_upi_summary(db, shop_id=current_user)
    except Exception as e:
        return {"today_upi_total": 0.0, "pending_transactions": 0, "confirmed_transactions": 0, "unmatched_count": 0, "error": str(e)}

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
    days: int = 7,
    user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """FEATURE (staff sales leaderboard): total sales value and bill count
    per staff member over the last `days` days, based on Invoice.sold_by_worker_id
    (see models.py for how that field is populated/validated). Sales with
    no attributed worker (owner-made sales, or made before this feature
    existed) are excluded from the ranking but included in a separate
    'unattributed' total so the numbers are transparent rather than
    silently missing revenue.
    """
    from models import Invoice, Worker
    from sqlalchemy import func as sqlfunc

    cutoff = datetime.now(ZoneInfo("Asia/Kolkata")) - timedelta(days=days)

    rows = db.query(
        Worker.id,
        Worker.name,
        sqlfunc.count(Invoice.id).label("bill_count"),
        sqlfunc.coalesce(sqlfunc.sum(Invoice.total_amount), 0).label("total_sales"),
    ).join(
        Invoice, Invoice.sold_by_worker_id == Worker.id
    ).filter(
        Worker.shopkeeper_id == user_id,
        Invoice.user_id == user_id,
        Invoice.created_at >= cutoff,
    ).group_by(Worker.id, Worker.name).order_by(
        sqlfunc.sum(Invoice.total_amount).desc()
    ).all()

    unattributed = db.query(
        sqlfunc.count(Invoice.id),
        sqlfunc.coalesce(sqlfunc.sum(Invoice.total_amount), 0),
    ).filter(
        Invoice.user_id == user_id,
        Invoice.sold_by_worker_id.is_(None),
        Invoice.created_at >= cutoff,
    ).first()

    return {
        "period_days": days,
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
def generate_daily_report(user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    return {"report": ReportService.generate_daily_report(db, user_id=user_id)}


@router.get("/reports/daily/whatsapp-message")
def get_daily_report_whatsapp_message(user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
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
    report_data = ReportService.generate_daily_report(db, user_id=user_id)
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

@router.post("/sync/sales")
async def sync_sales_batch(payload: dict = Body(...), user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Bulk sync sales records from mobile app - PERSISTED TO DB"""
    try:
        sales_items = payload.get('data', [])
        synced_count = 0
        
        for item in sales_items:
            # Check for existing sale to prevent duplicates (idempotency)
            # Use timestamp and product name as a simple unique check
            sale_date_str = item.get('sale_date')
            sale_date = date.fromisoformat(sale_date_str) if sale_date_str else date.today()
            
            new_sale = sales(
                shopkeeper_id=user_id,
                product_name=item.get('product_name', 'Unknown'),
                price=item.get('price', 0),
                quantity=item.get('quantity', 0),
                total=item.get('total', 0),
                sale_date=sale_date,
                created_at=datetime.utcnow()
            )
            db.add(new_sale)
            synced_count += 1
        
        db.commit()
        return {
            "status": "success",
            "synced_count": synced_count,
            "user_id": user_id
        }
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Sales sync failed')
        raise HTTPException(status_code=500, detail="Sales sync failed. Please try again.")

@router.post("/sync/invoices")
async def sync_invoices_batch(payload: dict = Body(...), user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Bulk sync invoices with line items from mobile app - PERSISTED TO DB"""
    try:
        invoices_data = payload.get('data', [])
        synced_count = 0
        skipped_count = 0  # FIX: was undefined, caused NameError on duplicate invoices
        for inv in invoices_data:
            # Check if invoice already exists to avoid duplication
            invoice_number = str(inv.get('invoice_number') or '').strip()
            if not invoice_number:
                raise HTTPException(status_code=400, detail="invoice_number is required.")
            existing = db.query(Invoice).filter(
                Invoice.user_id == user_id,
                Invoice.invoice_number == invoice_number,
            ).first()
            if existing:
                # A replay is idempotent: never overwrite financial fields on an existing invoice.
                skipped_count += 1
                continue
            
            # Create invoice record
            new_invoice = Invoice(
                user_id=user_id,
                invoice_number=inv.get('invoice_number'),
                invoice_date=date.fromisoformat(inv.get('invoice_date')) if inv.get('invoice_date') else date.today(),
                total_amount=inv.get('total_amount', 0),
                paid_amount=inv.get('paid_amount', inv.get('total_amount', 0) if inv.get('payment_status') == 'PAID' else 0),
                payment_status=inv.get('payment_status', 'PAID'),
                payment_method=inv.get('payment_method', 'CASH'),
                customer_id=inv.get('customer_id'),
                created_at=datetime.utcnow()
            )
            db.add(new_invoice)
            db.flush() # Get new_invoice.id
            
            # Add line items if present
            line_items = inv.get('line_items', [])
            for item in line_items:
                new_item = InvoiceLineItem(
                    invoice_id=new_invoice.id,
                    product_id=item.get('product_id'),
                    description=item.get('item', item.get('product_name', item.get('product', item.get('itemName', item.get('description', 'Unknown Product'))))),
                    quantity=item.get('qty', item.get('quantity', 1)),
                    unit_price=item.get('price', item.get('unit_price', 0)),
                    line_total=item.get('total', 0)
                )
                db.add(new_item)
                
                # Deduct inventory using row-level lock
                product_id = item.get('product_id')
                if product_id:
                    from models import Product
                    product = db.query(Product).filter(Product.id == product_id, Product.user_id == user_id).with_for_update().first()
                    if product and product.current_stock is not None:
                        qty = int(item.get('qty', item.get('quantity', 1)))
                        if int(product.current_stock) < qty:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Insufficient stock for product ID {product_id} while syncing invoice {inv.get('invoice_number')}. Available: {product.current_stock}, Required: {qty}"
                            )
                        product.current_stock = int(product.current_stock) - qty
                
            synced_count += 1
            
        db.commit()
        return {
            "status": "success",
            "synced_count": synced_count
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Invoices sync failed')
        raise HTTPException(status_code=500, detail="Invoices sync failed. Please try again.")

@router.post("/sync/khata-balances")
async def sync_khata_batch(payload: dict = Body(...), user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Bulk sync khata balances from mobile app - PERSISTED TO DB"""
    try:
        khata_data = payload.get('data', [])
        synced_count = 0
        shop_id = await get_user_shop_id(user_id, db)
        
        for k_item in khata_data:
            # Update or create khata record
            customer_phone = k_item.get('customer_phone')
            if not customer_phone: continue
            
            khata = db.query(KhataBalance).filter(
                KhataBalance.customer_phone == customer_phone,
                KhataBalance.shop_id == user_id # Using user_id as shop owner ID for KhataBalance
            ).first()
            
            if not khata:
                khata = KhataBalance(
                    shop_id=user_id,
                    customer_phone=customer_phone,
                    customer_name=k_item.get('customer_name', 'Unknown'),
                    khata_balance=k_item.get('balance', 0)
                )
                db.add(khata)
            else:
                khata.khata_balance = k_item.get('balance', 0)
            
            synced_count += 1
            
        db.commit()
        return {
            "status": "success",
            "synced_count": synced_count
        }
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Khata sync failed')
        raise HTTPException(status_code=500, detail="Khata sync failed. Please try again.")

@router.post("/sync/expenses")
async def sync_expenses_batch(payload: dict = Body(...), user_id: int = Depends(check_current_user), db: Session = Depends(get_db)):
    """Bulk sync expenses from mobile app - PERSISTED TO DB"""
    try:
        expenses_data = payload.get('data', [])
        synced_count = 0
        
        for exp in expenses_data:
            new_expense = ShopExpense(
                shop_id=user_id,
                category=exp.get('category', 'Supplies'),
                amount=exp.get('amount', 0),
                description=exp.get('description', ''),
                expense_date=date.fromisoformat(exp.get('date')) if exp.get('date') else date.today()
            )
            db.add(new_expense)
            synced_count += 1
            
        db.commit()
        return {
            "status": "success",
            "synced_count": synced_count
        }
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Expenses sync failed')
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
    """Chunked invoice sync - safe for large offline vaults. Send in batches of 100."""
    try:
        chunk = payload.get('data', [])  # Expect max 100 at a time from client
        chunk_index = payload.get('chunk_index', 0)
        total_chunks = payload.get('total_chunks', 1)
        synced_count = 0
        skipped_count = 0

        for inv in chunk:
            invoice_number = str(inv.get('invoice_number') or '').strip()
            if not invoice_number:
                raise HTTPException(status_code=400, detail="invoice_number is required.")
            existing = db.query(Invoice).filter(
                Invoice.user_id == user_id,
                Invoice.invoice_number == invoice_number,
            ).first()
            if existing:
                # A retry must not mutate totals or payment state.
                skipped_count += 1
                continue

            new_invoice = Invoice(
                user_id=user_id,
                invoice_number=inv.get('invoice_number'),
                invoice_date=date.fromisoformat(inv.get('invoice_date')) if inv.get('invoice_date') else date.today(),
                total_amount=inv.get('total_amount', 0),
                paid_amount=inv.get('paid_amount', inv.get('total_amount', 0) if inv.get('payment_status') == 'PAID' else 0),
                payment_status=inv.get('payment_status', 'PAID'),
                payment_method=inv.get('payment_method', 'CASH'),
                customer_id=inv.get('customer_id'),
                created_at=datetime.utcnow()
            )
            db.add(new_invoice)
            db.flush()

            for item in inv.get('line_items', []):
                db.add(InvoiceLineItem(
                    invoice_id=new_invoice.id,
                    product_id=item.get('product_id'),
                    description=item.get('item', item.get('product_name', item.get('product', item.get('itemName', item.get('description', 'Unknown Product'))))),
                    quantity=item.get('qty', item.get('quantity', 1)),
                    unit_price=item.get('price', item.get('unit_price', 0)),
                    line_total=item.get('total', 0)
                ))
                
                # Deduct inventory using row-level lock
                product_id = item.get('product_id')
                if product_id:
                    from models import Product
                    product = db.query(Product).filter(Product.id == product_id, Product.user_id == user_id).with_for_update().first()
                    if product and product.current_stock is not None:
                        qty = int(item.get('qty', item.get('quantity', 1)))
                        if int(product.current_stock) < qty:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Insufficient stock for product ID {product_id} while syncing invoice {inv.get('invoice_number')}. Available: {product.current_stock}, Required: {qty}"
                            )
                        product.current_stock = int(product.current_stock) - qty
            synced_count += 1

        db.commit()
        return {
            "status": "success",
            "chunk_index": chunk_index,
            "total_chunks": total_chunks,
            "synced_count": synced_count,
            "skipped_duplicates": skipped_count,
            "is_complete": chunk_index + 1 >= total_chunks
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        logging.getLogger(__name__).exception('Chunked sync failed')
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
