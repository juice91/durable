# eap-run-store

Run persistence package for the Enterprise Agent Platform.

## Run options

A run row's per-run options (request context, model, model settings, draft snapshot, client tools, pause-after-each-step)
are one object, `eap_schemas.run_options.RunOptions`. Every run-row creator (`create_run`, `create_turn`,
`create_workflow_run`, `create_eval_run`, `create_child_agent_run`, `create_child_workflow_run`, `create_eval_child_run`,
`create_eval_workflow_child_run`) takes `options=` and writes it through one mapping, `eap_run_store.run_options`
(`to_columns`, `from_columns`); `RunStore.run_options(tenant_id, run_id)` reads a run's. A derived-run creator called
without `options` gives the child `parent_options.for_child()`: the fields declared `inherit=True`, the others at their
defaults. A `runs` column that is not an option is listed in `NOT_OPTIONS` with its reason, and
`run_store_tests/test_run_options_columns.py` fails on a column that is neither. The recipe for a new option is in
apps/worker/README.md, "Changing a workflow".
