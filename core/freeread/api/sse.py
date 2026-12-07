"""Server-Sent Events 编码。

前端用 fetch 流式读取（原生 EventSource 不能带 X-FreeRead-Token 头），格式仍遵循 SSE 规范。
"""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import Any

from anyio import CancelScope
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from freeread.infra.jobs.events import EventBus
from freeread.infra.llm.errors import LLMError
from freeread.services.llm_preflight import PreflightError

HEARTBEAT_SECONDS = 15.0

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def encode(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def bus_stream(
    bus: EventBus,
    types: set[str],
    is_disconnected: Callable[[], Awaitable[bool]],
    heartbeat: float = HEARTBEAT_SECONDS,
) -> AsyncIterator[str]:
    """把总线上指定类型的事件转成 SSE。

    先发 `ready`，订阅建立后客户端再拉全量状态，才不会漏掉中间的事件。
    订阅者积压溢出时发 `resync`，提示客户端重新拉全量状态。
    """
    async with bus.subscribe() as sub:
        yield encode("ready", {})
        while not await is_disconnected():
            if sub.overflowed:
                sub.overflowed = False
                yield encode("resync", {})
            try:
                # asyncio.timeout 而非 wait_for：后者在 3.11 上可能吞掉断开连接时的取消
                async with asyncio.timeout(heartbeat):
                    event = await sub.get()
            except TimeoutError:
                yield ": ping\n\n"
                continue
            if event.type in types:
                yield encode(event.type, event.data)


def sse_response(stream: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(stream, media_type="text/event-stream", headers=SSE_HEADERS)


class _ModelStreamResponse(StreamingResponse):
    def __init__(self, stream: AsyncGenerator[str, None]) -> None:
        super().__init__(stream, media_type="text/event-stream", headers=SSE_HEADERS)
        self._stream = stream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 连接可能在发送事件时断开，此时生成器仍停在 yield。
            with CancelScope(shield=True):
                await self._stream.aclose()


def model_sse_response(
    events: AsyncGenerator[tuple[str, BaseModel], None],
    is_disconnected: Callable[[], Awaitable[bool]],
) -> StreamingResponse:
    async def stream() -> AsyncGenerator[str, None]:
        try:
            async for name, payload in events:
                if await is_disconnected():
                    break
                yield encode(name, payload.model_dump(mode="json"))
        except PreflightError as e:
            yield encode("error", {"code": e.code, "message": str(e), "provider_id": e.provider_id})
        except LLMError as e:
            yield encode("error", {"code": "llm_error", "message": str(e), "provider_id": None})
        finally:
            with CancelScope(shield=True):
                await events.aclose()
        yield encode("done", {})

    return _ModelStreamResponse(stream())
