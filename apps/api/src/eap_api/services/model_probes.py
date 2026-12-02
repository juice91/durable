"""The image input probe: whether a chat model sees an image, found by showing it one.

A model is sent two small solid-colour PNGs, made here, in two different colours, one request each, and asked for the
colour in one word. Both right: `ok`, it takes images. An answer that does not name the colour (and only it): `wrong`.
A rejected image request (HTTP 400, 413, 415, 422) of a model that then answers a text-only request: `refused`.
Everything else (another status, a time-out, an answer that cannot be read, a model that rejects text too) is `error`,
which says nothing: an earlier verdict stays and the model is probed again after RETRY_AFTER.

Probed: the chat models of the platform's list (EAP_ALLOWED_MODELS, discovery expanded) on LiteLLM, OpenAI and
Cloudflare whose image input neither the static table nor EAP_IMAGE_INPUT_MODELS answers, when never probed or last
probed more than EAP_MODEL_PROBE_MAX_AGE_DAYS ago. The API runs this in the background and
`python -m eap_api.probe_models` on request; no request ever waits for a probe.

What is kept and logged is the model id, the outcome and a short code (`http_503`, `timeout`): never a response body,
an answer, a URL or a credential.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
import struct
import zlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from eap_api import model_discovery
from eap_api.services.model_catalog import model_items
from eap_run_store import ModelProbeStore
from eap_schemas.models_policy import ModelPolicy

log = logging.getLogger(__name__)

IMAGE = "image"
PROBE_COLOURS: dict[str, tuple[int, int, int]] = {
    "red": (220, 0, 0), "green": (0, 160, 0), "blue": (0, 0, 220), "yellow": (255, 220, 0),
}
PROMPT = "What colour fills this image? Answer with one English word."
TEXT_PROMPT = "Answer with one word: ok"
IMAGE_SIZE = 64
# A cap, not what a probe costs: the answer is one word, but a reasoning model spends tokens before it.
MAX_ANSWER_TOKENS = 2048
TIMEOUT_S = 60.0
DEFAULT_MAX_AGE_DAYS = 30
DEFAULT_CONCURRENCY = 4
RETRY_AFTER = timedelta(days=1)  # after an attempt that ended in an error
CLAIM_FOR = timedelta(seconds=4 * TIMEOUT_S)  # longer than one model's requests
_REFUSALS = (400, 413, 415, 422)
_THINKING = re.compile(r"<(think|thinking|reasoning)>.*?(</\1>|$)", re.DOTALL | re.IGNORECASE)

# (url, headers, JSON body, timeout_s) -> (status, parsed JSON body or None). Raises ProbeTransportError when there
# is no answer. Tests pass their own.
HttpPost = Callable[[str, Mapping[str, str], dict[str, Any], float], Awaitable[tuple[int, Any]]]


class ProbeTransportError(Exception):
    """No HTTP answer; `code` is "timeout" or "connection"."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def default_http_post(
    url: str, headers: Mapping[str, str], body: dict[str, Any], timeout_s: float
) -> tuple[int, Any]:
    import httpx2

    try:
        async with httpx2.AsyncClient(timeout=timeout_s, follow_redirects=False) as client:
            response = await client.post(url, headers=dict(headers), json=body)
    except httpx2.TimeoutException:
        raise ProbeTransportError("timeout") from None
    except httpx2.HTTPError:
        raise ProbeTransportError("connection") from None
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def solid_png(rgb: tuple[int, int, int], size: int = IMAGE_SIZE) -> bytes:
    """A `size` x `size` 8-bit RGB PNG of one colour."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + bytes(rgb) * size) * size  # each row: filter 0, then the pixels
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


def names_colour(answer: str, colour: str) -> bool:
    """Whether the answer names this colour and no other of the probe's (reasoning set aside)."""
    words = set(re.findall(r"[a-z]+", _THINKING.sub(" ", answer).lower()))
    return words & set(PROBE_COLOURS) == {colour}


@dataclass(frozen=True)
class ProbeResult:
    outcome: str  # eap_run_store.model_probes.PROBE_OUTCOMES
    error_code: str | None = None


@dataclass(frozen=True)
class ProbeReport:
    model_id: str
    outcome: str
    error_code: str | None


