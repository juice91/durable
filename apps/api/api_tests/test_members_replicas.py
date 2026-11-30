"""The last-admin check across API replicas: two `MembersService`s, each with its own engine and ZITADEL source, over one
ZITADEL. The write is read-then-write, so only a lock shared through Postgres keeps a tenant from losing every admin;
and the read is a search that lags behind the writes, so the platform remembers the admins it has just taken away."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import uuid

import httpx2
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from eap_iam import Member, MembershipError, PluginContext, Principal
from sqlalchemy import create_engine

from eap_api.services.errors import Conflict, NotFound, ServiceError, Unavailable
from eap_api.services.member_lock import MemberWriteGate
from eap_api.services.members import MembersService
from eap_iam_zitadel import create_membership
from eap_run_store.member_lock import MemberWriteLock
from eap_run_store.member_removals import MemberAdminRemovals

from .run_helpers import PG_URL, requires_pg

WAIT_SECONDS = 30.0  # a bound on the test's own waits, never a timing assertion


def _machine_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return json.dumps({"type": "serviceaccount", "userId": "machine-1", "keyId": "mk-1", "key": pem})


MACHINE_KEY = _machine_key()


class Directory:
    """The grants of one organisation: two admins, shared by every replica. After `lag` the grant search keeps answering
    what it saw then (ZITADEL's search reads a projection that can be a minute behind) until `catch_up`."""

    def __init__(self) -> None:
        self.grants = [
            {"id": f"g-{uid}", "userId": uid, "roleKeys": ["admin"], "state": "USER_GRANT_STATE_ACTIVE"}
            for uid in ("u-1", "u-2")
        ]
        self.projection: list[dict] | None = None

    def lag(self) -> None:
        self.projection = [dict(g) for g in self.grants]

    def catch_up(self) -> None:
        self.projection = None

    def search(self) -> list[dict]:
        return self.grants if self.projection is None else self.projection

    def admins(self) -> set[str]:
        return {g["userId"] for g in self.grants if "admin" in g["roleKeys"]}


class Replica:
    """One API process: its own engine, lock store, gate and ZITADEL source. With `hold_writes` its writes to ZITADEL
    wait for `release`; `contending` is set the first time its gate finds the lock taken."""

    def __init__(self, tenant: str, directory: Directory, *, hold_writes: bool = False) -> None:
        self.directory = directory
        self.writing, self.release, self.contending = asyncio.Event(), asyncio.Event(), asyncio.Event()
        if not hold_writes:
            self.release.set()
        self.engine = create_engine(PG_URL)
        source = create_membership(
            PluginContext(env={
                "EAP_ZITADEL_ISSUER": "https://auth.example.test", "EAP_ZITADEL_PROJECT_ID": "proj-1",
                "EAP_ZITADEL_ORG_TENANT_MAP": f"org-1={tenant}", "EAP_ZITADEL_MACHINE_KEY": MACHINE_KEY,
            }),
            http=httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle)),
        )
        gate = MemberWriteGate(MemberWriteLock(self.engine), wait_seconds=WAIT_SECONDS, sleep=self.sleep)
        self.service = MembersService(source, AllowAll(), gate, MemberAdminRemovals(self.engine))

    async def sleep(self, seconds: float) -> None:
        self.contending.set()
        await asyncio.sleep(seconds)

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/oauth/v2/token":
            return httpx2.Response(200, json={"access_token": "mgmt-token", "expires_in": 3600})
        if path == "/management/v1/users/grants/_search":
            wanted = [q["userIdQuery"]["userId"] for q in json.loads(request.content)["queries"] if "userIdQuery" in q]
            found = [dict(g) for g in self.directory.search() if not wanted or g["userId"] in wanted]
            return httpx2.Response(200, json={"result": found})
        if path == "/management/v1/users/_search":  # every grantee is an active user (roles count only for one)
            (query,) = json.loads(request.content)["queries"]
            users = [{"id": uid, "state": "USER_STATE_ACTIVE"} for uid in query["inUserIdsQuery"]["userIds"]]
            return httpx2.Response(200, json={"result": users})
        self.writing.set()
        await self.release.wait()
        grant = next((g for g in self.directory.grants if g["id"] == path.rsplit("/", 1)[1]), None)
        if grant is None:
            return httpx2.Response(404, json={"message": "grant not found"})
        if request.method == "PUT":
            grant["roleKeys"] = json.loads(request.content)["roleKeys"]
        else:
            self.directory.grants.remove(grant)
        return httpx2.Response(200, json={})


