from __future__ import annotations

import asyncio
import codecs
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

CONNECT_TIMEOUT_SECONDS = 10
READ_TIMEOUT_SECONDS = 180
MAX_RESPONSE_BYTES = 256 * 1024


class ResponseTooLarge(ValueError):
    pass


@dataclass(frozen=True)
class ChatStreamResult:
    content: str
    tool_calls: list[dict]
    usage: dict[str, int] | None


def strict_json(value: str | bytes) -> object:
    def constant(value: str) -> None:
        raise ValueError("Non-JSON constant")

    def unique(pairs: list[tuple[str, object]]) -> dict:
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = item
        return result

    return json.loads(value, parse_constant=constant, object_pairs_hook=unique)


class _SSEParser:
    """Incrementally parse complete SSE events; an incomplete EOF event is discarded."""

    def __init__(self) -> None:
        self.buffer = ""
        self.data: list[str] = []
        self.event = ""

    def _line(self, line: str, events: list[tuple[str, str]]) -> None:
        if not line:
            if self.data or self.event:
                events.append((self.event, "\n".join(self.data)))
            self.data = []
            self.event = ""
            return
        if line.startswith(":"):
            return
        field, separator, value = line.partition(":")
        if not separator:
            value = ""
        elif value.startswith(" "):
            value = value[1:]
        if field == "data":
            self.data.append(value)
        elif field == "event":
            self.event = value

    def feed(self, text: str, *, final: bool = False) -> list[tuple[str, str]]:
        self.buffer += text
        events: list[tuple[str, str]] = []
        while True:
            endings = [position for position in (self.buffer.find("\r"), self.buffer.find("\n"))
                       if position >= 0]
            if not endings:
                break
            position = min(endings)
            if (self.buffer[position] == "\r" and position + 1 == len(self.buffer)
                    and not final):
                break
            line = self.buffer[:position]
            width = 2 if self.buffer[position:position + 2] == "\r\n" else 1
            self.buffer = self.buffer[position + width:]
            self._line(line, events)
        if final:
            # SSE requires a blank line to dispatch an event. In particular, a
            # trailing data frame without its terminator cannot complete a batch.
            self.buffer = ""
            self.data = []
            self.event = ""
        return events


async def _events(response: httpx.Response, max_bytes: int) -> AsyncIterator[tuple[str, str]]:
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    parser = _SSEParser()
    chunks = response.aiter_bytes()
    size = 0
    while True:
        try:
            # This is an idle-read deadline, reset for every chunk, not a
            # deadline for the whole completion.
            async with asyncio.timeout(READ_TIMEOUT_SECONDS):
                chunk = await chunks.__anext__()
        except StopAsyncIteration:
            break
        size += len(chunk)
        if size > max_bytes:
            raise ResponseTooLarge
        for event in parser.feed(decoder.decode(chunk)):
            yield event
    for event in parser.feed(decoder.decode(b"", final=True), final=True):
        yield event


def _merge_tool_calls(calls: dict[int, dict], fragments: object) -> None:
    if not isinstance(fragments, list):
        raise TypeError("Invalid tool call deltas")
    for fragment in fragments:
        if (not isinstance(fragment, dict) or "index" not in fragment
                or not set(fragment) <= {"index", "id", "type", "function"}):
            raise ValueError("Invalid tool call delta")
        index = fragment["index"]
        if type(index) is not int or index < 0:
            raise ValueError("Invalid tool call index")
        call = calls.setdefault(index, {"function": {}})
        if "id" in fragment:
            if not isinstance(fragment["id"], str):
                raise ValueError("Invalid tool call ID")
            call["id"] = call.get("id", "") + fragment["id"]
        if "type" in fragment:
            if fragment["type"] != "function":
                raise ValueError("Invalid tool call type")
            call["type"] = "function"
        if "function" in fragment:
            function_delta = fragment["function"]
            if (not isinstance(function_delta, dict)
                    or not set(function_delta) <= {"name", "arguments"}):
                raise ValueError("Invalid function delta")
            function = call["function"]
            for key, value in function_delta.items():
                if not isinstance(value, str):
                    raise TypeError("Invalid function fragment")
                function[key] = function.get(key, "") + value


def _usage(value: object) -> dict[str, int] | None:
    if value is None or value == {}:
        return None
    if not isinstance(value, dict):
        raise TypeError("Invalid token usage")
    fields = ("prompt_tokens", "completion_tokens", "total_tokens")
    if any(field not in value or type(value[field]) is not int or value[field] < 0
           for field in fields):
        raise ValueError("Invalid token usage")
    # Drop all extension fields, including token-level reasoning details.
    return {field: value[field] for field in fields}


async def read_chat_stream(
    response: httpx.Response, *, max_bytes: int = MAX_RESPONSE_BYTES,
) -> ChatStreamResult:
    content: list[str] = []
    calls: dict[int, dict] = {}
    finish_reason: str | None = None
    usage: dict[str, int] | None = None
    done = False
    async for event, data in _events(response, max_bytes):
        if event not in ("", "message"):
            raise ValueError("Model stream error event")
        data = data.strip()
        if not data:
            raise ValueError("Empty model stream event")
        if data == "[DONE]":
            done = True
            break
        envelope = strict_json(data)
        if not isinstance(envelope, dict) or envelope.get("error") is not None:
            raise ValueError("Invalid model stream envelope")
        frame_usage = _usage(envelope.get("usage"))
        if frame_usage is not None:
            usage = frame_usage
        choices = envelope.get("choices")
        if choices == []:
            # OpenAI sends the requested usage after the finish chunk in a
            # final, choice-free frame. No other empty-choice frame is valid.
            if finish_reason is None or "usage" not in envelope:
                raise ValueError("Invalid usage-only model stream frame")
            continue
        if finish_reason is not None:
            raise ValueError("Model stream continued after finishing")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ValueError("Model stream must contain one choice")
        choice = choices[0]
        index = choice.get("index", 0)
        if type(index) is not int or index != 0:
            raise ValueError("Invalid model stream choice")
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise TypeError("Invalid model stream delta")
        if delta.get("role") not in (None, "assistant") or delta.get("function_call") is not None:
            raise ValueError("Invalid assistant delta")
        fragment = delta.get("content")
        if fragment is not None:
            if not isinstance(fragment, str):
                raise ValueError("Invalid content delta")
            content.append(fragment)
        tool_deltas = delta.get("tool_calls")
        if tool_deltas is not None:
            _merge_tool_calls(calls, tool_deltas)
        reason = choice.get("finish_reason")
        if reason is not None:
            if not isinstance(reason, str):
                raise ValueError("Invalid finish reason")
            finish_reason = reason

    if not done or finish_reason is None:
        raise ValueError("Incomplete model stream")
    if calls and set(calls) != set(range(len(calls))):
        raise ValueError("Incomplete tool call batch")
    raw_calls = [calls[index] for index in range(len(calls))]
    text = "".join(content)
    text.encode("utf-8")
    if raw_calls:
        if finish_reason != "tool_calls":
            raise ValueError("Incomplete tool call batch")
    elif finish_reason != "stop" or not text.strip():
        raise ValueError("Incomplete model response")
    return ChatStreamResult(text, raw_calls, usage)
