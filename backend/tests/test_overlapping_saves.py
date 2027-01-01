"""Overlapping saves when another save fails (MF-079).

Requests share one database connection per adapter, so uncommitted writes share one
transaction. When a save awaits in its afterSave hook and another save fails and rolls
back, the waiting save must see that its work was undone, answer 409, undo anything its
hook wrote since, and skip afterCommit.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are skipped
otherwise. Each test works in a schema of its own.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import time
import uuid
from typing import Any

import httpx
import pytest
import yaml
from fastapi import Request
from fastapi.testclient import TestClient

from metaforge.api.app import app
from metaforge.hooks import HookRegistry, HookResult
from metaforge.metadata.loader import MetadataLoader
from metaforge.persistence.adapter import PersistenceAdapter
from metaforge.persistence.config import DatabaseConfig, create_adapter

api = sys.modules["metaforge.api.app"]

# Read at import: the fixtures change the variable while a test runs.
_PG_URL = os.environ.get("DATABASE_URL", "")


def _entity(name: str, abbreviation: str, *fields: dict, **more: Any) -> dict:
    return {
        "entity": name,
        "abbreviation": abbreviation,
        "displayName": name,
        "pluralName": f"{name}s",
        "scope": "tenant",
        "fields": [
            {"name": "id", "type": "id", "displayName": "ID", "primaryKey": True},
            *({"displayName": f["name"], **f} for f in fields),
        ],
        **more,
    }


NAME = {"name": "name", "type": "text"}
ENTITIES = [
    _entity("Team", "TM", NAME, {"name": "code", "type": "text"}),
    _entity(
        "Member",
        "MB",
        NAME,
        {
            "name": "teamId",
            "type": "relation",
            "relation": {"entity": "Team", "displayField": "name", "onDelete": "cascade"},
        },
    ),
    _entity(
        "Report",
        "RP",
        NAME,
        {"name": "code", "type": "text"},
        hooks={
            "afterSave": [{"name": "mf079_after", "on": ["create", "update"]}],
            "afterCommit": [{"name": "mf079_commit", "on": ["create", "update"]}],
        },
    ),
    _entity(
        "Plan",
        "PN",
        NAME,
        hooks={"beforeDelete": [{"name": "mf079_before_delete", "on": ["delete"]}]},
    ),
]


def _run(coroutine) -> Any:
    """Like asyncio.run(), which would take away the event loop other tests rely on."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