class _Probe:
    """One model's probe over its provider's chat completions endpoint."""

    def __init__(self, post: HttpPost, provider: str, name: str, endpoint: tuple[str, dict[str, str]]) -> None:
        self.post = post
        self.name = name
        self.url, self.headers = endpoint
        self.cap = "max_completion_tokens" if provider == "openai" else "max_tokens"

    async def _ask(self, content: Any) -> tuple[int, Any]:
        body = {"model": self.name, "messages": [{"role": "user", "content": content}], self.cap: MAX_ANSWER_TOKENS}
        return await self.post(self.url, self.headers, body, TIMEOUT_S)

    async def image(self, colours: Sequence[str]) -> ProbeResult:
        try:
            for colour in colours:
                url = "data:image/png;base64," + base64.b64encode(solid_png(PROBE_COLOURS[colour])).decode("ascii")
                status, body = await self._ask(
                    [{"type": "text", "text": PROMPT}, {"type": "image_url", "image_url": {"url": url}}])
                if status in _REFUSALS:
                    # A 400 may be anything (a budget, a parameter): the images are refused only if text is not.
                    text_status, _ = await self._ask(TEXT_PROMPT)
                    return ProbeResult("refused" if text_status == 200 else "error", f"http_{status}")
                if status != 200:
                    return ProbeResult("error", f"http_{status}")
                try:
                    choice = body["choices"][0]
                    answer = choice["message"].get("content")
                    cut_short = choice.get("finish_reason") == "length"
                except (KeyError, IndexError, TypeError, AttributeError):
                    return ProbeResult("error", "bad_response")
                if not isinstance(answer, str | None):
                    return ProbeResult("error", "bad_response")
                if not names_colour(answer or "", colour):
                    return ProbeResult("error", "truncated") if cut_short else ProbeResult("wrong")
        except ProbeTransportError as exc:
            return ProbeResult("error", exc.code)
        return ProbeResult("ok")


class ModelProbeService:
    def __init__(
        self, store: ModelProbeStore, *, post: HttpPost | None = None,
        max_age_days: int = DEFAULT_MAX_AGE_DAYS, concurrency: int = DEFAULT_CONCURRENCY,
        rng: random.Random | None = None,
    ) -> None:
        self.store = store
        self.post = post or default_http_post
        self.max_age = timedelta(days=max_age_days)
        self.concurrency = concurrency
        self.rng = rng or random.Random()

    def targets(self) -> list[str]:
        """The offered models whose image input only a probe can answer (module docstring). Blocking: discovery."""
        found = []
        for item in model_items(ModelPolicy.from_env()):
            provider, name = item["provider"], item["name"]
            if item["wildcard"] or provider not in model_discovery.PROBEABLE_PROVIDERS:
                continue
            if item["capabilities"]["source"] == "unknown" and model_discovery.is_chat_model(provider, name):
                found.append(item["id"])
        return found

    @staticmethod
    def check_named(model_id: str) -> None:
        """ValueError for a model a person names that cannot be probed."""
        provider, _, name = model_id.partition(":")
        if provider not in model_discovery.PROBEABLE_PROVIDERS or name in ("", "*"):
            raise ValueError(
                f"{model_id} cannot be probed: name one model of {', '.join(model_discovery.PROBEABLE_PROVIDERS)}")
        if not ModelPolicy.from_env().allows(provider, name):
            raise ValueError(f"{model_id} is not allowed by EAP_ALLOWED_MODELS")

    async def run(self, models: Sequence[str] | None = None, *, force: bool = False) -> list[ProbeReport]:
        """Probe what is due (every target with `force`), or exactly the named models, now. A model another process
        is probing, or whose provider is not configured, is left out. At most `concurrency` at a time."""
        if models is None:
            wanted = await asyncio.to_thread(self.targets)
        else:
            for model_id in models:
                self.check_named(model_id)
            wanted, force = list(dict.fromkeys(models)), True
        slots = asyncio.Semaphore(self.concurrency)

        async def one(model_id: str) -> ProbeReport | None:
            async with slots:
                return await self._probe(model_id, force)

        return [report for report in await asyncio.gather(*(one(m) for m in wanted)) if report is not None]

    async def _probe(self, model_id: str, force: bool) -> ProbeReport | None:
        provider, _, name = model_id.partition(":")
        endpoint = model_discovery.chat_endpoint(provider)
        if endpoint is None:
            return None
        claimed = await asyncio.to_thread(
            self.store.claim, model_id, IMAGE, max_age=None if force else self.max_age,
            retry_after=RETRY_AFTER, lease=CLAIM_FOR,
        )
        if not claimed:
            return None
        try:
            result = await _Probe(self.post, provider, name, endpoint).image(
                self.rng.sample(sorted(PROBE_COLOURS), 2))
        except Exception as exc:  # noqa: BLE001 - one model's failure; the text may carry a URL or a body
            log.warning("model probe failed model=%s error=%s", model_id, type(exc).__name__)
            result = ProbeResult("error", "failed")
        await asyncio.to_thread(self.store.record, model_id, IMAGE, result.outcome, result.error_code)
        log.info("model probe model=%s capability=%s outcome=%s code=%s",
                 model_id, IMAGE, result.outcome, result.error_code or "-")
        return ProbeReport(model_id, result.outcome, result.error_code)
