from __future__ import annotations

import pytest
import requests

from backend.core.config import LLMConfig
from backend.members.adapters import (
    ClaudeAdapter,
    MemberAction,
    NonRetryableProviderError,
    OpenAICompatibleAdapter,
    ProviderBillingError,
    RetryableProviderError,
    _extract_json,
    reset_billing_circuits,
)


class FakeResponse:
    def __init__(self, status_code: int, payload, *, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.payload = payload
        self.headers = headers or {}

    def json(self):
        return self.payload


def _openai_adapter() -> OpenAICompatibleAdapter:
    return OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_surface="chat_completions",
            api_key="key",
            base_url="https://gateway.invalid/v1",
            model="model",
        )
    )


@pytest.fixture(autouse=True)
def _clean_billing_circuits():
    reset_billing_circuits()
    yield
    reset_billing_circuits()


def test_openai_rate_limit_retries_and_honors_retry_after(monkeypatch):
    calls = 0
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls < 3:
            return FakeResponse(
                429,
                {"error": {"message": "rate limited"}},
                headers={"Retry-After": "1.25"},
            )
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": '{"action":"done","reason":"ok"}'}}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("backend.members.adapters.time.sleep", sleeps.append)

    assert _openai_adapter().decide({"step": 1}).kind == "done"
    assert calls == 3
    assert sleeps == [1.25, 1.25]


def test_openai_server_error_exhaustion_is_typed_and_bounded(monkeypatch):
    calls = 0
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse(503, {"error": {"message": "temporarily unavailable"}})

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("backend.members.adapters.random.uniform", lambda low, high: high)
    monkeypatch.setattr("backend.members.adapters.time.sleep", sleeps.append)

    with pytest.raises(RetryableProviderError) as caught:
        _openai_adapter().chat([{"role": "user", "content": "hello"}])

    assert calls == 3
    assert sleeps == [0.5, 1.0]
    assert caught.value.retryable is True
    assert caught.value.status_code == 503


def test_openai_timeout_retries_then_succeeds(monkeypatch):
    calls = 0
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise requests.Timeout("upstream read timed out")
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": "recovered"}}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("backend.members.adapters.random.uniform", lambda low, high: high)
    monkeypatch.setattr("backend.members.adapters.time.sleep", sleeps.append)

    assert _openai_adapter().chat([{"role": "user", "content": "hello"}]) == "recovered"
    assert calls == 2
    assert sleeps == [0.5]


def test_openai_auth_error_is_non_retryable(monkeypatch):
    calls = 0

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse(401, {"error": {"message": "invalid API key"}})

    monkeypatch.setattr("requests.post", fake_post)

    with pytest.raises(NonRetryableProviderError) as caught:
        _openai_adapter().chat([{"role": "user", "content": "hello"}])

    assert calls == 1
    assert caught.value.retryable is False
    assert caught.value.status_code == 401


def test_openai_compatibility_degrade_does_not_backoff(monkeypatch):
    bodies: list[dict] = []
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        bodies.append(kwargs["json"])
        if len(bodies) == 1:
            return FakeResponse(
                400,
                {"error": {"message": "response_format json_schema is not supported"}},
            )
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": '{"action":"done","reason":"ok"}'}}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("backend.members.adapters.time.sleep", sleeps.append)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_surface="chat_completions",
            api_key="key",
            base_url="https://api.openai.com/v1",
            model="gpt-5.6",
        )
    )

    assert adapter.decide({"step": 1}).kind == "done"
    assert len(bodies) == 2
    assert bodies[0]["response_format"]["type"] == "json_schema"
    assert bodies[1]["response_format"] == {"type": "json_object"}
    assert sleeps == []


def test_openai_auto_surface_fallback_remains_available(monkeypatch):
    urls: list[str] = []
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        urls.append(url)
        if url.endswith("/responses"):
            return FakeResponse(404, {"error": {"message": "unknown endpoint"}})
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": '{"action":"done","reason":"ok"}'}}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("backend.members.adapters.time.sleep", sleeps.append)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_surface="auto",
            api_key="key",
            base_url="https://gateway.invalid/v1",
            model="gpt-5.6",
        )
    )

    assert adapter.decide({"step": 1}).kind == "done"
    assert urls == [
        "https://gateway.invalid/v1/responses",
        "https://gateway.invalid/v1/chat/completions",
    ]
    assert sleeps == []


