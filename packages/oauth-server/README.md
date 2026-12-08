# eap-oauth-server

The protocol rules of the platform's MCP OAuth authorization server (design:
an internal design note). Standard library and pydantic only: no I/O, no web, no
database. The service in `eap_api` and the identity plug-in `eap_iam_oauthgrant` call it.

| Module | What |
|---|---|
| `pkce` | PKCE S256 verification (RFC 7636) |
| `tokens` | `eat_` access and `ert_` refresh token shapes, SHA-256 hex |
| `user_code` | the short code a person types into Studio: alphabet, display, normalise, hash |
| `metadata` | RFC 9728 and RFC 8414 documents |
| `errors` | RFC 6749 error bodies from a fixed catalogue |
| `authorize` | validation of an authorization request, the operator cap |