def _terminate_pg_backend(pid: int) -> None:
    """Cut a real PostgreSQL backend and wait until the server drops it."""
    import psycopg

    plain = _PG_URL.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(plain, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", [pid])
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            row = admin.execute(
                "SELECT 1 FROM pg_stat_activity WHERE pid = %s", [pid]
            ).fetchone()
            if row is None:
                return
            time.sleep(0.01)
    raise TimeoutError(f"PostgreSQL backend {pid} did not exit")


@pytest.fixture(params=["sqlite", "postgresql"])
def database(request, tmp_path, monkeypatch):
    """The environment points at an empty database of the test's own."""
    monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
    monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret-of-at-least-32-bytes!")
    if request.param == "sqlite":
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
        yield request.param
        return
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not a postgresql:// URL")
    import psycopg

    schema = f"mf079_{uuid.uuid4().hex}"
    plain = _PG_URL.replace("postgresql+psycopg://", "postgresql://")
    joint = "&" if "?" in _PG_URL else "?"
    monkeypatch.setenv(
        "DATABASE_URL",
        f"{_PG_URL}{joint}options=-csearch_path%3D{schema}&application_name={schema}",
    )
    with psycopg.connect(plain, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            yield request.param
        finally:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE application_name = %s AND pid <> pg_backend_pid()",
                [schema],
            )
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def _metadata(tmp_path, monkeypatch) -> None:
    entities = tmp_path / "metadata" / "entities"
    entities.mkdir(parents=True)
    for document in ENTITIES:
        (entities / f"{document['entity']}.yaml").write_text(yaml.safe_dump(document))
    monkeypatch.chdir(tmp_path)


def _seed(db, loader) -> None:
    rows = [
        ("Team", {"id": "T1", "name": "Red", "code": "RED"}),
        ("Member", {"id": "M1", "name": "Ann", "teamId": "T1"}),
    ]
    for entity, row in rows:
        db.create(loader.get_entity(entity), row)


class ApiEnv:
    def __init__(self, client: TestClient):
        self.client = client
        self.db = api.db
        self.loader = api.metadata_loader


@pytest.fixture
def api_caller(database, tmp_path, monkeypatch):
    _metadata(tmp_path, monkeypatch)
    monkeypatch.setattr(app.router, "lifespan_context", app.router.lifespan_context)
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    with TestClient(app, raise_server_exceptions=False) as client:
        env = ApiEnv(client)
        _seed(env.db, env.loader)
        try:
            yield env
        finally:
            if api.config_store is not None:
                api.config_store._engine.dispose()


@pytest.fixture
def adapter(database):
    """An adapter by itself, with the same tables and rows; ``.loader`` has their metadata."""
    db = create_adapter(DatabaseConfig.from_env())
    db.connect()
    db.loader = MetadataLoader.from_documents(ENTITIES)
    for name in db.loader.list_entities():
        db.initialize_entity(db.loader.get_entity(name))
    _seed(db, db.loader)
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def hooks():
    """Registers test hooks and restores HookRegistry afterward."""
    kept = HookRegistry._hooks.copy()

    def register(**mapping):
        HookRegistry._hooks.update(mapping)

    yield register
    HookRegistry._hooks.clear()
    HookRegistry._hooks.update(kept)


def stored_external(loader: MetadataLoader, entity_name: str) -> dict[str, dict]:
    """Read committed rows of ``entity_name`` through a second database connection."""
    other = create_adapter(DatabaseConfig.from_env())
    other.connect()
    try:
        rows = other.query(loader.get_entity(entity_name))["data"]
        return {row["id"]: row for row in rows}
    finally:
        other.close()


def _assert_undone_409(response: httpx.Response) -> None:
    assert response.status_code == 409, response.text
    detail = response.json()["detail"].lower()
    assert "not saved" in detail
    assert "another save failed" in detail
    assert "try again" in detail


# ---------------------------------------------------------------------------
# Create / update waiting in afterSave while another save fails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("failure", ["raises", "refused", "cancelled"])
def test_waiting_save_returns_409_when_another_save_fails(
    api_caller, hooks, operation, failure
):
    report = api_caller.loader.get_entity("Report")
    member = api_caller.loader.get_entity("Member")
    if operation == "update":
        api_caller.db.create(report, {"id": "R1", "name": "Before"})

    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()
        b_waiting = asyncio.Event()
        hold_a = True

        async def after_hook(ctx):
            if ctx.record["id"] == "R1":
                if hold_a:
                    a_waiting.set()
                    await asyncio.wait_for(a_continue.wait(), 10)
                # Write after the wait; must be undone on 409 and stored on retry.
                api_caller.db.create_no_commit(member, {"id": "LOG1", "name": "AfterWait"})
                return None
            if failure == "raises":
                raise RuntimeError("other save failed")
            if failure == "refused":
                return HookResult(abort="refused")
            b_waiting.set()
            await asyncio.wait_for(asyncio.Event().wait(), 10)
            return None

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            def send_a():
                if operation == "create":
                    return client.post(
                        "/api/entities/Report", json={"data": {"id": "R1", "name": "First"}}
                    )
                return client.put(
                    "/api/entities/Report/R1", json={"data": {"name": "After"}}
                )

            save_a = asyncio.create_task(send_a())
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                if failure == "cancelled":
                    req_b = api.CreateRequest(data={"id": "R2", "name": "Other"})
                    http_b = Request({"type": "http", "headers": [], "state": {}})
                    save_b = asyncio.create_task(api.create_entity("Report", req_b, http_b))
                    await asyncio.wait_for(b_waiting.wait(), 10)
                    save_b.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(save_b, 10)
                    resp_b = None
                else:
                    resp_b = await asyncio.wait_for(
                        client.post(
                            "/api/entities/Report",
                            json={"data": {"id": "R2", "name": "Other"}},
                        ),
                        10,
                    )
            finally:
                a_continue.set()

            resp_a = await asyncio.wait_for(save_a, 10)
            _assert_undone_409(resp_a)
            if failure in ("raises", "refused"):
                assert resp_b.status_code == 422
                if failure == "raises":
                    assert "other save failed" in resp_b.json()["errors"][0]["message"]

            assert committed == []
            reports = stored_external(api_caller.loader, "Report")
            if operation == "create":
                assert reports == {}
            else:
                assert {k: v["name"] for k, v in reports.items()} == {"R1": "Before"}
            assert set(stored_external(api_caller.loader, "Member")) == {"M1"}

            # Sending the same request again now works and persists everything.
            hold_a = False
            retry = await asyncio.wait_for(send_a(), 10)
            return retry

    retry = _run(run())
    assert retry.status_code == (201 if operation == "create" else 200)
    expected_name = "First" if operation == "create" else "After"
    assert stored_external(api_caller.loader, "Report")["R1"]["name"] == expected_name
    assert stored_external(api_caller.loader, "Member")["LOG1"]["name"] == "AfterWait"
    assert committed == ["R1"]


# ---------------------------------------------------------------------------
# PostgreSQL: connection cut during other save, and other save's commit refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("database", ["postgresql"], indirect=True)
@pytest.mark.parametrize("operation", ["create", "update"])
def test_waiting_save_returns_409_when_pg_connection_cut_during_other_save(
    api_caller, hooks, operation
):
    report = api_caller.loader.get_entity("Report")
    member = api_caller.loader.get_entity("Member")
    if operation == "update":
        api_caller.db.create(report, {"id": "R1", "name": "Before"})

    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()
        b_waiting = asyncio.Event()
        b_continue = asyncio.Event()
        hold_a = True

        async def after_hook(ctx):
            if ctx.record["id"] == "R1":
                if hold_a:
                    a_waiting.set()
                    await asyncio.wait_for(a_continue.wait(), 10)
                api_caller.db.create_no_commit(member, {"id": "LOG1", "name": "AfterWait"})
                return None
            b_waiting.set()
            await asyncio.wait_for(b_continue.wait(), 10)
            return None

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            def send_a():
                if operation == "create":
                    return client.post(
                        "/api/entities/Report", json={"data": {"id": "R1", "name": "First"}}
                    )
                return client.put(
                    "/api/entities/Report/R1", json={"data": {"name": "After"}}
                )

            save_a = asyncio.create_task(send_a())
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                save_b = asyncio.create_task(
                    client.post(
                        "/api/entities/Report",
                        json={"data": {"id": "R2", "name": "Other"}},
                    )
                )
                await asyncio.wait_for(b_waiting.wait(), 10)
                try:
                    _terminate_pg_backend(api_caller.db.conn.info.backend_pid)
                finally:
                    b_continue.set()
                resp_b = await asyncio.wait_for(save_b, 10)
            finally:
                a_continue.set()

            resp_a = await asyncio.wait_for(save_a, 10)
            assert resp_b.status_code == 500
            _assert_undone_409(resp_a)
            assert committed == []

            reports = stored_external(api_caller.loader, "Report")
            if operation == "create":
                assert reports == {}
            else:
                assert {k: v["name"] for k, v in reports.items()} == {"R1": "Before"}
            assert set(stored_external(api_caller.loader, "Member")) == {"M1"}

            hold_a = False
            return await asyncio.wait_for(send_a(), 10)

    retry = _run(run())
    assert retry.status_code == (201 if operation == "create" else 200)
    expected_name = "First" if operation == "create" else "After"
    assert stored_external(api_caller.loader, "Report")["R1"]["name"] == expected_name
    assert stored_external(api_caller.loader, "Member")["LOG1"]["name"] == "AfterWait"
    assert committed == ["R1"]


@pytest.mark.parametrize("database", ["postgresql"], indirect=True)
@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize("other_commit_path", ["plain", "hooked"])
def test_waiting_save_returns_409_when_other_saves_commit_is_refused(
    api_caller, hooks, operation, other_commit_path
):
    """A deferred unique constraint fails at commit time and drops the whole transaction."""
    report = api_caller.loader.get_entity("Report")
    member = api_caller.loader.get_entity("Member")

    # Deferred unique constraints on Team (plain save -> undo_on_error(then_commit=True))
    # and Report (hooked save -> adapter.commit()).
    api_caller.db.conn.execute(
        'ALTER TABLE "team" ADD CONSTRAINT team_code_uniq'
        ' UNIQUE ("code") DEFERRABLE INITIALLY DEFERRED'
    )
    api_caller.db.conn.execute(
        'ALTER TABLE "report" ADD CONSTRAINT report_code_uniq'
        ' UNIQUE ("code") DEFERRABLE INITIALLY DEFERRED'
    )
    api_caller.db.commit()

    api_caller.db.create(report, {"id": "R0", "name": "Existing", "code": "DUP"})
    if operation == "update":
        api_caller.db.create(report, {"id": "R1", "name": "Before", "code": "U1"})

    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()
        hold_a = True

        async def after_hook(ctx):
            if ctx.record["id"] == "R1":
                if hold_a:
                    a_waiting.set()
                    await asyncio.wait_for(a_continue.wait(), 10)
                api_caller.db.create_no_commit(member, {"id": "LOG1", "name": "AfterWait"})
            return None

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            def send_a():
                if operation == "create":
                    return client.post(
                        "/api/entities/Report",
                        json={"data": {"id": "R1", "name": "First", "code": "U1"}},
                    )
                return client.put(
                    "/api/entities/Report/R1",
                    json={"data": {"name": "After"}},
                )

            save_a = asyncio.create_task(send_a())
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                if other_commit_path == "plain":
                    other_req = client.post(
                        "/api/entities/Team",
                        json={"data": {"id": "T2", "name": "DupTeam", "code": "RED"}},
                    )
                else:
                    other_req = client.post(
                        "/api/entities/Report",
                        json={"data": {"id": "R2", "name": "DupReport", "code": "DUP"}},
                    )
                resp_b = await asyncio.wait_for(other_req, 10)
            finally:
                a_continue.set()

            resp_a = await asyncio.wait_for(save_a, 10)
            assert resp_b.status_code == 500
            _assert_undone_409(resp_a)
            assert committed == []

            reports = stored_external(api_caller.loader, "Report")
            if operation == "create":
                assert set(reports) == {"R0"}
            else:
                assert {k: v["name"] for k, v in reports.items()} == {
                    "R0": "Existing",
                    "R1": "Before",
                }
            assert set(stored_external(api_caller.loader, "Team")) == {"T1"}
            assert set(stored_external(api_caller.loader, "Member")) == {"M1"}

            hold_a = False
            return await asyncio.wait_for(send_a(), 10)

    retry = _run(run())
    assert retry.status_code == (201 if operation == "create" else 200)
    expected_name = "First" if operation == "create" else "After"
    assert stored_external(api_caller.loader, "Report")["R1"]["name"] == expected_name
    assert stored_external(api_caller.loader, "Member")["LOG1"]["name"] == "AfterWait"
    assert committed == ["R1"]


# ---------------------------------------------------------------------------
# Ordering of commits and rollbacks across overlapping saves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how_committed", ["plain_save", "failing_save_next_id"])
def test_save_already_committed_by_another_request_still_returns_201(
    api_caller, hooks, how_committed
):
    """If A's record was already committed before a later save fails, A must still answer 201."""
    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()

        async def after_hook(ctx):
            if ctx.record["id"] == "R1":
                a_waiting.set()
                await asyncio.wait_for(a_continue.wait(), 10)
                return None
            return HookResult(abort="later save failed")

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save_a = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "First"}})
            )
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                if how_committed == "plain_save":
                    # Plain save commits A's record, then a third save fails and rolls back.
                    plain = await asyncio.wait_for(
                        client.post(
                            "/api/entities/Team", json={"data": {"id": "T2", "name": "Middle"}}
                        ),
                        10,
                    )
                    assert plain.status_code == 201
                    failing = await asyncio.wait_for(
                        client.post(
                            "/api/entities/Report", json={"data": {"id": "R3", "name": "Fails"}}
                        ),
                        10,
                    )
                    assert failing.status_code == 422
                else:
                    # Failing save takes a sequence id (no id given), which commits A's record,
                    # and then its own afterSave hook aborts and rolls back only itself.
                    failing = await asyncio.wait_for(
                        client.post("/api/entities/Report", json={"data": {"name": "Fails"}}),
                        10,
                    )
                    assert failing.status_code == 422
            finally:
                a_continue.set()

            return await asyncio.wait_for(save_a, 10)

    resp_a = _run(run())
    assert resp_a.status_code == 201
    reports = stored_external(api_caller.loader, "Report")
    assert {k: v["name"] for k, v in reports.items()} == {"R1": "First"}
    if how_committed == "plain_save":
        assert stored_external(api_caller.loader, "Team")["T2"]["name"] == "Middle"
    assert committed == ["R1"]