def test_anthropic_uses_the_same_retry_policy(monkeypatch):
    calls = 0
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return FakeResponse(
                429,
                {"error": {"message": "rate limited"}},
                headers={"Retry-After": "0"},
            )
        return FakeResponse(200, {"content": [{"type": "text", "text": "ok"}]})

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("backend.members.adapters.time.sleep", sleeps.append)
    adapter = ClaudeAdapter(
        LLMConfig(
            api_format="anthropic",
            api_key="key",
            base_url="https://anthropic.invalid/v1/messages",
            model="claude-model",
        )
    )

    assert adapter.chat([{"role": "user", "content": "hello"}]) == "ok"
    assert calls == 2
    assert sleeps == [0.0]


def test_truncated_json_recovers_only_complete_values():
    recovered = _extract_json('analysis\n{"action":"done","reason":"complete value"')
    assert MemberAction.from_obj(recovered).kind == "done"

    semantic_failure = _extract_json('{"action":"not-a-real-action"')
    with pytest.raises(ValueError, match="invalid action kind"):
        MemberAction.from_obj(semantic_failure)

    with pytest.raises(ValueError, match="no JSON action"):
        _extract_json('{"action":"bash","command":"echo flag')




class _StreamResponse:
    """Minimal SSE response for ConversationAdapter."""

    def __init__(self, payloads, *, done: bool = True):
        self.payloads = payloads
        self.done = done

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    def iter_lines(self):
        for payload in self.payloads:
            yield ("data: " + payload).encode()
            yield b""
        if self.done:
            yield b"data: [DONE]"
            yield b""


def _conversation(api_format="openai", surface="auto", **kwargs):
    from backend.competition.conversation import ConversationAdapter

    return ConversationAdapter(
        LLMConfig(
            api_format=api_format,
            api_surface=surface,
            api_key="k",
            base_url="https://provider.invalid/v1",
            model="m",
        ),
        **kwargs,
    )


def _run(adapter, request):
    import threading

    adapter.request = request
    return adapter.turn(
        [{"role": "user", "content": "go"}], "system", [], lambda _t: None,
        threading.Event(),
    )


def test_chat_completions_usage_is_requested_and_parsed():
    """A streamed chat completion omits usage unless stream_options asks."""
    bodies = []

    def request(url, **kwargs):
        bodies.append(kwargs["json"])
        return _StreamResponse([
            '{"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}',
            '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
            ('{"choices":[],"usage":{"prompt_tokens":1200,"completion_tokens":34,'
            '"completion_tokens_details":{"reasoning_tokens":12}}}'),
        ])

    turn = _run(_conversation(), request)

    assert bodies[0]["stream_options"] == {"include_usage": True}
    assert turn.usage == {
        "prompt_tokens": 1200, "output_tokens": 34, "reasoning_tokens": 12
    }


def test_stream_options_are_dropped_when_the_provider_rejects_them():
    """Losing usage reporting is acceptable; failing the turn is not."""
    attempts = []

    class Rejecting:
        status_code = 400
        text = "Unrecognized request argument supplied: stream_options"

    def request(url, **kwargs):
        attempts.append(dict(kwargs["json"]))
        if "stream_options" in kwargs["json"]:
            error = requests.HTTPError("400 Bad Request")
            error.response = Rejecting()
            raise error
        return _StreamResponse([
            '{"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}',
        ])

    adapter = _conversation()
    turn = _run(adapter, request)

    assert len(attempts) == 2
    assert "stream_options" in attempts[0]
    assert "stream_options" not in attempts[1]
    assert turn.text == "ok"
    assert turn.usage is None
    assert adapter._stream_usage_supported is False
    _run(adapter, request)
    assert "stream_options" not in attempts[2]


def test_an_unrelated_400_is_not_swallowed_as_a_stream_options_problem():
    class Rejecting:
        status_code = 400
        text = "model not found"

    def request(url, **kwargs):
        error = requests.HTTPError("400 Bad Request")
        error.response = Rejecting()
        raise error

    with pytest.raises(requests.HTTPError):
        _run(_conversation(), request)


