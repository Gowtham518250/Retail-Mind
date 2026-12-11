"""Explicit retirement responses for the former in-memory QR bill API.

The old implementation kept bills in process memory, generated localhost QR
URLs, and rendered product text as HTML. Keep its routes discoverable for
legacy clients without restoring the unsafe/non-durable implementation.
"""
from fastapi import APIRouter, HTTPException

router = APIRouter()


def _legacy_bill_gone():
    raise HTTPException(
        status_code=410,
        detail=(
            "This legacy temporary QR bill endpoint has been retired. "
            "Create and sync invoices through /api/invoices instead."
        ),
    )


@router.post("/Generate/Bill")
async def retired_generate_bill():
    return _legacy_bill_gone()


@router.get("/scan/{bill_id}")
async def retired_scan_bill(bill_id: str):
    return _legacy_bill_gone()


@router.get("/qr/{bill_id}")
async def retired_qr_bill(bill_id: str):
    return _legacy_bill_gone()