def test_rollback_first_then_another_commit_still_gives_409(api_caller, hooks):
    member = api_caller.loader.get_entity("Member")
    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()

        async def after_hook(ctx):
            if ctx.record["id"] == "R1":
                a_waiting.set()
                await asyncio.wait_for(a_continue.wait(), 10)
                api_caller.db.create_no_commit(member, {"id": "LOG1", "name": "AfterWait"})
                return None
            return HookResult(abort="failed first")

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save_a = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "First"}})
            )
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                failed = await asyncio.wait_for(
                    client.post(
                        "/api/entities/Report", json={"data": {"id": "R2", "name": "Fails"}}
                    ),
                    10,
                )
                assert failed.status_code == 422
                later = await asyncio.wait_for(
                    client.post(
                        "/api/entities/Team", json={"data": {"id": "T2", "name": "Later"}}
                    ),
                    10,
                )
                assert later.status_code == 201
            finally:
                a_continue.set()

            return await asyncio.wait_for(save_a, 10)

    resp_a = _run(run())
    _assert_undone_409(resp_a)
    assert committed == []
    assert stored_external(api_caller.loader, "Report") == {}
    assert set(stored_external(api_caller.loader, "Member")) == {"M1"}
    assert stored_external(api_caller.loader, "Team")["T2"]["name"] == "Later"


