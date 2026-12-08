from eap_oauth_server import metadata

ISSUER = "https://durable.example.test/api/v1/mcp-oauth"
RESOURCE = "https://durable.example.test/api/v1/mcp"


def test_protected_resource_document():
    doc = metadata.protected_resource(RESOURCE, ISSUER)
    assert doc["resource"] == RESOURCE
    assert doc["authorization_servers"] == [ISSUER]
    assert doc["scopes_supported"] == ["architect"]
    assert doc["bearer_methods_supported"] == ["header"]


def test_authorization_server_document():
    doc = metadata.authorization_server(ISSUER)
    assert doc["issuer"] == ISSUER
    assert doc["authorization_endpoint"] == f"{ISSUER}/authorize"
    assert doc["token_endpoint"] == f"{ISSUER}/token"
    assert doc["revocation_endpoint"] == f"{ISSUER}/revoke"
    assert doc["response_types_supported"] == ["code"]
    assert doc["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert doc["token_endpoint_auth_methods_supported"] == ["none", "client_secret_post", "client_secret_basic"]
    assert doc["scopes_supported"] == ["architect"]
    assert doc["authorization_response_iss_parameter_supported"] is True
    assert "registration_endpoint" not in doc