class AllowAll:
    async def require(self, *_args) -> None:
        return None


def principal(tenant: str) -> Principal:
    return Principal(subject="zitadel:u-1", kind="user", tenant_id=tenant, provider="zitadel")


async def until_any(*events: asyncio.Event | asyncio.Task) -> None:
    waits = [e if isinstance(e, asyncio.Task) else asyncio.ensure_future(e.wait()) for e in events]
    done, _ = await asyncio.wait(waits, timeout=WAIT_SECONDS, return_when=asyncio.FIRST_COMPLETED)
    assert done, "neither replica made progress"
    for wait, event in zip(waits, events):
        if wait is not event and not wait.done():
            wait.cancel()


def demote(replica: Replica, tenant: str, member: str):
    return replica.service.set_role(principal(tenant), member, "viewer")


def remove(replica: Replica, tenant: str, member: str):
    return replica.service.remove(principal(tenant), member)


@requires_pg
@pytest.mark.parametrize(("first", "second"), [(demote, demote), (demote, remove), (remove, remove)])
def test_two_replicas_cannot_both_take_away_an_admin(first, second):
    async def scenario() -> None:
        tenant = f"t-{uuid.uuid4().hex}"
        directory = Directory()
        a, b = Replica(tenant, directory, hold_writes=True), Replica(tenant, directory)
        try:
            one = asyncio.ensure_future(first(a, tenant, "u-1"))
            await until_any(a.writing, one)  # replica A has passed its check and is writing
            two = asyncio.ensure_future(second(b, tenant, "u-2"))
            await until_any(b.contending, two)  # B waits for the lock (without one it would run to the end here)
            a.release.set()
            results = await asyncio.wait_for(asyncio.gather(one, two, return_exceptions=True), WAIT_SECONDS)
            refused = [r for r in results if isinstance(r, BaseException)]
            assert len(refused) == 1, results
            assert isinstance(refused[0], Conflict) and refused[0].code == "last_admin"
            assert directory.admins() == {"u-2"}
        finally:
            a.engine.dispose()
            b.engine.dispose()

    asyncio.run(scenario())


# ------------------------------------------------------------------------------------- the lagging grant search


@contextlib.asynccontextmanager
async def replicas():
    tenant = f"t-{uuid.uuid4().hex}"
    directory = Directory()
    a, b = Replica(tenant, directory), Replica(tenant, directory)
    try:
        yield tenant, directory, a, b
    finally:
        a.engine.dispose()
        b.engine.dispose()


async def refused_as_last_admin(call) -> None:
    with pytest.raises(Conflict) as refused:
        await call
    assert refused.value.code == "last_admin"


@requires_pg
@pytest.mark.parametrize(("first", "second"), [(demote, demote), (demote, remove), (remove, demote), (remove, remove)])
def test_a_search_that_lags_behind_the_first_write_cannot_take_the_last_admin(first, second):
    async def scenario() -> None:
        async with replicas() as (tenant, directory, a, b):
            directory.lag()
            await first(a, tenant, "u-1")
            assert {g["userId"] for g in directory.search() if "admin" in g["roleKeys"]} == {"u-1", "u-2"}  # stale
            await refused_as_last_admin(second(b, tenant, "u-2"))
            assert directory.admins() == {"u-2"}
            directory.catch_up()
            await refused_as_last_admin(second(b, tenant, "u-2"))

    asyncio.run(scenario())


