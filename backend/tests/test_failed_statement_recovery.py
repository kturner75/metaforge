"""A statement that fails undoes itself and nothing else (MF-058).

PostgreSQL refuses every statement on a connection after one that failed, until it is
undone. These tests send something that fails and then something ordinary, and look at
what is stored, on SQLite and PostgreSQL, through the API, the MCP tools and the adapter.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are skipped
otherwise. Each test works in a schema of its own.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import yaml
from fastapi import Request
from fastapi.testclient import TestClient
from fastmcp import Client

import metaforge.mcp.server as server_module
from metaforge.api.app import app
from metaforge.auth.accounts import create_user_no_commit
from metaforge.hooks import HookRegistry, HookResult
from metaforge.metadata.loader import MetadataLoader
from metaforge.persistence.config import DatabaseConfig, create_adapter
from metaforge.persistence.filters import InvalidQueryError, with_tenant_filter

api = sys.modules["metaforge.api.app"]

# Read at import: the fixtures change the variable while a test runs.
_PG_URL = os.environ.get("DATABASE_URL", "")


def _entity(name: str, abbreviation: str, *fields: dict, id_type="id", **more: Any) -> dict:
    return {
        "entity": name,
        "abbreviation": abbreviation,
        "displayName": name,
        "pluralName": f"{name}s",
        "scope": "tenant",
        "fields": [
            {"name": "id", "type": id_type, "displayName": "ID", "primaryKey": True},
            *({"displayName": f["name"], **f} for f in fields),
        ],
        **more,
    }


def _team(on_delete: str) -> dict:
    relation = {"entity": "Team", "displayField": "name", "onDelete": on_delete}
    return {"name": "teamId", "type": "relation", "relation": relation}


NAME = {"name": "name", "type": "text"}
ENTITIES = [
    _entity(
        "Team",
        "TM",
        NAME,
        {"name": "size", "type": "number"},
        {"name": "founded", "type": "date"},
    ),
    _entity("Member", "MB", NAME, _team("cascade")),
    _entity("Badge", "BG", NAME, _team("setNull")),
    _entity("Lease", "LS", NAME, _team("restrict")),
    _entity("Report", "RP", NAME, hooks={"afterSave": [{"name": "mf058", "on": ["create"]}]}),
    _entity(
        "Plan",
        "PN",
        NAME,
        hooks={
            "beforeSave": [{"name": "mf058", "on": ["create", "update"]}],
            "beforeDelete": [{"name": "mf058", "on": ["delete"]}],
        },
    ),
    _entity(
        "Step",
        "ST",
        NAME,
        {
            "name": "planId",
            "type": "relation",
            "relation": {"entity": "Plan", "displayField": "name", "onDelete": "restrict"},
        },
    ),
    _entity("Meter", "MT", NAME, id_type="number"),
    _entity("Note", "NT", NAME, {"name": "tenantId", "type": "text"}),
]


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

    schema = f"mf058_{uuid.uuid4().hex}"
    plain = _PG_URL.replace("postgresql+psycopg://", "postgresql://")
    joint = "&" if "?" in _PG_URL else "?"
    monkeypatch.setenv("DATABASE_URL", f"{_PG_URL}{joint}options=-csearch_path%3D{schema}")
    with psycopg.connect(plain, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            yield request.param
        finally:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


# ---------------------------------------------------------------------------
# One interface over the two entry points
# ---------------------------------------------------------------------------


def _run(coroutine) -> Any:
    """Like asyncio.run(), which would take away the event loop other tests rely on."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


@dataclass
class Reply:
    """Data, or the reason the request was refused; neither if it broke on the server."""

    data: Any = None
    refused: Any = None

    @property
    def broke(self) -> bool:
        return self.data is None and self.refused is None


class ApiCaller:
    def __init__(self, client: TestClient):
        self.client = client
        self.db, self.loader = api.db, api.metadata_loader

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
        if "date_trunc" in request:
            request = {"measures": request["measures"], "filter": request.get("filter")} | {
                "groupBy": request["group_by"],
                "dateTrunc": request["date_trunc"],
            }
        return self._send("POST", f"aggregate/{entity}", request)

    def get(self, id, entity="Team") -> Reply:
        return self._send("GET", f"entities/{entity}/{quote(id, safe='')}")

    def create(self, entity="Team", **data) -> Reply:
        return self._send("POST", f"entities/{entity}", {"data": data})

    def update(self, id, entity="Team", **data) -> Reply:
        return self._send("PUT", f"entities/{entity}/{id}", {"data": data})

    def delete(self, id, entity="Team") -> Reply:
        return self._send("DELETE", f"entities/{entity}/{id}")


class McpCaller:
    """Calls the tools through FastMCP, as a connected client does."""

    def __init__(self, services):
        self.db, self.loader = services.db, services.metadata_loader

    def _call(self, tool: str, entity: str, **request) -> Reply:
        async def call():
            async with Client(server_module.mcp) as client:
                arguments = {"entity": entity, **request}
                return await client.call_tool(tool, arguments, raise_on_error=False)

        result = _run(call())
        if result.is_error:
            return Reply()
        body = result.structured_content
        refused = body.get("error") or body.get("errors")
        return Reply(refused=refused) if refused else Reply(body.get("data", True))

    def query(self, entity="Team", **request) -> Reply:
        return self._call("query_records", entity, **request)

    def aggregate(self, entity="Team", **request) -> Reply:
        return self._call("aggregate_records", entity, **request)

    def get(self, id, entity="Team") -> Reply:
        return self._call("get_record", entity, id=id)

    def create(self, entity="Team", **data) -> Reply:
        return self._call("create_record", entity, data=data)

    def update(self, id, entity="Team", **data) -> Reply:
        return self._call("update_record", entity, id=id, data=data)

    def delete(self, id, entity="Team") -> Reply:
        return self._call("delete_record", entity, id=id)


