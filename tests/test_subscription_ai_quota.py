"""Regression tests for paid AI route quota and burst enforcement."""

import json

import subscription_quota_middleware as quota


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeDB:
    def __init__(self, reservation):
        self.reservation = reservation
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0

    def execute(self, statement, _params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "INSERT INTO rm_ai_daily_usage AS u" in sql:
            return _Result(self.reservation)
        if "reserved_count=0" in sql:
            return _Result(None)
        if "SELECT used_count" in sql:
            return _Result((7,))
        return _Result(None)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed += 1


def _configure_owner(monkeypatch, db):
    monkeypatch.setattr(quota, "sessionLocal", lambda: db)
    monkeypatch.setattr(
        quota,
        "get_current_user_dict",
        lambda *_args, **_kwargs: {"role": "OWNER", "user_id": 123},
    )
    monkeypatch.setattr(
        quota,
        "get_business_default_entitlement",
        lambda *_args, **_kwargs: {"daily_ai_query_limit": 1},
    )


def test_every_paid_ai_route_is_covered_by_daily_quota_and_burst_limits():
    expected_paths = {
        "/api/inventory/voice-billing/parse",
        "/api/inventory/voice-billing/parse-audio",
        "/askquery/transcribe",
        "/askquery/translate-answer",
        "/askquery/product-discovery",
        "/askquery/translate-batch",
        "/askquery/voice",
        "/askquery",
    }

    assert expected_paths <= quota.AI_PATHS
    assert expected_paths <= quota._AI_BURST_LIMITS.keys()
    assert quota._AI_BURST_LIMITS["/mcp"] > 0
    assert quota._normalize_ai_path("/mcp/") == "/mcp"
    assert quota._normalize_ai_path("/askquery/") == "/askquery"


def test_daily_quota_denial_does_not_consume_burst_capacity(monkeypatch):
    db = _FakeDB(reservation=None)
    _configure_owner(monkeypatch, db)
    burst_calls = []
    monkeypatch.setattr(
        quota,
        "_allow_ai_burst",
        lambda *_args: burst_calls.append(True) or True,
    )

    _shop_id, _usage_date, response = quota._reserve_ai_quota_slot(
        "Bearer test-token",
        "/askquery",
    )

    assert response.status_code == 429
    assert json.loads(response.body)["code"] == "AI_QUERY_LIMIT_REACHED"
    assert burst_calls == [True]  # burst guard now runs before the daily quota
    assert any("used_count=used_count+reserved_count" in sql for sql in db.statements)
    assert db.commits == 1
    assert db.rollbacks == 0
    assert db.closed == 1


def test_burst_denial_rolls_back_daily_reservation(monkeypatch):
    db = _FakeDB(reservation=(0, 1))
    _configure_owner(monkeypatch, db)
    monkeypatch.setattr(quota, "_allow_ai_burst", lambda *_args: False)

    _shop_id, _usage_date, response = quota._reserve_ai_quota_slot(
        "Bearer test-token",
        "/api/inventory/voice-billing/parse",
    )

    assert response.status_code == 429
    assert json.loads(response.body)["code"] == "AI_BURST_LIMIT"
    assert db.commits == 0
    assert db.statements == []  # rejected before any quota SQL
    assert db.rollbacks == 0
    assert db.closed == 1


def test_only_local_translation_paths_are_daily_quota_exempt():
    assert quota.QUOTA_EXEMPT_PATHS == {
        "/askquery/translate-batch",
        "/askquery/translate-answer",
    }
    assert "/askquery/transcribe" not in quota.QUOTA_EXEMPT_PATHS
    assert "/api/agent/speech" not in quota.QUOTA_EXEMPT_PATHS


def test_stale_reservation_window_exceeds_enforced_request_timeout():
    assert quota._STALE_RESERVATION_SECONDS >= 2 * quota._AI_REQUEST_HARD_TIMEOUT_SECONDS


def test_ambiguous_provider_failures_consume_only_after_provider_started():
    assert quota._should_consume_quota("/askquery", 200, provider_started=False) is True
    assert quota._should_consume_quota("/askquery", 400, provider_started=False) is False
    assert quota._should_consume_quota("/askquery", 400, provider_started=True) is True
    assert quota._should_consume_quota("/askquery", 500, provider_started=False) is False
    assert quota._should_consume_quota("/askquery", 429, provider_started=False) is False
    assert quota._should_consume_quota("/askquery", 500, provider_started=True) is True
    assert quota._should_consume_quota("/askquery", 429, provider_started=True) is True
    assert quota._should_consume_quota("/askquery", 422, provider_started=False) is False
    assert quota._should_consume_quota("/askquery/transcribe", 422, provider_started=False) is False
    assert quota._should_consume_quota("/askquery/transcribe", 422, provider_started=True) is True
    assert quota._should_consume_quota("/api/inventory/voice-billing/parse-audio", 422, provider_started=True) is True
    assert quota._should_consume_quota("/askquery", 401) is False



def test_cancelled_requests_finalize_according_to_provider_start(monkeypatch):
    import asyncio

    finalized = []
    monkeypatch.setattr(
        quota, "_reserve_ai_quota_slot",
        lambda *_args: (7, "2026-12-11", None),
    )
    monkeypatch.setattr(
        quota, "_finalize_ai_quota_slot",
        lambda shop, day, *, consume: finalized.append((shop, day, consume)),
    )

    class _State:
        ai_provider_started = False

    class _Request:
        method = "POST"
        headers = {"authorization": "Bearer test"}
        url = type("Url", (), {"path": "/askquery"})()

        def __init__(self, provider_started):
            self.state = _State()
            self.state.ai_provider_started = provider_started

    async def _cancelled(_request):
        raise asyncio.CancelledError()

    async def _dispatch(provider_started):
        request = _Request(provider_started)
        middleware = quota.SubscriptionAIQuotaMiddleware(app=None)
        try:
            await middleware.dispatch(request, _cancelled)
        except asyncio.CancelledError:
            return

    asyncio.run(_dispatch(False))
    asyncio.run(_dispatch(True))
    assert finalized == [
        (7, "2026-12-11", False),
        (7, "2026-12-11", True),
    ]
