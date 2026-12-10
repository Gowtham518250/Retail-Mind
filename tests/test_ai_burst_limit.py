from subscription_quota_middleware import _allow_ai_burst


def test_voice_billing_burst_guard_limits_repeated_requests_per_shop():
    shop_id = 987654321
    path = "/api/inventory/voice-billing/parse-audio"
    assert all(_allow_ai_burst(shop_id, path) for _ in range(4))
    assert _allow_ai_burst(shop_id, path) is False