def _metadata(tmp_path, monkeypatch) -> None:
    entities = tmp_path / "metadata" / "entities"
    entities.mkdir(parents=True)
    for document in ENTITIES:
        (entities / f"{document['entity']}.yaml").write_text(yaml.safe_dump(document))
    monkeypatch.chdir(tmp_path)


def _seed(db, loader) -> None:
    rows = [
        ("Team", {"id": "T1", "name": "Red", "size": 5, "founded": "2026-01-31"}),
        ("Team", {"id": "T2", "name": "Blue", "size": 9, "founded": "soon"}),
        ("Member", {"id": "M1", "name": "Ann", "teamId": "T1"}),
        ("Badge", {"id": "B1", "name": "Gold", "teamId": "T1"}),
    ]
    for entity, row in rows:
        db.create(loader.get_entity(entity), row)


@pytest.fixture
def api_caller(database, tmp_path, monkeypatch):
    _metadata(tmp_path, monkeypatch)
    # Each start adds its routers to the shared app, one lifespan inside the other, and
    # enough of them exceed Python's recursion limit. Leave the app as it was.
    monkeypatch.setattr(app.router, "lifespan_context", app.router.lifespan_context)
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    with TestClient(app, raise_server_exceptions=False) as client:
        caller = ApiCaller(client)
        _seed(caller.db, caller.loader)
        yield caller


@pytest.fixture
def mcp_caller(database, tmp_path, monkeypatch):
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
        server_module._services = None


@pytest.fixture(params=["api", "mcp"])
def caller(request, database):
    return request.getfixturevalue(f"{request.param}_caller")


@pytest.fixture
def adapter(database):
    """An adapter by itself, with the same tables and rows; ``.loader`` has their metadata."""
    adapter = create_adapter(DatabaseConfig.from_env())
    adapter.connect()
    adapter.loader = MetadataLoader.from_documents(ENTITIES)
    for name in adapter.loader.list_entities():
        adapter.initialize_entity(adapter.loader.get_entity(name))
    _seed(adapter, adapter.loader)
    yield adapter
    adapter.close()


@pytest.fixture
def after_save():
    """Sets what the afterSave hook of a Report does, or a Plan's before-hooks."""
    kept = HookRegistry._hooks.copy()
    yield lambda function: HookRegistry._hooks.update(mf058=function)
    HookRegistry._hooks.clear()
    HookRegistry._hooks.update(kept)


def where(field: str, operator: str, value: Any = None) -> dict:
    return {"conditions": [{"field": field, "operator": operator, "value": value}]}


def works(caller) -> None:
    """The ordinary request that has to work after one that failed."""
    reply = caller.query(filter=where("name", "eq", "Red"))
    assert reply.data is not None, reply
    assert [row["id"] for row in reply.data] == ["T1"]


def stored(caller, entity: str, commit: bool = True) -> dict[str, dict]:
    """The records by id, once a later request has committed whatever was left pending."""
    if commit:
        caller.db.commit()
    rows = caller.db.query(caller.loader.get_entity(entity))["data"]
    return {row["id"]: row for row in rows}


def sql(caller, database: str, sqlite: str, postgresql: str) -> None:
    for statement in (sqlite if database == "sqlite" else postgresql).split(";;"):
        caller.db.conn.execute(statement)
    caller.db.commit()


def undeletable_team(caller, database: str) -> None:
    """Something the metadata doesn't know stops the database from deleting a team."""
    sql(
        caller,
        database,
        "CREATE TRIGGER keep BEFORE DELETE ON team BEGIN SELECT RAISE(ABORT, 'kept'); END",
        "CREATE TABLE legacy (team TEXT REFERENCES team (id));;INSERT INTO legacy VALUES ('T1')",
    )


# ---------------------------------------------------------------------------
# Rule 1: the next request works
# ---------------------------------------------------------------------------

SUM_OF_TEXT = [{"field": "name", "aggregate": "sum"}]
COUNT = [{"field": "*", "aggregate": "count", "label": "n"}]
BY_MONTH = {"measures": COUNT, "group_by": ["founded"], "date_trunc": {"founded": "month"}}

# What PostgreSQL can't run. SQLite has an answer to all of these.
FAILING_READS = {
    "query": lambda caller: caller.query(filter=where("name", "eq", 5)),
    "aggregate": lambda caller: caller.aggregate(measures=COUNT, filter=where("name", "eq", 5)),
    "sum of text": lambda caller: caller.aggregate(measures=SUM_OF_TEXT),
    "unreadable date": lambda caller: caller.aggregate(**BY_MONTH),
    "negative limit": lambda caller: caller.query(limit=-1),
    "lookup by id": lambda caller: caller.get("first", "Meter"),
}


