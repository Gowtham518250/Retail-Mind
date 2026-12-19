"""Tenant-scoped, allowlisted Retail Mind agent tools.

Tools use the authenticated owner ID supplied by the API layer. The model never
supplies a shop/user ID and has no database, SQL, filesystem, shell, or HTTP tool.
"""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .preview_policy import preview_expires_at, preview_ttl_seconds

from models import (
    AgentPendingAction,
    AgentToolExecution,
    Attendance,
    Customer,
    FlashSale,
    Invoice,
    InvoiceLineItem,
    PaymentStatus,
    OnlineOrder,
    Payment,
    Product,
    Worker,
    InvoiceStatus,
)

IST = ZoneInfo("Asia/Kolkata")
MAX_TOOL_CALLS_PER_TURN = 5
MAX_DATE_RANGE_DAYS = 180


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InventorySearchArgs(ToolArgs):
    query: str = Field(default="", max_length=100)


class CustomerSearchArgs(ToolArgs):
    query: str = Field(min_length=2, max_length=100)


class SalesSummaryArgs(ToolArgs):
    start_date: Optional[date] = None
    end_date: Optional[date] = None


class ReorderSuggestionsArgs(ToolArgs):
    lookback_days: int = Field(default=30, ge=7, le=90)
    cover_days: int = Field(default=14, ge=3, le=60)
    limit: int = Field(default=10, ge=1, le=25)


class QueryBusinessDataArgs(ToolArgs):
    question: str = Field(..., min_length=2, max_length=400)


class AttendanceSummaryArgs(ToolArgs):
    attendance_date: Optional[date] = None


class OrderSummaryArgs(ToolArgs):
    status: Optional[str] = Field(default=None, max_length=24)


class KhataPaymentPreviewArgs(ToolArgs):
    invoice_id: int = Field(..., gt=0)
    amount: Decimal = Field(..., gt=0, le=Decimal("100000000"))
    payment_method: Literal["CASH", "UPI", "CARD", "TRANSFER"] = "CASH"


class OrderTransitionPreviewArgs(ToolArgs):
    order_id: int = Field(..., gt=0)
    action: Literal["ACCEPT", "DISPATCH", "REJECT"]


class KhataLedgerMovementArgs(ToolArgs):
    operation: Literal["CREDIT", "REPAYMENT"]
    customer_phone: Optional[str] = Field(default=None, pattern=r"^[6-9]\d{9}$")
    amount: Decimal = Field(..., gt=0, le=Decimal("100000000"))
    customer_name: Optional[str] = Field(default=None, max_length=100)
    description: Optional[str] = Field(default=None, max_length=180)

    @model_validator(mode="after")
    def require_customer_identity(self):
        if not self.customer_phone and not str(self.customer_name or "").strip():
            raise ValueError("Provide a customer name or phone number")
        return self


class AttendanceRecordPreviewArgs(ToolArgs):
    worker_id: int = Field(..., gt=0)
    attendance_date: date
    status: Literal["PRESENT", "ABSENT", "LEAVE", "HALF_DAY", "LATE"]
    notes: Optional[str] = Field(default=None, max_length=500)


class CreateWorkerArgs(ToolArgs):
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    salary: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("99999999.99"))
    phone: Optional[str] = Field(default=None, max_length=20)
    address: Optional[str] = Field(default=None, max_length=250)
    assigned_work: Optional[str] = Field(default=None, max_length=200)
    position: Optional[str] = Field(default="Staff", max_length=100)


class InventoryStockMovementArgs(ToolArgs):
    product_id: int = Field(..., gt=0)
    movement_type: Literal["IN", "OUT", "ADJUSTMENT"]
    # For ADJUSTMENT this is the target on-hand quantity; IN/OUT use a delta.
    quantity: Decimal = Field(..., ge=0, le=Decimal("100000000"))
    reason: Optional[str] = Field(default=None, max_length=180)




class InvoiceUpdateArgs(ToolArgs):
    invoice_id: int = Field(..., gt=0)
    customer_name: Optional[str] = Field(default=None, max_length=100)
    customer_phone: Optional[str] = Field(default=None, max_length=20)
    notes: Optional[str] = Field(default=None, max_length=500)
    status: Optional[Literal["DRAFT", "ISSUED", "CONFIRMED"]] = None


class InvoiceCancelArgs(ToolArgs):
    invoice_id: int = Field(..., gt=0)
    reason: Optional[str] = Field(default=None, max_length=200)


class CreateProductArgs(ToolArgs):
    product_name: str = Field(..., min_length=1, max_length=120)
    unit_price: Decimal = Field(..., gt=0, le=Decimal("10000000"))
    purchase_price: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("10000000"))
    current_stock: Optional[Decimal] = Field(default=Decimal("0"), ge=0, le=Decimal("100000000"))
    min_stock: Optional[Decimal] = Field(default=Decimal("5"), ge=0, le=Decimal("1000000"))
    unit: Optional[str] = Field(default="pcs", max_length=20)
    category: Optional[str] = Field(default="General", max_length=60)
    sku: Optional[str] = Field(default=None, max_length=40)


class UpdateProductArgs(ToolArgs):
    product_id: int = Field(..., gt=0)
    product_name: Optional[str] = Field(default=None, max_length=120)
    unit_price: Optional[Decimal] = Field(default=None, gt=0, le=Decimal("10000000"))
    purchase_price: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("10000000"))
    min_stock: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("1000000"))
    unit: Optional[str] = Field(default=None, max_length=20)
    category: Optional[str] = Field(default=None, max_length=60)


class DeleteProductArgs(ToolArgs):
    product_id: int = Field(..., gt=0)


class CreateCustomerArgs(ToolArgs):
    customer_name: str = Field(..., min_length=1, max_length=100)
    phone: str = Field(..., min_length=10, max_length=20)
    email: Optional[str] = Field(default=None, max_length=120)
    address: Optional[str] = Field(default=None, max_length=250)


class UpdateCustomerArgs(ToolArgs):
    customer_id: int = Field(..., gt=0)
    customer_name: Optional[str] = Field(default=None, max_length=100)
    phone: Optional[str] = Field(default=None, max_length=20)
    email: Optional[str] = Field(default=None, max_length=120)
    address: Optional[str] = Field(default=None, max_length=250)


class PurchaseOrderItemArg(ToolArgs):
    product_id: Optional[int] = Field(default=None, gt=0)
    product_name: str = Field(..., min_length=1, max_length=120)
    quantity: Decimal = Field(..., gt=0, le=Decimal("100000"))
    unit_cost: Decimal = Field(..., gt=0, le=Decimal("10000000"))


class CreatePurchaseOrderArgs(ToolArgs):
    supplier_name: str = Field(..., min_length=1, max_length=100)
    items: list[PurchaseOrderItemArg] = Field(..., min_length=1, max_length=30)
    expected_delivery: Optional[str] = Field(default=None, max_length=10)


class ReceivePurchaseOrderArgs(ToolArgs):
    purchase_order_id: int = Field(..., gt=0)


class CancelPurchaseOrderArgs(ToolArgs):
    purchase_order_id: int = Field(..., gt=0)


class CreateExpenseArgs(ToolArgs):
    category: str = Field(..., min_length=1, max_length=60)
    amount: Decimal = Field(..., gt=0, le=Decimal("100000000"))
    description: Optional[str] = Field(default=None, max_length=250)
    payment_method: Literal["CASH", "UPI", "CARD", "TRANSFER", "BANK"] = "CASH"
    expense_date: Optional[str] = Field(default=None, max_length=10)


class MultiActionStepArg(ToolArgs):
    workflow: Literal[
        "create_invoice",
        "invoice_payment",
        "khata_ledger",
        "inventory_stock",
        "create_expense",
        "create_product",
        "update_product",
        "create_customer",
    ]
    values: dict[str, Any] = Field(default_factory=dict)
    items: list[dict[str, Any]] = Field(default_factory=list)