def test_anthropic_usage_is_merged_across_start_and_delta_events():
    """Anthropic splits input and output counts across two events."""
    def request(url, **kwargs):
        return _StreamResponse(
            [
                ('{"type":"message_start","message":{"usage":{"input_tokens":900,'
                '"cache_read_input_tokens":100}}}'),
                ('{"type":"content_block_start","index":0,'
                '"content_block":{"type":"text","text":""}}'),
                ('{"type":"content_block_delta","index":0,'
                '"delta":{"type":"text_delta","text":"hello"}}'),
                ('{"type":"message_delta","delta":{"stop_reason":"end_turn"},'
                '"usage":{"output_tokens":42}}'),
                '{"type":"message_stop"}',
            ],
            done=False,
        )

    turn = _run(_conversation(api_format="anthropic"), request)

    assert turn.usage["prompt_tokens"] == 1000
    assert turn.usage["output_tokens"] == 42
    assert turn.text == "hello"


def test_responses_usage_is_read_from_the_completed_event():
    def request(url, **kwargs):
        return _StreamResponse(
            [
                '{"type":"response.output_text.delta","delta":"done"}',
                ('{"type":"response.completed","response":{"output":[],'
                '"usage":{"input_tokens":777,"output_tokens":21,'
                '"output_tokens_details":{"reasoning_tokens":9}}}}'),
            ],
            done=False,
        )

    turn = _run(_conversation(surface="responses"), request)

    assert turn.usage == {
        "prompt_tokens": 777, "output_tokens": 21, "reasoning_tokens": 9
    }


def test_a_truncated_turn_still_reports_its_usage():
    from backend.competition.conversation import TurnTruncated

    def request(url, **kwargs):
        return _StreamResponse([
            '{"choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}',
            ('{"choices":[{"index":0,"delta":{},"finish_reason":"length"}],'
            '"usage":{"prompt_tokens":50,"completion_tokens":4096}}'),
        ])

    with pytest.raises(TurnTruncated) as caught:
        _run(_conversation(), request)

    assert caught.value.turn.usage["output_tokens"] == 4096


def test_provider_session_id_is_stable_across_rebuilt_adapters():
    """Session affinity must survive a reconnect, not be reinvented."""
    durable = "ipc-session-abc123"
    first = _conversation(provider_session_id=durable)
    second = _conversation(provider_session_id=durable)
    assert first.provider_session_id == second.provider_session_id == durable
    assert _conversation().provider_session_id != _conversation().provider_session_id


def test_first_response_hook_runs_for_tool_only_stream():
    adapter = _conversation()
    responses = []
    adapter.on_first_response = lambda: responses.append("first event")
    turn = _run(adapter, lambda *args, **kwargs: _StreamResponse([
        '{"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
        '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call1","function":{"name":"bash","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}',
    ]))
    assert responses == ["first event"]
    assert turn.tools[0].id == "call1"
    assert turn.text == ""


def test_member_adapter_accepts_a_durable_provider_session_id():
    durable = "ipc-agent-stable99"
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai", api_key="k",
            base_url="https://provider.invalid/v1", model="m",
        ),
        name="amber",
        provider_session_id=durable,
    )
    assert adapter.provider_session_id == durable


def test_output_budget_and_read_timeout_come_from_configuration():
    captured = {}

    def request(url, **kwargs):
        captured.update(kwargs)
        return _StreamResponse([
            '{"type":"message_start","message":{"usage":{"input_tokens":1}}}',
            '{"type":"message_stop"}',
        ], done=False)

    adapter = _conversation(
        api_format="anthropic", max_output_tokens=32768, read_timeout=300
    )
    _run(adapter, request)

    assert captured["json"]["max_tokens"] == 32768
    assert captured["timeout"] == (15, 300)


def _run_with_reasoning(adapter, request):
    """Run one turn capturing the answer and reasoning channels separately."""
    import threading

    adapter.request = request
    text: list[str] = []
    reasoning: list[str] = []
    turn = adapter.turn(
        [{"role": "user", "content": "go"}], "system", [], text.append,
        threading.Event(), reasoning.append,
    )
    return turn, "".join(text), "".join(reasoning)


def test_anthropic_thinking_is_streamed_without_entering_the_answer():
    """Thinking must reach the reasoning channel, not the assistant text."""

    def request(url, **kwargs):
        return _StreamResponse([
            ('{"type":"content_block_start","index":0,'
            '"content_block":{"type":"thinking"}}'),
            ('{"type":"content_block_delta","index":0,'
            '"delta":{"type":"thinking_delta","thinking":"let me check"}}'),
            ('{"type":"content_block_start","index":1,'
            '"content_block":{"type":"text","text":""}}'),
            ('{"type":"content_block_delta","index":1,'
            '"delta":{"type":"text_delta","text":"the answer"}}'),
            '{"type":"message_stop"}',
        ], done=False)

    turn, text, reasoning = _run_with_reasoning(
        _conversation(api_format="anthropic"), request
    )

    assert reasoning == "let me check"
    assert text == "the answer"
    assert turn.text == "the answer"


