"""Embedding images in the gateway's native form (docs/knowledge/images.md). No database."""

from __future__ import annotations

import asyncio
import base64

import pytest

from eap_knowledge.images import encode_png
from eap_schemas.settings import SettingError  # noqa: F401  (the registry is what image_capable reads)
from eap_worker import kb_ingest
from eap_worker.embeddings import ImageModelRequired, embed_images, is_retryable
from worker_tests.test_embeddings import IDS, QWEN, cos, fake_gateway, qwen_settings, query, settings  # noqa: F401

PNG = encode_png(2, 2, b"\x00" * 12, color_type=2)
JPEG = b"\xff\xd8\xff\xd9"


def images(s, items, model_id="test:hash", key="embed:batch:0"):
    return asyncio.run(embed_images(s, request_key=key, model_id=model_id, images=items, **IDS))


def labelled(label: str) -> bytes:
    return encode_png(2, 2, b"\x00" * 12, color_type=2, text={"label": label})


def test_one_request_per_image_in_the_native_form(fake_gateway, monkeypatch):
    monkeypatch.setenv("EAP_IMAGE_EMBEDDING_MODELS", QWEN)
    call = images(qwen_settings(), [("image/png", PNG), ("image/jpeg", JPEG)], model_id=QWEN)
    first, second = fake_gateway["requests"]
    assert first["body"] == {
        "model": "Qwen3-VL-Embedding-8B-mlx-8bit",
        "input": [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(PNG).decode()}}],
        "dimensions": 1024,
        "encoding_format": "float",
    }
    assert second["body"]["input"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert not any(isinstance(item, str) for r in fake_gateway["requests"] for item in r["body"]["input"])
    assert first["url"].startswith("http://embed-gateway/v1") and first["auth"] == "Bearer embed-key"
    assert fake_gateway["client_kwargs"]["max_retries"] == 0
    # One usage record for the call, tokens summed, no query instruction applied to anything.
    assert call.requests == 2 and len(call.vectors) == 2
    assert call.usage["operation"] == "embedding" and call.usage["input_tokens"] == 14
    assert call.event_data["inputs"] == 2 and call.event_data["requests"] == 2
    assert "base64" not in repr(call.event_data) + repr(call.usage)


def test_a_gateway_without_usage_leaves_the_call_unmeasured(fake_gateway, monkeypatch):
    monkeypatch.setenv("EAP_IMAGE_EMBEDDING_MODELS", "litellm:*")
    fake_gateway["usage"] = False
    call = images(qwen_settings(), [("image/png", PNG)], model_id=QWEN)
    assert call.usage_measured is False and call.input_tokens == 0


@pytest.mark.parametrize("status,retryable", [(429, True), (500, True), (400, False), (401, False)])
def test_gateway_errors_are_classified_like_text_ones_and_carry_no_body(fake_gateway, monkeypatch, status, retryable):
    monkeypatch.setenv("EAP_IMAGE_EMBEDDING_MODELS", QWEN)
    fake_gateway["status"] = status
    with pytest.raises(Exception) as info:
        images(qwen_settings(), [("image/png", PNG)], model_id=QWEN)
    assert is_retryable(info.value) is retryable
    assert kb_ingest.is_rate_limited(info.value) is (status == 429)
    assert "boom" not in str(info.value)


def test_wrong_dimensions_are_refused(fake_gateway, monkeypatch):
    monkeypatch.setenv("EAP_IMAGE_EMBEDDING_MODELS", QWEN)
    fake_gateway["dims"] = 8
    with pytest.raises(ValueError, match="1024"):
        images(qwen_settings(), [("image/png", PNG)], model_id=QWEN)


def test_a_model_not_listed_for_images_is_refused_before_any_request(fake_gateway, monkeypatch):
    monkeypatch.delenv("EAP_IMAGE_EMBEDDING_MODELS", raising=False)  # default: test:* only
    with pytest.raises(ImageModelRequired) as info:
        images(qwen_settings(), [("image/png", PNG)], model_id=QWEN)
    assert info.value.code == "image_model_required" and fake_gateway["requests"] == []


def test_a_text_query_finds_the_labelled_scripted_image():
    call = images(settings(), [("image/png", labelled("red square")), ("image/png", labelled("blue circle"))])
    wanted = query(settings(), "red square").vector
    assert cos(wanted, call.vectors[0]) > cos(wanted, call.vectors[1])
    assert call.usage_measured is False
