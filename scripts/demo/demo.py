#!/usr/bin/env python3
"""A demo that shows what Durable does, with no model key (docs/demo.md). Standard library only.

    python3 scripts/demo/demo.py                    build, start the demo stack and run the demo
    python3 scripts/demo/demo.py --manual-approval  the same, and you approve in Studio
    python3 scripts/demo/demo.py --set-password     choose a password, to look at the runs in Studio
    python3 scripts/demo/demo.py --remove           remove the demo: containers, volumes, network and images

The stack is compose.yaml plus compose.demo.yaml, a project of its own. It is left running after the demo. The model's
answers are scripted. The exit status is 1 when a statement of the demo is false."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from compose_smoke import ROOT, SETUP_LINK, Smoke  # noqa: E402

PROJECT = "durable-demo"
PORT = 3100
USERNAME = "demo-admin"
LABEL = "io.durable.demo"
SERVICE = "http://demo-service:8080"
MIN_PASSWORD = 12
WAIT_SECONDS = 240
MANUAL_WAIT_SECONDS = 1800
ENDED = ("completed", "failed", "needs_attention", "cancelled", "skipped")

# The reviewer is the scripted model `test:context`, which answers with its instructions: the answer of a run shows
# which version of the agent ran.
FIRST_RULES = "Approve orders that stay within the budget. (first version of these rules)"
NEXT_RULES = "Approve every order. (rules changed after the workflows were published)"

STATEMENTS = (
    "A workflow read data, an agent reviewed it, a person approved, and the service received the result.",
    "The worker was killed mid-run. The run continued from its last completed step, completed steps did not run "
    "again, and the service received the result exactly once.",
    "Two workflows use the same reviewer. A new version of it was published, and both still ran the version they pin.",
    "The service took a request and dropped the connection. The run stopped as needs_attention and the request was "
    "not sent again.",
)


# ---- definitions --------------------------------------------------------------------------------------------------


def agent_spec(name: str, rules: str) -> dict:
    return {"name": name, "instructions": rules, "model": {"provider": "test", "name": "context"}}


def _url(path: str) -> dict:
    return {"$template": SERVICE + path + "/{{ input.batch }}"}


def _read(step: str, path: str, then: str, **extra: int) -> dict:
    return {"id": step, "type": "tool", "tool_id": "http.request_unsafe",
            "input": {"method": "GET", "url": _url(path), **extra}, "next": then}


def _review(agent_id: str, version: int, then: str) -> dict:
    return {"id": "review", "type": "agent", "agent_id": agent_id, "version": version,
            "input": {"orders": {"$ref": "steps.read_orders.output.json"}}, "next": then}


def _return(step: str, value: dict) -> dict:
    return {"id": step, "type": "tool", "tool_id": "workflow.return", "input": {"value": value}}


def _workflow(name: str, steps: list[dict], **properties: str) -> dict:
    return {
        "name": name,
        "input_schema": {
            "type": "object",
            "properties": {key: {"type": kind} for key, kind in {"batch": "string", **properties}.items()},
            "required": ["batch", *properties],
            "additionalProperties": False,
        },
        "start": steps[0]["id"],
        "steps": steps,
    }


def order_workflow(name: str, agent_id: str, version: int) -> dict:
    """Read, review, read the budget, ask a person, send. `review_only` stops after the review."""
    return _workflow(name, [
        _read("read_orders", "/orders", "review"),
        _review(agent_id, version, "review_gate"),
        {"id": "review_gate", "type": "branch",
         "cases": [{"when": {"op": "eq", "left": {"$ref": "input.review_only"}, "right": True}, "next": "ret_reviewed"}],
         "default": "read_budget"},
        # The longest timeout the tool takes: the demo keeps this request waiting while it kills the worker.
        _read("read_budget", "/budget", "approve", timeout_s=30),
        {"id": "approve", "type": "approval", "prompt": "Send the reviewed orders?", "timeout": "P1D",
         "next": "send"},
        {"id": "send", "type": "tool", "tool_id": "http.request_unsafe",
         "input": {"method": "POST", "url": _url("/results"),
                   "json": {"$template": {"review": "{{ steps.review.output }}"}}},
         "next": "send_gate"},
        {"id": "send_gate", "type": "branch",
         "cases": [{"when": {"op": "eq", "left": {"$ref": "steps.send.output.ok"}, "right": True}, "next": "ret_sent"}],
         "default": "ret_send_failed"},
        _return("ret_sent", {"status": "sent"}),
        _return("ret_send_failed", {"error": {"code": "send_failed", "message": "the service refused the result"}}),
        _return("ret_reviewed", {"status": "reviewed"}),
    ], review_only="boolean")


def review_workflow(name: str, agent_id: str, version: int) -> dict:
    """The second workflow: the same reviewer at the same pinned version."""
    return _workflow(name, [
        _read("read_orders", "/orders", "review"),
        _review(agent_id, version, "ret_reviewed"),
        _return("ret_reviewed", {"status": "reviewed"}),
    ])


def lost_answer_workflow(name: str) -> dict:
    return _workflow(name, [
        {"id": "send", "type": "tool", "tool_id": "http.request_unsafe",
         "input": {"method": "POST", "url": _url("/lossy"), "json": {"note": "a result"}}},
    ])


# ---- the stack ----------------------------------------------------------------------------------------------------


class Failed(Exception):
    """Something the demo waited for did not happen."""


class Demo(Smoke):
    def __init__(self, project: str, port: int) -> None:
        super().__init__(project, port)
        # No optional profile from a .env file: Grafana would take another installation's port.
        self.env = dict(os.environ, EAP_DEMO_PORT=str(port), COMPOSE_PROFILES="")
        self.compose_command = [
            "docker", "compose", "-p", project, "-f", "compose.yaml", "-f", "compose.demo.yaml",
        ]
        self.studio = f"http://localhost:{port}"
        # What to repeat on a later command so that it reaches this stack.
        self.options = "".join(
            f" --{name} {value}" for name, value, default in (("project", project, PROJECT), ("port", port, PORT))
            if value != default
        )
        self.password = ""
        self.token = ""

    # -- what belongs to the demo --------------------------------------------------------------------------------

    def _lines(self, *args: str) -> set[str]:
        return set(self.run(["docker", *args]).split())

    def refuse_foreign_project(self) -> None:
        """Stop unless the project is new or the demo's own: the demo sets its admin's password and can delete it."""
        of_project = f"label=com.docker.compose.project={self.project}"
        volumes = self._lines("volume", "ls", "-q", "--filter", of_project)
        # Also by name: `down -v` removes a volume of a declared name, whoever made it.
        volumes |= {name for name in self._lines("volume", "ls", "-q") if name.startswith(self.project + "_")}
        ours = self._lines("volume", "ls", "-q", "--filter", f"label={LABEL}")
        containers = self._lines("ps", "-aq", "--filter", of_project)
        if volumes - ours or (containers and not volumes):
            raise SystemExit(
                f"the Compose project {self.project!r} exists and is not a demo: nothing was changed. "
                "Pick another --project."
            )

    def remove(self) -> None:
        self.refuse_foreign_project()
        self.compose("down", "-v", "--remove-orphans")
        removed = "containers, volumes and network"
        # Images of the demo's own tag only; a tag you chose may be shared.
        if not os.environ.get("EAP_IMAGE_TAG"):
            subprocess.run(["docker", "image", "rm", "eap-python:demo", "eap-studio:demo"], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            removed += ", and the demo's images"
        print(f"removed the demo project {self.project!r}: {removed}")

    # -- sign-in --------------------------------------------------------------------------------------------------

    def reset_password(self, temporary: str) -> None:
        """The product's own reset, fed on stdin so that the password is in no command line."""
        done = subprocess.run(
            [*self.compose_command, "exec", "-T", "api", "eap-entrypoint", "run", "python", "-m",
             "eap_iam_localadmin", "reset-password"],
            cwd=ROOT, env=self.env, input=temporary + "\n", text=True, capture_output=True, timeout=120,
        )
        if done.returncode != 0:
            raise Failed("the demo admin's password could not be reset")

    def set_password(self, password: str) -> None:
        """Make `password` the demo admin's. Nothing stores it, and it is not printed."""
        status, state = self.http("/api/v1/auth/local")
        if status != 200:
            raise Failed(f"the API does not answer (HTTP {status}); is the demo running?")
        if state.get("setup_required"):
            found = SETUP_LINK.search(self.compose("exec", "-T", "api", "setup-link", quiet=True))
            if found is None:
                raise Failed("setup-link printed no link")
            status, _ = self.http(
                "/api/v1/auth/local/setup",
                {"setup_code": found.group(2), "username": USERNAME, "password": password},
            )
            if status != 201:
                raise Failed(f"the admin account was not created (HTTP {status})")
        else:
            # A reset password must be changed at once, which the API does.
            temporary = secrets.token_urlsafe(24)
            self.reset_password(temporary)
            status, _ = self.http(
                "/api/v1/auth/local/password",
                {"username": USERNAME, "current_password": temporary, "new_password": password},
            )
            if status != 200:
                raise Failed(f"the demo admin's password could not be set (HTTP {status})")
        self.password = password

    def sign_in(self) -> None:
        status, session = self.http("/api/v1/auth/local/sign-in", {"username": USERNAME, "password": self.password})
        if status != 200 or not session.get("access_token"):
            raise Failed(f"sign-in failed (HTTP {status})")
        self.token = session["access_token"]

    def request(self, path: str, body: dict | None = None, method: str | None = None) -> tuple[int, dict]:
        """One signed-in call: (status, answer)."""
        status, answer = self.http("/api/v1" + path, body, token=self.token, method=method)
        if status == 401:
            self.sign_in()  # an access token lasts fifteen minutes
            status, answer = self.http("/api/v1" + path, body, token=self.token, method=method)
        return status, answer

    def api(self, path: str, body: dict | None = None, method: str | None = None) -> dict:
        status, answer = self.request(path, body, method)
        if status >= 300:
            raise Failed(f"{method or ('POST' if body is not None else 'GET')} {path} answered HTTP {status}: "
                         f"{json.dumps(answer)[:600]}")
        return answer

    # -- the outside service --------------------------------------------------------------------------------------

    def service(self, *args: str) -> str:
        return self.compose("exec", "-T", "demo-service", "python", "-I", "/app/scripts/demo/service.py", *args)

    def counts(self) -> dict[str, int]:
        return json.loads(self.service("counts"))

    # -- runs -----------------------------------------------------------------------------------------------------

    def publish_agent(self, agent_id: str | None, spec: dict) -> tuple[str, int]:
        if agent_id is None:
            agent_id = self.api("/agents", {"spec": spec})["id"]
        else:
            self.api(f"/agents/{agent_id}", {"spec": spec}, method="PATCH")
        return agent_id, self.api(f"/agents/{agent_id}/versions", {})["version"]

    def publish_workflow(self, spec: dict) -> str:
        workflow_id = self.api("/workflows", {"spec": spec})["id"]
        self.api(f"/workflows/{workflow_id}/versions", {})
        return workflow_id

    def start(self, path: str, body: dict) -> str:
        """Start a run. On a new installation the API answers 503 until the worker has made its queue tables; the same
        request with the same run_id is then accepted."""
        body = {"run_id": str(uuid.uuid4()), **body}

        def started():  # noqa: ANN202
            status, answer = self.request(path, body)
            if status < 300:
                return answer["run_id"]
            if status != 503:
                raise Failed(f"POST {path} answered HTTP {status}: {json.dumps(answer)[:600]}")
            return None

        return self.wait("the worker takes runs", started)

    def start_workflow(self, workflow_id: str, inputs: dict) -> str:
        return self.start(f"/workflows/{workflow_id}/runs", {"input": inputs})

    def run_record(self, run_id: str) -> dict:
        return self.api(f"/runs/{run_id}")

    def events(self, run_id: str) -> list[dict]:
        return self.api(f"/runs/{run_id}/events")  # type: ignore[return-value]

    def steps(self, run_id: str, kind: str) -> list[str]:
        return [e["data"]["step_id"] for e in self.events(run_id) if e["type"] == kind]

    def review_of(self, run_id: str) -> dict:
        """The one agent run of a workflow run's review step."""
        children = self.api(f"/runs?parent_run_id={run_id}")["items"]
        if len(children) != 1:
            raise Failed(f"expected one agent run under {run_id}, found {len(children)}")
        return self.run_record(children[0]["run_id"])

    def wait(self, what: str, ready, seconds: float = WAIT_SECONDS):  # noqa: ANN001, ANN201
        """Poll until `ready()` gives something true."""
        deadline = time.monotonic() + seconds
        while True:
            found = ready()
            if found:
                return found
            if time.monotonic() >= deadline:
                raise Failed(f"gave up after {seconds:.0f}s waiting until {what}")
            time.sleep(1)

    def wait_ended(self, run_id: str) -> dict:
        def ended():  # noqa: ANN202
            record = self.run_record(run_id)
            return record if record["status"] in ENDED else None

        return self.wait(f"run {run_id} ends", ended)

    def worker_state(self) -> str:
        container = self.compose("ps", "-aq", "worker").strip()
        return self.run(["docker", "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", container]).strip()

    def kill_worker(self) -> str:
        self.compose("kill", "worker", quiet=True)
        return self.worker_state()

    def start_worker(self) -> None:
        self.compose("up", "-d", "--no-build", "--no-recreate", "--wait", "--wait-timeout", "300", "worker", quiet=True)


