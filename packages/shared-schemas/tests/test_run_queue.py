"""The run queue's contract: one partitioned queue, keyed by tenant, never without a key."""

import pytest

from eap_schemas.run_queue import (
    LEGACY_RUN_QUEUE_NAME,
    RUN_QUEUE_NAME,
    run_queue_partition_key,
    run_queue_target,
)


def test_a_partitioned_queue_has_a_new_name_and_the_old_one_is_kept_for_draining():
    assert RUN_QUEUE_NAME == "eap-agent-runs-fair"
    assert LEGACY_RUN_QUEUE_NAME == "eap-agent-runs"


def test_the_target_names_the_queue_and_the_tenant_partition():
    assert run_queue_target("t_acme") == {"queue_name": RUN_QUEUE_NAME, "queue_partition_key": "t_acme"}


@pytest.mark.parametrize("tenant_id", [None, "", "   ", 42])
def test_a_missing_tenant_fails_loudly(tenant_id):
    # DBOS accepts such an enqueue and then never dequeues it, so the error has to come from here.
    with pytest.raises(ValueError, match="tenant"):
        run_queue_partition_key(tenant_id)