@pytest.mark.parametrize("read", FAILING_READS)
def test_ordinary_query_works_after_a_read_that_fails(caller, database, read):
    works(caller)
    reply = FAILING_READS[read](caller)
    if database == "postgresql":
        assert reply.data is None
    works(caller)


def test_ordinary_query_works_after_a_write_that_fails(caller, database):
    """A failed insert, update and delete; the request itself still gets an error."""
    assert caller.create(id="T1", name="Twice").data is None
    works(caller)
    sql(
        caller,
        database,
        "CREATE TRIGGER small BEFORE UPDATE ON team WHEN new.size > 100"
        " BEGIN SELECT RAISE(ABORT, 'too big'); END",
        "ALTER TABLE team ADD CHECK (size <= 100)",
    )
    assert caller.update("T1", size=500).broke
    works(caller)
    undeletable_team(caller, database)
    assert caller.delete("T1").data is None
    works(caller)


def test_adapter_works_after_each_statement_that_fails(adapter, database):
    """The statements that no request can make fail so easily."""
    nowhere = MetadataLoader.from_documents([_entity("Nowhere", "NW", NAME)]).get_entity("Nowhere")
    twice = MetadataLoader.from_documents([_entity("Twice", "TW", NAME, NAME)]).get_entity("Twice")
    team = adapter.loader.get_entity("Team")
    row = {"id": "N1", "name": "x"}
    for statement in (
        lambda: adapter.get(nowhere, "N1"),
        lambda: adapter.create(nowhere, dict(row)),
        lambda: adapter.create_no_commit(nowhere, dict(row)),
        lambda: adapter.update(nowhere, "N1", dict(row)),
        lambda: adapter.update_no_commit(nowhere, "N1", dict(row)),
        lambda: adapter.delete(nowhere, "N1"),
        lambda: adapter.delete_no_commit(nowhere, "N1"),
        lambda: adapter.initialize_entity(twice),
    ):
        with pytest.raises(Exception):  # noqa: B017 - each database has its own
            statement()
        assert adapter.get(team, "T1")["name"] == "Red"

    # Names that can't be looked up are left out, without an error
    assert adapter._lookup_display_values(nowhere, ["N1"], "name", None) == []
    assert adapter.get(team, "T1")["name"] == "Red"

    adapter.conn.execute("ALTER TABLE _sequences RENAME TO elsewhere")
    adapter.conn.commit()
    with pytest.raises(Exception):  # noqa: B017
        adapter.next_id(team)
    assert adapter.get(team, "T1")["name"] == "Red"
    adapter.conn.execute("ALTER TABLE elsewhere RENAME TO _sequences")
    adapter.conn.commit()
    assert adapter.next_id(team) == "TM-00001"


# ---------------------------------------------------------------------------
# Rule 2: nothing else is undone
# ---------------------------------------------------------------------------


def test_uncommitted_work_survives_what_fails_after_it(adapter, database):
    team = adapter.loader.get_entity("Team")
    adapter.create_no_commit(team, {"id": "T3", "name": "Green"})
    fails = [
        lambda: adapter.create_no_commit(team, {"id": "T1", "name": "Twice"}),
        lambda: adapter.create(team, {"id": "T1", "name": "Twice"}),
    ]
    if database == "postgresql":
        fails += [
            lambda: adapter.query(team, filter=where("name", "eq", 5)),
            lambda: adapter.aggregate(team, measures=SUM_OF_TEXT),
            lambda: adapter.get(adapter.loader.get_entity("Meter"), "first"),
        ]
    for statement in fails:
        with pytest.raises(Exception):  # noqa: B017
            statement()
        assert adapter.get(team, "T3")["name"] == "Green"
    adapter.commit()
    adapter.rollback()
    assert adapter.get(team, "T3")["name"] == "Green"


def test_uncommitted_work_can_still_be_rolled_back(adapter):
    """Reading, or writing without a commit, doesn't commit along the way."""
    team = adapter.loader.get_entity("Team")
    adapter.get(team, "T1")
    adapter.create_no_commit(team, {"id": "T3", "name": "Green"})
    adapter.update_no_commit(team, "T1", {"name": "Pink"})
    adapter.delete_no_commit(team, "T2")
    adapter.query(team)
    adapter.rollback()
    names = {row["id"]: row["name"] for row in adapter.query(team)["data"]}
    assert names == {"T1": "Red", "T2": "Blue"}


def test_hook_whose_own_query_fails_can_carry_on(api_caller, after_save, database):
    failed = []

    async def hook(ctx):
        team = api_caller.loader.get_entity("Team")
        try:
            api_caller.db.query(team, filter=where("name", "eq", [5]))
        except Exception as exc:
            failed.append(exc)

    after_save(hook)
    assert api_caller.create("Report", id="R1", name="Q1").data["name"] == "Q1"
    assert len(failed) == 1
    api_caller.db.rollback()
    assert stored(api_caller, "Report")["R1"]["name"] == "Q1"