@requires_pg
def test_repeating_a_removal_the_search_still_shows_does_not_forget_it():
    async def scenario() -> None:
        async with replicas() as (tenant, directory, a, b):
            directory.lag()
            await remove(a, tenant, "u-1")
            with pytest.raises(NotFound):
                await remove(b, tenant, "u-1")  # the stale search still lists it; ZITADEL says it is gone
            await refused_as_last_admin(remove(b, tenant, "u-2"))
            assert directory.admins() == {"u-2"}

    asyncio.run(scenario())


@requires_pg
@pytest.mark.parametrize("lagging", [False, True])
def test_an_admin_promoted_again_counts_again(lagging):
    async def scenario() -> None:
        async with replicas() as (tenant, directory, a, b):
            if lagging:
                directory.lag()
            await demote(a, tenant, "u-1")
            await a.service.set_role(principal(tenant), "u-1", "admin")
            await demote(b, tenant, "u-2")
            assert directory.admins() == {"u-1"}

    asyncio.run(scenario())


# ------------------------------------------------------------------------------------------------ fail closed


class Source:
    """A membership source that records its writes; `hang` makes a write never finish."""

    name, mutable, configured = "recording", True, True

    def __init__(self, *, hang: bool = False, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.hang, self.error = hang, error

    async def _write(self, name: str):
        self.calls.append(name)
        if self.error:
            raise self.error
        if self.hang:
            await asyncio.Event().wait()

    async def list_members(self, *_args):
        return [Member(id=uid, roles=("admin",)) for uid in ("u-1", "u-2")]

    async def invite(self, _tenant: str, email: str, role: str):
        await self._write("invite")
        return Member(id="u-3", email=email, roles=(role,))

    async def set_role(self, _tenant: str, member_id: str, role: str):
        await self._write("set_role")
        return Member(id=member_id, roles=(role,))

    async def remove(self, *_args):
        await self._write("remove")


class Lock:
    """A lock store double: `answer` is what `try_acquire` does."""

    def __init__(self, answer: str = "free") -> None:
        self.answer, self.released = answer, 0

    def try_acquire(self, tenant_id: str):
        if self.answer == "broken":
            raise RuntimeError("password=not-a-real-secret")
        return self if self.answer == "free" else None

    def release(self) -> None:
        self.released += 1


class Removals:
    """The record of recent admin removals, in memory; `broken` is the operation that fails."""

    def __init__(self, *members: str, broken: str | None = None) -> None:
        self.members, self.broken = set(members), broken

    def _check(self, operation: str) -> None:
        if self.broken == operation:
            raise RuntimeError("password=not-a-real-secret")

    def recent(self, tenant_id: str) -> frozenset[str]:
        self._check("recent")
        return frozenset(self.members)

    def record(self, tenant_id: str, member_id: str) -> bool:
        self._check("record")
        added = member_id not in self.members
        self.members.add(member_id)
        return added

    def discard(self, tenant_id: str, member_id: str) -> None:
        self._check("discard")
        self.members.discard(member_id)


def members_service(source: Source, lock=None, removals: Removals | None = None, **gate) -> MembersService:
    return MembersService(source, AllowAll(), MemberWriteGate(lock or Lock(), **gate), removals or Removals())


WRITES = {
    "invite": lambda s, p: s.invite(p, "new@example.test", "viewer"),
    "set_role": lambda s, p: s.set_role(p, "u-1", "viewer"),
    "remove": lambda s, p: s.remove(p, "u-1"),
}


@pytest.mark.parametrize("write", WRITES)
@pytest.mark.parametrize(("answer", "code"), [("busy", "members_busy"), ("broken", "members_lock_unavailable")])
def test_no_lock_no_write(write, answer, code):
    source = Source()
    service = members_service(source, Lock(answer), wait_seconds=0.05, poll_seconds=0.01)
    with pytest.raises(Unavailable) as refused:
        asyncio.run(WRITES[write](service, principal("studio")))
    assert refused.value.code == code
    assert "secret" not in refused.value.message
    assert source.calls == []


def test_the_lock_is_released_after_a_refusal_of_the_source():
    lock = Lock()
    source = Source(error=MembershipError("last_admin", "the last admin cannot be removed"))
    service = members_service(source, lock)
    with pytest.raises(Conflict):
        asyncio.run(service.remove(principal("studio"), "u-1"))
    assert lock.released == 1


def test_a_write_that_does_not_finish_is_cut_off_and_the_lock_released():
    lock = Lock()
    removals = Removals()
    service = members_service(Source(hang=True), lock, removals, hold_seconds=0.05)
    with pytest.raises(Unavailable) as refused:
        asyncio.run(asyncio.wait_for(service.remove(principal("studio"), "u-1"), WAIT_SECONDS))
    assert refused.value.code == "members_write_timeout"
    assert lock.released == 1
    assert removals.members == {"u-1"}  # the removal may have happened


def test_a_lock_granted_after_the_caller_gave_up_is_released():
    """The attempt runs in a thread: cancelling the request must not leave its late answer holding the lock."""

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        entered, released = asyncio.Event(), asyncio.Event()
        proceed = threading.Event()

        class SlowLock:
            def try_acquire(self, tenant_id: str):
                loop.call_soon_threadsafe(entered.set)
                assert proceed.wait(WAIT_SECONDS)
                return self

            def release(self) -> None:
                loop.call_soon_threadsafe(released.set)

        source = Source()
        service = members_service(source, SlowLock())
        call = asyncio.ensure_future(service.remove(principal("studio"), "u-1"))
        await asyncio.wait_for(entered.wait(), WAIT_SECONDS)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        proceed.set()
        await asyncio.wait_for(released.wait(), WAIT_SECONDS)
        assert source.calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize(("code", "kept"), [
    ("last_admin", set()), ("not_found", set()), ("invalid", set()), ("unavailable", {"u-1"}), ("conflict", {"u-1"}),
])
def test_only_a_refusal_that_wrote_nothing_forgets_the_removal(code, kept):
    removals = Removals()
    service = members_service(Source(error=MembershipError(code, "refused")), removals=removals)
    with pytest.raises(ServiceError):
        asyncio.run(service.remove(principal("studio"), "u-1"))
    assert removals.members == kept


@pytest.mark.parametrize("write", ["set_role", "remove"])
@pytest.mark.parametrize("broken", ["recent", "record"])
def test_no_record_of_recent_removals_no_removal(write, broken):
    source, lock = Source(), Lock()
    service = members_service(source, lock, Removals(broken=broken))
    with pytest.raises(Unavailable) as refused:
        asyncio.run(WRITES[write](service, principal("studio")))
    assert refused.value.code == "members_state_unavailable"
    assert "secret" not in refused.value.message
    assert source.calls == [] and lock.released == 1


@pytest.mark.parametrize(("write", "member"), [
    (lambda s, p: s.invite(p, "new@example.test", "admin"), "u-3"), (lambda s, p: s.set_role(p, "u-1", "admin"), "u-1"),
])
def test_making_an_admin_forgets_an_earlier_removal(write, member):
    removals = Removals(member)
    asyncio.run(write(members_service(Source(), removals=removals), principal("studio")))
    assert removals.members == set()


def test_a_promotion_stands_when_the_removal_cannot_be_forgotten():
    """The record then only refuses more than it must, until it expires."""
    removals = Removals("u-1", broken="discard")
    service = members_service(Source(), removals=removals)
    assert asyncio.run(service.set_role(principal("studio"), "u-1", "admin"))["roles"] == ("admin",)
