# eap-iam-oauthgrant

Identity plug-in (`eap.iam.identity`, name `oauthgrant`): turns an MCP OAuth access token `eat_...` into the principal of
the **backing tenant API key** of the grant the token belongs to (design:
an internal design note, section 6.6; operator guide: `docs/mcp-control.md`).

- It answers only for the MCP control mount (`request.action == mcp.read`) and only while `EAP_MCP_OAUTH_ENABLED` is on;
  for every other request, credential or route it answers None, so a token is not recognised anywhere else.
- It can only deny: an unknown, expired or revoked token, a revoked or expired grant or backing key, a disabled client, or
  a person who is no longer a member with at least the editor role is a 401 (`invalid token`); a membership source that
  fails is a 503 (fail closed). The roles are cached for 60 seconds.
- The principal is the key's own (`kind="api_key"`, `subject` the key id, `provider="oauthgrant"`), with its scopes narrowed
  to `EAP_MCP_OAUTH_MAX_SCOPES` on every request, and `extra["oauth_grant"]`, `extra["oauth_client"]` and
  `extra["consented_by"]`.
- It is part of the identity chain whenever it is installed and `EAP_MCP_OAUTH_ENABLED` is on, whatever `EAP_IAM_IDENTITY`
  lists, and is asked first (it recognises only `eat_` tokens).
