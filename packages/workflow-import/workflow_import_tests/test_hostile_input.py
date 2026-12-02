"""Parsing is hostile-input parsing: a limit or a broken file answers one error code, never the file's text."""

import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from eap_workflow_import import ERROR_CODES, ImportRejected, convert
from workflow_import_tests.builders import ALLOWLIST, chain, dify, dnode, n8n, node, start

CANARY = "CANARY-text-that-must-not-come-back"


def refused(content: bytes, **kw) -> str:
    with pytest.raises(ImportRejected) as caught:
        convert(content, allowlist=ALLOWLIST, **kw)
    error = caught.value
    assert error.code in ERROR_CODES and CANARY not in str(error) and CANARY not in repr(error.args)
    return error.code


@pytest.mark.parametrize("content, code", [
    (b"", "parse_failed"),
    (b"\xff\xfe\x00\x00", "not_utf8"),
    (b'{"nodes": [', "parse_failed"),
    (b'{"nodes": NaN}', "parse_failed"),
    (f'["{CANARY}"]'.encode(), "unknown_format"),
    (f"just: {CANARY}".encode(), "unknown_format"),
    (b'{"nodes": [], "connections": {}}', "empty_workflow"),
    (b'{"nodes": "x", "connections": {}}', "not_a_workflow"),
    (b"app: {mode: workflow}\nworkflow: {graph: {nodes: []}}\n", "empty_workflow"),
    (b"app: {mode: chat}\n", "not_a_workflow"),
])
def test_a_broken_file_answers_its_code(content, code):
    assert refused(content) == code


def test_a_file_over_two_megabytes_is_refused_before_parsing():
    assert refused(b'{"nodes": "' + b"a" * (2 * 1024 * 1024) + b'"}') == "too_large"


@pytest.mark.parametrize("content", [
    b'{"nodes": ' + b"[" * 100_000 + b"]" * 100_000 + b"}",
    b"a: " + b"[" * 5_000 + b"]" * 5_000,
    ("a:\n" + "".join(f"{' ' * (2 * i)}k{i}:\n" for i in range(1, 200))).encode(),
    b'{"nodes": ' + b'{"x":' * 70 + b"1" + b"}" * 70 + b"}",
])
def test_deep_nesting_is_refused(content):
    assert refused(content) == "too_deep"


def test_yaml_aliases_are_refused_so_none_can_expand():
    bomb = "a: &a [x,x,x,x,x,x,x,x,x]\n" + "".join(
        f"{chr(ord('a') + i)}: &{chr(ord('a') + i)} [*{chr(ord('a') + i - 1)}, *{chr(ord('a') + i - 1)}]\n"
        for i in range(1, 12)
    )
    assert refused(bomb.encode()) == "aliases_refused"


def test_yaml_tags_construct_nothing():
    assert refused(b"app: !!python/object/apply:os.system ['true']\nworkflow: {}\n") == "parse_failed"


def test_more_than_five_hundred_nodes_are_refused():
    many = [start()] + [node(f"n{i}", "noOp") for i in range(600)]
    assert refused(chain(*many)) == "too_many_nodes"


def test_a_yaml_stream_of_many_scalars_is_bounded():
    assert refused(b"app: [" + b"1," * 600_000 + b"1]") in ("too_large", "too_many_nodes")


def _mutate(value, rng: random.Random):
    junk = [None, True, 0, -1, 10**30, 1.5, "", "x", "={{ $json.x }}", "{{ x }}", "{{#a.b#}}", "secret:x", [], {}, ["a"],
            {"$ref": "input.x"}, {"a": None}, "\u0000", "\ud800", "Start", "end"]
    if isinstance(value, dict):
        out = {k: _mutate(v, rng) if rng.random() < 0.6 else v for k, v in value.items()}
        if out and rng.random() < 0.2:
            del out[rng.choice(list(out))]
        if rng.random() < 0.1:
            out[rng.choice(["$ref", "x", "type", "name", "parameters"])] = rng.choice(junk)
        return out
    if isinstance(value, list):
        out = [_mutate(v, rng) if rng.random() < 0.6 else v for v in value]
        if out and rng.random() < 0.2:
            out.append(rng.choice(out))
        return out
    return rng.choice(junk) if rng.random() < 0.3 else value