class MultiActionPlanArgs(ToolArgs):
    steps: list[MultiActionStepArg] = Field(..., min_length=2, max_length=8)


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "search_inventory",
            "description": "Search active products and stock in the authenticated shop. An empty query returns low-stock products.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "maxLength": 100}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_customers",
            "description": "Find active CRM customers by name or Indian mobile number in the authenticated shop.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 100}},
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sales_summary",
            "description": "Summarize billed amount, received amount, outstanding balance and invoice count for an inclusive date range. Defaults to the last 7 days.",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {"type": "string", "format": "date"},
                    "end_date": {"type": "string", "format": "date"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_reorder_suggestions",
            "description": "Read-only restock advisor. Ranks active products that are out of stock, low on stock, or likely to run out soon using this shop's recent invoice sales. Provides suggested quantity and estimated purchase cost; it never changes stock or creates a purchase order.",
            "parameters": {
                "type": "object",
                "properties": {
                    "lookback_days": {"type": "integer", "minimum": 7, "maximum": 90},
                    "cover_days": {"type": "integer", "minimum": 3, "maximum": 60},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_business_data",
            "description": "Run a verified, read-only Retail Mind analytics query for profit, top-selling products, items sold, day-over-day comparison, worker payroll estimates, customer overpayments/receivables, or custom sales/expense/stock breakdowns scoped to this shop.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "minLength": 2, "maxLength": 400},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_shop_workers",
            "description": "List the authenticated shop's workers with ID, name, position and status so the assistant can resolve an employee without guessing. Does not return salary, PIN, phone or address.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_create_worker",
            "description": "Prepare a shop-scoped owner-confirmed worker creation preview. The worker name and monthly salary are required before confirmation; if either is missing, the app shows an editable draft rather than guessing. Phone, address, assigned work and position are optional. A 4-digit attendance PIN is collected separately in the secure owner confirmation form, never in AI tool arguments or chat.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 2, "maxLength": 100},
                    "salary": {"type": "number", "minimum": 0, "maximum": 99999999.99},
                    "phone": {"type": "string", "maxLength": 20},
                    "address": {"type": "string", "maxLength": 250},
                    "assigned_work": {"type": "string", "maxLength": 200},
                    "position": {"type": "string", "maxLength": 100}
                },
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_attendance_summary",
            "description": "Summarize employee attendance for one date in the authenticated shop. Defaults to today in India Standard Time.",
            "parameters": {
                "type": "object",
                "properties": {"attendance_date": {"type": "string", "format": "date"}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_khata_summary",
            "description": "Read outstanding Khata balances for the authenticated shop. This tool does not add credit or record repayments.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_online_order_summary",
            "description": "Read counts and recent order statuses for the authenticated shop. This tool does not accept, reject, dispatch or cancel orders.",
            "parameters": {
                "type": "object",
                "properties": {"status": {"type": "string", "maxLength": 24}},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_bill_from_current_message",
            "description": "Prepare a draft bill from the latest owner message, using recent owner-authored conversation context only to resolve follow-up references. The existing voice-billing parser remains authoritative for spoken names, quantities and prices. It never creates an invoice or deducts stock. It takes no arguments.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_invoice_payment",
            "description": "Prepare an owner-confirmed payment entry for one specific unpaid/part-paid invoice. It never records the payment until the owner confirms the exact preview.",
            "parameters": {
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "minimum": 1},
                    "amount": {"type": "number", "exclusiveMinimum": 0, "maximum": 100000000},
                    "payment_method": {"type": "string", "enum": ["CASH", "UPI", "CARD", "TRANSFER"]},
                },
                "required": ["invoice_id", "amount"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_online_order_transition",
            "description": "Prepare an owner-confirmed preview to ACCEPT, DISPATCH or REJECT one online order. DELIVERY is excluded because it requires the customer's OTP; cancellation/refunds are not enabled.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "integer", "minimum": 1},
                    "action": {"type": "string", "enum": ["ACCEPT", "DISPATCH", "REJECT"]},
                },
                "required": ["order_id", "action"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_inventory_stock_movement",
            "description": "Prepare an owner-confirmed stock movement for an active product in the authenticated shop. IN adds stock, OUT removes stock, ADJUSTMENT sets the target on-hand quantity. Requires exact product ID and quantity; no stock changes until owner confirmation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "integer", "minimum": 1},
                    "movement_type": {"type": "string", "enum": ["IN", "OUT", "ADJUSTMENT"]},
                    "quantity": {"type": "number", "minimum": 0, "maximum": 100000000},
                    "reason": {"type": "string", "maxLength": 180}
                },
                "required": ["product_id", "movement_type", "quantity"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_attendance_record",
            "description": "Prepare an owner-confirmed daily attendance correction for one worker. Requires worker ID, exact date and status. Check-in/out times and working hours are preserved; no write occurs until confirmation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "worker_id": {"type": "integer", "minimum": 1},
                    "attendance_date": {"type": "string", "format": "date"},
                    "status": {"type": "string", "enum": ["PRESENT", "ABSENT", "LEAVE", "HALF_DAY", "LATE"]},
                    "notes": {"type": "string", "maxLength": 500}
                },
                "required": ["worker_id", "attendance_date", "status"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_khata_ledger_movement",
            "description": "Prepare an owner-confirmed Khata credit or repayment preview for a customer in the authenticated shop. Resolve one exact customer name or 10-digit phone; if the user speaks both a name and phone, always pass both. Never omit an explicitly spoken customer name. If a phone is not linked to a named Khata or CRM customer and no spoken name can be extracted, ask for the name instead of using a generic placeholder. If a name is ambiguous, ask for more details. A new CREDIT can create a name-only Khata account. A REPAYMENT requires an existing account. Never writes until owner confirms in Retail Mind.",
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": ["CREDIT", "REPAYMENT"]},
                    "customer_phone": {"type": "string", "pattern": "^[6-9]\\d{9}$"},
                    "amount": {"type": "number", "exclusiveMinimum": 0, "maximum": 100000000},
                    "customer_name": {"type": "string", "maxLength": 100},
                    "description": {"type": "string", "maxLength": 180}
                },
                "required": ["operation", "amount"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_invoice_update",
            "description": "Prepare an owner-confirmed invoice update preview (customer name, phone, notes, or status). Never writes until confirmed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "minimum": 1},
                    "customer_name": {"type": "string", "maxLength": 100},
                    "customer_phone": {"type": "string", "maxLength": 20},
                    "notes": {"type": "string", "maxLength": 500},
                    "status": {"type": "string", "enum": ["DRAFT", "ISSUED", "CONFIRMED"]}
                },
                "required": ["invoice_id"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_invoice_cancellation",
            "description": "Prepare an owner-confirmed invoice cancellation preview that reverses stock and income on confirmation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "invoice_id": {"type": "integer", "minimum": 1},
                    "reason": {"type": "string", "maxLength": 200}
                },
                "required": ["invoice_id"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_create_product",
            "description": "Prepare an owner-confirmed preview to add a new product to the shop catalogue.",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_name": {"type": "string", "maxLength": 120},
                    "unit_price": {"type": "number", "exclusiveMinimum": 0},
                    "purchase_price": {"type": "number", "minimum": 0},
                    "current_stock": {"type": "number", "minimum": 0},
                    "min_stock": {"type": "number", "minimum": 0},
                    "unit": {"type": "string", "maxLength": 20},
                    "category": {"type": "string", "maxLength": 60},
                    "sku": {"type": "string", "maxLength": 40}
                },
                "required": ["product_name", "unit_price"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_update_product",
            "description": "Prepare an owner-confirmed preview to update a product selling price, purchase price, name, unit, or category.",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "integer", "minimum": 1},
                    "product_name": {"type": "string", "maxLength": 120},
                    "unit_price": {"type": "number", "exclusiveMinimum": 0},
                    "purchase_price": {"type": "number", "minimum": 0},
                    "min_stock": {"type": "number", "minimum": 0},
                    "unit": {"type": "string", "maxLength": 20},
                    "category": {"type": "string", "maxLength": 60}
                },
                "required": ["product_id"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_delete_product",
            "description": "Prepare an owner-confirmed preview to archive an active product from the catalogue.",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "integer", "minimum": 1}
                },
                "required": ["product_id"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_create_customer",
            "description": "Prepare an owner-confirmed preview to create a new shop customer.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {"type": "string", "maxLength": 100},
                    "phone": {"type": "string", "maxLength": 20},
                    "email": {"type": "string", "maxLength": 120},
                    "address": {"type": "string", "maxLength": 250}
                },
                "required": ["customer_name", "phone"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_update_customer",
            "description": "Prepare an owner-confirmed preview to update an existing shop customer.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_id": {"type": "integer", "minimum": 1},
                    "customer_name": {"type": "string", "maxLength": 100},
                    "phone": {"type": "string", "maxLength": 20},
                    "email": {"type": "string", "maxLength": 120},
                    "address": {"type": "string", "maxLength": 250}
                },
                "required": ["customer_id"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_create_purchase_order",
            "description": "Prepare an owner-confirmed purchase order preview for a supplier.",
            "parameters": {
                "type": "object",
                "properties": {
                    "supplier_name": {"type": "string", "maxLength": 100},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "product_id": {"type": "integer", "minimum": 1},
                                "product_name": {"type": "string", "maxLength": 120},
                                "quantity": {"type": "number", "exclusiveMinimum": 0},
                                "unit_cost": {"type": "number", "exclusiveMinimum": 0}
                            },
                            "required": ["product_name", "quantity", "unit_cost"]
                        }
                    },
                    "expected_delivery": {"type": "string", "maxLength": 10}
                },
                "required": ["supplier_name", "items"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_receive_purchase_order",
            "description": "Prepare an owner-confirmed preview to receive a purchase order and update inventory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "purchase_order_id": {"type": "integer", "minimum": 1}
                },
                "required": ["purchase_order_id"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_cancel_purchase_order",
            "description": "Prepare an owner-confirmed preview to cancel an open purchase order.",
            "parameters": {
                "type": "object",
                "properties": {
                    "purchase_order_id": {"type": "integer", "minimum": 1}
                },
                "required": ["purchase_order_id"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_create_expense",
            "description": "Prepare an owner-confirmed preview to record a shop expense.",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "maxLength": 60},
                    "amount": {"type": "number", "exclusiveMinimum": 0},
                    "description": {"type": "string", "maxLength": 250},
                    "payment_method": {"type": "string", "enum": ["CASH", "UPI", "CARD", "TRANSFER", "BANK"]},
                    "expense_date": {"type": "string", "maxLength": 10}
                },
                "required": ["category", "amount"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "prepare_multi_action_plan",
            "description": "Prepare an owner-confirmed combined multi-step action plan (for example: create invoice, record payment, and update Khata) executed atomically in one transaction.",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 8,
                        "items": {
                            "type": "object",
                            "properties": {
                                "workflow": {"type": "string"},
                                "values": {"type": "object"},
                                "items": {"type": "array"}
                            },
                            "required": ["workflow"]
                        }
                    }
                },
                "required": ["steps"],
                "additionalProperties": False
            }
        }
    }
]


_INDIAN_MOBILE_RE = re.compile(
    r"(?<!\d)(?:\+?\s*91[ \t().-]*)?([6-9](?:[ \t().-]*\d){9})(?!\d)"
)


def _extract_indian_mobile(value: str) -> Optional[str]:
    """Extract a formatted Indian mobile number and return its canonical 10 digits."""
    for match in _INDIAN_MOBILE_RE.finditer(str(value or "")):
        digits = re.sub(r"\D", "", match.group(1))
        if len(digits) == 10 and re.fullmatch(r"[6-9]\d{9}", digits):
            return digits
    return None


_COMMON_NON_CUSTOMER_WORDS = {
    "customer", "cash customer", "a customer", "item", "items", "product", "products",
    "order", "orders", "rice", "milk", "sugar", "oil", "ghee", "bread", "egg", "eggs",
    "tea", "coffee", "water", "flour", "atta", "dal", "salt", "soap", "shampoo",
}


_BILL_DEBT_ACTION_PATTERN = (
    r"(?:borrow(?:ed|ing)?|barrow(?:ed|ing)?|owe|owes|owed|due|"
    r"outstanding|balance|pending|receivable)"
)


def _extract_bill_customer_name(value: str) -> Optional[str]:
    """Read a customer name only from explicit bill/customer identity wording."""
    text = " ".join(str(value or "").split())
    telugu_patterns = (
        r"([\u0C00-\u0C7F]+(?:\s+[\u0C00-\u0C7F]+){0,2})\s+అనే\s+కస్టమర్",
        r"కస్టమర్(?:\s+పేరు)?\s+([\u0C00-\u0C7F]+(?:\s+[\u0C00-\u0C7F]+){0,2})",
    )
    for pattern in telugu_patterns:
        match = re.search(pattern, text)
        if match:
            name = re.sub(r"\s+", " ", match.group(1)).strip()
            if 2 <= len(name) <= 100 and not re.search(r"\d", name):
                return name

    patterns = (
        r"\b(?:customer(?:\s+name)?\s*(?:is|:|-)\s*|customer\s+name\s+)([^,;()]{2,100}?)"
        rf"(?=\s*(?:\(|,|;|\b(?:phone|mobile|contact|number|amount|products?|items?)\b|(?:\band\s+)?{_BILL_DEBT_ACTION_PATTERN}\b|$))",
        r"\b(?:invoice|bill)\s+(?:for|to)\s+([^,;()]{2,100}?)"
        r"(?=\s*(?:\(\s*(?:phone|mobile|contact)\b|"
        rf"\b(?:phone|mobile|contact)\b|[,;]?\s+for\b|(?:\band\s+)?{_BILL_DEBT_ACTION_PATTERN}\b|$))",
    )
    for idx, pattern in enumerate(patterns):
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        name = re.sub(r"\s+", " ", match.group(1)).strip(" \t,;:.")
        name = re.sub(r"^(?:mr|mrs|ms|shri|sri)\.?\s+", "", name, flags=re.IGNORECASE)
        lowered = name.casefold()
        if (
            2 <= len(name) <= 100
            and not re.search(r"\d", name)
            and lowered not in _COMMON_NON_CUSTOMER_WORDS
            # Reject product-list phrases such as "rice and sugar" as customer names.
            and not (idx == 1 and any(token in _COMMON_NON_CUSTOMER_WORDS for token in lowered.split()))
            and not (idx == 1 and re.search(r"\b(?:kg|gram|grams|gm|litre|liters|liter|ml|pcs|piece|pieces|packet|packets|pack|box|bottle|dozen|rupees?|rs|qty|quantity|price)\b", lowered))
        ):
            return name
    return _extract_bill_customer_name_loose(text)


_NAME_TOKEN_RE = re.compile(r"[^\W\d_]+(?:['\u2019.-][^\W\d_]+)*\.?")
_LOOSE_NAME_STOPWORDS = frozenset({
    "a", "an", "the", "of", "with", "and", "for", "to", "from", "at", "in", "on", "by",
    "please", "new", "cash", "walk", "walkin", "customer", "client", "some", "one", "two",
    "three", "four", "five", "six", "seven", "eight", "nine", "ten", "half", "quarter",
    "phone", "mobile", "contact", "number", "no", "items", "item", "products", "product",
    "amount", "rs", "rupees", "rupee", "kg", "kgs", "gram", "grams", "gm", "g", "litre",
    "litres", "liter", "liters", "l", "ml", "pcs", "pc", "piece", "pieces", "packet",
    "packets", "pack", "box", "boxes", "bottle", "bottles", "dozen", "qty", "quantity",
    "price", "each", "per", "total", "due", "balance", "pending", "borrow", "borrowed",
    "owe", "owes", "owed", "outstanding", "receivable", "bill", "invoice", "banao", "bana",
    "do", "kar", "karo", "de", "dena", "ka", "ki", "ke", "liye", "naam", "se", "par", "pe",
    "aur", "sath", "saath", "sir", "madam", "ji", "bhai", "bhaiya", "is", "name", "named",
}) | frozenset(_COMMON_NON_CUSTOMER_WORDS)
_NAME_TITLE_RE = re.compile(r"^(?:mr|mrs|ms|miss|shri|sri|smt)\.?\s+", re.IGNORECASE)


def _clean_loose_name(tokens: list[str]) -> Optional[str]:
    name = _NAME_TITLE_RE.sub("", " ".join(tokens)).strip(" \t,;:.")
    if 2 <= len(name) <= 100 and not re.search(r"\d", name) \
            and name.casefold() not in _COMMON_NON_CUSTOMER_WORDS:
        return name
    return None


def _name_tokens_from_start(fragment: str) -> list[str]:
    """Take up to three name words; stop at digits, a comma or any non-name word."""
    tokens: list[str] = []
    for chunk in str(fragment or "").split():
        word = chunk.strip(",;:()[]\"'")
        if not word or re.search(r"\d", word) or not _NAME_TOKEN_RE.fullmatch(word):
            break
        if word.casefold().rstrip(".") in _LOOSE_NAME_STOPWORDS:
            break
        tokens.append(word)
        if len(tokens) == 3 or chunk[-1] in ",;":
            break
    return tokens


def _name_tokens_from_end(fragment: str) -> list[str]:
    tokens: list[str] = []
    for chunk in reversed(str(fragment or "").split()):
        word = chunk.strip(",;:()[]\"'")
        if not word or re.search(r"\d", word) or not _NAME_TOKEN_RE.fullmatch(word):
            break
        if word.casefold().rstrip(".") in _LOOSE_NAME_STOPWORDS:
            break
        tokens.insert(0, word)
        if len(tokens) == 3:
            break
    return tokens


