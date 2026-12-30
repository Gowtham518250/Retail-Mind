from types import SimpleNamespace

from subscription_quota_middleware import _allow_ai_burst


def test_voice_billing_burst_guard_limits_repeated_requests_per_shop():
    shop_id = 987654321
    path = "/api/inventory/voice-billing/parse-audio"
    assert all(_allow_ai_burst(shop_id, path) for _ in range(10))
    assert _allow_ai_burst(shop_id, path) is False


def test_burst_rejection_occurs_before_daily_quota_reservation(monkeypatch):
    import subscription_quota_middleware as quota

    class FakeDb:
        def __init__(self):
            self.execute_calls = []
            self.commit_count = 0
            self.closed = False

        def execute(self, statement, params=None):
            self.execute_calls.append((str(statement), params))
            raise AssertionError("Daily quota SQL must not run after burst rejection")

        def commit(self):
            self.commit_count += 1

        def rollback(self):
            pass

        def close(self):
            self.closed = True

    db = FakeDb()
    authenticated = []

    def fake_current_user(credentials, *, db):
        authenticated.append(credentials.credentials)
        return {"role": "OWNER", "user_id": 42}

    monkeypatch.setattr(quota, "sessionLocal", lambda: db)
    monkeypatch.setattr(quota, "get_current_user_dict", fake_current_user)
    entitlement_calls = []

    def fake_entitlement(_db, _shop_id):
        entitlement_calls.append((_db, _shop_id))
        return {"daily_ai_query_limit": 5}

    monkeypatch.setattr(quota, "get_business_default_entitlement", fake_entitlement)
    monkeypatch.setattr(quota, "_allow_ai_burst", lambda shop_id, path: False)

    shop_id, usage_date, response = quota._reserve_ai_quota_slot(
        "Bearer test-token",
        "/api/inventory/voice-billing/parse-audio",
    )

    assert authenticated == ["test-token"]
    assert entitlement_calls == []
    assert shop_id is None
    assert usage_date is None
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert db.execute_calls == []
    assert db.commit_count == 0
    assert db.closed is True


def test_background_ai_burst_rejection_fails_closed_before_quota_database_work(monkeypatch):
    import subscription_quota_middleware as quota

    class FakeDb:
        def __init__(self):
            self.execute_calls = []
            self.closed = False

        def execute(self, statement, params=None):
            self.execute_calls.append((str(statement), params))
            raise AssertionError("Quota SQL must not run after burst rejection")

        def close(self):
            self.closed = True

        def rollback(self):
            pass

    db = FakeDb()
    monkeypatch.setattr(quota, "sessionLocal", lambda: db)
    monkeypatch.setattr(quota, "_allow_ai_burst", lambda shop_id, path: False)
    entitlement_calls = []
    monkeypatch.setattr(
        quota,
        "get_business_default_entitlement",
        lambda _db, _shop_id: entitlement_calls.append((_db, _shop_id)),
    )

    shop_id, usage_date, denied = quota._reserve_background_ai_quota_slot(
        42,
        "/growth/marketing/automation",
    )

    assert shop_id is None
    assert usage_date is None
    assert denied == {"code": "AI_BURST_LIMIT"}
    assert entitlement_calls == []
    assert db.execute_calls == []
    assert db.closed is True


def test_background_ai_reservation_uses_same_daily_shop_entitlement(monkeypatch):
    import subscription_quota_middleware as quota

    class FakeDb:
        def __init__(self):
            self.commit_count = 0
            self.closed = False

        def commit(self):
            self.commit_count += 1

        def rollback(self):
            pass

        def close(self):
            self.closed = True

    db = FakeDb()
    monkeypatch.setattr(quota, "sessionLocal", lambda: db)
    monkeypatch.setattr(quota, "_allow_ai_burst", lambda shop_id, path: True)
    entitlement_calls = []
    monkeypatch.setattr(
        quota,
        "get_business_default_entitlement",
        lambda _db, _shop_id: (
            entitlement_calls.append((_db, _shop_id))
            or {"daily_ai_query_limit": 7}
        ),
    )
    reservation_calls = []
    monkeypatch.setattr(
        quota,
        "_try_reserve",
        lambda _db, shop_id, day, limit: (
            reservation_calls.append((shop_id, day, limit))
            or SimpleNamespace(used_count=0, reserved_count=1)
        ),
    )

    shop_id, usage_date, denied = quota._reserve_background_ai_quota_slot(
        42,
        "/growth/marketing/automation",
    )

    assert (shop_id, usage_date is not None, denied) == (42, True, None)
    assert entitlement_calls == [(db, 42)]
    assert reservation_calls[0][0] == 42
    assert reservation_calls[0][2] == 7
    assert db.commit_count == 1
    assert db.closed is True


def test_background_ai_reservation_rejects_untrusted_scope(monkeypatch):
    import subscription_quota_middleware as quota

    session_calls = []
    monkeypatch.setattr(quota, "sessionLocal", lambda: session_calls.append(True))

    assert quota._reserve_background_ai_quota_slot(
        42,
        "/askquery",
    ) == (None, None, {"code": "AI_QUOTA_INVALID_SCOPE"})
    assert session_calls == []
