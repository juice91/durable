# eap-workflow-import

`eap_workflow_import` converts an n8n workflow (JSON) or a Dify app (YAML DSL) into Architect-format drafts and a
conversion report. It is pure: bytes and an allowlist go in, an `ImportBundle` comes out. It writes nothing, opens no
connection and logs nothing, and depends only on `eap_schemas`, Pydantic and PyYAML.

```python
from eap_workflow_import import ImportRejected, convert

bundle = convert(content, file_name="flow.json", allowlist=allowlist)
bundle.workflows, bundle.agents, bundle.suggested, bundle.report
```

- A file is untrusted input: size, depth and node count are bounded, YAML uses the safe loader without aliases, and a
  refusal is `ImportRejected` with one of `ERROR_CODES`, never with text of the file.
- Credential blocks, pinned and execution data, instance ids, webhook paths and notes are dropped.
  A literal secret becomes a `secret:import-...` reference that a person must fill in.
- An e-mail address in a node becomes a workflow input that the step reads; the bundle holds the address only where
  `email_defaults` asks for it as that input's default. In prose it is removed.
- `convert_with_findings(...)` also answers `Findings`: the literal secrets (with their values, which are never part of
  the bundle or a `repr`) and the addresses. `secret_names={key: name}` makes the draft refer to a name a person chose.
- Expressions are never evaluated. A path reference becomes `$ref` or `$template`; anything else is an open item
  (a `todo` step, which publishing refuses).
- The same bytes give the same bundle.

The format the drafts are in: [docs/architect-format.md](../../docs/architect-format.md).
