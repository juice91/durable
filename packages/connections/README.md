# eap-connections

`eap_connections` knows how to call an outside service through a connection: the auth modes, the shipped service
definitions and where a credential may be sent. It is pure: it opens no connection, logs nothing and imports no
platform package (Pydantic and PyYAML only).

```python
from eap_connections import attach, check_conflict, request_url, resolve_target

target = resolve_target(service, kind, base_url, config)      # the connection row plus its definition
url = request_url(target, path, url)                          # a path below the base URL, or an allowed host
added = attach(target.auth, credentials, target.optional)     # headers, query pairs and the values to mask
check_conflict(added, step_headers, step_query_names)
```

- **Modes** (`MODES`, the only list of names): a step can use `none`, `api_token` and `basic` (`STEP_MODES`).
  `oauth2_client_credentials` is used by knowledge-base source sync only.
- **Hosts** (`request_url`, `host_allowed`): https only, an entry is `host` (port 443) or `host:port`, and anything a
  client could read in a second way is refused (user info, a backslash, whitespace, a trailing dot, non-ASCII in the
  host, `..` at any depth of percent encoding). A redirect hop is checked with `host_allowed`.
- **Definitions** (`services/*.yaml`, `definitions()`): a connection may narrow a definition's `allowed_hosts`, never
  widen them; only a definition with `own_base_url` takes a connection's base URL. `custom`, and a service without a
  file, take everything from the connection.
- **Refusals** are `ConnectionConfigError` with a stable `code` and fixed text. No error, `repr` or log carries a
  credential or any other input.
