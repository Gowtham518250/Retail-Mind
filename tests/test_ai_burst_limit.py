from subscription_quota_middleware import _allow_ai_burst


def test_voice_billing_burst_guard_limits_repeated_requests_per_shop():
    shop_id = 987654321
    path = "/api/inventory/voice-billing/parse-audio"
    assert all(_allow_ai_burst(shop_id, path) for _ in range(4))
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
    monkeypatch.setattr(
        quota,
        "get_business_default_entitlement",
        lambda _db, _shop_id: {"daily_ai_query_limit": 5},
    )
    monkeypatch.setattr(quota, "_allow_ai_burst", lambda shop_id, path: False)

    shop_id, usage_date, response = quota._reserve_ai_quota_slot(
        "Bearer test-token",
        "/api/inventory/voice-billing/parse-audio",
    )

    assert authenticated == ["test-token"]
    assert shop_id is None
    assert usage_date is None
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert db.execute_calls == []
    assert db.commit_count == 0
    assert db.closed is True



def test_all_paid_ai_entrypoints_are_covered_by_daily_quota():
    import subscription_quota_middleware as quota

    expected = {
        "/api/inventory/voice-billing/parse",
        "/api/inventory/voice-billing/parse-audio",
        "/askquery/transcribe",
        "/askquery/translate-answer",
        "/askquery/product-discovery",
        "/api/agent/chat",
        "/api/agent/voice",
    }
    assert expected.issubset(quota.AI_PATHS)
