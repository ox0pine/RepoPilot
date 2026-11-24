from __future__ import annotations

from dataclasses import dataclass

import httpx

from repopilot.execution.tools import ProtocolError, ToolCall, tool_definitions, validate_batch
from repopilot.integration.model_stream import (
    CONNECT_TIMEOUT_SECONDS,
    MAX_RESPONSE_BYTES,
    READ_TIMEOUT_SECONDS,
    ResponseTooLarge,
    read_chat_stream,
)
from repopilot.persistence.settings import StoredModelSettings


class ModelError(Exception):
    status_code = 502


@dataclass(frozen=True)
class ModelReply:
    content: str
    calls: tuple[ToolCall, ...]
    usage: dict[str, int] | None = None


class ModelClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    @staticmethod
    def payload(settings: StoredModelSettings, messages: list[dict]) -> dict:
        """The exact outbound body; budget accounting must reuse it."""
        return {
            'model': settings.model, 'messages': messages, 'tools': tool_definitions(),
            'stream': True, 'stream_options': {'include_usage': True},
        }

    async def complete(self, settings: StoredModelSettings, messages: list[dict], seen_call_ids: set[str]) -> ModelReply:
        if not settings.model.strip():
            raise ModelError('请先在设置中配置并选择模型')
        payload = self.payload(settings, messages)
        headers = {'Authorization': f'Bearer {settings.api_key}'} if settings.api_key else {}
        try:
            async with (
                httpx.AsyncClient(
                    transport=self.transport,
                    timeout=httpx.Timeout(READ_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
                    follow_redirects=False, trust_env=False,
                ) as client,
                client.stream(
                    'POST', f"{settings.base_url.rstrip('/')}/chat/completions",
                    headers=headers, json=payload,
                ) as response,
            ):
                if response.status_code in (401, 403):
                    raise ModelError('模型服务拒绝访问，请检查设置中的端点和 API Key')
                if response.status_code == 429:
                    raise ModelError('模型服务请求过于频繁，请稍后手动重试')
                if not 200 <= response.status_code < 300:
                    raise ModelError('模型服务暂时不可用，请稍后手动重试')
                result = await read_chat_stream(response, max_bytes=MAX_RESPONSE_BYTES)
            calls = validate_batch(result.tool_calls, seen_call_ids) if result.tool_calls else ()
            return ModelReply(result.content, calls, result.usage)
        except ResponseTooLarge:
            raise ModelError('模型响应超过保存上限，未执行工具') from None
        except (TimeoutError, httpx.TimeoutException):
            raise ModelError('模型请求超时，结果未知，未自动重试') from None
        except httpx.HTTPError:
            raise ModelError('无法连接模型服务，结果未知，未自动重试') from None
        except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError, ProtocolError):
            raise ModelError('模型响应或工具批次无效，未执行工具') from None
