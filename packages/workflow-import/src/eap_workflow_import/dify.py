"""Dify app DSL (YAML) to Architect-format drafts."""

from __future__ import annotations

import base64
import re
from typing import Any

from eap_workflow_import.build import MAX_NESTING, MAX_PER_ITEM, Context, Unit, body_secret, reference, workflow
from eap_workflow_import.clean import SECRET_PATTERN, sensitive_name
from eap_workflow_import.errors import ImportRejected
from eap_workflow_import.expressions import Part, Unsupported, check_path, clean_url, join, json_template
from eap_workflow_import.findings import label
from eap_workflow_import.model import StepSource
from eap_workflow_import.parse import MAX_LINKS, MAX_NODES

REFERENCE = re.compile(r"\{\{#([^#{}]{1,200})#\}\}")
_JINJA = re.compile(r"\{\{\s*([A-Za-z_]\w{0,63})\s*\}\}")
_CRON = re.compile(r"^[0-9*/,\- ]{9,100}$")
CHAT_MODES = ("advanced-chat", "chatflow")
KNOWLEDGE = "[knowledge]"
MAX_FOLDED = 200  # parts of one folded template: templates that place each other multiply
CONTAINERS = ("iteration", "loop")
OPEN_ITEMS = {
    "code": "code_node", "assigner": "mutable_variables", "variable-assigner": "branch_value_merge",
    "variable-aggregator": "branch_value_merge", "document-extractor": "binary_files",
    "list-operator": "data_transform_missing",
}
OPERATORS = {
    "contains": "contains", "not contains": "!contains", "is": "eq", "=": "eq", "is not": "!eq", "≠": "!eq",
    ">": "gt", "<": "lt", "≥": "!lt", "≤": "!gt", "not empty": "exists", "empty": "!exists",
}