def _during_a_save(after_save, method: str, path: str, body: dict | None = None):
    """Send a request while the afterSave hook of a new Report waits; both responses."""

    async def run():
        waiting, carry_on = asyncio.Event(), asyncio.Event()

        async def hook(ctx):
            waiting.set()
            await carry_on.wait()

        after_save(hook)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            report = {"data": {"id": "R1", "name": "Q1"}}
            save = asyncio.create_task(client.post("/api/entities/Report", json=report))
            await asyncio.wait_for(waiting.wait(), 10)
            try:
                other = await client.request(method, path, json=body)
            finally:
                carry_on.set()
            return await save, other

    return _run(run())


def test_another_requests_failing_query_leaves_a_waiting_save_alone(api_caller, after_save):
    body = {"filter": where("name", "eq", [5])}
    saved, other = _during_a_save(after_save, "POST", "/api/query/Team", body)
    assert (saved.status_code, other.status_code) == (201, 400)
    api_caller.db.rollback()
    assert "R1" in stored(api_caller, "Report")


def test_another_requests_failing_delete_leaves_a_waiting_save_alone(
    api_caller, after_save, database
):
    undeletable_team(api_caller, database)
    saved, other = _during_a_save(after_save, "DELETE", "/api/entities/Team/T1")
    assert (saved.status_code, other.status_code) == (201, 500)
    api_caller.db.rollback()
    assert "R1" in stored(api_caller, "Report")
    assert stored(api_caller, "Badge")["B1"]["teamId"] == "T1"
    assert "M1" in stored(api_caller, "Member")


def test_failed_user_creation_leaves_uncommitted_work_alone(adapter):
    accounts = MetadataLoader.from_documents(
        [
            _entity("User", "USR", NAME),
            _entity(
                "TenantMembership",
                "TMB",
                {"name": "userId", "type": "text"},
                {"name": "tenantId", "type": "text"},
            ),
        ]
    )
    user = accounts.get_entity("User")
    adapter.initialize_entity(user)  # and no table for the membership
    # Taking an id commits, so the work has to start after that
    adapter.next_id = lambda entity, tenant_id=None: f"{entity.abbreviation}-1"
    team = adapter.loader.get_entity("Team")
    adapter.create_no_commit(team, {"id": "T3", "name": "Green"})
    with pytest.raises(Exception):  # noqa: B017
        create_user_no_commit(adapter, accounts, user, {"name": "Ann"}, "t-1")
    adapter.commit()
    assert adapter.get(team, "T3")["name"] == "Green"
    assert adapter.query(user)["data"] == []


# ---------------------------------------------------------------------------
# Rule 3: nothing is half-saved
# ---------------------------------------------------------------------------


def _nothing_deleted(caller) -> None:
    assert "T1" in stored(caller, "Team")
    assert "M1" in stored(caller, "Member")
    assert stored(caller, "Badge")["B1"]["teamId"] == "T1"


def test_delete_that_fails_leaves_the_dependent_records(caller, database):
    undeletable_team(caller, database)
    assert caller.delete("T1").broke
    _nothing_deleted(caller)
    works(caller)


def test_delete_that_removes_nothing_leaves_the_dependent_records(caller, database):
    sql(
        caller,
        database,
        "CREATE TRIGGER keep BEFORE DELETE ON team BEGIN SELECT RAISE(IGNORE); END",
        "CREATE RULE keep AS ON DELETE TO team DO INSTEAD NOTHING",
    )
    assert "not found" in caller.delete("T1").refused
    _nothing_deleted(caller)


def test_relation_rules_that_fail_halfway_leave_everything(adapter, database):
    """The badge is emptied first, and then the member can't be deleted."""
    adapter.db = adapter  # so the helpers take it
    sql(
        adapter,
        database,
        "CREATE TRIGGER keep BEFORE DELETE ON member BEGIN SELECT RAISE(ABORT, 'kept'); END",
        "CREATE TABLE legacy (m TEXT REFERENCES member (id));;INSERT INTO legacy VALUES ('M1')",
    )
    with pytest.raises(Exception):  # noqa: B017
        adapter.handle_delete_relations(adapter.loader.get_entity("Team"), "T1", adapter.loader)
    _nothing_deleted(adapter)


@pytest.mark.parametrize("database", ["sqlite"], indirect=True)
def test_delete_whose_commit_fails_leaves_nothing_pending(caller, tmp_path):
    """Another process that reads the file blocks the commit, and only the commit."""
    caller.db.conn.execute("PRAGMA busy_timeout = 50")
    reader = sqlite3.connect(tmp_path / "test.db")
    reading = reader.execute("SELECT id FROM team UNION ALL SELECT id FROM team")
    reading.fetchone()
    assert caller.delete("T1").broke
    reader.close()
    _nothing_deleted(caller)


@pytest.mark.parametrize("database", ["sqlite"], indirect=True)
def test_save_with_hooks_whose_commit_fails_leaves_nothing_pending(
    api_caller, after_save, tmp_path
):
    async def hook(ctx):
        return None

    after_save(hook)
    api_caller.db.conn.execute("PRAGMA busy_timeout = 50")
    reader = sqlite3.connect(tmp_path / "test.db")
    reading = reader.execute("SELECT id FROM team UNION ALL SELECT id FROM team")
    reading.fetchone()
    assert api_caller.create("Report", id="R1", name="Q1").broke
    reader.close()
    assert stored(api_caller, "Report") == {}