_LOOSE_FOR_RE = re.compile(r"\b(?:invoice|bill)\s+(?:for|to)\s+(?P<rest>.+)", re.IGNORECASE)
_LOOSE_AFTER_VERB_RE = re.compile(
    r"\b(?:invoice|bill)\s+(?:banao|bana\s+do|karo|kar\s+do)\s+(?P<rest>.+)", re.IGNORECASE
)
_LOOSE_HINGLISH_RE = re.compile(
    r"(?P<pre>.+?)\s+(?:ka|ki|ke\s+liye|ke\s+naam\s+(?:se|par|pe))\s+(?:ek\s+)?(?:bill|invoice)\b",
    re.IGNORECASE,
)


def _extract_bill_customer_name_loose(text: str) -> Optional[str]:
    """Natural-speech fallback: "bill for Ramesh 2 kg rice", "Ramesh ka bill", ..."""
    for pattern in (_LOOSE_FOR_RE, _LOOSE_AFTER_VERB_RE):
        match = pattern.search(text)
        if match:
            name = _clean_loose_name(_name_tokens_from_start(match.group("rest")))
            if name:
                return name
    match = _LOOSE_HINGLISH_RE.search(text)
    if match:
        name = _clean_loose_name(_name_tokens_from_end(match.group("pre")))
        if name:
            return name
    return None


def _resolve_saved_customer(db: Session, shop_id: int, spoken: str) -> tuple[Optional[Any], str]:
    """Map a spoken name to exactly one saved customer.

    Tries the full spoken name, then shorter word prefixes (so "Suresh turmeric"
    resolves to "Suresh"), then a unique first-name/last-name match. A name that is
    not in the CRM is returned unchanged and nothing is guessed.
    """
    words = [w for w in str(spoken or "").split() if w]
    for size in range(len(words), 0, -1):
        candidate = " ".join(words[:size])
        rows = db.query(Customer).filter(
            Customer.user_id == shop_id,
            Customer.is_active.is_(True),
            func.lower(func.trim(Customer.customer_name)) == candidate.casefold(),
        ).limit(2).all()
        if len(rows) == 1:
            return rows[0], candidate
        if len(rows) > 1:
            return None, candidate
    first = words[0] if words else ""
    if len(first) >= 3:
        escaped = first.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = db.query(Customer).filter(
            Customer.user_id == shop_id,
            Customer.is_active.is_(True),
            Customer.customer_name.ilike(f"{escaped} %", escape="\\"),
        ).limit(2).all()
        if len(rows) == 1 and _customer_names_compatible(str(spoken), str(rows[0].customer_name or "")):
            return rows[0], str(rows[0].customer_name).strip()
    return None, str(spoken or "")


def _customer_names_compatible(provided: str, saved: str) -> bool:
    """Allow a first-name/full-name match, but never silently change identity."""
    left = " ".join(str(provided or "").casefold().split())
    right = " ".join(str(saved or "").casefold().split())
    return bool(
        left and right
        and (left == right or left.startswith(right + " ") or right.startswith(left + " "))
    )