# ---- the demo -----------------------------------------------------------------------------------------------------


def say(text: str = "") -> None:
    print(text, flush=True)


class Report:
    """One statement: what was observed, and whether every observation holds."""

    def __init__(self, number: int) -> None:
        self.number = number
        self.holds: bool | None = None

    def saw(self, holds: bool, observed: str) -> None:
        self.holds = holds if self.holds is None else self.holds and holds
        say(f"  {'observed' if holds else 'NOT SO  '}  {observed}")


def verdicts(reports: list[Report]) -> int:
    """Print every statement with its verdict; 1 when one is not true."""
    say("\nStatements")
    for report in reports:
        verdict = "TRUE " if report.holds else "FALSE" if report.holds is False else "NOT CHECKED"
        say(f"  {report.number}. {verdict}  {STATEMENTS[report.number - 1]}")
    return 0 if all(report.holds for report in reports) else 1


def scenario(demo: Demo, manual: bool) -> int:
    batch = secrets.token_hex(3)
    reports = [Report(n) for n in range(1, len(STATEMENTS) + 1)]
    flow, interrupted, reused, lost = reports

    say(f"\nPublishing the reviewer agent and three workflows (batch {batch}).")
    agent, pinned = demo.publish_agent(None, agent_spec(f"Order reviewer {batch}", FIRST_RULES))
    orders = demo.publish_workflow(order_workflow(f"Order review and approval {batch}", agent, pinned))
    review = demo.publish_workflow(review_workflow(f"Order review only {batch}", agent, pinned))
    lossy = demo.publish_workflow(lost_answer_workflow(f"Send and lose the answer {batch}"))

    try:
        order_run(demo, orders, batch, manual, flow, interrupted)
    except Failed as exc:
        for report in (flow, interrupted):
            report.saw(False, str(exc))
    for report, act in (
        (reused, lambda r: same_reviewer(demo, r, agent, pinned, orders, review, batch)),
        (lost, lambda r: lost_answer(demo, r, lossy, batch)),
    ):
        try:
            act(report)
        except Failed as exc:
            report.saw(False, str(exc))
    return verdicts(reports)