def test_two_overlapping_saves_that_both_work_are_both_stored(api_caller, hooks):
    member = api_caller.loader.get_entity("Member")
    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()

        async def after_hook(ctx):
            if ctx.record["id"] == "R1":
                a_waiting.set()
                await asyncio.wait_for(a_continue.wait(), 10)
                api_caller.db.create_no_commit(member, {"id": "LOG1", "name": "FromA"})
            return None

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save_a = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "First"}})
            )
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                resp_b = await asyncio.wait_for(
                    client.post(
                        "/api/entities/Report", json={"data": {"id": "R2", "name": "Second"}}
                    ),
                    10,
                )
            finally:
                a_continue.set()

            resp_a = await asyncio.wait_for(save_a, 10)
            return resp_a, resp_b

    resp_a, resp_b = _run(run())
    assert (resp_a.status_code, resp_b.status_code) == (201, 201)
    assert {k: v["name"] for k, v in stored_external(api_caller.loader, "Report").items()} == {
        "R1": "First",
        "R2": "Second",
    }
    assert stored_external(api_caller.loader, "Member")["LOG1"]["name"] == "FromA"
    assert set(committed) == {"R1", "R2"}


def test_another_requests_statement_failing_on_its_own_leaves_waiting_save_alone(
    api_caller, hooks
):
    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()

        async def after_hook(ctx):
            a_waiting.set()
            await asyncio.wait_for(a_continue.wait(), 10)
            return None

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save_a = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "First"}})
            )
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                # Duplicate primary key fails on its own statement inside undo_on_error.
                dup = await asyncio.wait_for(
                    client.post(
                        "/api/entities/Team", json={"data": {"id": "T1", "name": "Twice"}}
                    ),
                    10,
                )
            finally:
                a_continue.set()

            resp_a = await asyncio.wait_for(save_a, 10)
            return resp_a, dup

    resp_a, dup = _run(run())
    assert dup.status_code == 500
    assert resp_a.status_code == 201
    assert stored_external(api_caller.loader, "Report")["R1"]["name"] == "First"
    assert stored_external(api_caller.loader, "Team")["T1"]["name"] == "Red"
    assert committed == ["R1"]