@pytest.mark.parametrize("database", ["sqlite"], indirect=True)
def test_save_with_hooks_that_cant_be_read_back_leaves_nothing_pending(api_caller, after_save):
    async def hook(ctx):
        return None

    after_save(hook)
    connection = api_caller.db.conn

    def no_reading_reports(action, table, *_):
        denied = action == sqlite3.SQLITE_READ and table == "report"
        return sqlite3.SQLITE_DENY if denied else sqlite3.SQLITE_OK

    connection.set_authorizer(no_reading_reports)
    assert api_caller.create("Report", id="R1", name="Q1").broke
    connection.set_authorizer(None)
    assert api_caller.create(id="T9", name="Later").data  # another request, which commits
    assert stored(api_caller, "Report") == {}

    assert api_caller.create("Report", id="R2", name="Q2").data
    connection.execute(
        "CREATE TRIGGER garble AFTER UPDATE ON report"
        " BEGIN UPDATE report SET name = CAST(x'80' AS TEXT) WHERE id = new.id; END"
    )
    connection.commit()
    assert api_caller.update("R2", "Report", name="New").broke
    assert api_caller.create(id="T10", name="Later").data
    connection.rollback()
    names = connection.execute("SELECT CAST(name AS BLOB) FROM report").fetchall()
    assert [bytes(row[0]) for row in names] == [b"Q2"]


def test_save_that_breaks_after_its_write_leaves_nothing_pending(api_caller, after_save):
    async def hook(ctx):
        return "not a hook result"

    after_save(hook)
    assert api_caller.create("Report", id="R1", name="Q1").broke
    assert stored(api_caller, "Report") == {}


# A plan's before-hooks write a member to the log, and then the request comes to nothing.


@pytest.fixture
def plans(api_caller, after_save, database):
    """Plans to save and delete, whose before-hooks write member L1 without a commit."""
    db, member = api_caller.db, api_caller.loader.get_entity("Member")
    for entity, row in (
        ("Plan", {"id": "P1", "name": "Free"}),
        ("Plan", {"id": "P2", "name": "In use"}),
        ("Step", {"id": "S1", "name": "First", "planId": "P2"}),
    ):
        db.create(api_caller.loader.get_entity(entity), row)

    async def hook(ctx):
        db.create_no_commit(member, {"id": "L1", "name": "Logged"})
        if ctx.record["name"] == "Break":
            raise ValueError("broken")

    after_save(hook)
    return api_caller


def _keep_plans(caller, database: str, how: str) -> None:
    """The database refuses to update or delete a plan, or does nothing when asked to delete."""
    if how == "nothing":
        sql(
            caller,
            database,
            "CREATE TRIGGER keep BEFORE DELETE ON plan BEGIN SELECT RAISE(IGNORE); END",
            "CREATE RULE keep AS ON DELETE TO plan DO INSTEAD NOTHING",
        )
        return
    statements = [
        f"CREATE TRIGGER keep_{verb} BEFORE {verb} ON plan BEGIN SELECT RAISE(ABORT, 'kept'); END"
        for verb in ("UPDATE", "DELETE")
    ]
    sql(
        caller,
        database,
        ";;".join(statements),
        "CREATE FUNCTION keep() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RAISE EXCEPTION 'kept'; END $$;;"
        "CREATE TRIGGER keep BEFORE UPDATE OR DELETE ON plan"
        " FOR EACH ROW EXECUTE FUNCTION keep()",
    )


# What to change in the database first, and the request that then comes to nothing
UNSAVED = {
    "create fails": (None, lambda caller: caller.create("Plan", id="P1", name="Twice")),
    "create aborted": (None, lambda caller: caller.create("Plan", id="P3", name="Break")),
    "update fails": ("error", lambda caller: caller.update("P1", "Plan", name="New")),
    "update aborted": (None, lambda caller: caller.update("P1", "Plan", name="Break")),
    "delete fails": ("error", lambda caller: caller.delete("P1", "Plan")),
    "delete blocked": (None, lambda caller: caller.delete("P2", "Plan")),
    "delete finds nothing": ("nothing", lambda caller: caller.delete("P1", "Plan")),
}


@pytest.mark.parametrize("case", UNSAVED)
def test_before_hook_writes_go_with_a_request_that_comes_to_nothing(plans, database, case):
    how, send = UNSAVED[case]
    if how:
        _keep_plans(plans, database, how)
    # A failed write, and on PostgreSQL a plain read, leave nothing that has to be kept
    assert plans.create(id="T1", name="Twice").broke
    plans.db.conn.execute("SELECT 1").fetchall()
    assert send(plans).data is None
    assert plans.create(id="T9", name="Later").data  # another request, which commits
    plans.db.rollback()
    assert set(stored(plans, "Member")) == {"M1"}
    assert {id: row["name"] for id, row in stored(plans, "Plan").items()} == {
        "P1": "Free",
        "P2": "In use",
    }


def test_before_hook_writes_are_saved_with_the_request(plans):
    for send in (
        lambda: plans.create("Plan", id="P3", name="New"),
        lambda: plans.update("P3", "Plan", name="Newer"),
        lambda: plans.delete("P3", "Plan"),
    ):
        assert send().data
        plans.db.rollback()
        assert set(stored(plans, "Member")) == {"M1", "L1"}
        plans.db.delete(plans.loader.get_entity("Member"), "L1")