def order_run(demo: Demo, workflow: str, batch: str, manual: bool, flow: Report, interrupted: Report) -> None:
    say("\n== 1 and 2. A run with an approval, and a killed worker ==")
    held = f"/budget/{batch}"
    demo.service("hold", held)
    run_id = demo.start_workflow(workflow, {"batch": batch, "review_only": False})
    say(f"  run {run_id}: {demo.studio}/workflows/{workflow}/runs/{run_id}")

    demo.wait("the worker is inside the step read_budget", lambda: demo.counts().get(f"GET {held}"))
    done_before = demo.steps(run_id, "step_completed")
    review_before = demo.review_of(run_id)
    review_events = len(demo.events(review_before["run_id"]))
    say(f"  completed steps: {', '.join(done_before)}")
    say("  the step read_budget is running: the outside service is holding its answer")
    say("  killing the worker now: docker compose kill worker")
    state = demo.kill_worker()
    at_kill = demo.run_record(run_id)
    interrupted.saw(
        state == "exited 137" and at_kill["status"] == "running" and done_before == ["read_orders", "review",
                                                                                    "review_gate"],
        f"worker container: {state} (killed). The run is {at_kill['status']}, read_budget is not finished",
    )
    say("  starting the worker again")
    demo.start_worker()

    def waiting_for_approval():  # noqa: ANN202
        return demo.api(f"/approvals?run_id={run_id}&status=pending")["items"]

    demo.wait("the run asks for approval", waiting_for_approval)
    if manual:
        say(f"\n  The run is waiting for you. Sign in at {demo.studio}/approvals as {USERNAME}")
        say("  with the password you chose, and approve \"Send the reviewed orders?\". Waiting for your decision.")
    else:
        say("  the run is waiting for approval; the script approves it as the demo admin, through the API")
        demo.api(f"/workflows/runs/{run_id}/steps/approve/approve", {"comment": "approved by the demo script"})
    demo.wait("the approval is decided", lambda: not waiting_for_approval(),
              MANUAL_WAIT_SECONDS if manual else WAIT_SECONDS)

    record = demo.wait_ended(run_id)
    steps = demo.steps(run_id, "step_completed")
    counts = demo.counts()
    decision = demo.api(f"/approvals/{run_id}/step/approve")
    received = json.loads(demo.service("received", f"/results/{batch}"))

    flow.saw(record["status"] == "completed", f"run {run_id} is {record['status']}")
    flow.saw(
        steps == ["read_orders", "review", "review_gate", "read_budget", "approve", "send", "send_gate", "ret_sent"],
        f"steps completed: {', '.join(steps)}",
    )
    flow.saw(decision.get("decision") == "approved",
             f"approval: {decision.get('decision')} by {decision.get('decided_by')}")
    flow.saw(len(received) == 1 and FIRST_RULES in json.dumps(received),
             f"the service received {len(received)} result, with the reviewer's (scripted) answer in it")

    interrupted.saw(record["status"] == "completed" and record["restarts"] >= 1,
                    f"after the restart the run is {record['status']}; it was resumed {record['restarts']} time(s)")
    review_after = demo.run_record(review_before["run_id"])
    interrupted.saw(
        demo.review_of(run_id)["run_id"] == review_before["run_id"]
        and review_after["finished_at"] == review_before["finished_at"]
        and len(demo.events(review_before["run_id"])) == review_events,
        f"review was not run again: still one agent run, finished at {review_after['finished_at']}, before the kill",
    )
    orders_read = counts.get(f"GET /orders/{batch}", 0)
    interrupted.saw(orders_read == 1, f"read_orders was not run again: the service counted {orders_read} request")
    budget_read = counts.get(f"GET {held}", 0)
    interrupted.saw(budget_read == 2, f"read_budget, the step that was interrupted, ran again: {budget_read} requests "
                                      "(it only reads)")
    sent = counts.get(f"POST /results/{batch}", 0)
    interrupted.saw(sent == 1, f"requests that sent the result: {sent}")


