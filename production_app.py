"""ASGI entrypoint for Render and AWS Elastic Beanstalk.

Database migrations and compatibility DDL run before this process starts.
AWS Elastic Beanstalk loads its allowlisted SSM runtime settings before any
application modules capture email or Cashfree configuration.
"""
import os
from pathlib import Path

# This EB environment is a single EC2 instance behind one Nginx proxy.
# Keep the trusted-hop default in application startup rather than an
# .ebextensions option, which forces a CloudFormation configuration update.
_IS_ELASTIC_BEANSTALK = Path("/opt/elasticbeanstalk").exists()
if _IS_ELASTIC_BEANSTALK:
    os.environ.setdefault("TRUSTED_PROXY_HOPS", "1")

from aws_runtime_config import load_aws_runtime_parameters

load_aws_runtime_parameters()
# Elastic Beanstalk must never fall back to per-worker in-memory security
# counters. Configure REDIS_URL in SSM before deployment; requests fail closed
# and readiness remains unhealthy while the shared limiter is unavailable.
if _IS_ELASTIC_BEANSTALK:
    os.environ["REQUIRE_DISTRIBUTED_RATE_LIMITING"] = "true"

# Production must never expose diagnostic routers, even if an environment
# variable or SSM parameter was accidentally set to true.
os.environ["ENABLE_DEBUG_ROUTES"] = "false"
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
