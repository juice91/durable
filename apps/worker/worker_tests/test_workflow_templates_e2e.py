"""Every built-in workflow template, end to end (the shipping rules of docs/workflows/templates.md): used on a clean
tenant through the API, its agents and workflow publish as they are, its eval suite passes with scripted models, and a
real run does exactly what it says. A mock transport answers every request; nothing leaves the process. All secret values
are fake."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx2
import pytest

from eap_api.services.workflow_templates import default_templates_directory
from eap_schemas.workflow_templates import load_templates
from eap_worker import http_tool
from worker_tests import test_architect_e2e as architect_e2e
from worker_tests.conftest import wait_terminal

API = "/api/v1"
schema = architect_e2e.schema
architect_world = architect_e2e.world
TEMPLATES = {t.id: t for t in load_templates(default_templates_directory())}
FAKE = "FAKE-template-token-not-real"


class Wire:
    """The outside world of the templates."""

    def __init__(self) -> None:
        self.sent: list[httpx2.Request] = []
        self.page = "The service window is Sunday."
        self.healthy = True

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(request)
        host, method = request.url.host, request.method
        if method == "POST" and host in ("hooks.example.com", "crm.example.com"):
            return httpx2.Response(200, json={"ok": True})
        if host == "news.example.com":
            feed = ("<?xml version='1.0'?><rss version='2.0'><channel><title>n</title><item><title>Release one</title>"
                    "<link>https://news.example.com/a/1</link><description>It shipped.</description></item></channel></rss>")
            return httpx2.Response(200, text=feed, headers={"content-type": "application/rss+xml"})
        if host == "status.example.com":
            html = f"<html><head><title>Notices</title></head><body><article><p>{self.page}</p></article></body></html>"
            return httpx2.Response(200, text=html, headers={"content-type": "text/html"})
        if host == "api.example.com":
            return httpx2.Response(200 if self.healthy else 503, json={"healthy": self.healthy})
        if host == "metrics.example.com":
            return httpx2.Response(200, json={"metrics": [{"name": "signups", "value": 40, "change": -5},
                                                          {"name": "visits", "value": 900, "change": 12}]})
        return httpx2.Response(404, json={})

    def posts(self) -> list[httpx2.Request]:
        return [r for r in self.sent if r.method == "POST"]


@pytest.fixture(autouse=True)
def _env(mcp_env, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:echo,test:structured")
    return mcp_env


@pytest.fixture
def wire(monkeypatch, worker) -> Wire:
    found = Wire()
    monkeypatch.setattr(
        http_tool, "new_client", lambda policy, timeout_s: httpx2.AsyncClient(transport=httpx2.MockTransport(found)))
    return found


class Used:
    """One template used and published in a clean tenant."""

    def __init__(self, world, template_id: str) -> None:
        self.world, self.template = world, TEMPLATES[template_id]
        for secret in self.template.needs.secrets:
            stored = world.api.put(f"{API}/secrets/{secret.name}", json={"value": FAKE}, headers=world.h)
            assert stored.status_code in (200, 201, 204), stored.text
        made = world.post(f"/workflow-templates/{template_id}/use", {"model": "test:structured"}, 201)
        self.workflow_id, self.suite_id = made["workflow_id"], made["eval_suite_id"]
        for agent in made["agents"]:
            world.post(f"/agents/{agent['agent_id']}/versions", {}, 201)
        published = world.api.post(f"{API}/workflows/{self.workflow_id}/versions", headers=world.h)
        assert published.status_code == 201, published.text
        codes = {w["code"] for w in published.json().get("warnings", [])}
        assert codes <= {"unpinned_agent_output_ref", "cost_cap_unpriced_model"}, published.json()["warnings"]

    def evaluate(self) -> None:
        run_id = str(uuid.uuid4())
        self.world.post(f"/workflows/{self.workflow_id}/evals/runs",
                        {"run_id": run_id, "suite_id": self.suite_id, "max_concurrency": 1}, (200, 201, 202))
        self.finish(run_id, "completed")
        got = self.world.get(f"/workflows/{self.workflow_id}/evals/runs/{run_id}")
        results = self.world.get(f"/workflows/{self.workflow_id}/evals/runs/{run_id}/results")
        totals = got["aggregates"]
        assert (totals["cases"], totals["passed"]) == (len(self.template.eval.cases), len(self.template.eval.cases)), (
            totals, results)

    def finish(self, run_id: str, *statuses: str) -> dict[str, Any]:
        run = wait_terminal(self.world.worker.run_store, self.world.tenant, uuid.UUID(run_id), timeout=90)
        assert run["status"] in statuses, (run["status"], run["error"])
        return run

    def start(self, **overrides: Any) -> str:
        run_id = str(uuid.uuid4())
        value = {**self.template.sample_input, **overrides}
        self.world.post(f"/workflows/{self.workflow_id}/runs", {"input": value, "run_id": run_id}, 202)
        return run_id

    def run(self, *statuses: str, **overrides: Any) -> dict[str, Any]:
        run = self.finish(self.start(**overrides), *(statuses or ("completed",)))
        output = run["output"]
        return json.loads(output) if isinstance(output, str) else output

    def approve(self, run_id: str, step_id: str = "review") -> None:
        architect_e2e_wait(self.world, run_id, step_id)
        self.world.post(f"/workflows/runs/{run_id}/steps/{step_id}/approve")


def architect_e2e_wait(world, run_id: str, step_id: str) -> None:
    from worker_tests.test_architect_format_e2e import _wait_for_step

    _wait_for_step(world, run_id, step_id)


@pytest.fixture
def use(architect_world, wire):
    made: list[str] = []

    def one(template_id: str) -> Used:
        made.append(template_id)
        return Used(architect_world, template_id)

    yield one
    from eap_db.testing import delete_tenant_rows

    with architect_world.worker.engine.begin() as conn:
        delete_tenant_rows(conn, architect_world.tenant, "tenant_secrets", "eval_cases", "eval_suites")


@pytest.mark.parametrize("template_id", sorted(TEMPLATES))
def test_it_publishes_on_a_clean_tenant_and_passes_its_eval_suite_without_acting(use, wire, template_id):
    used = use(template_id)
    used.evaluate()
    assert wire.posts() == [], "an eval run never acts"


def test_the_feed_digest_posts_once_and_only_after_approval(use, wire):
    used = use("feed-digest")
    run_id = used.start(dry=False)
    architect_e2e_wait(used.world, run_id, "review")
    assert wire.posts() == []
    used.approve(run_id)
    used.finish(run_id, "completed")
    (post,) = wire.posts()
    assert str(post.url) == "https://hooks.example.com/digest" and post.headers["authorization"] == f"Bearer {FAKE}"
    assert json.loads(post.content)["text"]


def test_the_page_monitor_records_then_notifies_only_on_a_change(use, wire):
    used = use("page-change-monitor")
    assert used.run(dry=False)["status"] == "baseline"
    assert used.run("skipped", dry=False)["status"] == "unchanged"
    wire.page = "The service window moved to Monday."
    assert used.run(dry=False)["status"] == "changed"
    (post,) = wire.posts()
    assert str(post.url) == "https://hooks.example.com/page-changes"
    assert used.run("skipped", dry=False)["status"] == "unchanged" and len(wire.posts()) == 1


def test_the_health_check_alerts_once_per_outage(use, wire):
    used = use("api-health-check")
    assert used.run(dry=False) == {"status": "healthy"}
    wire.healthy = False
    assert used.run(dry=False) == {"status": "alerted"}
    assert used.run("skipped", dry=False) == {"status": "still_down"}
    assert used.run("skipped", dry=False) == {"status": "still_down"} and len(wire.posts()) == 1
    wire.healthy = True
    assert used.run(dry=False) == {"status": "healthy"}
    wire.healthy = False
    assert used.run(dry=False) == {"status": "alerted"} and len(wire.posts()) == 2


def test_an_enquiry_reaches_the_crm_only_after_approval(use, wire):
    used = use("inbound-lead-enrichment")
    run_id = used.start(dry=False)
    architect_e2e_wait(used.world, run_id, "review")
    assert wire.posts() == []
    used.approve(run_id)
    used.finish(run_id, "completed")
    (post,) = wire.posts()
    body = json.loads(post.content)
    assert str(post.url) == "https://crm.example.com/api/leads" and body["email"] == "alex@example.com"
    assert body["enrichment"]["intent"] in ("high", "medium", "low")


def test_the_report_templates_return_their_result(use, wire):
    report = use("metrics-report").run()
    assert report["status"] == "reported" and report["fell"] == ["signups"] and report["report"]
    batch = use("batch-summarise").run()
    assert batch["status"] == "done" and len(batch["summaries"]) == 2
    draft = use("draft-judge-revise").run()
    assert (draft["status"], draft["stopped"], draft["rounds"]) == ("done", "condition", 1) and draft["draft"]
    assert wire.posts() == []
