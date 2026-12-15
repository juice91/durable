# `http.request_unsafe`

`http.request_unsafe` is [`http.request`](http-request.md) for **internal services the operator lists**, for example a
test ERP in the same cluster: it may use plain http and reach private addresses, but only for those hosts. It is meant
for development and test deployments. Anything public belongs to `http.request`, which stays https only and refuses
private addresses.

## Availability

The tool exists only while `EAP_HTTP_UNSAFE_ALLOW_HOSTS` is set on the API and the worker. It is unset by default, and
then the tool is not in the tool catalog or the Architect's options, a direct run of it answers 404, publishing an
agent or a workflow that names it is refused, and a run of an already published version fails (`tool_not_allowed`).
When the deployment sets `EAP_ALLOWED_TOOLS`, the tool must be listed there too.

```sh
EAP_HTTP_UNSAFE_ALLOW_HOSTS=erp.test.svc.cluster.local:8069,10.0.4.12
```

Entries are exact host names or IP literals, comma-separated. `host:port` allows that port only (an IPv6 literal with
a port is written `[fd00::7]:8069`); an entry without a port allows every port. There are no wildcards, and a
malformed entry stops the API and the worker at start. Both log a warning naming the list.

**The risk.** What goes to a listed host over http, a stored secret included, travels in plaintext and can be read by
anything on the network path. The private-address guard does not apply to listed hosts: an editor can make the
platform call whatever answers there. List only test services on a network you trust, one port where you can, and never
a metadata or cluster control address. Network policies of the cluster still apply to the worker.

`EAP_MCP_DEV_ALLOW_HOSTS` is a different list: it is for MCP servers in development, and this tool does not read it.

## Arguments, result and secrets

Everything is as in [`http.request`](http-request.md): the arguments, the result, `drop_response_paths`, the reducers,
`body_from_url`, secret references and their redaction, the side-effect ledger and
[a lost answer](http-request.md#when-the-answer-is-lost). What differs:

| | |
| --- | --- |
| URL | `http://` or `https://`, on a listed host. Also true of `body_from_url.url` and of every redirect hop |
| Anything else | `{"error": {"code": "host_not_allowed"}}`, nothing is sent. A URL the policy cannot accept at all (another scheme, credentials in the URL) is `outbound_blocked` |
| Redirects | followed only with `max_redirects`; another host or port still needs `redirect_allowed_hosts`, **and** the list. A hop from https down to http counts as another host: the credentials stay behind. A redirect off the list answers the redirect's status with `host_not_allowed` |
| `extract_html` | still needs an https `base_url`; on an http page set `extract_html.base_url`, or read `text` |

## Gating

- **In an agent run every call waits for a person's approval**, whether or not it names a secret, `GET` included, and
  whatever the spec's `approvals` says.
- **In a workflow tool step** there is no approval at run time. Publishing such a workflow adds the warning
  `unsafe_tool`, naming the step: the person publishing reviews the URL and the secrets.

```json
{"id": "order", "type": "tool", "tool_id": "http.request_unsafe",
 "input": {"method": "POST", "url": "http://erp.test.svc.cluster.local:8069/api/orders",
           "headers": {"Authorization": "Bearer secret:erp-test-key"}, "json": {"name": "test"}}}
```
