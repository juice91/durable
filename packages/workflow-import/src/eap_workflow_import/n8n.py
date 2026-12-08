"""n8n workflow JSON to Architect-format drafts."""

from __future__ import annotations

import json
import re
from typing import Any

from eap_workflow_import.build import MAX_PER_ITEM, Context, Unit, body_secret, reference, workflow
from eap_workflow_import.clean import SECRET_PATTERN, sensitive_name
from eap_workflow_import.errors import ImportRejected
from eap_workflow_import.expressions import Part, Unsupported, check_path, clean_url, join, json_template
from eap_workflow_import.findings import label
from eap_workflow_import.model import StepSource
from eap_workflow_import.parse import MAX_LINKS, MAX_NODES

_PATH = r"""((?:\.[A-Za-z_]\w*|\[\s*(?:'[^'\]]*'|"[^"\]]*"|\d+)\s*\])*)"""
_NAME = r"""(?:'((?:[^'\\])*)'|"((?:[^"\\])*)")"""
_OWN = re.compile(r"^\s*(?:\$json|\$input\.(?:item|first\(\))\.json)" + _PATH + r"\s*$")
_OTHER = re.compile(
    r"^\s*(?:(?:\$item\(\s*['\"]?0['\"]?\s*\)\.)?\$node\[\s*" + _NAME + r"\s*\]\.json|"
    r"\$\(\s*" + _NAME + r"\s*\)\.(?:item|first\(\))\.json)" + _PATH + r"\s*$"
)
MAX_EXPRESSION = 1000
MAX_PLACEHOLDERS = 100
MAX_PROSE = 20_000  # what instructions are cut to before their expressions are removed
_LITERAL = re.compile(r"^\s*(true|false|null|-?\d+(?:\.\d+)?)\s*$")
_RUNTIME = re.compile(r"\$(now|today|env|execution|workflow|vars|runIndex|itemIndex|prevNode|binary|secrets)\b")
_STEPS = re.compile(r"\.([A-Za-z_]\w*)|\[\s*(?:'([^'\]]*)'|\"([^\"\]]*)\"|(\d+))\s*\]")
_CRON = re.compile(r"^[0-9*/,\- ]{9,100}$")
_FIELD = re.compile(r"^[A-Za-z_]\w{0,63}$")

MODEL_NODES = {
    "agent", "chainLlm", "chainSummarization", "chainRetrievalQa", "informationExtractor", "textClassifier",
    "sentimentAnalysis", "openAi",
}
OPEN_ITEMS = {
    "code": "code_node", "function": "code_node", "functionItem": "code_node", "pythonCode": "code_node",
    "executeCommand": "host_access", "ssh": "host_access", "readWriteFile": "host_access",
    "localFileTrigger": "host_access", "readBinaryFile": "host_access", "readBinaryFiles": "host_access",
    "writeBinaryFile": "host_access", "convertToFile": "binary_files", "extractFromFile": "binary_files",
    "spreadsheetFile": "binary_files", "moveBinaryData": "binary_files", "compression": "binary_files",
    "editImage": "binary_files", "readPDF": "binary_files", "quickChart": "binary_files",
    "crypto": "data_transform_missing", "markdown": "data_transform_missing", "xml": "data_transform_missing",
    "summarize": "data_transform_missing", "removeDuplicates": "data_transform_missing",
    "compareDatasets": "data_transform_missing", "renameKeys": "data_transform_missing",
    "dateTime": "data_transform_missing", "respondToWebhook": "webhook_response", "form": "interactive_form",
    "executionData": "unmapped_node", "n8n": "unmapped_node",
}
TRIGGER_OPEN = {"formTrigger": "interactive_form", "chatTrigger": "chat_trigger", "manualChatTrigger": "chat_trigger",
                "errorTrigger": "error_trigger", "mcpTrigger": "chat_trigger"}
PASS_TRIGGERS = {"manualTrigger", "start", "executeWorkflowTrigger", "scheduleTrigger", "cron", "interval", "webhook"}
OAUTH_FIRST = re.compile(r"^(gmail|google|youTube|microsoft|linkedIn|twitter|reddit|zoom|spotify|dropbox|salesforce)", re.I)
PROTOCOLS = {"postgres", "mySql", "mongoDb", "redis", "snowflake", "microsoftSql", "questDb", "timescaleDb", "crateDb",
             "emailSend", "emailReadImap", "ftp", "mqtt", "amqp", "rabbitmq", "kafka", "ldap", "sftp", "telegram"}
OPERATORS = {
    "equals": "eq", "equal": "eq", "is": "eq", "notEquals": "!eq", "notEqual": "!eq", "isNot": "!eq",
    "contains": "contains", "notContains": "!contains", "gt": "gt", "larger": "gt", "after": "gt", "lt": "lt",
    "smaller": "lt", "before": "lt", "gte": "!lt", "largerEqual": "!lt", "lte": "!gt", "smallerEqual": "!gt",
    "exists": "exists", "notExists": "!exists", "true": "true", "false": "false",
}
STEMS = {"httpRequest": "request", "rssFeedRead": "request", "wait": "wait", "splitInBatches": "each",
         "splitOut": "each", "set": "ret_value", "stopAndError": "ret_error", "filter": "query", "sort": "query",
         "limit": "query", "aggregate": "query", "itemLists": "query", "if": "check", "switch": "route"}