def test_chat_completions_reasoning_content_is_streamed():
    """DeepSeek-style ``reasoning_content`` increments are parsed."""

    def request(url, **kwargs):
        return _StreamResponse([
            ('{"choices":[{"index":0,"delta":{"reasoning_content":"step one"},'
            '"finish_reason":null}]}'),
            ('{"choices":[{"index":0,"delta":{"reasoning":" step two"},'
            '"finish_reason":null}]}'),
            ('{"choices":[{"index":0,"delta":{"content":"done"},'
            '"finish_reason":null}]}'),
            '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
        ])

    turn, text, reasoning = _run_with_reasoning(_conversation(), request)

    assert reasoning == "step one step two"
    assert text == "done"
    assert turn.text == "done"


def test_responses_reasoning_summary_is_streamed():
    def request(url, **kwargs):
        return _StreamResponse([
            '{"type":"response.reasoning_summary_text.delta","delta":"planning"}',
            '{"type":"response.output_text.delta","delta":"result"}',
            ('{"type":"response.completed","response":{"output":['
            '{"type":"message","content":[{"type":"output_text","text":"result"}]}]}}'),
        ])

    _, text, reasoning = _run_with_reasoning(
        _conversation(surface="responses"), request
    )

    assert reasoning == "planning"
    assert text == "result"


def test_a_turn_without_a_reasoning_callback_still_streams_text():
    """``emit_reasoning`` is optional: competition Members do not pass one."""

    def request(url, **kwargs):
        return _StreamResponse([
            ('{"choices":[{"index":0,"delta":{"reasoning_content":"ignored"},'
            '"finish_reason":null}]}'),
            ('{"choices":[{"index":0,"delta":{"content":"plain"},'
            '"finish_reason":null}]}'),
            '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
        ])

    turn = _run(_conversation(), request)

    assert turn.text == "plain"


def test_openai_truncated_chat_bumps_budget_then_continues(monkeypatch):
    bodies: list[dict] = []

    def fake_post(url, **kwargs):
        bodies.append(kwargs["json"])
        index = len(bodies)
        if index == 1:
            return FakeResponse(
                200,
                {"choices": [{"message": {"content": "part-one-"}, "finish_reason": "length"}]},
            )
        if index == 2:
            return FakeResponse(
                200,
                {"choices": [{"message": {"content": "part-two-"}, "finish_reason": "length"}]},
            )
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": "part-three"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr("requests.post", fake_post)

    result = _openai_adapter().chat([{"role": "user", "content": "hello"}])

    assert result == "part-two-part-three"
    # The first answer was cut at the provider default budget, so the retry
    # asks again with an explicit, larger cap.
    assert "max_tokens" not in bodies[0]
    assert bodies[1]["max_tokens"] == 8192
    # Still truncated: one continuation pass stitches onto the partial answer.
    continuation = bodies[2]["messages"]
    assert continuation[-2] == {"role": "assistant", "content": "part-two-"}
    assert "continue exactly where you stopped" in continuation[-1]["content"].lower()


def test_openai_truncated_decide_falls_back_to_repair(monkeypatch):
    bodies: list[dict] = []

    def fake_post(url, **kwargs):
        bodies.append(kwargs["json"])
        if len(bodies) <= 2:
            return FakeResponse(
                200,
                {"choices": [{"message": {"content": '{"action":"don'}, "finish_reason": "length"}]},
            )
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": '{"action":"done"}'}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr("requests.post", fake_post)

    assert _openai_adapter().decide({"step": 1}).kind == "done"
    # initial + explicit-budget retry + the caller's repair pass
    assert len(bodies) == 3
    assert bodies[1]["max_tokens"] == 8192


