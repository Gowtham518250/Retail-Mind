"""Load allowlisted AWS runtime configuration from SSM before app modules import.

Only Elastic Beanstalk deployments opt in automatically. Local development and
Render keep their existing environment-variable behavior. Parameter values are
never logged.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import MutableMapping
from urllib.parse import urlsplit

logger = logging.getLogger("retail_mind.aws_runtime_config")

DEFAULT_PARAMETER_PREFIX = "/retailmind/staging/"
PARAMETER_KEYS = (
    "REDIS_URL",
    "KAFKA_BOOTSTRAP_SERVERS",
    "KAFKA_SECURITY_PROTOCOL",
    "KAFKA_SASL_MECHANISM",
    "KAFKA_SASL_USERNAME",
    "KAFKA_SASL_PASSWORD",
    "KAFKA_CA_LOCATION",
    "KAFKA_NOTIFICATION_TOPIC",
    "KAFKA_NOTIFICATION_DLQ_TOPIC",
    "KAFKA_NOTIFICATION_CONSUMER_GROUP",
    "FIREBASE_CREDENTIALS_JSON",
    "LEGACY_JWT_REFRESH_ACCEPT_UNTIL",
    "EMAIL_PROVIDER",
    "BREVO_API_KEY",
    "BREVO_SENDER_EMAIL",
    "BREVO_SENDER_NAME",
    "SENDER_EMAIL",
    "CASHFREE_ENV",
    "CASHFREE_APP_ID",
    "CASHFREE_SECRET_KEY",
    "CASHFREE_API_VERSION",
    "CASHFREE_WEBHOOK_SECRET",
    "CASHFREE_SUBSCRIPTION_RETURN_URL",
    "CASHFREE_SUBSCRIPTION_FRONTEND_RETURN_URL",
    "CASHFREE_AUTHORIZATION_AMOUNT",
)

_PLACEHOLDER_VALUES = {
    "",
    "replace_me",
    "replace-me",
    "changeme",
    "change_me",
    "your_value",
    "your-value",
    "todo",
    "none",
}


def _is_placeholder(value: str) -> bool:
    normalized = value.strip().casefold()
    return (
        normalized in _PLACEHOLDER_VALUES
        or normalized.startswith("your_")
        or normalized.startswith("<")
        or normalized.endswith("_placeholder")
    )


def load_aws_runtime_parameters(
    *,
    client=None,
    environ: MutableMapping[str, str] | None = None,
    force: bool = False,
) -> list[str]:
    """Load a small, explicit list of SSM parameters into the process env.

    Set RETAIL_MIND_AWS_SSM_PREFIX to select another environment prefix, such
    as /retailmind/production/. The default prefix is used only on Elastic
    Beanstalk. force exists for deterministic unit tests and controlled
    local diagnostics; application code should not set it.
    """
    target = os.environ if environ is None else environ
    configured_prefix = (target.get("RETAIL_MIND_AWS_SSM_PREFIX") or "").strip()
    is_eb = Path("/opt/elasticbeanstalk").exists()
    if not force and not configured_prefix and not is_eb:
        return []

    prefix = configured_prefix or DEFAULT_PARAMETER_PREFIX
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    prefix = prefix.rstrip("/") + "/"

    if client is None:
        try:
            import boto3
        except Exception as exc:  # pragma: no cover - depends on host packaging
            logger.error(
                "AWS_SSM_CONFIG_UNAVAILABLE reason=boto3_import_failed error_type=%s",
                type(exc).__name__,
            )
            return []
        region = (
            target.get("AWS_REGION")
            or target.get("AWS_DEFAULT_REGION")
            or "ap-southeast-2"
        )
        try:
            client = boto3.client("ssm", region_name=region)
        except Exception as exc:  # pragma: no cover - depends on instance role
            logger.error(
                "AWS_SSM_CONFIG_UNAVAILABLE reason=client_creation_failed error_type=%s",
                type(exc).__name__,
            )
            return []

    loaded: list[str] = []
    for key in PARAMETER_KEYS:
        try:
            response = client.get_parameter(
                Name=prefix + key,
                WithDecryption=True,
            )
            raw_value = (response.get("Parameter") or {}).get("Value")
        except Exception as exc:
            # Missing optional parameters (e.g. Cashfree before merchant
            # activation) must not prevent the backend from booting.
            logger.warning(
                "AWS_SSM_PARAMETER_UNAVAILABLE key=%s error_type=%s",
                key,
                type(exc).__name__,
            )
            continue

        if raw_value is None:
            continue
        value = str(raw_value).strip()
        if _is_placeholder(value):
            logger.warning("AWS_SSM_PARAMETER_IGNORED_PLACEHOLDER key=%s", key)
            continue

        # SSM is authoritative for this allowlisted key. This also ensures the
        # Brevo API key and Cashfree credentials are present before imported
        # services capture their module-level configuration.
        target[key] = value
        loaded.append(key)

    # Cashfree sends its hosted checkout return as a browser POST to the
    # configured API Gateway invoke URL. Allow only that exact configured
    # regional execute-api hostname for TrustedHostMiddleware.
    return_url = (target.get("CASHFREE_SUBSCRIPTION_RETURN_URL") or "").strip()
    try:
        parsed_return = urlsplit(return_url)
        return_host = parsed_return.hostname or ""
        if (
            parsed_return.scheme == "https"
            and return_host.endswith(".execute-api.ap-southeast-2.amazonaws.com")
            and parsed_return.username is None
            and parsed_return.password is None
        ):
            allowed_hosts = [
                value.strip()
                for value in (target.get("ALLOWED_HOSTS") or "").split(",")
                if value.strip()
            ]
            if return_host not in allowed_hosts:
                allowed_hosts.append(return_host)
                target["ALLOWED_HOSTS"] = ",".join(allowed_hosts)
                loaded.append("ALLOWED_HOSTS(CASHFREE_RETURN_HOST)")
    except ValueError:
        logger.warning("AWS_SSM_CASHFREE_RETURN_URL_IGNORED reason=invalid_url")

    logger.info(
        "AWS_SSM_RUNTIME_CONFIG_LOADED count=%d keys=%s",
        len(loaded),
        ",".join(loaded) if loaded else "none",
    )
    return loaded
