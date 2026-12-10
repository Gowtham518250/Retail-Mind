"""Safety tests for the manually-run live endpoint smoke script."""
import pytest

from live_test import resolve_live_test_base_url


def test_live_smoke_requires_explicit_target():
    with pytest.raises(ValueError, match="Set LIVE_TEST_BASE_URL"):
        resolve_live_test_base_url({})


def test_local_or_staging_targets_are_allowed():
    assert resolve_live_test_base_url({
        "LIVE_TEST_BASE_URL": "http://127.0.0.1:8000/"
    }) == "http://127.0.0.1:8000"
    assert resolve_live_test_base_url({
        "LIVE_TEST_BASE_URL": "https://retail-mind-staging.onrender.com"
    }) == "https://retail-mind-staging.onrender.com"


def test_known_production_target_is_blocked_by_default():
    with pytest.raises(ValueError, match="production service"):
        resolve_live_test_base_url({
            "LIVE_TEST_BASE_URL": "https://retail-mind-ikhi.onrender.com"
        })


def test_production_target_requires_explicit_override():
    assert resolve_live_test_base_url({
        "LIVE_TEST_BASE_URL": "https://retail-mind-ikhi.onrender.com/",
        "ALLOW_LIVE_TEST_PRODUCTION": "1",
    }) == "https://retail-mind-ikhi.onrender.com"


@pytest.mark.parametrize(
    "target",
    [
        "retail-mind-staging.onrender.com",
        "ftp://example.com",
        "https://user:pass@example.com",
        "https://example.com/?token=abc",
        "https://example.com/#fragment",
    ],
)
def test_invalid_live_smoke_targets_are_rejected(target):
    with pytest.raises(ValueError):
        resolve_live_test_base_url({"LIVE_TEST_BASE_URL": target})
