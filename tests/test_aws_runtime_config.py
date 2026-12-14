"""Tests for the pre-import AWS Systems Manager runtime configuration loader."""
from pathlib import Path


class FakeSSM:
    def __init__(self, values):
        self.values = values
        self.calls = []

    def get_parameter(self, *, Name, WithDecryption):
        self.calls.append((Name, WithDecryption))
        if Name not in self.values:
            raise KeyError(Name)
        return {"Parameter": {"Value": self.values[Name]}}


def test_runtime_parameter_loader_is_opt_in_outside_elastic_beanstalk():
    from aws_runtime_config import load_aws_runtime_parameters

    env = {"EMAIL_PROVIDER": "smtp"}
    client = FakeSSM({"/retailmind/staging/EMAIL_PROVIDER": "brevo"})

    assert load_aws_runtime_parameters(client=client, environ=env) == []
    assert env["EMAIL_PROVIDER"] == "smtp"
    assert client.calls == []


def test_runtime_parameter_loader_decrypts_allowlisted_values_and_overrides_env():
    from aws_runtime_config import PARAMETER_KEYS, load_aws_runtime_parameters

    env = {"RETAIL_MIND_AWS_SSM_PREFIX": "/retailmind/staging"}
    client = FakeSSM({
        "/retailmind/staging/EMAIL_PROVIDER": "brevo",
        "/retailmind/staging/BREVO_API_KEY": "secret-test-key",
        "/retailmind/staging/CASHFREE_ENV": "sandbox",
        "/retailmind/staging/UNLISTED": "must-not-be-read",
    })

    loaded = load_aws_runtime_parameters(client=client, environ=env)

    assert env["EMAIL_PROVIDER"] == "brevo"
    assert env["BREVO_API_KEY"] == "secret-test-key"
    assert env["CASHFREE_ENV"] == "sandbox"
    assert "UNLISTED" not in env
    assert all(decrypt is True for _, decrypt in client.calls)
    assert len(client.calls) == len(PARAMETER_KEYS)
    assert set(loaded) == {"EMAIL_PROVIDER", "BREVO_API_KEY", "CASHFREE_ENV"}


def test_runtime_parameter_loader_ignores_placeholder_and_empty_values():
    from aws_runtime_config import load_aws_runtime_parameters

    env = {
        "RETAIL_MIND_AWS_SSM_PREFIX": "/retailmind/staging/",
        "BREVO_SENDER_NAME": "Existing Sender",
    }
    client = FakeSSM({
        "/retailmind/staging/BREVO_SENDER_NAME": "REPLACE_ME",
        "/retailmind/staging/CASHFREE_APP_ID": "   ",
    })

    loaded = load_aws_runtime_parameters(client=client, environ=env)

    assert "BREVO_SENDER_NAME" not in loaded
    assert "CASHFREE_APP_ID" not in loaded
    assert env["BREVO_SENDER_NAME"] == "Existing Sender"
    assert "CASHFREE_APP_ID" not in env


def test_eb_entrypoint_loads_ssm_before_importing_app_services():
    source = Path("production_app.py").read_text(encoding="utf-8")
    loader_call = source.index("load_aws_runtime_parameters()")
    app_import = source.index("from app import api as app")
    boot_import = source.index("from production_boot import")
    assert loader_call < app_import
    assert loader_call < boot_import


def test_runtime_loader_allows_only_configured_regional_cashfree_return_host():
    from aws_runtime_config import load_aws_runtime_parameters

    env = {
        "RETAIL_MIND_AWS_SSM_PREFIX": "/retailmind/staging/",
        "ALLOWED_HOSTS": "retailmind-api-staging.ap-southeast-2.elasticbeanstalk.com",
    }
    client = FakeSSM({
        "/retailmind/staging/CASHFREE_SUBSCRIPTION_RETURN_URL":
            "https://ili9uj2kqf.execute-api.ap-southeast-2.amazonaws.com/staging/api/billing/cashfree/return",
        "/retailmind/staging/CASHFREE_SUBSCRIPTION_FRONTEND_RETURN_URL":
            "https://final-production.amplify.app/",
    })

    load_aws_runtime_parameters(client=client, environ=env)

    assert env["ALLOWED_HOSTS"].split(",") == [
        "retailmind-api-staging.ap-southeast-2.elasticbeanstalk.com",
        "ili9uj2kqf.execute-api.ap-southeast-2.amazonaws.com",
    ]


def test_runtime_loader_does_not_trust_non_aws_or_non_https_return_host():
    from aws_runtime_config import load_aws_runtime_parameters

    env = {
        "RETAIL_MIND_AWS_SSM_PREFIX": "/retailmind/staging/",
        "ALLOWED_HOSTS": "retailmind-api-staging.ap-southeast-2.elasticbeanstalk.com",
    }
    client = FakeSSM({
        "/retailmind/staging/CASHFREE_SUBSCRIPTION_RETURN_URL":
            "https://attacker.example/return",
    })

    load_aws_runtime_parameters(client=client, environ=env)

    assert env["ALLOWED_HOSTS"] == (
        "retailmind-api-staging.ap-southeast-2.elasticbeanstalk.com"
    )
