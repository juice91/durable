"""MCP OAuth storage (0067_mcp_oauth): clients, requests, grants with backing keys, codes, tokens."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_run_store import (
    ApiKeyLimitExceeded,
    ApiKeyStore,
    McpOAuthStore,
    RefreshReplay,
    RequestNotClaimable,
    TooManyGrants,
    UserCodeCollision,
)
from eap_run_store.audit import AuditEntry

# The API-key store checks a backing key's expiry against the real clock, not the caller's `now`, so `now` starts in the
# real present: a pinned date would run out. Whole minutes keep the expected times exact.
NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)
SCOPES = ["mcp", "architect"]


@pytest.fixture
def store(engine):
    return McpOAuthStore(engine)


@pytest.fixture
def keys(engine):
    return ApiKeyStore(engine)


@pytest.fixture
def tenant(engine):
    t = f"test_tenant_{uuid4().hex[:8]}"
    yield t
    with engine.begin() as conn:
        for table in ("mcp_oauth_tokens", "mcp_oauth_codes", "mcp_oauth_grants", "api_keys", "audit_log"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": t})


@pytest.fixture
def client(store, engine):
    record = store.create_client(
        name="Chat", redirect_uris=["https://chat.example.test/cb"], auth_method="none", client_secret_hash=None,
        allowed_scopes=["architect"],
    )
    yield record
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM mcp_oauth_requests WHERE client_id = :c"), {"c": record.id})
        conn.execute(text("DELETE FROM mcp_oauth_grants WHERE client_id = :c"), {"c": record.id})
        conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": record.id})


def new_request(store, client, *, code_hash=None, now=NOW, ttl=600):
    return store.create_request(
        client_id=client.id, redirect_uri="https://chat.example.test/cb", state="s", code_challenge="c" * 43,
        resource="https://durable.example.test/api/v1/mcp", scopes=["architect"],
        user_code_hash=code_hash or uuid4().hex + uuid4().hex, poll_secret_hash="p" * 64, browser_binding_hash=None,
        expires_at=now + timedelta(seconds=ttl), now=now,
    )


def approve(store, keys, tenant, request_id, *, code_hash=None, now=NOW, max_grants=200, scopes=SCOPES, audit=None):
    grant = _approve(store, keys, tenant, request_id, now=now, max_grants=max_grants, scopes=scopes, audit=audit)
    if code_hash is not None:
        assert store.issue_code_for_request(request_id, code_hash, now + timedelta(seconds=60))
    return grant


def _approve(store, keys, tenant, request_id, *, now, max_grants, scopes, audit):
    return store.approve_with_grant(
        request_id=request_id, tenant_id=tenant, subject="alice", display_name="Alice", scopes=scopes,
        grant_expires_at=now + timedelta(days=90), consent={"client_name": "Chat"}, key_store=keys,
        key_name="Chat (Alice)", now=now, max_grants=max_grants, audit=audit,
    )


# ------------------------------------------------------------------------------------------------- clients


def test_a_client_is_created_listed_and_disabled(store, client):
    assert store.get_client(client.id).redirect_uris == ("https://chat.example.test/cb",)
    assert client.id in [c.id for c in store.list_clients()]
    assert store.update_client(client.id, enabled=False).enabled is False
    assert store.get_client("missing") is None and store.update_client("missing", enabled=True) is None


def test_a_client_is_edited_without_touching_its_id_secret_or_authentication(store, engine):
    made = store.create_client(
        name="Server", redirect_uris=["https://a.example.test/cb"], auth_method="client_secret_post",
        client_secret_hash="s" * 64, allowed_scopes=["architect"],
    )
    try:
        after = store.update_client(
            made.id, name="  Server 2 ", allowed_scopes=["mcp", "architect", "mcp"],
            redirect_uris=["https://b.example.test/cb", "https://b.example.test/cb", "https://c.example.test/cb"],
        )
        assert after == store.get_client(made.id)
        assert after.name == "Server 2" and after.allowed_scopes == {"mcp", "architect"}
        assert after.redirect_uris == ("https://b.example.test/cb", "https://c.example.test/cb")
        assert (after.id, after.token_endpoint_auth_method, after.client_secret_hash) == (made.id, "client_secret_post", "s" * 64)
        assert after.enabled is True and after.updated_at > made.updated_at
        # A field that is not given stays as it was.
        renamed = store.update_client(made.id, name="Server 3")
        assert renamed.redirect_uris == after.redirect_uris and renamed.allowed_scopes == after.allowed_scopes
        assert store.update_client("missing", name="x") is None
        for bad in ({"name": "  "}, {"redirect_uris": []}, {"allowed_scopes": []}):
            with pytest.raises(ValueError):
                store.update_client(made.id, **bad)
        assert store.get_client(made.id) == renamed
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": made.id})


def test_the_edit_and_its_audit_rows_are_one_transaction(store, client, tenant, engine):
    def entries(before, after):
        return [AuditEntry(
            tenant_id=tenant, actor_kind="user", actor_subject="root", action="mcp.oauth.client.update", outcome="success",
            resource_kind="oauth_client", resource_id=after.id,
            detail={
                "client": after.id, "changed": "redirect_uris", "previous_redirect_uris": " ".join(before.redirect_uris),
                "redirect_uris": " ".join(after.redirect_uris),
            },
        )]

    long_uris = [f"https://chat.example.test/{n}/{'p' * 100}" for n in range(10)]
    store.update_client(client.id, redirect_uris=long_uris, audit=entries)
    with engine.connect() as conn:
        (detail,) = conn.execute(text("SELECT detail FROM audit_log WHERE tenant_id = :t"), {"t": tenant}).one()
    assert detail["previous_redirect_uris"] == "https://chat.example.test/cb"
    assert detail["redirect_uris"] == " ".join(long_uris)  # the whole list, not cut at the usual 200 characters
    assert detail["changed"] == "redirect_uris"

    def broken(before, after):
        raise RuntimeError("no audit")

    with pytest.raises(RuntimeError):
        store.update_client(client.id, name="Renamed", audit=broken)
    assert store.get_client(client.id).name == "Chat"


def test_deleting_a_client_ends_its_connections_in_every_tenant_and_hides_it(store, keys, client, tenant, engine):
    other = f"test_tenant_{uuid4().hex[:8]}"
    try:
        mine = approve(store, keys, tenant, new_request(store, client))
        theirs = approve(store, keys, other, new_request(store, client))
        gone_already = approve(store, keys, tenant, new_request(store, client))
        store.revoke_grant(tenant, gone_already.id, "alice", "revoked by its owner", NOW)
        pending = new_request(store, client)
        store.issue_tokens(
            tenant_id=other, grant_id=theirs.id, resource="r", access_hash="a1" * 32,
            access_expires_at=NOW + timedelta(minutes=15), refresh_hash="r1" * 32, refresh_expires_at=NOW + timedelta(days=1),
        )
        assert store.count_active_grants_by_client(NOW)[client.id] == 2

        seen = []

        def entries(deleted, ended):
            seen.append((deleted.id, sorted(g.id for g in ended), {g.revoke_reason for g in ended}))
            return []

        ended = store.delete_client(client.id, revoked_by="root", reason="its client was deleted", now=NOW, audit=entries)

        assert sorted(g.id for g in ended) == sorted([mine.id, theirs.id])
        assert seen == [(client.id, sorted([mine.id, theirs.id]), {"its client was deleted"})]
        for grant, owner in ((mine, tenant), (theirs, other)):
            assert store.get_grant(owner, grant.id).revoked_at == NOW
            assert keys.get(owner, grant.backing_key_id).revoked_at is not None
        assert store.lookup_access("a1" * 32, NOW) is None
        assert store.get_grant(tenant, gone_already.id).revoke_reason == "revoked by its owner"
        assert store.get_request(pending).status == "expired"
        assert client.id not in store.count_active_grants_by_client(NOW)
        # Gone for every read and change; its name stays for the history of the connections it had.
        assert store.get_client(client.id) is None and client.id not in [c.id for c in store.list_clients()]
        assert client.id in [c.id for c in store.list_clients(include_deleted=True)]
        assert store.update_client(client.id, enabled=True) is None
        assert store.delete_client(client.id, revoked_by="root", reason="x", now=NOW) is None
        with engine.connect() as conn:
            row = conn.execute(text("SELECT enabled, deleted_at FROM mcp_oauth_clients WHERE id = :c"), {"c": client.id}).one()
        # Disabled too, so a release without `deleted_at` (during a rollout) refuses it as well.
        assert row.enabled is False and row.deleted_at == NOW
    finally:
        with engine.begin() as conn:
            for table in ("mcp_oauth_tokens", "mcp_oauth_codes", "mcp_oauth_grants", "api_keys"):
                conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": other})


def test_a_delete_whose_audit_fails_deletes_nothing(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))

    def broken(deleted, ended):
        raise RuntimeError("no audit")

    with pytest.raises(RuntimeError):
        store.delete_client(client.id, revoked_by="root", reason="x", now=NOW, audit=broken)
    assert store.get_client(client.id).enabled is True
    assert store.get_grant(tenant, grant.id).revoked_at is None


def test_a_confidential_client_needs_a_secret_hash_and_a_public_one_has_none(store):
    with pytest.raises(Exception):
        store.create_client(
            name="x", redirect_uris=["https://x.example.test/cb"], auth_method="client_secret_post",
            client_secret_hash=None, allowed_scopes=["architect"],
        )
    with pytest.raises(ValueError):
        store.create_client(
            name="x", redirect_uris=["https://x.example.test/cb"], auth_method="bogus", client_secret_hash=None,
            allowed_scopes=["architect"],
        )


# ------------------------------------------------------------------------------------------------- requests


def test_a_pending_request_is_found_by_its_code_hash_until_it_expires(store, client):
    request_id = new_request(store, client, code_hash="h1" * 32)
    assert store.find_pending_by_code_hash("h1" * 32, NOW).id == request_id
    assert store.find_pending_by_code_hash("h1" * 32, NOW + timedelta(minutes=11)) is None
    assert store.find_pending_by_code_hash("zz" * 32, NOW) is None


def test_two_live_pending_requests_cannot_share_a_code_but_an_expired_one_releases_it(store, client):
    new_request(store, client, code_hash="h2" * 32)
    with pytest.raises(UserCodeCollision):
        new_request(store, client, code_hash="h2" * 32)
    later = NOW + timedelta(minutes=11)
    second = new_request(store, client, code_hash="h2" * 32, now=later)
    assert store.find_pending_by_code_hash("h2" * 32, later).id == second


def test_ten_wrong_codes_against_one_request_expire_it(store, client):
    request_id = new_request(store, client)
    counts = [store.count_wrong_attempt(request_id, NOW) for _ in range(10)]
    assert counts == list(range(1, 11))
    assert store.get_request(request_id).status == "expired"
    assert store.count_wrong_attempt("missing", NOW) == 0


def test_deny_is_for_pending_requests_only(store, client):
    request_id = new_request(store, client)
    assert store.deny_request(request_id, NOW) is True
    assert store.deny_request(request_id, NOW) is False
    assert store.get_request(request_id).status == "denied"


# ------------------------------------------------------------------------------------------------- grants


def test_approval_creates_one_grant_one_backing_key_and_the_popup_gets_one_code(store, keys, client, tenant, engine):
    request_id = new_request(store, client)
    grant = approve(store, keys, tenant, request_id, code_hash="c1" * 32)
    assert grant.tenant_id == tenant and grant.scopes == frozenset(SCOPES) and grant.revoked_at is None
    key = keys.get(tenant, grant.backing_key_id)
    assert key.oauth_grant_id == grant.id and set(key.scopes) == set(SCOPES)
    assert key.expires_at == grant.expires_at and key.created_by == "alice"
    request = store.get_request(request_id)
    assert (request.status, request.grant_id, request.tenant_id, request.subject) == ("approved", grant.id, tenant, "alice")
    assert store.redeem_code("c1" * 32, NOW).grant_id == grant.id
    # A code is made only for the approved request that polls; a second one replaces an unredeemed one and none is made
    # once a code was redeemed.
    assert store.issue_code_for_request(request_id, "c9" * 32, NOW + timedelta(seconds=60)) is False
    # The grant record has no secret of the key to show.
    assert not hasattr(grant, "key") and "pos_" not in repr(grant)


def test_a_second_approval_of_the_same_request_creates_nothing(store, keys, client, tenant, engine):
    request_id = new_request(store, client)
    approve(store, keys, tenant, request_id)
    with pytest.raises(RequestNotClaimable) as refused:
        approve(store, keys, tenant, request_id)
    assert refused.value.code == "request_already_decided"
    assert len(store.list_grants(tenant)) == 1 and len(keys.list(tenant)) == 1


def test_approval_after_expiry_creates_nothing(store, keys, client, tenant):
    request_id = new_request(store, client)
    with pytest.raises(RequestNotClaimable) as refused:
        approve(store, keys, tenant, request_id, now=NOW + timedelta(minutes=11))
    assert refused.value.code == "request_not_found"
    assert store.list_grants(tenant) == [] and keys.list(tenant) == []
    with pytest.raises(RequestNotClaimable) as unknown:
        approve(store, keys, tenant, "missing")
    assert unknown.value.code == "request_not_found"


def test_the_grant_cap_refuses_and_leaves_the_request_pending(store, keys, client, tenant):
    approve(store, keys, tenant, new_request(store, client))
    request_id = new_request(store, client)
    with pytest.raises(TooManyGrants):
        approve(store, keys, tenant, request_id, max_grants=1)
    assert store.get_request(request_id).status == "pending"


def test_the_audit_row_commits_with_the_grant_or_not_at_all(store, keys, client, tenant, engine):
    def entry(grant):
        return AuditEntry(
            tenant_id=tenant, actor_kind="user", actor_subject="alice", action="mcp.oauth.consent.granted",
            outcome="success", resource_kind="oauth_grant", resource_id=grant.id,
        )

    grant = approve(store, keys, tenant, new_request(store, client), audit=entry)
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT resource_id FROM audit_log WHERE tenant_id = :t AND action = 'mcp.oauth.consent.granted'"),
            {"t": tenant},
        ).all()
    assert [r[0] for r in rows] == [grant.id]
    losing = new_request(store, client)
    approve(store, keys, tenant, losing)
    with pytest.raises(RequestNotClaimable):
        approve(store, keys, tenant, losing, audit=entry)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM audit_log WHERE tenant_id = :t"), {"t": tenant}).scalar_one() == 1


def test_backing_keys_do_not_count_against_the_tenant_key_cap(store, keys, client, tenant):
    for i in range(100):
        keys.create(tenant, name=f"k{i}", created_by="alice")
    with pytest.raises(ApiKeyLimitExceeded):
        keys.create(tenant, name="one too many", created_by="alice")
    grant = approve(store, keys, tenant, new_request(store, client))
    assert grant.backing_key_id
    with pytest.raises(ApiKeyLimitExceeded):
        keys.create(tenant, name="still too many", created_by="alice")


def test_a_backing_key_that_would_carry_a_forbidden_scope_or_no_expiry_is_refused(keys, tenant, engine):
    with pytest.raises(ValueError):
        keys.create(tenant, name="x", created_by="a", scopes=["architect"], oauth_grant_id="og_x")  # no expiry
    expires = datetime.now(timezone.utc) + timedelta(days=1)
    for scope in ("approvals:own", "publish", "agui:run", "otlp"):
        with pytest.raises(ValueError):
            keys.create(tenant, name="x", created_by="a", scopes=["mcp", scope], expires_at=expires, oauth_grant_id="og_x")
    assert keys.create(tenant, name="x", created_by="a", scopes=["mcp", "architect"], expires_at=expires,
                       oauth_grant_id="og_x").record.oauth_grant_id == "og_x"


def test_an_ordinary_key_is_listed_without_a_grant(keys, tenant):
    keys.create(tenant, name="plain", created_by="a")
    assert keys.list(tenant)[0].oauth_grant_id is None


def test_a_grant_lists_the_backing_keys_last_use(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    assert store.get_grant(tenant, grant.id).last_used_at is None
    assert keys.touch_last_used(grant.backing_key_id) is not None
    assert store.get_grant(tenant, grant.id).last_used_at is not None
    assert store.list_grants(tenant)[0].last_used_at is not None
    assert store.list_grants(tenant, key_id=grant.backing_key_id)[0].id == grant.id
    assert store.list_grants(tenant, subject="bob") == []


def test_grants_are_tenant_scoped(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    assert store.get_grant("another-tenant", grant.id) is None
    assert store.list_grants("another-tenant") == []
    assert store.revoke_grant("another-tenant", grant.id, "mallory", None, NOW) is None
    assert store.get_grant(tenant, grant.id).revoked_at is None


def test_revoking_a_grant_revokes_its_backing_key_and_both_tokens(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    store.issue_tokens(
        tenant_id=tenant, grant_id=grant.id, resource="r", access_hash="a" * 64,
        access_expires_at=NOW + timedelta(minutes=15), refresh_hash="b" * 64, refresh_expires_at=NOW + timedelta(days=30),
    )
    revoked = store.revoke_grant(tenant, grant.id, "alice", "user", NOW)
    assert revoked.revoked_at == NOW and revoked.revoked_by == "alice" and revoked.revoke_reason == "user"
    assert keys.get(tenant, grant.backing_key_id).revoked_at is not None
    assert store.lookup_access("a" * 64, NOW) is None
    assert store.lookup_refresh("b" * 64).revoked_at == NOW
    again = store.revoke_grant(tenant, grant.id, "bob", "admin", NOW + timedelta(hours=1))
    assert again.revoked_by == "alice"  # the first revocation stays


def test_revoking_a_key_s_grants_cuts_each_connection(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    assert store.revoke_grants_of_key(tenant, grant.backing_key_id, "alice", NOW) == 1
    assert store.get_grant(tenant, grant.id).revoke_reason == "key_revoked"
    assert store.revoke_grants_of_key(tenant, grant.backing_key_id, "alice", NOW) == 0


def test_active_grants_are_counted(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    assert store.count_active_grants(tenant, NOW) == 1
    assert store.count_active_grants(tenant, NOW + timedelta(days=91)) == 0
    store.revoke_grant(tenant, grant.id, "a", None, NOW)
    assert store.count_active_grants(tenant, NOW) == 0


# ------------------------------------------------------------------------------------------------- codes, tokens


def test_a_code_is_single_use_and_a_second_redemption_is_flagged(store, keys, client, tenant):
    approve(store, keys, tenant, new_request(store, client), code_hash="c2" * 32)
    first = store.redeem_code("c2" * 32, NOW)
    assert first is not None and first.replay is False
    second = store.redeem_code("c2" * 32, NOW)
    assert second is not None and second.replay is True and second.grant_id == first.grant_id


def test_an_expired_or_unknown_code_is_none(store, keys, client, tenant):
    approve(store, keys, tenant, new_request(store, client), code_hash="c3" * 32)
    assert store.redeem_code("c3" * 32, NOW + timedelta(seconds=61)) is None
    assert store.redeem_code("nope", NOW) is None


def issue(store, tenant, grant, access="a1" * 32, refresh="r1" * 32, now=NOW):
    store.issue_tokens(
        tenant_id=tenant, grant_id=grant.id, resource="https://durable.example.test/api/v1/mcp", access_hash=access,
        access_expires_at=now + timedelta(minutes=15), refresh_hash=refresh, refresh_expires_at=now + timedelta(days=30),
    )


def test_an_access_token_is_found_until_it_expires_or_is_revoked(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    issue(store, tenant, grant)
    found = store.lookup_access("a1" * 32, NOW)
    assert found.grant_id == grant.id and found.tenant_id == tenant and found.kind == "access"
    assert store.lookup_access("a1" * 32, NOW + timedelta(minutes=16)) is None
    assert store.lookup_access("r1" * 32, NOW) is None  # a refresh token is not an access token
    assert store.revoke_token("a1" * 32, NOW).revoked_at == NOW
    assert store.lookup_access("a1" * 32, NOW) is None
    assert store.revoke_token("missing", NOW) is None


def test_rotating_a_refresh_token_issues_the_next_pair_and_a_second_use_is_a_replay(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    issue(store, tenant, grant)
    rotated = store.rotate_refresh(
        old_hash="r1" * 32, new_access_hash="a2" * 32, new_refresh_hash="r2" * 32, now=NOW,
        access_expires_at=NOW + timedelta(minutes=15), refresh_expires_at=NOW + timedelta(days=30),
    )
    assert rotated.grant_id == grant.id and rotated.resource.endswith("/api/v1/mcp")
    assert store.lookup_access("a2" * 32, NOW).grant_id == grant.id
    later = NOW + timedelta(seconds=5)
    replay = store.rotate_refresh(
        old_hash="r1" * 32, new_access_hash="a3" * 32, new_refresh_hash="r3" * 32, now=later,
        access_expires_at=later + timedelta(minutes=15), refresh_expires_at=later + timedelta(days=30),
    )
    assert isinstance(replay, RefreshReplay) and replay.grant_id == grant.id and replay.rotated_at == NOW
    assert store.lookup_access("a3" * 32, later) is None  # a replay issues nothing


def test_rotating_an_unknown_expired_or_revoked_refresh_token_is_none(store, keys, client, tenant):
    grant = approve(store, keys, tenant, new_request(store, client))
    issue(store, tenant, grant)

    def rotate(old, now):
        return store.rotate_refresh(
            old_hash=old, new_access_hash="a9" * 32, new_refresh_hash="r9" * 32, now=now,
            access_expires_at=now + timedelta(minutes=15), refresh_expires_at=now + timedelta(days=30),
        )

    assert rotate("missing", NOW) is None
    assert rotate("r1" * 32, NOW + timedelta(days=31)) is None
    store.revoke_token("r1" * 32, NOW)
    assert rotate("r1" * 32, NOW) is None


def test_purge_removes_what_expired_more_than_a_day_ago(store, keys, client, tenant, engine):
    grant = approve(store, keys, tenant, new_request(store, client), code_hash="c4" * 32)
    issue(store, tenant, grant)
    assert store.purge_expired(NOW) == 0
    assert store.purge_expired(NOW + timedelta(days=2)) >= 3  # the request, the code and the access token
    assert store.lookup_refresh("r1" * 32) is not None  # the refresh token lives 30 days
    assert store.get_grant(tenant, grant.id) is not None  # grants are never purged here


def test_the_popup_s_code_is_issued_for_an_approved_request_only_and_replaces_an_unredeemed_one(store, keys, client, tenant):
    pending = new_request(store, client)
    assert store.issue_code_for_request(pending, "d1" * 32, NOW + timedelta(seconds=60)) is False
    request_id = new_request(store, client)
    approve(store, keys, tenant, request_id)
    assert store.issue_code_for_request(request_id, "d2" * 32, NOW + timedelta(seconds=60)) is True
    assert store.issue_code_for_request(request_id, "d3" * 32, NOW + timedelta(seconds=60)) is True  # a lost response
    assert store.redeem_code("d2" * 32, NOW) is None  # replaced
    assert store.redeem_code("d3" * 32, NOW).replay is False
    assert store.issue_code_for_request("missing", "d4" * 32, NOW) is False


def test_a_code_made_with_the_approval_is_kept_while_it_lives(store, keys, client, tenant):
    request_id = new_request(store, client)
    store.approve_with_grant(
        request_id=request_id, tenant_id=tenant, subject="alice", display_name="Alice", scopes=SCOPES,
        grant_expires_at=NOW + timedelta(days=90), consent={}, key_store=keys, key_name="Chat (Alice)", now=NOW,
        max_grants=200, code_hash="e1" * 32, code_expires_at=NOW + timedelta(seconds=60),
    )
    soon, late = NOW + timedelta(seconds=3), NOW + timedelta(seconds=61)
    # A poll that must not replace a code already handed out gets None, and the first code stays good.
    assert store.issue_code_for_request(request_id, "e2" * 32, soon + timedelta(seconds=60), keep_live_at=soon) is None
    assert store.redeem_code("e2" * 32, soon) is None
    # Ran out unused: a fresh one may be delivered.
    assert store.issue_code_for_request(request_id, "e3" * 32, late + timedelta(seconds=60), keep_live_at=late) is True
    assert store.redeem_code("e1" * 32, NOW) is None
    assert store.redeem_code("e3" * 32, late).replay is False
    assert store.issue_code_for_request(request_id, "e4" * 32, late + timedelta(seconds=60), keep_live_at=late) is False