def test_waiting_save_returns_409_when_adapter_is_closed_and_reconnected(api_caller, hooks):
    member = api_caller.loader.get_entity("Member")
    committed: list[str] = []

    async def run():
        a_waiting = asyncio.Event()
        a_continue = asyncio.Event()
        hold_a = True

        async def after_hook(ctx):
            if hold_a:
                a_waiting.set()
                await asyncio.wait_for(a_continue.wait(), 10)
            api_caller.db.create_no_commit(member, {"id": "LOG1", "name": "AfterReconnect"})
            return None

        async def commit_hook(ctx):
            committed.append(ctx.record["id"])

        hooks(mf079_after=after_hook, mf079_commit=commit_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save_a = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "First"}})
            )
            await asyncio.wait_for(a_waiting.wait(), 10)
            try:
                api_caller.db.close()
                api_caller.db.connect()
            finally:
                a_continue.set()

            resp_a = await asyncio.wait_for(save_a, 10)
            _assert_undone_409(resp_a)
            assert committed == []
            assert stored_external(api_caller.loader, "Report") == {}
            assert set(stored_external(api_caller.loader, "Member")) == {"M1"}

            hold_a = False
            return await asyncio.wait_for(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "First"}}),
                10,
            )

    retry = _run(run())
    assert retry.status_code == 201
    assert stored_external(api_caller.loader, "Report")["R1"]["name"] == "First"
    assert stored_external(api_caller.loader, "Member")["LOG1"]["name"] == "AfterReconnect"
    assert committed == ["R1"]