def test_cancelled_request_leaves_no_before_hook_writes(api_caller, after_save):
    async def run():
        waiting = asyncio.Event()

        async def hook(ctx):
            member = api_caller.loader.get_entity("Member")
            api_caller.db.create_no_commit(member, {"id": "L1", "name": "Logged"})
            waiting.set()
            await asyncio.Event().wait()

        after_save(hook)
        request = api.CreateRequest(data={"id": "P1", "name": "New"})
        http_request = Request({"type": "http", "headers": [], "state": {}})
        save = asyncio.create_task(api.create_entity("Plan", request, http_request))
        await asyncio.wait_for(waiting.wait(), 10)
        save.cancel()
        with pytest.raises(asyncio.CancelledError):
            await save

    _run(run())
    assert set(stored(api_caller, "Member")) == {"M1"}


@pytest.mark.parametrize("case", ["create fails", "create aborted", "delete blocked"])
def test_work_from_before_the_hooks_survives_their_failing_request(plans, case):
    """It belongs to another request, which can still commit it."""
    report = plans.loader.get_entity("Report")
    plans.db.create_no_commit(report, {"id": "R1", "name": "Q1"})
    assert UNSAVED[case][1](plans).data is None
    plans.db.commit()
    plans.db.rollback()
    assert set(stored(plans, "Report")) == {"R1"}


# Requests for a plan that end without saving once their before-hook has waited
UNSAVED_AFTER_WAITING = {
    "create aborted": ("POST", "Plan", {"data": {"id": "P3", "name": "Refuse"}}),
    "update aborted": ("PUT", "Plan/P1", {"data": {"name": "Refuse"}}),
    "delete aborted": ("DELETE", "Plan/P3", None),
    "create fails": ("POST", "Plan", {"data": {"id": "P1", "name": "Twice"}}),
}


@pytest.mark.parametrize("case", UNSAVED_AFTER_WAITING)
def test_save_that_waits_for_its_commit_survives_a_request_that_ends_unsaved(
    api_caller, after_save, case
):
    """The save starts while the other request's before-hook waits, and ends after it."""
    plan = api_caller.loader.get_entity("Plan")
    api_caller.db.create(plan, {"id": "P1", "name": "Free"})
    if case == "delete aborted":
        api_caller.db.create(plan, {"id": "P3", "name": "Refuse"})
    method, path, body = UNSAVED_AFTER_WAITING[case]

    async def run():
        waiting = {"Plan": asyncio.Event(), "Report": asyncio.Event()}
        carry_on = {"Plan": asyncio.Event(), "Report": asyncio.Event()}

        async def hook(ctx):
            waiting[ctx.entity_name].set()
            await asyncio.wait_for(carry_on[ctx.entity_name].wait(), 10)
            if ctx.record["name"] == "Refuse":
                return HookResult(abort="refused")

        after_save(hook)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            unsaved = asyncio.create_task(
                client.request(method, f"/api/entities/{path}", json=body)
            )
            await asyncio.wait_for(waiting["Plan"].wait(), 10)
            report = {"data": {"id": "R1", "name": "Q1"}}
            save = asyncio.create_task(client.post("/api/entities/Report", json=report))
            await asyncio.wait_for(waiting["Report"].wait(), 10)
            carry_on["Plan"].set()
            refused = await unsaved
            carry_on["Report"].set()
            return refused, await save

    refused, saved = _run(run())
    assert refused.status_code == (500 if case == "create fails" else 422)
    assert saved.status_code == 201
    # Another connection sees only what is committed
    other = create_adapter(DatabaseConfig.from_env())
    other.connect()
    try:
        assert other.get(api_caller.loader.get_entity("Report"), "R1")["name"] == "Q1"
        assert other.get(plan, "P1")["name"] == "Free"
    finally:
        other.close()

    # With no save waiting any more, a before-hook's write is undone again
    member = api_caller.loader.get_entity("Member")

    async def write_and_refuse(ctx):
        api_caller.db.create_no_commit(member, {"id": "L1", "name": "Logged"})
        return HookResult(abort="refused")

    after_save(write_and_refuse)
    assert api_caller.create("Plan", id="P4", name="New").refused
    assert set(stored(api_caller, "Member")) == {"M1"}


def test_uncommitted_work_is_told_from_reading(adapter):
    team = adapter.loader.get_entity("Team")
    assert not adapter.has_uncommitted_work()
    adapter.conn.execute("SELECT 1").fetchall()  # on PostgreSQL this opens a transaction
    assert not adapter.has_uncommitted_work()
    adapter.rollback()
    with pytest.raises(Exception):  # noqa: B017
        adapter.create_no_commit(team, {"id": "T1", "name": "Twice"})
    assert not adapter.has_uncommitted_work()
    adapter.update_no_commit(team, "T1", {"name": "Pink"})
    assert adapter.has_uncommitted_work()
    adapter.commit()
    assert not adapter.has_uncommitted_work()


def test_delete_still_runs_the_relation_rules(caller):
    assert caller.delete("T1").data
    caller.db.rollback()
    assert set(stored(caller, "Team")) == {"T2"}
    assert stored(caller, "Member") == {}
    assert stored(caller, "Badge")["B1"]["teamId"] is None


# ---------------------------------------------------------------------------
# Rule 4: a check that fails doesn't count as passed
# ---------------------------------------------------------------------------


