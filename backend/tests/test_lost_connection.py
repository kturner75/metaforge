"""Recovering from a lost PostgreSQL connection (MF-072).

These tests cut real PostgreSQL connections with ``pg_terminate_backend`` from a
second connection, exercising the API, the MCP tools, the PostgreSQL adapter and
the saved view store.

They require ``DATABASE_URL`` to point at a PostgreSQL database and are skipped
otherwise. Each test runs in its own schema with a unique ``application_name``.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import Client

import metaforge.mcp.server as server_module
from metaforge.api.app import app
from metaforge.hooks import HookRegistry
from metaforge.metadata.loader import MetadataLoader
from metaforge.persistence.config import DatabaseConfig, create_adapter
from metaforge.persistence.filters import InvalidQueryError
from metaforge.persistence.sequences import SequenceService

api = sys.modules["metaforge.api.app"]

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


def _team(on_delete: str) -> dict:
    relation = {"entity": "Team", "displayField": "name", "onDelete": on_delete}
    return {"name": "teamId", "type": "relation", "relation": relation}


NAME = {"name": "name", "type": "text"}
ENTITIES = [
    _entity("Team", "TM", NAME, {"name": "size", "type": "number"}),
    _entity("Member", "MB", NAME, _team("cascade")),
    _entity("Badge", "BG", NAME, _team("setNull")),
    _entity("Report", "RP", NAME, hooks={"afterSave": [{"name": "mf072", "on": ["create"]}]}),
    _entity(
        "Plan",
        "PN",
        NAME,
        hooks={"beforeSave": [{"name": "mf072", "on": ["create"]}]},
    ),
]


@dataclass
class PgEnv:
    admin: Any
    app_name: str
    schema: str

    def terminate(self, pid: int) -> None:
        """Cut a real PostgreSQL backend and wait until the server drops it."""
        self.admin.execute("SELECT pg_terminate_backend(%s)", [pid])
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            row = self.admin.execute(
                "SELECT 1 FROM pg_stat_activity WHERE pid = %s", [pid]
            ).fetchone()
            if row is None:
                return
            time.sleep(0.01)
        raise TimeoutError(f"PostgreSQL backend {pid} did not exit")

    def cut(self, db: Any) -> int:
        pid = db.conn.info.backend_pid
        self.terminate(pid)
        return pid

    def cut_views(self, store: Any) -> int:
        with store._engine.connect() as conn:
            pid = conn.connection.dbapi_connection.info.backend_pid
        self.terminate(pid)
        return pid

    def open_pids(self) -> list[int]:
        rows = self.admin.execute(
            "SELECT pid FROM pg_stat_activity WHERE application_name = %s",
            [self.app_name],
        ).fetchall()
        return [row[0] for row in rows]


@pytest.fixture
def pg(monkeypatch):
    """Point DATABASE_URL at an empty PostgreSQL schema unique to this test."""
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not a postgresql:// URL")
    import psycopg

    monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
    monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret-of-at-least-32-bytes!")

    token = uuid.uuid4().hex
    schema = f"mf072_{token}"
    app_name = f"mf072_{token}"
    plain = _PG_URL.replace("postgresql+psycopg://", "postgresql://")
    joint = "&" if "?" in _PG_URL else "?"
    monkeypatch.setenv(
        "DATABASE_URL",
        f"{_PG_URL}{joint}options=-csearch_path%3D{schema}&application_name={app_name}",
    )
    with psycopg.connect(plain, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            yield PgEnv(admin=admin, app_name=app_name, schema=schema)
        finally:
            # Drop any leftover connections with our app_name before dropping schema
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE application_name = %s AND pid <> pg_backend_pid()",
                [app_name],
            )
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def _run(coroutine) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


@dataclass
class Reply:
    data: Any = None
    refused: Any = None

    @property
    def broke(self) -> bool:
        return self.data is None and self.refused is None


class ApiCaller:
    def __init__(self, client: TestClient):
        self.client = client
        self.db = api.db
        self.loader = api.metadata_loader
        self.config_store = api.config_store

    def _send(self, method: str, path: str, body: dict | None = None) -> Reply:
        response = self.client.request(method, f"/api/{path}", json=body)
        if response.status_code == 500:
            return Reply()
        body = response.json()
        if response.is_success:
            return Reply(body.get("data", True))
        return Reply(refused=body.get("detail") or body["errors"])

    def query(self, entity="Team", **request) -> Reply:
        return self._send("POST", f"query/{entity}", request)

    def aggregate(self, entity="Team", **request) -> Reply:
        return self._send("POST", f"aggregate/{entity}", request)

    def get(self, id, entity="Team") -> Reply:
        return self._send("GET", f"entities/{entity}/{quote(id, safe='')}")

    def create(self, entity="Team", **data) -> Reply:
        return self._send("POST", f"entities/{entity}", {"data": data})

    def update(self, id, entity="Team", **data) -> Reply:
        return self._send("PUT", f"entities/{entity}/{id}", {"data": data})

    def delete(self, id, entity="Team") -> Reply:
        return self._send("DELETE", f"entities/{entity}/{id}")

    def list_views(self) -> Reply:
        return self._send("GET", "views/configs")

    def create_view(self, name: str) -> Reply:
        return self._send(
            "POST",
            "views/configs",
            {
                "name": name,
                "entity_name": "Team",
                "pattern": "query",
                "style": "grid",
                "data_config": {},
                "style_config": {},
            },
        )


class McpCaller:
    def __init__(self, services):
        self.db = services.db
        self.loader = services.metadata_loader
        self.config_store = services.config_store

    def _call(self, tool: str, **arguments) -> Reply:
        async def call():
            async with Client(server_module.mcp) as client:
                return await client.call_tool(tool, arguments, raise_on_error=False)

        result = _run(call())
        if result.is_error:
            return Reply()
        body = result.structured_content
        if isinstance(body, dict) and "result" in body and len(body) == 1:
            return Reply(body["result"])
        refused = body.get("error") or body.get("errors")
        return Reply(refused=refused) if refused else Reply(body.get("data", body))

    def query(self, entity="Team", **request) -> Reply:
        return self._call("query_records", entity=entity, **request)

    def aggregate(self, entity="Team", **request) -> Reply:
        return self._call("aggregate_records", entity=entity, **request)

    def get(self, id, entity="Team") -> Reply:
        return self._call("get_record", entity=entity, id=id)

    def create(self, entity="Team", **data) -> Reply:
        return self._call("create_record", entity=entity, data=data)

    def update(self, id, entity="Team", **data) -> Reply:
        return self._call("update_record", entity=entity, id=id, data=data)

    def delete(self, id, entity="Team") -> Reply:
        return self._call("delete_record", entity=entity, id=id)

    def list_views(self) -> Reply:
        return self._call("list_view_configs")

    def create_view(self, name: str) -> Reply:
        return self._call(
            "create_view_config",
            name=name,
            entity_name="Team",
            pattern="query",
            style="grid",
            data_config={},
            style_config={},
        )


def _metadata(tmp_path, monkeypatch) -> None:
    entities = tmp_path / "metadata" / "entities"
    entities.mkdir(parents=True)
    for document in ENTITIES:
        (entities / f"{document['entity']}.yaml").write_text(yaml.safe_dump(document))
    monkeypatch.chdir(tmp_path)


def _seed(db, loader) -> None:
    rows = [
        ("Team", {"id": "T1", "name": "Red", "size": 5}),
        ("Team", {"id": "T2", "name": "Blue", "size": 9}),
        ("Member", {"id": "M1", "name": "Ann", "teamId": "T1"}),
        ("Badge", {"id": "B1", "name": "Gold", "teamId": "T1"}),
    ]
    for entity, row in rows:
        db.create(loader.get_entity(entity), row)


@pytest.fixture
def api_caller(pg, tmp_path, monkeypatch):
    _metadata(tmp_path, monkeypatch)
    monkeypatch.setattr(app.router, "lifespan_context", app.router.lifespan_context)
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    with TestClient(app, raise_server_exceptions=False) as client:
        caller = ApiCaller(client)
        _seed(caller.db, caller.loader)
        try:
            yield caller
        finally:
            if caller.config_store is not None:
                caller.config_store._engine.dispose()


@pytest.fixture
def mcp_caller(pg, tmp_path, monkeypatch):
    _metadata(tmp_path, monkeypatch)
    monkeypatch.delenv("METAFORGE_MCP_USER_ID", raising=False)
    server_module._services = None
    services = server_module._get_services()
    try:
        _seed(services.db, services.metadata_loader)
        yield McpCaller(services)
    finally:
        services.db.close()
        services.draft_db.close()
        services.config_store._engine.dispose()
        server_module._services = None


@pytest.fixture(params=["api", "mcp"])
def caller(request, pg):
    return request.getfixturevalue(f"{request.param}_caller")


@pytest.fixture
def adapter(pg):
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
def set_hook():
    kept = HookRegistry._hooks.copy()
    yield lambda fn: HookRegistry._hooks.update(mf072=fn)
    HookRegistry._hooks.clear()
    HookRegistry._hooks.update(kept)


def where(field: str, operator: str, value: Any = None) -> dict:
    return {"conditions": [{"field": field, "operator": operator, "value": value}]}


def stored(caller, entity: str) -> dict[str, dict]:
    rows = caller.db.query(caller.loader.get_entity(entity))["data"]
    return {row["id"]: row for row in rows}


# ---------------------------------------------------------------------------
# Rule 1 & Rule 8: First request after a cut works (API, MCP, saved views)
# ---------------------------------------------------------------------------

COUNT = [{"field": "*", "aggregate": "count", "label": "n"}]


@pytest.mark.parametrize("operation", ["get", "query", "aggregate", "create", "update", "delete"])
def test_first_operation_works_after_cut(caller, pg, operation):
    pg.cut(caller.db)
    if operation == "get":
        reply = caller.get("T1")
        assert reply.data["name"] == "Red"
    elif operation == "query":
        reply = caller.query(filter=where("name", "eq", "Red"))
        assert [row["id"] for row in reply.data] == ["T1"]
    elif operation == "aggregate":
        reply = caller.aggregate(measures=COUNT)
        assert reply.data == [{"n": 2}]
    elif operation == "create":
        reply = caller.create(name="Green", size=3)
        assert reply.data["name"] == "Green"
        assert reply.data["id"].startswith("TM-")
    elif operation == "update":
        reply = caller.update("T1", name="Crimson")
        assert reply.data["name"] == "Crimson"
    elif operation == "delete":
        reply = caller.delete("T2")
        assert reply.data
        assert "T2" not in stored(caller, "Team")


def test_saved_views_work_after_cut(caller, pg):
    created = caller.create_view("Initial Grid")
    assert created.data and created.data["name"] == "Initial Grid"

    # First read after cut works
    pg.cut_views(caller.config_store)
    listed = caller.list_views()
    assert listed.data is not None
    assert any(v["name"] == "Initial Grid" for v in listed.data)

    # First write after a second cut works
    pg.cut_views(caller.config_store)
    second = caller.create_view("After Cut Grid")
    assert second.data and second.data["name"] == "After Cut Grid"


def test_two_cuts_one_after_the_other(caller, pg):
    pg.cut(caller.db)
    assert caller.get("T1").data["name"] == "Red"
    created = caller.create(name="Third", size=1)
    assert created.data["name"] == "Third"

    pg.cut(caller.db)
    assert caller.get(created.data["id"]).data["name"] == "Third"
    updated = caller.update(created.data["id"], name="Third Updated")
    assert updated.data["name"] == "Third Updated"


def test_adapter_next_id_and_has_uncommitted_work_after_cut(adapter, pg):
    team = adapter.loader.get_entity("Team")
    assert adapter.next_id(team) == "TM-00001"

    pg.cut(adapter)
    assert adapter.has_uncommitted_work() is False

    pg.cut(adapter)
    assert adapter.next_id(team) == "TM-00002"

    pg.cut(adapter)
    created = adapter.create(team, {"name": "Auto"})
    assert created["id"] == "TM-00003"
    assert pg.open_pids() == [adapter.conn.info.backend_pid]


# ---------------------------------------------------------------------------
# Rule 2: No extra round trip while all is well
# ---------------------------------------------------------------------------


def test_no_extra_round_trip_while_healthy(adapter, pg, monkeypatch):
    import psycopg

    team = adapter.loader.get_entity("Team")
    sent: list[str] = []
    real_execute = psycopg.Connection.execute

    def spy_execute(conn, query, *args, **kwargs):
        if conn is adapter.conn:
            sent.append(str(query))
        return real_execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", spy_execute)

    sent.clear()
    assert adapter.get(team, "T1")["name"] == "Red"
    assert len(sent) == 1
    assert not any("SELECT 1" in sql for sql in sent)

    sent.clear()
    assert adapter.query(team)["pagination"]["total"] == 2
    assert len(sent) == 2
    assert not any("SELECT 1" in sql for sql in sent)

    sent.clear()
    assert adapter.has_uncommitted_work() is False
    assert sent == []

    # Unread async notification on a healthy idle connection probes once and keeps it
    original_pid = adapter.conn.info.backend_pid
    adapter.conn.execute("LISTEN mf072_ping")
    adapter.conn.commit()
    pg.admin.execute("NOTIFY mf072_ping")
    time.sleep(0.05)

    sent.clear()
    assert adapter.get(team, "T1")["name"] == "Red"
    assert adapter.conn.info.backend_pid == original_pid
    assert any("SELECT 1" in sql for sql in sent)


# ---------------------------------------------------------------------------
# Rule 4 (API): Cut while a save waits between its write and its commit
# ---------------------------------------------------------------------------


def test_cut_during_waiting_after_save_hook(api_caller, set_hook, pg):
    async def run():
        waiting, carry_on = asyncio.Event(), asyncio.Event()

        async def hook(ctx):
            waiting.set()
            await asyncio.wait_for(carry_on.wait(), 10)

        set_hook(hook)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "Q1"}})
            )
            await asyncio.wait_for(waiting.wait(), 10)
            pg.cut(api_caller.db)
            carry_on.set()
            return await save

    response = _run(run())
    assert response.status_code == 500
    assert stored(api_caller, "Report") == {}
    assert api_caller.get("T1").data["name"] == "Red"


@pytest.mark.parametrize("swallow", [False, True])
def test_cut_during_after_save_hook_that_reads_after_cut(api_caller, set_hook, pg, swallow):
    read_errors: list[Exception] = []

    async def run():
        waiting, carry_on = asyncio.Event(), asyncio.Event()

        async def hook(ctx):
            waiting.set()
            await asyncio.wait_for(carry_on.wait(), 10)
            team = api_caller.loader.get_entity("Team")
            try:
                api_caller.db.query(team)
            except Exception as exc:
                read_errors.append(exc)
                if not swallow:
                    raise

        set_hook(hook)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "Q1"}})
            )
            await asyncio.wait_for(waiting.wait(), 10)
            pg.cut(api_caller.db)
            carry_on.set()
            return await save

    response = _run(run())
    assert len(read_errors) == 1
    assert response.status_code == (500 if swallow else 422)
    assert stored(api_caller, "Report") == {}
    assert api_caller.get("T1").data["name"] == "Red"


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/api/query/Team", {}),
        ("POST", "/api/entities/Team", {"data": {"id": "T9", "name": "Sneak"}}),
        ("POST", "/api/entities/Plan", {"data": {"id": "P1", "name": "HasBeforeHook"}}),
    ],
)
def test_cut_during_after_save_with_other_request_in_between(
    api_caller, set_hook, pg, method, path, body
):
    async def run():
        waiting, carry_on = asyncio.Event(), asyncio.Event()

        async def hook(ctx):
            if ctx.entity_name == "Report":
                waiting.set()
                await asyncio.wait_for(carry_on.wait(), 10)

        set_hook(hook)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            save = asyncio.create_task(
                client.post("/api/entities/Report", json={"data": {"id": "R1", "name": "Q1"}})
            )
            await asyncio.wait_for(waiting.wait(), 10)
            pg.cut(api_caller.db)
            try:
                other = await client.request(method, path, json=body)
            finally:
                carry_on.set()
            return await save, other

    saved, other = _run(run())
    assert other.status_code == 500
    assert saved.status_code == 500
    assert stored(api_caller, "Report") == {}
    assert "T9" not in stored(api_caller, "Team")
    assert stored(api_caller, "Plan") == {}
    assert api_caller.get("T1").data["name"] == "Red"


# ---------------------------------------------------------------------------
# Rules 3 & 4: Cut between relation rules and the delete itself
# ---------------------------------------------------------------------------


def test_cut_between_relation_rules_and_delete(caller, pg, monkeypatch):
    real_delete_no_commit = caller.db.delete_no_commit
    cut_once = False

    def cut_then_delete(entity, id):
        nonlocal cut_once
        if not cut_once:
            cut_once = True
            pg.cut(caller.db)
        return real_delete_no_commit(entity, id)

    monkeypatch.setattr(caller.db, "delete_no_commit", cut_then_delete)

    assert caller.delete("T1").broke
    assert cut_once

    # Next request works immediately (no stuck uncommitted state) and nothing changed
    assert caller.get("T1").data["name"] == "Red"
    assert "T1" in stored(caller, "Team")
    assert "M1" in stored(caller, "Member")
    assert stored(caller, "Badge")["B1"]["teamId"] == "T1"


# ---------------------------------------------------------------------------
# Rules 3, 4, 5, 6, 7: Adapter-level guarantees
# ---------------------------------------------------------------------------


def test_adapter_uncommitted_write_cut_then_commit_raises(adapter, pg):
    import psycopg

    team = adapter.loader.get_entity("Team")
    adapter.create_no_commit(team, {"id": "T3", "name": "Green"})
    pg.cut(adapter)

    # Every operation raises until commit() or rollback() ends the save
    for op in (
        lambda: adapter.get(team, "T1"),
        lambda: adapter.query(team),
        lambda: adapter.create(team, {"id": "T4", "name": "Yellow"}),
        lambda: adapter.next_id(team),
        lambda: adapter.has_uncommitted_work(),
    ):
        with pytest.raises(psycopg.OperationalError):
            op()

    with pytest.raises(psycopg.OperationalError):
        adapter.commit()

    # After commit() raised, Rule 1 applies again and nothing of T3 or T4 was stored
    assert adapter.get(team, "T1")["name"] == "Red"
    assert adapter.get(team, "T3") is None
    assert adapter.get(team, "T4") is None
    assert pg.open_pids() == [adapter.conn.info.backend_pid]


@pytest.mark.parametrize("read_before_rollback", [False, True])
def test_adapter_uncommitted_write_cut_then_rollback_is_quiet(
    adapter, pg, read_before_rollback
):
    import psycopg

    team = adapter.loader.get_entity("Team")
    adapter.create_no_commit(team, {"id": "T3", "name": "Green"})
    pg.cut(adapter)

    if read_before_rollback:
        with pytest.raises(psycopg.OperationalError):
            adapter.get(team, "T1")

    adapter.rollback()  # quiet

    assert adapter.get(team, "T1")["name"] == "Red"
    assert adapter.get(team, "T3") is None
    assert pg.open_pids() == [adapter.conn.info.backend_pid]


def test_adapter_cut_inside_block_never_reconnects_in_the_middle(adapter, pg):
    import psycopg

    team = adapter.loader.get_entity("Team")

    # Inside reading()
    conn_before = adapter.conn
    with pytest.raises(psycopg.OperationalError):
        with adapter.reading():
            pg.cut(adapter)
            adapter.get(team, "T1")
    assert adapter.conn is conn_before
    assert adapter.conn.closed
    assert pg.open_pids() == []
    assert adapter.get(team, "T1")["name"] == "Red"

    # Inside undo_on_error()
    conn_before = adapter.conn
    with pytest.raises(psycopg.OperationalError):
        with adapter.undo_on_error():
            adapter.create_no_commit(team, {"id": "T3", "name": "Green"})
            pg.cut(adapter)
            adapter.get(team, "T1")
    assert adapter.conn is conn_before
    assert adapter.conn.closed
    assert pg.open_pids() == []
    assert adapter.get(team, "T1")["name"] == "Red"
    assert adapter.get(team, "T3") is None


@pytest.mark.parametrize("fail_at", ["connect", "sequence_service"])
def test_adapter_failed_reconnect_tries_again_next_time(adapter, pg, monkeypatch, fail_at):
    import psycopg

    team = adapter.loader.get_entity("Team")
    assert adapter.next_id(team) == "TM-00001"
    pg.cut(adapter)

    attempts = 0
    if fail_at == "connect":
        real_connect = psycopg.connect

        def flaky_connect(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise psycopg.OperationalError("database system is starting up")
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(psycopg, "connect", flaky_connect)
        with pytest.raises(psycopg.OperationalError, match="starting up"):
            adapter.get(team, "T1")
    else:
        real_init = SequenceService.__init__

        def flaky_seq_init(self, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("sequence table init failed")
            return real_init(self, *args, **kwargs)

        monkeypatch.setattr(SequenceService, "__init__", flaky_seq_init)
        with pytest.raises(RuntimeError, match="sequence table init failed"):
            adapter.get(team, "T1")

    # Nothing left open after the failed reconnect
    assert pg.open_pids() == []

    # Next request reconnects cleanly, sequence service is live, no duplicate ids
    assert adapter.get(team, "T1")["name"] == "Red"
    assert adapter.next_id(team) == "TM-00002"
    assert pg.open_pids() == [adapter.conn.info.backend_pid]


@pytest.mark.parametrize("kind", ["read", "write"])
def test_in_flight_statement_is_never_repeated_on_cut(adapter, pg, monkeypatch, kind):
    import psycopg

    team = adapter.loader.get_entity("Team")
    pid = adapter.conn.info.backend_pid
    plain_url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")

    calls = 0
    real_execute = psycopg.Connection.execute

    def count_execute(conn, query, *args, **kwargs):
        nonlocal calls
        if conn is adapter.conn:
            calls += 1
        return real_execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", count_execute)

    error: list[BaseException] = []

    def worker():
        try:
            if kind == "read":
                adapter.get(team, "T1")
            else:
                adapter.update(team, "T1", {"name": "Updated"})
        except BaseException as exc:
            error.append(exc)

    with psycopg.connect(plain_url) as blocker:
        blocker.execute("LOCK TABLE team IN ACCESS EXCLUSIVE MODE")
        thread = threading.Thread(target=worker)
        thread.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            row = pg.admin.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                [pid],
            ).fetchone()
            if row and row[0] == "Lock":
                break
            time.sleep(0.01)
        else:
            blocker.rollback()
            thread.join(timeout=5)
            pytest.fail("Worker statement did not block on table lock")

        pg.terminate(pid)
        thread.join(timeout=5)
        blocker.rollback()

    assert len(error) == 1
    assert isinstance(error[0], psycopg.OperationalError)
    assert calls == 1  # Never sent a second time

    # Next request works and nothing from the interrupted update was stored
    assert adapter.get(team, "T1")["name"] == "Red"
    assert pg.open_pids() == [adapter.conn.info.backend_pid]


def test_close_stays_closed_and_non_connection_errors_keep_connection(adapter):
    team = adapter.loader.get_entity("Team")
    nowhere = MetadataLoader.from_documents([_entity("Nowhere", "NW", NAME)]).get_entity("Nowhere")
    original_pid = adapter.conn.info.backend_pid

    # Wrong value, missing table, unique violation must not open a new connection
    with pytest.raises(InvalidQueryError):
        adapter.query(team, filter=where("name", "eq", 5))
    assert adapter.conn.info.backend_pid == original_pid

    with pytest.raises(Exception):  # noqa: B017
        adapter.get(nowhere, "N1")
    assert adapter.conn.info.backend_pid == original_pid

    with pytest.raises(Exception):  # noqa: B017
        adapter.create(team, {"id": "T1", "name": "Twice"})
    assert adapter.conn.info.backend_pid == original_pid

    # After close(), every entry point says "Database not connected" and stays closed
    adapter.close()
    assert adapter.conn is None
    for op in (
        lambda: adapter.get(team, "T1"),
        lambda: adapter.query(team),
        lambda: adapter.create(team, {"name": "AfterClose"}),
        lambda: adapter.next_id(team),
        lambda: adapter.has_uncommitted_work(),
        lambda: adapter.commit(),
        lambda: adapter.rollback(),
        lambda: _enter(adapter.reading()),
        lambda: _enter(adapter.undo_on_error()),
    ):
        with pytest.raises(RuntimeError, match="Database not connected"):
            op()
        assert adapter.conn is None


def _enter(cm) -> None:
    with cm:
        pass


def test_swallowed_loss_inside_block_still_fails_and_recovers(adapter, pg):
    import psycopg

    team = adapter.loader.get_entity("Team")
    member = adapter.loader.get_entity("Member")

    # Inside undo_on_error() with nothing uncommitted beforehand:
    # write, lose connection, then call hydrate_relations() which swallows its own error.
    conn_before = adapter.conn
    with pytest.raises(psycopg.OperationalError):
        with adapter.undo_on_error():
            adapter.create_no_commit(member, {"id": "M2", "name": "Bob", "teamId": "T1"})
            pg.cut(adapter)
            adapter.hydrate_relations(
                [{"id": "M2", "name": "Bob", "teamId": "T1"}], member, adapter.loader
            )
    assert adapter.conn is conn_before
    assert adapter.conn.closed
    # Nothing was uncommitted before the outermost block, so the next read works at once.
    assert adapter.get(team, "T1")["name"] == "Red"
    assert adapter.get(member, "M2") is None

    # Inside reading(): a swallowed loss still ends the block in an error, then recovers.
    conn_before = adapter.conn
    with pytest.raises(psycopg.OperationalError):
        with adapter.reading():
            pg.cut(adapter)
            adapter.hydrate_relations(
                [{"id": "M1", "name": "Ann", "teamId": "T1"}], member, adapter.loader
            )
    assert adapter.conn is conn_before
    assert adapter.conn.closed
    assert adapter.get(team, "T1")["name"] == "Red"

    # Inside undo_on_error() when prior uncommitted work exists: raises and keeps uncommitted state.
    adapter.create_no_commit(team, {"id": "T3", "name": "Green"})
    conn_before = adapter.conn
    with pytest.raises(psycopg.OperationalError):
        with adapter.undo_on_error():
            pg.cut(adapter)
            adapter.hydrate_relations(
                [{"id": "M1", "name": "Ann", "teamId": "T1"}], member, adapter.loader
            )
    assert adapter.conn is conn_before
    with pytest.raises(psycopg.OperationalError):
        adapter.get(team, "T1")
    adapter.rollback()
    assert adapter.get(team, "T1")["name"] == "Red"
    assert adapter.get(team, "T3") is None


def test_serialization_failure_on_commit_keeps_connection(adapter, pg):
    import psycopg

    team = adapter.loader.get_entity("Team")
    plain_url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    original_pid = adapter.conn.info.backend_pid

    # Classic write-skew clash between two SERIALIZABLE transactions:
    # adapter reads T1 and updates T2; other reads T2, updates T1 and commits first.
    with adapter.undo_on_error():
        adapter.conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        assert adapter.get(team, "T1")["size"] == 5
        adapter.update_no_commit(team, "T2", {"size": 10})

    with psycopg.connect(plain_url) as other:
        other.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        assert other.execute('SELECT "size" FROM "team" WHERE "id" = %s', ["T2"]).fetchone()[0] == 9
        other.execute('UPDATE "team" SET "size" = 6 WHERE "id" = %s', ["T1"])
        other.commit()

    with pytest.raises(psycopg.errors.SerializationFailure) as exc_info:
        adapter.commit()
    assert exc_info.value.sqlstate == "40001"
    assert not adapter.conn.closed
    assert adapter.conn.info.backend_pid == original_pid

    # Next read works on the exact same healthy connection.
    assert adapter.get(team, "T1")["size"] == 6
    assert adapter.get(team, "T2")["size"] == 9
    assert adapter.conn.info.backend_pid == original_pid

    # Same check through undo_on_error(then_commit=True).
    with pytest.raises(psycopg.errors.SerializationFailure) as exc_info:
        with adapter.undo_on_error(then_commit=True):
            adapter.conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            assert adapter.get(team, "T1")["size"] == 6
            adapter.update_no_commit(team, "T2", {"size": 11})
            with psycopg.connect(plain_url) as other:
                other.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                other.execute('SELECT "size" FROM "team" WHERE "id" = %s', ["T2"]).fetchone()
                other.execute('UPDATE "team" SET "size" = 7 WHERE "id" = %s', ["T1"])
                other.commit()
    assert exc_info.value.sqlstate == "40001"
    assert not adapter.conn.closed
    assert adapter.conn.info.backend_pid == original_pid
    assert adapter.get(team, "T1")["size"] == 7
    assert adapter.conn.info.backend_pid == original_pid