# ---------------------------------------------------------------------------
# Delete waiting in beforeDelete while another save fails
# ---------------------------------------------------------------------------


def test_delete_waiting_in_before_delete_succeeds_after_another_save_fails(api_caller, hooks):
    plan = api_caller.loader.get_entity("Plan")
    api_caller.db.create(plan, {"id": "P1", "name": "ToDelete"})

    async def run():
        d_waiting = asyncio.Event()
        d_continue = asyncio.Event()

        async def before_delete(ctx):
            d_waiting.set()
            await asyncio.wait_for(d_continue.wait(), 10)
            return None

        async def after_hook(ctx):
            return HookResult(abort="other save failed")

        hooks(mf079_before_delete=before_delete, mf079_after=after_hook)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            delete_task = asyncio.create_task(client.delete("/api/entities/Plan/P1"))
            await asyncio.wait_for(d_waiting.wait(), 10)
            try:
                other = await asyncio.wait_for(
                    client.post(
                        "/api/entities/Report", json={"data": {"id": "R2", "name": "Fails"}}
                    ),
                    10,
                )
            finally:
                d_continue.set()

            deleted = await asyncio.wait_for(delete_task, 10)
            return deleted, other

    deleted, other = _run(run())
    assert other.status_code == 422
    assert deleted.status_code == 200
    assert deleted.json() == {"success": True}
    assert stored_external(api_caller.loader, "Plan") == {}
    assert stored_external(api_caller.loader, "Report") == {}


# ---------------------------------------------------------------------------
# Adapter-level uncommitted_work() tests
# ---------------------------------------------------------------------------


