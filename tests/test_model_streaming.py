from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from factories import make_goal, make_source

from repopilot.domain.tasks import GoalContent, TaskError
from repopilot.execution.model import ModelClient, ModelError
from repopilot.integration import model_stream
from repopilot.integration.goals import GoalClient
from repopilot.integration.model_stream import (
    CONNECT_TIMEOUT_SECONDS,
    MAX_RESPONSE_BYTES,
    READ_TIMEOUT_SECONDS,
)
from repopilot.persistence.settings import StoredModelSettings

DONE = b"data: [DONE]\n\n"
REASONING = "PRIVATE CHAIN OF THOUGHT"


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.consumed = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk


def settings() -> StoredModelSettings:
    return StoredModelSettings(
        base_url="https://provider.invalid/v1", model="streaming-fixture", api_key="secret",
    )


def event(envelope: object) -> bytes:
    return b"data: " + json.dumps(envelope, ensure_ascii=False).encode() + b"\n\n"


def delta(
    value: dict | None = None, finish: str | None = None, *, usage: object = None,
) -> bytes:
    envelope = {
        "choices": [{"index": 0, "delta": value or {}, "finish_reason": finish}],
    }
    if usage is not None:
        envelope["usage"] = usage
    return event(envelope)


def response(chunks: list[bytes]) -> httpx.Response:
    return httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, stream=Chunks(chunks),
    )


def tool_stream(*, finish: str = "tool_calls", done: bytes = DONE) -> bytes:
    arguments = json.dumps({"command": "touch forbidden"})
    return b"".join([
        delta({"tool_calls": [{
            "index": 0, "id": "call-1", "type": "function",
            "function": {"name": "shell", "arguments": arguments},
        }]}),
        delta(finish=finish),
        done,
    ])


async def test_fragmented_content_and_final_usage_ignore_reasoning() -> None:
    body = b"".join([
        delta({
            "role": "assistant", "content": "分片", "reasoning_content": REASONING,
        }),
        delta({"content": "回复", "thinking": REASONING}),
        delta(finish="stop"),
        event({"choices": [], "usage": {
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
            "completion_tokens_details": {"reasoning_tokens": 999},
        }}),
        DONE,
    ])
    # Deliberately split UTF-8 code points and SSE lines across transport chunks.
    chunks = [body[index:index + 5] for index in range(0, len(body), 5)]
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payload = json.loads(request.content)
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}
        return response(chunks)

    reply = await ModelClient(transport=httpx.MockTransport(respond)).complete(
        settings(), [{"role": "user", "content": "Continue"}], set(),
    )
    assert reply.content == "分片回复"
    assert reply.calls == ()
    assert reply.usage == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    assert REASONING not in repr(reply)
    assert len(requests) == 1


