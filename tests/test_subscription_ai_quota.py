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
        self.commits = 0
        self.rollbacks = 0
        self.closed = 0

    def execute(self, statement, _params=None):
        sql = str(statement)
        if "UPDATE rm_ai_daily_usage" in sql:
            return _Result(self.reservation)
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
    assert burst_calls == []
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
    assert db.rollbacks == 1
    assert db.closed == 1
