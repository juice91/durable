"""Connected accounts storage (0057): sealed values bound to their row, tenant scope, the refresh lease, single-use
connect flows, defaults, disconnect, the reserved client secret and resealing after a key rotation."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_connected_accounts import TokenBroker, provider
from eap_connected_accounts.testing import FakeProvider, ManualClock
from eap_run_store.connected_accounts import (
    AccountRevoking,
    AppConflict,
    AppGone,
    ClientIdChanged,
    ConnectedAccountStore,
    reseal,
)
from eap_run_store.secrets import SecretStore
from eap_secrets import DecryptionFailed, Keyring, generate_key

SCOPES = provider("google").scopes_for(["gmail.read"])
ADDRESS = "canary.person@example.test"


def ring(*keys: str) -> Keyring:
    keys = keys or (generate_key(),)
    env = {"EAP_SECRETS_KEY": keys[0], "EAP_SECRETS_OLD_KEYS": ",".join(keys[1:])}
    return Keyring.from_env(env)


def now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def tenant(engine):
    name = f"t{uuid4().hex[:10]}"
    yield name
    with engine.begin() as conn:
        for t in (name, f"{name}x"):
            for table in ("oauth_flows", "app_connections", "connected_accounts", "integration_apps",
                          "integration_oauth_clients", "tenant_secrets"):
                conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": t})


@pytest.fixture
def key():
    return generate_key()


@pytest.fixture
def store(engine, key):
    return ConnectedAccountStore(engine, ring(key))


def client(store, engine, tenant, secret="secret-1", name="google-client"):
    SecretStore(engine, store.ring).put(tenant, name, secret, "admin")
    return store.put_client(tenant, "google", "client-1", f"secret:{name}", ["gmail.read"], confirm_new_client=False)


def app(store, tenant, slug="gmail", capabilities=("gmail.read",)):
    return store.create_app(
        tenant, slug=slug, title=slug.title(), summary="", provider="google", capabilities=list(capabilities),
        directory_id="gmail", bot_access="admin",
    )


def connect(store, tenant, subject, app_id, sub="acct-1", refresh="fake-refresh-canary-1"):
    return store.save_account(
        tenant, subject, "google", provider_account_id=sub, address=ADDRESS, refresh_token=refresh,
        scopes=list(SCOPES), now=now(), app_id=app_id,
    ).id


def test_nothing_personal_or_secret_is_stored_readably(engine, store, tenant):
    client(store, engine, tenant)
    gmail = app(store, tenant)
    connect(store, tenant, "zitadel:1", gmail.id)
    with engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM connected_accounts WHERE tenant_id = :t"), {"t": tenant}).mappings().one()
    dumped = " ".join(str(bytes(v) if isinstance(v, memoryview) else v) for v in row.values())
    assert ADDRESS not in dumped and "fake-refresh-canary-1" not in dumped


def test_a_sealed_value_cannot_move_to_another_row_or_tenant(engine, store, tenant):
    gmail = app(store, tenant)
    one = connect(store, tenant, "zitadel:1", gmail.id, sub="a", refresh="r-one")
    two = connect(store, tenant, "zitadel:2", gmail.id, sub="b", refresh="r-two")
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE connected_accounts SET credential_sealed = (SELECT credential_sealed FROM connected_accounts"
            " WHERE id = :one) WHERE id = :two"
        ), {"one": one, "two": two})
    assert store.snapshot(tenant, one).refresh_token == "r-one"
    with pytest.raises(DecryptionFailed):
        store.snapshot(tenant, two)


def test_every_read_is_scoped_by_tenant_and_the_same_subject_is_two_people(engine, store, tenant):
    other = f"{tenant}x"
    mine, theirs = app(store, tenant), app(store, other)
    account = connect(store, tenant, "zitadel:1", mine.id)
    connect(store, other, "zitadel:1", theirs.id)
    assert store.snapshot(other, account) is None
    assert store.get_account(other, account) is None
    assert [c.account.id for c in store.connections(tenant, "zitadel:1")] == [account]
    assert store.connections(tenant, "zitadel:2") == []


def test_the_same_provider_account_connected_again_is_one_row_with_a_new_version(store, tenant):
    gmail = app(store, tenant)
    first = connect(store, tenant, "zitadel:1", gmail.id, refresh="r-old")
    version = store.snapshot(tenant, first).token_version
    again = connect(store, tenant, "zitadel:1", gmail.id, refresh="r-new")
    snapshot = store.snapshot(tenant, again)
    assert again == first and snapshot.token_version > version and snapshot.refresh_token == "r-new"
    assert len(store.connections(tenant, "zitadel:1")) == 1


def test_one_default_per_person_and_app_and_removal_promotes_the_next(store, tenant):
    gmail = app(store, tenant)
    one = connect(store, tenant, "zitadel:1", gmail.id, sub="a")
    two = connect(store, tenant, "zitadel:1", gmail.id, sub="b")
    default = lambda: [c.account.id for c in store.connections(tenant, "zitadel:1") if c.is_default]  # noqa: E731
    assert default() == [one]
    assert store.set_default(tenant, "zitadel:1", gmail.id, two) is True
    assert default() == [two]
    assert store.set_default(tenant, "zitadel:2", gmail.id, two) is False
    store.begin_revoke(tenant, two, now())
    assert default() == [one]


def test_the_lease_is_held_by_one_and_only_its_holder_releases_it(store, tenant):
    account = connect(store, tenant, "zitadel:1", app(store, tenant).id)
    at = now()
    until = at + timedelta(seconds=30)
    assert store.claim_refresh(tenant, account, 1, until, at) is True
    assert store.claim_refresh(tenant, account, 1, until + timedelta(seconds=1), at) is False
    store.release_refresh(tenant, account, until + timedelta(seconds=5))  # not the holder
    assert store.claim_refresh(tenant, account, 1, until, at) is False
    store.release_refresh(tenant, account, until)
    assert store.claim_refresh(tenant, account, 1, until, at) is True
    assert store.claim_refresh(tenant, account, 1, until, until + timedelta(seconds=1)) is True  # expired


def test_two_brokers_over_one_database_never_refresh_together_and_follow_a_rotation(engine, store, tenant, key):
    fake = FakeProvider(rotate=True)
    fake.delay = 0.1
    client(store, engine, tenant, secret=fake.client_secret)
    account = connect(store, tenant, "zitadel:1", app(store, tenant).id, refresh=fake.issue(scopes=SCOPES))
    other_process = ConnectedAccountStore(engine, ring(key))
    clock = ManualClock()
    brokers = [TokenBroker(s, http=fake.http_client, clock=clock) for s in (store, other_process)]

    async def both():
        return await asyncio.gather(*(b.access_token(tenant, account) for b in brokers))

    tokens = asyncio.run(asyncio.wait_for(both(), 30))
    assert len(tokens) == 2 and fake.overlapping_refreshes == 0 and fake.rejected_refreshes == 0
    stored = store.snapshot(tenant, account)
    assert stored.status == "active" and not fake.revoked(stored.refresh_token)


def test_needs_reauth_only_at_the_version_that_failed(store, tenant):
    account = connect(store, tenant, "zitadel:1", app(store, tenant).id)
    connect(store, tenant, "zitadel:1", app(store, tenant, "other").id, refresh="r-2")  # version 2
    at = now()
    lease = at + timedelta(seconds=30)
    assert store.claim_refresh(tenant, account, 2, lease, at)
    assert store.mark_needs_reauth(tenant, account, 1, "invalid_grant", lease) is False
    assert store.mark_needs_reauth(tenant, account, 2, "invalid_grant", lease) is True
    assert store.get_account(tenant, account).status == "needs_reauth"


def flow(store, tenant, app_id, subject="zitadel:1", ttl=timedelta(minutes=10)):
    return store.create_flow(
        tenant, subject, app_id=app_id, provider="google", state_hash=uuid4().hex, verifier="verifier-canary",
        scopes=list(SCOPES), return_to="studio", account_id=None, another_account=False, now=now(), ttl=ttl,
    )


def test_a_state_is_consumed_once_and_not_after_it_expired(engine, store, tenant):
    gmail = app(store, tenant)
    state = uuid4().hex
    made = store.create_flow(
        tenant, "zitadel:1", app_id=gmail.id, provider="google", state_hash=state, verifier="v", scopes=[],
        return_to="studio", account_id=None, another_account=False, now=now(), ttl=timedelta(minutes=10),
    )
    first = store.receive_callback(state, now(), code="code-canary", ticket_hash="th")
    assert first is not None and first.id == made
    assert store.receive_callback(state, now(), code="code-canary", ticket_hash="th") is None
    assert store.receive_callback("unknown", now(), code="c", ticket_hash="th") is None
    old = uuid4().hex
    store.create_flow(
        tenant, "zitadel:1", app_id=gmail.id, provider="google", state_hash=old, verifier="v", scopes=[],
        return_to="studio", account_id=None, another_account=False, now=now() - timedelta(minutes=20),
        ttl=timedelta(minutes=10),
    )
    assert store.receive_callback(old, now(), code="c", ticket_hash="th") is None
    with engine.connect() as conn:
        dumped = str(conn.execute(text("SELECT * FROM oauth_flows WHERE tenant_id = :t"), {"t": tenant}).all())
    assert "code-canary" not in dumped


def test_only_the_starter_claims_a_flow_and_only_once(store, tenant):
    gmail = app(store, tenant)
    state = uuid4().hex
    made = store.create_flow(
        tenant, "zitadel:1", app_id=gmail.id, provider="google", state_hash=state, verifier="the-verifier", scopes=[],
        return_to="studio", account_id=None, another_account=False, now=now(), ttl=timedelta(minutes=10),
    )
    assert store.claim_completion(tenant, "zitadel:1", made, now()) is None  # no callback yet
    store.receive_callback(state, now(), code="the-code", ticket_hash="th")
    assert store.claim_completion(tenant, "zitadel:2", made, now()) is None
    assert store.claim_completion(f"{tenant}x", "zitadel:1", made, now()) is None
    claimed = store.claim_completion(tenant, "zitadel:1", made, now())
    assert (claimed.verifier, claimed.code, claimed.ticket_hash) == ("the-verifier", "the-code", "th")
    assert "the-code" not in repr(claimed) and "the-verifier" not in repr(claimed)
    assert store.claim_completion(tenant, "zitadel:1", made, now()) is None


def test_old_flows_are_pruned(engine, store, tenant):
    gmail = app(store, tenant)
    flow(store, tenant, gmail.id)
    assert store.prune_flows(now() - timedelta(days=1)) == 0
    assert store.prune_flows(now() + timedelta(minutes=11)) >= 1


def test_revocation_ends_the_connections_and_deletes_what_was_sealed(engine, store, tenant):
    gmail = app(store, tenant)
    account = connect(store, tenant, "zitadel:1", gmail.id)
    assert store.begin_revoke(tenant, account, now()) is True
    assert store.connections(tenant, "zitadel:1") == []
    assert store.snapshot(tenant, account).status == "revoking"
    assert (tenant, account) in [(t, a) for t, a, _ in store.pending_revocations()]
    store.finish_revoke(tenant, account, now())
    gone = store.snapshot(tenant, account)
    assert gone.status == "revoked" and gone.refresh_token is None
    assert store.get_account(tenant, account).address is None
    assert store.begin_revoke(tenant, account, now()) is False


def test_a_new_client_id_needs_confirmation_and_orphans_the_accounts(engine, store, tenant):
    client(store, engine, tenant)
    account = connect(store, tenant, "zitadel:1", app(store, tenant).id)
    with pytest.raises(ClientIdChanged) as caught:
        store.put_client(tenant, "google", "client-2", "secret:google-client", [], confirm_new_client=False)
    assert caught.value.accounts == 1
    assert store.get_account(tenant, account).status == "active"
    store.put_client(tenant, "google", "client-2", "secret:google-client", [], confirm_new_client=True)
    assert store.get_account(tenant, account).status == "needs_reauth"


def test_the_client_secret_is_reserved_for_the_broker(engine, store, tenant):
    client(store, engine, tenant)
    secrets = SecretStore(engine, store.ring)
    assert secrets.resolve(tenant, "google-client") is None
    assert secrets.reserved(tenant, ["google-client", "other"]) == {"google-client"}
    assert secrets.reserved(f"{tenant}x", ["google-client"]) == set()
    assert store.client(tenant, "google").client_secret == "secret-1"
    assert "secret-1" not in repr(store.client(tenant, "google"))
    secrets.put(tenant, "google-client", "secret-2", "admin")
    assert store.client(tenant, "google").client_secret == "secret-2"


def test_a_broken_client_gives_no_credentials_until_it_is_saved_again(engine, store, tenant):
    client(store, engine, tenant)
    store.mark_client_broken(tenant, "google", "invalid_client")
    assert store.get_client(tenant, "google").broken_code == "invalid_client"
    saved = client(store, engine, tenant)
    assert saved.broken_code is None


def test_an_app_slug_is_unique_and_removing_an_app_names_the_accounts_nothing_else_uses(store, tenant):
    gmail = app(store, tenant)
    drive = app(store, tenant, "drive")
    with pytest.raises(AppConflict):
        app(store, tenant)
    shared = connect(store, tenant, "zitadel:1", gmail.id, sub="a")
    store.link(tenant, "zitadel:1", drive.id, shared)
    alone = connect(store, tenant, "zitadel:2", gmail.id, sub="b")
    assert store.delete_app(tenant, "gmail") == [alone]
    assert [c.app_id for c in store.connections(tenant, "zitadel:1")] == [drive.id]


def test_resealing_moves_every_row_to_the_current_key_and_can_run_twice(engine, store, tenant, key):
    gmail = app(store, tenant)
    account = connect(store, tenant, "zitadel:1", gmail.id)
    flow(store, tenant, gmail.id)
    new = generate_key()
    rotated = ring(new, key)
    first = reseal(engine, rotated, tenant_id=tenant)
    assert first.resealed >= 2 and first.failed == 0
    assert reseal(engine, rotated, tenant_id=tenant).resealed == 0
    only_new = ConnectedAccountStore(engine, ring(new))
    assert only_new.snapshot(tenant, account).refresh_token == "fake-refresh-canary-1"
    assert only_new.get_account(tenant, account).address == ADDRESS
    unknown = reseal(engine, ring(generate_key()), tenant_id=tenant)
    assert unknown.failed >= 2


def test_a_refresh_that_lost_its_lease_writes_nothing(store, tenant):
    account = connect(store, tenant, "zitadel:1", app(store, tenant).id, refresh="r-0")
    at = now()
    first, second = at + timedelta(seconds=30), at + timedelta(seconds=61)
    assert store.claim_refresh(tenant, account, 1, first, at)
    assert store.claim_refresh(tenant, account, 1, second, at + timedelta(seconds=31))  # the first one expired
    assert store.record_refresh(tenant, account, 1, "r-stale", now(), first) is None
    assert store.mark_needs_reauth(tenant, account, 1, "invalid_grant", first) is False
    assert store.snapshot(tenant, account).refresh_token == "r-0"
    assert store.record_refresh(tenant, account, 1, "r-1", now(), second) == 2
    assert store.snapshot(tenant, account).refresh_token == "r-1"


def test_saving_an_account_that_is_being_revoked_is_refused(store, tenant):
    gmail = app(store, tenant)
    account = connect(store, tenant, "zitadel:1", gmail.id, refresh="r-old")
    store.begin_revoke(tenant, account, now())
    with pytest.raises(AccountRevoking):
        connect(store, tenant, "zitadel:1", gmail.id, refresh="r-new")
    kept = store.snapshot(tenant, account)
    assert (kept.status, kept.refresh_token) == ("revoking", "r-old")


def test_an_account_is_saved_and_linked_together_or_not_at_all(engine, store, tenant):
    with pytest.raises(AppGone):
        store.save_account(
            tenant, "zitadel:1", "google", provider_account_id="a", address=ADDRESS, refresh_token="r",
            scopes=[], now=now(), app_id=str(uuid4()),
        )
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM connected_accounts WHERE tenant_id = :t"), {"t": tenant}
        ).scalar_one() == 0


def test_connecting_while_the_default_is_disconnected_never_collides(store, tenant):
    gmail = app(store, tenant)
    errors: list[BaseException] = []

    def attempt(call):
        try:
            call()
        except BaseException as exc:  # noqa: BLE001 - any failure is the finding
            errors.append(exc)

    for round_ in range(25):
        subject = f"zitadel:{round_}"
        first = connect(store, tenant, subject, gmail.id, sub="a")
        connect(store, tenant, subject, gmail.id, sub="b")
        threads = [
            threading.Thread(target=attempt, args=(lambda: store.begin_revoke(tenant, first, now()),)),
            threading.Thread(target=attempt, args=(lambda: store.save_account(
                tenant, subject, "google", provider_account_id="c", address=ADDRESS, refresh_token="r",
                scopes=[], now=now(), app_id=gmail.id,
            ),)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert errors == []
        assert sum(c.is_default for c in store.connections(tenant, subject)) == 1

