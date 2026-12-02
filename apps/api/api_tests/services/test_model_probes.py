"""The image input probe (eap_api.services.model_probes) against a stub provider: what is recorded for a right, a
wrong, a refused and a failed answer, which models are probed, and that nothing a provider says is kept or logged."""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import struct
import zlib

import pytest
from sqlalchemy import create_engine, text

from eap_api import model_discovery
from eap_api.services.model_probes import PROBE_COLOURS, ModelProbeService, ProbeTransportError
from eap_run_store import ModelProbeStore

from ..run_helpers import PG_URL, requires_pg

pytestmark = requires_pg

KEY = "sk-probe-SECRET-123"
BODY_MARKER = "leaked-response-body-marker"
HOLD_AT_MOST_S = 30


def png_colour(data_url: str) -> str:
    """The colour name of a solid PNG sent as a data URL (decoded, so the test knows what the model was shown)."""
    assert data_url.startswith("data:image/png;base64,")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, at = {}, 8
    while at < len(raw):
        length = struct.unpack(">I", raw[at:at + 4])[0]
        kind, data = raw[at + 4:at + 8], raw[at + 8:at + 8 + length]
        assert struct.unpack(">I", raw[at + 8 + length:at + 12 + length])[0] == zlib.crc32(kind + data)
        chunks[kind] = chunks.get(kind, b"") + data
        at += 12 + length
    width, height, depth, colour_type = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    assert (depth, colour_type) == (8, 2)
    pixels = zlib.decompress(chunks[b"IDAT"])
    assert len(pixels) == height * (1 + 3 * width)
    rgb = tuple(pixels[1:4])
    assert pixels == (b"\x00" + bytes(rgb) * width) * height  # one solid colour
    return next(name for name, value in PROBE_COLOURS.items() if value == rgb)


def answer(content: str | None, finish: str = "stop") -> tuple[int, dict]:
    return 200, {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}],
                 "note": BODY_MARKER}