async def test_goal_accepts_only_streamed_strict_goal_content() -> None:
    expected = make_goal()
    encoded = json.dumps(expected.model_dump(mode="json"), ensure_ascii=False)
    midpoint = len(encoded) // 2
    body = b"".join([
        delta({"content": encoded[:midpoint], "reasoning": REASONING}),
        delta({"content": encoded[midpoint:]}),
        delta(finish="stop"),
        DONE,
    ])

    def respond(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"] is True
        return response([body[:17], body[17:]])

    goal = await GoalClient(transport=httpx.MockTransport(respond)).generate(
        settings(), make_source(), None, None,
    )
    assert isinstance(goal, GoalContent)
    assert goal == expected
    assert REASONING not in goal.model_dump_json()


async def test_tool_call_is_aggregated_across_sse_and_transport_chunks() -> None:
    arguments = json.dumps({"path": "calc.py"})
    body = b"".join([
        delta({"tool_calls": [{
            "index": 0, "id": "read-1", "type": "function",
            "function": {"name": "read_file", "arguments": arguments[:8]},
        }]}),
        delta({"tool_calls": [{
            "index": 0, "function": {"arguments": arguments[8:]},
        }]}),
        delta(finish="tool_calls"),
        DONE,
    ])
    seen: set[str] = set()
    reply = await ModelClient(transport=httpx.MockTransport(
        lambda request: response([body[:31], body[31:57], body[57:]]),
    )).complete(settings(), [], seen)
    assert len(reply.calls) == 1
    assert reply.calls[0].id == "read-1"
    assert reply.calls[0].name == "read_file"
    assert reply.calls[0].arguments == {"path": "calc.py", "start_line": 1, "end_line": 200}
    assert seen == {"read-1"}
    assert reply.usage is None


@pytest.mark.parametrize("corrupt", [
    tool_stream(done=b""),
    tool_stream(done=b"data: [DONE]\n"),
    tool_stream(done=b"") + b"data:   \n\n" + DONE,
    tool_stream(done=b"") + b"event: error\ndata: {\"error\":{\"message\":\"private\"}}\n\n" + DONE,
    tool_stream(finish="stop"),
    tool_stream(done=b"") + b"data: {broken\n\n" + DONE,
])
async def test_corrupt_tool_stream_never_returns_an_executable_batch(corrupt: bytes) -> None:
    seen: set[str] = set()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response([corrupt[:23], corrupt[23:]])

    with pytest.raises(ModelError) as caught:
        await ModelClient(transport=httpx.MockTransport(respond)).complete(settings(), [], seen)
    assert "未执行工具" in str(caught.value)
    assert "private" not in str(caught.value)
    assert seen == set()
    assert len(requests) == 1


async def test_duplicate_streamed_call_ids_reject_the_whole_batch() -> None:
    call = {
        "id": "same", "type": "function",
        "function": {"name": "shell", "arguments": json.dumps({"command": "true"})},
    }
    body = b"".join([
        delta({"tool_calls": [{"index": 0, **call}, {"index": 1, **call}]}),
        delta(finish="tool_calls"), DONE,
    ])
    seen: set[str] = set()
    with pytest.raises(ModelError, match="未执行工具"):
        await ModelClient(transport=httpx.MockTransport(
            lambda request: response([body]),
        )).complete(settings(), [], seen)
    assert seen == set()


@pytest.mark.parametrize("usage", [
    [], {"prompt_tokens": 1, "completion_tokens": 2},
    {"prompt_tokens": True, "completion_tokens": 2, "total_tokens": 3},
    {"prompt_tokens": -1, "completion_tokens": 2, "total_tokens": 1},
])
async def test_invalid_usage_rejects_completion(usage: object) -> None:
    body = delta({"content": "valid"}, usage=usage) + delta(finish="stop") + DONE
    with pytest.raises(ModelError, match="未执行工具"):
        await ModelClient(transport=httpx.MockTransport(
            lambda request: response([body]),
        )).complete(settings(), [], set())


async def test_read_deadline_is_per_chunk_and_has_no_sixty_second_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert CONNECT_TIMEOUT_SECONDS == 10
    assert READ_TIMEOUT_SECONDS >= 180
    deadlines: list[float] = []
    real_timeout = asyncio.timeout

    def record_timeout(seconds: float):
        deadlines.append(seconds)
        return real_timeout(seconds)

    monkeypatch.setattr(model_stream.asyncio, "timeout", record_timeout)
    body = delta({"content": "long"}) + delta({"content": " reasoning"}) + delta(finish="stop") + DONE
    reply = await ModelClient(transport=httpx.MockTransport(
        lambda request: response([body[:20], body[20:45], body[45:]]),
    )).complete(settings(), [], set())
    assert reply.content == "long reasoning"
    assert deadlines
    assert set(deadlines) == {READ_TIMEOUT_SECONDS}
    assert 60 not in deadlines


async def test_idle_stream_times_out_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_stream, "READ_TIMEOUT_SECONDS", 0.01)
    requests = []

    class Idle(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield delta({"content": "started"})
            await asyncio.sleep(0.05)
            yield delta(finish="stop") + DONE

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, stream=Idle())

    with pytest.raises(ModelError, match="未自动重试"):
        await ModelClient(transport=httpx.MockTransport(respond)).complete(settings(), [], set())
    assert len(requests) == 1


async def test_sse_response_limit_stops_reading_before_more_tool_data() -> None:
    stream = Chunks([b":" + b" " * (MAX_RESPONSE_BYTES - 1), b"x", tool_stream()])
    with pytest.raises(ModelError, match="超过保存上限"):
        await ModelClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream),
        )).complete(settings(), [], set())
    assert stream.consumed == 2


@pytest.mark.parametrize("suffix", ["\n附加说明", " ```"])
async def test_goal_rejects_non_json_suffix(suffix: str) -> None:
    encoded = json.dumps(make_goal().model_dump(mode="json"), ensure_ascii=False) + suffix
    body = delta({"content": encoded}) + delta(finish="stop") + DONE
    with pytest.raises(TaskError) as caught:
        await GoalClient(transport=httpx.MockTransport(
            lambda request: response([body]),
        )).generate(settings(), make_source(), None, None)
    assert caught.value.status_code == 502
