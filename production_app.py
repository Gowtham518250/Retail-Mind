"""ASGI entrypoint for Render and AWS Elastic Beanstalk.

Database migrations and compatibility DDL run before this process starts.
AWS Elastic Beanstalk loads its allowlisted SSM runtime settings before any
application modules capture email or Cashfree configuration.
"""
import os

from aws_runtime_config import load_aws_runtime_parameters

load_aws_runtime_parameters()
os.environ["RETAIL_MIND_BOOTSTRAP_COMPLETE"] = "1"

from production_boot import _patch_routes, _start_attendance_auto_checkout  # noqa: E402
from app import api as app  # noqa: E402

try:
    # The startup hook may also request this; the helper is idempotent per process.
    _start_attendance_auto_checkout()
except Exception:
    import logging
    logging.getLogger(__name__).exception("Attendance auto-checkout scheduler failed to initialize")

app = _patch_routes()
from production_hardening_middleware import install as install_production_hardening
install_production_hardening(app)
api = app
