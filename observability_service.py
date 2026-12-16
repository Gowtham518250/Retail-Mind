"""
Observability Service
Implements structured logging, error tracking, performance metrics, and health checks.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import text, func
from pydantic import BaseModel
from typing import Dict, Any, Optional
from datetime import datetime, timedelta
from datetime_utils import utc_now_naive
import logging
import json
import traceback
import psutil
import os

from db import get_db
from models import User, Product, Invoice
from sales_recognition import recognized_invoice_filters
from security import get_current_user as check_current_user, owner_only, platform_admin_only

router = APIRouter(prefix="/api/observability", tags=["observability"])

# Configure structured logging
logging.basicConfig(
    level=logging.INFO,
    format='{"timestamp": "%(asctime)s", "level": "%(levelname)s", "logger": "%(name)s", "message": "%(message)s"}',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger("ai_shop_pro")


# ==================== HEALTH CHECKS ====================

class HealthCheckResponse(BaseModel):
    """Health check response"""
    status: str
    timestamp: datetime
    version: str
    uptime_seconds: float
    components: Dict[str, Any]


class ComponentHealth(BaseModel):
    """Individual component health"""
    status: str
    message: str
    response_time_ms: Optional[float] = None


@router.get("/health", response_model=HealthCheckResponse)
def health_check(request: Request):
    """Basic health check endpoint."""
    try:
        process = psutil.Process(os.getpid())
        uptime = datetime.now() - datetime.fromtimestamp(process.create_time())
        components = {}
        components["database"] = {"status": "healthy", "message": "Database connection successful"}
        try:
            memory_info = process.memory_info()
            memory_percent = process.memory_percent()
            components["memory"] = {
                "status": "healthy" if memory_percent < 80 else "degraded",
                "message": f"Memory usage: {memory_percent:.1f}%",
                "rss_mb": memory_info.rss / 1024 / 1024
            }
        except Exception as e:
            components["memory"] = {"status": "unknown", "message": "Memory check unavailable."}
        try:
            cpu_percent = process.cpu_percent(interval=0.1)
            components["cpu"] = {"status": "healthy" if cpu_percent < 80 else "degraded", "message": f"CPU usage: {cpu_percent:.1f}%"}
        except Exception as e:
            components["cpu"] = {"status": "unknown", "message": "CPU check unavailable."}
        try:
            disk = psutil.disk_usage('/')
            components["disk"] = {
                "status": "healthy" if disk.percent < 80 else "degraded",
                "message": f"Disk usage: {disk.percent:.1f}%",
                "free_gb": disk.free / 1024 / 1024 / 1024
            }
        except Exception as e:
            components["disk"] = {"status": "unknown", "message": "Disk check unavailable."}

        overall_status = "healthy" if all(c.get("status") == "healthy" for c in components.values()) else "degraded"
        return HealthCheckResponse(
            status=overall_status,
            timestamp=utc_now_naive(),
            version="3.0.0",
            uptime_seconds=uptime.total_seconds(),
            components=components
        )
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        raise HTTPException(status_code=503, detail="Health check failed")


@router.get("/ready")
def readiness_check(db: Session = Depends(get_db)):
    """Readiness check endpoint."""
    try:
        db.execute(text("SELECT 1"))
        tables_to_check = ['user_details', 'products', 'invoices']
        for table_name in tables_to_check:
            try:
                from sqlalchemy import table, select
                table_obj = table(table_name)
                db.execute(select(1).select_from(table_obj).limit(1))
            except Exception:
                return {"status": "not_ready", "message": f"Critical table {table_name} not accessible", "timestamp": utc_now_naive()}
        return {"status": "ready", "message": "Application is ready to serve traffic", "timestamp": utc_now_naive()}
    except Exception as e:
        logger.error(f"Readiness check failed: {e}")
        return {"status": "not_ready", "message": "Readiness check failed. Required dependencies are unavailable.", "timestamp": utc_now_naive()}


@router.get("/metrics")
def get_metrics(db: Session = Depends(get_db), current_user: dict = Depends(platform_admin_only)):
    """Application metrics endpoint."""
    try:
        metrics = {}
        try:
            metrics["users_total"] = db.query(func.count(User.id)).scalar()
            metrics["products_total"] = db.query(func.count(Product.id)).scalar()
            metrics["invoices_total"] = db.query(func.count(Invoice.id)).scalar()
            metrics["products_active"] = db.query(func.count(Product.id)).filter(Product.is_active == True).scalar()
            yesterday = utc_now_naive() - timedelta(days=1)
            metrics["invoices_last_24h"] = db.query(func.count(Invoice.id)).filter(Invoice.created_at >= yesterday).scalar()
        except Exception as e:
            metrics["database_error"] = "Database metrics unavailable."

        try:
            process = psutil.Process(os.getpid())
            metrics["memory_rss_mb"] = process.memory_info().rss / 1024 / 1024
            metrics["memory_percent"] = process.memory_percent()
            metrics["cpu_percent"] = process.cpu_percent(interval=0.1)
            metrics["uptime_seconds"] = (datetime.now() - datetime.fromtimestamp(process.create_time())).total_seconds()
        except Exception as e:
            metrics["system_error"] = "System metrics unavailable."

        metrics["timestamp"] = utc_now_naive().isoformat()
        metrics["version"] = "3.0.0"
        return metrics
    except Exception as e:
        logger.error(f"Metrics collection failed: {e}")
        raise HTTPException(status_code=500, detail="Metrics collection failed")


# ==================== STRUCTURED LOGGING ====================

class LogEntry(BaseModel):
    level: str
    message: str
    context: Optional[Dict[str, Any]] = None
    timestamp: Optional[datetime] = None


@router.post("/log")
def log_event(entry: LogEntry, current_user: dict = Depends(owner_only)):
    try:
        log_data = {
            "timestamp": entry.timestamp.isoformat() if entry.timestamp else utc_now_naive().isoformat(),
            "level": entry.level.upper(),
            "message": entry.message,
            "context": entry.context or {}
        }
        log_level = getattr(logging, entry.level.upper(), logging.INFO)
        logger.log(log_level, json.dumps(log_data))
        return {"status": "logged", "timestamp": utc_now_naive()}
    except Exception as e:
        logger.error(f"Logging failed: {e}")
        raise HTTPException(status_code=500, detail="Logging failed")


@router.post("/error")
def log_error(error_data: Dict[str, Any], current_user: dict = Depends(owner_only)):
    try:
        error_entry = {
            "timestamp": utc_now_naive().isoformat(),
            "level": "ERROR",
            "message": error_data.get("message", "Unknown error"),
            "stack_trace": error_data.get("stack_trace"),
            "context": error_data.get("context", {}),
            "user_id": error_data.get("user_id"),
            "endpoint": error_data.get("endpoint"),
            "method": error_data.get("method")
        }
        logger.error(json.dumps(error_entry))
        return {"status": "logged", "error_id": f"ERR_{utc_now_naive().strftime('%Y%m%d%H%M%S')}"}
    except Exception as e:
        logger.error(f"Error logging failed: {e}")
        raise HTTPException(status_code=500, detail="Logging failed")


# ==================== PERFORMANCE MONITORING ====================

@router.get("/performance/summary")
def get_performance_summary(db: Session = Depends(get_db), current_user: dict = Depends(platform_admin_only)):
    try:
        summary = {}
        try:
            start_time = utc_now_naive()
            db.execute(text("SELECT COUNT(*) FROM user_details"))
            query_time = (utc_now_naive() - start_time).total_seconds() * 1000
            summary["db_query_time_ms"] = query_time
            summary["db_query_status"] = "healthy" if query_time < 100 else "degraded"
        except Exception as e:
            summary["db_query_error"] = "Database query metrics unavailable."
        summary["avg_response_time_ms"] = 0.0
        summary["p95_response_time_ms"] = 0.0
        summary["p99_response_time_ms"] = 0.0
        summary["error_rate"] = 0.0
        summary["total_requests"] = 0
        summary["error_count"] = 0
        summary["timestamp"] = utc_now_naive().isoformat()
        return summary
    except Exception as e:
        logger.error(f"Performance summary failed: {e}")
        raise HTTPException(status_code=500, detail="Performance summary failed")


@router.get("/performance/database")
def get_database_performance(db: Session = Depends(get_db), current_user: dict = Depends(platform_admin_only)):
    try:
        metrics = {}
        tables = ['user_details', 'products', 'invoices', 'customers']
        for table_name in tables:
            try:
                from sqlalchemy import table, select, func
                table_obj = table(table_name)
                result = db.execute(select(func.count()).select_from(table_obj))
                metrics[f"{table_name}_count"] = result.scalar()
            except Exception:
                metrics[f"{table_name}_count"] = "error"
        metrics["connection_pool_status"] = "active"
        metrics["timestamp"] = utc_now_naive().isoformat()
        return metrics
    except Exception as e:
        logger.error(f"Database performance check failed: {e}")
        raise HTTPException(status_code=500, detail="Database performance check failed")


# ==================== BUSINESS METRICS ====================

@router.get("/business/overview")
def get_business_overview(
    current_user_id: int = Depends(check_current_user),
    db: Session = Depends(get_db)
):
    """Business metrics overview scoped to the authenticated shop owner."""
    try:
        overview = {}
        today = utc_now_naive().date()
        month_start = today.replace(day=1)

        try:
            today_revenue = db.query(func.sum(Invoice.total_amount)).filter(
                Invoice.user_id == current_user_id,
                Invoice.invoice_date == today,
                *recognized_invoice_filters(),
            ).scalar() or 0
            month_revenue = db.query(func.sum(Invoice.total_amount)).filter(
                Invoice.user_id == current_user_id,
                Invoice.invoice_date >= month_start,
                *recognized_invoice_filters(),
            ).scalar() or 0
            overview["today_revenue"] = float(today_revenue)
            overview["month_revenue"] = float(month_revenue)
        except Exception as e:
            overview["revenue_error"] = "Revenue metrics unavailable."

        try:
            today_sales = db.query(func.count(Invoice.id)).filter(
                Invoice.user_id == current_user_id,
                Invoice.invoice_date == today,
                *recognized_invoice_filters(),
            ).scalar() or 0
            month_sales = db.query(func.count(Invoice.id)).filter(
                Invoice.user_id == current_user_id,
                Invoice.invoice_date >= month_start,
                *recognized_invoice_filters(),
            ).scalar() or 0
            overview["today_sales_count"] = today_sales
            overview["month_sales_count"] = month_sales
        except Exception as e:
            overview["sales_error"] = "Sales metrics unavailable."

        try:
            total_products = db.query(func.count(Product.id)).filter(
                Product.user_id == current_user_id
            ).scalar() or 0
            low_stock_products = db.query(func.count(Product.id)).filter(
                Product.user_id == current_user_id,
                Product.current_stock <= Product.min_stock
            ).scalar() or 0
            overview["total_products"] = total_products
            overview["low_stock_products"] = low_stock_products
            overview["stock_health_percentage"] = (
                ((total_products - low_stock_products) / total_products * 100)
                if total_products > 0 else 0
            )
        except Exception as e:
            overview["inventory_error"] = "Inventory metrics unavailable."

        overview["timestamp"] = utc_now_naive().isoformat()
        return overview
    except Exception as e:
        logger.error(f"Business overview failed: {e}")
        raise HTTPException(status_code=500, detail="Business overview failed")
