"""
🎁 GIFT CARDS & 🧾 GST API — AI Shop Pro Enterprise Backend
Covers:
  - Issue Digital Gift Cards
  - Validate & Redeem Gift Cards
  - Aggregate invoices for GSTR-1 JSON export
"""

from typing import Optional, List
from datetime import date, datetime, timezone
from decimal import Decimal
import json

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from db import get_db
from models import GiftCard, GiftCardRedemption, GiftCardStatus, Invoice, ShopProfile
from security import owner_only, worker_or_owner, sanitize_input, resolve_shop_id

router = APIRouter(tags=["GST & Gift Cards"])

# =====================
# GIFT CARDS
# =====================
class GiftCardCreate(BaseModel):
    card_code: str = Field(..., min_length=6, max_length=20)
    initial_balance: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    issued_to: Optional[str] = None
    expiry_date: Optional[date] = None

class GiftCardRedeem(BaseModel):
    card_code: str = Field(..., min_length=6, max_length=50)
    amount_to_deduct: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    idempotency_key: str = Field(..., min_length=8, max_length=128)

@router.post("/gift-cards", tags=["Gift Cards"])
def issue_gift_card(
    data: GiftCardCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Issue a new digital gift card"""
    shop_id = resolve_shop_id(current_user)
    code = sanitize_input(data.card_code, "card_code")

    existing = db.query(GiftCard).filter(GiftCard.card_code == code).first()
    if existing:
        raise HTTPException(status_code=409, detail="Card code already exists.")

    gc = GiftCard(
        shop_id=shop_id,
        card_code=code,
        initial_balance=data.initial_balance,
        current_balance=data.initial_balance,
        issued_to=sanitize_input(data.issued_to or "", "issued_to"),
        expiry_date=data.expiry_date,
    )
    db.add(gc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Card code already exists.")
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Unable to issue gift card right now.")

    return {"message": "Gift card issued successfully.", "card_code": code, "balance": float(data.initial_balance)}


@router.post("/gift-cards/redeem", tags=["Gift Cards"])
def redeem_gift_card(
    data: GiftCardRedeem,
    db: Session = Depends(get_db),
    current_user: dict = Depends(worker_or_owner),
):
    """Redeem a gift card exactly once per shop/idempotency key."""
    shop_id = resolve_shop_id(current_user)
    code = sanitize_input(data.card_code, "card_code")
    idempotency_key = data.idempotency_key.strip()
    amount = data.amount_to_deduct.quantize(Decimal("0.01"))

    def duplicate_response(record):
        card = db.query(GiftCard).filter(
            GiftCard.id == record.gift_card_id,
            GiftCard.shop_id == shop_id,
        ).first()
        if (
            card is None
            or card.card_code != code
            or Decimal(str(record.amount)).quantize(Decimal("0.01")) != amount
        ):
            raise HTTPException(
                status_code=409,
                detail="Idempotency key was already used for a different gift-card redemption.",
            )
        return {
            "message": "Gift-card redemption already processed.",
            "remaining_balance": float(record.balance_after),
            "duplicate": True,
        }

    existing = db.query(GiftCardRedemption).filter(
        GiftCardRedemption.shop_id == shop_id,
        GiftCardRedemption.idempotency_key == idempotency_key,
    ).first()
    if existing:
        return duplicate_response(existing)

    gc = db.query(GiftCard).filter(
        GiftCard.shop_id == shop_id,
        GiftCard.card_code == code,
        GiftCard.is_active.is_(True),
    ).with_for_update().first()

    if not gc:
        raise HTTPException(status_code=404, detail="Invalid or inactive gift card.")

    # Recheck after locking the card. This handles simultaneous retries using
    # the same idempotency key before either request acquired the card lock.
    existing = db.query(GiftCardRedemption).filter(
        GiftCardRedemption.shop_id == shop_id,
        GiftCardRedemption.idempotency_key == idempotency_key,
    ).first()
    if existing:
        return duplicate_response(existing)

    if gc.expiry_date and gc.expiry_date < date.today():
        raise HTTPException(status_code=400, detail="Gift card has expired.")

    balance_before = Decimal(str(gc.current_balance or 0)).quantize(Decimal("0.01"))
    if amount > balance_before:
        raise HTTPException(
            status_code=400,
            detail=f"Insufficient balance. Only ₹{balance_before:.2f} available.",
        )

    balance_after = balance_before - amount
    gc.current_balance = balance_after
    if balance_after == Decimal("0.00"):
        gc.is_active = False
        gc.status = GiftCardStatus.REDEEMED

    db.add(GiftCardRedemption(
        shop_id=shop_id,
        gift_card_id=gc.id,
        idempotency_key=idempotency_key,
        amount=amount,
        balance_before=balance_before,
        balance_after=balance_after,
    ))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(GiftCardRedemption).filter(
            GiftCardRedemption.shop_id == shop_id,
            GiftCardRedemption.idempotency_key == idempotency_key,
        ).first()
        if existing:
            return duplicate_response(existing)
        raise HTTPException(status_code=409, detail="Conflicting gift-card redemption. Retry with a new key.")
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Gift-card redemption could not be completed. Please retry.")

    return {
        "message": f"Successfully deducted ₹{amount:.2f}",
        "remaining_balance": float(balance_after),
        "duplicate": False,
    }


# =====================
# GST EXPORT
# =====================
@router.get("/gst/export-gstr1", tags=["GST"])
def export_gstr1(
    month: Optional[int] = Query(None, ge=1, le=12),
    year: Optional[int] = Query(None, ge=2000),
    db: Session = Depends(get_db),
    current_user: dict = Depends(owner_only),
):
    """Fail closed until records contain the data required for an accurate GSTR-1."""
    shop_id = int(current_user["user_id"])
    if month is None:
        month = datetime.now().month
    if year is None:
        year = datetime.now().year

    profile = db.query(ShopProfile).filter(ShopProfile.shop_id == shop_id).first()
    if not profile or not profile.gst_number:
        raise HTTPException(
            status_code=400,
            detail="Configure the shop GSTIN before requesting a GST export.",
        )

    # Invoice currently stores only aggregate subtotal/tax. It has no invoice-
    # line tax rate, IGST/CGST/SGST split, recipient GSTIN, or place-of-supply
    # snapshot. Never invent Maharashtra/18% values or present this as a filing.
    raise HTTPException(
        status_code=409,
        detail={
            "code": "GST_EXPORT_DATA_INCOMPLETE",
            "filing_ready": False,
            "period": f"{month:02d}/{year}",
            "message": (
                "Filing-ready GSTR-1 export is disabled because invoice records "
                "do not yet store recipient GSTIN, place of supply, and invoice-line "
                "GST rate and tax-component breakdown. The previous export used "
                "hardcoded state and rate values and must not be filed."
            ),
            "required_fields": [
                "recipient_gstin",
                "place_of_supply_state_code",
                "invoice_line_tax_rate",
                "igst_amount",
                "cgst_amount",
                "sgst_or_utgst_amount",
            ],
        },
    )
