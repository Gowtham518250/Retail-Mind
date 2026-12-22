"""
Daily Report Service (Feature 16)
Generate daily WhatsApp reports with revenue, expenses, profit, top product
"""


import logging
from sqlalchemy.orm import Session
from models import DailyReport, Invoice, InvoiceLineItem, InvoiceStatus, Payment, Product, ShopExpense
from sqlalchemy import func
from sales_recognition import recognized_invoice_filters
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fastapi import HTTPException


from zoneinfo import ZoneInfo

_REPORT_TZ = ZoneInfo("Asia/Kolkata")


def _local_business_date() -> date:
    """India business date, not the server's (likely UTC on Render) date."""
    return datetime.now(_REPORT_TZ).date()


def _weekly_report_range(end_date: date = None) -> tuple[date, date]:
    """Return exactly seven inclusive business dates ending on the chosen day."""
    last_day = end_date or _local_business_date()
    return last_day - timedelta(days=6), last_day


def _report_quantity(value) -> Decimal:
    """Keep fractional sold-quantity precision when persisting and returning reports."""
    return Decimal(str(value or 0)).quantize(Decimal("0.001"))


class ReportService:
    
    @staticmethod
    def generate_daily_report(db: Session, user_id: int, report_date: date = None) -> dict:
        """Generate daily report for WhatsApp"""
        if report_date is None:
            report_date = _local_business_date()
        
        # Check if report already exists
        existing_report = db.query(DailyReport).filter_by(
            user_id=user_id,
            report_date=report_date
        ).first()
        
        # Refresh from source ledgers on every read, including past business dates.
        # This makes late offline syncs and delayed payments visible in the closeout.
        
        # Calculate metrics
        
        # Accrual revenue includes credit invoices on the invoice date. Cancelled invoices are excluded.
        invoices = db.query(Invoice).filter(
            Invoice.user_id == user_id,
            Invoice.invoice_date == report_date,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            *recognized_invoice_filters(),
        ).all()
        total_revenue = sum(
            (Decimal(str(inv.total_amount or 0)) for inv in invoices),
            Decimal("0"),
        )
        bill_count = len(invoices)

        # Collections are calculated on the actual payment date, not invoice date.
        local_start = datetime.combine(report_date, datetime.min.time(), tzinfo=_REPORT_TZ)
        local_end = local_start + timedelta(days=1)
        start_utc = local_start.astimezone(timezone.utc).replace(tzinfo=None)
        end_utc = local_end.astimezone(timezone.utc).replace(tzinfo=None)
        payments = db.query(Payment).join(Invoice, Payment.invoice_id == Invoice.id).filter(
            Invoice.user_id == user_id,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            Payment.payment_date >= start_utc,
            Payment.payment_date < end_utc,
        ).all()

        cash_collected = Decimal("0.00")
        upi_collected = Decimal("0.00")
        card_collected = Decimal("0.00")
        transfer_collected = Decimal("0.00")
        cheque_collected = Decimal("0.00")
        upi_verified_collected = Decimal("0.00")
        upi_unverified_collected = Decimal("0.00")
        for payment in payments:
            method = getattr(payment.payment_method, "value", payment.payment_method)
            method = str(method or "").upper()
            verification = str(getattr(payment, "verification_status", "OWNER_RECORDED") or "OWNER_RECORDED").upper()
            amount = Decimal(str(payment.amount or 0))
            if method == "CASH":
                cash_collected += amount
            elif method == "ONLINE":
                upi_collected += amount
                if verification == "PROVIDER_VERIFIED":
                    upi_verified_collected += amount
                else:
                    upi_unverified_collected += amount
            elif method == "TRANSFER":
                transfer_collected += amount
            elif method == "CHEQUE":
                cheque_collected += amount
            elif method == "CARD":
                card_collected += amount

        # Reconcile each invoice created on this business date against its
        # payment ledger. Legacy paid_amount values without matching Payment
        # rows remain visible as unmatched receipts instead of disappearing.
        invoice_ids = [invoice.id for invoice in invoices]
        payment_totals_by_invoice = {}
        if invoice_ids:
            payment_totals = (
                db.query(Payment.invoice_id, func.coalesce(func.sum(Payment.amount), 0))
                .filter(Payment.invoice_id.in_(invoice_ids))
                .group_by(Payment.invoice_id)
                .all()
            )
            payment_totals_by_invoice = {
                int(invoice_id): Decimal(str(total or 0))
                for invoice_id, total in payment_totals
            }

        credit_outstanding = Decimal("0.00")
        unmatched_receipts = Decimal("0.00")
        payment_ledger_overage = Decimal("0.00")
        for invoice in invoices:
            total = Decimal(str(invoice.total_amount or 0))
            paid = Decimal(str(invoice.paid_amount or 0))
            credit_outstanding += max(Decimal("0.00"), total - paid)
            ledger_paid = payment_totals_by_invoice.get(invoice.id, Decimal("0.00"))
            difference = paid - ledger_paid
            if difference > Decimal("0.01"):
                unmatched_receipts += difference
            elif difference < Decimal("-0.01"):
                payment_ledger_overage += abs(difference)

        # Recorded expenses are not complete COGS. This is revenue less recorded
        # operating expenses, not final net profit.
        expense_rows = db.query(ShopExpense).filter(
            ShopExpense.shop_id == user_id,
            ShopExpense.expense_date == report_date,
        ).all()
        cancelled_invoice_numbers = {
            row[0] for row in db.query(Invoice.invoice_number).filter(
                Invoice.user_id == user_id,
                Invoice.status == InvoiceStatus.CANCELLED,
            ).all()
        }
        # Retain voided sale-loss expenses for audit, but exclude them from
        # the operating result because their underlying bill was voided.
        total_expenses = sum(
            (
                Decimal(str(expense.amount or 0))
                for expense in expense_rows
                if not (
                    str(expense.category or "").upper() == "SALE_LOSS"
                    and expense.reference_id in cancelled_invoice_numbers
                )
            ),
            Decimal("0.00"),
        )
        total_profit = total_revenue - total_expenses

        # 3. Top product (by quantity sold). Invoice lines are the sales
        # source of truth; stock movements record physical deduction and can
        # legitimately be smaller for completed offline sales with shortages.
        # Keep this report aligned with revenue recognition and invoice date.
        top_products = db.query(
            Product.product_name,
            func.sum(InvoiceLineItem.quantity).label("qty")
        ).join(
            InvoiceLineItem,
            InvoiceLineItem.product_id == Product.id,
        ).join(
            Invoice,
            Invoice.id == InvoiceLineItem.invoice_id,
        ).filter(
            Product.user_id == user_id,
            Invoice.user_id == user_id,
            Invoice.invoice_date == report_date,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            InvoiceLineItem.product_id.isnot(None),
            *recognized_invoice_filters(),
        ).group_by(Product.product_name).order_by(
            func.sum(InvoiceLineItem.quantity).desc()
        ).first()
        
        top_product_name = top_products[0] if top_products else "N/A"
        top_product_qty = _report_quantity(top_products[1]) if top_products else Decimal("0.000")
        
        # Create the report, or refresh today's row in place: the day is still
        # open, so freezing the first call's numbers would under-report it.
        report = existing_report or DailyReport(user_id=user_id, report_date=report_date)
        report.total_revenue = total_revenue
        report.total_expenses = total_expenses
        report.total_profit = total_profit
        report.bill_count = bill_count
        report.top_product_name = top_product_name
        report.top_product_qty = top_product_qty
        report.cash_collected = cash_collected
        report.upi_collected = upi_collected
        report.card_collected = card_collected
        report.transfer_collected = transfer_collected
        report.cheque_collected = cheque_collected
        report.upi_verified_collected = upi_verified_collected
        report.upi_unverified_collected = upi_unverified_collected
        report.credit_outstanding = credit_outstanding
        report.unmatched_receipts = unmatched_receipts
        report.payment_ledger_overage = payment_ledger_overage
        if existing_report is None:
            db.add(report)
        try:
            db.commit()
        except Exception as e:
            db.rollback()
            logging.getLogger(__name__).exception('Failed to save daily report')
            raise HTTPException(status_code=500, detail="Failed to save daily report. Please try again.")
        
        return {
            "report_id": report.id,
            "report_date": report.report_date.isoformat(),
            "total_revenue": float(total_revenue),
            "total_expenses": float(total_expenses),
            "total_profit": float(total_profit),
            "profit_basis": "sales revenue less recorded expenses; excludes unrecorded cost of goods sold",
            "profit_is_complete": False,
            "bill_count": bill_count,
            "top_product": top_product_name,
            "top_product_qty": float(top_product_qty),
            "cash": float(cash_collected),
            "upi": float(upi_collected),
            "upi_provider_verified": float(upi_verified_collected),
            "upi_owner_reported": float(upi_unverified_collected),
            "card": float(card_collected),
            "bank_transfer": float(transfer_collected),
            "cheque": float(cheque_collected),
            "total_collected": float(cash_collected + upi_collected + card_collected + transfer_collected + cheque_collected),
            "credit_outstanding": float(credit_outstanding),
            "unmatched_receipts": float(unmatched_receipts),
            "payment_ledger_overage": float(payment_ledger_overage),
            "reconciliation_status": (
                "REVIEW_REQUIRED"
                if unmatched_receipts > Decimal("0.01") or payment_ledger_overage > Decimal("0.01") or upi_unverified_collected > Decimal("0.01")
                else "BALANCED"
            ),
            "whatsapp_sent": bool(report.whatsapp_sent),
        }
    
    @staticmethod
    def get_report(db: Session, report_id: int) -> dict:
        """Get specific daily report"""
        report = db.query(DailyReport).filter_by(id=report_id).first()
        
        if not report:
            return {"error": "Report not found"}
        
        return {
            "report_id": report.id,
            "report_date": report.report_date.isoformat(),
            "total_revenue": float(report.total_revenue),
            "total_expenses": float(report.total_expenses),
            "total_profit": float(report.total_profit),
            "profit_basis": "sales revenue less recorded expenses; excludes unrecorded cost of goods sold",
            "profit_is_complete": False,
            "bill_count": report.bill_count,
            "top_product": report.top_product_name,
            "top_product_qty": float(report.top_product_qty or 0),
            "cash": float(report.cash_collected or 0),
            "upi": float(report.upi_collected or 0),
            "upi_provider_verified": float(report.upi_verified_collected or 0),
            "upi_owner_reported": float(report.upi_unverified_collected or 0),
            "card": float(report.card_collected or 0),
            "bank_transfer": float(report.transfer_collected or 0),
            "cheque": float(report.cheque_collected or 0),
            "total_collected": float(
                (report.cash_collected or 0)
                + (report.upi_collected or 0)
                + (report.card_collected or 0)
                + (report.transfer_collected or 0)
                + (report.cheque_collected or 0)
            ),
            "credit_outstanding": float(report.credit_outstanding or 0),
            "unmatched_receipts": float(report.unmatched_receipts or 0),
            "payment_ledger_overage": float(report.payment_ledger_overage or 0),
            "reconciliation_status": (
                "REVIEW_REQUIRED"
                if Decimal(str(report.unmatched_receipts or 0)) > Decimal("0.01")
                or Decimal(str(report.payment_ledger_overage or 0)) > Decimal("0.01")
                or Decimal(str(report.upi_unverified_collected or 0)) > Decimal("0.01")
                else "BALANCED"
            ),
            "whatsapp_sent": report.whatsapp_sent
        }
    
    @staticmethod
    def format_whatsapp_message(report: dict, shop_name: str) -> str:
        """Format report as WhatsApp message"""
        g = report.get
        top_quantity = Decimal(str(g("top_product_qty", 0) or 0))
        top_quantity_text = format(top_quantity.normalize(), "f")
        message = f"""📊 Daily Report - {g('report_date', '')}
{shop_name}

💰 Revenue: ₹{float(g('total_revenue', 0) or 0):.2f}
📦 Expenses: ₹{float(g('total_expenses', 0) or 0):.2f}
✅ Profit before unrecorded stock costs: ₹{float(g('total_profit', 0) or 0):.2f}

📈 Bills: {g('bill_count', 0) or 0}
⭐ Top Product: {g('top_product', 'N/A') or 'N/A'} ({top_quantity_text} sold)

💵 Cash: ₹{float(g('cash', 0) or 0):.2f}
📱 UPI: ₹{float(g('upi', 0) or 0):.2f} (provider verified: ₹{float(g('upi_provider_verified', 0) or 0):.2f}; owner reported: ₹{float(g('upi_owner_reported', 0) or 0):.2f})
🏧 Card: ₹{float(g('card', 0) or 0):.2f}
🏦 Bank transfer: ₹{float(g('bank_transfer', 0) or 0):.2f}
🧾 Cheque: ₹{float(g('cheque', 0) or 0):.2f}
📒 Credit outstanding on these bills: ₹{float(g('credit_outstanding', 0) or 0):.2f}
⚠️ Unmatched receipts: ₹{float(g('unmatched_receipts', 0) or 0):.2f}
⚠️ Payment ledger overage: ₹{float(g('payment_ledger_overage', 0) or 0):.2f}

Generated: {datetime.now(_REPORT_TZ).strftime('%I:%M %p')}"""
        
        return message
    
    @staticmethod
    def send_daily_report_whatsapp(db: Session, user_id: int, owner_phone: str) -> dict:
        """Send daily report to owner's WhatsApp"""
        report_data = ReportService.generate_daily_report(db, user_id)
        
        if "error" in report_data:
            return report_data
        
        report = db.query(DailyReport).filter_by(id=report_data["report_id"]).first()
        
        # FIX: was a hardcoded "Your Shop" placeholder regardless of the
        # actual shop's registered name - every owner's WhatsApp summary
        # said the same generic thing. Pull the real name from ShopProfile.
        from models import ShopProfile
        shop = db.query(ShopProfile).filter(ShopProfile.shop_id == user_id).first()
        shop_name = shop.shop_name if shop and shop.shop_name else "Your Shop"
        
        message = ReportService.format_whatsapp_message(report_data, shop_name)
        
        # Mark as sent
        report.whatsapp_sent = True
        report.whatsapp_sent_at = datetime.now()
        try:
            db.commit()
        except Exception as e:
            db.rollback()
            logging.getLogger(__name__).exception('Failed to mark report as sent')
            raise HTTPException(status_code=500, detail="Failed to mark report as sent. Please try again.")
        
        return {
            "status": "ready_to_send",
            "recipient": owner_phone,
            "message": message,
            "action": "Send this WhatsApp message to owner"
        }
    
    @staticmethod
    def get_weekly_reports(db: Session, user_id: int) -> list:
        """Get last 7 days of reports"""
        from datetime import timedelta
        start_date, end_date = _weekly_report_range()

        reports = db.query(DailyReport).filter(
            DailyReport.user_id == user_id,
            DailyReport.report_date >= start_date,
            DailyReport.report_date <= end_date,
        ).order_by(DailyReport.report_date.desc()).all()
        
        return [{
            "date": r.report_date.isoformat(),
            "revenue": float(r.total_revenue),
            "profit": float(r.total_profit),
            "bills": r.bill_count,
            "top_product": r.top_product_name
        } for r in reports]
    
    @staticmethod
    def get_monthly_summary(db: Session, user_id: int, year: int, month: int) -> dict:
        """Get monthly summary report"""
        from datetime import datetime as dt
        start_date = date(year, month, 1)
        if month == 12:
            end_date = date(year + 1, 1, 1)
        else:
            end_date = date(year, month + 1, 1)
        
        reports = db.query(DailyReport).filter(
            DailyReport.user_id == user_id,
            DailyReport.report_date >= start_date,
            DailyReport.report_date < end_date
        ).all()
        
        if not reports:
            return {"error": "No reports for this period"}
        
        total_revenue = sum(float(r.total_revenue) for r in reports)
        total_profit = sum(float(r.total_profit) for r in reports)
        total_bills = sum(r.bill_count for r in reports)
        avg_daily_revenue = total_revenue / len(reports) if reports else 0
        
        return {
            "period": f"{month}/{year}",
            "total_revenue": total_revenue,
            "total_profit": total_profit,
            "total_bills": total_bills,
            "avg_daily_revenue": avg_daily_revenue,
            "days_with_sales": len(reports),
            "profit_margin": (total_profit / total_revenue * 100) if total_revenue > 0 else 0
        }
    
    @staticmethod
    def schedule_daily_report(db: Session, user_id: int, owner_phone: str, 
                             scheduled_time: str = "18:00") -> dict:
        """
        Schedule daily report at specific time (e.g., 6 PM)
        Returns info for Flutter notification scheduling
        """
        return {
            "status": "scheduled",
            "scheduled_time": scheduled_time,
            "message": f"Daily report will be sent to {owner_phone} every day at {scheduled_time}",
            "action": "Use Flutter's flutter_local_notifications to schedule this"
        }