def test_delete_stops_when_a_relation_check_fails(caller, database):
    """Nobody can tell whether a lease refers to the team, so it stays."""
    sql(
        caller,
        database,
        "DROP TABLE lease;;CREATE VIEW lease AS SELECT abs(-9223372036854775807 - 1) AS id,"
        " id AS teamId FROM team",
        "DROP TABLE lease;;CREATE VIEW lease AS SELECT (1 / (size - size))::text AS id, id AS"
        ' "teamId" FROM team',
    )
    assert caller.delete("T1").broke
    _nothing_deleted(caller)
    works(caller)


def test_delete_stops_when_a_relation_check_needs_a_missing_function(caller, database):
    """Only a missing table or column means that nothing refers to the team."""
    sql(
        caller,
        database,
        "ALTER TABLE lease RENAME TO lease_source;;"
        "INSERT INTO lease_source (id, name, teamId) VALUES ('L1', 'Lease', 'T1');;"
        "CREATE VIEW lease AS SELECT id, name, teamId FROM lease_source WHERE is_active(name)",
        "ALTER TABLE lease RENAME TO lease_source;;"
        "INSERT INTO lease_source (id, name, \"teamId\") VALUES ('L1', 'Lease', 'T1');;"
        "CREATE FUNCTION is_active(text) RETURNS boolean LANGUAGE plpgsql"
        " AS $$ BEGIN RETURN not_there($1); END $$;;"
        'CREATE VIEW lease AS SELECT id, name, "teamId" FROM lease_source WHERE is_active(name)',
    )
    assert caller.delete("T1").broke
    _nothing_deleted(caller)
    works(caller)


@pytest.mark.parametrize("missing", ["table", "column"])
def test_delete_goes_through_when_nothing_can_refer_to_the_record(caller, missing):
    change = "DROP TABLE lease" if missing == "table" else 'ALTER TABLE lease DROP "teamId"'
    caller.db.conn.execute(change)
    caller.db.commit()
    assert caller.delete("T1").data
    assert set(stored(caller, "Team")) == {"T2"}


# ---------------------------------------------------------------------------
# Rule 5: a clear refusal for a value the database can't use
# ---------------------------------------------------------------------------

A_NUMBER = "a number the database can store"
VALID_TEXT = "text without NUL or other invalid characters"
IN_LIST = "a list of values, each of them "
IN_PAIR = "a list of two values, each of them "

REFUSED_BY_BOTH = [
    ("name", "eq", [5], "text"),
    ("name", "neq", {"a": 1}, "text"),
    ("name", "in", ["Red", [5]], IN_LIST + "text"),
    ("name", "notIn", [{"a": 1}], IN_LIST + "text"),
    ("name", "between", ["A", [5]], IN_PAIR + "text"),
    ("name", "gt", 2**70, "text"),
    ("name", "contains", "\ud800", VALID_TEXT),
    ("founded", "gte", [2026], "text"),
    ("size", "eq", [5], A_NUMBER),
    ("size", "lt", {"a": 1}, A_NUMBER),
    ("size", "in", [5, [9]], IN_LIST + A_NUMBER),
    ("size", "between", [1, {}], IN_PAIR + A_NUMBER),
    ("size", "lt", 10**400, A_NUMBER),
]
REFUSED_BY_POSTGRESQL = [
    ("name", "eq", 5, "text"),
    ("name", "eq", True, "text"),
    ("name", "in", ["Red", 5], IN_LIST + "text"),
    ("name", "between", [1, 9], IN_PAIR + "text"),
    ("name", "eq", "a\0b", VALID_TEXT),
    ("name", "startsWith", "a\0b", VALID_TEXT),
    ("founded", "lt", 2026, "text"),
    ("size", "eq", "many", A_NUMBER),
    ("size", "eq", True, A_NUMBER),
    ("size", "gt", "1e999", A_NUMBER),
    ("size", "notIn", [5, "many"], IN_LIST + A_NUMBER),
    ("size", "contains", "5", "a field that holds text"),
    ("size", "startsWith", 5, "a field that holds text"),
]


def test_refusal_names_the_field_and_what_it_needs(caller, database):
    cases = REFUSED_BY_BOTH + (REFUSED_BY_POSTGRESQL if database == "postgresql" else [])
    for field, operator, value, needs in cases:
        expected = f"Filter operator '{operator}' for field '{field}' needs {needs}"
        if value == "\ud800":  # no HTTP client can send it as it is; the adapter gets it
            with pytest.raises(InvalidQueryError) as refused:
                caller.db.query(
                    caller.loader.get_entity("Team"), filter=where(field, operator, value)
                )
            assert str(refused.value) == expected
            continue
        filter = where(field, operator, value)
        assert caller.query(filter=filter).refused == expected
        assert caller.aggregate(measures=COUNT, filter=filter).refused == expected
        works(caller)


