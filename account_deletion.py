"""Permanent owner account deletion for Retail Mind."""
import html
import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import MetaData, String, or_, select
from sqlalchemy.orm import Session

from db import get_db
from security import owner_only
from subscription_billing import _shop_id, cancel_subscription

router = APIRouter()
logger = logging.getLogger(__name__)

_OWNER_COLUMNS = ("user_id", "shop_id", "shopkeeper_id")
_TERMINAL_SUBSCRIPTION_STATES = {
    "CANCELLED", "CANCELED", "COMPLETED", "EXPIRED", "PAYMENT_FAILED"
}


def delete_shop_data(db: Session, owner_id: int) -> None:
    """Delete rows owned by one shop, including FK descendants, in caller transaction."""
    schema = MetaData()
    schema.reflect(bind=db.connection())
    users = schema.tables.get("user_details")
    if users is None or "id" not in users.c:
        raise RuntimeError("Required user_details.id table was not found")

    # The production table is workers (not worker). Worker records are owned
    # through workers.shopkeeper_id; they are not user_details login rows.
    owned = {users.name: users.c.id == owner_id}
    for table in schema.sorted_tables:
        if table.name == users.name:
            continue
        conditions = []
        for fk in table.foreign_keys:
            parent = fk.column.table.name
            if parent in owned:
                conditions.append(
                    fk.parent.in_(select(fk.column).where(owned[parent]))
                )
        for column_name in _OWNER_COLUMNS:
            column = table.c.get(column_name)
            if column is not None and not column.foreign_keys:
                value = str(owner_id) if isinstance(column.type, String) else owner_id
                conditions.append(column == value)
        if conditions:
            owned[table.name] = or_(*conditions)

    # Delete child tables before parents. The operation remains transactional.
    for table in reversed(schema.sorted_tables):
        predicate = owned.get(table.name)
        if predicate is not None:
            db.execute(table.delete().where(predicate))


@router.delete("/api/auth/account")
async def delete_account(
    db: Session = Depends(get_db),
    owner: dict = Depends(owner_only),
):
    shop_id = _shop_id(owner)
    try:
        mandates = db.execute(
            __import__("sqlalchemy").text(
                "SELECT id, status FROM rm_shop_subscriptions "
                "WHERE shop_id=:shop AND cashfree_subscription_id IS NOT NULL "
                "AND COALESCE(cancel_at_period_end, FALSE)=FALSE"
            ),
            {"shop": shop_id},
        ).mappings().all()

        # Cancel external mandates before deleting local account data. If a
        # provider cancellation fails, retain the account and report the error.
        for mandate in mandates:
            if str(mandate["status"] or "").upper() not in _TERMINAL_SUBSCRIPTION_STATES:
                await cancel_subscription(int(mandate["id"]), db, owner)

        delete_shop_data(db, int(shop_id))
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("Account deletion failed for shop %s", shop_id)
        raise HTTPException(
            status_code=500,
            detail="The account could not be deleted. Please contact support.",
        ) from exc

    return {"success": True, "message": "Your account and shop data were deleted."}


@router.get("/account-deletion", response_class=HTMLResponse, include_in_schema=False)
def account_deletion_page():
    email = html.escape(os.getenv("SUPPORT_EMAIL", "").strip())
    contact = (
        f"<p>Without the app: email <a href='mailto:{email}'>{email}</a> "
        "from your registered address and request account deletion.</p>"
        if email else
        "<p>Without the app, contact Retail Mind support and request account deletion.</p>"
    )
    return (
        "<!doctype html><html><head><meta name='viewport' "
        "content='width=device-width, initial-scale=1'><title>Delete your Retail Mind account</title>"
        "</head><body><h1>Delete your Retail Mind account</h1>"
        "<p>In the app, sign in as the shop owner, open Shop Profile, and select "
        "<b>Delete Account Permanently</b>.</p>"
        f"{contact}<p>Deletion removes your shop account and associated shop data, "
        "including staff records, products, sales, khata and attendance records.</p>"
        "</body></html>"
    )