def test_mutated_and_random_input_never_raises_anything_but_a_code():
    seeds = [
        json.loads(chain(
            start(),
            node("Get", "httpRequest", {"url": "https://api.example.com/x", "method": "GET"}),
            node("Check", "if", {"conditions": {"conditions": [{"leftValue": "={{ $json.ok }}", "rightValue": True,
                                                                "operator": {"type": "boolean", "operation": "true"}}]}}),
            node("Each", "splitInBatches", {}),
            node("Set", "set", {"assignments": {"assignments": [{"name": "a", "value": "={{ $json.x }}"}]}}),
            node("Agent", "@n8n/n8n-nodes-langchain.agent", {"text": "={{ $json.a }}"}),
        )),
        __import__("yaml").safe_load(dify(
            [dnode("s", "start", variables=[{"variable": "q", "type": "text-input"}]),
             dnode("m", "llm", model={"name": "m"}, prompt_template=[{"role": "user", "text": "{{#s.q#}}"}]),
             dnode("i", "if-else", cases=[{"case_id": "true", "conditions": [
                 {"variable_selector": ["m", "text"], "comparison_operator": "contains", "value": "a"}]}]),
             dnode("e", "end", outputs=[{"variable": "r", "value_selector": ["m", "text"]}])],
            [("s", "m"), ("m", "i"), ("i", "true", "e")])),
    ]
    rng = random.Random(20261201)
    for round_ in range(1500):
        document = _mutate(seeds[round_ % 2], rng)
        content = json.dumps(document, default=str).encode("utf-8", errors="replace")
        try:
            convert(content, allowlist=ALLOWLIST)
        except ImportRejected as error:
            assert error.code in ERROR_CODES
    for _ in range(300):
        blob = bytes(rng.getrandbits(8) for _ in range(rng.randrange(1, 200)))
        with pytest.raises(ImportRejected):
            convert(blob, allowlist=ALLOWLIST)


def test_templates_that_multiply_each_other_stay_small():
    templates = [
        dnode(f"t{i}", "template-transform", template="{{a}}" * 40,
              variables=[{"variable": "a", "value_selector": [f"t{i - 1}", "output"] if i else ["s", "q"]}])
        for i in range(30)
    ]
    chain_ = [dnode("s", "start"), *templates,
              dnode("e", "end", outputs=[{"variable": "x", "value_selector": ["t29", "output"]}])]
    bundle = convert(dify(chain_, [(a["id"], b["id"]) for a, b in zip(chain_, chain_[1:])]), allowlist=ALLOWLIST)
    assert "jinja_logic" in {i.code for i in bundle.report.open_items}
    assert len(bundle.model_dump_json()) < 100_000


@pytest.mark.parametrize("text", [
    "a." * 400_000, "eyJ" * 300_000, "{{" * 400_000, "{{ " + " " * 900_000, "a@" * 400_000, "-----BEGIN " * 60_000,
], ids=["dots", "jwt-heads", "open-braces", "spaces", "ats", "pem-heads"])
def test_a_long_awkward_string_is_converted_quickly(text):
    # every regular expression that reads file text is linear in it; the subprocess bounds a regression
    code = (
        "import sys; from eap_workflow_import import convert; from workflow_import_tests.builders import *;"
        "t = sys.stdin.read(); n = t[:600_000];"
        "agent = node('A', AI + 'agent', {'promptType': 'define', 'text': '=' + n, 'options': {'systemMessage': '=' + n}});"
        "stop = node('S', 'stopAndError', {'errorMessage': n});"
        "convert(chain(start(), agent, stop), allowlist=ALLOWLIST);"
        "t = t[:800_000];"
        "convert(dify([dnode('s', 'start'), dnode('t', 'template-transform', template=t, variables=[]),"
        " dnode('m', 'llm', prompt_template=[{'role': 'system', 'text': t}, {'role': 'user', 'text': '{{#t.output#}}'}])],"
        " [('s', 't'), ('t', 'm')]), allowlist=ALLOWLIST)"
    )
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-c", code], input=text, text=True, cwd=root, check=True, timeout=60)


@pytest.mark.parametrize("kind", ["iteration", "loop"])
def test_containers_nested_without_end_are_cut(kind):
    nodes = [dnode("s", "start")] + [
        dnode(f"i{i}", kind, parent=f"i{i - 1}" if i else None, iterator_selector=["s", "q"], start_node_id=f"i{i + 1}",
              break_conditions=[])
        for i in range(400)
    ]
    bundle = convert(dify(nodes, [("s", "i0")]), allowlist=ALLOWLIST)
    assert bundle.report.open_items


def test_a_graph_with_a_great_many_connections_is_refused():
    names = [f"n{i}" for i in range(100)]
    links = [(a, 0, b) for i, a in enumerate(names) for b in names[i + 1:]]
    assert refused(n8n([node(n, "noOp") for n in names], links)) == "too_many_nodes"
    dnodes = [dnode(n, "answer") for n in names]
    assert refused(dify(dnodes, [(a, b) for a, _, b in links])) == "too_many_nodes"
