"""
Enhanced Database Models for Hybrid Search RAG
Includes: Inventory, Attendance, Invoices, Payments, Customers, Notifications, Stock Management
"""

from sqlalchemy import Column, Integer, BigInteger, String, Float, DateTime, Boolean, ForeignKey, Text, Numeric, Date, Enum, UniqueConstraint, Index, JSON, text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from datetime import datetime, date
from datetime_utils import utc_now_naive
import enum
from db import Base

# ==================== ENUM TYPES ====================

class StockMovementType(str, enum.Enum):
    IN = "IN"
    OUT = "OUT"
    ADJUSTMENT = "ADJUSTMENT"

class AttendanceStatus(str, enum.Enum):
    PRESENT = "PRESENT"
    ABSENT = "ABSENT"
    LEAVE = "LEAVE"
    HALF_DAY = "HALF_DAY"
    LATE = "LATE"

class LeaveType(str, enum.Enum):
    VACATION = "VACATION"
    SICK = "SICK"
    PERSONAL = "PERSONAL"

class LeaveStatus(str, enum.Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"

class ContactPreference(str, enum.Enum):
    EMAIL = "EMAIL"
    WHATSAPP = "WHATSAPP"
    CALL = "CALL"
    SMS = "SMS"

class InvoiceStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    SENT = "SENT"
    PAID = "PAID"
    OVERDUE = "OVERDUE"
    PARTIAL = "PARTIAL"
    CANCELLED = "CANCELLED"

class PaymentStatus(str, enum.Enum):
    UNPAID = "UNPAID"
    PARTIAL = "PARTIAL"
    PAID = "PAID"
    OVERDUE = "OVERDUE"

class PaymentMethod(str, enum.Enum):
    CASH = "CASH"
    CARD = "CARD"
    TRANSFER = "TRANSFER"
    CHEQUE = "CHEQUE"
    ONLINE = "ONLINE"

class NotificationType(str, enum.Enum):
    PAYMENT_REMINDER = "PAYMENT_REMINDER"
    INVOICE_SENT = "INVOICE_SENT"
    PAYMENT_RECEIVED = "PAYMENT_RECEIVED"
    OVERDUE_ALERT = "OVERDUE_ALERT"
    LOW_STOCK = "LOW_STOCK"

class NotificationChannel(str, enum.Enum):
    EMAIL = "EMAIL"
    WHATSAPP = "WHATSAPP"
    SMS = "SMS"
    CALL = "CALL"

class NotificationStatus(str, enum.Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"

class TaskPriority(str, enum.Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

class TaskStatus(str, enum.Enum):
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    RESOLVED = "RESOLVED"
    FAILED = "FAILED"

class CallStatus(str, enum.Enum):
    NOT_CALLED = "NOT_CALLED"
    RINGING = "RINGING"
    ANSWERED = "ANSWERED"
    DECLINED = "DECLINED"
    FAILED = "FAILED"

class LoyaltyTransactionType(str, enum.Enum):
    EARN = "EARN"
    REDEEM = "REDEEM"
    ADJUST = "ADJUST"
    EXPIRE = "EXPIRE"

class OrderStatus(str, enum.Enum):
    PENDING = "PENDING"
    CONFIRM = "CONFIRM"
    FAILED = "FAILED"
    REFUND = "REFUND"

class UpiStatus(str, enum.Enum):
    """UPI payment status enum"""
    PENDING = "PENDING"
    CONFIRM = "CONFIRM"
    FAILED = "FAILED"
    REFUND = "REFUND"

class DeliveryStatus(str, enum.Enum):
    PENDING = "PENDING"
    OUT = "OUT"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    RETURNED = "RETURNED"

class ScoreBadge(str, enum.Enum):
    CAUTION = "CAUTION"
    REGULAR = "REGULAR"
    TRUSTED = "TRUSTED"

class OccasionType(str, enum.Enum):
    BIRTHDAY = "BIRTHDAY"
    ANNIVERSARY = "ANNIVERSARY"
    WEDDING = "WEDDING"
    CUSTOM = "CUSTOM"

class KhataTransactionType(str, enum.Enum):
    INVOICE = "INVOICE"
    PAYMENT = "PAYMENT"
    ADJUSTMENT = "ADJUSTMENT"

class OnlineOrderStatus(str, enum.Enum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    DISPATCHED = "DISPATCHED"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"
    RETURNED = "RETURNED"
    REJECTED = "REJECTED"

class WhatsappOrderStatus(str, enum.Enum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"

class PurchaseOrderStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    ORDERED = "ORDERED"
    SENT = "SENT"  # Legacy alias for ORDERED
    PENDING = "PENDING"  # Legacy client status; normalized on write
    PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED"
    RECEIVED = "RECEIVED"
    DELIVERED = "DELIVERED"  # Legacy alias for RECEIVED
    CANCELLED = "CANCELLED"

class BankReconciliationStatus(str, enum.Enum):
    MATCHED = "MATCHED"
    DISCREPANCY = "DISCREPANCY"
    PENDING = "PENDING"

class UniversalTransactionType(str, enum.Enum):
    INCOME = "INCOME"
    EXPENSE = "EXPENSE"

class GiftCardStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    REDEEMED = "REDEEMED"
    EXPIRED = "EXPIRED"


# ==================== EXISTING MODELS ====================

class OnlineCustomerAuth(Base):
    """Stores online customers (users of the Customer App) entirely separate from shop owners."""
    __tablename__ = "online_customers"
    
    id = Column(Integer, primary_key=True, nullable=False)
    user_name = Column(String(100), nullable=False)
    email = Column(String(100), unique=True, nullable=True)
    phone = Column(String(20), nullable=True, unique=True, index=True)     # Added for online store orders
    city = Column(String(100), nullable=True)     # Added for location filtering
    address = Column(Text, nullable=True)         # Added for delivery
    password = Column(String(100), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    # Incremented on password reset to revoke existing customer access/realtime tickets.
    auth_version = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime, default=utc_now_naive)

class OnlineOrderDeliveryOtp(Base):
    """One-time customer verification challenge required before an owner marks an online order delivered."""
    __tablename__ = "online_order_delivery_otps"

    id = Column(Integer, primary_key=True, nullable=False)
    order_id = Column(
        Integer,
        ForeignKey("online_orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    customer_id = Column(
        Integer,
        ForeignKey("online_customers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    otp_hash = Column(String(128), nullable=False)
    # Reversible only by the application secret; never persist the six-digit OTP as plaintext.
    otp_ciphertext = Column(String(255), nullable=True)
    otp_expires_at = Column(DateTime, nullable=False, index=True)
    otp_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    used = Column(Boolean, nullable=False, default=False, index=True)
    verified_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

class CustomerPasswordReset(Base):
    """One-time password reset tokens for online storefront customers."""
    __tablename__ = "customer_password_resets"

    id = Column(Integer, primary_key=True, nullable=False)
    customer_id = Column(
        Integer,
        ForeignKey("online_customers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash = Column(String(128), nullable=False, unique=True, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    used = Column(Boolean, nullable=False, default=False, index=True)
    created_at = Column(DateTime, server_default=func.now())

class CustomerPasswordResetOtp(Base):
    """Database-backed OTP challenge for online customer password resets."""
    __tablename__ = "customer_password_reset_otps"

    id = Column(Integer, primary_key=True, nullable=False)
    customer_id = Column(
        Integer,
        ForeignKey("online_customers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    otp_hash = Column(String(128), nullable=False)
    otp_expires_at = Column(DateTime, nullable=False, index=True)
    otp_attempts = Column(Integer, nullable=False, default=0)
    verified_at = Column(DateTime, nullable=True)
    reset_token_hash = Column(String(128), nullable=True, unique=True, index=True)
    reset_token_expires_at = Column(DateTime, nullable=True)
    used = Column(Boolean, nullable=False, default=False, index=True)
    created_at = Column(DateTime, server_default=func.now())

class User(Base):
    __tablename__ = "user_details"
    
    id = Column(Integer, primary_key=True, nullable=False)
    user_name = Column(String(100), nullable=False)
    email = Column(String(100), unique=True, nullable=False, index=True)
    password = Column(String(100), nullable=False)
    user_type = Column(String(50), default="OWNER", nullable=False, index=True)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    fcm_token = Column(String(255), nullable=True) # Added for Firebase Push Notifications
    
    # Add indexes for performance
    __table_args__ = (
        Index('idx_user_email', 'email'),
        Index('idx_user_type', 'user_type'),
        Index('idx_user_active', 'is_active'),
    )
    
    # Relationships
    products = relationship("Product", back_populates="owner")
    sales = relationship("sales", back_populates="shopkeeper")
    attendance = relationship("Attendance", back_populates="employee")
    invoices = relationship("Invoice", back_populates="user")
    customers = relationship("Customer", back_populates="user")
    
    # 🔒 SECURITY FIX: Prevent mass assignment of sensitive fields
    def __init__(self, **kwargs):
        # Only allow safe fields to be set via mass assignment
        safe_fields = {'user_name', 'email', 'password', 'user_type', 'is_active'}
        for key, value in kwargs.items():
            if key in safe_fields:
                setattr(self, key, value)
            elif key not in ['id', 'fcm_token']:  # Skip silently for protected fields
                raise ValueError(f"Cannot set protected field '{key}' via mass assignment")
    
    def to_dict(self, exclude_sensitive=True):
        """Safely convert to dictionary, excluding sensitive fields"""
        data = {
            'id': self.id,
            'user_name': self.user_name,
            'email': self.email,
            'user_type': self.user_type,
            'is_active': self.is_active,
        }
        if not exclude_sensitive:
            data['fcm_token'] = self.fcm_token
        return data


class sales(Base):
    __tablename__ = "sales"
    
    id = Column(Integer, primary_key=True)
    shopkeeper_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    product_name = Column(String(100), nullable=False)
    price = Column(Numeric(10, 2), nullable=False)
    quantity = Column(Integer, nullable=False)
    total = Column(Numeric(10, 2), nullable=False)
    sale_date = Column(Date, index=True)
    # Online-order reference used to reverse accepted sales safely on cancellation/return.
    reference_order_id = Column(Integer, nullable=True, index=True)
    # Retry-safe identity for /sync/sales (unique per shop when present).
    idempotency_key = Column(String(128), nullable=True)
    # Shop ownership and the employee who completed the sale are separate.
    seller_attribution_source = Column(String(32), nullable=False, default="OWNER", server_default="OWNER")
    sold_by_worker_id = Column(Integer, nullable=True, index=True)
    sold_by_worker_id_snapshot = Column(Integer, nullable=True, index=True)
    sold_by_worker_name_snapshot = Column(String(100), nullable=True)

    __table_args__ = (
        Index(
            "uq_sales_shop_idempotency",
            "shopkeeper_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    # 🔒 PERFORMANCE FIX: Add index on foreign key (already has index=True)
    # Relationship
    shopkeeper = relationship("User", back_populates="sales")


# ==================== NEW MODELS ====================

# ========== INVENTORY MANAGEMENT ==========

class Product(Base):
    __tablename__ = "products"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    product_name = Column(String(100), nullable=False)
    sku = Column(String(50), nullable=False, index=True)
    description = Column(Text)
    image_url = Column(Text, nullable=True)
    # Decimal stock supports loose goods sold by weight or volume (e.g. 0.500 kg).
    current_stock = Column(Numeric(12, 3), default=0)
    unit = Column(String(20), nullable=False, default="pcs", server_default="pcs")
    # Reorder threshold follows stock precision for kg/litre/loose goods.
    min_stock = Column(Numeric(12, 3), default=10)
    max_stock = Column(Integer, default=100)
    reorder_level = Column(Integer, default=20)
    unit_price = Column(Numeric(10, 2), nullable=False)
    purchase_price = Column(Numeric(10, 2), default=0)  # For margin calculation (Feature 15)
    wholesale_price = Column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    hsn_code = Column(String(16), nullable=True, index=True)
    barcode = Column(String(50), nullable=True, index=True)
    category = Column(String(50), index=True)
    is_active = Column(Boolean, default=True, index=True)  # Soft-delete: False = deleted from catalogue
    branch_id = Column(Integer, ForeignKey("retail_branches.id", ondelete="SET NULL"), nullable=True, index=True)
    
    __table_args__ = (
        # Reuse a barcode after a product is archived; only active catalog rows
        # must have a unique shop-scoped SKU.
        Index(
            "uq_products_active_shop_sku",
            "user_id",
            "sku",
            unique=True,
            postgresql_where=text("is_active IS TRUE"),
            sqlite_where=text("is_active = 1"),
        ),
        Index('idx_product_name', 'product_name'),
        Index('idx_product_sku', 'sku'),
        Index('idx_product_category', 'category'),
        Index('idx_product_active', 'is_active'),
    )
    
    # Relationships
    owner = relationship("User", back_populates="products")
    stock_movements = relationship("StockMovement", back_populates="product")
    batches = relationship("ProductBatch", back_populates="product")
    line_items = relationship("InvoiceLineItem", back_populates="product")


class ProductVoiceAlias(Base):
    """Shop-scoped, repeatedly cashier-confirmed speech alias for one catalog product."""
    __tablename__ = "product_voice_aliases"

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer,
        ForeignKey("user_details.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id = Column(
        Integer,
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    alias_text = Column(String(80), nullable=False)
    normalized_alias = Column(String(120), nullable=False)
    language_code = Column(String(16), nullable=False, default="en")
    confirmation_count = Column(Integer, nullable=False, default=1, server_default="1")
    is_active = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint(
            "user_id", "language_code", "normalized_alias",
            name="uq_product_voice_alias_shop_language_phrase",
        ),
        Index("ix_product_voice_alias_shop_language_active", "user_id", "language_code", "is_active"),
    )

class ProductVoiceAliasConfirmationEvent(Base):
    """One alias confirmation per persisted shop invoice line; replay-safe."""
    __tablename__ = "product_voice_alias_confirmation_events"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    alias_id = Column(Integer, ForeignKey("product_voice_aliases.id", ondelete="CASCADE"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    invoice_line_item_id = Column(Integer, ForeignKey("invoice_line_items.id", ondelete="CASCADE"), nullable=False)
    language_code = Column(String(16), nullable=False)
    normalized_alias = Column(String(120), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint(
            "user_id", "invoice_line_item_id",
            name="uq_voice_alias_confirmation_shop_invoice_line",
        ),
        Index(
            "ix_voice_alias_confirmation_shop_alias_created",
            "user_id", "alias_id", "created_at",
        ),
    )


class ProductCreateRequest(Base):
    """Idempotency ledger for product-create operations synced by offline clients."""
    __tablename__ = "product_create_requests"

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer,
        ForeignKey("user_details.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id = Column(String(128), nullable=False)
    product_id = Column(
        Integer,
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "operation_id",
            name="uq_product_create_user_operation",
        ),
    )


class StockMovement(Base):
    __tablename__ = "stock_movements"
    __table_args__ = (
        Index(
            "uq_stock_movement_idempotency_key",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id = Column(Integer, primary_key=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    movement_type = Column(Enum(StockMovementType, name="movement_type"), nullable=False)
    quantity = Column(Numeric(12, 3), nullable=False)
    reason = Column(String(200))  # e.g., "Purchase", "Sale", "Damage", "Inventory Adjustment"
    reference_id = Column(String(100))  # e.g., invoice_id, purchase_order_id
    # Nullable for legacy movements; new API writes always provide a stable request key.
    idempotency_key = Column(String(128), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    # Relationship
    product = relationship("Product", back_populates="stock_movements")


class ProductBatch(Base):
    __tablename__ = "product_batches"
    
    id = Column(Integer, primary_key=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    batch_number = Column(String(100), unique=True)
    manufacture_date = Column(Date)
    expiry_date = Column(Date)
    quantity = Column(Numeric(12, 3))
    
    # Relationship
    product = relationship("Product", back_populates="batches")


# ========== ATTENDANCE MANAGEMENT ==========

class Attendance(Base):
    __tablename__ = "attendance"
    
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    worker_id = Column(Integer, ForeignKey("workers.id", ondelete="SET NULL"), nullable=True)  # Track which worker (if any)
    # Stable, non-FK identity for reports after hard deletion.
    worker_id_snapshot = Column(Integer, nullable=True, index=True)
    worker_name_snapshot = Column(String(100), nullable=True)
    attendance_date = Column(Date, nullable=False)
    check_in_time = Column(DateTime)
    check_out_time = Column(DateTime)
    status = Column(Enum(AttendanceStatus, name="attendance_status"), default=AttendanceStatus.ABSENT)
    working_hours = Column(Float, default=0.0)  # Calculated automatically
    notes = Column(Text)
    
    __table_args__ = (UniqueConstraint('employee_id', 'attendance_date', 'worker_id', name='uix_employee_date_worker'),)
    
    # Relationship
    employee = relationship("User", back_populates="attendance")
    worker = relationship("Worker", foreign_keys=[worker_id])


class LeaveRequest(Base):
    __tablename__ = "leave_requests"
    
    id = Column(Integer, primary_key=True)
    # employee_id is the shop owner's user_details.id (same convention as Attendance);
    # worker_id records which worker the leave is actually for (NULL = the owner).
    employee_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    worker_id = Column(Integer, ForeignKey("workers.id", ondelete="SET NULL"), nullable=True, index=True)
    worker_id_snapshot = Column(Integer, nullable=True, index=True)
    worker_name_snapshot = Column(String(100), nullable=True)
    leave_type = Column(Enum(LeaveType, name="leave_type"), nullable=False)
    from_date = Column(Date, nullable=False)
    to_date = Column(Date, nullable=False)
    reason = Column(Text)
    status = Column(Enum(LeaveStatus, name="leave_status"), default=LeaveStatus.PENDING)
    created_at = Column(DateTime, server_default=func.now())


# ========== CUSTOMER MANAGEMENT ==========

class Customer(Base):
    __tablename__ = "customers"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_name = Column(String(100), nullable=False)
    email = Column(String(100))
    phone = Column(String(20), nullable=False, index=True)
    whatsapp_number = Column(String(20))  # For WhatsApp notifications
    address = Column(Text)
    city = Column(String(50))
    state = Column(String(50))          # Added: was missing from model
    postal_code = Column(String(20))    # Added: was missing from model
    credit_limit = Column(Numeric(10, 2), default=0)
    payment_terms = Column(String(50))  # e.g., "Net 30", "COD"
    contact_preference = Column(Enum(ContactPreference, name="contact_preference"), default=ContactPreference.EMAIL)
    is_active = Column(Boolean, default=True)  # Soft-delete: False = customer archived
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    
    # Relationship
    user = relationship("User", back_populates="customers")
    invoices = relationship("Invoice", back_populates="customer")


# ========== INVOICE & PAYMENT MANAGEMENT ==========

class Invoice(Base):
    __tablename__ = "invoices"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=True)
    customer_name = Column(String(100), nullable=True)
    customer_phone = Column(String(20), nullable=True)
    invoice_number = Column(String(50), nullable=False, index=True)
    offline_id = Column(String(50), nullable=True, index=True)  # 🔧 FIX: Removed global unique, will add per-user constraint
    invoice_date = Column(Date, server_default=func.now(), index=True)
    due_date = Column(Date, nullable=True, default=None)  # FIX: was NOT NULL causing 500 errors on invoice creation
    subtotal = Column(Numeric(10, 2), default=0)
    tax = Column(Numeric(10, 2), default=0)
    total_amount = Column(Numeric(10, 2), nullable=False)
    paid_amount = Column(Numeric(10, 2), default=0)
    status = Column(Enum(InvoiceStatus, name="invoice_status"), default=InvoiceStatus.DRAFT)
    payment_status = Column(Enum(PaymentStatus, name="payment_status"), default=PaymentStatus.UNPAID, index=True)
    payment_method = Column(String(50))
    source = Column(String(50), default="MANUAL_ENTRY") # OFFLINE_SYNC, ONLINE_ORDER, MANUAL_ENTRY
    # Seller attribution is assigned by the backend from the validated,
    # short-lived worker billing session; client-supplied worker IDs are ignored.
    # Owner-created invoices remain unattributed unless an audited manager flow
    # explicitly assigns a seller.
    sold_by_worker_id = Column(Integer, ForeignKey("workers.id", ondelete="SET NULL"), nullable=True, index=True)
    # AUTHENTICATED_WORKER is only written by a validated cashier session.
    # Legacy seller IDs without this marker are unverified historical data.
    seller_attribution_source = Column(String(32), nullable=True)
    # Stable seller identity survives the FK's ON DELETE SET NULL behavior.
    sold_by_worker_id_snapshot = Column(Integer, nullable=True, index=True)
    sold_by_worker_name_snapshot = Column(String(100), nullable=True)
    notes = Column(Text)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    branch_id = Column(Integer, ForeignKey("retail_branches.id", ondelete="SET NULL"), nullable=True, index=True)
    # Voiding is a reversible business action: retain the invoice and its lines,
    # payments, and stock movements as the permanent financial record.
    voided_at = Column(DateTime, nullable=True)
    voided_by_user_id = Column(Integer, nullable=True)
    void_reason = Column(String(255), nullable=True)
    
    # 🔧 FIX: Added unique constraint on (user_id, offline_id) for idempotency
    __table_args__ = (
        UniqueConstraint('user_id', 'invoice_number', name='uix_user_invoice_number'),
        UniqueConstraint('user_id', 'offline_id', name='uix_user_offline_id'),
    )
    
    # Relationships
    user = relationship("User", back_populates="invoices")
    customer = relationship("Customer", back_populates="invoices")
    line_items = relationship(
        "InvoiceLineItem",
        back_populates="invoice",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    payments = relationship(
        "Payment",
        back_populates="invoice",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class InvoiceLineItem(Base):
    __tablename__ = "invoice_line_items"
    
    id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"))
    description = Column(String(255))
    quantity = Column(Numeric(12, 3), nullable=False)
    unit_price = Column(Numeric(10, 2), nullable=False)
    discount_amount = Column(Numeric(10, 2), nullable=False, default=0)
    line_total = Column(Numeric(10, 2), nullable=False)
    
    # Relationships
    invoice = relationship("Invoice", back_populates="line_items")
    product = relationship("Product", back_populates="line_items")


class Payment(Base):
    __tablename__ = "payments"
    
    id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False)
    payment_method = Column(Enum(PaymentMethod, name="payment_method"), nullable=False)
    amount = Column(Numeric(10, 2), nullable=False)
    payment_date = Column(DateTime, server_default=func.now())
    reference_number = Column(String(100))  # Transaction ID, check number, etc.
    notes = Column(Text)

    # Durable offline idempotency key.
    # Retrying the same offline payment must never create a second Payment row.
    idempotency_key = Column(String(128), unique=True, nullable=True, index=True)
    idempotency_payload_hash = Column(String(64), nullable=True)
    source = Column(String(50), nullable=True)
    # Client/device-entered receipts are owner-reported, not bank-confirmed.
    # Only a signed provider callback may write PROVIDER_VERIFIED.
    verification_status = Column(String(24), nullable=False, default="OWNER_RECORDED", server_default="OWNER_RECORDED")

    # Relationship
    invoice = relationship("Invoice", back_populates="payments")


class PaymentDetectionEvent(Base):
    """Owner-device notification/SMS observation; never a settled payment row."""
    __tablename__ = "payment_detection_events"
    __table_args__ = (
        UniqueConstraint("shop_id", "event_key", name="uq_payment_detection_shop_event"),
        Index("ix_payment_detection_shop_detected", "shop_id", "detected_at"),
        Index("ix_payment_detection_shop_reference", "shop_id", "reference_id"),
        Index("ix_payment_detection_shop_decision", "shop_id", "decision"),
    )

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    event_key = Column(String(128), nullable=False)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="SET NULL"), nullable=True)
    amount = Column(Numeric(10, 2), nullable=False)
    direction = Column(String(16), nullable=False, default="unknown")
    payer_name = Column(String(120), nullable=True)
    payer_phone = Column(String(20), nullable=True)
    payer_vpa = Column(String(100), nullable=True)
    bank_name = Column(String(80), nullable=True)
    account_suffix = Column(String(4), nullable=True)
    reference_id = Column(String(100), nullable=True)
    detected_source = Column(String(80), nullable=False)
    payment_app = Column(String(40), nullable=True)
    confidence_score = Column(Numeric(5, 4), nullable=False, default=0)
    decision = Column(String(16), nullable=False, default="likely")
    verification_status = Column(String(24), nullable=False, default="unverified")
    source_event_hash = Column(String(64), nullable=True)
    detected_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class VerifiedPaymentIntent(Base):
    """Server-created payment intent; only a signed provider callback can settle it."""
    __tablename__ = "verified_payment_intents"

    id = Column(Integer, primary_key=True)
    public_reference = Column(String(64), nullable=False, unique=True, index=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(40), nullable=False, default="bank_psp")
    amount_paise = Column(BigInteger, nullable=False)
    currency = Column(String(3), nullable=False, default="INR")
    destination_vpa = Column(String(100), nullable=False)
    status = Column(String(24), nullable=False, default="PENDING", index=True)
    provider_transaction_id = Column(String(128), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    expires_at = Column(DateTime, nullable=False)
    confirmed_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_transaction_id",
            name="uq_verified_payment_provider_txn",
        ),
        Index(
            "ix_verified_payment_shop_invoice_status",
            "shop_id",
            "invoice_id",
            "status",
        ),
    )


# ========== NOTIFICATION & ESCALATION ==========

class InAppNotification(Base):
    """Durable, owner-scoped notification inbox populated by Kafka consumers."""

    __tablename__ = "in_app_notifications"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    recipient_user_id = Column(
        Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False
    )
    shop_id = Column(
        Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False
    )
    event_id = Column(String(36), nullable=False)
    dedupe_key = Column(String(190), nullable=False, unique=True)
    notification_type = Column(String(40), nullable=False)
    title = Column(String(140), nullable=False)
    body = Column(Text, nullable=False)
    data = Column(JSON, nullable=False, default=dict)
    subject_type = Column(String(40), nullable=True)
    subject_id = Column(BigInteger, nullable=True)
    is_resolved = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    read_at = Column(DateTime(timezone=True), nullable=True)
    push_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    push_next_attempt_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    push_sent_at = Column(DateTime(timezone=True), nullable=True)
    push_dead_lettered_at = Column(DateTime(timezone=True), nullable=True)
    push_last_error = Column(String(120), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_in_app_notifications_push_pending", "push_sent_at", "push_dead_lettered_at", "push_next_attempt_at", "id"),
        Index("ix_in_app_notifications_recipient_created", "recipient_user_id", "id"),
        Index("ix_in_app_notifications_read_retention", "read_at", "created_at", "id"),
        Index("ix_in_app_notifications_shop_unread", "shop_id", "read_at", "id"),
        Index("ix_in_app_notifications_subject_active", "shop_id", "subject_type", "subject_id", "is_resolved"),
    )


class Notification(Base):
    __tablename__ = "notifications"
    
    id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"))
    notification_type = Column(Enum(NotificationType, name="notification_type"), nullable=False)
    channel = Column(Enum(NotificationChannel, name="notification_channel"), nullable=False)
    recipient = Column(String(255), nullable=False)  # Email, phone, or contact number
    message = Column(Text)
    status = Column(Enum(NotificationStatus, name="notification_status"), default=NotificationStatus.PENDING)
    attempted_at = Column(DateTime)
    sent_at = Column(DateTime)
    error_message = Column(Text)
    
    # Relationship
    invoice = relationship("Invoice")


class AgentEscalation(Base):
    __tablename__ = "agent_escalations"
    
    id = Column(Integer, primary_key=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False)
    agent_id = Column(Integer, ForeignKey("user_details.id", ondelete="SET NULL"))
    escalation_reason = Column(String(200))  # e.g., "PAYMENT_OVERDUE_7_DAYS", "MULTIPLE_REMINDERS_IGNORED"
    escalation_level = Column(Integer, default=1)  # 1, 2, 3 (increasing severity)
    priority = Column(Enum(TaskPriority, name="task_priority"), default=TaskPriority.MEDIUM)
    status = Column(Enum(TaskStatus, name="task_status"), default=TaskStatus.PENDING)
    call_initiated = Column(Boolean, default=False)
    call_timestamp = Column(DateTime)
    call_duration = Column(Integer)  # in seconds
    call_status = Column(Enum(CallStatus, name="call_status"), default=CallStatus.NOT_CALLED)
    notes = Column(Text)
    resolution_date = Column(DateTime)


class Token(Base):
    __tablename__ = "tokens"
    
    id = Column(Integer, primary_key=True)
    token = Column(String(64), unique=True, nullable=False)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)


# ==================== SESSION MANAGEMENT ====================

class PlatformAdmin(Base):
    """Explicitly provisioned platform-wide administrative access.

    No registration or self-service route creates these memberships. Provision
    and revoke records only through a controlled operator/database process.
    """
    __tablename__ = "platform_admins"

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer,
        ForeignKey("user_details.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    revoked_at = Column(DateTime, nullable=True)


class RefreshToken(Base):
    """7-day auto-login tokens for persistent sessions"""
    __tablename__ = "refresh_tokens"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    # Legacy plaintext column is nullable for schema-transition compatibility; new code never writes it.
    token = Column(String(500), unique=True, nullable=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    expires_at = Column(DateTime, nullable=False)  # 7 days from creation
    is_valid = Column(Boolean, default=True)


class SessionToken(Base):
    """Active session tracking"""
    __tablename__ = "session_tokens"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    # Legacy plaintext column is nullable for schema-transition compatibility; new code never writes it.
    access_token = Column(String(500), unique=True, nullable=True)
    access_token_hash = Column(String(64), nullable=False, unique=True)
    refresh_token_id = Column(Integer, ForeignKey("refresh_tokens.id", ondelete="CASCADE"))
    device_id = Column(String(200))  # For multi-device tracking
    is_active = Column(Boolean, default=True)
    last_activity = Column(DateTime, server_default=func.now(), onupdate=func.now())


class OfflineDataQueue(Base):
    """Queue offline sales/transactions until sync"""
    __tablename__ = "offline_data_queue"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    data_type = Column(String(50))  # "sale", "customer", "inventory"
    data_payload = Column(Text)  # JSON data
    synced = Column(Boolean, default=False)
    sync_timestamp = Column(DateTime)



class ShopSettings(Base):
    """
    Business configuration and preferences for a shop.
    Includes business hours, tax settings, payment preferences, and more.
    """
    __tablename__ = "shop_settings"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("shop_profiles.id", ondelete="CASCADE"), unique=True, nullable=False)
    
    # Business Hours
    monday_open = Column(String(10), default="09:00")  # HH:MM format
    monday_close = Column(String(10), default="21:00")
    monday_closed = Column(Boolean, default=False)
    
    tuesday_open = Column(String(10), default="09:00")
    tuesday_close = Column(String(10), default="21:00")
    tuesday_closed = Column(Boolean, default=False)
    
    wednesday_open = Column(String(10), default="09:00")
    wednesday_close = Column(String(10), default="21:00")
    wednesday_closed = Column(Boolean, default=False)
    
    thursday_open = Column(String(10), default="09:00")
    thursday_close = Column(String(10), default="21:00")
    thursday_closed = Column(Boolean, default=False)
    
    friday_open = Column(String(10), default="09:00")
    friday_close = Column(String(10), default="21:00")
    friday_closed = Column(Boolean, default=False)
    
    saturday_open = Column(String(10), default="09:00")
    saturday_close = Column(String(10), default="21:00")
    saturday_closed = Column(Boolean, default=False)
    
    sunday_open = Column(String(10), default="09:00")
    sunday_close = Column(String(10), default="21:00")
    sunday_closed = Column(Boolean, default=True)
    
    timezone = Column(String(50), default="Asia/Kolkata")
    
    # Tax Configuration
    tax_type = Column(String(20), default="GST")  # "GST", "VAT", "FLAT_RATE"
    igst_percentage = Column(Float, default=18.0)
    sgst_percentage = Column(Float, default=9.0)
    utgst_percentage = Column(Float, default=9.0)
    flat_tax_percentage = Column(Float, default=0.0)
    
    # Payment Methods Configuration
    accept_cash = Column(Boolean, default=True)
    accept_card = Column(Boolean, default=True)
    accept_upi = Column(Boolean, default=True)
    accept_bank_transfer = Column(Boolean, default=True)
    accept_cheque = Column(Boolean, default=False)
    accept_wallet = Column(Boolean, default=False)
    
    card_payment_gateway = Column(String(50))  # "Razorpay", "PayU", "Stripe"
    upi_merchant_id = Column(String(100))
    
    # Preferences
    currency_code = Column(String(3), default="INR")
    language = Column(String(10), default="en")
    theme_mode = Column(String(20), default="light")  # "light", "dark", "auto"
    receipt_format = Column(String(20), default="detailed")  # "detailed", "minimal", "full"
    
    # Notifications & Alerts
    low_stock_alert_threshold = Column(Integer, default=10)
    send_email_on_sale = Column(Boolean, default=True)
    send_sms_on_sale = Column(Boolean, default=False)
    send_notification_on_order = Column(Boolean, default=True)
    
    # Advanced Settings
    enable_inventory_tracking = Column(Boolean, default=True)
    enable_customer_loyalty = Column(Boolean, default=True)
    enable_batch_tracking = Column(Boolean, default=True)
    enable_multi_branch = Column(Boolean, default=False)
    
    
    # Timestamps
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)
    
    # Relationships
    shop_profile = relationship("ShopProfile", back_populates="shop_settings")


# ==================== FEATURE 7: CUSTOMER LOYALTY POINTS ====================

class LoyaltyTier(Base):
    """Loyalty tier definitions: Bronze, Silver, Gold"""
    __tablename__ = "loyalty_tiers"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    tier_name = Column(String(50), nullable=False)  # Bronze, Silver, Gold
    tier_level = Column(Integer, nullable=False)  # 1, 2, 3
    min_points = Column(Integer, default=0)  # Min points to reach this tier
    discount_percentage = Column(Float, default=0)  # Discount when redeeming


class CustomerLoyalty(Base):
    """Track loyalty points for customers"""
    __tablename__ = "customer_loyalty"
    
    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    total_points = Column(Integer, default=0)
    points_redeemed = Column(Integer, default=0)
    available_points = Column(Integer, default=0)
    current_tier_id = Column(Integer, ForeignKey("loyalty_tiers.id"))
    tier_updated_at = Column(DateTime)
    last_tier_bump_notified = Column(Boolean, default=False)


class LoyaltyTransaction(Base):
    """Point transactions: earning and redemption"""
    __tablename__ = "loyalty_transactions"
    
    id = Column(Integer, primary_key=True)
    customer_loyalty_id = Column(Integer, ForeignKey("customer_loyalty.id", ondelete="CASCADE"), nullable=False)
    transaction_type = Column(Enum(LoyaltyTransactionType, name="loyalty_transaction_type"), nullable=False)
    points = Column(Integer, nullable=False)
    reference_id = Column(String(100))  # invoice_id, sale_id
    notes = Column(Text)


# ==================== FEATURE 8: UPI COLLECTIONS DASHBOARD ====================

class UpiLedger(Base):
    """Track all UPI payments separately for reconciliation"""
    __tablename__ = "upi_ledger"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("shop_profiles.id", ondelete="CASCADE"))
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"))
    upi_id = Column(String(100))  # Which UPI ID received this
    amount = Column(Numeric(10, 2), nullable=False)
    upi_reference = Column(String(100), unique=True)  # Transaction ref
    customer_upi = Column(String(100))  # Payer UPI
    status = Column(Enum(UpiStatus, name="upi_status"), default=UpiStatus.PENDING)
    payment_date = Column(DateTime, server_default=func.now())


# ==================== FEATURE 10: HOME DELIVERY TRACKING ====================

class Delivery(Base):
    """Home delivery orders"""
    __tablename__ = "deliveries"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("shop_profiles.id", ondelete="CASCADE"))
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"))
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"))
    delivery_address = Column(Text, nullable=False)
    delivery_date = Column(Date)
    delivery_time = Column(String(20))  # HH:MM format
    assigned_to = Column(String(100))  # Delivery staff name
    special_instructions = Column(Text)


class DeliveryTracking(Base):
    """Track delivery status updates"""
    __tablename__ = "delivery_tracking"
    
    id = Column(Integer, primary_key=True)
    delivery_id = Column(Integer, ForeignKey("deliveries.id", ondelete="CASCADE"), nullable=False)
    status = Column(Enum(DeliveryStatus, name="delivery_status"), nullable=False)
    status_timestamp = Column(DateTime, server_default=func.now())
    staff_name = Column(String(100))
    notes = Column(Text)
    location_lat = Column(Float)  # GPS coordinates
    location_lng = Column(Float)


# ==================== FEATURE 9: SAVED BILL TEMPLATES ====================

class BillingTemplate(Base):
    """Save frequently used bill structures"""
    __tablename__ = "billing_templates"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    template_name = Column(String(100), nullable=False)
    template_data = Column(Text)  # JSON: [{product_id, qty, price}, ...]
    last_used = Column(DateTime)


# ==================== FEATURE 11: MULTI-STAFF BILLING COUNTERS ====================

class BillingCounter(Base):
    """Track which staff member + counter processed the sale"""
    __tablename__ = "billing_counters"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    staff_name = Column(String(100), nullable=False)
    counter_number = Column(Integer, nullable=False)
    billing_pin = Column(String(255), nullable=False)  # Hashed PIN
    is_active = Column(Boolean, default=True)


class SalesByCounter(Base):
    """Link sales to staff + counter"""
    __tablename__ = "sales_by_counter"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("shop_profiles.id", ondelete="CASCADE"))
    counter_id = Column(Integer, ForeignKey("billing_counters.id"))
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="CASCADE"))
    staff_name = Column(String(100))
    counter_number = Column(Integer)
    sale_date = Column(Date)
    sale_amount = Column(Numeric(10, 2))


# ==================== FEATURE 13: CUSTOMER CREDIT SCORING ====================

class CustomerCreditScore(Base):
    """Credit scoring for customers"""
    __tablename__ = "customer_credit_scores"
    
    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    credit_score = Column(Integer, default=50)  # 0-100
    score_badge = Column(Enum(ScoreBadge, name="score_badge"), default=ScoreBadge.REGULAR)
    suggested_credit_limit = Column(Numeric(10, 2), default=0)
    
    # Scoring factors
    total_purchases = Column(Integer, default=0)
    on_time_payments = Column(Integer, default=0)
    late_payments = Column(Integer, default=0)
    days_since_last_purchase = Column(Integer, default=999)
    avg_days_to_pay = Column(Float, default=0)
    
    last_calculated = Column(DateTime)


# ==================== FEATURE 14: BIRTHDAY AUTO-DISCOUNTS ====================

class CustomerOccasion(Base):
    """Track customer birthdays and other occasions"""
    __tablename__ = "customer_occasions"
    
    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False)
    occasion_type = Column(Enum(OccasionType, name="occasion_type"), nullable=False)
    occasion_date = Column(Date, nullable=False)  # MM-DD format for annual
    discount_percentage = Column(Float, default=10)
    last_notification_sent = Column(DateTime)


# ==================== FEATURE 16: DAILY WHATSAPP REPORT ====================

class DailyReport(Base):
    """Daily aggregated report for WhatsApp"""
    __tablename__ = "daily_reports"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    report_date = Column(Date, nullable=False)
    
    total_revenue = Column(Numeric(12, 2), default=0)
    total_expenses = Column(Numeric(12, 2), default=0)
    total_profit = Column(Numeric(12, 2), default=0)
    bill_count = Column(Integer, default=0)
    
    top_product_id = Column(Integer, ForeignKey("products.id"))
    top_product_name = Column(String(100))
    # Stock movement quantities support three decimal places (e.g. kg/litre).
    top_product_qty = Column(Numeric(12, 3), default=0)
    
    cash_collected = Column(Numeric(10, 2), default=0)
    upi_collected = Column(Numeric(10, 2), default=0)
    card_collected = Column(Numeric(10, 2), default=0)
    transfer_collected = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    cheque_collected = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    upi_verified_collected = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    upi_unverified_collected = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    credit_outstanding = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    unmatched_receipts = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    payment_ledger_overage = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    
    whatsapp_sent = Column(Boolean, default=False)
    whatsapp_sent_at = Column(DateTime)


# ==================== FEATURE 3: FESTIVAL STOCK PREDICTOR ====================

class FestivalEvent(Base):
    """Indian festival calendar with last year comparison"""
    __tablename__ = "festival_events"
    
    id = Column(Integer, primary_key=True)
    festival_name = Column(String(100), nullable=False)  # Diwali, Holi, Eid, Pongal
    festival_date = Column(Date, nullable=False)
    festival_year = Column(Integer, nullable=False)
    days_until = Column(Integer)  # Calculated
    top_products_last_year = Column(Text)  # JSON: [{product_id, name, qty_sold}, ...]


# ==================== FEATURE 4: CHATBOT CONTEXT ====================

class ChatbotContext(Base):
    """Store shop context for chatbot API calls"""
    __tablename__ = "chatbot_context"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), unique=True, nullable=False)
    shop_name = Column(String(100))
    shop_type = Column(String(100))
    location = Column(String(300))
    top_5_products = Column(Text)  # JSON: [{id, name, revenue}, ...]
    last_10_sales = Column(Text)  # JSON: [{product, qty, amount, date}, ...]
    total_customers = Column(Integer, default=0)
    avg_sale_value = Column(Numeric(10, 2), default=0)
    last_updated = Column(DateTime, server_default=func.now(), onupdate=func.now())

# ==================== WORKER / STAFF MANAGEMENT ====================

class Worker(Base):
    """
    Staff / Worker details as managed in the application.
    Includes salary, position, and access PIN for attendance tracking.
    """
    __tablename__ = "workers"
    # Attendance PINs must be unique within one shop. Empty legacy values are
    # excluded so existing records can be migrated without forcing a PIN reset.
    __table_args__ = (
        Index(
            "uq_workers_shopkeeper_pin",
            "shopkeeper_id",
            "pin",
            unique=True,
            postgresql_where=text("pin IS NOT NULL AND trim(pin) <> ''"),
            sqlite_where=text("pin IS NOT NULL AND trim(pin) <> ''"),
        ),
    )

    id = Column(Integer, primary_key=True)
    shopkeeper_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(100), nullable=False)
    phone = Column(String(20))
    address = Column(Text)
    salary = Column(Numeric(10, 2), default=0)
    assigned_work = Column(String(200))
    position = Column(String(100), default="Staff")
    join_date = Column(Date, server_default=func.now())
    status = Column(String(20), default="active")  # active, inactive, suspended
    pin = Column(String(10))  # Legacy attendance PIN; not used for billing login.
    billing_pin_hash = Column(String(255), nullable=True)
    billing_auth_version = Column(Integer, nullable=False, default=1, server_default="1")
    billing_pin_failed_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    billing_pin_locked_until = Column(DateTime, nullable=True)

    # Relationship to shopkeeper (User)
    shopkeeper = relationship("User", foreign_keys=[shopkeeper_id])
    attendance = relationship("Attendance", foreign_keys="Attendance.worker_id", back_populates="worker")


class WorkerIdentityArchive(Base):
    """Immutable identity record retained after operational worker deletion."""
    __tablename__ = "worker_identity_archive"

    worker_id = Column(Integer, primary_key=True)  # Original workers.id; no FK.
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    worker_name = Column(String(100), nullable=False)
    position = Column(String(100), nullable=True)
    salary = Column(Numeric(10, 2), nullable=True)
    join_date = Column(Date, nullable=True)
    deleted_at = Column(DateTime, nullable=False, server_default=func.now())


class WorkerOfflineAttributionProof(Base):
    """Sync-only grant for bills queued before a worker was hard-deleted."""
    __tablename__ = "worker_offline_attribution_proofs"
    __table_args__ = (
        Index("uq_worker_offline_proof_hash", "offline_attribution_hash", unique=True),
        Index("ix_worker_offline_proof_lookup", "shop_id", "worker_id", "session_id", "expires_at"),
    )

    id = Column(Integer, primary_key=True)
    worker_id = Column(Integer, nullable=False, index=True)  # No FK to workers.
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    session_id = Column(Integer, nullable=False, index=True)  # Original session id; no FK.
    worker_name = Column(String(100), nullable=False)
    billing_auth_version = Column(Integer, nullable=False)
    offline_attribution_hash = Column(String(64), nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class WorkerBillingSession(Base):
    """Revocable, short-lived access session for an individual cashier."""
    __tablename__ = "worker_billing_sessions"
    __table_args__ = (
        Index("ix_worker_billing_session_worker_active", "worker_id", "revoked_at", "expires_at"),
        Index("ix_worker_billing_session_shop_active", "shop_id", "revoked_at", "expires_at"),
        Index("uq_worker_billing_session_offline_attribution_hash", "offline_attribution_hash", unique=True),
    )

    id = Column(Integer, primary_key=True)
    worker_id = Column(Integer, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    offline_attribution_hash = Column(String(64), nullable=True)
    offline_attribution_expires_at = Column(DateTime, nullable=True, index=True)
    device_id = Column(String(100), nullable=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    last_seen_at = Column(DateTime, nullable=True)





# ==================== KHATA / LEDGER MANAGEMENT ====================

class KhataBalance(Base):
    """Customer credit ledger (Khata) - tracks outstanding balance"""
    __tablename__ = "khata_balances"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    # Phone is optional for owner-entered name-only Khata customers. When
    # present it remains unique within a shop; name-only accounts are uniquely
    # indexed by normalized name within that same shop.
    customer_phone = Column(String(20), nullable=True, index=True)
    customer_name = Column(String(100))
    khata_balance = Column(Numeric(12, 2), default=0)  # Outstanding amount
    last_transaction = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint('shop_id', 'customer_phone', name='uix_shop_customer_khata'),
        Index(
            "uq_shop_name_only_khata",
            "shop_id",
            func.lower(customer_name),
            unique=True,
            postgresql_where=text(
                "customer_phone IS NULL AND customer_name IS NOT NULL AND btrim(customer_name) <> ''"
            ),
            sqlite_where=text(
                "customer_phone IS NULL AND customer_name IS NOT NULL AND trim(customer_name) <> ''"
            ),
        ),
    )


class KhataHistory(Base):
    """Transaction history for khata (invoices created, payments received)"""
    __tablename__ = "khata_history"
    
    id = Column(Integer, primary_key=True)
    khata_id = Column(Integer, ForeignKey("khata_balances.id", ondelete="CASCADE"), nullable=False)
    transaction_type = Column(Enum(KhataTransactionType, name="khata_transaction_type"), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    # These columns are present in the original Alembic schema and used by khata_ledger.py.
    reference_id = Column(String(100), nullable=True)
    description = Column(String(200), nullable=True)
    transaction_date = Column(DateTime, server_default=func.now())
    # Non-NULL values are reserved for idempotent assistant ledger movements.
    idempotency_key = Column(String(128), nullable=True)

    __table_args__ = (
        Index("uq_khata_history_idempotency_key", "idempotency_key", unique=True),
    )


class PasswordReset(Base):
    """Store hashed owner OTP challenges and legacy reset-token records.

    Public token-based owner reset routes are retired. Plaintext reset tokens
    and OTPs must never be returned to an unauthenticated API caller.
    """
    __tablename__ = "password_resets"

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(128), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, server_default=func.now())

    # Relationship for convenience
    user = relationship("User", foreign_keys=[user_id])
    reference_id = Column(String(100))  # invoice_number or payment_id
    description = Column(String(200))
    transaction_date = Column(DateTime, server_default=func.now())


class EmailOtpChallenge(Base):
    """Database-backed one-time email OTP with expiry and attempt tracking."""
    __tablename__ = "email_otp_challenges"

    id = Column(Integer, primary_key=True)
    email = Column(String(255), nullable=False, index=True)
    purpose = Column(String(64), nullable=False, default="Verification", server_default="Verification", index=True)
    otp_hash = Column(String(64), nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)
    attempts = Column(Integer, nullable=False, default=0)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        Index(
            "ix_email_otp_email_purpose_created",
            "email",
            "purpose",
            "created_at",
        ),
        Index(
            "uq_email_otp_one_active_per_email",
            "email",
            unique=True,
            postgresql_where=text("used_at IS NULL"),
            sqlite_where=text("used_at IS NULL"),
        ),
    )


# ==================== EXPENSE TRACKING ====================

class ShopExpense(Base):
    """Track shop expenses with optional retry-safe write identity."""
    __tablename__ = "shop_expenses"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    category = Column(String(50), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    description = Column(String(200))
    # Links sale-loss adjustments to the originating invoice for safe reversal.
    reference_id = Column(String(100), nullable=True, index=True)
    expense_date = Column(Date, nullable=False, index=True)
    payment_method = Column(String(50))
    idempotency_key = Column(String(128), nullable=True)
    branch_id = Column(Integer, ForeignKey("retail_branches.id", ondelete="SET NULL"), nullable=True, index=True)

    __table_args__ = (
        Index(
            "uq_shop_expense_shop_idempotency",
            "shop_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

# ==================== ONLINE STORE & SHOP PROFILE ====================

class ShopProfile(Base):
    """
    Streamlined ShopProfile containing ONLY the fields the flutter app and backend actively use.
    """
    __tablename__ = "shop_profiles"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, unique=True)
    
    # Basic Shop Information
    shop_name = Column(String(200), nullable=False)
    shop_tagline = Column(String(500))
    shop_description = Column(Text)
    shop_type = Column(String(100), default="General")  
    
    # Contact Information
    phone = Column(String(20))
    email = Column(String(100))
    website = Column(String(200))
    gst_number = Column(String(50))
    logo_url = Column(String(500))
    # Store image bytes in the database so logos survive container restarts/redeploys.
    logo_base64 = Column(Text)
    logo_content_type = Column(String(100))
    
    # Geographic Location (BUG-B12)
    latitude = Column(Float, index=True, nullable=True)
    longitude = Column(Float, index=True, nullable=True)
    
    # Location Information
    address = Column(Text)
    address_line1 = Column(String(200))
    address_line2 = Column(String(200))
    location = Column(String(300))
    latitude = Column(Float)
    longitude = Column(Float)
    city = Column(String(100))
    state = Column(String(100))
    postal_code = Column(String(10))
    
    # Essential Payment & Config
    upi_id = Column(String(100))
    upi_ids = Column(Text)  # JSON string
    shop_categories = Column(Text)  # JSON string
    is_online_store_enabled = Column(Boolean, default=False)
    # Online-store configuration. These values are shop-level source of truth,
    # not device-local preferences.
    online_setup_fee = Column(Numeric(10, 2), nullable=False, default=0)
    online_min_order = Column(Numeric(10, 2), nullable=False, default=0)
    online_delivery_fee = Column(Numeric(10, 2), nullable=False, default=0)
    online_offer_delivery = Column(Boolean, nullable=False, default=True)
    online_offer_pickup = Column(Boolean, nullable=False, default=True)
    online_accept_cod = Column(Boolean, nullable=False, default=True)
    online_accept_online = Column(Boolean, nullable=False, default=False)
    # Marketplace reputation is maintained from verified customer order reviews.
    rating_score = Column(Float, nullable=False, default=0.0)
    rating_count = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, default=True)
    
    # Additional Business Details
    pan_number = Column(String(50))
    registration_number = Column(String(100))
    contact_person_name = Column(String(100))
    contact_person_phone = Column(String(20))
    contact_person_email = Column(String(100))
    
    # Branding
    color_primary = Column(String(20))
    color_secondary = Column(String(20))
    logo_file_path = Column(String(500))
    logo_version = Column(Integer, default=0)
    
    # Timestamps
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)

    # Relationships
    shop_settings = relationship("ShopSettings", back_populates="shop_profile", uselist=False, cascade="all, delete-orphan")

class OnlineOrder(Base):
    """Customer orders placed via the separate customer login"""
    __tablename__ = "online_orders"
    __table_args__ = (
        Index("ix_online_orders_shop_status", "shop_id", "order_status"),
        Index(
            "uq_online_order_shop_payment_key",
            "shop_id",
            "payment_detection_key",
            unique=True,
        ),
        Index(
            "uq_online_order_request_idempotency",
            "shop_id",
            "customer_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "ix_online_orders_upi_pending_reservation",
            "created_at",
            postgresql_where=text(
                "payment_method = 'UPI' AND payment_status = 'PENDING' "
                "AND order_status IN ('PENDING', 'ACCEPTED')"
            ),
            sqlite_where=text(
                "payment_method = 'UPI' AND payment_status = 'PENDING' "
                "AND order_status IN ('PENDING', 'ACCEPTED')"
            ),
        ),
    )
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    customer_id = Column(Integer, nullable=False) # In future, link to a CustomerUser table
    order_status = Column(Enum(OnlineOrderStatus, name="online_order_status"), default=OnlineOrderStatus.PENDING)
    total_amount = Column(Numeric(10, 2), nullable=False)
    # Payment state is independent from order fulfilment state. UPI is marked
    # paid only after an authenticated owner-device notification match; COD is
    # settled at delivery through the existing owner workflow.
    payment_method = Column(String(20), nullable=False, default="COD", server_default="COD")
    fulfillment_method = Column(String(16), nullable=False, default="DELIVERY", server_default="DELIVERY")
    payment_status = Column(String(24), nullable=False, default="COD_DUE", server_default="COD_DUE")
    payment_reference = Column(String(128), nullable=True)
    # Records that a PAID state came from owner-device notification matching, not a provider webhook.
    payment_confirmation_source = Column(String(50), nullable=True)
    payment_detection_key = Column(String(128), nullable=True)
    payment_confirmed_at = Column(DateTime, nullable=True)
    # Snapshot of the online-only setup fee applied to this order.
    online_setup_fee = Column(Numeric(10, 2), nullable=False, default=0)
    coupon_code = Column(String(50), nullable=True)
    discount_amount = Column(Numeric(12, 2), nullable=False, default=0)
    delivery_address = Column(Text)
    items_json = Column(Text, nullable=False) # JSON: [{product_id, name, qty, price}, ...]
    idempotency_key = Column(String(128), nullable=True, index=True)
    # Hash of normalized checkout intent; rejects changed-cart idempotency replays.
    idempotency_payload_hash = Column(String(64), nullable=True)
    branch_id = Column(Integer, ForeignKey("retail_branches.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime, server_default=func.now())

class ShopReview(Base):
    """Verified customer review attached to a completed online order."""
    __tablename__ = "shop_reviews"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("online_orders.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("online_customers.id", ondelete="CASCADE"), nullable=False, index=True)
    rating = Column(Integer, nullable=False)
    comment = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

class WhatsappOrder(Base):
    """Customer orders placed via WhatsApp and shared to the app"""
    __tablename__ = "whatsapp_orders"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    sender_number = Column(String(20), nullable=True)
    raw_text = Column(Text, nullable=False)
    parsed_items_json = Column(Text, nullable=True)
    status = Column(Enum(WhatsappOrderStatus, name="whatsapp_order_status"), default=WhatsappOrderStatus.PENDING)
    total_amount = Column(Numeric(10, 2), default=0.00)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

# ==================== PURCHASE ORDERS & INVENTORY ====================

class PurchaseOrder(Base):
    """Orders placed to wholesalers for restocking."""
    __tablename__ = "purchase_orders"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    supplier_name = Column(String(100), nullable=False)
    status = Column(Enum(PurchaseOrderStatus, name="purchase_order_status"), default=PurchaseOrderStatus.DRAFT)
    total_cost = Column(Numeric(12, 2), default=0)
    items_json = Column(Text, nullable=False)
    idempotency_key = Column(String(128), nullable=True)
    expected_delivery = Column(Date)
    branch_id = Column(Integer, ForeignKey("retail_branches.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("shop_id", "idempotency_key", name="uq_purchase_order_shop_idempotency"),
    )

# ==================== BANK RECONCILIATION & TRANSACTIONS ====================

class BankReconciliation(Base):
    """Append-only daily record comparing expected UPI collections to bank deposits."""
    __tablename__ = "bank_reconciliations"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    recon_date = Column(Date, nullable=False, index=True)
    expected_upi_amount = Column(Numeric(12, 2), default=0, nullable=False)
    actual_bank_deposit = Column(Numeric(12, 2), default=0, nullable=False)
    status = Column(Enum(BankReconciliationStatus, name="bank_reconciliation_status"), default=BankReconciliationStatus.PENDING, nullable=False)
    notes = Column(Text)
    idempotency_key = Column(String(128), nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        Index(
            "uq_bank_reconciliation_shop_idempotency",
            "shop_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

class UniversalTransaction(Base):
    """Enterprise Tracker: Unified journal for ALL money in/out (Sales, Expense, Khata, PO)"""
    __tablename__ = "universal_transactions"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    tx_type = Column(Enum(UniversalTransactionType, name="universal_transaction_type"), nullable=False)
    category = Column(String(50)) # SALE, KHATA_REPAY, EXPENSE, PO_PAYMENT, SALARY
    amount = Column(Numeric(12, 2), nullable=False)
    reference_id = Column(String(100)) # ID to link back to the exact invoice/expense
    description = Column(String(200))
    tx_date = Column(DateTime, server_default=func.now())

# =# ==================== RETAIL GROWTH SUITE ====================

class RetailBranch(Base):
    """Owner-managed branch/warehouse context for multi-location retail."""
    __tablename__ = "retail_branches"

    id = Column(Integer, primary_key=True)
    owner_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    code = Column(String(40), nullable=False)
    address = Column(Text)
    city = Column(String(100))
    state = Column(String(100))
    postal_code = Column(String(20))
    phone = Column(String(30))
    is_primary = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("owner_id", "code", name="uix_branch_owner_code"),
    )


class OnlineOrderReturn(Base):
    """Customer-initiated return/refund lifecycle for online orders."""
    __tablename__ = "online_order_returns"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("online_orders.id", ondelete="CASCADE"), nullable=False, index=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id = Column(Integer, ForeignKey("online_customers.id", ondelete="CASCADE"), nullable=False, index=True)
    reason = Column(Text, nullable=False)
    status = Column(String(40), default="REQUESTED", nullable=False, index=True)
    refund_amount = Column(Numeric(12, 2), default=0, nullable=False)
    stock_restored = Column(Boolean, default=False, nullable=False)
    customer_note = Column(Text)
    owner_note = Column(Text)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    processed_at = Column(DateTime)


class RetailCoupon(Base):
    """Coupon/promotion engine for online checkout."""
    __tablename__ = "retail_coupons"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    code = Column(String(50), nullable=False)
    discount_type = Column(String(20), nullable=False, default="PERCENT")
    discount_value = Column(Numeric(12, 2), nullable=False)
    minimum_order_amount = Column(Numeric(12, 2), default=0, nullable=False)
    maximum_discount = Column(Numeric(12, 2), nullable=True)
    usage_limit = Column(Integer, nullable=True)
    used_count = Column(Integer, default=0, nullable=False)
    starts_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("shop_id", "code", name="uix_coupon_shop_code"),
    )


class OnlineCustomerLoyalty(Base):
    """Loyalty wallet for customer-web accounts."""
    __tablename__ = "online_customer_loyalty"

    id = Column(Integer, primary_key=True)
    customer_id = Column(Integer, ForeignKey("online_customers.id", ondelete="CASCADE"), nullable=False, index=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    points_balance = Column(Integer, default=0, nullable=False)
    lifetime_earned = Column(Integer, default=0, nullable=False)
    lifetime_redeemed = Column(Integer, default=0, nullable=False)
    tier = Column(String(30), default="Member", nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("customer_id", "shop_id", name="uix_online_loyalty_customer_shop"),
    )


class OnlineLoyaltyTransaction(Base):
    """Auditable online loyalty earn/redeem transactions."""
    __tablename__ = "online_loyalty_transactions"

    id = Column(Integer, primary_key=True)
    loyalty_id = Column(Integer, ForeignKey("online_customer_loyalty.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(Integer, ForeignKey("online_orders.id", ondelete="SET NULL"), nullable=True, index=True)
    transaction_type = Column(String(20), nullable=False)
    points = Column(Integer, nullable=False)
    note = Column(Text)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class OnlineDeliveryAssignment(Base):
    """Delivery assignment lifecycle for online orders."""
    __tablename__ = "online_delivery_assignments"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("online_orders.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    driver_name = Column(String(100), nullable=False)
    driver_phone = Column(String(30))
    status = Column(String(30), default="ASSIGNED", nullable=False, index=True)
    notes = Column(Text)
    assigned_at = Column(DateTime, server_default=func.now(), nullable=False)
    picked_up_at = Column(DateTime)
    delivered_at = Column(DateTime)

# =================== GIFTCARDS ====================

class AIQueryHistory(Base):
    """Persistent owner-scoped history for natural-language Retail Mind queries."""
    __tablename__ = "ai_query_history"

    id = Column(Integer, primary_key=True, nullable=False)
    user_id = Column(
        Integer,
        ForeignKey("user_details.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    question = Column(Text, nullable=False)
    answer = Column(Text, nullable=False)
    result_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, server_default=func.now(), nullable=False, index=True)

class GrowthMarketingCampaign(Base):
    """Owner-scoped marketing draft history; it does not represent a published ad."""
    __tablename__ = "growth_marketing_campaigns"

    id = Column(Integer, primary_key=True, nullable=False)
    shop_id = Column(
        Integer,
        ForeignKey("user_details.id", ondelete="CASCADE"),
        nullable=False,
    )
    campaign_key = Column(String(64), nullable=False)
    product_id = Column(Integer, nullable=True)
    product_name = Column(String(120), nullable=True)
    product_price = Column(Numeric(12, 2), nullable=True)
    original_price = Column(Numeric(12, 2), nullable=True)
    discount_price = Column(Numeric(12, 2), nullable=True)
    discount_percent = Column(Numeric(6, 2), nullable=True)
    offer_valid_from = Column(Date, nullable=True)
    offer_valid_until = Column(Date, nullable=True)
    shop_address = Column(Text, nullable=True)
    shop_location = Column(String(300), nullable=True)
    shop_city = Column(String(100), nullable=True)
    shop_state = Column(String(100), nullable=True)
    shop_postal_code = Column(String(10), nullable=True)
    shop_latitude = Column(Float, nullable=True)
    shop_longitude = Column(Float, nullable=True)
    shop_phone = Column(String(20), nullable=True)
    shop_website = Column(String(200), nullable=True)
    shop_logo_url = Column(String(500), nullable=True)
    poster_svg = Column(Text, nullable=True)
    trigger_type = Column(String(32), nullable=False, default="manual", server_default="manual")
    content_version = Column(Integer, nullable=False, default=1, server_default="1")
    approved_version = Column(Integer, nullable=True)
    approved_by = Column(Integer, nullable=True)
    approved_at = Column(DateTime, nullable=True)
    rejected_reason = Column(Text, nullable=True)
    goal = Column(String(32), nullable=False)
    language = Column(String(8), nullable=False, default="en")
    ad_format = Column(String(16), nullable=False, default="feed")
    template = Column(String(32), nullable=False, default="bold")
    shop_name = Column(String(200), nullable=False)
    headline = Column(String(120), nullable=False)
    caption = Column(Text, nullable=False)
    offer = Column(String(90), nullable=False, default="")
    offer_code = Column(String(32), nullable=False, default="")
    generation_source = Column(String(32), nullable=False, default="local_template")
    status = Column(String(16), nullable=False, default="DRAFT", server_default="DRAFT")
    redemptions = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("shop_id", "campaign_key", name="uq_growth_campaign_shop_key"),
        Index("ix_growth_campaigns_shop_updated", "shop_id", "updated_at"),
    )


class GrowthMarketingAutomationSettings(Base):
    """Per-shop controls for automatic draft generation; publishing is never enabled here."""
    __tablename__ = "growth_marketing_automation_settings"

    id = Column(Integer, primary_key=True, nullable=False)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, unique=True)
    enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    new_products_enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    weekly_enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    weekly_day = Column(Integer, nullable=False, default=0, server_default="0")
    language = Column(String(8), nullable=False, default="en", server_default="en")
    max_campaigns_per_week = Column(Integer, nullable=False, default=3, server_default="3")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class GrowthMarketingTrigger(Base):
    """Idempotent product/schedule event queue for auto-generated owner-review drafts."""
    __tablename__ = "growth_marketing_triggers"

    id = Column(Integer, primary_key=True, nullable=False)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    trigger_key = Column(String(128), nullable=False)
    trigger_type = Column(String(32), nullable=False)
    product_id = Column(Integer, nullable=True)
    status = Column(String(16), nullable=False, default="PENDING", server_default="PENDING")
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    processed_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("shop_id", "trigger_key", name="uq_growth_marketing_trigger_key"),
        Index("ix_growth_marketing_triggers_status_created", "status", "created_at"),
        Index("ix_growth_marketing_triggers_shop_status", "shop_id", "status"),
    )


class GiftCard(Base):
    """Digital Gift Cards issued by the shop"""
    __tablename__ = "gift_cards"
    
    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    card_code = Column(String(50), nullable=False, unique=True)
    initial_balance = Column(Numeric(10, 2), nullable=False)
    current_balance = Column(Numeric(10, 2), nullable=False)
    issued_to = Column(String(100))
    issued_date = Column(DateTime, server_default=func.now())
    expiry_date = Column(Date, nullable=True)
    is_active = Column(Boolean, default=True)
    status = Column(Enum(GiftCardStatus, name="gift_card_status"), default=GiftCardStatus.ACTIVE)

class GiftCardRedemption(Base):
    """Durable, idempotent gift-card redemption record."""
    __tablename__ = "gift_card_redemptions"
    __table_args__ = (
        UniqueConstraint("shop_id", "idempotency_key", name="uq_gift_card_redemption_shop_key"),
        Index("ix_gift_card_redemptions_gift_card_created", "gift_card_id", "created_at"),
    )

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False)
    gift_card_id = Column(Integer, ForeignKey("gift_cards.id", ondelete="CASCADE"), nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    amount = Column(Numeric(10, 2), nullable=False)
    balance_before = Column(Numeric(10, 2), nullable=False)
    balance_after = Column(Numeric(10, 2), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class BatchOperation(Base):
    """Track batch operations"""
    __tablename__ = "batch_operations"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=False)
    operation_type = Column(String(50), nullable=False)  # IMPORT, EXPORT, UPDATE, DELETE
    entity_type = Column(String(50), nullable=False)     # PRODUCT, CUSTOMER, SALE, etc.
    status = Column(String(50), default="PROCESSING")    # PROCESSING, COMPLETED, FAILED
    total_records = Column(Integer, default=0)
    processed_records = Column(Integer, default=0)
    failed_records = Column(Integer, default=0)
    errors = Column(Text, nullable=True) # Changed from JSON to Text for broad compatibility
    started_at = Column(DateTime, server_default=func.now())
    completed_at = Column(DateTime, nullable=True)
    operation_metadata = Column(Text, nullable=True) # Changed from JSON to Text for broad compatibility
    
    def to_dict(self):
        return {
            "id": self.id,
            "operation_type": self.operation_type,
            "entity_type": self.entity_type,
            "status": self.status,
            "total_records": self.total_records,
            "processed_records": self.processed_records,
            "failed_records": self.failed_records,
            "progress_percent": round((self.processed_records / max(self.total_records, 1)) * 100),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "errors": self._parse_json(self.errors, []),
            "has_download": bool(
                self.operation_type == "EXPORT"
                and self.status == "COMPLETED"
                and self.operation_metadata
            ),
        }

    @staticmethod
    def _parse_json(raw, default):
        if not raw:
            return default
        try:
            import json as _json
            return _json.loads(raw)
        except (TypeError, ValueError):
            return default

class SyncChunkReceipt(Base):
    """One row per accepted chunk of a chunked sync, so completion is provable."""
    __tablename__ = "sync_chunk_receipts"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    sync_id = Column(String(128), nullable=False)
    chunk_index = Column(Integer, nullable=False)
    total_chunks = Column(Integer, nullable=False)
    item_count = Column(Integer, nullable=False, default=0)
    checksum = Column(String(64), nullable=False)
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("shop_id", "sync_id", "chunk_index", name="uq_sync_chunk_receipt"),
    )


class FlashSale(Base):
    __tablename__ = "flash_sales"
    
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    category = Column(String(50), nullable=False)
    discount_pct = Column(Float, nullable=False)
    hours_duration = Column(Integer, nullable=False)
    start_time = Column(DateTime, default=func.now())
    end_time = Column(DateTime, nullable=False)
    is_active = Column(Boolean, default=True)

# ==================== END OF MODELS ====================


# ==================== DURABLE SYNC CHANGE LOG ====================

class SyncClock(Base):
    """Per-shop transactionally ordered cursor allocator."""
    __tablename__ = "sync_clocks"

    shop_id = Column(Integer, primary_key=True, nullable=False)
    seq = Column(BigInteger, nullable=False, default=0, server_default="0")


class SyncEvent(Base):
    """Durable event log used to recover notifications missed by Redis/WebSocket."""
    __tablename__ = "sync_events"

    shop_id = Column(Integer, primary_key=True, nullable=False)
    seq = Column(BigInteger, primary_key=True, nullable=False)
    event_id = Column(String(36), nullable=False, unique=True)
    event_type = Column(String(80), nullable=False)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_sync_events_shop_type_seq", "shop_id", "event_type", "seq"),
    )


class DomainEventOutbox(Base):
    """Transactional outbox: committed domain changes are relayed to Kafka at least once."""

    __tablename__ = "domain_event_outbox"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    event_id = Column(String(36), nullable=False, unique=True)
    shop_id = Column(Integer, nullable=False)
    event_type = Column(String(80), nullable=False)
    payload = Column(JSON, nullable=False)
    available_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    published_at = Column(DateTime(timezone=True), nullable=True)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    dead_lettered_at = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_domain_event_outbox_pending", "published_at", "dead_lettered_at", "available_at", "id"),
        Index("ix_domain_event_outbox_consumed", "consumed_at", "id"),
        Index("ix_domain_event_outbox_shop_sequence", "shop_id", "id"),
        Index("ix_domain_event_outbox_shop_created", "shop_id", "created_at"),
    )


class CustomerSyncClock(Base):
    """Per-customer sequence allocator for authenticated order-history recovery."""
    __tablename__ = "customer_sync_clocks"

    customer_id = Column(Integer, primary_key=True, nullable=False)
    seq = Column(BigInteger, nullable=False, default=0, server_default="0")


class CustomerSyncEvent(Base):
    """Customer-visible durable order events; sequence is ordered per customer."""
    __tablename__ = "customer_sync_events"

    customer_id = Column(Integer, primary_key=True, nullable=False)
    seq = Column(BigInteger, primary_key=True, nullable=False)
    event_id = Column(String(36), nullable=False, unique=True)
    event_type = Column(String(80), nullable=False)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_customer_sync_events_customer_type_seq", "customer_id", "event_type", "seq"),
    )


# ==================== RETAIL MIND AI AGENT ====================

class AgentShopSettings(Base):
    """Per-shop AI assistant opt-ins; all capabilities are disabled by default."""
    __tablename__ = "rm_shop_agent_settings"

    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), primary_key=True)
    assistant_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    voice_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    actions_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())


class AgentConversation(Base):
    """Owner-scoped conversation metadata; messages are retained separately."""
    __tablename__ = "agent_conversations"

    id = Column(String(36), primary_key=True, nullable=False)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(180), nullable=False, default="New assistant conversation")
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_agent_conversations_user_updated", "user_id", "updated_at"),
    )


class AgentMessage(Base):
    """Minimal owner-scoped chat history; never stores audio blobs or credentials."""
    __tablename__ = "agent_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(
        String(36),
        ForeignKey("agent_conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(20), nullable=False)
    content = Column(Text, nullable=False)
    # Assistant clarifications use "bill"/"khata"; blocked tenant-request user
    # messages use "blocked_tenant" so they remain visible but never re-enter LLM history.
    pending_intent = Column(String(20), nullable=True)
    # Unique action key prevents confirmation/cancellation retries duplicating chat outcomes.
    action_id = Column(String(36), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_agent_messages_conversation_created", "conversation_id", "created_at", "id"),
        UniqueConstraint("action_id", name="uq_agent_messages_action_id"),
    )


class AgentPendingAction(Base):
    """Server-created preview awaiting an explicit one-time owner confirmation."""
    __tablename__ = "agent_pending_actions"

    id = Column(String(36), primary_key=True, nullable=False)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    conversation_id = Column(
        String(36),
        ForeignKey("agent_conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    action_type = Column(String(50), nullable=False)
    status = Column(String(20), nullable=False, default="PENDING", server_default="PENDING")
    idempotency_key = Column(String(128), nullable=False)
    preview = Column(JSON, nullable=False)
    payload = Column(JSON, nullable=False)
    preview_hash = Column(String(64), nullable=False)
    invoice_number = Column(String(64), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    result = Column(JSON, nullable=True)
    error_code = Column(String(80), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_agent_action_user_idempotency"),
        Index("ix_agent_pending_actions_user_status", "user_id", "status"),
        Index("ix_agent_pending_actions_expiry", "status", "expires_at"),
    )


class AgentToolExecution(Base):
    """Metadata-only audit record for each attempted agent tool invocation."""
    __tablename__ = "agent_tool_executions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    conversation_id = Column(
        String(36),
        ForeignKey("agent_conversations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    request_id = Column(String(36), nullable=False, index=True)
    tool_name = Column(String(80), nullable=False)
    success = Column(Boolean, nullable=False)
    error_code = Column(String(80), nullable=True)
    duration_ms = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_agent_tool_executions_user_created", "user_id", "created_at"),
    )


class AgentDraft(Base):
    """Persistent owner- and shop-scoped draft for any AI agent workflow."""
    __tablename__ = "agent_drafts"

    id = Column(String(36), primary_key=True, nullable=False)
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    conversation_id = Column(
        String(36),
        ForeignKey("agent_conversations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    workflow = Column(String(60), nullable=False, index=True)
    draft_type = Column(String(60), nullable=False)
    title = Column(String(160), nullable=False)
    note = Column(Text, nullable=True)
    status = Column(String(24), nullable=False, default="needs_input", server_default="needs_input")
    fields = Column(JSON, nullable=False)
    items = Column(JSON, nullable=True)
    steps = Column(JSON, nullable=True)
    missing_fields = Column(JSON, nullable=False)
    ambiguous_fields = Column(JSON, nullable=False)
    validation_errors = Column(JSON, nullable=False)
    requires_confirmation = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    source_channel = Column(String(20), nullable=False, default="text", server_default="text")
    pending_action_id = Column(String(36), nullable=True, index=True)
    execution_idempotency_key = Column(String(128), nullable=True)
    execution_result = Column(JSON, nullable=True)
    expires_at = Column(DateTime, nullable=False)
    approved_at = Column(DateTime, nullable=True)
    executed_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "execution_idempotency_key", name="uq_agent_draft_user_exec_key"),
        Index("ix_agent_drafts_user_status", "user_id", "status"),
        Index("ix_agent_drafts_expiry", "status", "expires_at"),
    )


class AgentDraftAudit(Base):
    """Audit trail for draft creation, edits, validation, approval, execution and expiry."""
    __tablename__ = "agent_draft_audits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    draft_id = Column(
        String(36),
        ForeignKey("agent_drafts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    event = Column(String(40), nullable=False)
    previous_status = Column(String(24), nullable=True)
    new_status = Column(String(24), nullable=False)
    details = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_agent_draft_audits_draft_created", "draft_id", "created_at", "id"),
    )



# ==================== REVIEW-DRIVEN RETAIL EXTENSIONS ====================

class PurchaseCostAllocation(Base):
    """Audit record for additional landed costs assigned to an actual receipt."""
    __tablename__ = "purchase_cost_allocations"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    purchase_order_id = Column(Integer, ForeignKey("purchase_orders.id", ondelete="CASCADE"), nullable=False, index=True)
    idempotency_key = Column(String(128), nullable=False)
    request_hash = Column(String(64), nullable=False)
    freight_cost = Column(Numeric(12, 2), nullable=False, default=0)
    other_costs = Column(Numeric(12, 2), nullable=False, default=0)
    allocation_method = Column(String(24), nullable=False)
    allocations_json = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("shop_id", "idempotency_key", name="uq_purchase_cost_shop_idempotency"),
    )


class SalesReturn(Base):
    """Append-only return/credit-note record linked to an original invoice."""
    __tablename__ = "sales_returns"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    invoice_id = Column(Integer, ForeignKey("invoices.id", ondelete="RESTRICT"), nullable=False, index=True)
    credit_note_number = Column(String(80), nullable=False)
    status = Column(String(24), nullable=False, default="ISSUED", server_default="ISSUED")
    reason = Column(String(200), nullable=False)
    total_amount = Column(Numeric(12, 2), nullable=False)
    refund_status = Column(String(24), nullable=False, default="NOT_REFUNDED", server_default="NOT_REFUNDED")
    refund_amount = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    refund_method = Column(String(40), nullable=True)
    refund_reference = Column(String(120), nullable=True)
    refund_recorded_at = Column(DateTime, nullable=True)
    refunds_json = Column(Text, nullable=False, default="[]", server_default="[]")
    lines_json = Column(Text, nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("shop_id", "idempotency_key", name="uq_sales_return_shop_idempotency"),
        UniqueConstraint("shop_id", "credit_note_number", name="uq_sales_return_shop_credit_note"),
    )


class PurchaseInvoiceImport(Base):
    """Short-lived reviewed OCR extraction; original image bytes are not retained."""
    __tablename__ = "purchase_invoice_imports"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    supplier_name = Column(String(100), nullable=True)
    invoice_number = Column(String(80), nullable=True)
    status = Column(String(20), nullable=False, default="PREVIEW", server_default="PREVIEW")
    extracted_json = Column(Text, nullable=False)
    idempotency_key = Column(String(128), nullable=True)
    purchase_order_id = Column(Integer, ForeignKey("purchase_orders.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("shop_id", "idempotency_key", name="uq_purchase_invoice_import_shop_idempotency"),
    )


class WorkerRolePolicy(Base):
    """Owner-managed permission preset for a roster worker; not an auth credential."""
    __tablename__ = "worker_role_policies"

    id = Column(Integer, primary_key=True)
    shop_id = Column(Integer, ForeignKey("user_details.id", ondelete="CASCADE"), nullable=False, index=True)
    worker_id = Column(Integer, ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True)
    role_code = Column(String(32), nullable=False)
    permissions_json = Column(Text, nullable=False, default="[]", server_default="[]")
    updated_at = Column(DateTime, nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("shop_id", "worker_id", name="uq_worker_role_policy_shop_worker"),
    )
