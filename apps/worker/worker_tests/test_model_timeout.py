"""Model requests are bounded: a provider that goes silent fails the request with `model_timeout` after
EAP_MODEL_REQUEST_TIMEOUT_S, while streamed output (reasoning tokens included) counts as progress.

The `litellm:` cases talk to a local OpenAI-compatible stub over a real socket; nothing here needs Postgres."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic_ai import direct
from pydantic_ai.messages import ModelRequest, TextPart, ThinkingPart

from eap_schemas.models_policy import ModelPolicy
from eap_worker.config import DEFAULT_MODEL_TIMEOUT_S, WorkerSettings
from eap_worker.errors import classify
from eap_worker.models import make_resolver

MODEL = "litellm:stub-reasoner"
Reply = Callable[[asyncio.StreamWriter], Awaitable[None]]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def settings(base_url: str, timeout: float) -> WorkerSettings:
    return WorkerSettings(
        app_database_url="unused", dbos_system_database_url="unused", dbos_system_schema="unused", app_version="t",
        executor_id="t", allowed_tools=None, litellm_base_url=base_url, litellm_api_key="not-a-real-key",
        allowed_models=ModelPolicy.parse("litellm:*,test:*"), model_timeout_s=timeout,
    )


@asynccontextmanager
async def gateway(reply: Reply) -> AsyncIterator[tuple[str, list[bytes]]]:
    """An OpenAI-compatible endpoint that answers every request with `reply`: (base URL, request lines seen)."""
    seen: list[bytes] = []
    handlers: set[asyncio.Task[Any]] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handlers.add(asyncio.current_task())  # type: ignore[arg-type]
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(head.split(b"\r\n", 1)[0])
        length = next((int(line.split(b":")[1]) for line in head.split(b"\r\n")
                       if line.lower().startswith(b"content-length:")), 0)
        await reader.readexactly(length)
        try:
            await reply(writer)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1", seen
    finally:
        server.close()
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


async def headers(writer: asyncio.StreamWriter) -> None:
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
    await writer.drain()


async def chunk(writer: asyncio.StreamWriter, delta: dict[str, Any], finish: str | None = None) -> None:
    body = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "stub-reasoner",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    writer.write(f"data: {json.dumps(body)}\n\n".encode())
    await writer.drain()


async def silent(writer: asyncio.StreamWriter) -> None:
    await asyncio.sleep(3600)


async def headers_then_silent(writer: asyncio.StreamWriter) -> None:
    await headers(writer)
    await asyncio.sleep(3600)


async def reasons_then_silent(writer: asyncio.StreamWriter) -> None:
    await headers(writer)
    await chunk(writer, {"role": "assistant", "reasoning_content": "hmm"})
    await asyncio.sleep(3600)


async def stream_from(base_url: str, timeout: float) -> Any:
    model = make_resolver(lambda: settings(base_url, timeout))(None, MODEL)
    async with direct.model_request_stream(model, [ModelRequest.user_text_prompt("hi")]) as response:
        async for _ in response:
            pass
    return response.get()


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [silent, headers_then_silent, reasons_then_silent])
async def test_a_silent_provider_fails_the_request_with_model_timeout(reply):
    async with gateway(reply) as (base_url, seen):
        with pytest.raises(Exception) as failed:  # noqa: PT011 - classified below
            await asyncio.wait_for(stream_from(base_url, 1.0), 30)
    failure = classify(failed.value)
    assert (failure.status, failure.code) == ("failed", "model_timeout"), failed.value
    assert "did not respond" in failure.error and base_url not in failure.error
    assert len(seen) == 1  # the request reached the gateway, and the client did not retry it


@pytest.mark.anyio
async def test_a_silent_provider_fails_a_request_that_is_not_streamed():
    async with gateway(silent) as (base_url, _seen):
        model = make_resolver(lambda: settings(base_url, 1.0))(None, MODEL)
        with pytest.raises(Exception) as failed:  # noqa: PT011
            await asyncio.wait_for(direct.model_request(model, [ModelRequest.user_text_prompt("hi")]), 30)
    assert classify(failed.value).code == "model_timeout", failed.value


@pytest.mark.anyio
async def test_reasoning_tokens_count_as_progress():
    async def slow_reasoner(writer: asyncio.StreamWriter) -> None:
        await headers(writer)
        for _ in range(15):  # longer in total than the timeout, never silent for long
            await chunk(writer, {"reasoning_content": "step "})
            await asyncio.sleep(0.2)
        await chunk(writer, {"content": "done"}, "stop")
        writer.write(b"data: [DONE]\n\n")

    async with gateway(slow_reasoner) as (base_url, _seen):
        response = await asyncio.wait_for(stream_from(base_url, 2.0), 60)
    assert [type(p) for p in response.parts] == [ThinkingPart, TextPart]
    assert response.parts[1].content == "done"


@pytest.mark.anyio
async def test_a_reasoning_only_answer_ends_the_stream_without_waiting():
    """A reasoning model cut off at its token limit answers with no content: the request completes at once."""

    async def only_reasoning(writer: asyncio.StreamWriter) -> None:
        await headers(writer)
        await chunk(writer, {"role": "assistant", "content": "", "reasoning_content": "thinking"}, "length")
        writer.write(b"data: [DONE]\n\n")

    async with gateway(only_reasoning) as (base_url, _seen):
        response = await asyncio.wait_for(stream_from(base_url, 30.0), 60)
    assert response.finish_reason == "length"
    assert [type(p) for p in response.parts] == [ThinkingPart]


@pytest.mark.parametrize("model_id", ["litellm:stub-reasoner", "test:echo"])
def test_every_resolved_model_carries_the_timeout(model_id):
    model = make_resolver(lambda: settings("http://127.0.0.1:1/v1", 42.0))(None, model_id)
    assert model.settings is not None
    assert (model.settings["timeout"], model.settings["first_event_timeout"]) == (42.0, 42.0)


def test_the_timeout_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv("EAP_MODEL_REQUEST_TIMEOUT_S", raising=False)
    assert WorkerSettings.from_env().model_timeout_s == DEFAULT_MODEL_TIMEOUT_S == 600.0
    monkeypatch.setenv("EAP_MODEL_REQUEST_TIMEOUT_S", "1800")
    assert WorkerSettings.from_env().model_timeout_s == 1800.0
    for bad in ("0", "-1", "soon", "inf", "nan"):
        monkeypatch.setenv("EAP_MODEL_REQUEST_TIMEOUT_S", bad)
        with pytest.raises(ValueError, match="EAP_MODEL_REQUEST_TIMEOUT_S"):
            WorkerSettings.from_env()