def _strip_customer_identity_from_bill_text(
    value: str, customer_name: Optional[str] = None
) -> str:
    """Keep customer contact details out of product/quantity/price extraction."""
    text = _INDIAN_MOBILE_RE.sub(" ", str(value or ""))
    name = str(customer_name or "").strip()
    if name:
        escaped = re.escape(name)
        text = re.sub(
            rf"\b(?:(?:please\s+)?(?:create|make|prepare|generate)\s+)?(?:an?\s+)?(?:invoice|bill)\s+(?:for|to)\s+{escaped}"
            rf"(?=\s*(?:\(|\b(?:phone|mobile|contact)\b|[,;]?\s+for\b))",
            " ",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(
            rf"\b(?:customer(?:\s+name)?\s*(?:is|:|-)\s*|customer\s+name\s+){escaped}"
            rf"(?=\s*(?:\(|,|;|\b(?:phone|mobile|contact|number|amount|products?|items?)\b|(?:\band\s+)?{_BILL_DEBT_ACTION_PATTERN}\b|$))",
            " ",
            text,
            flags=re.IGNORECASE,
        )
    if name:
        escaped = re.escape(name)
        text = re.sub(rf"{escaped}\s+అనే\s+కస్టమర్", " ", text)
        text = re.sub(rf"కస్టమర్(?:\s+పేరు)?\s+{escaped}", " ", text)
        text = re.sub(
            rf"\b(?:(?:please\s+)?(?:create|make|prepare|generate|raise)\s+)?(?:an?\s+|ek\s+)?(?:new\s+)?"
            rf"(?:invoice|bill)\s+(?:for|to)\s+{escaped}\b\s*[,;]?",
            " ", text, flags=re.IGNORECASE,
        )
        text = re.sub(
            rf"\b{escaped}\s+(?:ji\s+)?(?:ka|ki|ke\s+liye|ke\s+naam\s+(?:se|par|pe))\b",
            " ", text, flags=re.IGNORECASE,
        )
    text = re.sub(r"\(\s*(?:phone|mobile|contact)\s*\)", " ", text, flags=re.IGNORECASE)
    # The number itself is already removed above; drop the orphaned label too
    # ("phone number") so it cannot leak into a product name.
    text = re.sub(
        r"\b(?:phone|mobile|contact)(?:\s+(?:number|no\.?))?\b\s*(?:is|:|-)?",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    # Leading command wording ("create a invoice with ...") is not item data.
    text = re.sub(
        r"^\s*(?:please\s+)?(?:create|make|prepare|generate)\s+(?:an?\s+)?(?:invoice|bill)\s*(?:with|for)?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"^\s*(?:for|to)\s+", "", text, flags=re.IGNORECASE)
    # Hinglish command wording ("bill banao", "invoice kar do") is not item data either.
    text = re.sub(
        r"\b(?:ek\s+)?(?:bill|invoice)\s+(?:banao|bana\s+do|karo|kar\s+do)\b",
        " ", text, flags=re.IGNORECASE,
    )
    return " ".join(text.split()).strip(" ,;.")


def _strip_receivable_amounts_from_bill_text(value: str) -> str:
    """Keep customer debt balances out of sale-line price extraction.

    Only remove amounts directly tied to debt/receivable language. Genuine
    product prices such as "Milk 2 kg at ₹50" remain untouched.
    """
    text = str(value or "")
    debt_terms = (
        rf"(?:బాకీ|అప్పు|{_BILL_DEBT_ACTION_PATTERN})"
    )
    # Amount first: "10,000 బాకీ", "₹10,000 due", "10,000 రూపాయలు బాకీ".
    text = re.sub(
        rf"(?:₹\s*)?\d[\d,]*(?:\.\d{{1,2}})?"
        rf"(?:\s*(?:రూ\.?|రూపాయలు?))?\s*{debt_terms}"
        rf"(?:\s*(?:ఉంది|ఉన్నాడు|ఉన్నది|ఉన్నారు|ఉన్నాయి))?",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    # Debt term first: "బాకీ 10,000", "owed ₹10,000", "due: 10000".
    text = re.sub(
        rf"(?:\b(?:and|also)\s+)?{debt_terms}\s*(?:(?:of|is|:|=)\s*)?"
        rf"(?:₹\s*)?\d[\d,]*(?:\.\d{{1,2}})?",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    return " ".join(text.split()).strip(" ,;.")


def _money(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid monetary value") from exc
    if not result.is_finite():
        raise ValueError("Invalid monetary value")
    return result.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _json_dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _record_tool_execution(
    db: Session,
    *,
    shop_id: int,
    conversation_id: Optional[str],
    request_id: str,
    tool_name: str,
    started_at: float,
    success: bool,
    error_code: Optional[str] = None,
) -> None:
    """Persist metadata only; do not log user text, arguments, phone or tool output."""
    db.add(
        AgentToolExecution(
            user_id=shop_id,
            conversation_id=conversation_id,
            request_id=request_id,
            tool_name=tool_name[:80],
            success=bool(success),
            error_code=(error_code or None),
            duration_ms=max(0, int((time.perf_counter() - started_at) * 1000)),
        )
    )


async def _query_business_data(db: Session, context: dict, args: QueryBusinessDataArgs) -> dict:
    """Delegate analytics questions to the tenant-scoped read-only query retrieval engine."""
    from query_retrival import VOICE_LANGUAGE_CODES, ask_query

    raw_lang = str(context.get("language_code") or "en").strip().lower().split("-", 1)[0]
    language_code = raw_lang if raw_lang in VOICE_LANGUAGE_CODES else "en"
    try:
        res = ask_query(
            query=args.question,
            language_code=language_code,
            db=db,
            user_id=int(context["shop_id"]),
        )
        if inspect.isawaitable(res):
            res = await res
    except HTTPException as exc:
        return {
            "success": False,
            "needs_clarification": True,
            "error_code": f"QUERY_{exc.status_code}",
            "message": str(exc.detail)[:300],
        }
    return {
        "success": True,
        "answer": str(res.get("answer") or res.get("message") or ""),
        "row_count": int(res.get("row_count") or 0),
        "results": list(res.get("results") or [])[:15],
        "has_more": bool(res.get("has_more", False)),
    }


def _inventory_search(db: Session, shop_id: int, args: InventorySearchArgs) -> dict:
    query = db.query(Product).filter(
        Product.user_id == shop_id,
        Product.is_active.is_(True),
    )
    term = args.query.strip()
    if term:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        query = query.filter(
            or_(
                Product.product_name.ilike(pattern, escape="\\"),
                Product.sku.ilike(pattern, escape="\\"),
                Product.category.ilike(pattern, escape="\\"),
            )
        )
    else:
        query = query.filter(Product.current_stock <= Product.min_stock)
    rows = query.order_by(Product.product_name.asc()).limit(10).all()
    return {
        "count": len(rows),
        "products": [
            {
                "product_id": int(row.id),
                "name": str(row.product_name or ""),
                "sku": str(row.sku or ""),
                "category": str(row.category or ""),
                "stock": float(row.current_stock or 0),
                "unit": str(row.unit or "pcs"),
                "unit_price": float(row.unit_price or 0),
                "low_stock": float(row.current_stock or 0) <= float(row.min_stock or 0),
            }
            for row in rows
        ],
    }


def _customer_search(db: Session, shop_id: int, args: CustomerSearchArgs) -> dict:
    term = args.query.strip()
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    rows = (
        db.query(Customer)
        .filter(
            Customer.user_id == shop_id,
            Customer.is_active.is_(True),
            or_(
                Customer.customer_name.ilike(pattern, escape="\\"),
                Customer.phone.ilike(pattern, escape="\\"),
            ),
        )
        .order_by(Customer.customer_name.asc())
        .limit(10)
        .all()
    )
    return {
        "count": len(rows),
        "customers": [
            {
                "customer_id": int(row.id),
                "name": str(row.customer_name or ""),
                "phone_last4": str(row.phone or "")[-4:],
            }
            for row in rows
        ],
    }


def _sales_summary(db: Session, shop_id: int, args: SalesSummaryArgs) -> dict:
    today = datetime.now(IST).date()
    end_day = args.end_date or today
    start_day = args.start_date or (end_day - timedelta(days=6))
    if end_day < start_day:
        raise ValueError("end_date must be on or after start_date")
    if (end_day - start_day).days > MAX_DATE_RANGE_DAYS:
        raise ValueError("Choose a date range of 180 days or less")
    row = (
        db.query(
            func.count(Invoice.id),
            func.coalesce(func.sum(Invoice.total_amount), 0),
            func.coalesce(func.sum(Invoice.paid_amount), 0),
        )
        .filter(
            Invoice.user_id == shop_id,
            Invoice.invoice_date >= start_day,
            Invoice.invoice_date <= end_day,
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
        )
        .one()
    )
    invoice_count = int(row[0] or 0)
    billed = _money(row[1] or 0)
    received = _money(row[2] or 0)
    return {
        "period": {"start": start_day.isoformat(), "end": end_day.isoformat()},
        "invoice_count": invoice_count,
        "billed_amount": float(billed),
        "received_amount": float(received),
        "outstanding_amount": float(max(Decimal("0"), billed - received)),
        "definition": "Billed amount uses qualifying invoices; received amount is their paid_amount. Cancelled and draft invoices are excluded.",
    }


_STOCK_QUANTUM = Decimal("0.001")
_URGENCY_RANK = {"OUT_OF_STOCK": 0, "CRITICAL": 1, "LOW": 2}


def _rank_reorder_candidates(
    products: list[dict],
    sold_quantity: dict[int, Decimal],
    *,
    lookback_days: int,
    cover_days: int,
    limit: int,
) -> list[dict]:
    """Pure ranking logic: which products need replenishment and how urgently."""
    ranked = []
    for item in products:
        stock = Decimal(str(item.get("current_stock") or 0))
        minimum = Decimal(str(item.get("min_stock") or 0))
        sold = max(Decimal("0"), Decimal(str(sold_quantity.get(item["product_id"], 0) or 0)))
        daily_rate = sold / Decimal(lookback_days)
        days_left = stock / daily_rate if daily_rate > 0 and stock > 0 else None

        if stock <= 0:
            urgency = "OUT_OF_STOCK"
        elif days_left is not None and days_left <= 3:
            urgency = "CRITICAL"
        elif stock <= minimum or (days_left is not None and days_left <= cover_days):
            urgency = "LOW"
        else:
            continue

        target = max(minimum, daily_rate * Decimal(cover_days))
        suggested = max(Decimal("0"), target - stock).quantize(
            _STOCK_QUANTUM, rounding=ROUND_HALF_UP
        )
        if suggested <= 0:
            continue

        purchase_price = item.get("purchase_price")
        estimated_cost = None
        if purchase_price is not None:
            cost = Decimal(str(purchase_price))
            # Product.purchase_price defaults to zero for legacy/unknown cost;
            # don't present that sentinel as a real ₹0 purchase estimate.
            if cost.is_finite() and cost > 0:
                estimated_cost = float(
                    (suggested * cost).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                )

        ranked.append({
            "product_id": int(item["product_id"]),
            "name": str(item.get("name") or "")[:100],
            "unit": str(item.get("unit") or "pcs")[:20],
            "urgency": urgency,
            "current_stock": float(stock),
            "min_stock": float(minimum),
            "sold_last_period": float(sold),
            "daily_sales_rate": float(daily_rate.quantize(_STOCK_QUANTUM, rounding=ROUND_HALF_UP)),
            "days_of_stock_left": (
                None if days_left is None
                else float(days_left.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
            ),
            "suggested_reorder_quantity": float(suggested),
            "estimated_cost": estimated_cost,
        })

    ranked.sort(key=lambda row: (
        _URGENCY_RANK[row["urgency"]],
        row["days_of_stock_left"] if row["days_of_stock_left"] is not None else float("inf"),
        row["name"].casefold(),
    ))
    return ranked[:limit]


def _reorder_suggestions(db: Session, shop_id: int, args: ReorderSuggestionsArgs) -> dict:
    """Calculate shop-only reorder advice from invoice line quantities."""
    today = datetime.now(IST).date()
    start_day = today - timedelta(days=args.lookback_days - 1)

    sold_rows = (
        db.query(
            InvoiceLineItem.product_id,
            func.coalesce(func.sum(InvoiceLineItem.quantity), 0),
        )
        .join(Invoice, Invoice.id == InvoiceLineItem.invoice_id)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.invoice_date >= start_day,
            Invoice.invoice_date <= today,
            or_(
                Invoice.status.is_(None),
                Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
            ),
            InvoiceLineItem.product_id.isnot(None),
        )
        .group_by(InvoiceLineItem.product_id)
        .all()
    )
    sold = {
        int(product_id): max(Decimal("0"), Decimal(str(quantity or 0)))
        for product_id, quantity in sold_rows
    }

    products = (
        db.query(Product)
        .filter(Product.user_id == shop_id, Product.is_active.is_(True))
        .all()
    )
    candidates = _rank_reorder_candidates(
        [
            {
                "product_id": int(product.id),
                "name": product.product_name,
                "unit": product.unit,
                "current_stock": product.current_stock,
                "min_stock": product.min_stock,
                "purchase_price": product.purchase_price,
            }
            for product in products
        ],
        sold,
        lookback_days=args.lookback_days,
        cover_days=args.cover_days,
        limit=args.limit,
    )
    total_cost = sum(
        (Decimal(str(row["estimated_cost"])) for row in candidates
         if row["estimated_cost"] is not None),
        Decimal("0.00"),
    )
    return {
        "period": {
            "start": start_day.isoformat(),
            "end": today.isoformat(),
            "lookback_days": args.lookback_days,
        },
        "cover_days": args.cover_days,
        "count": len(candidates),
        "suggestions": candidates,
        "estimated_total_cost": float(total_cost.quantize(Decimal("0.01"))),
        "definition": (
            "Daily rate is net invoiced quantity per day over the look-back window. "
            "Cancelled and draft invoices are excluded. Suggestions top stock up to "
            "the greater of minimum stock or the requested days of recent demand. "
            "Total estimated cost includes only products with a configured positive purchase price. "
            "Read-only: no purchase order or stock change is created."
        ),
    }


def _worker_directory(db: Session, shop_id: int) -> dict:
    rows = (
        db.query(Worker.id, Worker.name, Worker.position, Worker.status)
        .filter(Worker.shopkeeper_id == shop_id)
        .order_by(Worker.id.asc())
        .limit(250)
        .all()
    )
    return {
        "success": True,
        "workers": [
            {
                "worker_id": int(row.id),
                "name": str(row.name or "Worker")[:100],
                "position": str(row.position or "Staff")[:100],
                "status": str(row.status or "active")[:20],
            }
            for row in rows
        ],
        "count": len(rows),
        "note": "Shop-scoped worker directory. Salary, PIN, phone and address are intentionally excluded.",
    }


def _attendance_summary(db: Session, shop_id: int, args: AttendanceSummaryArgs) -> dict:
    target_date = args.attendance_date or datetime.now(IST).date()
    rows = (
        db.query(Attendance, Worker)
        .outerjoin(Worker, Attendance.worker_id == Worker.id)
        .filter(
            Attendance.employee_id == shop_id,
            Attendance.attendance_date == target_date,
            or_(Attendance.worker_id.is_(None), Worker.shopkeeper_id == shop_id),
        )
        .order_by(Attendance.id.asc())
        .limit(250)
        .all()
    )
    records = []
    for attendance, worker in rows:
        records.append(
            {
                "worker_id": int(worker.id) if worker else None,
                "name": str(worker.name if worker else "Owner"),
                "status": str(getattr(attendance.status, "value", attendance.status) or ""),
                "check_in": attendance.check_in_time.isoformat() if attendance.check_in_time else None,
                "check_out": attendance.check_out_time.isoformat() if attendance.check_out_time else None,
                "working_hours": float(attendance.working_hours or 0),
            }
        )
    counts: dict[str, int] = {}
    for item in records:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"date": target_date.isoformat(), "record_count": len(records), "status_counts": counts, "records": records}


def _khata_summary(db: Session, shop_id: int) -> dict:
    """Read pending receivables from the invoice-based /api/khata engine.

    The legacy KhataBalance ledger is a separate data store; it must not be
    blended into the newer invoice-derived pending-payments view.
    """
    today = datetime.now(IST).date()
    week_end = today + timedelta(days=7)
    invoices = (
        db.query(Invoice)
        .filter(
            Invoice.user_id == shop_id,
            Invoice.payment_status.in_([
                PaymentStatus.UNPAID,
                PaymentStatus.PARTIAL,
                PaymentStatus.OVERDUE,
            ]),
            Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
        )
        .order_by(Invoice.due_date.asc().nullslast(), Invoice.invoice_date.asc())
        .limit(500)
        .all()
    )
    total_outstanding = Decimal("0.00")
    total_overdue = Decimal("0.00")
    due_this_week = Decimal("0.00")
    customers: dict[str, dict[str, Any]] = {}

    for invoice in invoices:
        balance = max(
            Decimal("0.00"),
            _money(invoice.total_amount or 0) - _money(invoice.paid_amount or 0),
        )
        if balance <= Decimal("0.01"):
            continue
        total_outstanding += balance
        due_date = invoice.due_date
        if isinstance(due_date, str):
            try:
                due_date = datetime.strptime(due_date, "%Y-%m-%d").date()
            except ValueError:
                due_date = None
        if due_date and due_date < today:
            total_overdue += balance
        elif due_date and today <= due_date <= week_end:
            due_this_week += balance

        phone = str(invoice.customer_phone or "").strip()
        name = " ".join(str(invoice.customer_name or "Walk-in Customer").split())[:100]
        key = phone or (f"id:{invoice.customer_id}" if invoice.customer_id else f"name:{name.casefold()}")
        customer = customers.setdefault(
            key,
            {"name": name, "phone_last4": phone[-4:] if phone else "", "outstanding": Decimal("0.00")},
        )
        customer["outstanding"] += balance

    top_customers = sorted(
        customers.values(),
        key=lambda customer: customer["outstanding"],
        reverse=True,
    )[:10]
    return {
        "period_as_of": today.isoformat(),
        "total_outstanding": float(_money(total_outstanding)),
        "total_overdue": float(_money(total_overdue)),
        "due_this_week": float(_money(due_this_week)),
        "pending_customers_count": len(customers),
        "top_customers": [
            {
                "name": row["name"],
                "phone_last4": row["phone_last4"],
                "outstanding": float(_money(row["outstanding"])),
            }
            for row in top_customers
        ],
        "source": "invoice_based_pending_payment_engine",
        "note": "Read-only receivables summary. No credit or repayment was recorded.",
    }


def _order_summary(db: Session, shop_id: int, args: OrderSummaryArgs) -> dict:
    query = db.query(OnlineOrder).filter(OnlineOrder.shop_id == shop_id)
    if args.status:
        query = query.filter(OnlineOrder.order_status == args.status.strip().upper())
    recent = query.order_by(OnlineOrder.created_at.desc()).limit(10).all()
    grouped = (
        db.query(OnlineOrder.order_status, func.count(OnlineOrder.id))
        .filter(OnlineOrder.shop_id == shop_id)
        .group_by(OnlineOrder.order_status)
        .all()
    )
    return {
        "status_counts": {str(row[0] or "UNKNOWN"): int(row[1] or 0) for row in grouped},
        "recent_orders": [
            {
                "order_id": int(row.id),
                "status": str(row.order_status or ""),
                "payment_status": str(row.payment_status or ""),
                "total_amount": float(row.total_amount or 0),
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in recent
        ],
        "note": "Read-only. No order state was changed.",
    }


def _clean_bill_instruction_filler(value: str) -> str:
    """Remove trailing bill-command wording without changing spoken item facts."""
    text = " ".join(str(value or "").split())
    patterns = (
        r"\s+(?:and\s+)?i\s*am\s+(?:approved|ready)\s+to\s+(?:create|make|prepare|generate)\s+(?:a\s+)?bill\b.*$",
        r"\s+(?:and\s+)?i\s*(?:want|need)\s+to\s+(?:create|make|prepare|generate)\s+(?:a\s+)?bill\b.*$",
        r"\s+(?:and\s+)?(?:please\s+)?(?:create|make|prepare|generate)\s+(?:a\s+)?bill\b.*$",
    )
    for pattern in patterns:
        text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip(" ,.;")
    return text or str(value or "").strip()


def _is_bill_follow_up_message(user_text: str) -> bool:
    """Recognize short confirmations/corrections that refer to an earlier bill request."""
    text = " ".join(str(user_text or "").strip().lower().split())
    if not text:
        return False
    prefixes = (
        r"^(?:ok(?:ay)?|yes|yeah|yep|sure|just|please|then|go ahead|proceed|confirm|"
        r"same|use|make it|create it|change it|set it|instead|with|at|price|quantity|qty|"
        r"sare|avunu)\b"
    )
    if re.search(prefixes, text):
        return True
    if _is_bare_phone_reply(text):
        return True
    return bool(re.fullmatch(r"(?:₹\s*)?\d+(?:\.\d+)?\s*(?:rupees?|rs\.?)", text))


def _is_bare_phone_reply(user_text: str) -> bool:
    """True when the whole message is just a customer mobile number."""
    text = str(user_text or "").strip()
    if not text:
        return False
    return not _INDIAN_MOBILE_RE.sub(" ", text).strip(" ,.;:-")


def _recent_bill_source_transcript(context: dict, user_text: str) -> str:
    """Use only the original item utterance as numeric evidence on short follow-ups."""
    if not (_is_bill_follow_up_message(user_text) or context.get("continuation_intent") == "bill"):
        return _clean_bill_instruction_filler(user_text)[:1200]

    messages = context.get("recent_user_messages")
    if not isinstance(messages, list):
        return user_text

    for message in reversed(messages[-5:]):
        previous = str(message or "").strip()
        if not previous or _is_bill_follow_up_message(previous):
            continue
        # Customer identifiers are not item/price evidence. Remove them before
        # checking whether this earlier turn looks like a sale description.
        candidate = _INDIAN_MOBILE_RE.sub(" ", previous)
        candidate = _clean_bill_instruction_filler(" ".join(candidate.split()))
        if not candidate:
            continue
        has_bill_context = bool(re.search(
            r"\b(?:bill|billing|invoice|sale|sell|selling|add|quantity|qty|price|"
            r"rupees?|rs\.?|kg|g|litre|liter|packet|packets|piece|pieces|pcs)\b",
            previous,
            flags=re.IGNORECASE,
        ))
        has_item_and_number = bool(re.search(r"[A-Za-z\u0080-\uFFFF]", candidate)) and bool(re.search(r"\d", candidate))
        if has_bill_context and (has_item_and_number or len(candidate.split()) >= 2):
            # A phone-number-only reply fills the customer slot; it must not be
            # appended to the item text (it polluted the product name).
            if _is_bare_phone_reply(user_text):
                return candidate[:1200]
            approval_only = bool(re.fullmatch(
                r"(?:yes|yeah|yep|sure|ok(?:ay)?|avunu|అవును|సరే|ஆம்|ಹೌದು|हाँ)(?:\s+please)?[.!]?",
                user_text.strip(),
                flags=re.IGNORECASE,
            ))
            # A bare approval confirms the previous grounded facts; it is not
            # new numeric evidence. A price/quantity correction remains part of
            # the source so the parser can ground the newly supplied number.
            if not approval_only:
                return f"{candidate}. Latest owner instruction: {user_text}"[:1200]
            return candidate[:1200]

    return user_text


def _recent_bill_context(context: dict, user_text: str) -> str | None:
    if not (_is_bill_follow_up_message(user_text) or context.get("continuation_intent") == "bill"):
        return None
    messages = context.get("recent_user_messages")
    if not isinstance(messages, list):
        return None

    cleaned = []
    for message in messages[-5:]:
        value = str(message or "").strip()
        value = _INDIAN_MOBILE_RE.sub(" ", value)
        value = _clean_bill_instruction_filler(" ".join(value.split()))
        if value:
            cleaned.append(value[:700])
    if not cleaned:
        return f"Latest owner reply: {str(user_text or '').strip()[:180]}"
    earlier = "\n".join(
        f"Earlier owner message {index + 1}: {value}"
        for index, value in enumerate(cleaned)
    )
    return earlier + f"\nLatest owner reply: {str(user_text or '').strip()[:180]}\nThe latest reply is a confirmation or correction; do not ask again for fields already stated and confirmed."


def _bill_missing_details_message(items: list[dict]) -> str | None:
    """Collect every missing sale fact into one owner clarification."""
    summaries: list[str] = []
    for index, item in enumerate(items[:30], start=1):
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("product_name") or item.get("product_name_en")
            or item.get("product_name_local") or f"item {index}"
        ).strip()[:80]
        missing: list[str] = []

        if not name or name.casefold() in {"item", "unknown", "unknown item"}:
            missing.append("product name")

        try:
            quantity = Decimal(str(item.get("quantity")))
            quantity_valid = quantity.is_finite() and Decimal("0") < quantity <= Decimal("100000")
        except (InvalidOperation, TypeError, ValueError):
            quantity_valid = False
        if not quantity_valid or item.get("quantity_grounded") is not True:
            missing.append("quantity")
        if item.get("unit_mismatch") or item.get("unit_grounded") is False:
            missing.append("unit")

        if item.get("ambiguous_candidates"):
            missing.append("exact product or pack size")

        try:
            price = Decimal(str(item.get("unit_price")))
            price_valid = price.is_finite() and Decimal("0") < price <= Decimal("10000000")
        except (InvalidOperation, TypeError, ValueError):
            price_valid = False
        if (
            item.get("price_missing")
            or item.get("price_needs_confirmation")
            or not price_valid
        ):
            missing.append("selling price")
        if item.get("price_role_inferred"):
            missing.append("whether the amount is per item or the line total")

        if missing:
            # Preserve order while avoiding duplicate field labels.
            fields = list(dict.fromkeys(missing))
            if len(fields) == 1:
                detail = fields[0]
            elif len(fields) == 2:
                detail = f"{fields[0]} and {fields[1]}"
            else:
                detail = ", ".join(fields[:-1]) + f", and {fields[-1]}"
            summaries.append(f"{name}: {detail}")

    if not summaries:
        return None

    # One combined prompt replaces the previous one-question-per-item loop.
    details = "; ".join(summaries[:12])
    return (
        "I have the bill items, but I need these details together before I can "
        f"prepare the preview: {details}. Please reply once with all the missing "
        "details (you can mention each item on the same line)."
    )[:1200]


def _bill_draft(
    parsed: Optional[dict],
    customer_name: Optional[str],
    customer_phone: Optional[str],
    force_missing: Optional[list] = None,
) -> dict:
    """Describe a partly understood bill so the app can show editable fields.

    Only owner-supplied facts are copied. Anything unknown is left empty and
    listed in `missing`, never guessed. The draft is not persisted: it becomes
    a real preview only through `build_bill_from_fields`, which re-validates
    every value on the server.
    """
    rows: list[dict] = []
    any_item_missing: set[str] = set()
    for item in ((parsed or {}).get("items") or [])[:30]:
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("product_name_en") or item.get("product_name") or item.get("display_name") or ""
        ).strip()[:120]
        try:
            quantity = float(item.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0.0
        try:
            unit_price = float(item.get("unit_price") or 0)
        except (TypeError, ValueError):
            unit_price = 0.0
        row_missing: list[str] = []
        if not name:
            row_missing.append("product_name")
        if quantity <= 0 or item.get("quantity_grounded") is False:
            row_missing.append("quantity")
        if (
            item.get("price_missing")
            or item.get("price_needs_confirmation")
            or item.get("price_role_inferred")
            or unit_price <= 0
        ):
            row_missing.append("unit_price")
        any_item_missing.update(row_missing)
        rows.append({
            "product_name": name,
            "quantity": quantity if quantity > 0 else None,
            "unit": item.get("unit") or item.get("spoken_unit") or None,
            "unit_price": unit_price if unit_price > 0 else None,
            "missing": row_missing,
        })
    if not rows:
        rows.append({
            "product_name": "", "quantity": None, "unit": None, "unit_price": None,
            "missing": ["product_name", "quantity", "unit_price"],
        })
        any_item_missing.update(["product_name", "quantity", "unit_price"])
    missing_fields = set(any_item_missing)
    if not str(customer_name or "").strip():
        missing_fields.add("customer_name")
    if not str(customer_phone or "").strip():
        missing_fields.add("customer_phone")
    missing_fields.update(force_missing or [])
    return {
        "draft_type": "CREATE_INVOICE",
        "customer_name": str(customer_name or "").strip() or None,
        "customer_phone": customer_phone or None,
        "items": rows,
        "missing_fields": sorted(missing_fields),
        "required_fields": [
            "customer_name",
            "customer_phone",
            "product_name",
            "quantity",
            "unit_price",
        ],
    }


def build_bill_from_fields(db: Session, shop_id: int, conversation_id: str, fields: dict) -> dict:
    """Create the normal confirmable bill preview from owner-edited form fields.

    The app is not trusted: names, phone, quantities and prices are validated
    here, products are re-matched inside this shop only, and the result is the
    same PENDING preview the chat flow produces (the owner still confirms it).
    """
    phone_raw = str(fields.get("customer_phone") or "").strip()
    if not phone_raw:
        return {"success": False, "needs_clarification": True,
                "message": "Customer phone number is required to create an invoice.",
                "field_errors": {"customer_phone": "required"}}
    customer_phone = _extract_indian_mobile(phone_raw)
    if not customer_phone or _INDIAN_MOBILE_RE.sub("", phone_raw).strip():
        return {"success": False, "needs_clarification": True,
                "message": "Enter a valid 10-digit mobile number starting with 6-9.",
                "field_errors": {"customer_phone": "invalid"}}
    customer_name = " ".join(str(fields.get("customer_name") or "").split())[:100] or None
    if not customer_name:
        return {"success": False, "needs_clarification": True,
                "message": "Customer name is required to create an invoice.",
                "field_errors": {"customer_name": "required"}}
    if re.search(r"\d", customer_name):
        return {"success": False, "needs_clarification": True,
                "message": "Customer name cannot contain numbers.",
                "field_errors": {"customer_name": "invalid"}}

    raw_items = fields.get("items")
    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > 30:
        return {"success": False, "needs_clarification": True,
                "message": "Add at least one item (maximum 30).",
                "field_errors": {"items": "invalid"}}
    items: list[dict] = []
    errors: dict[str, str] = {}
    for index, row in enumerate(raw_items):
        row = row if isinstance(row, dict) else {}
        name = " ".join(str(row.get("product_name") or "").split())[:120]
        try:
            quantity = Decimal(str(row.get("quantity")))
            unit_price = _money(row.get("unit_price"))
        except (InvalidOperation, TypeError, ValueError):
            quantity, unit_price = Decimal("0"), Decimal("0")
        if not name:
            errors[f"items.{index}.product_name"] = "required"
        if not quantity.is_finite() or quantity <= 0 or quantity > Decimal("100000"):
            errors[f"items.{index}.quantity"] = "invalid"
        if unit_price <= 0 or unit_price > Decimal("10000000"):
            errors[f"items.{index}.unit_price"] = "invalid"
        items.append({
            "product_name": name,
            "product_name_en": name,
            "quantity": str(quantity),
            "unit_price": str(unit_price),
            "unit": str(row.get("unit") or "")[:20] or None,
        })
    if errors:
        return {"success": False, "needs_clarification": True,
                "message": "Please fix the highlighted fields.", "field_errors": errors}
    if customer_phone and not customer_name:
        # An unsaved customer needs a name; a saved one is resolved by phone.
        saved = db.query(Customer).filter(
            Customer.user_id == shop_id, Customer.phone == customer_phone
        ).first()
        if saved is None:
            return {"success": False, "needs_clarification": True,
                    "message": "Enter the customer's name for this phone number.",
                    "field_errors": {"customer_name": "required"}}

    # Stable key: the same submitted form retried returns the same preview.
    facts = _json_dump({"name": customer_name, "phone": customer_phone, "items": items})
    context = {"shop_id": shop_id, "conversation_id": conversation_id}
    return _build_bill_preview(
        db, context, {"items": items}, customer_phone, customer_name,
        f"BILL_FORM:{facts}", facts,
    )


async def _prepare_bill(db: Session, context: dict) -> dict:
    """Use the existing parser; produce only a persisted, expiring preview."""
    user_text = str(context.get("user_text") or "").strip()
    if not user_text:
        return {"success": False, "needs_clarification": True, "message": "Please describe the items for the bill."}

    prior_user_messages = context.get("recent_user_messages")
    prior_user_messages = prior_user_messages if isinstance(prior_user_messages, list) else []
    conversation_context = _recent_bill_context(context, user_text)

    identity_sources = [user_text]
    if conversation_context:
        identity_sources.extend(reversed(prior_user_messages[-5:]))
    customer_phone = None
    explicit_customer_name = None
    spoken_customer_name = None
    for identity_source in identity_sources:
        if not customer_phone:
            customer_phone = _extract_indian_mobile(identity_source)
        if not explicit_customer_name:
            explicit_customer_name = _extract_bill_customer_name(identity_source)
        if customer_phone and explicit_customer_name:
            break
    spoken_customer_name = explicit_customer_name

    # Complete one missing identity value only through one exact active CRM match.
    if customer_phone and not explicit_customer_name:
        saved_customer = db.query(Customer).filter(
            Customer.user_id == int(context["shop_id"]),
            Customer.phone == customer_phone,
            Customer.is_active.is_(True),
        ).first()
        if saved_customer is not None:
            explicit_customer_name = str(saved_customer.customer_name or "").strip() or None
    elif explicit_customer_name and not customer_phone:
        saved_customer, explicit_customer_name = _resolve_saved_customer(
            db, int(context["shop_id"]), explicit_customer_name
        )
        if saved_customer is not None:
            saved_phone = _extract_indian_mobile(str(saved_customer.phone or ""))
            if saved_phone:
                customer_phone = saved_phone
            explicit_customer_name = str(
                saved_customer.customer_name or explicit_customer_name
            ).strip()

    parser_text = _recent_bill_source_transcript(context, user_text)
    parser_text = _strip_customer_identity_from_bill_text(
        parser_text, spoken_customer_name or explicit_customer_name
    )
    if spoken_customer_name and explicit_customer_name != spoken_customer_name:
        parser_text = _strip_customer_identity_from_bill_text(parser_text, explicit_customer_name)
    parser_text = _strip_receivable_amounts_from_bill_text(parser_text)

    # The request may contain only customer identity and a Khata/borrowing
    # amount. After removing those non-item facts there may be no invoice
    # transcript left. Preserve the recognized identity in the editable draft
    # and ask for actual product lines instead of sending an invalid empty
    # transcript to VoiceBillingParseRequest.
    if not parser_text.strip():
        return {
            "success": False,
            "needs_clarification": True,
            "message": "Please complete the highlighted customer and item details to prepare the invoice.",
            "bill_draft": _bill_draft(
                None, explicit_customer_name, customer_phone
            ),
        }

    from inventory import VoiceBillingParseRequest, parse_voice_billing
    http_request = context.get("http_request")
    if http_request is not None and os.getenv("GROQ_API_KEY"):
        # The direct agent fast-action path can enter the paid parser without
        # making a model-planning call first.
        http_request.state.ai_provider_started = True

    parsed = await parse_voice_billing(
        VoiceBillingParseRequest(
            transcript=parser_text[:1200],
            language_code=str(context.get("language_code") or "auto")[:16],
            conversation_context=conversation_context,
        ),
        user_id=int(context["shop_id"]),
        db=db,
    )
    if not isinstance(parsed, dict) or not parsed.get("success") or not parsed.get("items"):
        return {
            "success": False,
            "needs_clarification": True,
            "message": (parsed or {}).get("clarification_question") or "I could not identify bill items. Please say the product, quantity and price again.",
            "parser": parsed,
            "bill_draft": _bill_draft(parsed, explicit_customer_name, customer_phone),
        }

    combined_missing_details = _bill_missing_details_message(parsed.get("items") or [])
    if combined_missing_details:
        return {
            "success": False,
            "needs_clarification": True,
            "message": combined_missing_details,
            "parser": parsed,
            "bill_draft": _bill_draft(parsed, explicit_customer_name, customer_phone),
        }

    # Product identity uncertainty must be resolved before asking for customer
    # details; otherwise the owner receives the wrong clarification prompt.
    for parsed_item in (parsed.get("items") or []):
        if isinstance(parsed_item, dict) and parsed_item.get("name_needs_confirmation"):
            return {
                "success": False,
                "needs_clarification": True,
                "message": parsed_item.get("name_warning")
                or "Please confirm the product name before preparing the invoice preview.",
                "parser": parsed,
                "bill_draft": _bill_draft(parsed, explicit_customer_name, customer_phone),
            }

    if parsed.get("needs_clarification"):
        # The extractor may set a broad clarification flag when it recovered a
        # quantity from the source speech. If product, quantity and unit are
        # independently grounded, keep those facts and let field-level checks
        # ask only for what is genuinely missing (usually the selling price).
        parsed_items = parsed.get("items") or []
        structured_facts_grounded = bool(parsed_items) and all(
            isinstance(item, dict)
            and str(item.get("product_name") or item.get("product_name_en") or "").strip()
            and Decimal(str(item.get("quantity") or 0)) > 0
            and item.get("quantity_grounded") is True
            and item.get("unit_grounded", True) is True
            and not item.get("unit_mismatch")
            and not item.get("ambiguous_candidates")
            and not item.get("price_role_inferred")
            for item in parsed_items
        )
        if not structured_facts_grounded:
            return {
                "success": False,
                "needs_clarification": True,
                "message": parsed.get("clarification_question") or "Please clarify only the missing bill details before I prepare a preview.",
                "parser": parsed,
                "bill_draft": _bill_draft(parsed, explicit_customer_name, customer_phone),
            }

    is_bill_follow_up = (
        _is_bill_follow_up_message(user_text)
        or context.get("continuation_intent") == "bill"
    )
    # A new standalone sale with no customer details remains a walk-in/cash
    # sale. Do not borrow identity from older messages in the conversation.
    # For a follow-up or a partially supplied identity, require clarification.
    if not explicit_customer_name and not customer_phone and not is_bill_follow_up:
        explicit_customer_name = "Cash Customer"

    identity_missing = []
    if not explicit_customer_name:
        identity_missing.append("customer_name")
    if not customer_phone and (is_bill_follow_up or explicit_customer_name != "Cash Customer"):
        identity_missing.append("customer_phone")
    if identity_missing:
        missing_labels = []
        if "customer_name" in identity_missing:
            missing_labels.append("customer name")
        if "customer_phone" in identity_missing:
            missing_labels.append("10-digit customer phone number")
        return {
            "success": False,
            "needs_clarification": True,
            "message": (
                "Please provide the " + " and ".join(missing_labels)
                + " before I prepare the invoice preview."
            ),
            "parser": parsed,
            "bill_draft": _bill_draft(
                parsed, explicit_customer_name, customer_phone,
                force_missing=identity_missing,
            ),
        }

    return _build_bill_preview(
        db, context, parsed, customer_phone, explicit_customer_name,
        user_text, parser_text,
    )


def _build_bill_preview(
    db: Session,
    context: dict,
    parsed: dict,
    customer_phone: Optional[str],
    explicit_customer_name: Optional[str],
    user_text: str,
    parser_text: str,
) -> dict:
    """Validate parsed/edited bill facts and persist the owner-confirmable preview."""
    shop_id = int(context["shop_id"])
    # Link only exact inventory matches verified against this shop. The
    # owner-provided selling price is invoice-specific and never changes the
    # product master. Stock is only deducted by the invoice path after approval.
    output_lines = []
    total = Decimal("0.00")
    remaining_stock_by_product: dict[int, Decimal] = {}

    for item in parsed["items"][:30]:
        # A missing model confidence field is not, by itself, a reason to
        # ask the owner to repeat grounded facts. The parser has already checked
        # the source transcript; this tool then independently tenant-validates
        # the product match. Keep blocking on genuinely uncertain sale facts.
        requires_owner_clarification = bool(
            item.get("name_needs_confirmation")
            # The aggregate flag also covers a missing model confidence score.
            # Preserve the existing exception for confidence-only uncertainty;
            # all other item-level confirmations block bill preview creation.
            or (item.get("needs_confirmation") and not item.get("confidence_inferred"))
            or item.get("price_missing")
            or item.get("price_needs_confirmation")
            or item.get("price_role_inferred")
            or item.get("unit_mismatch")
            or item.get("quantity_grounded") is False
            or item.get("unit_grounded") is False
            or item.get("ambiguous_candidates")
        )
        if requires_owner_clarification:
            return {
                "success": False,
                "needs_clarification": True,
                "message": (
                    item.get("name_warning")
                    or item.get("price_warning")
                    or f"Please confirm the product identity, quantity and price for {item.get('product_name') or 'this item'}."
                ),
                "parser": parsed,
                "bill_draft": _bill_draft(parsed, explicit_customer_name, customer_phone),
            }
        try:
            quantity = Decimal(str(item.get("quantity")))
            unit_price = _money(item.get("unit_price"))
        except (InvalidOperation, TypeError, ValueError):
            quantity = Decimal("0")
            unit_price = Decimal("0")
        if not quantity.is_finite() or quantity <= 0 or quantity > Decimal("100000"):
            return {"success": False, "needs_clarification": True, "message": f"Please confirm the quantity for {item.get('product_name') or 'this item'}."}
        if unit_price <= 0 or unit_price > Decimal("10000000"):
            return {"success": False, "needs_clarification": True, "message": f"Please enter a valid selling price for {item.get('product_name') or 'this item'}."}

        # Resolve only a parser-grounded product ID inside this authenticated
        # shop. The parser performs catalogue matching; this second lookup is
        # the tenant boundary and rejects stale, inactive or cross-shop IDs.
        product = None
        raw_product_id = item.get("product_id")
        if raw_product_id is not None:
            try:
                parsed_product_id = int(raw_product_id)
            except (TypeError, ValueError, OverflowError):
                parsed_product_id = 0
            if parsed_product_id > 0:
                product = db.query(Product).filter(
                    Product.id == parsed_product_id,
                    Product.user_id == shop_id,
                    Product.is_active.is_(True),
                ).first()

        # Older parser results may have no ID. Only link an exact, unique
        # catalogue-name/SKU match; do not fuzzy-link a custom item to stock.
        if product is None:
            spoken_name = str(
                item.get("product_name_en") or item.get("product_name") or ""
            ).strip()
            if spoken_name:
                candidates = (
                    db.query(Product)
                    .filter(
                        Product.user_id == shop_id,
                        Product.is_active.is_(True),
                        or_(
                            func.lower(func.trim(Product.product_name)) == spoken_name.casefold(),
                            func.lower(func.trim(Product.sku)) == spoken_name.casefold(),
                        ),
                    )
                    .limit(2)
                    .all()
                )
                if len(candidates) == 1:
                    product = candidates[0]
                elif len(candidates) > 1:
                    return {
                        "success": False,
                        "needs_clarification": True,
                        "message": (
                            f"I found more than one inventory match for {spoken_name}. "
                            "Please choose the exact product or SKU before I prepare this bill."
                        ),
                        "parser": parsed,
                    }

        stock_before = None
        stock_after_preview = None
        catalog_unit_price = None
        if product is not None:
            product_key = int(product.id)
            stock_before = remaining_stock_by_product.get(
                product_key, Decimal(str(product.current_stock or 0))
            )
            if not stock_before.is_finite() or stock_before < 0:
                return {
                    "success": False,
                    "needs_clarification": True,
                    "message": f"The recorded stock for {product.product_name} is invalid. Check inventory before billing.",
                    "parser": parsed,
                }
            if quantity > stock_before:
                available_text = format(stock_before.normalize(), "f")
                requested_text = format(quantity.normalize(), "f")
                return {
                    "success": False,
                    "needs_clarification": True,
                    "message": (
                        f"Only {available_text} {product.unit or 'units'} of "
                        f"{product.product_name} remain for this bill, but the "
                        f"requested quantity is {requested_text}. Refresh inventory "
                        "or correct the quantity."
                    ),
                    "parser": parsed,
                }
            stock_after_preview = stock_before - quantity
            remaining_stock_by_product[product_key] = stock_after_preview
            catalog_unit_price = _money(product.unit_price or 0)

        # The owner's spoken selling price always belongs to this invoice line.
        # A negotiated price must never overwrite Product.unit_price.
        base_line = quantity * unit_price
        discount = Decimal("0.00")
        discount_reason = None
        discount_source = None

        line_total = max(Decimal("0"), base_line - discount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        total += line_total
        output_lines.append(
            {
                "product_id": int(product.id) if product is not None else None,
                "stock_tracked": product is not None,
                "product_name": str(
                    product.product_name if product is not None
                    else (item.get("product_name") or item.get("product_name_en") or "")
                ).strip()[:255],
                "quantity": str(quantity.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)),
                "unit_price": str(unit_price),
                "catalog_unit_price": (
                    str(catalog_unit_price) if catalog_unit_price is not None else None
                ),
                "selling_price_override": bool(
                    catalog_unit_price is not None and unit_price != catalog_unit_price
                ),
                "price_warning": str(item.get("price_warning") or "")[:300] or None,
                "confidence_inferred": bool(item.get("confidence_inferred")),
                "discount_amount": str(discount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                "discount_reason": discount_reason,
                "discount_source": discount_source,
                "line_total": float(line_total),
                "stock_before": str(stock_before) if stock_before is not None else None,
                "stock_after_preview": str(stock_after_preview) if stock_after_preview is not None else None,
            }
        )

    total = total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if total <= 0:
        return {"success": False, "needs_clarification": True, "message": "The bill total must be greater than zero."}

    customer = None
    if customer_phone:
        customer = db.query(Customer).filter(
            Customer.user_id == shop_id,
            Customer.phone == customer_phone,
        ).first()

    if customer and explicit_customer_name and not _customer_names_compatible(
        explicit_customer_name, customer.customer_name
    ):
        return {
            "success": False,
            "needs_clarification": True,
            "message": (
                f"The phone number ending {customer_phone[-4:]} belongs to "
                f"{customer.customer_name}, but you provided {explicit_customer_name}. "
                "Please confirm the correct customer name or phone number before preparing the bill."
            ),
        }

    customer_name = (
        customer.customer_name
        if customer
        else explicit_customer_name or ("Cash Customer" if not customer_phone else None)
    )
    if customer_phone and not customer_name:
        return {
            "success": False,
            "needs_clarification": True,
            "message": (
                f"I found the phone number ending {customer_phone[-4:]}, but no saved customer name. "
                "Please provide the customer's name before I prepare the invoice preview."
            ),
            "bill_draft": _bill_draft(parsed, None, customer_phone, force_missing=["customer_name"]),
        }

    action_id = str(uuid.uuid4())
    conversation_id = str(context["conversation_id"])
    # The same short confirmation text may be reused for a different bill in
    # one conversation. Hash the exact owner-authored source context, not LLM
    # output, so retries stay stable even if extraction is nondeterministic.
    idempotency_facts = {
        "latest_message": user_text,
        "source_transcript": parser_text[:1200],
        "customer_phone": customer_phone,
    }
    idempotency_key = hashlib.sha256(
        f"{shop_id}:{conversation_id}:{_json_dump(idempotency_facts)}".encode("utf-8")
    ).hexdigest()
    # Preserve retry/recovery behavior for previews created before the richer
    # item-fact idempotency key was introduced.
    legacy_idempotency_key = hashlib.sha256(
        f"{shop_id}:{conversation_id}:{user_text}".encode("utf-8")
    ).hexdigest()
    prior = db.query(AgentPendingAction).filter(
        AgentPendingAction.user_id == shop_id,
        AgentPendingAction.idempotency_key.in_(
            {idempotency_key, legacy_idempotency_key}
        ),
    ).first()
    if prior:
        if prior.status in {"PENDING", "EXECUTING", "COMPLETED"}:
            return {
                "success": True,
                "duplicate_request": True,
                "action_id": prior.id,
                "status": prior.status,
                "preview_hash": prior.preview_hash,
                "preview": prior.preview,
                "message": "I found the existing action for this repeated message; no new bill preview was created.",
            }
        return {"success": False, "needs_clarification": True, "message": "This exact request already expired or failed. Send it again as a new message to prepare a fresh bill."}

    invoice_number = f"AIM-{datetime.now(IST):%Y%m%d}-{action_id.replace('-', '')[:10].upper()}"
    preview = {
        "operation": "CREATE_INVOICE",
        "invoice_number": invoice_number,
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "currency": "INR",
        "subtotal": float(total),
        "tax": 0.0,
        "total_amount": float(total),
        "paid_amount": 0.0,
        "payment_status": "UNPAID",
        "items": [
            {
                "product_id": row["product_id"],
                "stock_tracked": row["stock_tracked"],
                "product_name": row["product_name"],
                "quantity": float(row["quantity"]),
                "unit_price": float(row["unit_price"]),
                "catalog_unit_price": (
                    float(row["catalog_unit_price"])
                    if row["catalog_unit_price"] is not None else None
                ),
                "selling_price_override": row["selling_price_override"],
                "price_warning": row["price_warning"],
                "confidence_inferred": row["confidence_inferred"],
                "discount_amount": float(row["discount_amount"]),
                "line_total": row["line_total"],
                "stock_before": (
                    float(row["stock_before"]) if row["stock_before"] is not None else None
                ),
                "stock_after_preview": (
                    float(row["stock_after_preview"])
                    if row["stock_after_preview"] is not None else None
                ),
            }
            for row in output_lines
        ],
        "requires_owner_confirmation": True,
        "expires_in_seconds": preview_ttl_seconds(),
    }
    payload = {
        "invoice_number": invoice_number,
        "customer_name": customer_name,
        "customer_phone": customer_phone,
        "total_amount": str(total),
        "tax": "0.00",
        "paid_amount": "0.00",
        "invoice_date": datetime.now(IST).date().isoformat(),
        "due_date": datetime.now(IST).date().isoformat(),
        "notes": f"Created via Retail Mind AI assistant. Action {action_id}",
        "line_items": output_lines,
    }
    preview_hash = hashlib.sha256(
        _json_dump({"action_id": action_id, "shop_id": shop_id, "preview": preview, "payload": payload}).encode("utf-8")
    ).hexdigest()

    action = AgentPendingAction(
        id=action_id,
        user_id=shop_id,
        conversation_id=conversation_id,
        action_type="CREATE_INVOICE",
        status="PENDING",
        idempotency_key=idempotency_key,
        preview=preview,
        payload=payload,
        preview_hash=preview_hash,
        invoice_number=invoice_number,
        expires_at=preview_expires_at(),
    )
    db.add(action)
    db.flush()
    return {
        "success": True,
        "action_id": action_id,
        "status": "PENDING",
        "preview_hash": preview_hash,
        "preview": preview,
        "message": "Bill preview prepared using the owner's stated selling prices. Exact catalogue matches are linked to this shop's inventory; their stock changes only after owner confirmation. The product's master selling price is never changed. Unmatched items remain custom, untracked bill lines.",
    }


def _prepare_khata_payment(db: Session, shop_id: int, conversation_id: str, request_text: str, args: KhataPaymentPreviewArgs) -> dict:
    payment_method = (args.payment_method or "CASH").strip().upper()
    if payment_method not in {"CASH", "UPI", "CARD", "TRANSFER"}:
        raise ValueError("Unsupported payment method")
    invoice = db.query(Invoice).filter(
        Invoice.id == args.invoice_id,
        Invoice.user_id == shop_id,
        Invoice.status.notin_([InvoiceStatus.CANCELLED, InvoiceStatus.DRAFT]),
    ).with_for_update().first()
    if invoice is None:
        raise ValueError("Invoice not found in this shop")
    outstanding = max(Decimal("0.00"), _money(invoice.total_amount or 0) - _money(invoice.paid_amount or 0))
    amount = _money(args.amount)
    if outstanding <= Decimal("0.01"):
        raise ValueError("This invoice has no outstanding balance")
    if amount > outstanding:
        raise ValueError(f"Payment cannot exceed the invoice balance of ₹{outstanding:.2f}")

    idempotency_key = hashlib.sha256(
        f"{shop_id}:{conversation_id}:KHATA_PAYMENT:{request_text}:{invoice.id}:{amount}:{payment_method}".encode()
    ).hexdigest()
    prior = db.query(AgentPendingAction).filter(
        AgentPendingAction.user_id == shop_id,
        AgentPendingAction.idempotency_key == idempotency_key,
    ).first()
    if prior:
        if prior.status in {"PENDING", "EXECUTING", "COMPLETED"}:
            return {
                "success": True,
                "duplicate_request": True,
                "action_id": prior.id,
                "status": prior.status,
                "preview_hash": prior.preview_hash,
                "preview": prior.preview,
                "message": "This payment request already has a confirmation action. No second preview was created.",
            }
        return {"success": False, "needs_clarification": True, "message": "This payment request already expired or failed. Start a new request."}

    action_id = str(uuid.uuid4())
    preview = {
        "operation": "RECORD_INVOICE_PAYMENT",
        "invoice_id": int(invoice.id),
        "invoice_number": str(invoice.invoice_number),
        "customer_name": str(invoice.customer_name or "Customer"),
        "customer_phone_last4": str(invoice.customer_phone or "")[-4:],
        "outstanding_before": float(outstanding),
        "payment_amount": float(amount),
        "payment_method": payment_method,
        "currency": "INR",
        "requires_owner_confirmation": True,
        "expires_in_seconds": preview_ttl_seconds(),
        "warning": "This records a payment entry; it does not independently verify a bank transfer or cash receipt.",
    }
    payload = {
        "invoice_id": int(invoice.id),
        "invoice_number": str(invoice.invoice_number),
        "amount": str(amount),
        "payment_method": payment_method,
        "idempotency_key": f"agent-khata-{action_id}",
        "notes": "Owner-confirmed payment recorded via Retail Mind assistant",
    }
    preview_hash = hashlib.sha256(
        _json_dump({"action_id": action_id, "shop_id": shop_id, "preview": preview, "payload": payload}).encode()
    ).hexdigest()
    db.add(AgentPendingAction(
        id=action_id,
        user_id=shop_id,
        conversation_id=conversation_id,
        action_type="KHATA_PAYMENT",
        status="PENDING",
        idempotency_key=idempotency_key,
        preview=preview,
        payload=payload,
        preview_hash=preview_hash,
        invoice_number=str(invoice.invoice_number),
        expires_at=preview_expires_at(),
    ))
    db.flush()
    return {
        "success": True,
        "action_id": action_id,
        "status": "PENDING",
        "preview_hash": preview_hash,
        "preview": preview,
        "message": "Payment preview prepared. No payment has been recorded. Review and confirm this exact payment.",
    }


def _prepare_order_transition(db: Session, shop_id: int, conversation_id: str, args: OrderTransitionPreviewArgs) -> dict:
    action = args.action.strip().upper()
    expected = {"ACCEPT": ("PENDING", "ACCEPTED"), "DISPATCH": ("ACCEPTED", "DISPATCHED"), "REJECT": ({"PENDING", "ACCEPTED"}, "REJECTED")}
    if action not in expected:
        raise ValueError("Only ACCEPT, DISPATCH and REJECT can be prepared")
    order = db.query(OnlineOrder).filter(
        OnlineOrder.id == args.order_id,
        OnlineOrder.shop_id == shop_id,
    ).with_for_update().first()
    if order is None:
        raise ValueError("Online order not found in this shop")
    current_status = str(getattr(order.order_status, "value", order.order_status) or "").upper()
    allowed_previous, target_status = expected[action]
    allowed = {allowed_previous} if isinstance(allowed_previous, str) else allowed_previous
    if current_status not in allowed:
        raise ValueError(f"Cannot {action.lower()} an order currently in {current_status}")

    idempotency_key = hashlib.sha256(
        f"{shop_id}:{conversation_id}:ORDER:{order.id}:{action}".encode()
    ).hexdigest()
    prior = db.query(AgentPendingAction).filter(
        AgentPendingAction.user_id == shop_id,
        AgentPendingAction.idempotency_key == idempotency_key,
    ).first()
    if prior:
        if prior.status in {"PENDING", "EXECUTING", "COMPLETED"}:
            return {
                "success": True,
                "duplicate_request": True,
                "action_id": prior.id,
                "status": prior.status,
                "preview_hash": prior.preview_hash,
                "preview": prior.preview,
                "message": "This order transition already has a confirmation action. No second preview was created.",
            }
        return {"success": False, "needs_clarification": True, "message": "This order transition already expired or failed. Start a new request."}

    try:
        items = json.loads(order.items_json or "[]")
        if not isinstance(items, list):
            items = []
    except (TypeError, ValueError):
        items = []
    preview_items = [
        {
            "product_name": str(item.get("product_name") or "Item")[:120],
            "quantity": float(item.get("quantity") or 0),
            "line_total": float(item.get("line_total") or 0),
        }
        for item in items[:30] if isinstance(item, dict)
    ]
    action_id = str(uuid.uuid4())
    preview = {
        "operation": f"ONLINE_ORDER_{action}",
        "order_id": int(order.id),
        "current_status": current_status,
        "resulting_status": target_status,
        "payment_method": str(order.payment_method or "COD"),
        "payment_status": str(order.payment_status or "COD_DUE"),
        "total_amount": float(order.total_amount or 0),
        "currency": "INR",
        "items": preview_items,
        "requires_owner_confirmation": True,
        "expires_in_seconds": preview_ttl_seconds(),
        "warning": (
            "REJECT reverses the accepted order's provisional invoice and restores reserved stock."
            if action == "REJECT" else
            "ACCEPT creates a provisional invoice/reservation; the sale is settled only at delivery."
            if action == "ACCEPT" else
            "DISPATCH changes fulfilment state only. Delivery still requires the customer's OTP."
        ),
    }
    payload = {
        "order_id": int(order.id),
        "action": action,
        "expected_current_status": current_status,
        "expected_status": target_status,
    }
    preview_hash = hashlib.sha256(
        _json_dump({"action_id": action_id, "shop_id": shop_id, "preview": preview, "payload": payload}).encode()
    ).hexdigest()
    db.add(AgentPendingAction(
        id=action_id,
        user_id=shop_id,
        conversation_id=conversation_id,
        action_type="ORDER_TRANSITION",
        status="PENDING",
        idempotency_key=idempotency_key,
        preview=preview,
        payload=payload,
        preview_hash=preview_hash,
        expires_at=preview_expires_at(),
    ))
    db.flush()
    return {
        "success": True,
        "action_id": action_id,
        "status": "PENDING",
        "preview_hash": preview_hash,
        "preview": preview,
        "message": "Order transition preview prepared. The order has not been changed. Review and confirm this exact action.",
    }


async def dispatch_tool(tool_name: str, raw_arguments: str, context: dict) -> dict:
    """Validate and execute an allowlisted tool; audit commit must succeed before success is returned."""
    db: Session = context["db"]
    shop_id = int(context["shop_id"])
    started = time.perf_counter()
    request_id = str(context["request_id"])
    conversation_id = context.get("conversation_id")
    result: dict[str, Any]
    error_code = None
    args: Any = {}

    try:
        try:
            args = json.loads(raw_arguments or "{}")
        except (TypeError, ValueError):
            raise ValueError("Tool arguments were not valid JSON")

        if not isinstance(args, dict):
            raise ValueError("Tool arguments must be an object")

        if tool_name == "search_inventory":
            result = _inventory_search(db, shop_id, InventorySearchArgs.model_validate(args))
        elif tool_name == "search_customers":
            result = _customer_search(db, shop_id, CustomerSearchArgs.model_validate(args))
        elif tool_name == "get_sales_summary":
            result = _sales_summary(db, shop_id, SalesSummaryArgs.model_validate(args))
        elif tool_name == "get_reorder_suggestions":
            result = _reorder_suggestions(db, shop_id, ReorderSuggestionsArgs.model_validate(args))
        elif tool_name == "query_business_data":
            result = await _query_business_data(db, context, QueryBusinessDataArgs.model_validate(args))
        elif tool_name == "get_attendance_summary":
            result = _attendance_summary(db, shop_id, AttendanceSummaryArgs.model_validate(args))
        elif tool_name == "list_shop_workers":
            result = _worker_directory(db, shop_id)
        elif tool_name == "get_khata_summary":
            ToolArgs.model_validate(args)
            result = _khata_summary(db, shop_id)
        elif tool_name == "get_online_order_summary":
            result = _order_summary(db, shop_id, OrderSummaryArgs.model_validate(args))
        elif tool_name == "prepare_bill_from_current_message":
            ToolArgs.model_validate(args)
            result = await _prepare_bill(db, context)
        elif tool_name == "prepare_invoice_payment":
            result = _prepare_khata_payment(
                db, shop_id, conversation_id, str(context.get("user_text") or ""), KhataPaymentPreviewArgs.model_validate(args)
            )
        elif tool_name == "prepare_online_order_transition":
            result = _prepare_order_transition(
                db, shop_id, conversation_id, OrderTransitionPreviewArgs.model_validate(args)
            )
        elif tool_name == "prepare_inventory_stock_movement":
            parsed = InventoryStockMovementArgs.model_validate(args)
            from .inventory_actions import prepare_inventory_stock_movement
            result = prepare_inventory_stock_movement(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                product_id=parsed.product_id,
                movement_type=parsed.movement_type,
                quantity=parsed.quantity,
                reason=parsed.reason,
            )
        elif tool_name == "prepare_create_worker":
            parsed = CreateWorkerArgs.model_validate(args)
            from .business_actions import prepare_create_worker
            result = prepare_create_worker(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                name=parsed.name or "", salary=parsed.salary, phone=parsed.phone,
                address=parsed.address, assigned_work=parsed.assigned_work,
                position=parsed.position or "Staff",
            )
        elif tool_name == "prepare_attendance_record":
            parsed = AttendanceRecordPreviewArgs.model_validate(args)
            from .attendance_actions import prepare_attendance_record
            result = prepare_attendance_record(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                worker_id=parsed.worker_id,
                attendance_date=parsed.attendance_date,
                status=parsed.status,
                notes=parsed.notes,
            )
        elif tool_name == "prepare_khata_ledger_movement":
            # Always begin Khata writes with a persistent editable draft. This
            # makes missing/ambiguous slots visible to the owner and avoids
            # creating a pending ledger action before the form has been reviewed.
            from .drafts import build_draft_for_tool, persist_draft_payload
            from .khata_actions import _extract_spoken_khata_customer_name

            draft_args = dict(args)
            request_text = str(context.get("user_text") or "")
            if not draft_args.get("customer_name"):
                spoken_name = _extract_spoken_khata_customer_name(request_text)
                if spoken_name:
                    draft_args["customer_name"] = spoken_name
            if not draft_args.get("operation"):
                lower_request = request_text.casefold()
                draft_args["operation"] = (
                    "REPAYMENT"
                    if re.search(r"\b(?:repay|paid back|payment received|returned|jama|received payment|paid the due)\b", lower_request)
                    else "CREDIT"
                )
            draft_payload = build_draft_for_tool(
                db, shop_id, tool_name, draft_args
            )
            if not draft_payload:
                raise ValueError("Could not prepare the Khata form safely")
            persisted_draft = persist_draft_payload(
                db,
                shop_id=shop_id,
                conversation_id=conversation_id,
                draft_payload=draft_payload,
                source_channel=str(context.get("source_channel") or "text")[:20],
            )
            missing = list(persisted_draft.get("missing_fields") or [])
            ambiguous = list(persisted_draft.get("ambiguous_fields") or [])
            validation_errors = list(persisted_draft.get("validation_errors") or [])
            needs_input = bool(missing or ambiguous or validation_errors)
            result = {
                "success": True,
                "needs_clarification": needs_input,
                "draft": persisted_draft,
                "message": (
                    "I prepared an editable Khata draft. Please complete the highlighted "
                    "fields and review it. No Khata balance has changed."
                    if needs_input
                    else "Your Khata draft is ready. Review or edit the customer, entry type, amount and note, then validate and approve it. No Khata balance has changed."
                ),
            }
        elif tool_name == "prepare_invoice_update":
            parsed = InvoiceUpdateArgs.model_validate(args)
            from .business_actions import prepare_invoice_update
            result = prepare_invoice_update(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                invoice_id=parsed.invoice_id, customer_name=parsed.customer_name,
                customer_phone=parsed.customer_phone, notes=parsed.notes, status=parsed.status,
            )
        elif tool_name == "prepare_invoice_cancellation":
            parsed = InvoiceCancelArgs.model_validate(args)
            from .business_actions import prepare_invoice_cancellation
            result = prepare_invoice_cancellation(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                invoice_id=parsed.invoice_id, reason=parsed.reason,
            )
        elif tool_name == "prepare_create_product":
            parsed = CreateProductArgs.model_validate(args)
            from .business_actions import prepare_create_product
            result = prepare_create_product(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                product_name=parsed.product_name, unit_price=parsed.unit_price,
                purchase_price=parsed.purchase_price, current_stock=parsed.current_stock,
                min_stock=parsed.min_stock, unit=parsed.unit, category=parsed.category, sku=parsed.sku,
            )
        elif tool_name == "prepare_update_product":
            parsed = UpdateProductArgs.model_validate(args)
            from .business_actions import prepare_update_product
            result = prepare_update_product(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                product_id=parsed.product_id, product_name=parsed.product_name,
                unit_price=parsed.unit_price, purchase_price=parsed.purchase_price,
                min_stock=parsed.min_stock, unit=parsed.unit, category=parsed.category,
            )
        elif tool_name == "prepare_delete_product":
            parsed = DeleteProductArgs.model_validate(args)
            from .business_actions import prepare_delete_product
            result = prepare_delete_product(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                product_id=parsed.product_id,
            )
        elif tool_name == "prepare_create_customer":
            parsed = CreateCustomerArgs.model_validate(args)
            from .business_actions import prepare_create_customer
            result = prepare_create_customer(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                customer_name=parsed.customer_name, phone=parsed.phone,
                email=parsed.email, address=parsed.address,
            )
        elif tool_name == "prepare_update_customer":
            parsed = UpdateCustomerArgs.model_validate(args)
            from .business_actions import prepare_update_customer
            result = prepare_update_customer(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                customer_id=parsed.customer_id, customer_name=parsed.customer_name,
                phone=parsed.phone, email=parsed.email, address=parsed.address,
            )
        elif tool_name == "prepare_create_purchase_order":
            parsed = CreatePurchaseOrderArgs.model_validate(args)
            from .business_actions import prepare_create_purchase_order
            result = prepare_create_purchase_order(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                supplier_name=parsed.supplier_name,
                items=[item.model_dump() for item in parsed.items],
                expected_delivery=parsed.expected_delivery,
            )
        elif tool_name == "prepare_receive_purchase_order":
            parsed = ReceivePurchaseOrderArgs.model_validate(args)
            from .business_actions import prepare_receive_purchase_order
            result = prepare_receive_purchase_order(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                purchase_order_id=parsed.purchase_order_id,
            )
        elif tool_name == "prepare_cancel_purchase_order":
            parsed = CancelPurchaseOrderArgs.model_validate(args)
            from .business_actions import prepare_cancel_purchase_order
            result = prepare_cancel_purchase_order(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                purchase_order_id=parsed.purchase_order_id,
            )
        elif tool_name == "prepare_create_expense":
            parsed = CreateExpenseArgs.model_validate(args)
            from .business_actions import prepare_create_expense
            result = prepare_create_expense(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                category=parsed.category, amount=parsed.amount,
                description=parsed.description, payment_method=parsed.payment_method,
                expense_date=parsed.expense_date,
            )
        elif tool_name == "prepare_multi_action_plan":
            parsed = MultiActionPlanArgs.model_validate(args)
            from .business_actions import prepare_multi_action_plan
            result = prepare_multi_action_plan(
                db, shop_id=shop_id, conversation_id=conversation_id,
                request_text=str(context.get("user_text") or ""),
                steps=[step.model_dump() for step in parsed.steps],
            )
        else:
            raise ValueError("Tool is not in the server allowlist")
    except ValidationError:
        db.rollback()
        error_code = "INVALID_TOOL_ARGUMENTS"
        result = {"success": False, "error_code": error_code, "message": "The requested tool arguments were invalid."}
    except HTTPException as exc:
        db.rollback()
        error_code = f"BACKEND_{exc.status_code}"
        result = {"success": False, "error_code": error_code, "message": str(exc.detail)[:300]}
    except (ValueError, TypeError):
        db.rollback()
        error_code = "INVALID_REQUEST"
        result = {"success": False, "error_code": error_code, "message": "The requested tool input could not be processed safely."}
    except Exception:
        db.rollback()
        error_code = "TOOL_EXECUTION_FAILED"
        result = {"success": False, "error_code": error_code, "message": "This information is temporarily unavailable. Please try again."}

    # An unfinished action becomes an editable form (what the owner already
    # said is kept; the rest is left for them to fill in) instead of another
    # chat question. Read-only; the form is re-validated on submit.
    if (
        not result.get("success")
        and "draft" not in result
        and (
            error_code in {"INVALID_TOOL_ARGUMENTS", "INVALID_REQUEST"}
            or result.get("needs_clarification")
        )
    ):
        from .drafts import build_draft_for_tool
        draft = build_draft_for_tool(db, shop_id, tool_name, args)
        if draft:
            result["draft"] = draft

    # Persist any generated draft (or bill_draft) so users can resume across restarts.
    source_channel = str(context.get("source_channel") or "text")[:20]
    needs_persist = isinstance(result, dict) and (
        (isinstance(result.get("bill_draft"), dict) and not result["bill_draft"].get("draft_id"))
        or (isinstance(result.get("draft"), dict) and not result["draft"].get("draft_id"))
    )
    if needs_persist:
        try:
            from .drafts import WORKFLOW_BUILDERS, persist_draft_payload
            if isinstance(result.get("bill_draft"), dict) and not result["bill_draft"].get("draft_id"):
                bd = result["bill_draft"]
                built = WORKFLOW_BUILDERS["create_invoice"](db, shop_id, {
                    "customer_name": bd.get("customer_name"),
                    "customer_phone": bd.get("customer_phone"),
                    "items": bd.get("items") or [],
                })
                persisted = persist_draft_payload(
                    db, shop_id=shop_id, conversation_id=conversation_id,
                    draft_payload=built, source_channel=source_channel,
                )
                bd["draft_id"] = persisted["draft_id"]
                bd["status"] = persisted["status"]
                bd["expires_at"] = persisted["expires_at"]
                result["draft"] = persisted
            elif isinstance(result.get("draft"), dict) and not result["draft"].get("draft_id"):
                persisted = persist_draft_payload(
                    db, shop_id=shop_id, conversation_id=conversation_id,
                    draft_payload=result["draft"], source_channel=source_channel,
                )
                result["draft"] = persisted
        except Exception as exc:
            # Never return an apparently editable draft that is not durable.
            db.rollback()
            import logging
            logging.getLogger(__name__).exception(
                "Could not persist agent draft tool_name=%s error=%s",
                tool_name, type(exc).__name__,
            )
            result = {
                "success": False,
                "error_code": "DRAFT_PERSIST_FAILED",
                "message": "I understood the request but could not safely save its editable draft. No business data was changed; please retry.",
            }
            error_code = error_code or "DRAFT_PERSIST_FAILED"

    audit_success = bool(result.get("success", error_code is None))
    try:
        _record_tool_execution(
            db,
            shop_id=shop_id,
            conversation_id=conversation_id,
            request_id=request_id,
            tool_name=tool_name,
            started_at=started,
            success=audit_success,
            error_code=error_code or result.get("error_code"),
        )
        # Commit the tool result (including a pending bill preview) and audit
        # record together before the graph performs another network call.
        db.commit()
    except Exception:
        db.rollback()
        import logging
        logging.getLogger(__name__).exception("Could not commit Retail Mind agent tool result and audit metadata")
        return {
            "success": False,
            "error_code": "TOOL_COMMIT_FAILED",
            "message": "The tool result could not be safely saved. Please retry after checking the relevant Retail Mind screen.",
        }
    return result