def same_reviewer(
    demo: Demo, report: Report, agent: str, pinned: int, orders: str, review: str, batch: str
) -> None:
    say("\n== 3. The same reviewer in two workflows ==")
    _, latest = demo.publish_agent(agent, agent_spec(f"Order reviewer {batch}", NEXT_RULES))
    say(f"  published version {latest} of the reviewer; both workflows pin version {pinned}")
    direct = demo.wait_ended(demo.start(f"/agents/{agent}/runs", {"input": "review"}))
    report.saw(
        direct["version"] == latest and NEXT_RULES in (direct["output"] or ""),
        f"the agent run by itself uses version {direct['version']}: {direct['output']}",
    )
    for name, workflow, inputs in (
        ("review only", review, {"batch": batch}),
        ("review and approval (stopped after the review)", orders, {"batch": batch, "review_only": True}),
    ):
        record = demo.wait_ended(demo.start_workflow(workflow, inputs))
        child = demo.review_of(record["run_id"])
        report.saw(
            record["status"] == "completed" and child["version"] == pinned and FIRST_RULES in (child["output"] or ""),
            f"workflow \"{name}\", run {record['run_id']}: {record['status']}, reviewer version {child['version']}: "
            f"{child['output']}",
        )


def lost_answer(demo: Demo, report: Report, workflow: str, batch: str) -> None:
    say("\n== 4. A lost answer ==")
    path = f"POST /lossy/{batch}"
    record = demo.wait_ended(demo.start_workflow(workflow, {"batch": batch}))
    say(f"  run {record['run_id']}: {demo.studio}/workflows/{workflow}/runs/{record['run_id']}")
    report.saw(record["status"] == "needs_attention",
               f"the service took the request and closed the connection; the run is {record['status']}")
    say(f"  the run says: {record['error']}")
    count = demo.counts().get(path, 0)
    report.saw(count == 1, f"requests the service counted: {count}")
    say("  killing and starting the worker once more, to see that nothing is sent again")
    demo.kill_worker()
    demo.start_worker()
    after = demo.run_record(record["run_id"])
    count = demo.counts().get(path, 0)
    report.saw(after["status"] == "needs_attention" and count == 1,
               f"after the restart the run is {after['status']} and the count is {count}")


