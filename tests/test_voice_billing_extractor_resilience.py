import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

import inventory as inv

GOOD = {
    "interpreted_text_en": "2 kg rice for 120 rupees",
    "needs_clarification": False,
    "clarification_question": "",
    "items": [{
        "product_name_en": "rice",
        "product_name_local": "rice",
        "quantity": 2.0,
        "spoken_unit": "kg",
        "spoken_price_amount": 120,
        "spoken_price_kind": "line_total",
        "confidence": 0.95,
    }],
}


@pytest.mark.parametrize("content", [
    json.dumps(GOOD),
    "json code fence\n" + json.dumps(GOOD) + "\nend fence",
    "<think>reasoning {braces}</think>" + json.dumps(GOOD),
    "prose {braces} " + json.dumps(GOOD) + " trailing text",
    json.dumps({"result": GOOD}),
])
def test_extracts_json_from_noisy_replies(content):
    parsed = inv._voice_billing_extract_result_json(content)
    assert parsed and parsed["items"][0]["product_name_en"] == "rice"


def test_clarification_only_reply_is_preserved():
    parsed = inv._voice_billing_extract_result_json(
        json.dumps({"needs_clarification": True, "clarification_question": "Which item?"})
    )
    assert parsed["needs_clarification"] is True
    assert parsed.get("items", []) == []


@pytest.mark.parametrize("content", ["", None, "not json", "{broken", "[1, 2]", "<think>unfinished"])
def test_rejects_invalid_replies(content):
    assert inv._voice_billing_extract_result_json(content) is None


def install_fake_client(monkeypatch, script):
    calls = []

    class FakeResponse:
        def __init__(self, status, content=""):
            self.status_code = status
            self.content = content

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    "error",
                    request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"),
                    response=httpx.Response(self.status_code),
                )

        def json(self):
            return {"choices": [{"message": {"content": self.content}}]}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, *, headers, json):
            step = script[min(len(calls), len(script) - 1)]
            calls.append(json)
            if step[0] == "timeout":
                raise httpx.ReadTimeout("timeout")
            if step[0] == "sleep":
                await asyncio.sleep(step[1])
                return FakeResponse(200, step[2])
            if step[0] == "status":
                return FakeResponse(step[1])
            return FakeResponse(200, step[1])

    monkeypatch.setattr(inv.httpx, "AsyncClient", FakeClient)
    return calls


def call_extractor(models=("model-a",)):
    return asyncio.run(inv._voice_billing_call_extractor(
        api_key="fake",
        models=list(models),
        system_prompt="system",
        user_prompt="user",
        max_tokens=400,
    ))


def test_invalid_result_retries_once_with_guidance(monkeypatch):
    calls = install_fake_client(monkeypatch, [("ok", "invalid"), ("ok", json.dumps(GOOD))])
    parsed, items = call_extractor()
    assert items and parsed["items"][0]["product_name_en"] == "rice"
    assert len(calls) == 2
    assert "previous reply was unusable" in calls[1]["messages"][1]["content"]


def test_server_error_retries_once(monkeypatch):
    calls = install_fake_client(monkeypatch, [("status", 503), ("ok", json.dumps(GOOD))])
    assert call_extractor()[1]
    assert len(calls) == 2


def test_client_error_does_not_retry(monkeypatch):
    calls = install_fake_client(monkeypatch, [("status", 400)])
    with pytest.raises(HTTPException) as error:
        call_extractor()
    assert error.value.status_code == 502
    assert len(calls) == 1


def test_rate_limit_retries_once_then_returns_429(monkeypatch):
    calls = install_fake_client(monkeypatch, [("status", 429)])
    async def no_wait(_seconds):
        return None
    monkeypatch.setattr(inv.asyncio, "sleep", no_wait)
    with pytest.raises(HTTPException) as error:
        call_extractor()
    assert error.value.status_code == 429
    assert len(calls) == 2


def test_rate_limit_transient_retry_recovers_without_busy_error(monkeypatch):
    calls = install_fake_client(monkeypatch, [("status", 429), ("ok", json.dumps(GOOD))])
    async def no_wait(_seconds):
        return None
    monkeypatch.setattr(inv.asyncio, "sleep", no_wait)
    parsed, items = call_extractor()
    assert items and parsed["items"][0]["product_name_en"] == "rice"
    assert len(calls) == 2


def test_rate_limit_uses_configured_fallback(monkeypatch):
    calls = install_fake_client(monkeypatch, [("status", 429), ("ok", json.dumps(GOOD))])
    assert call_extractor(models=("primary", "backup"))[1]
    assert [call["model"] for call in calls] == ["primary", "backup"]


def test_two_timeouts_return_504(monkeypatch):
    calls = install_fake_client(monkeypatch, [("timeout",)])
    with pytest.raises(HTTPException) as error:
        call_extractor()
    assert error.value.status_code == 504
    assert len(calls) == 2


def test_hard_deadline_cancels_slow_request(monkeypatch):
    monkeypatch.setattr(inv, "_VOICE_BILLING_EXTRACTOR_BUDGET_SECONDS", 0.02)
    calls = install_fake_client(monkeypatch, [("sleep", 0.2, json.dumps(GOOD))])
    with pytest.raises(HTTPException) as error:
        call_extractor()
    assert error.value.status_code == 504
    assert len(calls) == 1


def test_fallback_is_opt_in(monkeypatch):
    monkeypatch.delenv("GROQ_VOICE_BILLING_FALLBACK_MODEL", raising=False)
    assert inv._voice_billing_extractor_models("primary") == ["primary"]
    monkeypatch.setenv("GROQ_VOICE_BILLING_FALLBACK_MODEL", "backup")
    assert inv._voice_billing_extractor_models("primary") == ["primary", "backup"]


def test_five_examples_are_prompt_guidance_only():
    assert len(inv._VOICE_BILLING_FEW_SHOT_EXAMPLES) == 5
    assert "NOT part of the transcript" in inv._voice_billing_few_shot_block()
    assert "బియ్యం" in inv._voice_billing_few_shot_block()
