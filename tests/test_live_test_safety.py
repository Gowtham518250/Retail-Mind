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


def test_percent_encoded_production_hostname_is_rejected():
    with pytest.raises(ValueError, match="percent escapes"):
        resolve_live_test_base_url({
            "LIVE_TEST_BASE_URL": "https://%72etail-mind-ikhi.onrender.com"
        })


def test_openapi_redirect_is_not_followed(monkeypatch):
    import live_test

    monkeypatch.setenv("LIVE_TEST_BASE_URL", "https://retail-mind-staging.onrender.com")
    captured = {}

    class Redirect:
        status_code = 302

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return Redirect()

    monkeypatch.setattr(live_test.requests, "get", fake_get)

    assert live_test.main() == 1
    assert captured["kwargs"]["allow_redirects"] is False


def test_registration_redirect_is_not_followed_or_used_for_login(monkeypatch):
    import live_test

    monkeypatch.setenv("LIVE_TEST_BASE_URL", "https://retail-mind-staging.onrender.com")
    captured_get = {}

    class OpenApi:
        status_code = 200

        def json(self):
            return {"paths": {}}

    class Redirect:
        status_code = 307

    monkeypatch.setattr(live_test.requests, "get", lambda url, **kwargs: OpenApi())
    
    def fake_post(url, **kwargs):
        captured_get["url"] = url
        captured_get["kwargs"] = kwargs
        return Redirect()

    monkeypatch.setattr(live_test.requests, "post", fake_post)

    assert live_test.main() == 1
    assert captured_get["url"].endswith("/auth/register")
    assert captured_get["kwargs"]["allow_redirects"] is False