def get(value: Any, *keys: str) -> Any:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def rows(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def short(node_type: str) -> str:
    return node_type.rsplit(".", 1)[-1]


def is_trigger(name: str) -> bool:
    return name.endswith("Trigger") or name in ("webhook", "cron", "interval", "start")


class _Flow:
    """One file's nodes and connections, and the translation of one trigger's graph."""

    def __init__(self, context: Context, nodes: dict[str, dict[str, Any]], connections: Any) -> None:
        self.context, self.clean, self.nodes = context, context.clean, nodes
        self.main: dict[str, list[list[str]]] = {name: [] for name in nodes}
        self.subs: dict[str, list[tuple[str, str]]] = {name: [] for name in nodes}
        sub_sources: set[str] = set()
        links_seen = 0
        for source, kinds in (connections.items() if isinstance(connections, dict) else ()):
            if source not in nodes or not isinstance(kinds, dict):
                continue
            for kind, outputs in kinds.items():
                for index, links in enumerate(outputs[:32] if isinstance(outputs, list) else ()):
                    links_seen += len(links) if isinstance(links, list) else 0
                    if links_seen > MAX_LINKS:
                        raise ImportRejected("too_many_nodes")
                    for link in rows(links):
                        target = link.get("node")
                        if not isinstance(target, str) or target not in nodes:
                            continue
                        if kind == "main":
                            while len(self.main[source]) <= index:
                                self.main[source].append([])
                            self.main[source][index].append(target)
                        elif isinstance(kind, str):
                            self.subs[target].append((kind, source))
                            sub_sources.add(source)
        self.sub_nodes = {n for n in sub_sources if not any(self.main[n])}
        self.fed = {target for outputs in self.main.values() for output in outputs for target in output}

    def type_of(self, name: str) -> str:
        return str(self.nodes[name].get("type", ""))

    def params(self, name: str) -> dict[str, Any]:
        found = self.nodes[name].get("parameters")
        return found if isinstance(found, dict) else {}

    # ------------------------------------------------------------------ one workflow
    def translate(self, entry: str) -> tuple[dict[str, Unit], dict[str, Any]]:
        self.units: dict[str, Unit] = {}
        self.outputs: dict[str, Any] = {}  # node -> (path) -> value, for what reads it
        self.inside: dict[str, set[str]] = {}  # loop node -> its body's nodes
        self.inputs: dict[str, Any] = {}
        reached: list[str] = []
        todo = [entry]
        while todo:
            name = todo.pop(0)
            if name in self.units or name in self.sub_nodes:
                continue
            self.units[name] = Unit(name, self.clean.node_type(self.type_of(name)),
                                    outputs=[list(o) for o in self.main[name]])
            reached.append(name)
            todo.extend(self.units[name].successors())
        for name in reached:
            self._shape_loop(name)
        order = self._topological(entry)
        # "the node before": the first one of this flow that feeds a node and comes before it (never a back edge)
        self.parents: dict[str, str] = {}
        place = {name: number for number, name in enumerate(order)}
        for source in order:
            for target in self.units[source].successors():
                if place.get(target, -1) > place[source]:
                    self.parents.setdefault(target, source)
        for name in order:
            self._translate_node(name, self.units[name])
        return self.units, self.inputs

    def _below(self, start: list[str], stop: str) -> set[str]:
        seen: set[str] = set()
        todo = list(start)
        while todo:
            name = todo.pop()
            if name != stop and name in self.units and name not in seen:
                seen.add(name)
                todo.extend(self.units[name].successors())
        return seen

    def _shape_loop(self, name: str) -> None:
        """A batch loop, or a split followed by actions: the unit gets a body, and its outputs are what follows."""
        unit = self.units[name]
        kind = short(self.type_of(name))
        if self.nodes[name].get("disabled"):
            return
        if kind == "splitInBatches":
            done = unit.outputs[0] if unit.outputs else []
            unit.body = unit.outputs[1] if len(unit.outputs) > 1 else []
            unit.outputs = [[t for t in done if t != name]]
            self.inside[name] = self._below(unit.body, name) - self._below(unit.outputs[0], name)
            for inner in self.inside[name]:
                self.units[inner].outputs = [[t for t in o if t != name] for o in self.units[inner].outputs]
        elif kind == "splitOut" or (kind == "itemLists" and self.params(name).get("operation") in (None, "splitOutItems")):
            body: list[str] = []
            current = unit.successors()
            while len(current) == 1 and current[0] in self.units and current[0] not in body:
                step = current[0]
                if short(self.type_of(step)) in ("aggregate", "merge", "if", "switch", "splitInBatches", "splitOut"):
                    break
                body.append(step)
                current = self.units[step].successors()
            actions = ("httpRequest", "rssFeedRead", *MODEL_NODES)
            if not any(short(self.type_of(n)) in actions for n in body):
                return
            self.inside[name] = set(body)
            unit.body = body[:1]
            unit.outputs = [list(current)]
            self.units[body[-1]].outputs = []

    def _topological(self, entry: str) -> list[str]:
        seen: set[str] = set()
        order: list[str] = []
        stack: list[tuple[str, bool]] = [(entry, False)]
        while stack:
            name, done = stack.pop()
            if done:
                order.append(name)
                continue
            if name in seen or name not in self.units:
                continue
            seen.add(name)
            stack.append((name, True))
            unit = self.units[name]
            # what follows a loop is visited first, so its body comes before it in the reversed order
            stack.extend((child, False) for child in reversed([*unit.body, *unit.successors()]))
        return order[::-1]

    # ------------------------------------------------------------------ references
    def parent(self, name: str) -> str | None:
        for loop, body in self.inside.items():
            if name in self.units[loop].body:
                return loop
        return self.parents.get(name)

    def data(self, node: str | None, path: list[str], reader: str) -> Any:
        """What `reader` gets when it reads `path` of `node`'s output."""
        check_path(path)
        if node is None or node not in self.units:
            raise Unsupported("unreadable_reference")
        if node in self.inside:
            step = self.units[node].step
            if step is None:
                raise Unsupported("unreadable_reference")
            base = f"loop.{step['id']}.item" if reader in self.inside[node] else f"steps.{step['id']}.output"
            return reference(".".join([base, *path]))
        found = self.outputs.get(node)
        if found is None:
            raise Unsupported("unreadable_reference")
        return found(path, reader)

    def _from_input(self, path: list[str], _reader: str) -> Any:
        if path[:1] in (["body"], ["query"]):
            path = path[1:]
        if path:
            self.inputs.setdefault(path[0], {})
        return reference(".".join(["input", *path]))

    def _from_step(self, base: str, drop: str | None = None):
        def read(path: list[str], _reader: str) -> Any:
            return reference(".".join([base, *(path[1:] if drop and path[:1] == [drop] else path)]))
        return read

    # ------------------------------------------------------------------ expressions
    def split(self, text: str, node: str) -> list[Part]:
        """An expression string (`=...{{ }}...`) as literal text and translated values."""
        parts: list[Part] = []
        position = 0
        while True:
            start = text.find("{{", position)
            end = text.find("}}", start + 2) if start >= 0 else -1
            if start < 0 or end < 0:
                parts.append((False, text[position:]))
                return [p for p in parts if p[0] or p[1]]
            if len(parts) > 2 * MAX_PLACEHOLDERS:
                raise Unsupported("js_expression")
            parts.append((False, text[position:start]))
            parts.append((True, self.expression(text[start + 2:end], node)))
            position = end + 2

    def expression(self, body: str, node: str) -> Any:
        if len(body) > MAX_EXPRESSION:
            raise Unsupported("js_expression")
        if match := _LITERAL.match(body):
            return json.loads(match.group(1))
        if match := _OWN.match(body):
            return self.data(self.parent(node), _path(match.group(1)), node)
        if match := _OTHER.match(body):
            names = [g for g in match.groups()[:4] if g is not None]
            return self.data(names[0] if names else None, _path(match.group(5)), node)
        raise Unsupported("runtime_variable" if _RUNTIME.search(body) else "js_expression")

    def value(self, raw: Any, node: str) -> Any:
        if isinstance(raw, str) and raw.startswith("="):
            return join(self.clean, self.split(raw[1:], node))
        return self.clean.value(raw, mark=True)

    def prose(self, raw: Any, node: str) -> str:
        """Instructions: expressions cannot reach an agent's instructions, so they are dropped and reported."""
        if not isinstance(raw, str):
            return ""
        if raw.startswith("=") and "{{" in raw:
            self.context.note("expression_dropped")
            raw = re.sub(r"\{\{.*?\}\}", "[input]", raw[1:MAX_PROSE], flags=re.S)
        return self.clean.text(raw.removeprefix("="))

    # ------------------------------------------------------------------ one node
    def _translate_node(self, name: str, unit: Unit) -> None:
        context = self.context
        node_type, kind = unit.source_type, short(self.type_of(name))
        parent = self.parent(name)

        def passed(path: list[str], reader: str) -> Any:
            return self.data(parent, path, reader)

        self.outputs[name] = passed
        if self.nodes[name].get("disabled") or kind in ("noOp", "stickyNote"):
            context.sources.append(_source(node_type, None))
            return
        stem = STEMS.get(kind, "agent" if kind in MODEL_NODES else "step")
        step_id = context.new_id(stem, "_gate" if kind in ("if", "switch") else "")
        context.here = (step_id, node_type)
        context.at_node(label(name), node_type)
        seen = context.addresses.count()
        context.addresses.scan(self.params(name))
        try:
            self._dispatch(name, kind, unit, step_id)
        except Unsupported as refused:
            unit.kind, unit.step = "step", context.todo(node_type, refused.code)
            unit.body = []
            self.inside.pop(name, None)
            self.outputs[name] = self._from_step(f"steps.{unit.step['id']}.output")
        context.here = (None, None)
        context.located(unit.step["id"] if unit.step else None, seen)
        context.parameters_of(unit.step["id"] if unit.step else None, self.params(name))
        context.sources.append(_source(node_type, unit.step["id"] if unit.step else None))

    def _step(self, name: str, unit: Unit, step: dict[str, Any], output: str, drop: str | None = None) -> None:
        unit.kind, unit.step = "step", step
        if step["kind"] == "todo":
            output = "output"
        self.outputs[name] = self._from_step(f"steps.{step['id']}.{output}", drop)

    def _dispatch(self, name: str, kind: str, unit: Unit, step_id: str) -> None:
        context, params = self.context, self.params(name)
        full = self.type_of(name)
        langchain = full.startswith("@n8n/n8n-nodes-langchain.")
        community = not full.startswith(("n8n-nodes-base.", "@n8n/"))
        if community:
            raise Unsupported("unmapped_node")
        if name not in self.fed and (is_trigger(kind) or kind in TRIGGER_OPEN):
            return self._trigger(name, kind, unit, step_id)
        if langchain and kind.startswith("vectorStore"):
            if str(params.get("mode", "")).startswith("insert"):
                raise Unsupported("vector_store_write")
            context.connect("knowledge_base", self.clean.identifier(kind), step_id)
            raise Unsupported("retrieval_as_a_step")
        if kind in MODEL_NODES:
            return self._model(name, kind, unit, step_id)
        if langchain and kind in ("mcpClient", "mcpClientTool"):
            return self._mcp(name, unit, step_id)
        if langchain:
            raise Unsupported("unmapped_node")
        if kind == "httpRequest":
            return self._http(name, unit, step_id)
        if kind == "rssFeedRead":
            url = self.value(params.get("url"), name)
            step = context.tool(step_id, "http.request", {
                "method": "GET", "url": url, "max_response_bytes": 1048576, "parse_feed": {"max_items": 20}},
                unit.source_type)
            return self._step(name, unit, step, "output.text")
        if kind in ("if", "switch"):
            return self._branch(name, kind, unit, step_id)
        if kind in ("filter", "sort", "limit", "aggregate") or (kind == "itemLists" and name not in self.inside):
            return self._list(name, kind, unit, step_id)
        if kind in ("splitInBatches", "splitOut", "itemLists"):
            if kind != "splitInBatches" and name not in self.inside:
                return self._list(name, "splitOut", unit, step_id)
            return self._loop(name, kind, unit, step_id)
        if kind == "set":
            return self._set(name, unit, step_id)
        if kind == "merge":
            if params.get("mode", "append") not in ("append", "chooseBranch", "passThrough"):
                raise Unsupported("merge_by_key_or_position")
            return None
        if kind == "wait":
            return self._wait(name, unit, step_id)
        if kind == "executeWorkflow":
            context.warn("child_workflow_must_be_imported", step_id, unit.source_type)
            raise Unsupported("unmapped_node")
        if kind == "stopAndError":
            message = self.clean.literal(
                str(params.get("errorMessage") or "Stopped by the imported workflow").lstrip("="), 500, mark=True)
            step = context.tool(step_id, "workflow.return", {"value": {"error": {
                "code": "imported_stop", "message": message}}}, unit.source_type)
            return self._step(name, unit, step, "output")
        if kind in ("html", "htmlExtract"):
            template = params.get("operation") in ("generateHtmlTemplate", "convertToHtmlTable")
            raise Unsupported("data_transform_missing" if template else "css_selector_extraction")
        if kind in OPEN_ITEMS:
            raise Unsupported(OPEN_ITEMS[kind])
        return self._service(name, kind, unit, step_id)

    def _trigger(self, name: str, kind: str, unit: Unit, step_id: str) -> None:
        context, params = self.context, self.params(name)
        self.outputs[name] = self._from_input
        if kind in ("scheduleTrigger", "cron", "interval"):
            crons = [r.get("expression") for r in rows(get(params, "rule", "interval"))]
            crons += [r.get("cronExpression") for r in rows(get(params, "triggerTimes", "item"))]
            found = [c.strip() for c in crons if isinstance(c, str) and _CRON.fullmatch(c.strip())]
            for cron in found:
                context.suggest(f"Schedule: add a schedule with the cron {cron}")
            if not found:
                context.suggest("Schedule: the file runs on a timer; add a schedule with the times you need")
        elif kind == "webhook":
            context.warn("unsigned_webhook", None, unit.source_type)  # an inbound trigger takes signed calls only
            context.suggest("Webhook: create an inbound webhook trigger for this workflow; the file's address is not kept")
        elif kind not in PASS_TRIGGERS:
            code = TRIGGER_OPEN.get(kind, "app_event_trigger")
            if kind == "rssFeedReadTrigger":
                code = "app_event_trigger"
                context.suggest("Schedule: read the feed on a schedule and skip what earlier runs handled")
            unit.kind, unit.step = "step", context.todo(unit.source_type, code, step_id)

    def _service(self, name: str, kind: str, unit: Unit, step_id: str) -> None:
        service = re.sub(r"(Tool|Trigger)$", "", kind)
        credentials = self.nodes[name].get("credentials")
        types = " ".join(credentials) if isinstance(credentials, dict) else ""  # the credential TYPES only
        if "oauth" in types.lower() or (not types and OAUTH_FIRST.match(service)):
            self.context.connect("connected_account", self.clean.identifier(service), step_id)
        elif service in PROTOCOLS:
            self.context.connect("mcp_server", self.clean.identifier(service), step_id)
        else:
            unit.kind, unit.step = "step", self.context.todo(unit.source_type, "service_adapter", step_id)
            self.outputs[name] = self._from_step(f"steps.{step_id}.output")
            return None
        unit.kind, unit.step = "step", self.context.todo(unit.source_type, "mcp_tool_as_a_step", step_id)
        self.outputs[name] = self._from_step(f"steps.{step_id}.output")
        return None

    # ------------------------------------------------------------------ MCP
    def _mcp(self, name: str, unit: Unit, step_id: str) -> None:
        """An MCP client node in the flow itself: a step when it writes out the one tool it calls."""
        context, params, node_type = self.context, self.params(name), unit.source_type
        url = params.get("endpointUrl") or params.get("sseEndpoint")
        service = self.clean.identifier(self.clean.host(url) if isinstance(url, str) else None, "mcp")
        chosen = params.get("tool")
        if isinstance(chosen, dict):
            chosen = chosen.get("value")
        tool = context.tool_name(chosen or params.get("toolName"))
        if tool is None:
            context.connect("mcp_server", service, step_id)
            return self._step(name, unit, context.todo(node_type, "mcp_tool_as_a_step", step_id), "output")
        if params.get("inputMode") == "json":
            raw = params.get("jsonInput")
            text = raw.removeprefix("=") if isinstance(raw, str) and raw.strip() else "{}"
            split = (lambda t: self.split(t, name)) if str(raw).startswith("=") else (lambda t: [(False, t)])
            arguments = json_template(self.clean, text, split, body_secret(context, step_id, service))
            if not isinstance(arguments, dict):
                raise Unsupported("js_expression")
        else:
            values = get(params, "parameters", "value")
            listed = [{"name": k, "value": v} for k, v in values.items()] if isinstance(values, dict) else []
            arguments = self._pairs(listed, name, step_id, f"mcp {service}")
        extra: dict[str, Any] = {}
        if self.nodes[name].get("continueOnFail") or str(self.nodes[name].get("onError", "")).startswith("continue"):
            extra["on_error"] = "continue"
        if self.nodes[name].get("retryOnFail"):
            context.warn("retry_dropped", step_id, node_type)
        self._step(name, unit, context.mcp_tool(step_id, tool, arguments, node_type, service, **extra), "output")

    # ------------------------------------------------------------------ http
    def _pairs(self, raw: Any, node: str, step_id: str, hint: str) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for row in rows(raw)[:50]:
            key = row.get("name")
            if not isinstance(key, str) or not key:
                continue
            key = self.clean.key(key)
            value = row.get("value", "")
            literal = isinstance(value, str) and not value.startswith("=")
            if literal and value and (sensitive_name(key) or SECRET_PATTERN.search(value)):
                self.context.warn("literal_secret", step_id, self.units[node].source_type)
                scheme = value.split(" ")[0] if value.split(" ")[0] in ("Bearer", "Basic", "Token") and " " in value else ""
                secret = self.context.secret(
                    step_id, hint, value.split(" ", 1)[1].strip() if scheme else value, f"{hint.split()[0]} {key}")
                found[key] = f"{scheme} {secret}" if scheme else secret
            else:
                found[key] = self.value(value, node)
        return found

    def _http(self, name: str, unit: Unit, step_id: str) -> None:
        context, params, node_type = self.context, self.params(name), unit.source_type
        options = params.get("options") if isinstance(params.get("options"), dict) else {}
        method = str(params.get("method") or params.get("requestMethod") or "GET").upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise Unsupported("unmapped_node")
        content = f"{params.get('contentType', '')} {params.get('bodyContentType', '')}"
        response = str(get(options, "response", "response", "responseFormat") or params.get("responseFormat") or "")
        if params.get("sendBinaryData") or "multipart" in content or "binary" in content.lower() or response == "file":
            raise Unsupported("http_binary_or_multipart")
        authentication = str(params.get("authentication") or "")
        auth_type = str(params.get("genericAuthType") or "")
        credential = str(params.get("nodeCredentialType") or "")
        if "oauth" in (credential + auth_type).lower():
            context.connect("connected_account", self.clean.identifier(credential or auth_type), step_id)
            raise Unsupported("mcp_tool_as_a_step")
        if auth_type in ("httpDigestAuth", "httpCustomAuth", "httpSslAuth"):
            raise Unsupported("http_credential_type")

        raw = params.get("url")
        if not isinstance(raw, str) or not raw.strip():
            raise Unsupported("unmapped_node")
        query: dict[str, Any] = {}
        if raw.startswith("="):
            parts = [(v, p) if v else (v, clean_url(self.clean, p)) for v, p in self.split(raw[1:], name)]
            url = join(self.clean, parts)
            host = self.clean.host(str(parts[0][1])) if parts and not parts[0][0] else "unknown-host"
        else:
            url, secret_names, kept = self.clean.url(raw.strip())
            host = self.clean.host(url)
            query.update(kept)
            for key, value in secret_names.items():
                query[key] = context.secret(step_id, f"query {host}", value, f"query {key}")
        if str(raw).lstrip("=").startswith("http://"):
            context.warn("http_not_https", step_id, node_type)

        headers = {}
        for group in (get(params, "headerParameters", "parameters"), get(params, "headerParametersUi", "parameter")):
            headers.update(self._pairs(group, name, step_id, f"header {host}"))
        for group in (get(params, "queryParameters", "parameters"), get(params, "queryParametersUi", "parameter")):
            query.update(self._pairs(group, name, step_id, f"query {host}"))
        if authentication in ("genericCredentialType", "predefinedCredentialType") or auth_type:
            kind = self.clean.identifier(auth_type or credential, "credential")
            hint = f"{kind} {host}"
            if auth_type == "httpQueryAuth":
                query["api_key"] = context.secret(step_id, hint)
                context.warn("secret_name_assumed", step_id, node_type)
            else:
                scheme = {"httpBearerAuth": "Bearer ", "httpBasicAuth": "Basic "}.get(auth_type, "")
                headers["Authorization"] = scheme + context.secret(step_id, hint)
                if authentication == "predefinedCredentialType":
                    context.warn("credential_needs_checking", step_id, node_type)
        arguments: dict[str, Any] = {"method": method, "url": url}
        if query:
            arguments["query"] = query
        if headers:
            arguments["headers"] = headers
        arguments.update(self._body(name, params, step_id, host))
        extra: dict[str, Any] = {}
        if self.nodes[name].get("continueOnFail") or str(self.nodes[name].get("onError", "")).startswith("continue"):
            extra["on_error"] = "continue"
        if self.nodes[name].get("retryOnFail"):
            context.warn("retry_dropped", step_id, node_type)
        if options.get("pagination"):
            context.warn("pagination_dropped", step_id, node_type)
        self._step(name, unit, context.tool(step_id, "http.request", arguments, node_type, **extra), "output.json")

    def _body(self, name: str, params: dict[str, Any], step_id: str, host: str) -> dict[str, Any]:
        if params.get("sendBody") is False:
            return {}
        raw_json = params.get("jsonBody") or params.get("bodyParametersJson")
        if isinstance(raw_json, str) and raw_json.strip() and params.get("specifyBody", "json") == "json":
            text = raw_json.removeprefix("=")
            split = (lambda t: self.split(t, name)) if raw_json.startswith("=") else (lambda t: [(False, t)])
            return {"json": json_template(self.clean, text, split, body_secret(self.context, step_id, host))}
        body: dict[str, Any] = {}
        for group in (get(params, "bodyParameters", "parameters"), get(params, "bodyParametersUi", "parameter")):
            body.update(self._pairs(group, name, step_id, f"body {host}"))
        if body:
            return {"json": body}
        if isinstance(params.get("body"), str) and params["body"]:
            return {"body": self.value(params["body"], name)}
        return {}

    # ------------------------------------------------------------------ conditions and lists
    def _conditions(self, block: Any) -> tuple[list[tuple[Any, str, Any]], str]:
        """`([(left, operator, right)], "all" | "any")` of either parameter generation."""
        found: list[tuple[Any, str, Any]] = []
        combine = "all"
        if isinstance(block, dict) and isinstance(block.get("conditions"), list):
            combine = "any" if block.get("combinator") == "or" else "all"
            for row in rows(block["conditions"]):
                operation = get(row, "operator", "operation")
                found.append((row.get("leftValue"), str(operation), row.get("rightValue")))
        elif isinstance(block, dict):
            for group in block.values():
                for row in rows(group):
                    found.append((row.get("value1"), str(row.get("operation", "equal")), row.get("value2")))
        if not found or len(found) > 8:
            raise Unsupported("condition_operator")
        return found, combine

    def _condition(self, block: Any, node: str, combine_override: str | None = None) -> dict[str, Any]:
        found, combine = self._conditions(block)
        combine = combine_override or combine
        built = []
        for left, operation, right in found:
            operator = OPERATORS.get(operation)
            if operator is None:
                raise Unsupported("condition_operator")
            negate = operator.startswith("!")
            operator = operator.removeprefix("!")
            a, b = self.value(left, node), self.value(right, node)
            if any(isinstance(v, dict) and "$template" in v or self.context.addresses.partial(v) for v in (a, b)):
                raise Unsupported("condition_operator")
            if operator == "exists":
                if not (isinstance(a, dict) and "$ref" in a):
                    raise Unsupported("condition_operator")
                condition: dict[str, Any] = {"op": "exists", "left": a}
            elif operator in ("true", "false"):
                condition = {"op": "eq", "left": a, "right": operator == "true"}
            else:
                condition = {"op": operator, "left": a, "right": b}
            built.append({"not": condition} if negate else condition)
        return built[0] if len(built) == 1 else {combine: built}

    def _branch(self, name: str, kind: str, unit: Unit, step_id: str) -> None:
        params = self.params(name)
        any_of = "any" if params.get("combineOperation") == "any" else None
        if kind == "if":
            unit.cases = [(self._condition(params.get("conditions"), name, any_of), 0)]
            unit.default = 1
        else:
            if params.get("mode") == "expression":
                raise Unsupported("js_expression")
            rules = rows(get(params, "rules", "values"))
            if rules:
                unit.cases = [(self._condition(r.get("conditions"), name), i) for i, r in enumerate(rules[:32])]
            else:
                old = rows(get(params, "rules", "rules"))
                unit.cases = [
                    (self._condition({"x": [{**r, "value1": params.get("value1")}]}, name), r["output"] if type(r.get("output")) is int and r["output"] >= 0 else i)
                    for i, r in enumerate(old[:32])
                ]
            if not unit.cases:
                raise Unsupported("condition_operator")
            extra = get(params, "options", "fallbackOutput") == "extra"
            unit.default = len(unit.cases) if extra else None
        unit.kind, unit.step = "branch", {"kind": "branch", "id": step_id}

    def _list(self, name: str, kind: str, unit: Unit, step_id: str) -> None:
        params = self.params(name)
        if kind == "itemLists":
            kind = {"sort": "sort", "limit": "limit", "aggregateItems": "aggregate",
                    "concatenateItems": "aggregate"}.get(str(params.get("operation")), "splitOut")

        def field(value: Any) -> str:
            if not isinstance(value, str) or not _FIELD.fullmatch(value):
                raise Unsupported("data_transform_missing")
            return value

        if kind == "filter":
            found, combine = self._conditions(params.get("conditions"))
            terms = [_jmes_term(left, operation, right) for left, operation, right in found]
            expression = "[?" + (" || " if combine == "any" else " && ").join(terms) + "]"
        elif kind == "sort":
            sorts = rows(get(params, "sortFieldsUi", "sortField"))
            if len(sorts) != 1:
                raise Unsupported("data_transform_missing")
            expression = f"sort_by(@, &{field(sorts[0].get('fieldName'))})"
            if str(sorts[0].get("order", "")).lower().startswith("desc"):
                expression = f"reverse({expression})"
        elif kind == "limit":
            count = params.get("maxItems", 1)
            if not isinstance(count, int) or not 0 < count < 10**6:
                raise Unsupported("data_transform_missing")
            expression = f"[-{count}:]" if params.get("keep") == "lastItems" else f"[:{count}]"
        elif kind == "aggregate":
            wanted = [field(r.get("fieldToAggregate"))
                      for r in rows(get(params, "fieldsToAggregate", "fieldToAggregate"))]
            expression = "{" + ", ".join(f"{f}: [].{f}" for f in wanted) + "}" if wanted else "{data: @}"
        else:
            expression = f"{field(params.get('fieldToSplitOut'))}[]"
        data = self.data(self.parent(name), [], name)
        step = self.context.tool(step_id, "json.query", {"data": data, "expression": expression[:500]}, unit.source_type)
        self._step(name, unit, step, "output.result")

    def _loop(self, name: str, kind: str, unit: Unit, step_id: str) -> None:
        params = self.params(name)
        path: list[str] = []
        if kind != "splitInBatches":
            raw = params.get("fieldToSplitOut")
            if not isinstance(raw, str):
                raise Unsupported("data_transform_missing")
            path = check_path(raw.split("."))
        items = self.data(self.parent(name), path, name)
        if not (isinstance(items, dict) and "$ref" in items):
            raise Unsupported("unreadable_reference")
        if not unit.body:
            raise Unsupported("unmapped_node")
        unit.kind = "loop"
        unit.step = {"kind": "foreach", "id": step_id, "items": items, "max_items": MAX_PER_ITEM}
        self.context.warn("per_item_bound", step_id, unit.source_type, str(MAX_PER_ITEM))

    def _set(self, name: str, unit: Unit, step_id: str) -> None:
        params = self.params(name)
        assigned = rows(get(params, "assignments", "assignments"))
        for group in (params.get("values") or {}).values() if isinstance(params.get("values"), dict) else ():
            assigned += rows(group)
        if not assigned and isinstance(params.get("jsonOutput"), str):
            raw = params["jsonOutput"]
            split = (lambda t: self.split(t, name)) if raw.startswith("=") else (lambda t: [(False, t)])
            document = json_template(self.clean, raw.removeprefix("="), split)
            if not isinstance(document, dict):
                raise Unsupported("data_transform_missing")
            values = document
        else:
            values = {self.clean.key(r["name"]): self.value(r.get("value"), name)
                      for r in assigned[:50] if isinstance(r.get("name"), str)}
        parent = self.parent(name)

        def read(path: list[str], reader: str) -> Any:
            if not path:
                raise Unsupported("unreadable_reference")
            if path[0] not in values:
                return self.data(parent, path, reader)  # a field the node passes through
            found = values[path[0]]
            if len(path) == 1:
                return found
            if isinstance(found, dict) and "$ref" in found:
                return reference(".".join([found["$ref"], *path[1:]]))
            raise Unsupported("unreadable_reference")

        if unit.successors():
            self.outputs[name] = read
            return
        step = self.context.tool(step_id, "workflow.return", {"value": values}, unit.source_type)
        self._step(name, unit, step, "output")

    def _wait(self, name: str, unit: Unit, step_id: str) -> None:
        params, context = self.params(name), self.context
        resume = params.get("resume", "timeInterval")
        if resume == "webhook":
            raise Unsupported("wait_for_callback")
        if resume == "form":
            fields = [self.clean.key(r.get("fieldLabel") or "answer") for r in rows(get(params, "formFields", "values"))]
            schema = {"type": "object", "properties": {f: {"type": "string"} for f in fields or ["answer"]}}
            context.warn("wait_timeout_assumed", step_id, unit.source_type, "P1D")
            unit.kind = "step"
            unit.step = {"kind": "input", "id": step_id, "prompt": "Answer to continue", "timeout": "P1D",
                         "resume_schema": schema}
            self.outputs[name] = self._from_step(f"steps.{step_id}.output.data")
            return
        unit.kind = "step"
        if resume == "specificTime":
            when = params.get("dateTime")
            if not isinstance(when, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+(Z|[+-]\d\d:\d\d)", when):
                raise Unsupported("js_expression")
            unit.step = {"kind": "sleep", "id": step_id, "until": when}
            return
        scale = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}.get(str(params.get("unit", "hours")))
        amount = params.get("amount", 1)
        number = isinstance(amount, (int, float)) and not isinstance(amount, bool)
        if scale is None or not number or not 0 < amount * scale <= 30 * 86400:
            raise Unsupported("js_expression")
        unit.step = {"kind": "sleep", "id": step_id, "duration": max(1, int(amount * scale))}

    # ------------------------------------------------------------------ models
    def _model(self, name: str, kind: str, unit: Unit, step_id: str) -> None:
        context, params, node_type = self.context, self.params(name), unit.source_type
        if kind == "openAi" and params.get("resource") in ("image", "audio", "video", "file", "assistant"):
            raise Unsupported("media_generation")
        tools: list[str] = []
        memory = False
        schema = None
        for link, source in self.subs[name][:50]:
            source_kind, source_type = short(self.type_of(source)), self.clean.node_type(self.type_of(source))
            context.addresses.scan(self.params(source))
            if link == "ai_languageModel":
                self._model_name(self.params(source), step_id, node_type)
            elif link == "ai_memory":
                memory = True
            elif link == "ai_outputParser":
                schema = _parser_schema(self.clean, self.params(source))
                if schema is None:
                    context.warn("output_schema_dropped", step_id, source_type)
            elif link == "ai_tool":
                if source_kind == "toolHttpRequest":
                    tools.append("http.request")
                elif source_kind.startswith("vectorStore") or source_kind == "toolVectorStore":
                    context.connect("knowledge_base", self.clean.identifier(source_kind), step_id)
                elif source_kind == "toolWorkflow":
                    context.warn("child_workflow_must_be_imported", step_id, source_type)
                elif source_kind in ("toolCode", "toolCalculator", "toolThink", "agentTool"):
                    context.warn("tool_dropped", step_id, source_type)
                else:
                    context.connect("mcp_server", self.clean.identifier(source_kind), step_id)
            elif link in ("ai_retriever", "ai_vectorStore"):
                context.connect("knowledge_base", self.clean.identifier(source_kind), step_id)
        if kind == "openAi":
            self._model_name({"model": params.get("modelId") or params.get("model")}, step_id, node_type)

        messages = rows(get(params, "messages", "messageValues")) + rows(get(params, "messages", "values"))
        system = [get(params, "options", "systemMessage"), get(params, "options", "systemPromptTemplate")]
        user: list[Any] = []
        for message in messages:
            role = str(message.get("role", message.get("type", "")))
            text = message.get("content", message.get("message"))
            (user if role in ("user", "", "HumanMessagePromptTemplate") and "content" in message else system).append(text)
        instructions = "\n\n".join(filter(None, (self.prose(s, name) for s in system)))
        if kind == "textClassifier":
            names = [self.clean.literal(str(r.get("category")), 100) for r in rows(get(params, "categories", "categories"))]
            names = list(dict.fromkeys(n for n in names if n))
            if not names:
                raise Unsupported("unmapped_node")
            schema = _object({"category": {"type": "string", "enum": names}})
            instructions = instructions or "Choose the category of the input."
        elif kind == "informationExtractor":
            attributes = rows(get(params, "attributes", "attributes"))
            properties = {
                self.clean.key(a.get("name")): {"type": a["type"] if a.get("type") in ("number", "boolean") else "string"}
                for a in attributes[:50] if isinstance(a.get("name"), str)
            }
            if properties:
                schema = _object(properties, required=[])
            instructions = instructions or "Extract the listed fields from the input."
        elif kind == "sentimentAnalysis":
            schema = _object({"sentiment": {"type": "string", "enum": ["positive", "neutral", "negative"]}})
            instructions = instructions or "Judge the sentiment of the input."
        elif kind == "chainSummarization":
            instructions = instructions or "Summarise the input."

        raw = params.get("text") or params.get("inputText") or params.get("prompt") or (user[0] if user else None)
        if params.get("promptType", "define") == "auto":
            raw = None
        if raw is None:
            parent = self.parent(name)
            prompt = self.data(parent, [], name) if parent else reference("input")
        else:
            prompt = self.value(raw, name)
        agent = context.agent(instructions, tools=tools, schema=schema, memory=memory, node_type=node_type,
                              step_id=step_id)
        unit.kind, unit.step = "step", {"kind": "agent", "id": step_id, "agent": agent, "input": {"prompt": prompt}}
        self.outputs[name] = self._from_step(f"steps.{step_id}.output", "output")

    def _model_name(self, params: dict[str, Any], step_id: str, node_type: str) -> None:
        model = params.get("model") or params.get("modelName")
        if isinstance(model, dict):
            model = model.get("value")
        self.context.warn("model_replaced", step_id, node_type, self.clean.identifier(model) if model else None)


def _object(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else required, "additionalProperties": False}


def _parser_schema(clean: Any, params: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("inputSchema", "jsonSchema", "jsonSchemaExample"):
        raw = params.get(key)
        if not isinstance(raw, str) or len(raw) > 16_000:
            continue
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if key != "jsonSchemaExample" and isinstance(document, dict) and document.get("type") == "object":
            return clean.value(document)
        if isinstance(document, dict) and document:
            kinds = {bool: "boolean", int: "number", float: "number", str: "string"}
            return _object({clean.key(k): {"type": kinds.get(type(v), "string")} for k, v in list(document.items())[:50]})
    return None


def _jmes_term(left: Any, operation: str, right: Any) -> str:
    match = re.fullmatch(r"=\s*\{\{\s*\$json\.([A-Za-z_]\w{0,63})\s*\}\}\s*", left if isinstance(left, str) else "")
    operator = OPERATORS.get(operation)
    if match is None or operator is None or (isinstance(right, str) and right.startswith("=")):
        raise Unsupported("condition_operator")
    if isinstance(right, str):
        if len(right) > 100 or any(c in right for c in "'\\`{}") or SECRET_PATTERN.search(right) or "@" in right:
            raise Unsupported("condition_operator")
        literal = f"'{right}'"
    elif isinstance(right, (int, float, bool)) or right is None:
        literal = f"`{json.dumps(right)}`"
    else:
        raise Unsupported("condition_operator")
    name = match.group(1)
    symbols = {"eq": "==", "!eq": "!=", "gt": ">", "lt": "<", "!lt": ">=", "!gt": "<="}
    if operator in symbols:
        return f"{name} {symbols[operator]} {literal}"
    if operator in ("contains", "!contains"):
        term = f"contains({name}, {literal})"
        return term if operator == "contains" else f"!{term}"
    if operator in ("true", "false"):
        return f"{name} == `{operator}`"
    raise Unsupported("condition_operator")


def _path(text: str) -> list[str]:
    return [next(g for g in match.groups() if g is not None) for match in _STEPS.finditer(text)]


def _source(node_type: str, step_id: str | None) -> StepSource:
    return StepSource(source_node_type=node_type, step_id=step_id)


def convert_n8n(context: Context, document: dict[str, Any]) -> list[Any]:
    """The file's workflows, one per trigger."""
    listed = document.get("nodes")
    if not isinstance(listed, list):
        raise ImportRejected("not_a_workflow")
    if len(listed) > MAX_NODES:
        raise ImportRejected("too_many_nodes")
    nodes: dict[str, dict[str, Any]] = {}
    for node in rows(listed):
        name, node_type = node.get("name"), node.get("type")
        if isinstance(name, str) and isinstance(node_type, str):
            nodes.setdefault(name, node)
    if all(short(n["type"]) == "stickyNote" for n in nodes.values()):
        raise ImportRejected("empty_workflow")
    flow = _Flow(context, nodes, document.get("connections"))
    roots = [
        n for n in nodes
        if n not in flow.fed and n not in flow.sub_nodes and short(flow.type_of(n)) != "stickyNote"
    ]
    triggers = [n for n in roots if is_trigger(short(flow.type_of(n))) or short(flow.type_of(n)) in TRIGGER_OPEN]
    entries = triggers or roots or list(nodes)[:1]
    if triggers and set(roots) - set(triggers):
        context.warn("unconnected_node")
    title = context.clean.text(document.get("name"), 70).strip() or "Imported workflow"
    found = []
    for entry in entries[:10]:
        units, inputs = flow.translate(entry)
        steps = context.emit(units, [entry])
        name = title if not found else f"{title} ({len(found) + 1})"
        if made := workflow(context, name, steps, inputs):
            found.append(made)
    if len(entries) > 10 or len(found) > 1:
        context.warn("several_triggers", detail=str(len(entries)))
    if not found:
        raise ImportRejected("empty_workflow")
    return found

