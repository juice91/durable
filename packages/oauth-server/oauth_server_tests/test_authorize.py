from eap_oauth_server.authorize import AuthorizeParams, client_cap, validate

RESOURCE = "https://durable.example.test/api/v1/mcp"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
REDIRECT = "https://chat.example.test/cb"
CAP = frozenset({"mcp", "architect"})


def params(**over) -> AuthorizeParams:
    base = {
        "response_type": "code",
        "client_id": "client-1",
        "redirect_uri": REDIRECT,
        "state": "s-1",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "scope": None,
        "resource": RESOURCE,
    }
    base.update(over)
    return AuthorizeParams(**base)


def check(p: AuthorizeParams, **over):
    kwargs = {
        "client_redirect_uris": (REDIRECT,),
        "client_allowed_scopes": frozenset({"mcp", "architect"}),
        "operator_cap": CAP,
        "expected_resource": RESOURCE,
        "loopback_allowed": False,
    }
    kwargs.update(over)
    return validate(p, **kwargs)


def test_a_valid_request_defaults_to_the_architect_scope():
    d = check(params())
    assert d.ok and d.error is None and d.scopes == frozenset({"architect"})


def test_an_unregistered_redirect_is_not_redirectable():
    d = check(params(redirect_uri="https://evil.example.test/cb"))
    assert not d.ok and d.redirectable is False and d.error == "invalid_request"


def test_an_unknown_client_has_no_redirect_uris_and_is_not_redirectable():
    d = check(params(), client_redirect_uris=())
    assert not d.ok and d.redirectable is False


def test_plain_challenge_method_is_refused_and_redirectable():
    d = check(params(code_challenge_method="plain"))
    assert not d.ok and d.error == "invalid_request" and d.redirectable is True


def test_a_missing_or_malformed_challenge_is_refused():
    assert check(params(code_challenge=None)).error == "invalid_request"
    assert check(params(code_challenge="short")).error == "invalid_request"


def test_response_type_other_than_code_is_refused():
    d = check(params(response_type="token"))
    assert d.error == "unsupported_response_type" and d.redirectable is True


def test_a_resource_off_by_a_trailing_slash_is_invalid_target():
    d = check(params(resource=RESOURCE + "/"))
    assert d.error == "invalid_target" and d.redirectable is True


def test_a_missing_resource_is_invalid_target():
    assert check(params(resource=None)).error == "invalid_target"


def test_a_scope_beyond_the_operator_cap_is_invalid_scope():
    d = check(params(scope="architect manage"), client_allowed_scopes=frozenset({"mcp", "architect", "manage"}))
    assert d.error == "invalid_scope" and d.redirectable is True


def test_a_scope_beyond_the_clients_allowed_scopes_is_invalid_scope():
    d = check(params(scope="mcp"), client_allowed_scopes=frozenset({"architect"}))
    assert d.error == "invalid_scope"


def test_a_scope_inside_both_is_granted():
    d = check(params(scope="architect"))
    assert d.ok and d.scopes == frozenset({"architect"})


def test_loopback_redirect_needs_the_client_flag():
    uri = "http://localhost:1234/cb"
    assert check(params(redirect_uri=uri), client_redirect_uris=(uri,), loopback_allowed=False).redirectable is False
    d = check(params(redirect_uri=uri), client_redirect_uris=(uri,), loopback_allowed=True)
    assert d.ok


def test_127_0_0_1_is_loopback_too():
    uri = "http://127.0.0.1:9/cb"
    assert check(params(redirect_uri=uri), client_redirect_uris=(uri,), loopback_allowed=True).ok


def test_plain_http_outside_loopback_is_never_redirectable():
    uri = "http://chat.example.test/cb"
    d = check(params(redirect_uri=uri), client_redirect_uris=(uri,), loopback_allowed=True)
    assert not d.ok and d.redirectable is False


def test_a_redirect_with_a_fragment_is_not_redirectable():
    uri = "https://chat.example.test/cb#frag"
    assert check(params(redirect_uri=uri), client_redirect_uris=(uri,)).redirectable is False


def test_cap_scopes_helper_intersects():
    from eap_oauth_server.authorize import cap_scopes

    assert cap_scopes(frozenset({"mcp", "architect", "manage"}), CAP) == frozenset({"mcp", "architect"})


def test_a_clients_cap_is_its_scopes_and_always_mcp():
    assert client_cap(frozenset({"architect"})) == {"architect", "mcp"}
    assert client_cap(frozenset({"mcp"})) == {"mcp"}
