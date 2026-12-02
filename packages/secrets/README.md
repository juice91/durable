# eap-secrets

Platform-level security primitives with no web, database, agent or platform imports (enforced by
`lint-imports`), so both the API and the worker can use them.

## Encrypted secrets (`eap_secrets`)

AES-256-GCM with a platform key from the environment:

| Variable | Meaning |
|---|---|
| `EAP_SECRETS_KEY` | Current key: base64 of exactly 32 random bytes. New secrets are sealed with it. |
| `EAP_SECRETS_OLD_KEYS` | Optional, comma-separated earlier keys, used only to decrypt older secrets. |

Generate a key (never commit it):

```
python -c 'import base64,os; print(base64.b64encode(os.urandom(32)).decode())'
```

Each ciphertext is stored with its `key_id` (a SHA-256 fingerprint of the key, not the key), so a
rotation is: new key in `EAP_SECRETS_KEY`, previous key appended to `EAP_SECRETS_OLD_KEYS`. Callers
pass a `context` (for MCP headers: `tenant/server/header`) as associated data, so a ciphertext moved
to another row or tenant does not decrypt. `load_keyring()` raises `SecretsKeyMissing` (with the
generation command) when the key is unset and `SecretsKeyInvalid` when it is malformed; no error
message ever contains key material or plaintext.

The API validates the key at startup (malformed: startup fails; unset: a warning, and any request
that stores or uses header secrets answers 503 with the message above).

## Sensitive names and redaction (`eap_secrets.sensitive`, `eap_secrets.redaction`)

One rule and one path; do not write another list or another cut.

- `is_sensitive_key(name)`: whether a header or field name carries a credential. Used for a workflow tool step's
  recorded headers, the run values and source configs the `platform.*` read tools return, and (from the same list,
  `SENSITIVE_NAMES`, with word boundaries so `input_tokens` stays a count) by telemetry in `eap_observability`.
  Add a name there.
- `mask_stored_value(value)`: a stored run value as it may be shown. Masks by name at any depth, parses JSON held
  in a string (run input and output are text columns) and masks secret references.
- `result_content(result, variants)`: an MCP tool result, secret values scrubbed, at most `MAX_RESULT_CHARS`
  characters; the worker and the API's direct tool run share it.
- `cut_redacted(text, variants, limit)`: redact and cut with no part of a secret left at the cut (MCP results,
  http.request text bodies).
- `mask_log_text(text, mask)`: log lines and command-line flags; masks the value beside a credential name
  (`name=value`, `name: value`, `--name value`) and after "bearer". Used by the managed MCP server log tail and by
  the runtime adapter, which may import no platform code and so carries an identical copy of `sensitive.py`
  (`eap_mcp_runtime/sensitive.py`; a test in `apps/api` fails when the two differ).

## Outbound policy (`eap_secrets.outbound`)

The SSRF guard for tenant-supplied URLs (MCP servers):

- `OutboundPolicy.check(url)` at registration: https only, no credentials in the URL, at most 2048
  characters, and every resolved address must be public (private, loopback, link-local, multicast,
  CGNAT, unspecified, reserved and other non-global ranges are refused, for IPv4 and IPv6, including
  IPv4-mapped, 6to4 and NAT64 forms).
- `OutboundPolicy.http_client()` / `.httpx_client_factory` for the connection: re-checks the URL on
  every request and re-resolves and re-checks the host on every new connection, then connects to the
  checked address (DNS rebinding cannot swap it). Proxy environment variables are ignored and
  redirects are not followed.
- `EAP_MCP_DEV_ALLOW_HOSTS` (comma-separated exact hosts): those hosts may use http and private
  addresses. Local development and tests only: credentials sent to those hosts over http travel in
  plaintext, and the private-address guard is bypassed for them. The API and the worker log a warning at
  start when the list is not empty (`log_dev_allow_hosts_warning`), and do not refuse to start.

- `OutboundPolicy.for_listed_hosts(entries)`: the reach of the tool
  [`http.request_unsafe`](../../docs/tools/http-request-unsafe.md), from `EAP_HTTP_UNSAFE_ALLOW_HOSTS`: only the
  listed `host` / `host:port` entries, over http or https, private addresses included. Credentials sent over http are
  plaintext. `log_unsafe_hosts_warning` is its start-up warning.

Refusals raise `OutboundBlocked` with a stable `code` (`url_scheme_not_allowed`, `url_credentials`,
`url_too_long`, `url_invalid`, `url_host_missing`, `host_unresolvable`, `address_blocked` plus
`address_class`).

Tests: `uv run pytest -q packages/secrets`.
