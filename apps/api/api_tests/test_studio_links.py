"""Studio links (`eap_api.studio_links`): the parser, and the guard that keeps its table in step with Studio's
route helpers (`apps/studio/src/lib/routes/*.ts`, read here as text)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from eap_api import studio_links as links

ROUTES_DIR = Path(__file__).resolve().parents[3] / "apps" / "studio" / "src" / "lib" / "routes"
SKIPPED_FILES = {"index.ts", "legacy.ts", "query.ts"}
OBJECT_START = re.compile(r"^export const (\w+Routes)\b[^=]*= \{\s*$")
BUILDER_START = re.compile(r"^  (\w+): ")


def studio_builders() -> dict[str, str]:
    """Builder name -> its source text (the doc comment above it and its body) from every route file."""
    found: dict[str, str] = {}
    for path in sorted(ROUTES_DIR.glob("*.ts")):
        if path.name in SKIPPED_FILES or path.name.endswith(".test.ts"):
            continue
        inside = False
        name: str | None = None
        pending: list[str] = []
        blocks: dict[str, list[str]] = {}
        for line in path.read_text().splitlines():
            if not inside:
                inside = bool(OBJECT_START.match(line))
                continue
            if re.match(r"^\}", line):
                inside, name, pending = False, None, []
                continue
            start = BUILDER_START.match(line)
            if start:
                name = start.group(1)
                assert name not in found and name not in blocks, f"builder {name} defined twice"
                blocks[name] = [*pending, line]
                pending = []
            elif line.startswith(("  /**", "   *", "  //")):  # the doc comment of the next builder
                pending.append(line)
            elif name is not None:
                blocks[name].append(line)
        found.update({n: "\n".join(b) for n, b in blocks.items()})
    return found


def test_the_table_names_exactly_the_builders_studio_has():
    studio = studio_builders()
    assert len(studio) > 40, "the route files were not read (is apps/studio checked out?)"
    added = sorted(set(studio) - set(links.BUILDERS))
    gone = sorted(set(links.BUILDERS) - set(studio))
    assert not added, f"Studio has route builders eap_api/studio_links.py does not know: {added}; add a row (a kind, or None)"
    assert not gone, f"studio_links.BUILDERS names builders Studio no longer has: {gone}; rename or remove the row"


def test_every_example_path_is_still_the_builders_path():
    studio = studio_builders()
    for name, builder in links.BUILDERS.items():
        if builder.example is None:
            assert builder.kind is None or name in ("agentTab", "run"), f"{name}: a kind needs an example path"
            continue
        literal = builder.example.split("{", 1)[0].split("?", 1)[0]  # the path; a query key may be a TS constant
        assert literal in studio[name], f"{name}: Studio's builder no longer builds {literal!r}; update its row"


def test_every_example_resolves_to_its_kind():
    for name, builder in links.BUILDERS.items():
        if builder.example is None:
            continue
        path = builder.example.format(id="a1", conversation="c1", run="r1", key="k1")
        parsed = links.parse(path)
        assert parsed.ref is not None and parsed.ref.kind == builder.kind, (name, path, parsed)


def test_every_kind_has_a_builder_and_a_path():
    assert {b.kind for b in links.BUILDERS.values() if b.kind} == set(links.KINDS)
    for kind in links.KINDS:
        ref = links.StudioRef(kind, "i1", agent_id="a1", workflow_id="w1", approval_key="k1")
        again = links.parse(links.canonical_path(ref))
        assert again.ref is not None and again.ref.kind == kind and again.ref.id == "i1", kind


# Fixed ids: parametrize ids must be the same in every xdist worker.
U = "3f2c9a1e-5b7d-4c68-9e41-0a6d2b8f7c13"
V = "b81d4e07-2a95-4f3c-8d60-71c5e9a3f2b4"


@pytest.mark.parametrize(
    ("link", "kind", "ident"),
    [
        (f"/datasets/{U}", "test_suite", U),
        (f"/test-suites/{U}", "test_suite", U),  # the renamed route: old and new links both resolve
        (f"https://studio.example.test/datasets/{U}", "test_suite", U),
        (f"/agents/{U}", "agent", U),
        (f"/agents/{U}/editor?step=tools", "agent", U),
        (f"/agents/{U}/chat/{V}?version=2", "agent_conversation", V),
        (f"/agents/{U}/tests?suite={V}", "test_suite", V),
        (f"/workflows/{U}", "workflow", U),
        (f"/workflows/{U}/schedules", "workflow", U),
        (f"/workflows/{U}/runs/{V}?collapsed=each", "workflow_run", V),
        (f"/workflows/{U}/tests?suite={V}&run={V}", "test_suite", V),
        (f"/traces?trace={U}&tab=events", "run", U),
        (f"/traces/{U}", "run", U),
        (f"/runs/{U}", "run", U),
        (f"/knowledge/{U}?tab=search", "knowledge_base", U),
        (f"/memory/{U}", "memory_store", U),
        (f"/mcp/{U}", "mcp_server", U),
        (f"/approvals?approval={U}:ask_1", "approval", U),
        (f"/architect?workflow={U}", "workflow", U),
        (f"/playground?agent={U}&conversation={V}", "agent_conversation", V),
        (f"/playground?agent={U}", "agent", U),
        (f"/agents/{U}%2Fx", "agent", f"{U}/x"),
    ],
)
def test_parse_recognises(link, kind, ident):
    parsed = links.parse(link)
    assert parsed.ref is not None, link
    assert (parsed.ref.kind, parsed.ref.id) == (kind, ident)


@pytest.mark.parametrize(
    "link",
    [
        "", "   ", "datasets", "hello world", "/", "/agents", "/agents/new", "/datasets", "/workflows/schedules",
        "/workflows/templates", "/workflows/import", "/mcp/browse", "/traces", "/traces/spans", "/settings?tab=members",
        "/approvals", "/threads?agent_id=x", f"/agents/{U}/nope", f"/datasets/{U}/extra", "mailto:a@b.c",
        f"ftp://studio.example.test/datasets/{U}", "x" * 3000,
    ],
)
def test_parse_refuses_what_is_no_resource_page(link):
    parsed = links.parse(link)
    assert parsed.ref is None and parsed.reason


def test_the_host_is_checked_against_the_studio_url_when_it_is_set():
    studio = "https://studio.example.test/"
    ok = links.parse(f"https://studio.example.test/datasets/{U}", studio)
    assert ok.ref is not None and ok.host_checked
    assert links.parse(f"/datasets/{U}", studio).ref is not None  # a bare path is Studio's
    other = links.parse(f"https://evil.example.test/datasets/{U}", studio)
    assert other.ref is None and "not this platform's Studio" in (other.reason or "")
    assert links.parse(f"https://STUDIO.example.test/agents/{U}", studio).ref is not None  # hosts are case-insensitive
    assert links.parse(f"https://studio.example.test:8443/agents/{U}", studio).ref is None  # another port is another host
    unchecked = links.parse(f"https://anything.example.test/datasets/{U}")
    assert unchecked.ref is not None and not unchecked.host_checked


def test_studio_under_a_base_path():
    studio = "https://example.test/studio"
    parsed = links.parse(f"https://example.test/studio/datasets/{U}", studio)
    assert parsed.ref is not None and parsed.ref.id == U
    assert links.parse(f"https://example.test/other/datasets/{U}", studio).ref is None
