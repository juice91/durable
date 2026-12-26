"""Authenticated tool catalog API tests."""

from eap_schemas.tools import TOOL_DECLARATIONS, UNSAFE_TOOL_IDS


def test_tool_catalog_requires_authentication(client) -> None:
    """The platform catalog is not exposed to anonymous callers."""
    response = client.get("/api/v1/tools")

    assert response.status_code == 401


def test_tool_catalog_defaults_to_all_tools_allowed(client, auth_header, monkeypatch) -> None:
    """An absent platform allowlist exposes every declaration as allowed."""
    monkeypatch.delenv("EAP_ALLOWED_TOOLS", raising=False)

    response = client.get("/api/v1/tools", headers=auth_header)

    assert response.status_code == 200
    body = response.json()
    # The kb source sync tools (kb.source.*, settings.connection.check, workflow.run.*) follow the original three.
    # `http.request` and `workflow.return` come last.
    assert [t["id"] for t in body[3:]] == [
        "kb.source.get", "settings.connection.check", "kb.source.sync", "kb.originals.move", "workflow.run.wait", "workflow.run.result",
        "http.request", "workflow.return", "feed.parse", "json.query", "workflow.history", "html.extract", "text.check", "atproto.richtext", "clock.sleep",
        "workflows.manage", "ui.suggest_replies", "operations.propose",
    ]
    sleep = next(t for t in body if t["id"] == "clock.sleep")
    assert (sleep["side_effect"], sleep["input_schema"]["properties"]) == (
        False, {"seconds": {"maximum": 120, "minimum": 1, "type": "integer"}})
    assert all(t["allowed"] for t in body[3:])
    # http.request_unsafe exists only while hosts are listed for it (test_http_unsafe_tool_api.py)
    monkeypatch.delenv("EAP_HTTP_UNSAFE_ALLOW_HOSTS", raising=False)
    assert {t["id"]: t["summary"] for t in body} == {
        i: d.summary for i, d in TOOL_DECLARATIONS.items() if i not in UNSAFE_TOOL_IDS}
    assert all(t["summary"] for t in body)
    assert {t["id"]: t["side_effect"] for t in body[3:]}["kb.source.sync"] is True
    assert body[:3] == [
        {
            "id": "clock.now",
            "title": "Current time",
            "description": TOOL_DECLARATIONS["clock.now"].description,
            "summary": TOOL_DECLARATIONS["clock.now"].summary,
            "integration": None,
            "side_effect": False,
            "external_idempotent": False,
            "input_schema": {
                "additionalProperties": False,
                "properties": {
                    "offset_minutes": {"default": 0, "maximum": 10080, "minimum": -10080, "type": "integer"},
                    "parts": {"default": False, "type": "boolean"},
                },
                "type": "object",
            },
            "allowed": True,
        },
        {
            "id": "tickets.create",
            "title": "Create ticket",
            "description": "Create a new ticket",
            "summary": TOOL_DECLARATIONS["tickets.create"].summary,
            "integration": None,
            "side_effect": True,
            "external_idempotent": True,
            "input_schema": {
                "additionalProperties": False,
                "properties": {
                    "body": {"type": "string"},
                    "title": {"type": "string"},
                },
                "required": ["title", "body"],
                "type": "object",
            },
            "allowed": True,
        },
        {
            "id": "secrets.request",
            "title": "Request a secret",
            "description": (
                "Ask the person for a credential. They type it into a masked card; you receive only a "
                "reference (secret:<name>) to pass as an argument, never the value"
            ),
            "summary": TOOL_DECLARATIONS["secrets.request"].summary,
            "integration": None,
            "side_effect": True,
            "external_idempotent": False,
            "input_schema": {
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string"},
                    "purpose": {"type": "string"},
                },
                "required": ["name", "purpose"],
                "type": "object",
            },
            "allowed": True,
        },
    ]


def test_the_catalog_names_the_service_of_an_integration_tool_and_of_no_other(client, auth_header) -> None:
    body = client.get("/api/v1/tools", headers=auth_header).json()
    assert {t["id"]: t["integration"] for t in body if t["integration"] is not None} == {"atproto.richtext": "Bluesky"}
    assert all("integration" in t for t in body)
    one = client.get("/api/v1/tools/atproto.richtext", headers=auth_header).json()
    assert (one["title"], one["integration"]) == ("Format Bluesky post: hashtags and links", "Bluesky")


def test_tool_detail_reflects_explicit_platform_allowlist(client, auth_header, monkeypatch) -> None:
    """A registered tool outside EAP_ALLOWED_TOOLS remains visible but is marked disallowed."""
    monkeypatch.setenv("EAP_ALLOWED_TOOLS", " clock.now, unknown.tool ")

    response = client.get("/api/v1/tools/tickets.create", headers=auth_header)

    assert response.status_code == 200
    assert response.json()["id"] == "tickets.create"
    assert response.json()["allowed"] is False


def test_unknown_tool_detail_returns_404(client, auth_header) -> None:
    """Catalog lookup distinguishes an unknown declaration from a disallowed tool."""
    response = client.get("/api/v1/tools/missing.tool", headers=auth_header)

    assert response.status_code == 404
    assert response.json() == {"detail": "Tool not found"}