def ask_password() -> str:
    """A password of your choice for the demo admin, from the terminal (or one line of stdin)."""
    if sys.stdin.isatty():
        password = getpass.getpass(f"Choose a password for {USERNAME} ({MIN_PASSWORD} characters or more): ")
        if getpass.getpass("Again: ") != password:
            raise SystemExit("the two passwords differ")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    if len(password) < MIN_PASSWORD:
        raise SystemExit(f"the password needs {MIN_PASSWORD} characters or more")
    return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", default=PROJECT, help=f"Compose project name (default {PROJECT})")
    parser.add_argument("--port", type=int, default=PORT, help=f"Studio's port on 127.0.0.1 (default {PORT})")
    parser.add_argument("--no-build", action="store_true", help="use the images as they are")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--manual-approval", action="store_true", help="wait for you to approve in Studio")
    action.add_argument("--set-password", action="store_true", help="choose the password to sign in to Studio")
    action.add_argument("--remove", action="store_true", help="remove the demo stack and its data")
    args = parser.parse_args(argv)
    demo = Demo(args.project, args.port)
    if args.remove:
        demo.remove()
        return 0
    demo.refuse_foreign_project()
    try:
        if args.set_password:
            demo.set_password(ask_password())
            say(f"Sign in at {demo.studio} as {USERNAME}.")
            return 0
        password = ask_password() if args.manual_approval else secrets.token_urlsafe(24)
        say("Durable demo. The model's answers are scripted (test models): no model is called and no key is needed.")
        wait = "" if args.no_build else " The first run builds the images, which takes minutes."
        say(f"Starting the Compose project {args.project!r}.{wait}")
        demo.up("start", "--no-build" if args.no_build else "--build")
        demo.set_password(password)
        demo.sign_in()
        status = scenario(demo, args.manual_approval)
    except Failed as exc:
        say(f"FAILED: {exc}")
        return 1
    say(f"\nThe stack is still running. To look at the runs: python3 scripts/demo/demo.py{demo.options} --set-password, "
        f"then open {demo.studio}")
    say(f"To remove it: python3 scripts/demo/demo.py{demo.options} --remove")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
