"""Regression tests for the Retail Mind agent provider fallback."""
import asyncio
import os
import pytest
from types import SimpleNamespace

from fastapi import HTTPException

os.environ.setdefault("SECRET_KEY", "retail-mind-agent-ci-only-not-for-production")

from agentic import graph as graph_module


class _RateLimited(Exception):
    status_code = 429


def test_agent_retries_with_fallback_model_after_primary_429(monkeypatch):
    requested_models = []

    class _FakeAsyncGroq:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create)
            )

        async def _create(self, **kwargs):
            requested_models.append(kwargs["model"])
            if kwargs["model"] == "openai/gpt-oss-120b":
                raise _RateLimited("model rate limited")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Fallback response", tool_calls=[])
                    )
                ]
            )

        async def close(self):
            return None

    monkeypatch.setattr(graph_module, "AsyncGroq", _FakeAsyncGroq)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("RETAIL_MIND_AGENT_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("RETAIL_MIND_AGENT_FALLBACK_MODEL", "openai/gpt-oss-20b")

    result = asyncio.run(
        graph_module._call_model(
            {
                "messages": [{"role": "user", "content": "Prepare a bill"}],
                "tool_definitions": [],
                "tool_rounds": 0,
                "tool_outputs": [],
                "context": {"language_code": "en"},
            }
        )
    )

    assert requested_models == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert result["final_answer"] == "Fallback response"
    assert result["tool_calls"] == []


class _ServerUnavailable(Exception):
    status_code = 503


class _AuthenticationFailure(Exception):
    status_code = 401


def _run_agent_model_test(monkeypatch, primary_error):
    requested_models = []

    class _FakeAsyncGroq:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            requested_models.append(kwargs["model"])
            if kwargs["model"] == "openai/gpt-oss-120b":
                raise primary_error("primary provider failure")
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content="Fallback response", tool_calls=[])
            )])

        async def close(self):
            return None

    monkeypatch.setattr(graph_module, "AsyncGroq", _FakeAsyncGroq)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("RETAIL_MIND_AGENT_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("RETAIL_MIND_AGENT_FALLBACK_MODEL", "openai/gpt-oss-20b")
    return requested_models


def test_agent_retries_fallback_after_primary_provider_5xx(monkeypatch):
    requested = _run_agent_model_test(monkeypatch, _ServerUnavailable)
    result = asyncio.run(graph_module._call_model({
        "messages": [{"role": "user", "content": "How much did I sell today?"}],
        "tool_definitions": [], "tool_rounds": 0, "tool_outputs": [],
        "context": {"language_code": "en"},
    }))
    assert requested == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert result["final_answer"] == "Fallback response"


def test_agent_does_not_retry_fallback_for_authentication_failure(monkeypatch):
    requested = _run_agent_model_test(monkeypatch, _AuthenticationFailure)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(graph_module._call_model({
            "messages": [{"role": "user", "content": "Hello"}],
            "tool_definitions": [], "tool_rounds": 0, "tool_outputs": [],
            "context": {"language_code": "en"},
        }))
    assert exc_info.value.status_code == 503
    assert requested == ["openai/gpt-oss-120b"]


def test_agent_voice_uses_quality_model_by_default(monkeypatch):
    requested_models = []

    class _FakeAsyncGroq:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            requested_models.append(kwargs["model"])
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content="Voice response", tool_calls=[])
            )])

        async def close(self):
            return None

    monkeypatch.setattr(graph_module, "AsyncGroq", _FakeAsyncGroq)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.delenv("RETAIL_MIND_AGENT_VOICE_MODEL", raising=False)
    monkeypatch.delenv("RETAIL_MIND_AGENT_VOICE_FALLBACK_MODEL", raising=False)
    monkeypatch.delenv("RETAIL_MIND_AGENT_MODEL", raising=False)
    monkeypatch.delenv("RETAIL_MIND_AGENT_FALLBACK_MODEL", raising=False)

    result = asyncio.run(graph_module._call_model({
        "messages": [{"role": "user", "content": "Hello"}],
        "tool_definitions": [],
        "tool_rounds": 0,
        "tool_outputs": [],
        "context": {"language_code": "te", "source_channel": "voice"},
    }))

    assert requested_models == ["openai/gpt-oss-120b"]
    assert result["final_answer"] == "Voice response"


def test_voice_agent_does_not_silently_downgrade_on_rate_limit(monkeypatch):
    requested_models = []

    class _FakeAsyncGroq:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            requested_models.append(kwargs["model"])
            raise _RateLimited("voice model rate limited")

        async def close(self):
            return None

    monkeypatch.setattr(graph_module, "AsyncGroq", _FakeAsyncGroq)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.delenv("RETAIL_MIND_AGENT_VOICE_MODEL", raising=False)
    monkeypatch.delenv("RETAIL_MIND_AGENT_VOICE_FALLBACK_MODEL", raising=False)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(graph_module._call_model({
            "messages": [{"role": "user", "content": "Add two kg rice at fifty rupees"}],
            "tool_definitions": [], "tool_rounds": 0, "tool_outputs": [],
            "context": {"language_code": "te", "source_channel": "voice"},
        }))

    assert exc_info.value.status_code == 503
    assert requested_models == ["openai/gpt-oss-120b"]


def test_text_agent_keeps_quality_model_default(monkeypatch):
    requested_models = []

    class _FakeAsyncGroq:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            requested_models.append(kwargs["model"])
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content="Text response", tool_calls=[])
            )])

        async def close(self):
            return None

    monkeypatch.setattr(graph_module, "AsyncGroq", _FakeAsyncGroq)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.delenv("RETAIL_MIND_AGENT_MODEL", raising=False)
    monkeypatch.delenv("RETAIL_MIND_AGENT_FALLBACK_MODEL", raising=False)

    result = asyncio.run(graph_module._call_model({
        "messages": [{"role": "user", "content": "Hello"}],
        "tool_definitions": [],
        "tool_rounds": 0,
        "tool_outputs": [],
        "context": {"language_code": "en", "source_channel": "text"},
    }))

    assert requested_models == ["openai/gpt-oss-120b"]
    assert result["final_answer"] == "Text response"



@pytest.mark.parametrize("backup,retries", [("openai/gpt-oss-20b", 0), ("", 1)])
def test_voice_client_only_waits_and_retries_without_a_backup(monkeypatch, backup, retries):
    seen = []

    class _FakeAsyncGroq:
        def __init__(self, **kwargs):
            seen.append(kwargs["max_retries"])
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **_kwargs):
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok", tool_calls=[])
            )])

        async def close(self):
            return None

    monkeypatch.setattr(graph_module, "AsyncGroq", _FakeAsyncGroq)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("RETAIL_MIND_AGENT_VOICE_FALLBACK_MODEL", backup)
    asyncio.run(graph_module._call_model({
        "messages": [{"role": "user", "content": "Hello"}],
        "tool_definitions": [], "tool_rounds": 0, "tool_outputs": [],
        "context": {"source_channel": "voice", "language_code": "en"},
    }))
    assert seen == [retries]
