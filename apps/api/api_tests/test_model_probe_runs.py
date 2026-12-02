"""Where probes run: the API's background loop and `python -m eap_api.probe_models`; and the HTTP call itself."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from eap_api import app as api_app
from eap_api import probe_models
from eap_api.services import model_probes
from eap_api.services.model_probes import ProbeTransportError, default_http_post
from eap_observability import LOCAL_ONLY_LOG_ATTRIBUTE

from .run_helpers import PG_URL, requires_pg
from .services.test_model_probes import Provider, gateway, sees, store  # noqa: F401 - fixtures and the stub


@pytest.fixture
def loop_runs(monkeypatch):
    """Run the API's loop with no waiting until it has gone round twice; returns what it did."""
    from eap_api.service_deps import model_probes as deps
    from eap_api.service_deps import restore_quiesce

    done = SimpleNamespace(runs=0, ages=[], quiesced=False, fail=False)

    class Service:
        async def run(self):
            done.runs += 1
            if done.fail:
                raise RuntimeError("https://gw.example.test said no")
            return []

    def build(app, max_age_days):
        done.ages.append(max_age_days)
        return Service()

    monkeypatch.setattr(deps, "build_model_probe_service", build)
    monkeypatch.setattr(restore_quiesce, "restore_gate_of", lambda app: SimpleNamespace(quiesced=lambda: done.quiesced))
    monkeypatch.setattr(api_app, "MODEL_PROBE_FIRST_SECONDS", 0.0)
    monkeypatch.setattr(api_app, "MODEL_PROBE_EVERY_SECONDS", 0.0)

    def run(rounds: int = 2) -> SimpleNamespace:
        async def main():
            real_sleep, slept = asyncio.sleep, []

            async def sleep(seconds):
                slept.append(seconds)
                if len(slept) > rounds:
                    raise asyncio.CancelledError
                await real_sleep(0)

            monkeypatch.setattr(api_app.asyncio, "sleep", sleep)
            try:
                await api_app._model_probes(object())
            except asyncio.CancelledError:
                pass
            finally:
                monkeypatch.setattr(api_app.asyncio, "sleep", real_sleep)

        asyncio.run(main())
        return done

    run.state = done
    return run


def test_the_api_probes_in_the_background_with_the_configured_age(loop_runs, monkeypatch):
    monkeypatch.setenv("EAP_MODEL_PROBE_MAX_AGE_DAYS", "7")
    done = loop_runs()
    assert done.runs == 2 and done.ages == [7, 7]


def test_the_default_age_is_thirty_days(loop_runs, monkeypatch):
    monkeypatch.delenv("EAP_MODEL_PROBE_MAX_AGE_DAYS", raising=False)
    assert loop_runs().ages == [30, 30]


def test_off_probes_nothing(loop_runs, monkeypatch):
    monkeypatch.setenv("EAP_MODEL_PROBE_MAX_AGE_DAYS", "off")
    assert loop_runs().runs == 0


def test_nothing_is_probed_while_a_restore_is_quiesced(loop_runs):
    loop_runs.state.quiesced = True
    assert loop_runs().runs == 0


def test_a_failed_round_is_logged_without_its_text_and_tried_again(loop_runs, caplog):
    loop_runs.state.fail = True
    with caplog.at_level(logging.DEBUG):  # an earlier test may leave DEBUG on; ask for it, so both orders are one case
        assert loop_runs().runs == 2
    # log_failure keeps the exception text in a DEBUG record that never leaves the process.
    exported = "\n".join(caplog.handler.format(r) for r in caplog.records if not getattr(r, LOCAL_ONLY_LOG_ATTRIBUTE, False))
    assert "model probes failed" in exported and "gw.example.test" not in exported


@requires_pg
def test_the_command_probes_a_named_model_and_prints_the_outcome(gateway, store, monkeypatch, capsys):  # noqa: F811
    gateway.append("eyes")
    monkeypatch.setenv("EAP_DATABASE_URL", PG_URL)
    monkeypatch.setattr(model_probes, "default_http_post", Provider(sees))
    assert probe_models.main(["--model", "litellm:eyes"]) == 0
    assert capsys.readouterr().out == "litellm:eyes ok\n1 model probed\n"
    assert probe_models.main([]) == 0  # nothing is due
    assert capsys.readouterr().out == "0 models probed\n"
    assert probe_models.main(["--force"]) == 0
    assert "litellm:eyes ok" in capsys.readouterr().out


@requires_pg
def test_the_command_fails_for_an_error_and_for_a_model_it_cannot_probe(gateway, store, monkeypatch, capsys):  # noqa: F811
    gateway.append("down")
    monkeypatch.setenv("EAP_DATABASE_URL", PG_URL)
    monkeypatch.setattr(model_probes, "default_http_post", Provider(lambda m, shown: (503, None)))
    assert probe_models.main([]) == 1
    assert "litellm:down error http_503" in capsys.readouterr().out
    assert probe_models.main(["--model", "test:echo"]) == 2
    assert "cannot be probed" in capsys.readouterr().err


@requires_pg
def test_the_command_says_when_a_named_model_was_not_probed(store, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("EAP_DATABASE_URL", PG_URL)
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "litellm:ghost")
    for name in ("EAP_LITELLM_BASE_URL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert probe_models.main(["--model", "litellm:ghost"]) == 1
    assert "litellm:ghost not probed" in capsys.readouterr().err


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - http.server's name
        sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        body = b"not json" if sent.get("plain") else json.dumps({"got": sent, "auth": self.headers["Authorization"]}).encode()
        self.send_response(418 if sent.get("plain") else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_the_http_call_sends_json_and_reads_status_and_body():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    try:
        status, body = asyncio.run(default_http_post(url, {"Authorization": "Bearer x"}, {"a": 1}, 10.0))
        assert (status, body) == (200, {"got": {"a": 1}, "auth": "Bearer x"})
        assert asyncio.run(default_http_post(url, {}, {"plain": True}, 10.0)) == (418, None)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(10)
    with pytest.raises(ProbeTransportError) as failed:  # nothing listens there now
        asyncio.run(default_http_post(url, {}, {}, 10.0))
    assert failed.value.code == "connection"  # no URL in the error
    assert str(failed.value) == "connection"