def test_billing_error_trips_circuit_and_fails_fast(monkeypatch):
    calls = 0

    def fake_post(url, **kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse(402, {"error": {"message": "Insufficient Balance"}})

    monkeypatch.setattr("requests.post", fake_post)

    with pytest.raises(ProviderBillingError) as caught:
        _openai_adapter().chat([{"role": "user", "content": "hello"}])
    assert calls == 1
    assert caught.value.billing is True
    assert caught.value.retryable is False

    # The circuit is process-wide: a fresh adapter for the same key fails fast
    # instead of hammering the exhausted account again.
    with pytest.raises(ProviderBillingError):
        _openai_adapter().chat([{"role": "user", "content": "hello"}])
    assert calls == 1

    reset_billing_circuits()
    with pytest.raises(ProviderBillingError):
        _openai_adapter().chat([{"role": "user", "content": "hello"}])
    assert calls == 2


def test_billing_marker_on_rate_limit_status_is_classified(monkeypatch):
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        response = FakeResponse(429, {"error": {"message": "Insufficient Balance"}})
        response.text = "Insufficient Balance"
        return response

    monkeypatch.setattr("requests.post", fake_post)
    monkeypatch.setattr("backend.members.adapters.time.sleep", sleeps.append)

    with pytest.raises(ProviderBillingError):
        _openai_adapter().chat([{"role": "user", "content": "hello"}])


def test_key_rotation_failover_on_billing(monkeypatch):
    authorizations: list[str] = []

    def fake_post(url, **kwargs):
        authorization = kwargs["headers"]["Authorization"]
        authorizations.append(authorization)
        if authorization == "Bearer sk-primary":
            return FakeResponse(402, {"error": {"message": "Insufficient Balance"}})
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": "rotated"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_surface="chat_completions",
            api_key="sk-primary",
            api_keys=["sk-spare"],
            base_url="https://gateway.invalid/v1",
            model="model",
        )
    )

    assert adapter.chat([{"role": "user", "content": "hello"}]) == "rotated"
    assert authorizations == ["Bearer sk-primary", "Bearer sk-spare"]

    # The exhausted primary is circuit-broken, so the next adapter starts
    # directly on the spare key.
    authorizations.clear()
    fresh = OpenAICompatibleAdapter(adapter.config)
    assert fresh.chat([{"role": "user", "content": "hello"}]) == "rotated"
    assert authorizations == ["Bearer sk-spare"]


def test_key_rotation_failover_on_auth_error(monkeypatch):
    authorizations: list[str] = []

    def fake_post(url, **kwargs):
        authorizations.append(kwargs["headers"]["Authorization"])
        if len(authorizations) == 1:
            return FakeResponse(401, {"error": {"message": "invalid API key"}})
        return FakeResponse(
            200,
            {"choices": [{"message": {"content": "rotated"}, "finish_reason": "stop"}]},
        )

    monkeypatch.setattr("requests.post", fake_post)
    adapter = OpenAICompatibleAdapter(
        LLMConfig(
            api_format="openai",
            api_surface="chat_completions",
            api_key="sk-primary",
            api_keys=["sk-spare"],
            base_url="https://gateway.invalid/v1",
            model="model",
        )
    )

    assert adapter.chat([{"role": "user", "content": "hello"}]) == "rotated"
    assert authorizations == ["Bearer sk-primary", "Bearer sk-spare"]


def test_anthropic_truncated_chat_continues(monkeypatch):
    bodies: list[dict] = []

    def fake_post(url, **kwargs):
        bodies.append(kwargs["json"])
        if len(bodies) == 1:
            return FakeResponse(
                200,
                {"content": [{"type": "text", "text": "part-one-"}], "stop_reason": "max_tokens"},
            )
        return FakeResponse(
            200,
            {"content": [{"type": "text", "text": "part-two"}], "stop_reason": "end_turn"},
        )

    monkeypatch.setattr("requests.post", fake_post)
    adapter = ClaudeAdapter(
        LLMConfig(
            api_format="anthropic",
            api_key="key",
            base_url="https://anthropic.invalid/v1/messages",
            model="claude-model",
        )
    )

    assert adapter.chat([{"role": "user", "content": "hello"}]) == "part-one-part-two"
    continuation = bodies[1]["messages"]
    assert continuation[-2] == {"role": "assistant", "content": "part-one-"}


def test_llm_config_key_pool_dedupes_and_covers_configured():
    cfg = LLMConfig(api_key=" sk-main ", api_keys=["sk-main", "sk-spare", ""])
    assert cfg.key_pool() == ["sk-main", "sk-spare"]
    assert cfg.configured is False  # no base_url yet
    cfg.base_url = "https://gateway.invalid/v1"
    assert cfg.configured is True

    pool_only = LLMConfig(api_keys=["sk-spare"], base_url="https://gateway.invalid/v1")
    assert pool_only.key_pool() == ["sk-spare"]
    assert pool_only.configured is True