def rows(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class _Graph:
    """One file's nodes and edges, and the translation of one entry's graph."""

    def __init__(self, context: Context, nodes: dict[str, dict[str, Any]], edges: list[dict[str, Any]]) -> None:
        self.context, self.clean = context, context.clean
        self.nodes = nodes
        self.edges: dict[str, list[tuple[str, str]]] = {i: [] for i in nodes}
        self.incoming: set[str] = set()
        for edge in edges:
            source, target = edge.get("source"), edge.get("target")
            if not isinstance(source, str) or not isinstance(target, str):
                continue
            if source in nodes and target in nodes and self.scope(source) == self.scope(target):
                self.edges[source].append((str(edge.get("sourceHandle") or "source"), target))
                self.incoming.add(target)

    def data(self, node: str) -> dict[str, Any]:
        return mapping(self.nodes[node].get("data"))

    def kind(self, node: str) -> str:
        return str(self.data(node).get("type", ""))

    def scope(self, node: str) -> str | None:
        parent = self.nodes[node].get("parentId")
        return parent if isinstance(parent, str) and parent in self.nodes else None

    def entries(self, scope: str | None) -> list[str]:
        return [n for n in self.nodes if self.scope(n) == scope and n not in self.incoming]

    # ------------------------------------------------------------------ one workflow
    def translate(self, entry: str, inputs: dict[str, Any]) -> dict[str, Unit]:
        self.units: dict[str, Unit] = {}
        self.inputs = inputs
        self.required: list[str] = []
        self.produced: dict[str, str] = {}  # node -> its step id
        self.refused: set[str] = set()
        self.mcp_nodes: set[str] = set()  # tool nodes that became `mcp_tool` steps
        self.folding: set[str] = set()
        self.folded: dict[tuple[str, frozenset[str]], list[Part] | str] = {}  # each template is folded once
        self.knowledge: dict[str, bool] = {}  # retrieval node -> whether a step reads it
        self._scope([entry], frozenset())
        for node, read in self.knowledge.items():
            if not read:
                self.context.connect("knowledge_base", "knowledge-retrieval", None)
        return self.units

    def _scope(self, entries: list[str], inside: frozenset[str]) -> None:
        seen: set[str] = set()
        order: list[str] = []
        stack = [(entry, False) for entry in reversed(entries)]
        while stack:
            node, done = stack.pop()
            if done:
                order.append(node)
            elif node not in seen and node not in self.units:
                seen.add(node)
                stack.append((node, True))
                stack.extend((target, False) for _, target in reversed(self.edges[node]))
        for node in reversed(order):
            self._translate_node(node, inside)

    def _translate_node(self, node: str, inside: frozenset[str]) -> None:
        kind = self.kind(node)
        node_type = self.clean.node_type(kind)
        unit = Unit(node, node_type, outputs=[list(dict.fromkeys(t for _, t in self.edges[node]))])
        self.units[node] = unit
        if self.data(node).get("error_strategy") == "fail-branch":
            unit.outputs = [[t for handle, t in self.edges[node] if handle != "fail-branch"]]
            self.context.warn("branch_dropped", None, node_type)
        before = len(self.context.open_items)
        data = self.data(node)
        self.context.at_node(label(data.get("title") or node), node_type)
        seen = self.context.addresses.count()
        self.context.addresses.scan({k: v for k, v in data.items() if k not in ("title", "desc")})
        try:
            self._dispatch(node, kind, unit, inside)
        except Unsupported as refused:
            step_id = self.produced.get(node)
            unit.kind, unit.step, unit.body = "step", self.context.todo(node_type, refused.code, step_id), []
            self.produced[node] = unit.step["id"]
            self.refused.add(node)
        if len(self.context.open_items) > before and unit.step is not None and unit.step["kind"] == "todo":
            self.refused.add(node)
        self.context.here = (None, None)
        self.context.located(unit.step["id"] if unit.step else None, seen)
        self.context.parameters_of(
            unit.step["id"] if unit.step else None,
            {k: v for k, v in data.items() if k not in ("title", "desc", "type", "selected")})
        self.context.sources.append(
            StepSource(source_node_type=node_type, step_id=unit.step["id"] if unit.step else None))

    def _new(self, node: str, stem: str, suffix: str = "") -> str:
        step_id = self.context.new_id(stem, suffix)
        self.produced[node] = step_id
        self.context.here = (step_id, self.units[node].source_type)
        return step_id

    def _dispatch(self, node: str, kind: str, unit: Unit, inside: frozenset[str]) -> None:
        context, data = self.context, self.data(node)
        if kind == "start":
            return self._start(node, unit)
        if kind in ("iteration-start", "loop-start", "loop-end"):
            return None
        if kind == "llm":
            return self._llm(node, unit, inside)
        if kind == "agent":
            return self._agent(node, unit, inside)
        if kind == "parameter-extractor":
            return self._extractor(node, unit, inside)
        if kind == "question-classifier":
            return self._classifier(node, unit, inside)
        if kind == "if-else":
            return self._if(node, unit, inside)
        if kind == "iteration":
            return self._iteration(node, unit, inside)
        if kind == "loop":
            return self._loop(node, unit, inside)
        if kind == "http-request":
            return self._http(node, unit, inside)
        if kind == "knowledge-retrieval":
            self.knowledge.setdefault(node, False)
            context.warn("retrieval_as_a_step", None, unit.source_type)
            return None
        if kind == "human-input":
            return self._human(node, unit, inside)
        if kind == "template-transform":
            self._template_parts(node, inside)
            return None
        if kind in ("end", "answer"):
            return self._end(node, kind, unit, inside)
        if kind == "trigger-schedule":
            cron = data.get("cron_expression")
            if isinstance(cron, str) and _CRON.fullmatch(cron.strip()):
                context.suggest(f"Schedule: add a schedule with the cron {cron.strip()}")
            else:
                context.suggest("Schedule: the app runs on a timer; add a schedule with the times you need")
            return None
        if kind == "trigger-webhook":
            context.suggest("Webhook: create an inbound webhook trigger for this workflow; the file's address is not kept")
            return None
        if kind == "trigger-plugin":
            raise Unsupported("app_event_trigger")
        if kind == "tool":
            if data.get("provider_type") == "workflow":
                context.warn("child_workflow_must_be_imported", None, unit.source_type)
                raise Unsupported("unmapped_node")
            if data.get("provider_type") == "mcp" and (tool := context.tool_name(data.get("tool_name"))):
                return self._mcp(node, unit, inside, tool)
            step_id = self._new(node, "todo")
            service = self.clean.identifier(data.get("provider_id") or data.get("provider_name"))
            context.connect("mcp_server", service, step_id)
            raise Unsupported("mcp_tool_as_a_step")
        raise Unsupported(OPEN_ITEMS.get(kind, "unmapped_node"))

    # ------------------------------------------------------------------ references
    def resolve(self, selector: Any, inside: frozenset[str]) -> list[Part]:
        """What a step reads of `[node, variable, ...]`, as parts of a text."""
        if not isinstance(selector, list) or not selector or not all(isinstance(s, str) for s in selector):
            raise Unsupported("unreadable_reference")
        node, path = selector[0], check_path(selector[1:])
        if node == "context":
            return [(False, KNOWLEDGE)]
        if node == "sys":
            if path != ["query"]:
                raise Unsupported("runtime_variable")
            self.inputs.setdefault("query", {"type": "string"})
            return [_ref("input.query")]
        if node == "env":
            raise Unsupported("runtime_variable")
        if node == "conversation":
            raise Unsupported("mutable_variables")
        if node not in self.units or not path:
            raise Unsupported("unreadable_reference")
        kind, first, rest = self.kind(node), path[0], path[1:]
        if kind == "start":
            return [_ref("input", *path)]
        if kind == "knowledge-retrieval":
            self.knowledge[node] = True
            self.context.connect("knowledge_base", "knowledge-retrieval", self.context.here[0])
            return [(False, KNOWLEDGE)]
        if kind == "template-transform" and node not in self.refused:
            return self._template_parts(node, inside)
        step_id = self.produced.get(node)
        if step_id is None:
            raise Unsupported("unreadable_reference")
        if node in inside:
            if kind == "iteration" and first in ("item", "index"):
                return [_ref("loop", step_id, first, *rest)]
            raise Unsupported("unreadable_reference")
        base = ["steps", step_id, "output"]
        if node in self.refused:
            return [_ref(*base, *path)]
        if kind in ("llm", "agent"):
            if first in ("text", "structured_output"):
                return [_ref(*base, *rest)]
            raise Unsupported("unreadable_reference")
        if node in self.mcp_nodes:
            # `text` and `json` are the two ways Dify reads what the tool answered; the step has one output.
            if first == "files":
                raise Unsupported("binary_files")
            return [_ref(*base, *(rest if first in ("text", "json") else path))]
        if kind == "question-classifier":
            return [_ref(*base, "category" if first == "class_name" else first, *rest)]
        if kind == "http-request":
            renamed = {"body": "json", "status_code": "status", "headers": "headers"}.get(first)
            if renamed is None:
                raise Unsupported("binary_files")
            return [_ref(*base, renamed, *rest)]
        if kind == "iteration":
            return [_ref(*base, *(rest if first == "output" else path))]
        if kind == "human-input":
            return [_ref(*base, "data", *path)]
        if kind == "parameter-extractor":
            return [_ref(*base, *path)]
        raise Unsupported("unreadable_reference")

    def parts(self, text: Any, inside: frozenset[str]) -> list[Part]:
        """A string with `{{#node.variable#}}` as literal text and values."""
        if not isinstance(text, str):
            return []
        out: list[Part] = []
        position = 0
        for match in REFERENCE.finditer(text):
            out.append((False, text[position:match.start()]))
            out.extend(self.resolve(match.group(1).split("."), inside))
            position = match.end()
        out.append((False, text[position:]))
        return [p for p in out if p[0] or p[1]]

    def text(self, text: Any, inside: frozenset[str]) -> Any:
        return join(self.clean, self.parts(text, inside))

    def prose(self, text: Any, inside: frozenset[str]) -> str:
        """Instructions and prompts: a reference cannot reach them, so it is dropped and reported."""
        if not isinstance(text, str):
            return ""

        def drop(match: re.Match[str]) -> str:
            selector = match.group(1).split(".")
            if selector[0] == "context" or (selector[0] in self.knowledge):
                if selector[0] in self.knowledge:
                    self.resolve(selector, inside)
                return KNOWLEDGE
            self.context.note("expression_dropped")
            return "[input]"

        return self.clean.text(REFERENCE.sub(drop, text))

    def previous(self, node: str, inside: frozenset[str]) -> Any:
        """The output of the node before, for a model node that names no prompt of its own."""
        for source, edges in self.edges.items():
            if any(target == node for _, target in edges) and source in self.produced:
                return reference(f"steps.{self.produced[source]}.output")
        return reference("input")

    # ------------------------------------------------------------------ nodes
    def _start(self, node: str, unit: Unit) -> None:
        files = False
        for variable in rows(self.data(node).get("variables"))[:50]:
            name = variable.get("variable")
            if not isinstance(name, str) or not name:
                continue
            name = self.clean.key(name)
            kind = str(variable.get("type", ""))
            if kind.startswith("file"):
                files = True
                continue
            schema: dict[str, Any] = {"type": {"number": "number", "checkbox": "boolean"}.get(kind, "string")}
            options = variable.get("options")
            if kind == "select" and isinstance(options, list):
                found = list(dict.fromkeys(self.clean.literal(o, 200) for o in options[:50] if isinstance(o, str)))
                if found:
                    schema["enum"] = found
            self.inputs[name] = schema
            if variable.get("required"):
                self.required.append(name)
        if files:
            raise Unsupported("binary_files")

    def _model_name(self, model: Any, step_id: str | None, node_type: str) -> None:
        name = mapping(model).get("name") or mapping(model).get("model")
        self.context.warn("model_replaced", step_id, node_type, self.clean.identifier(name) if name else None)

    def messages(self, node: str, inside: frozenset[str]) -> tuple[str, list[Part]]:
        template = self.data(node).get("prompt_template")
        listed = [template] if isinstance(template, dict) else rows(template)
        system: list[str] = []
        user: list[Part] = []
        for message in listed[:50]:
            if message.get("role") == "system":
                system.append(self.prose(message.get("text"), inside))
            elif message.get("text"):
                if user:
                    user.append((False, "\n\n"))
                user.extend(self.parts(message.get("text"), inside))
        return "\n\n".join(filter(None, system)), user

    def _agent_step(self, node: str, unit: Unit, step_id: str, instructions: str, prompt: Any,
                    schema: dict[str, Any] | None = None, memory: bool = False) -> None:
        agent = self.context.agent(instructions, schema=schema, memory=memory, node_type=unit.source_type,
                                   step_id=step_id)
        unit.kind = "step"
        unit.step = {"kind": "agent", "id": step_id, "agent": agent, "input": {"prompt": prompt}}

    def _llm(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        data = self.data(node)
        step_id = self._new(node, "agent")
        self._model_name(data.get("model"), step_id, unit.source_type)
        instructions, user = self.messages(node, inside)
        selector = mapping(data.get("context")).get("variable_selector")
        if mapping(data.get("context")).get("enabled") and isinstance(selector, list) and selector:
            self.resolve(selector, inside)
        schema = None
        if data.get("structured_output_enabled"):
            found = mapping(data.get("structured_output")).get("schema")
            schema = self.clean.value(found) if isinstance(found, dict) else None
        if mapping(data.get("vision")).get("enabled"):
            self.context.warn("attachments_dropped", step_id, unit.source_type)
        prompt = join(self.clean, user) if user else self.previous(node, inside)
        memory = bool(mapping(mapping(data.get("memory")).get("window")).get("enabled"))
        self._agent_step(node, unit, step_id, instructions, prompt, schema, memory)

    def _agent(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        parameters = mapping(self.data(node).get("agent_parameters"))

        def value(name: str) -> Any:
            return mapping(parameters.get(name)).get("value")

        step_id = self._new(node, "agent")
        self._model_name(value("model"), step_id, unit.source_type)
        for tool in rows(value("tools"))[:50]:
            service = self.clean.identifier(tool.get("provider_name") or tool.get("provider_id"))
            self.context.connect("mcp_server", service, step_id)
        query = value("query")
        prompt = self.text(query, inside) if query else self.previous(node, inside)
        self._agent_step(node, unit, step_id, self.prose(value("instruction"), inside), prompt)

    def _extractor(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        data = self.data(node)
        step_id = self._new(node, "agent")
        self._model_name(data.get("model"), step_id, unit.source_type)
        properties: dict[str, Any] = {}
        required: list[str] = []
        for parameter in rows(data.get("parameters"))[:50]:
            if not isinstance(parameter.get("name"), str):
                continue
            name = self.clean.key(parameter["name"])
            kind = str(parameter.get("type", "string"))
            if kind.startswith("array"):
                item = {"number": "number", "boolean": "boolean", "object": "object"}.get(kind[6:-1], "string")
                schema: dict[str, Any] = {"type": "array", "items": {"type": item}}
                if item == "object":
                    schema["items"] = {"type": "object", "additionalProperties": True}
            else:
                schema = {"type": {"number": "number", "bool": "boolean", "boolean": "boolean"}.get(kind, "string")}
            if description := self.clean.literal(str(parameter.get("description") or ""), 500):
                schema["description"] = description
            properties[name] = schema
            if parameter.get("required"):
                required.append(name)
        if not properties:
            raise Unsupported("unmapped_node")
        found = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
        prompt = join(self.clean, self.resolve(data.get("query"), inside))
        instructions = self.prose(data.get("instruction"), inside) or "Extract the listed fields from the input."
        self._agent_step(node, unit, step_id, instructions, prompt, found)

    def _classifier(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        data = self.data(node)
        step_id = self._new(node, "agent")
        self._model_name(data.get("model"), step_id, unit.source_type)
        classes: dict[str, str] = {}  # name -> handle
        for item in rows(data.get("classes"))[:32]:
            name = self.clean.literal(str(item.get("name") or ""), 200)
            if name:
                classes.setdefault(name, str(item.get("id")))
        if not classes:
            raise Unsupported("unmapped_node")
        schema = {"type": "object", "properties": {"category": {"type": "string", "enum": list(classes)}},
                  "required": ["category"], "additionalProperties": False}
        prompt = join(self.clean, self.resolve(data.get("query_variable_selector"), inside))
        instructions = self.prose(data.get("instruction") or data.get("instructions"), inside)
        self._agent_step(node, unit, step_id, instructions or "Choose the category of the input.", prompt, schema)
        outputs = [[t for handle, t in self.edges[node] if handle == key] for key in classes.values()]
        if len(classes) < 2:
            return
        gate = self.context.new_id("route", "_gate")
        branch_id = f"{node}\0branch"
        left = reference(f"steps.{step_id}.output.category")
        self.units[branch_id] = Unit(
            branch_id, unit.source_type, "branch", {"kind": "branch", "id": gate}, outputs,
            [({"op": "eq", "left": left, "right": name}, i) for i, name in enumerate(list(classes)[:-1])],
            len(classes) - 1,
        )
        unit.outputs = [[branch_id]]

    def _condition(self, conditions: Any, operator: Any, inside: frozenset[str]) -> dict[str, Any]:
        built = []
        listed = rows(conditions)
        if not listed or len(listed) > 8:
            raise Unsupported("condition_operator")
        for item in listed:
            found = OPERATORS.get(str(item.get("comparison_operator")))
            if found is None:
                raise Unsupported("condition_operator")
            negate = found.startswith("!")
            found = found.removeprefix("!")
            left = join(self.clean, self.resolve(item.get("variable_selector"), inside))
            if not (isinstance(left, dict) and "$ref" in left):
                raise Unsupported("condition_operator")
            if found == "exists":
                condition: dict[str, Any] = {"op": "exists", "left": left}
            else:
                raw = item.get("value")
                if found in ("gt", "lt") and isinstance(raw, str):
                    if not re.fullmatch(r"\s*-?\d{1,15}(\.\d{1,15})?\s*", raw):
                        raw = self.text(raw, inside)
                    else:
                        raw = float(raw) if "." in raw else int(raw)
                    right = raw
                else:
                    right = self.text(raw, inside) if isinstance(raw, str) else self.clean.value(raw, mark=True)
                if isinstance(right, dict) and "$template" in right or self.context.addresses.partial(right):
                    raise Unsupported("condition_operator")
                condition = {"op": found, "left": left, "right": right}
            built.append({"not": condition} if negate else condition)
        if len(built) == 1:
            return built[0]
        return {"any" if operator == "or" else "all": built}

    def _if(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        data = self.data(node)
        step_id = self._new(node, "check", "_gate")
        cases = rows(data.get("cases")) or [
            {"case_id": "true", "logical_operator": data.get("logical_operator"), "conditions": data.get("conditions")}]
        built = [
            (self._condition(c.get("conditions"), c.get("logical_operator"), inside), i)
            for i, c in enumerate(cases[:32])
        ]
        handles = [str(c.get("case_id") or c.get("id")) for c in cases[:32]] + ["false"]
        unit.outputs = [[t for handle, t in self.edges[node] if handle == wanted] for wanted in handles]
        unit.kind, unit.step, unit.cases, unit.default = "branch", {"kind": "branch", "id": step_id}, built, len(built)

    def _body(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        if len(inside) > MAX_NESTING:
            raise Unsupported("unmapped_node")
        start = self.data(node).get("start_node_id")
        entries = [start] if start in self.nodes and self.scope(start) == node else self.entries(node)
        if not entries:
            raise Unsupported("unmapped_node")
        self._scope(entries, inside)
        unit.body = entries

    def _iteration(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        step_id = self._new(node, "each")
        items = join(self.clean, self.resolve(self.data(node).get("iterator_selector"), inside))
        if not (isinstance(items, dict) and "$ref" in items):
            raise Unsupported("unreadable_reference")
        unit.kind = "loop"
        unit.step = {"kind": "foreach", "id": step_id, "items": items, "max_items": MAX_PER_ITEM}
        self.context.warn("per_item_bound", step_id, unit.source_type, str(MAX_PER_ITEM))
        self._body(node, unit, inside | {node})
        self.context.here = (step_id, unit.source_type)

    def _loop(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        data = self.data(node)
        step_id = self._new(node, "repeat")
        self._body(node, unit, inside | {node})
        self.context.here = (step_id, unit.source_type)
        count = data.get("loop_count")
        count = count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 10
        # the break conditions read the body's own outputs
        until = self._condition(data.get("break_conditions"), data.get("logical_operator"), inside)
        unit.kind = "loop"
        unit.step = {"kind": "loop", "id": step_id, "until": until, "max_iterations": min(count, MAX_PER_ITEM),
                     "on_max_iterations": "exit"}

    def _lines(self, raw: Any, step_id: str, hint: str, inside: frozenset[str]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for line in (raw.splitlines() if isinstance(raw, str) else [])[:50]:
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip()
            if not key:
                continue
            key = self.clean.key(key)
            if value and not REFERENCE.search(value) and (sensitive_name(key) or SECRET_PATTERN.search(value)):
                self.context.warn("literal_secret", step_id, "http-request")
                scheme = value.split(" ")[0]
                prefixed = scheme in ("Bearer", "Basic", "Token") and " " in value
                secret = self.context.secret(
                    step_id, hint, value.split(" ", 1)[1].strip() if prefixed else value, f"{hint.split()[0]} {key}")
                found[key] = f"{scheme} {secret}" if prefixed else secret
            else:
                found[key] = self.text(value, inside)
        return found

    def _mcp(self, node: str, unit: Unit, inside: frozenset[str], tool: str) -> None:
        """A tool node of an MCP provider: the tool with its parameters and configurations as arguments."""
        context, data, node_type = self.context, self.data(node), unit.source_type
        service = self.clean.identifier(data.get("provider_id") or data.get("provider_name"), "mcp")
        step_id = self._new(node, "step")
        arguments: dict[str, Any] = {}
        for group in ("tool_configurations", "tool_parameters"):
            for name, given in list(mapping(data.get(group)).items())[:100]:
                kind, value = (given.get("type"), given.get("value")) if isinstance(given, dict) else (None, given)
                if value is None or value == "":
                    continue
                key = self.clean.key(name)
                if kind == "variable":
                    arguments[key] = join(self.clean, self.resolve(value, inside))
                elif isinstance(value, str) and REFERENCE.search(value):
                    arguments[key] = self.text(value, inside)
                elif isinstance(value, str) and (sensitive_name(key) or SECRET_PATTERN.search(value)):
                    context.warn("literal_secret", step_id, node_type)
                    arguments[key] = context.secret(step_id, f"mcp {service}", value, f"mcp {key}")
                else:
                    arguments[key] = self.clean.value(value, mark=True)
        extra = {"on_error": "continue"} if data.get("error_strategy") in ("default-value", "fail-branch") else {}
        if mapping(data.get("retry_config")).get("retry_enabled"):
            context.warn("retry_dropped", step_id, node_type)
        self.mcp_nodes.add(node)
        unit.kind, unit.step = "step", context.mcp_tool(step_id, tool, arguments, node_type, service, **extra)

    def _http(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        context, data, node_type = self.context, self.data(node), unit.source_type
        step_id = self._new(node, "request")
        method = str(data.get("method") or "get").upper()
        raw = data.get("url")
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not isinstance(raw, str) or not raw.strip():
            raise Unsupported("unmapped_node")
        raw = raw.strip()
        query: dict[str, Any] = {}
        if REFERENCE.search(raw):
            parts = [(v, p) if v else (v, clean_url(self.clean, p)) for v, p in self.parts(raw, inside)]
            url = join(self.clean, parts)
            host = self.clean.host(str(parts[0][1])) if parts and not parts[0][0] else "unknown-host"
        else:
            url, secret_names, kept = self.clean.url(raw)
            host = self.clean.host(url)
            query.update(kept)
            for key, value in secret_names.items():
                query[key] = context.secret(step_id, f"query {host}", value, f"query {key}")
        if raw.startswith("http://"):
            context.warn("http_not_https", step_id, node_type)
        headers = self._lines(data.get("headers"), step_id, f"header {host}", inside)
        query.update(self._lines(data.get("params"), step_id, f"query {host}", inside))

        authorization = mapping(data.get("authorization"))
        if authorization.get("type") == "api-key":
            config = mapping(authorization.get("config"))
            scheme = str(config.get("type") or "bearer")
            name = "Authorization"
            if scheme == "custom" and isinstance(config.get("header"), str) and config["header"]:
                name = self.clean.key(config["header"])
            prefix = {"bearer": "Bearer ", "basic": "Basic "}.get(scheme, "")
            headers[name] = prefix + context.secret(
                step_id, f"api-key {host}", _api_key(config.get("api_key"), scheme), "authorization api_key")
        arguments: dict[str, Any] = {"method": method, "url": url}
        if query:
            arguments["query"] = query
        if headers:
            arguments["headers"] = headers
        arguments.update(self._request_body(mapping(data.get("body")), step_id, host, inside))
        extra = {"on_error": "continue"} if data.get("error_strategy") in ("default-value", "fail-branch") else {}
        if mapping(data.get("retry_config")).get("retry_enabled"):
            context.warn("retry_dropped", step_id, node_type)
        unit.kind = "step"
        unit.step = context.tool(step_id, "http.request", arguments, node_type, **extra)
        if unit.step["kind"] == "todo":
            self.refused.add(node)

    def _request_body(self, body: dict[str, Any], step_id: str, host: str, inside: frozenset[str]) -> dict[str, Any]:
        kind = str(body.get("type") or "none")
        data = body.get("data")
        if kind == "none" or not data:
            return {}
        if kind not in ("json", "raw-text"):
            raise Unsupported("http_binary_or_multipart")
        text = data if isinstance(data, str) else "".join(str(r.get("value") or "") for r in rows(data))
        if not text.strip():
            return {}
        if kind == "raw-text":
            if SECRET_PATTERN.search(text):
                self.context.warn("literal_secret", step_id, "http-request")
            return {"body": self.text(text, inside)}
        secret = body_secret(self.context, step_id, host)
        return {"json": json_template(self.clean, text, lambda t: self.parts(t, inside), secret)}

    def _human(self, node: str, unit: Unit, inside: frozenset[str]) -> None:
        data = self.data(node)
        step_id = self._new(node, "ask")
        names = [self.clean.key(r["output_variable_name"]) for r in rows(data.get("inputs"))[:20]
                 if isinstance(r.get("output_variable_name"), str)]
        prompt = self.prose(data.get("form_content"), inside).strip()[:2000] or "Answer to continue"
        prompt = self.clean.literal(prompt, 2000)
        self.context.warn("wait_timeout_assumed", step_id, unit.source_type, "P1D")
        schema = {"type": "object", "properties": {n: {"type": "string"} for n in names or ["answer"]}}
        unit.kind = "step"
        unit.step = {"kind": "input", "id": step_id, "prompt": prompt, "timeout": "P1D", "resume_schema": schema}
        if len({handle for handle, _ in self.edges[node]}) > 1:
            self.context.warn("branch_dropped", step_id, unit.source_type)

    def _template_parts(self, node: str, inside: frozenset[str]) -> list[Part]:
        """A template that only places variables, folded into whatever reads it."""
        key = (node, inside)
        if key not in self.folded:
            try:
                self.folded[key] = self._fold(node, inside)
            except Unsupported as refused:
                self.folded[key] = refused.code
        found = self.folded[key]
        if isinstance(found, str):
            raise Unsupported(found)
        return found

    def _fold(self, node: str, inside: frozenset[str]) -> list[Part]:
        data = self.data(node)
        template = data.get("template")
        if not isinstance(template, str) or node in self.folding or len(self.folding) > 8:
            raise Unsupported("jinja_logic")
        variables = {
            v["variable"]: v.get("value_selector") for v in rows(data.get("variables"))
            if isinstance(v.get("variable"), str)
        }
        pieces = _JINJA.split(template)
        literal = pieces[::2]
        if any("{{" in p or "{%" in p or "{#" in p for p in literal) or any(n not in variables for n in pieces[1::2]):
            raise Unsupported("jinja_logic")
        self.folding.add(node)
        try:
            out: list[Part] = []
            for index, piece in enumerate(pieces):
                if index % 2:
                    out.extend(self.resolve(variables[piece], inside))
                elif piece:
                    out.append((False, piece))
                if len(out) > MAX_FOLDED or sum(len(str(v)) for _, v in out) > 8 * 4000:
                    raise Unsupported("jinja_logic")
            return out
        finally:
            self.folding.discard(node)

    def _end(self, node: str, kind: str, unit: Unit, inside: frozenset[str]) -> None:
        data = self.data(node)
        step_id = self._new(node, "ret_end")
        if kind == "answer":
            value: Any = self.text(data.get("answer"), inside)
        else:
            fields: dict[str, Any] = {}
            for output in rows(data.get("outputs"))[:50]:
                if not isinstance(output.get("variable"), str):
                    continue
                found = join(self.clean, self.resolve(output.get("value_selector"), inside))
                if isinstance(found, dict):
                    found = "{{ " + found["$ref"] + " }}" if "$ref" in found else found["$template"]
                fields[self.clean.key(output["variable"])] = found
            value = {"$template": fields}
        unit.kind = "step"
        unit.step = self.context.tool(step_id, "workflow.return", {"value": value}, unit.source_type)


def _api_key(value: Any, scheme: str) -> str | None:
    """The literal key of a request's authorization, as the header carries it (Dify encodes `user:password`)."""
    if not isinstance(value, str) or REFERENCE.search(value):
        return None
    if scheme == "basic" and ":" in value:
        return base64.b64encode(value.encode("utf-8", "replace")).decode()
    return value


def _ref(*path: str) -> Part:
    return (True, reference(".".join(path)))


def _chat_agent(context: Context, graph: _Graph, nodes: dict[str, dict[str, Any]]) -> bool:
    """A chat app that is one model and its answer is an agent."""
    kinds = {n: graph.kind(n) for n in nodes if graph.kind(n) != "start"}
    if sorted(kinds.values()) != ["answer", "llm"]:
        return False
    model = next(n for n, k in kinds.items() if k == "llm")
    answer = next(n for n, k in kinds.items() if k == "answer")
    if str(graph.data(answer).get("answer", "")).strip() != "{{#" + model + ".text#}}":
        return False
    data = graph.data(model)
    graph.knowledge = {}
    template = data.get("prompt_template")
    system = [graph.prose(m.get("text"), frozenset()) for m in rows(template) if m.get("role") == "system"]
    instructions = "\n\n".join(filter(None, system))
    context.agent(instructions, memory=True, node_type="llm", step_id="agent")
    graph._model_name(data.get("model"), None, "llm")
    for node in nodes:
        context.sources.append(StepSource(source_node_type=context.clean.node_type(graph.kind(node)), step_id=None))
    return True


def convert_dify(context: Context, document: dict[str, Any]) -> list[Any]:
    """The app's workflows, one per trigger; none for a chat app that is one agent."""
    app = mapping(document.get("app"))
    graph_data = mapping(mapping(document.get("workflow")).get("graph"))
    listed = graph_data.get("nodes")
    if not isinstance(listed, list):
        raise ImportRejected("not_a_workflow")
    if len(listed) > MAX_NODES:
        raise ImportRejected("too_many_nodes")
    nodes: dict[str, dict[str, Any]] = {}
    for node in rows(listed):
        node_id, kind = node.get("id"), mapping(node.get("data")).get("type")
        if isinstance(node_id, str) and isinstance(kind, str) and kind and node.get("type") != "custom-note":
            nodes.setdefault(node_id, node)
    if not nodes:
        raise ImportRejected("empty_workflow")
    edges = rows(graph_data.get("edges"))
    if len(edges) > MAX_LINKS:
        raise ImportRejected("too_many_nodes")
    graph = _Graph(context, nodes, edges)
    chat = app.get("mode") in CHAT_MODES
    if chat and _chat_agent(context, graph, nodes):
        return []
    roots = graph.entries(None) or list(nodes)[:1]
    triggers = [n for n in roots if graph.kind(n) == "start" or graph.kind(n).startswith("trigger-")]
    entries = triggers or roots
    if set(roots) - set(entries):
        context.warn("unconnected_node")
    if chat:
        context.warn("multi_turn_chat_app")
    title = context.clean.text(app.get("name"), 70).strip() or "Imported workflow"
    found: list[Any] = []
    for entry in entries[:10]:
        inputs: dict[str, Any] = {"query": {"type": "string"}} if chat else {}
        units = graph.translate(entry, inputs)
        steps = context.emit(units, [entry])
        name = title if not found else f"{title} ({len(found) + 1})"
        if made := workflow(context, name, steps, inputs, graph.required):
            found.append(made)
    if len(entries) > 10 or len(found) > 1:
        context.warn("several_triggers", detail=str(len(entries)))
    if not found:
        raise ImportRejected("empty_workflow")
    return found
