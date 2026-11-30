# Authoring workflows

Conventions for writing a workflow definition. The Architect follows them and the publish check
reports deviations.

## Reuse another workflow

A `workflow` step runs a published workflow as a child run, so a piece of work has one definition. Its id is a noun or
verb like any other step (`collect`, `post_card`). Pin `version` when the parent must not follow new versions. See
[Sub-workflows](sub-workflows.md) for version pinning, failure mapping and permissions.

## Secrets in a step

Write a secret reference (`secret:<name>`) in the step's `input` itself. A reference that arrives through `$ref` or a
`$template` placeholder (run input, a step's output, a loop item) is passed on as text and never replaced by the
secret. See [How a tool call is guarded](../tools/guarded-tool-calls.md#where-a-reference-resolves).

## Step naming

Step ids follow one convention, so workflows read the same everywhere:

| Step | Id | Examples |
|---|---|---|
| `branch` | `<subject>_gate` | `check_gate`, `login_gate`, `richtext_gate` |
| `workflow.return` tool step | `ret_<reason>` | `ret_posted`, `ret_dry`, `ret_check_failed` |
| every other step | a snake_case noun or verb that says what the step does | `fetch_rss`, `pick`, `write`, `check`, `post_thumb` |

No step id is longer than 40 characters. The rules apply at every depth: loop and `foreach` bodies
included, and the branches of a `parallel` step.

Publishing a workflow checks the ids. Each id that breaks the convention produces one
`step_id_convention` warning with the suggested name, for example `gate_check` on a branch suggests
`check_gate` and `r_posted` on a return suggests `ret_posted`. It is only a warning: the version is
published, and the warning appears wherever publish warnings do (the publish response's `warnings`,
the Architect's publish card and Studio). To adopt a suggestion, rename the step and update the
`next`, `default`, `start` and `$ref` paths that name it, then publish again.

## Waiting

A wait of minutes to days, or until a time, is a [`sleep` step](sleep.md): it survives restarts, holds no worker and
ends when the run is cancelled. The `clock.sleep` tool (1 to 120 seconds) is only for a short pause inside a step, such
as pacing calls. A wait for a person is an `approval` or `input` step; its deadline, what happens when it passes and
the run's own deadline are in [Deadlines and timeouts](deadlines.md).