def test_text_too_long_to_look_for_is_refused(caller, database):
    """SQLite takes a pattern of 50,000 bytes, with the % signs; PostgreSQL has no such limit."""
    for field, operator, longest in (
        ("name", "contains", 49_998),
        ("name", "startsWith", 49_999),
        *([("size", "contains", 49_998)] if database == "sqlite" else []),
    ):
        for length in (longest, 50_000):
            filter = where(field, operator, "x" * length)
            for reply, answer in (
                (caller.query(filter=filter), []),
                (caller.aggregate(measures=COUNT, filter=filter), [{"n": 0}]),
            ):
                if length == longest or database == "postgresql":
                    assert reply.data == answer
                else:
                    needs = f"Filter operator '{operator}' for field '{field}' needs shorter text"
                    assert reply.refused == needs
        works(caller)


def test_refusal_is_about_the_condition_that_fails(caller):
    """Not about one before it that looks odd and is answered all the same."""
    inner = {"operator": "or", "conditions": where("size", "lt", [9])["conditions"]}
    filter = {"conditions": [*where("size", "gt", "5")["conditions"], inner]}
    expected = f"Filter operator 'lt' for field 'size' needs {A_NUMBER}"
    assert caller.query(filter=filter).refused == expected
    assert caller.aggregate(measures=COUNT, filter=filter).refused == expected


@pytest.mark.parametrize("database", ["postgresql"], indirect=True)
def test_refusal_is_never_about_the_tenant_condition(adapter):
    note = adapter.loader.get_entity("Note")
    with pytest.raises(Exception) as failure:
        adapter.query(note, filter=with_tenant_filter(note, "t\0", where("name", "eq", "x")))
    assert not isinstance(failure.value, InvalidQueryError)
    with pytest.raises(InvalidQueryError, match="'eq' for field 'name' needs text"):
        adapter.query(note, filter=with_tenant_filter(note, "t-1", where("name", "eq", 5)))


# ---------------------------------------------------------------------------
# Rule 6: what was answered still is
# ---------------------------------------------------------------------------

ANSWERED = {
    "sqlite": [
        ("name", "eq", 5, []),
        ("name", "gt", 5, ["T1", "T2"]),
        ("size", "lt", "many", ["T1", "T2"]),
        ("size", "eq", "5", ["T1"]),
        ("size", "contains", "5", ["T1"]),
        ("name", "eq", "a\0b", []),
        ("name", "contains", 5, []),
    ],
    "postgresql": [
        ("size", "eq", "5", ["T1"]),
        ("size", "in", ["5", 9, None], ["T1", "T2"]),
        ("size", "lt", "Infinity", ["T1", "T2"]),
        ("size", "eq", None, []),
        ("name", "neq", None, []),
        ("name", "contains", 5, []),
        ("size", "lt", 2**70, ["T1", "T2"]),
        ("name", "eq", ["Red"], []),
    ],
}


def test_filters_that_were_answered_still_are(caller, database):
    for field, operator, value, expected in ANSWERED[database]:
        reply = caller.query(filter=where(field, operator, value), sort=[{"field": "id"}])
        assert reply.data is not None, (field, operator, value, reply.refused)
        assert [row["id"] for row in reply.data] == expected, (field, operator, value)


# ---------------------------------------------------------------------------
# Rule 7: a problem of the server isn't the caller's fault
# ---------------------------------------------------------------------------


def test_missing_table_or_column_is_not_a_refusal(caller):
    odd = where("name", "eq", [5])  # refused if the table were there
    caller.db.conn.execute("ALTER TABLE team RENAME TO elsewhere")
    caller.db.commit()
    assert caller.query(filter=odd).broke
    assert caller.aggregate(measures=COUNT, filter=odd).broke
    caller.db.conn.execute("ALTER TABLE elsewhere RENAME TO team")
    caller.db.conn.execute("ALTER TABLE team RENAME founded TO started")
    caller.db.commit()
    assert caller.query(filter=where("founded", "eq", [5])).broke
    assert caller.query(fields=["id"], filter=where("name", "eq", "Red")).data


@pytest.mark.parametrize("database", ["postgresql"], indirect=True)
def test_failure_outside_the_filter_is_not_a_refusal(caller):
    """The value looks odd, but the database can use it; the sum and the date are to blame."""
    odd = where("size", "gt", "1")
    assert caller.aggregate(measures=SUM_OF_TEXT, filter=odd).broke
    assert caller.aggregate(**BY_MONTH, filter=odd).broke
    works(caller)


@pytest.mark.parametrize("database", ["postgresql"], indirect=True)
def test_lock_is_not_a_refusal(caller):
    import psycopg

    caller.db.conn.execute("SET lock_timeout = '50ms'")
    caller.db.commit()
    with psycopg.connect(os.environ["DATABASE_URL"]) as other:
        other.execute("LOCK TABLE team IN ACCESS EXCLUSIVE MODE")
        assert caller.query(filter=where("size", "eq", "5")).broke
        other.rollback()
    works(caller)


# ---------------------------------------------------------------------------
# Worker threads share the connection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("database", ["postgresql"], indirect=True)
def test_threads_dont_get_in_each_others_way(adapter):
    team = adapter.loader.get_entity("Team")

    def work(number: int) -> None:
        for turn in range(20):
            with pytest.raises(InvalidQueryError):
                adapter.query(team, filter=where("name", "eq", 5))
            assert adapter.get(team, "T1")["name"] == "Red"
            adapter.create(team, {"id": f"W{number}-{turn}", "name": "x"})
            adapter.initialize_entity(team)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(work, range(4)))
    assert adapter.query(team)["pagination"]["total"] == 82
