"""Boolean and checkbox fields work the same on SQLite and PostgreSQL (MF-065).

Both field types live in INTEGER columns holding 1, 0 or null. These tests check
saves (create, update, defaults, hooks, unique validation and all four adapter save
methods), filters (queries, aggregates, nested groups and refusals) and non-boolean
guards on both databases, through the API, the MCP tools and the adapter.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. Each test works in a schema of its own.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import Client

import metaforge.mcp.server as server_module
from metaforge.api.app import app
from metaforge.hooks import HookRegistry
from metaforge.metadata.loader import EntityModel, MetadataLoader
from metaforge.persistence.config import DatabaseConfig, create_adapter
from metaforge.persistence.filters import with_tenant_filter

api = sys.modules["metaforge.api.app"]

# Read at import: the fixtures change the variable while a test runs.
_PG_URL = os.environ.get("DATABASE_URL", "")

COUNT = [{"field": "*", "aggregate": "count", "label": "n"}]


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


ENTITIES = [
    _entity(
        "Item",
        "IT",
        {"name": "name", "type": "text"},
        {"name": "count", "type": "number"},
        {"name": "active", "type": "boolean"},
        {"name": "verified", "type": "checkbox"},
        {"name": "enabled", "type": "boolean", "default": True},
        {"name": "flagged", "type": "checkbox", "default": False},
    ),
    _entity(
        "Setting",
        "ST",
        {"name": "name", "type": "text"},
        {"name": "active", "type": "boolean", "default": True},
        {"name": "verified", "type": "checkbox", "validation": {"required": True}},
        validators=[
            {
                "type": "unique",
                "params": {"fields": ["name", "active"]},
                "message": "Duplicate setting",
                "code": "DUPLICATE_SETTING",
            }
        ],
    ),
    _entity(
        "Hooked",
        "HK",
        {"name": "name", "type": "text"},
        {"name": "active", "type": "boolean"},
        {"name": "verified", "type": "checkbox"},
        hooks={
            "beforeSave": [{"name": "mf065_before", "on": ["create", "update"]}],
            "afterSave": [{"name": "mf065_after", "on": ["create", "update"]}],
        },
    ),
    _entity(
        "Note",
        "NT",
        {"name": "tenantId", "type": "text"},
        {"name": "active", "type": "boolean"},
    ),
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

    schema = f"mf065_{uuid.uuid4().hex}"
    plain = _PG_URL.replace("postgresql+psycopg://", "postgresql://")
    joint = "&" if "?" in _PG_URL else "?"
    monkeypatch.setenv("DATABASE_URL", f"{_PG_URL}{joint}options=-csearch_path%3D{schema}")
    with psycopg.connect(plain, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            yield request.param
        finally:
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
        self.db, self.loader = api.db, api.metadata_loader

    def _send(self, method: str, path: str, body: dict | None = None) -> Reply:
        response = self.client.request(method, f"/api/{path}", json=body)
        if response.status_code == 500:
            return Reply()
        payload = response.json()
        if response.is_success:
            return Reply(payload.get("data", True))
        return Reply(refused=payload.get("detail") or payload["errors"])

    def query(self, entity="Item", **request) -> Reply:
        return self._send("POST", f"query/{entity}", request)

    def aggregate(self, entity="Item", **request) -> Reply:
        body = {
            {"group_by": "groupBy", "date_trunc": "dateTrunc"}.get(k, k): v
            for k, v in request.items()
        }
        return self._send("POST", f"aggregate/{entity}", body)

    def get(self, id: str, entity="Item") -> Reply:
        return self._send("GET", f"entities/{entity}/{quote(id, safe='')}")

    def create(self, entity="Item", **data) -> Reply:
        return self._send("POST", f"entities/{entity}", {"data": data})

    def update(self, id: str, entity="Item", **data) -> Reply:
        return self._send("PUT", f"entities/{entity}/{id}", {"data": data})


class McpCaller:
    def __init__(self, services):
        self.db, self.loader = services.db, services.metadata_loader

    def _call(self, tool: str, entity: str, **request) -> Reply:
        async def call():
            async with Client(server_module.mcp) as client:
                return await client.call_tool(
                    tool, {"entity": entity, **request}, raise_on_error=False
                )

        result = _run(call())
        if result.is_error:
            return Reply()
        payload = result.structured_content
        refused = payload.get("error") or payload.get("errors")
        return Reply(refused=refused) if refused else Reply(payload.get("data", True))

    def query(self, entity="Item", **request) -> Reply:
        return self._call("query_records", entity, **request)

    def aggregate(self, entity="Item", **request) -> Reply:
        return self._call("aggregate_records", entity, **request)

    def get(self, id: str, entity="Item") -> Reply:
        return self._call("get_record", entity, id=id)

    def create(self, entity="Item", **data) -> Reply:
        return self._call("create_record", entity, data=data)

    def update(self, id: str, entity="Item", **data) -> Reply:
        return self._call("update_record", entity, id=id, data=data)


def _metadata(tmp_path, monkeypatch) -> None:
    entities = tmp_path / "metadata" / "entities"
    entities.mkdir(parents=True)
    for document in ENTITIES:
        (entities / f"{document['entity']}.yaml").write_text(yaml.safe_dump(document))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def api_caller(database, tmp_path, monkeypatch):
    _metadata(tmp_path, monkeypatch)
    monkeypatch.setattr(app.router, "lifespan_context", app.router.lifespan_context)
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield ApiCaller(client)


@pytest.fixture
def mcp_caller(database, tmp_path, monkeypatch):
    _metadata(tmp_path, monkeypatch)
    monkeypatch.delenv("METAFORGE_MCP_USER_ID", raising=False)
    server_module._services = None
    services = server_module._get_services()
    try:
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
    db = create_adapter(DatabaseConfig.from_env())
    db.connect()
    db.loader = MetadataLoader.from_documents(ENTITIES)
    for name in db.loader.list_entities():
        db.initialize_entity(db.loader.get_entity(name))
    yield db
    db.close()


@pytest.fixture
def hooks():
    kept = HookRegistry._hooks.copy()
    yield HookRegistry._hooks
    HookRegistry._hooks.clear()
    HookRegistry._hooks.update(kept)


def cond(field: str, operator: str, value: Any = None) -> dict:
    return {"field": field, "operator": operator, "value": value}


def where(field: str, operator: str, value: Any = None) -> dict:
    return {"conditions": [cond(field, operator, value)]}


def assert_int(value: Any, expected: int | None) -> None:
    """Boolean fields come back as int 1/0 or None, never Python bool."""
    if expected is None:
        assert value is None
    else:
        assert type(value) is int and value == expected


# ---------------------------------------------------------------------------
# Rules 1 & 4: creates, updates, defaults, hooks, unique validator, adapter
# ---------------------------------------------------------------------------


def test_create_update_and_defaults(caller):
    # Defaults applied without caller mentioning the fields
    defaulted = caller.create(id="I1", name="Defaulted")
    assert defaulted.data is not None, defaulted
    assert_int(defaulted.data["enabled"], 1)
    assert_int(defaulted.data["flagged"], 0)
    assert_int(defaulted.data["active"], None)
    assert_int(defaulted.data["verified"], None)

    # Explicit true and false on both boolean and checkbox, overriding defaults too
    created = caller.create(
        id="I2", name="Explicit", active=True, verified=False, enabled=False, flagged=True
    )
    assert created.data is not None, created
    for field, expected in (("active", 1), ("verified", 0), ("enabled", 0), ("flagged", 1)):
        assert_int(created.data[field], expected)

    # Update flips all four, and sets active back to null
    updated = caller.update(
        "I2", active=False, verified=True, enabled=True, flagged=False
    )
    assert updated.data is not None, updated
    for field, expected in (("active", 0), ("verified", 1), ("enabled", 1), ("flagged", 0)):
        assert_int(updated.data[field], expected)

    cleared = caller.update("I2", active=None)
    assert cleared.data is not None, cleared
    assert_int(cleared.data["active"], None)

    # Get and query return the exact same 1/0/None integers
    fetched = caller.get("I2")
    assert_int(fetched.data["active"], None)
    assert_int(fetched.data["verified"], 1)
    queried = caller.query(filter=where("id", "eq", "I2")).data
    assert len(queried) == 1
    assert_int(queried[0]["verified"], 1)
    assert_int(queried[0]["flagged"], 0)


def test_unique_validator_with_boolean_field(caller):
    first = caller.create("Setting", id="S1", name="alerts", verified=True)
    assert first.data is not None, first
    assert_int(first.data["active"], 1)
    assert_int(first.data["verified"], 1)

    dup = caller.create("Setting", id="S2", name="alerts", active=True, verified="true")
    assert dup.data is None and dup.refused
    assert any(err.get("code") == "DUPLICATE_SETTING" for err in dup.refused)

    second = caller.create("Setting", id="S2", name="alerts", active=False, verified="false")
    assert second.data is not None, second
    assert_int(second.data["active"], 0)
    assert_int(second.data["verified"], 0)

    dup_text = caller.create("Setting", id="S3", name="alerts", active="false", verified=False)
    assert dup_text.data is None and dup_text.refused
    assert any(err.get("code") == "DUPLICATE_SETTING" for err in dup_text.refused)

    conflict = caller.update("S2", "Setting", active=True)
    assert conflict.data is None and conflict.refused
    assert any(err.get("code") == "DUPLICATE_SETTING" for err in conflict.refused)

    renamed = caller.update("S2", "Setting", name="other", active=True)
    assert renamed.data is not None, renamed
    assert_int(renamed.data["active"], 1)


def test_hooks_writing_booleans(api_caller, hooks):
    async def before(ctx):
        if ctx.operation.value == "create":
            ctx.record["active"] = True
            ctx.record["verified"] = "true"
        else:
            ctx.record["active"] = False
            ctx.record["verified"] = "false"

    async def after(ctx):
        return None

    hooks["mf065_before"] = before
    hooks["mf065_after"] = after

    created = api_caller.create("Hooked", id="H1", name="One")
    assert created.data is not None, created
    assert_int(created.data["active"], 1)
    assert_int(created.data["verified"], 1)

    updated = api_caller.update("H1", "Hooked", name="Two")
    assert updated.data is not None, updated
    assert_int(updated.data["active"], 0)
    assert_int(updated.data["verified"], 0)


def test_adapter_four_save_methods_and_no_in_place_mutation(adapter):
    item = adapter.loader.get_entity("Item")

    c1 = {"id": "A1", "name": "c", "active": True, "verified": "false"}
    saved = adapter.create(item, c1)
    assert_int(saved["active"], 1)
    assert_int(saved["verified"], 0)
    assert c1["active"] is True and c1["verified"] == "false"

    u1 = {"active": False, "verified": "true"}
    updated = adapter.update(item, "A1", u1)
    assert_int(updated["active"], 0)
    assert_int(updated["verified"], 1)
    assert u1["active"] is False and u1["verified"] == "true"

    c2 = {"id": "A2", "name": "nc", "active": "true", "verified": False}
    saved_nc = adapter.create_no_commit(item, c2)
    adapter.commit()
    assert_int(saved_nc["active"], 1)
    assert_int(saved_nc["verified"], 0)
    assert c2["active"] == "true" and c2["verified"] is False

    u2 = {"active": "false", "verified": True}
    updated_nc = adapter.update_no_commit(item, "A2", u2)
    adapter.commit()
    assert_int(updated_nc["active"], 0)
    assert_int(updated_nc["verified"], 1)
    assert u2["active"] == "false" and u2["verified"] is True


# ---------------------------------------------------------------------------
# Rule 2: "true" and "false" text, and no other text
# ---------------------------------------------------------------------------


def test_text_true_and_false_in_saves_and_filters(caller, database):
    created = caller.create(id="T1", name="TextBool", active="true", verified="false")
    assert created.data is not None, created
    assert_int(created.data["active"], 1)
    assert_int(created.data["verified"], 0)

    for field, val in (
        ("active", True),
        ("active", "true"),
        ("verified", False),
        ("verified", "false"),
    ):
        found = caller.query(filter=where(field, "eq", val))
        assert [row["id"] for row in found.data] == ["T1"], (field, val)

    updated = caller.update("T1", active="false", verified="true")
    assert updated.data is not None, updated
    assert_int(updated.data["active"], 0)
    assert_int(updated.data["verified"], 1)

    for field, val in (
        ("active", False),
        ("active", "false"),
        ("verified", True),
        ("verified", "true"),
    ):
        found = caller.query(filter=where(field, "eq", val))
        assert [row["id"] for row in found.data] == ["T1"], (field, val)

    # Other words ("True", "yes", "on") are never converted; rows holding them stay as stored
    if database == "sqlite":
        for idx, raw in enumerate(("True", "yes", "on"), start=1):
            caller.db.conn.execute(
                "INSERT INTO item (id, name, active, verified) VALUES (?, ?, ?, ?)",
                (f"L{idx}", raw, raw, raw),
            )
        caller.db.commit()
        assert [r["id"] for r in caller.query(filter=where("active", "eq", True)).data] == []
        assert [r["id"] for r in caller.query(filter=where("active", "eq", "true")).data] == []
        for idx, raw in enumerate(("True", "yes", "on"), start=1):
            found = caller.query(filter=where("active", "eq", raw)).data
            assert [(r["id"], r["active"]) for r in found] == [(f"L{idx}", raw)]
    else:
        for raw in ("True", "yes", "on"):
            assert caller.create(id=f"B-{raw}", name=raw, active=raw).broke
            expected = "Filter operator 'eq' for field 'active' needs true or false"
            assert caller.query(filter=where("active", "eq", raw)).refused == expected


@pytest.mark.parametrize("database", ["sqlite"], indirect=True)
def test_existing_text_true_converted_on_next_save(caller):
    """A record already holding "true" keeps it until saved; any save stores 1."""
    caller.db.conn.execute("INSERT INTO item (id, name, active) VALUES ('L1', 'Old', 'true')")
    caller.db.commit()

    before = caller.get("L1")
    assert before.data is not None, before
    assert before.data["active"] == "true"
    stored_before = caller.db.conn.execute(
        "SELECT typeof(active), active FROM item WHERE id = 'L1'"
    ).fetchone()
    assert tuple(stored_before) == ("text", "true")

    updated = caller.update("L1", name="New")
    assert updated.data is not None, updated
    assert updated.data["name"] == "New"
    assert_int(updated.data["active"], 1)
    stored_after = caller.db.conn.execute(
        "SELECT typeof(active), active FROM item WHERE id = 'L1'"
    ).fetchone()
    assert tuple(stored_after) == ("integer", 1)

    found = caller.query(filter=where("active", "eq", True))
    assert [r["id"] for r in found.data] == ["L1"]


# ---------------------------------------------------------------------------
# Rule 3: filters across all operators, nested groups, queries & aggregates
# ---------------------------------------------------------------------------

FILTER_CASES = [
    ("eq", True, ["I1"]),
    ("eq", False, ["I2"]),
    ("eq", "true", ["I1"]),
    ("eq", "false", ["I2"]),
    ("eq", 1, ["I1"]),
    ("eq", 0, ["I2"]),
    ("eq", None, []),
    ("neq", True, ["I2", "I3"]),
    ("neq", False, ["I1", "I3"]),
    ("neq", "true", ["I2", "I3"]),
    ("neq", "false", ["I1", "I3"]),
    ("neq", 1, ["I2", "I3"]),
    ("neq", 0, ["I1", "I3"]),
    ("neq", None, []),
    ("gt", False, ["I1"]),
    ("gt", True, []),
    ("gt", "false", ["I1"]),
    ("gt", "true", []),
    ("gte", False, ["I1", "I2"]),
    ("gte", True, ["I1"]),
    ("gte", "false", ["I1", "I2"]),
    ("gte", "true", ["I1"]),
    ("lt", True, ["I2"]),
    ("lt", False, []),
    ("lt", "true", ["I2"]),
    ("lt", "false", []),
    ("lte", True, ["I1", "I2"]),
    ("lte", False, ["I2"]),
    ("lte", "true", ["I1", "I2"]),
    ("lte", "false", ["I2"]),
    ("in", [True], ["I1"]),
    ("in", [False], ["I2"]),
    ("in", ["true", "false"], ["I1", "I2"]),
    ("in", [True, 1, None], ["I1"]),
    ("in", [False, "true"], ["I1", "I2"]),
    ("in", [], []),
    ("notIn", [True], ["I2", "I3"]),
    ("notIn", [False], ["I1", "I3"]),
    ("notIn", ["true"], ["I2", "I3"]),
    ("notIn", [True, 1], ["I2", "I3"]),
    ("notIn", [True, 1, None], []),
    ("notIn", [], ["I1", "I2", "I3"]),
    ("between", [False, True], ["I1", "I2"]),
    ("between", ["false", "true"], ["I1", "I2"]),
    ("between", [True, True], ["I1"]),
    ("between", [False, False], ["I2"]),
    ("isNull", None, ["I3"]),
    ("isNotNull", None, ["I1", "I2"]),
]


def test_boolean_filters_in_query_and_aggregate(caller):
    assert caller.create(id="I1", name="One", active=True, verified=True).data
    assert caller.create(id="I2", name="Two", active=False, verified=False).data
    assert caller.create(id="I3", name="Three", active=None, verified=None).data

    for field in ("active", "verified"):
        for operator, value, expected in FILTER_CASES:
            flt = where(field, operator, value)
            q = caller.query(filter=flt, sort=[{"field": "id"}])
            assert q.data is not None, (field, operator, value, q.refused)
            assert [r["id"] for r in q.data] == expected, (field, operator, value)

            a = caller.aggregate(measures=COUNT, filter=flt)
            assert a.data == [{"n": len(expected)}], (field, operator, value, a)

    # Nested groups combining boolean and checkbox
    nested = {
        "operator": "or",
        "conditions": [
            {
                "operator": "and",
                "conditions": [cond("active", "eq", True), cond("verified", "eq", "true")],
            },
            {
                "operator": "and",
                "conditions": [cond("active", "isNull"), cond("verified", "neq", False)],
            },
        ],
    }
    q = caller.query(filter=nested, sort=[{"field": "id"}])
    assert [r["id"] for r in q.data] == ["I1", "I3"]
    assert caller.aggregate(measures=COUNT, filter=nested).data == [{"n": 2}]

    # Grouping by a boolean field returns 0, 1 and null (Rule 4)
    grouped = caller.aggregate(measures=COUNT, group_by=["active"]).data
    by_val = {(type(r["active"]), r["active"]): r["n"] for r in grouped}
    assert by_val == {(int, 0): 1, (int, 1): 1, (type(None), None): 1}


def test_contains_and_starts_with_unchanged(caller, database):
    assert caller.create(id="I1", name="One", active=True).data
    if database == "sqlite":
        caller.db.conn.execute(
            "INSERT INTO item (id, name, active) VALUES ('L1', 'Legacy', 'True')"
        )
        caller.db.commit()
        for op in ("contains", "startsWith"):
            found = caller.query(filter=where("active", op, True)).data
            assert [r["id"] for r in found] == ["L1"], op
        ones = caller.query(filter=where("active", "contains", "1")).data
        assert [r["id"] for r in ones] == ["I1"]
    else:
        for op, val in (("contains", True), ("contains", "true"), ("startsWith", False)):
            expected = f"Filter operator '{op}' for field 'active' needs a field that holds text"
            flt = where("active", op, val)
            assert caller.query(filter=flt).refused == expected
            assert caller.aggregate(measures=COUNT, filter=flt).refused == expected


def test_tenant_filter_on_entity_missing_tenant_field(adapter):
    note = adapter.loader.get_entity("Note")
    adapter.create(note, {"id": "N1", "tenantId": "t1", "active": True})
    adapter.create(note, {"id": "N2", "tenantId": "t2", "active": True})
    adapter.create(note, {"id": "N3", "tenantId": "t1", "active": False})

    # Simulates readable_entity() omitting tenantId while with_tenant_filter() adds it
    without_tenant = EntityModel(
        name=note.name,
        display_name=note.display_name,
        plural_name=note.plural_name,
        primary_key=note.primary_key,
        fields=[f for f in note.fields if f.name != "tenantId"],
        scope=note.scope,
    )
    flt = with_tenant_filter(note, "t1", where("active", "eq", True))
    rows = adapter.query(without_tenant, filter=flt)["data"]
    assert [r["id"] for r in rows] == ["N1"]


# ---------------------------------------------------------------------------
# Rule 5: wrong values refused with "true or false"
# ---------------------------------------------------------------------------

IN_LIST = "a list of values, each of them "
IN_PAIR = "a list of two values, each of them "

REFUSED_BY_BOTH = [
    ("active", "eq", [True], "true or false"),
    ("verified", "neq", {"a": 1}, "true or false"),
    ("active", "in", [True, [1]], IN_LIST + "true or false"),
    ("verified", "between", [False, {}], IN_PAIR + "true or false"),
]

REFUSED_BY_PG = [
    ("active", "eq", "yes", "true or false"),
    ("active", "eq", "True", "true or false"),
    ("verified", "eq", "on", "true or false"),
    ("active", "in", [True, "yes"], IN_LIST + "true or false"),
    ("active", "notIn", ["false", "no"], IN_LIST + "true or false"),
    ("verified", "between", [False, "maybe"], IN_PAIR + "true or false"),
]


def test_wrong_values_in_boolean_filters_refused(caller, database):
    cases = REFUSED_BY_BOTH + (REFUSED_BY_PG if database == "postgresql" else [])
    for field, operator, value, needs in cases:
        flt = where(field, operator, value)
        expected = f"Filter operator '{operator}' for field '{field}' needs {needs}"
        assert caller.query(filter=flt).refused == expected, (field, operator, value)
        assert caller.aggregate(measures=COUNT, filter=flt).refused == expected, (
            field,
            operator,
            value,
        )


# ---------------------------------------------------------------------------
# Rule 6: non-boolean fields, real PG boolean columns and schema unchanged
# ---------------------------------------------------------------------------


def test_non_boolean_fields_and_schema_unchanged(caller, database):
    created = caller.create(
        id="I1", name="true", count=1, active=1, verified=0, enabled=1, flagged=0
    )
    assert created.data is not None, created
    assert created.data["name"] == "true"
    assert created.data["count"] == 1
    assert_int(created.data["active"], 1)
    assert_int(created.data["verified"], 0)

    assert [r["id"] for r in caller.query(filter=where("name", "eq", "true")).data] == ["I1"]

    if database == "sqlite":
        cols = {
            row[1]: row[2]
            for row in caller.db.conn.execute("PRAGMA table_info(item)").fetchall()
        }
        assert cols["active"] == "INTEGER"
        assert cols["verified"] == "INTEGER"
    else:
        assert (
            caller.query(filter=where("name", "eq", True)).refused
            == "Filter operator 'eq' for field 'name' needs text"
        )
        assert (
            caller.query(filter=where("count", "eq", True)).refused
            == "Filter operator 'eq' for field 'count' needs a number the database can store"
        )
        rows = caller.db.conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = 'item'"
            " AND column_name IN ('active', 'verified')"
        ).fetchall()
        assert {r["column_name"]: r["data_type"] for r in rows} == {
            "active": "integer",
            "verified": "integer",
        }
        # No global bool converter on the psycopg connection: real BOOLEAN tables still take bool
        caller.db.conn.execute("CREATE TABLE native_bool (flag BOOLEAN)")
        caller.db.conn.execute("INSERT INTO native_bool (flag) VALUES (%s)", [True])
        caller.db.commit()
        row = caller.db.conn.execute("SELECT flag FROM native_bool").fetchone()
        assert row["flag"] is True
