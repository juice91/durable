"""The token broker: memory-only access tokens, one refresh at a time per account, what a failure changes, and
disconnect with revocation. Over the in-memory store; the Postgres store is tested in eap_run_store."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from eap_connected_accounts import AccountUnavailable, OAuthClient, OAuthError, TokenBroker, provider
from eap_connected_accounts.testing import FakeProvider, ManualClock, MemoryAccountStore

GOOGLE = provider("google")
SCOPES = GOOGLE.scopes_for(["gmail.read"])


class World:
    def __init__(self, rotate: bool = False) -> None:
        self.fake = FakeProvider(client_id="client-1", client_secret="secret-1", rotate=rotate)
        self.store = MemoryAccountStore(client_id="client-1", client_secret="secret-1")
        self.events: list[tuple] = []
        self.clock = ManualClock()
        refresh = self.fake.issue(sub="acct-1", scopes=SCOPES)
        self.account = self.store.add_account("t1", "google", refresh, SCOPES)

    def broker(self, **kwargs) -> TokenBroker:
        return TokenBroker(
            self.store, http=self.fake.http_client, clock=self.clock,
            on_event=lambda *e: self.events.append(e), **kwargs,
        )


async def test_the_token_is_cached_until_it_is_nearly_expired():
    world = World()
    broker = world.broker()
    first = await broker.access_token("t1", world.account)
    assert await broker.access_token("t1", world.account) == first
    assert world.fake.refreshes == 1
    world.clock.advance(timedelta(seconds=world.fake.expires_in - 30))
    assert await broker.access_token("t1", world.account) != first
    assert world.fake.refreshes == 2


async def test_concurrent_callers_in_one_process_refresh_once():
    world = World()
    world.fake.delay = 0.05
    broker = world.broker()
    tokens = await asyncio.gather(*(broker.access_token("t1", world.account) for _ in range(8)))
    assert len(set(tokens)) == 1 and world.fake.refreshes == 1


@pytest.mark.parametrize("rotate", [False, True])
async def test_two_processes_never_refresh_at_the_same_time_nor_with_a_stale_token(rotate):
    world = World(rotate=rotate)
    world.fake.delay = 0.05
    one, two = world.broker(), world.broker()
    await asyncio.gather(one.access_token("t1", world.account), two.access_token("t1", world.account))
    assert world.fake.overlapping_refreshes == 0
    assert world.fake.rejected_refreshes == 0
    assert world.store.status("t1", world.account) == "active"


async def test_a_rotated_refresh_token_is_stored_before_the_access_token_is_used():
    world = World(rotate=True)
    old = world.store.refresh_token("t1", world.account)

    def refuse_write(*_):
        raise RuntimeError("the database is gone")

    world.store.before_write = refuse_write
    with pytest.raises(RuntimeError):
        await world.broker().access_token("t1", world.account)
    world.store.before_write = None
    assert world.store.refresh_token("t1", world.account) == old  # nothing half-written

    world = World(rotate=True)
    old = world.store.refresh_token("t1", world.account)
    seen: list[str] = []
    world.store.after_write = lambda: seen.append(world.store.refresh_token("t1", world.account))
    await world.broker().access_token("t1", world.account)
    assert seen and seen[0] != old


async def test_a_refresh_whose_lease_was_taken_over_is_not_used():
    world = World()
    taken: list[str] = []

    def take_the_lease_once():
        world.store.before_write = None
        taken.append(world.store.take_lease("t1", world.account))

    world.store.before_write = take_the_lease_once
    token = await world.broker().access_token("t1", world.account)
    assert taken and world.fake.refreshes == 2  # the first answer was dropped, the broker asked again
    assert token == [v for v in world.fake.issued if v.startswith("fake-access")][-1]


async def test_invalid_grant_marks_needs_reauth_once_and_tells():
    world = World()
    world.fake.revoke_all()
    broker = world.broker()
    with pytest.raises(AccountUnavailable) as caught:
        await broker.access_token("t1", world.account)
    assert caught.value.code == "account_needs_reauth"
    assert world.store.status("t1", world.account) == "needs_reauth"
    with pytest.raises(AccountUnavailable):
        await broker.access_token("t1", world.account)
    assert [e[0] for e in world.events] == ["needs_reauth"]
    assert world.fake.refreshes == 0 and world.fake.rejected_refreshes == 1


async def test_a_stale_invalid_grant_does_not_undo_a_reconnect():
    world = World()
    world.fake.delay = 0.05
    old = world.store.refresh_token("t1", world.account)
    world.fake.revoke(old)
    broker = world.broker()
    call = asyncio.create_task(broker.access_token("t1", world.account))
    await world.fake.refresh_started.wait()
    # The person reconnects while the old token is being refused.
    world.store.reconnect("t1", world.account, world.fake.issue(sub="acct-1", scopes=SCOPES))
    assert await call
    assert world.store.status("t1", world.account) == "active"
    assert world.events == []


async def test_invalid_client_marks_the_oauth_client_and_leaves_accounts_alone():
    world = World()
    world.store.client_secret = "rotated-wrongly"
    with pytest.raises(AccountUnavailable) as caught:
        await world.broker().access_token("t1", world.account)
    assert caught.value.code == "oauth_client_broken"
    assert world.store.status("t1", world.account) == "active"
    assert world.store.broken_clients == {("t1", "google"): "invalid_client"}


async def test_a_rotated_client_secret_is_read_at_each_exchange():
    world = World()
    world.fake.client_secret = world.store.client_secret = "second-secret"
    assert await world.broker().access_token("t1", world.account)


async def test_a_provider_outage_changes_nothing():
    world = World()
    world.fake.fail = "server_error"
    with pytest.raises(AccountUnavailable) as caught:
        await world.broker().access_token("t1", world.account)
    assert caught.value.code == "provider_unavailable" and caught.value.retryable
    assert world.store.status("t1", world.account) == "active"
    world.fake.fail = None
    assert await world.broker().access_token("t1", world.account)  # the lease was released


async def test_another_tenant_gets_no_token():
    world = World()
    broker = world.broker()
    await broker.access_token("t1", world.account)
    with pytest.raises(AccountUnavailable) as caught:
        await broker.access_token("t2", world.account)
    assert caught.value.code == "account_not_found"


async def test_disconnect_revokes_then_deletes_the_credential():
    world = World()
    refresh = world.store.refresh_token("t1", world.account)
    broker = world.broker()
    await broker.access_token("t1", world.account)
    assert await broker.disconnect("t1", world.account) is True
    assert world.fake.revoked(refresh)
    assert world.store.status("t1", world.account) == "revoked"
    assert world.store.refresh_token("t1", world.account) is None
    with pytest.raises(AccountUnavailable):
        await broker.access_token("t1", world.account)


async def test_a_failed_revocation_is_retried_and_the_account_is_unusable_meanwhile():
    world = World()
    refresh = world.store.refresh_token("t1", world.account)
    world.fake.fail = "server_error"
    broker = world.broker()
    assert await broker.disconnect("t1", world.account) is False
    assert world.store.status("t1", world.account) == "revoking"
    with pytest.raises(AccountUnavailable):
        await broker.access_token("t1", world.account)
    await broker.retry_revocations()
    assert world.store.status("t1", world.account) == "revoking"
    world.fake.fail = None
    await broker.retry_revocations()
    assert world.fake.revoked(refresh) and world.store.status("t1", world.account) == "revoked"
    assert world.store.refresh_token("t1", world.account) is None


async def test_after_a_day_of_failures_the_credential_is_deleted_anyway():
    world = World()
    world.fake.fail = "server_error"
    broker = world.broker()
    await broker.disconnect("t1", world.account)
    world.clock.advance(timedelta(hours=25))
    await broker.retry_revocations()
    assert world.store.status("t1", world.account) == "revoked"
    assert world.store.refresh_token("t1", world.account) is None
    assert ("revocation_abandoned", "t1", world.account, "google") in world.events


@pytest.mark.parametrize("odd", ["Not A Code", "line\nbreak", "x" * 41, "code=1", ""])
async def test_a_code_that_is_not_a_short_oauth_error_code_is_logged_as_other(monkeypatch, caplog, odd):
    async def refuse(self, refresh_token):
        raise OAuthError(odd, "token refresh", 400)

    monkeypatch.setattr(OAuthClient, "refresh", refuse)
    world = World()
    with pytest.raises(AccountUnavailable) as caught:
        await world.broker().access_token("t1", world.account)
    assert caught.value.code == "provider_unavailable"
    assert [r.getMessage() for r in caplog.records] == ["refresh failed provider=google code=other status=400"]