def test_adapter_uncommitted_work_on_commit_rollback_next_id_and_savepoints(adapter, database):
    assert isinstance(adapter, PersistenceAdapter)
    team = adapter.loader.get_entity("Team")

    # Commit marks the current work as not undone and rotates to a fresh object.
    w1 = adapter.uncommitted_work()
    assert w1.undone is False
    adapter.create_no_commit(team, {"id": "T2", "name": "Green"})
    assert adapter.uncommitted_work() is w1
    adapter.commit()
    assert w1.undone is False
    w2 = adapter.uncommitted_work()
    assert w2 is not w1
    assert w2.undone is False

    # Rollback marks the current work as undone and rotates; earlier work stays not undone.
    adapter.create_no_commit(team, {"id": "T3", "name": "Yellow"})
    adapter.rollback()
    assert w2.undone is True
    assert w1.undone is False
    w3 = adapter.uncommitted_work()
    assert w3 is not w2
    assert w3.undone is False

    # A later commit leaves the earlier rolled-back work undone.
    adapter.commit()
    assert w2.undone is True
    assert w3.undone is False

    # next_id() commits and rotates the tracker, taking pending work along.
    adapter.create_no_commit(team, {"id": "T4", "name": "Purple"})
    w4 = adapter.uncommitted_work()
    generated = adapter.next_id(team)
    assert generated == "TM-00001"
    assert w4.undone is False
    assert adapter.uncommitted_work() is not w4
    adapter.rollback()
    assert w4.undone is False
    assert stored_external(adapter.loader, "Team")["T4"]["name"] == "Purple"

    # Adapter CRUD commits (create, update, delete, initialize_entity, undo_on_error(then_commit))
    # all rotate the tracker as committed.
    for action in (
        lambda: adapter.create(team, {"id": "T5", "name": "Orange"}),
        lambda: adapter.update(team, "T5", {"name": "Amber"}),
        lambda: adapter.delete(team, "T5"),
        lambda: adapter.initialize_entity(team),
    ):
        adapter.create_no_commit(team, {"id": "T6", "name": "Pending"})
        w = adapter.uncommitted_work()
        action()
        assert w.undone is False
        assert adapter.uncommitted_work() is not w
        adapter.delete(team, "T6")

    if database == "sqlite":
        extra = MetadataLoader.from_documents([_entity("Extra", "EX", NAME)]).get_entity("Extra")
        adapter.initialize_entity(extra)
        adapter.create_no_commit(team, {"id": "T6", "name": "Pending"})
        w = adapter.uncommitted_work()
        adapter.drop_entity_table("Extra")
        assert w.undone is False
        assert adapter.uncommitted_work() is not w
        adapter.delete(team, "T6")

    # A failing block that undoes only its own statements marks nothing.
    # 1) Outermost block when nothing else was pending.
    w_idle = adapter.uncommitted_work()
    with pytest.raises(Exception):  # noqa: B017
        adapter.create_no_commit(team, {"id": "T1", "name": "Dup"})
    assert w_idle.undone is False
    assert adapter.uncommitted_work() is w_idle

    # 2) Savepoint when prior work is pending.
    adapter.create_no_commit(team, {"id": "T7", "name": "Kept"})
    w_pending = adapter.uncommitted_work()
    with pytest.raises(Exception):  # noqa: B017
        adapter.create_no_commit(team, {"id": "T1", "name": "Dup"})
    assert w_pending.undone is False
    assert adapter.uncommitted_work() is w_pending
    adapter.commit()
    assert w_pending.undone is False
    assert stored_external(adapter.loader, "Team")["T7"]["name"] == "Kept"


def test_adapter_uncommitted_work_is_undone_on_close_and_reconnect(adapter):
    team = adapter.loader.get_entity("Team")

    # Replacing an open connection via connect() marks prior uncommitted work undone.
    adapter.create_no_commit(team, {"id": "T8", "name": "LostOnReconnect"})
    w_reconnect = adapter.uncommitted_work()
    old_conn = adapter.conn
    adapter.connect()
    old_conn.close()
    assert w_reconnect.undone is True
    w_after_reconnect = adapter.uncommitted_work()
    assert w_after_reconnect is not w_reconnect
    assert w_after_reconnect.undone is False
    assert "T8" not in stored_external(adapter.loader, "Team")

    # Closing the adapter marks prior uncommitted work undone.
    adapter.create_no_commit(team, {"id": "T9", "name": "LostOnClose"})
    w_close = adapter.uncommitted_work()
    adapter.close()
    assert w_close.undone is True
    w_after_close = adapter.uncommitted_work()
    assert w_after_close is not w_close
    assert w_after_close.undone is False
    assert "T9" not in stored_external(adapter.loader, "Team")


