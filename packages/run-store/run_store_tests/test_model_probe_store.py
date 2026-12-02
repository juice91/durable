"""The recorded capability probes of models (eap_run_store.model_probes): who is due, one prober at a time, and the
last conclusive answer, which an inconclusive attempt does not take away."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from eap_run_store import ModelProbeStore

MONTH = timedelta(days=30)
DAY = timedelta(days=1)
LEASE = timedelta(minutes=5)


@pytest.fixture
def probes(engine):
    model_id = f"litellm:probe-{uuid.uuid4().hex[:10]}"
    yield ModelProbeStore(engine), model_id
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM model_capability_probes WHERE model_id = :m"), {"m": model_id})


def claim(store, model_id, max_age=MONTH):
    return store.claim(model_id, "image", max_age=max_age, retry_after=DAY, lease=LEASE)


def age(engine, model_id, by: timedelta):
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE model_capability_probes SET attempted_at = attempted_at - make_interval(secs => :s),"
                 " claimed_until = claimed_until - make_interval(secs => :s) WHERE model_id = :m"),
            {"s": by.total_seconds(), "m": model_id},
        )


def test_an_unprobed_model_is_claimed_by_one_caller(probes, engine):
    store, model = probes
    assert store.verdict(model, "image") is None
    assert claim(store, model) is True
    assert claim(store, model) is False  # someone is probing it
    assert claim(store, model, max_age=None) is False  # forced too
    age(engine, model, LEASE + timedelta(seconds=1))  # that prober died
    assert claim(store, model) is True


def test_release_lets_the_next_caller_claim(probes):
    store, model = probes
    assert claim(store, model)
    store.release(model, "image")
    assert claim(store, model)


@pytest.mark.parametrize("outcome,supported", [("ok", True), ("wrong", False), ("refused", False)])
def test_a_conclusive_result_is_the_verdict_until_it_is_old(probes, engine, outcome, supported):
    store, model = probes
    assert claim(store, model)
    store.record(model, "image", outcome, "http_400" if outcome == "refused" else None)
    verdict = store.verdict(model, "image")
    assert verdict.supported is supported and verdict.probed_at.tzinfo is not None
    assert store.verdicts("image")[model] == verdict
    row = store.get(model, "image")
    assert row.outcome == outcome and row.attempted_at == verdict.probed_at
    assert claim(store, model) is False
    assert claim(store, model, max_age=None) is True  # forced
    store.release(model, "image")
    age(engine, model, MONTH + timedelta(seconds=1))
    assert claim(store, model) is True


def test_an_error_keeps_the_last_verdict_and_is_retried_sooner(probes, engine):
    store, model = probes
    claim(store, model)
    store.record(model, "image", "ok")
    first = store.verdict(model, "image")
    claim(store, model, max_age=None)
    store.record(model, "image", "error", "http_503")
    assert store.verdict(model, "image") == first
    row = store.get(model, "image")
    assert (row.outcome, row.error_code) == ("error", "http_503")
    assert claim(store, model) is False
    age(engine, model, DAY + timedelta(seconds=1))
    assert claim(store, model) is True


def test_an_error_alone_is_no_verdict(probes):
    store, model = probes
    claim(store, model)
    store.record(model, "image", "error", "timeout")
    assert store.verdict(model, "image") is None and model not in store.verdicts("image")


def test_capabilities_are_apart(probes):
    store, model = probes
    claim(store, model)
    store.record(model, "image", "ok")
    assert store.verdict(model, "pdf") is None
    assert store.claim(model, "pdf", max_age=MONTH, retry_after=DAY, lease=LEASE)


def test_only_the_fixed_outcomes_are_stored(probes):
    store, model = probes
    claim(store, model)
    with pytest.raises(ValueError, match="outcome"):
        store.record(model, "image", "maybe")
    with pytest.raises(ValueError, match="error code"):
        store.record(model, "image", "error", '{"error": "the body of a response"}')