class Provider:
    """A stub chat endpoint; `behaviour(model, shown_colour | None)` gives (status, body) or raises."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls: list[tuple[str, dict, dict]] = []
        self.active = 0
        self.most_active = 0

    async def __call__(self, url, headers, body, timeout_s):
        self.calls.append((url, dict(headers), body))
        assert timeout_s <= 60
        content = body["messages"][0]["content"]
        shown = None
        if isinstance(content, list):
            shown = png_colour(next(p for p in content if p["type"] == "image_url")["image_url"]["url"])
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await self.hold()
            return self.behaviour(body["model"], shown)
        finally:
            self.active -= 1

    async def hold(self) -> None:
        """While a call is in flight."""


class HeldProvider(Provider):
    """Holds every call until `together` of them are in flight, then lets the loop run whatever else is ready before
    releasing them, so a call over the limit is counted too. A limiter that never lets that many in fails after
    HOLD_AT_MOST_S instead of hanging."""

    def __init__(self, behaviour, together: int):
        super().__init__(behaviour)
        self.together = together
        self.released: asyncio.Event | None = None

    async def hold(self) -> None:
        if self.released is None:
            self.released = asyncio.Event()
        if self.active == self.together:
            asyncio.get_running_loop().call_soon(self.released.set)  # after the tasks already queued
        try:
            await asyncio.wait_for(self.released.wait(), HOLD_AT_MOST_S)
        except TimeoutError:
            self.released.set()  # one wait, not one per model
            raise


def sees(model, shown):
    return answer(f"{shown.capitalize()}." if shown else "ok")


@pytest.fixture
def gateway(monkeypatch):
    """LiteLLM discovery: the models of `names` (a list a test fills), `embed` an embedder, `speech` no chat model."""
    names: list[str] = []
    monkeypatch.setenv("EAP_LITELLM_BASE_URL", "https://gw.example.test/v1")
    monkeypatch.setenv("EAP_LITELLM_API_KEY", KEY)
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*,litellm:*")

    def get(url, headers, timeout_s):
        if "/model/info" in url:
            return {"data": [
                {"model_name": "embed", "model_info": {"mode": "embedding"}},
                {"model_name": "speech", "model_info": {"mode": "audio_transcription"}},
                *({"model_name": n, "model_info": {"mode": "chat", "supports_vision": True}} for n in names),
            ]}
        return {"data": [{"id": n} for n in [*names, "embed", "speech"]]}

    monkeypatch.setattr(model_discovery, "http_get", get)
    model_discovery.clear_cache()
    yield names
    model_discovery.clear_cache()


@pytest.fixture
def store():
    engine = create_engine(PG_URL)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM model_capability_probes"))
    yield ModelProbeStore(engine)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM model_capability_probes"))
    engine.dispose()


def service(store, provider, **kwargs) -> ModelProbeService:
    return ModelProbeService(store, post=provider, rng=random.Random(7), **kwargs)


def run(svc, **kwargs):
    return {r.model_id: (r.outcome, r.error_code) for r in asyncio.run(svc.run(**kwargs))}


def test_two_right_answers_are_ok(gateway, store):
    gateway.append("eyes")
    provider = Provider(sees)
    assert run(service(store, provider)) == {"litellm:eyes": ("ok", None)}
    assert store.verdict("litellm:eyes", "image").supported is True
    assert len(provider.calls) == 2
    url, headers, body = provider.calls[0]
    assert url == "https://gw.example.test/v1/chat/completions"
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert body["model"] == "eyes"
    shown = [png_colour(c[2]["messages"][0]["content"][1]["image_url"]["url"]) for c in provider.calls]
    assert shown[0] != shown[1]


@pytest.mark.parametrize("reply", [
    lambda shown: "red",  # the same word whatever it is shown: it cannot match both
    lambda shown: "I cannot view images.",
    lambda shown: "It could be red, green, blue or yellow",
    lambda shown: f"<think>{shown}</think> I am not sure",
])
def test_an_answer_that_does_not_name_both_colours_is_wrong(gateway, store, reply):
    gateway.append("blind")
    assert run(service(store, Provider(lambda m, shown: answer(reply(shown))))) == {"litellm:blind": ("wrong", None)}
    assert store.verdict("litellm:blind", "image").supported is False


def test_thinking_before_the_answer_does_not_count_against_it(gateway, store):
    gateway.append("thinker")
    provider = Provider(lambda m, shown: answer(f"<think>red or blue?</think>\n**{shown.upper()}**"))
    assert run(service(store, provider)) == {"litellm:thinker": ("ok", None)}


def test_a_rejected_image_request_is_refused_when_the_model_answers_text(gateway, store):
    gateway.append("textual")
    provider = Provider(lambda m, shown: answer("ok") if shown is None else (400, {"error": BODY_MARKER}))
    assert run(service(store, provider)) == {"litellm:textual": ("refused", "http_400")}
    assert store.verdict("litellm:textual", "image").supported is False
    assert len(provider.calls) == 2  # the image, then text only; no second image


def test_a_model_that_rejects_everything_is_an_error_not_a_verdict(gateway, store):
    gateway.append("broken")  # an exhausted budget or an unknown parameter answers 400 too
    provider = Provider(lambda m, shown: (400, {"error": BODY_MARKER}))
    assert run(service(store, provider)) == {"litellm:broken": ("error", "http_400")}
    assert store.verdict("litellm:broken", "image") is None


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
def test_an_http_error_is_recorded_by_its_status_only(gateway, store, status):
    gateway.append("down")
    provider = Provider(lambda m, shown: (status, {"error": BODY_MARKER}))
    assert run(service(store, provider)) == {"litellm:down": ("error", f"http_{status}")}
    assert len(provider.calls) == 1
    assert store.verdict("litellm:down", "image") is None


@pytest.mark.parametrize("reply,code", [
    ((200, {"unexpected": BODY_MARKER}), "bad_response"),
    ((200, None), "bad_response"),
    (answer(None, "length"), "truncated"),
    (answer("", "length"), "truncated"),
])
def test_an_answer_that_cannot_be_read_is_an_error(gateway, store, reply, code):
    gateway.append("odd")
    assert run(service(store, Provider(lambda m, shown: reply))) == {"litellm:odd": ("error", code)}


@pytest.mark.parametrize("code", ["timeout", "connection"])
def test_a_transport_failure_is_recorded(gateway, store, code):
    gateway.append("gone")

    def fail(model, shown):
        raise ProbeTransportError(code)

    assert run(service(store, Provider(fail))) == {"litellm:gone": ("error", code)}


def test_nothing_secret_or_answered_reaches_the_rows_or_the_logs(gateway, store, caplog):
    gateway.extend(["a", "b", "c", "d"])

    def behaviour(model, shown):
        if model == "a":
            return answer(f"{BODY_MARKER} {KEY}")
        if model == "b":
            return 500, {"error": f"{BODY_MARKER} {KEY}"}
        if model == "c":
            raise RuntimeError(f"{BODY_MARKER} {KEY} https://gw.example.test")
        return sees(model, shown)

    with caplog.at_level(logging.DEBUG):
        results = run(service(store, Provider(behaviour)))
    assert results["litellm:c"] == ("error", "failed")
    with store._sessions() as session:
        rows = session.execute(text("SELECT row_to_json(p)::text FROM model_capability_probes p")).scalars().all()
    assert len(rows) == 4
    for line in [*rows, caplog.text]:
        assert KEY not in line and BODY_MARKER not in line


def test_only_chat_models_without_known_image_input_are_probed(gateway, store, monkeypatch):
    gateway.extend(["new", "declared"])
    monkeypatch.setenv("EAP_IMAGE_INPUT_MODELS", "litellm:declared")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*,litellm:*,anthropic:claude-sonnet-5-5,mistral:large,openai:gpt-4o")
    assert service(store, Provider(sees)).targets() == ["litellm:new"]


def test_explicit_openai_and_cloudflare_models_are_probed_at_their_endpoints(gateway, store, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "openai:gpt-3.5-turbo,cloudflare:@cf/meta/llama")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-test")
    monkeypatch.setenv("EAP_CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("EAP_CLOUDFLARE_GATEWAY_ID", "gate")
    monkeypatch.setattr(model_discovery, "http_get", lambda *a: {})  # listings fail: only the explicit entries
    model_discovery.clear_cache()
    provider = Provider(sees)
    assert set(run(service(store, provider))) == {"openai:gpt-3.5-turbo", "cloudflare:@cf/meta/llama"}
    by_model = {body["model"]: (url, headers, body) for url, headers, body in provider.calls}
    url, headers, body = by_model["gpt-3.5-turbo"]
    assert url == "https://api.openai.com/v1/chat/completions" and "max_completion_tokens" in body
    url, headers, body = by_model["@cf/meta/llama"]
    assert url == "https://api.cloudflare.com/client/v4/accounts/acct/ai/v1/chat/completions"
    assert headers["cf-aig-gateway-id"] == "gate" and "max_tokens" in body


def test_a_probed_model_waits_for_the_age_limit_unless_forced(gateway, store):
    gateway.append("eyes")
    provider = Provider(sees)
    svc = service(store, provider, max_age_days=30)
    assert run(svc) and run(svc) == {}
    assert run(svc, force=True) == {"litellm:eyes": ("ok", None)}
    with store._sessions.begin() as session:
        session.execute(text("UPDATE model_capability_probes SET attempted_at = now() - interval '31 days'"))
    assert run(svc) == {"litellm:eyes": ("ok", None)}
    assert len(provider.calls) == 6


def test_named_models_are_probed_now(gateway, store):
    gateway.extend(["a", "b"])
    svc = service(store, Provider(sees))
    run(svc)
    assert run(svc, models=["litellm:a"]) == {"litellm:a": ("ok", None)}


@pytest.mark.parametrize("model", ["test:echo", "anthropic:claude-sonnet-5-5", "mistral:x", "litellm", "litellm:*"])
def test_naming_a_model_that_cannot_be_probed_is_refused(gateway, store, model):
    with pytest.raises(ValueError, match="cannot be probed|not allowed"):
        run(service(store, Provider(sees)), models=[model])


def test_probes_run_a_few_at_a_time(gateway, store, monkeypatch):
    async def inline(func, /, *args, **kwargs):
        return func(*args, **kwargs)

    # The store calls run on the loop, not on threads, so which calls are in flight does not depend on timing.
    monkeypatch.setattr(asyncio, "to_thread", inline)
    gateway.extend([f"m{i}" for i in range(12)])
    provider = HeldProvider(sees, together=3)
    reports = run(service(store, provider, concurrency=3))
    assert provider.most_active == 3
    assert list(reports.values()) == [("ok", None)] * 12


def test_a_model_without_a_configured_provider_is_left_unclaimed(store, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "litellm:ghost")
    for name in ("EAP_LITELLM_BASE_URL", "OPENAI_BASE_URL", "EAP_LITELLM_API_KEY", "LITELLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    model_discovery.clear_cache()
    assert run(service(store, Provider(sees))) == {}
    assert store.get("litellm:ghost", "image") is None