@pytest.mark.parametrize("database", ["sqlite"], indirect=True)
def test_sqlite_adapter_uncommitted_work_on_locked_commit_and_auto_rollback(adapter, tmp_path):
    team = adapter.loader.get_entity("Team")
    adapter.conn.execute("PRAGMA busy_timeout = 50")

    # A locked commit leaves everything pending and marks nothing.
    adapter.create_no_commit(team, {"id": "T2", "name": "Pending"})
    w = adapter.uncommitted_work()
    reader = sqlite3.connect(tmp_path / "test.db")
    reading = reader.execute("SELECT id FROM team UNION ALL SELECT id FROM team")
    reading.fetchone()
    try:
        with pytest.raises(sqlite3.OperationalError):
            adapter.commit()
        assert w.undone is False
        assert adapter.uncommitted_work() is w

        # Same through undo_on_error(then_commit=True) while work is pending.
        with pytest.raises(sqlite3.OperationalError):
            with adapter.undo_on_error(then_commit=True):
                adapter.create_no_commit(team, {"id": "T3", "name": "Blocked"})
        assert w.undone is False
        assert adapter.uncommitted_work() is w
    finally:
        reading.close()
        reader.close()

    adapter.commit()
    assert w.undone is False
    assert adapter.uncommitted_work() is not w
    assert stored_external(adapter.loader, "Team")["T2"]["name"] == "Pending"
    assert "T3" not in stored_external(adapter.loader, "Team")

    # An error inside undo_on_error that ends the transaction by itself marks the work undone.
    adapter.create_no_commit(team, {"id": "T4", "name": "Lost"})
    w_auto = adapter.uncommitted_work()
    with pytest.raises(sqlite3.IntegrityError):
        with adapter.undo_on_error():
            adapter.conn.execute("INSERT OR ROLLBACK INTO team (id, name) VALUES ('T1', 'Dup')")
    assert not adapter.conn.in_transaction
    assert w_auto.undone is True
    assert adapter.uncommitted_work() is not w_auto
    assert "T4" not in stored_external(adapter.loader, "Team")


@pytest.mark.parametrize("database", ["postgresql"], indirect=True)
def test_postgresql_adapter_uncommitted_work_on_failed_commit_and_lost_connection(adapter):
    import psycopg

    team = adapter.loader.get_entity("Team")
    adapter.conn.execute(
        'ALTER TABLE "team" ADD CONSTRAINT team_code_uniq'
        ' UNIQUE ("code") DEFERRABLE INITIALLY DEFERRED'
    )
    adapter.commit()

    # Failed commit() marks the work undone.
    adapter.create_no_commit(team, {"id": "T2", "name": "Pending", "code": "OK"})
    adapter.create_no_commit(team, {"id": "T3", "name": "Dup", "code": "RED"})
    w1 = adapter.uncommitted_work()
    with pytest.raises(psycopg.errors.UniqueViolation):
        adapter.commit()
    assert w1.undone is True
    assert adapter.uncommitted_work() is not w1
    assert "T2" not in stored_external(adapter.loader, "Team")

    # Failed undo_on_error(then_commit=True) marks the work undone.
    adapter.create_no_commit(team, {"id": "T4", "name": "Pending2", "code": "OK2"})
    w2 = adapter.uncommitted_work()
    with pytest.raises(psycopg.errors.UniqueViolation):
        with adapter.undo_on_error(then_commit=True):
            adapter.create_no_commit(team, {"id": "T5", "name": "Dup2", "code": "RED"})
    assert w2.undone is True
    assert adapter.uncommitted_work() is not w2
    assert "T4" not in stored_external(adapter.loader, "Team")

    # Lost connection + rollback() marks the work undone.
    adapter.create_no_commit(team, {"id": "T6", "name": "CutRollback", "code": "C1"})
    w3 = adapter.uncommitted_work()
    _terminate_pg_backend(adapter.conn.info.backend_pid)
    adapter.rollback()
    assert w3.undone is True
    assert adapter.uncommitted_work() is not w3
    assert adapter.get(team, "T1")["name"] == "Red"

    # Lost connection + commit() marks the work undone.
    adapter.create_no_commit(team, {"id": "T7", "name": "CutCommit", "code": "C2"})
    w4 = adapter.uncommitted_work()
    _terminate_pg_backend(adapter.conn.info.backend_pid)
    with pytest.raises(psycopg.OperationalError):
        adapter.commit()
    assert w4.undone is True
    assert adapter.uncommitted_work() is not w4
    assert adapter.get(team, "T1")["name"] == "Red"
