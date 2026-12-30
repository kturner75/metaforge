"""Datasets through the API and the MCP tools: who gets what (MF-053).

Two tenants and four roles, on SQLite and PostgreSQL. Tenant "other" holds
values no filter can read, so a run that so much as looked at them would fail.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They work in a schema of their own and drop only that.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from fastmcp import Client

METADATA = Path(__file__).parent.parent.parent / "metadata"
_PG_URL = os.environ.get("DATABASE_URL", "")  # at import: other tests change it
HASH = "hash-never-shown"


def entity(name: str, *fields: dict, scope: str = "tenant", policies: dict | None = None) -> dict:
    tenant = [relation("tenantId", "Tenant")] if scope == "tenant" else []
    return {
        "entity": name,
        "abbreviation": name[:3].upper(),
        "displayName": name,
        "pluralName": f"{name}s",
        "scope": scope,
        "fields": [{"name": "id", "type": "id", "primaryKey": True}, *tenant, *fields],
        "permissions": {
            "access": {"read": "readonly"},
            "fieldPolicies": [
                {"field": field, "read": role, "write": role}
                for field, role in (policies or {}).items()
            ],
        },
    }


def relation(name: str, target: str) -> dict:
    shown = {"entity": target, "displayField": "name"}
    return {"name": name, "type": "relation", "relation": shown}


def field(name: str, type: str = "name") -> dict:
    return {"name": name, "type": type}


ENTITIES = [
    entity("Supplier", field("name"), field("region"), field("since", "date")),
    entity(
        "Part",
        field("name"),
        relation("supplierId", "Supplier"),
        relation("secondId", "Supplier"),
        relation("ownerId", "User"),
        relation("replacesId", "Part"),
        field("due", "date"),
        field("cost", "number"),
        policies={"cost": "manager"},
    ),
    entity(
        "Shipment",
        field("code"),
        relation("partId", "Part"),
        field("sent", "date"),
        field("note"),
        policies={"note": "manager"},
    ),
    entity("Payroll", field("name"), relation("partId", "Part")),
]
ENTITIES[-1]["permissions"]["access"]["read"] = "admin"
DRAFT = entity("Idea", field("name"), relation("supplierId", "Supplier"))


def where(field: str, operator: str, value: Any = None) -> dict:
    condition = {"field": field, "operator": operator}
    return {"conditions": [condition if value is None else {**condition, "value": value}]}


def dataset(name: str, entity: str, fields: Any, filter: dict | None = None, **more) -> dict:
    return {
        "name": name,
        "entity": entity,
        "fields": fields,
        **({"filter": filter} if filter else {}),
        **more,
    }


DATASETS = [
    dataset(
        "parts-by-region",
        "Part",
        ["name", "cost", "supplierId.name", "secondId.name"],
        where("supplierId.region", "eq", {"param": "region"}),
        description="Parts from one region.",
        version=3,
        parameters={"region": {"description": "Where the supplier is."}},
        include=[
            {
                "entity": "Shipment",
                "via": "partId",
                "fields": ["code", "note"],
                "filter": where("sent", "gte", "2026-01-01"),
            },
            {"entity": "Payroll", "via": "partId", "fields": ["name"]},
        ],
    ),
    dataset("parts-all", "Part", "*"),
    dataset("parts-due", "Part", ["name"], where("due", "gte", "2026-01-01")),
    dataset(
        "parts-region-empty", "Part", ["supplierId.name"], where("supplierId.region", "isNull")
    ),
    dataset("parts-region-not", "Part", ["name"], where("supplierId.region", "neq", "north")),
    dataset(
        "parts-supplier-since", "Part", ["name"], where("supplierId.since", "lt", "2030-01-01")
    ),
    dataset("parts-replacing", "Part", ["replacesId.name"], where("replacesId.name", "eq", "Bolt")),
    dataset("parts-costly", "Part", ["name"], where("cost", "gt", 5)),
    dataset("parts-owners", "Part", ["ownerId.name", "ownerId.email", "ownerId.passwordHash"]),
    dataset("parts-by-hash", "Part", ["name"], where("ownerId.passwordHash", "eq", HASH)),
    dataset("parts-tenant", "Part", ["tenantId.name"]),
    dataset("payroll", "Payroll", ["name"]),
    dataset("people", "User", "*"),
    dataset("tenants", "Tenant", ["name"]),
    dataset("memberships", "TenantMembership", ["userId.name", "role"]),
    dataset("ideas", "Idea", ["name"], where("name", "startsWith", "B")),
    dataset("ideas-suppliers", "Idea", ["name", "supplierId.name"]),
    dataset("ideas-region", "Idea", ["name"], where("supplierId.region", "eq", "north")),
    dataset("gone", "Part", ["name", "weight"]),
]


def write_metadata(root: Path) -> None:
    """The shipped account entities with this file's entities and datasets."""
    for name in ("entities", "blocks", "drafts", "views", "screens", "datasets", "filters"):
        (root / name).mkdir(parents=True)
    for file in ("User", "Tenant", "TenantMembership"):
        shutil.copy(METADATA / "entities" / f"{file}.yaml", root / "entities")
    shutil.copy(METADATA / "blocks" / "audit_trail.yaml", root / "blocks")
    for document in ENTITIES:
        (root / "entities" / f"{document['entity']}.yaml").write_text(yaml.safe_dump(document))
    (root / "drafts" / "Idea.yaml").write_text(yaml.safe_dump(DRAFT))
    for document in DATASETS:
        path = root / "datasets" / f"{document['name']}.yaml"
        path.write_text(yaml.safe_dump({"dataset": document}))


RECORDS: dict[str, list[dict[str, Any]]] = {
    "Tenant": [
        {"id": "mine", "name": "Mine", "slug": "mine", "active": 1},
        {"id": "other", "name": "Other", "slug": "other", "active": 1},
    ],
    "User": [
        {"id": "u1", "name": "Ann", "email": "ann@example.com", "passwordHash": HASH},
        {"id": "u2", "name": "Olu", "email": "olu@example.com", "passwordHash": HASH},
    ],
    "TenantMembership": [
        {"id": "m1", "userId": "u1", "tenantId": "mine", "role": "admin"},
        {"id": "m2", "userId": "u2", "tenantId": "other", "role": "admin"},
    ],
    "Supplier": [
        {"id": "s1", "tenantId": "mine", "name": "Acme", "region": "north", "since": "2020-01-01"},
        {"id": "s2", "tenantId": "mine", "name": "Bond", "region": "south", "since": "2021-01-01"},
        {"id": "s9", "tenantId": "other", "name": "Spy", "region": "north", "since": "whenever"},
    ],
    "Part": [
        {
            "id": "p1",
            "name": "Bolt",
            "supplierId": "s1",
            "secondId": "s2",
            "ownerId": "u1",
            "due": "2026-05-01",
            "cost": 9,
        },
        {"id": "p2", "name": "Nut", "supplierId": "s2", "replacesId": "p1", "due": "2025-05-01"},
        # A supplier, a second one, an owner and a part of another tenant
        {
            "id": "p3",
            "name": "Cog",
            "supplierId": "s9",
            "secondId": "s9",
            "ownerId": "u2",
            "replacesId": "p9",
        },
        {"id": "p4", "name": "Pin", "supplierId": "nowhere", "due": "2026-07-01"},
        {"id": "p5", "name": "Rod"},
        {"id": "p9", "tenantId": "other", "name": "Bolt", "supplierId": "s9", "due": "soon"},
    ],
    "Shipment": [
        {"id": "h1", "code": "A", "partId": "p1", "sent": "2026-02-01", "note": "fragile"},
        {"id": "h2", "code": "B", "partId": "p1", "sent": "2025-02-01"},
        {"id": "h3", "code": "C", "partId": "p1", "sent": "2026-03-01"},
        {"id": "h4", "code": "D", "partId": "p2", "sent": "not a day"},  # p2 isn't selected
        {"id": "h9", "tenantId": "other", "code": "Spy", "partId": "p1", "sent": "not a day"},
    ],
    "Payroll": [{"id": "y1", "name": "Pay", "partId": "p1"}],
}


class Reply:
    def __init__(self, body: Any, error: str | None, status: int | None):
        self.body, self.error, self.status = body, error, status

    def refused(self, status: int, *words: str) -> None:
        """Refused with these words, and through the API with this status."""
        assert self.error is not None, self.body
        assert self.status in (None, status), self.error
        for word in words:
            assert word in self.error

    @property
    def ids(self) -> list[Any]:
        assert self.error is None, self.error
        return [row["id"] for row in self.body["data"]]

    @property
    def left_out(self) -> set[tuple[str, str | None]]:
        return {(item["entity"], item["field"]) for item in self.body["leftOut"]}


class ApiSession:
    def __init__(self, client, module, monkeypatch):
        self.client, self.module, self.monkeypatch = client, module, monkeypatch
        self.db, self.draft_db, self.model = module.db, module.draft_db, module.metadata_loader

    def _call(self, method: str, path: str, body: Any, role: str | None, tenant: str) -> Reply:
        headers = {}
        if role:
            tokens = self.module.jwt_service.generate_token_pair(
                user_id="u1", tenant_id=tenant, role=role
            )
            headers = {"Authorization": f"Bearer {tokens.access_token}"}
        response = self.client.request(method, path, json=body, headers=headers)
        reply = response.json()
        return Reply(reply, reply.get("detail"), response.status_code)

    def list(self, role: str | None = "user", tenant: str = "mine") -> Reply:
        return self._call("GET", "/api/datasets", None, role, tenant)

    def run(self, name: str, role: str | None = "user", tenant: str = "mine", **request) -> Reply:
        return self._call("POST", f"/api/datasets/{name}/run", request, role, tenant)


class McpSession:
    def __init__(self, mcp, services, monkeypatch):
        self.mcp, self.monkeypatch = mcp, monkeypatch
        self.db, self.draft_db = services.db, services.draft_db
        self.model = services.metadata_loader

    def _call(self, tool: str, role: str | None, tenant: str, **request) -> Reply:
        self.monkeypatch.delenv("METAFORGE_MCP_USER_ID", raising=False)
        if role:
            self.monkeypatch.setenv("METAFORGE_MCP_USER_ID", "u1")
            self.monkeypatch.setenv("METAFORGE_MCP_TENANT_ID", tenant)
            self.monkeypatch.setenv("METAFORGE_MCP_ROLE", role)

        async def call():
            async with Client(self.mcp) as client:
                return await client.call_tool(tool, request)

        loop = asyncio.new_event_loop()
        try:
            body = loop.run_until_complete(call()).structured_content
        finally:
            loop.close()
        return Reply(body, body.get("error"), None)

    def list(self, role: str | None = "user", tenant: str = "mine") -> Reply:
        return self._call("list_datasets", role, tenant)

    def run(self, name: str, role: str | None = "user", tenant: str = "mine", **request) -> Reply:
        return self._call("run_dataset", role, tenant, name=name, **request)


@contextmanager
def api_session(monkeypatch):
    from metaforge.api.app import app

    module = sys.modules["metaforge.api.app"]
    try:
        with TestClient(app) as client:
            yield ApiSession(client, module, monkeypatch)
    finally:
        module.jwt_service = None


@contextmanager
def mcp_session(monkeypatch):
    import metaforge.mcp.server as server_module

    server_module._services = None
    services = server_module._get_services()
    try:
        yield McpSession(server_module.mcp, services, monkeypatch)
    finally:
        services.db.close()
        services.draft_db.close()
        server_module._services = None


@contextmanager
def database_url(kind: str, root: Path, monkeypatch):
    if kind == "sqlite":
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("METAFORGE_DB_PATH", str(root / "test.db"))
        yield
        return
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not a postgresql:// URL")
    import psycopg

    schema = f"datasets_{uuid.uuid4().hex}"
    with psycopg.connect(_PG_URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            joiner = "&" if "?" in _PG_URL else "?"
            # A zone other than UTC: what a run compares mustn't depend on it
            options = f"options=-csearch_path%3D{schema}%20-ctimezone%3DAsia/Tokyo"
            monkeypatch.setenv("DATABASE_URL", f"{_PG_URL}{joiner}{options}")
            yield
        finally:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


@contextmanager
def open_session(kind: str, way: str, root: Path):
    with pytest.MonkeyPatch.context() as monkeypatch:
        write_metadata(root / "metadata")
        monkeypatch.chdir(root)
        monkeypatch.delenv("METAFORGE_DISABLE_AUTH", raising=False)
        monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret-of-at-least-32-bytes!")
        connect = api_session if way == "api" else mcp_session
        with database_url(kind, root, monkeypatch), connect(monkeypatch) as session:
            for name, rows in RECORDS.items():
                model = session.model.get_entity(name)
                for row in rows:
                    if model.scope == "tenant":
                        row = {"tenantId": "mine", **row}
                    session.db.create(model, dict(row))
            for row in ({"id": "i1", "name": "Bike"}, {"id": "i2", "name": "Car"}):
                idea = session.model.get_entity("Idea")
                session.draft_db.create(idea, {**row, "tenantId": "mine", "supplierId": "s1"})
            yield session


@pytest.fixture(scope="module", params=["sqlite", "postgresql"])
def kind(request):
    return request.param


@pytest.fixture(scope="module", params=["api", "mcp"])
def session(request, kind, tmp_path_factory):
    """Shared by the module, because the tests only read."""
    with open_session(kind, request.param, tmp_path_factory.mktemp("app")) as session:
        yield session


# ---------------------------------------------------------------------------
# What comes back
# ---------------------------------------------------------------------------


def test_a_whole_answer(session) -> None:
    reply = session.run("parts-by-region", "admin", parameters={"region": "north"})
    assert reply.body == {
        "name": "parts-by-region",
        "version": 3,
        "parameters": {"region": "north"},
        "data": [
            {
                "id": "p1",
                "values": {
                    "name": "Bolt",
                    "cost": 9,
                    "supplierId.name": "Acme",
                    "secondId.name": "Bond",
                },
                "children": {
                    "Shipment": [
                        {"id": "h1", "values": {"code": "A", "note": "fragile"}},
                        {"id": "h3", "values": {"code": "C", "note": None}},
                    ],
                    "Payroll": [{"id": "y1", "values": {"name": "Pay"}}],
                },
            }
        ],
        "leftOut": [],
        "pagination": {"total": 1, "limit": 25, "offset": 0, "hasMore": False},
    }


def test_children_are_there_only_when_asked_for(session) -> None:
    assert "children" not in session.run("parts-all").body["data"][0]


def test_a_lower_role_gets_less_and_is_told(session) -> None:
    reply = session.run("parts-by-region", "user", parameters={"region": "north"})
    assert reply.ids == ["p1"]
    row = reply.body["data"][0]
    assert row["values"] == {"name": "Bolt", "supplierId.name": "Acme", "secondId.name": "Bond"}
    assert row["children"] == {
        "Shipment": [{"id": "h1", "values": {"code": "A"}}, {"id": "h3", "values": {"code": "C"}}]
    }
    assert reply.left_out == {("Part", "cost"), ("Shipment", "note"), ("Payroll", None)}


def test_every_field_is_every_readable_field(session) -> None:
    assert "cost" not in session.run("parts-all", "user").body["data"][0]["values"]
    assert session.run("parts-all", "manager").body["data"][0]["values"]["cost"] == 9


@pytest.mark.parametrize("role", ["readonly", "user"])
def test_a_filter_on_an_unreadable_field_is_refused(session, role) -> None:
    session.run("parts-costly", role).refused(403, "cost")
    assert session.run("parts-costly", "manager").ids == ["p1"]


def test_an_unreadable_entity_is_refused(session) -> None:
    session.run("payroll", "manager").refused(403, "Payroll")
    assert session.run("payroll", "admin").ids == ["y1"]


# ---------------------------------------------------------------------------
# Tenants
# ---------------------------------------------------------------------------


def test_only_the_callers_records(session) -> None:
    mine, other = session.run("parts-all"), session.run("parts-all", tenant="other")
    assert mine.ids == ["p1", "p2", "p3", "p4", "p5"]
    assert mine.body["pagination"]["total"] == 5
    assert other.ids == ["p9"]
    assert other.body["pagination"]["total"] == 1


def test_a_foreign_parent_is_like_a_missing_one(session) -> None:
    reply = session.run("parts-region-empty")
    assert reply.ids == ["p3", "p4", "p5"]
    assert [row["values"] for row in reply.body["data"]] == [{"supplierId.name": None}] * 3
    assert session.run("parts-region-not").ids == ["p2", "p3", "p4", "p5"]


def test_a_foreign_parent_of_the_same_entity(session) -> None:
    reply = session.run("parts-replacing")  # p3 replaces the other tenant's Bolt
    assert reply.ids == ["p2"]
    assert reply.body["data"][0]["values"] == {"replacesId.name": "Bolt"}


def test_another_tenants_bad_values_change_nothing(session) -> None:
    assert session.run("parts-due").ids == ["p1", "p4"]
    assert session.run("parts-supplier-since").ids == ["p1", "p2"]


def test_a_bad_value_of_ones_own_stops_the_run(session) -> None:
    session.run("parts-due", tenant="other").refused(422, "due", "p9")
    # The south part has a shipment without a real date; the north one doesn't
    south = session.run("parts-by-region", parameters={"region": "south"})
    south.refused(422, "sent", "h4")
    assert "h9" not in south.error


@pytest.mark.parametrize("role", ["readonly", "user", "manager", "admin"])
def test_accounts_follow_the_rules_of_a_query(session, role) -> None:
    people = session.run("people", role)
    assert people.ids == ["u1"]
    assert HASH not in json.dumps(people.body)
    assert "passwordHash" not in people.body["data"][0]["values"]
    assert ("email" in people.body["data"][0]["values"]) == (role == "admin")
    assert session.run("tenants", role).ids == ["mine"]

    memberships = session.run("memberships", role)
    if role == "admin":
        assert memberships.ids == ["m1"]
        assert memberships.body["data"][0]["values"] == {"userId.name": "Ann", "role": "admin"}
    else:
        memberships.refused(403, "TenantMembership")


@pytest.mark.parametrize("role", ["readonly", "admin"])
def test_a_password_hash_never_shows(session, role) -> None:
    owners = session.run("parts-owners", role)
    names = [row["values"]["ownerId.name"] for row in owners.body["data"]]
    assert names == ["Ann", None, None, None, None]  # Olu belongs to the other tenant
    assert HASH not in json.dumps(owners.body)
    assert any("passwordHash" in str(name) for _, name in owners.left_out)
    session.run("parts-by-hash", role).refused(403, "passwordHash")


def test_a_tenant_as_a_parent(session) -> None:
    names = {row["values"]["tenantId.name"] for row in session.run("parts-tenant").body["data"]}
    assert names == {"Mine"}


# ---------------------------------------------------------------------------
# Pages and requests
# ---------------------------------------------------------------------------


def test_pages(session) -> None:
    def page(**request):
        reply = session.run("parts-all", **request)
        return reply.ids, reply.body["pagination"]

    assert page(limit=2) == (
        ["p1", "p2"],
        {"total": 5, "limit": 2, "offset": 0, "hasMore": True},
    )
    assert page(limit=2, offset=4) == (
        ["p5"],
        {"total": 5, "limit": 2, "offset": 4, "hasMore": False},
    )
    assert page(limit=5)[1]["hasMore"] is False
    assert page(limit=None, offset=3) == (
        ["p4", "p5"],
        {"total": 5, "limit": None, "offset": 3, "hasMore": False},
    )
    assert page(offset=10**30)[0] == []
    assert len(page(limit=10**30)[0]) == 5


@pytest.mark.parametrize("limit", [0, -1, 2.5, 2.0, True, "5", [5]])
def test_a_limit_that_is_not_one(session, limit) -> None:
    session.run("parts-all", limit=limit).refused(400, "limit")


@pytest.mark.parametrize("offset", [-1, 0.5, True, "5", None])
def test_an_offset_that_is_not_one(session, offset) -> None:
    session.run("parts-all", offset=offset).refused(400, "offset")


@pytest.mark.parametrize("given", [None, {}, {"region": None}, {"region": " "}, {"region": []}])
def test_a_missing_parameter_is_refused(session, given) -> None:
    session.run("parts-by-region", parameters=given).refused(400, "region")


def test_wrong_parameters_are_refused(session) -> None:
    session.run("parts-by-region", parameters={"region": 7}).refused(400, "region")
    both = {"region": "north", "access": "all"}
    session.run("parts-by-region", parameters=both).refused(400, "access")


@pytest.mark.parametrize("text", ["north' OR '1'='1", 'x" OR 1=1 --', "%s", "%", "`; DROP", "\\"])
def test_text_stays_text(session, text) -> None:
    assert session.run("parts-by-region", parameters={"region": text}).ids == []
    assert session.run("parts-by-region", parameters={"region": "north"}).ids == ["p1"]


def test_an_unknown_dataset(session) -> None:
    session.run("nothing").refused(404, "nothing")


def test_a_definition_the_model_left_behind(session) -> None:
    session.run("gone").refused(422, "weight")


@pytest.mark.parametrize("name", ["ideas-suppliers", "ideas-region"])
def test_drafts_and_live_entities_do_not_mix(session, name) -> None:
    session.run(name).refused(422, "Idea", "Supplier", "draft")


def test_drafts_run_in_their_own_database(session) -> None:
    assert session.run("ideas").ids == ["i1"]


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def test_list(session) -> None:
    listed = {item["name"]: item for item in session.list("user").body["datasets"]}
    assert listed["parts-by-region"] == {
        "name": "parts-by-region",
        "description": "Parts from one region.",
        "entity": "Part",
        "version": 3,
        "parameters": [
            {
                "name": "region",
                "required": True,
                "default": None,
                "description": "Where the supplier is.",
            }
        ],
    }
    assert {"payroll", "memberships"}.isdisjoint(listed)
    every = {item["name"] for item in session.list("admin").body["datasets"]}
    assert every == {document["name"] for document in DATASETS}


# ---------------------------------------------------------------------------
# Not signed in, and requests only the API can be sent
# ---------------------------------------------------------------------------


def test_not_signed_in(session) -> None:
    listed, run = session.list(None), session.run("parts-all", None)
    if isinstance(session, ApiSession):
        assert (listed.status, run.status) == (401, 401)
        return
    names = {item["name"] for item in listed.body["datasets"]}
    assert "parts-all" in names and {"people", "tenants", "memberships"}.isdisjoint(names)
    rows = session._call("query_records", None, "mine", entity="Part").body["data"]
    assert sorted(run.ids) == sorted(row["id"] for row in rows)
    for name in ("people", "tenants", "memberships"):
        session.run(name, None).refused(403)
    owners = session.run("parts-owners", None)
    assert [row["values"] for row in owners.body["data"]] == [{}] * len(owners.ids)
    session.run("parts-by-hash", None).refused(403)


@pytest.mark.parametrize(
    "body, word",
    [
        ({"access": {"Part": ["cost"]}}, "access"),
        ({"fields": ["cost"]}, "fields"),
        ({"filter": {}}, "filter"),
        ({"tenant_id": "other"}, "tenant_id"),
        ({"parameters": []}, "parameters"),
        ({"parameters": "north"}, "parameters"),
        ([], "object"),
        ("north", "object"),
        (0, "object"),
        ({"parameters": {"region": "\ud800"}}, "text"),
        ({"\ud800": 1}, "text"),
    ],
)
def test_api_refuses_what_it_does_not_know(tmp_path, body, word) -> None:
    with open_session("sqlite", "api", tmp_path) as session:
        headers = {"Content-Type": "application/json"}
        tokens = session.module.jwt_service.generate_token_pair(
            user_id="u1", tenant_id="mine", role="admin"
        )
        headers["Authorization"] = f"Bearer {tokens.access_token}"
        response = session.client.post(
            "/api/datasets/parts-by-region/run", content=json.dumps(body), headers=headers
        )
        assert response.status_code == 400, response.text
        assert word in response.json()["detail"]
        # Nothing at all is a request too
        empty = session.client.post("/api/datasets/parts-all/run", headers=headers)
        assert len(empty.json()["data"]) == 5


def test_api_without_sign_in_reads_as_a_query_does(tmp_path, monkeypatch) -> None:
    write_metadata(tmp_path / "metadata")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
    with api_session(monkeypatch) as session:
        part = session.model.get_entity("Part")
        for row in RECORDS["Part"]:
            session.db.create(part, {"tenantId": "mine", **row})
        queried = session.client.post("/api/query/Part", json={}).json()["data"]
        run = session.run("parts-all", None)
        assert sorted(run.ids) == sorted(row["id"] for row in queried)
        assert "cost" not in run.body["data"][0]["values"]
        session.run("people", None).refused(403)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def test_the_shipped_example_runs_on_a_new_database(tmp_path, monkeypatch) -> None:
    shutil.copytree(METADATA, tmp_path / "metadata")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
    with api_session(monkeypatch) as session:
        assert session.run("contacts-by-industry", None).ids == []
        company, contact = (session.model.get_entity(n) for n in ("Company", "Contact"))
        for id, industry in (("c1", "technology"), ("c2", "finance")):
            session.db.create(company, {"id": id, "name": id, "industry": industry})
        for id, company_id, status in (
            ("n1", "c1", "active"),
            ("n2", "c1", None),
            ("n3", "c1", "inactive"),
            ("n4", "c2", "lead"),
        ):
            row = {"id": id, "companyId": company_id, "status": status}
            session.db.create(contact, {**row, "firstName": "A", "lastName": id, "fullName": id})
        assert session.run("contacts-by-industry", None).ids == ["n1", "n2"]
        finance = session.run("contacts-by-industry", None, parameters={"industry": "finance"})
        assert finance.body["data"][0]["values"] == {
            "fullName": "n4",
            "email": None,
            "status": "lead",
            "companyId.name": "c2",
        }


@pytest.mark.parametrize("way", ["api", "mcp"])
def test_reload(tmp_path, way, caplog) -> None:
    from metaforge.mcp.bootstrap import reload_metadata

    datasets = tmp_path / "metadata" / "datasets"
    with open_session("sqlite", way, tmp_path) as session:

        def reload() -> dict[str, int]:
            if way == "mcp":
                import metaforge.mcp.server as server_module

                return reload_metadata(server_module._services)
            reply = session._call("POST", "/api/admin/metadata/reload", None, "admin", "mine")
            return reply.body

        new = dataset("parts-new", "Part", ["name"], where("name", "eq", "Bolt"))
        (datasets / "parts-new.yaml").write_text(yaml.safe_dump({"dataset": new}))
        session.run("parts-new").refused(404)
        assert reload()["datasets"] == len(DATASETS) + 1
        assert session.run("parts-new").ids == ["p1"]

        # Files that hold no definition: the rest stays, and the log names them
        (datasets / "parts-new.yaml").write_text("dataset: [")
        (datasets / "bad-keys.yaml").write_text("dataset: {name: bad-keys, colour: red}")
        caplog.clear()
        assert reload()["datasets"] == len(DATASETS)
        assert "parts-new.yaml" in caplog.text and "bad-keys.yaml" in caplog.text
        session.run("parts-new").refused(404)
        assert len(session.run("parts-all").ids) == 5

        # A field that goes from the model: the run says which
        part = next(e for e in ENTITIES if e["entity"] == "Part")
        less = {**part, "fields": [f for f in part["fields"] if f["name"] != "due"]}
        (tmp_path / "metadata" / "entities" / "Part.yaml").write_text(yaml.safe_dump(less))
        assert reload()["datasets"] == len(DATASETS)
        session.run("parts-due").refused(422, "due")
        assert len(session.run("parts-by-region", parameters={"region": "north"}).ids) == 1


@pytest.mark.parametrize("way", ["api", "mcp"])
def test_a_malformed_value_stops_neither_start_nor_reload(tmp_path, way, caplog) -> None:
    from metaforge.mcp.bootstrap import reload_metadata

    bad = dataset("bad", "Part", ["name"], where("name", "in", [[{"label": "abc"}]]))
    unused = dataset("unused", "Part", ["name"], parameters={"spare": {}})
    write_metadata(tmp_path / "metadata")
    for document in (bad, unused):
        path = tmp_path / "metadata" / "datasets" / f"{document['name']}-file.yaml"
        path.write_text(yaml.safe_dump({"dataset": document}))
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
        monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret-of-at-least-32-bytes!")
        monkeypatch.delenv("METAFORGE_DISABLE_AUTH", raising=False)
        with (api_session if way == "api" else mcp_session)(monkeypatch) as session:
            for step in ("start", "reload"):
                if step == "reload":
                    caplog.clear()
                    if way == "api":
                        path = "/api/admin/metadata/reload"
                        counts = session._call("POST", path, None, "admin", "mine").body
                    else:
                        import metaforge.mcp.server as server_module

                        counts = reload_metadata(server_module._services)
                    assert counts["datasets"] == len(DATASETS)
                assert "bad-file.yaml" in caplog.text and "unused-file.yaml" in caplog.text
                assert session.run("parts-all").ids == []
                session.run("bad").refused(404)


def test_the_sandbox_reload_loads_datasets_too(tmp_path) -> None:
    with open_session("sqlite", "api", tmp_path) as session:
        (tmp_path / "metadata" / "datasets" / "gone.yaml").unlink()
        draft = yaml.safe_dump(entity("Sketch", field("name")))
        path = "/api/admin/sandbox/draft"
        assert session._call("POST", path, {"yaml": draft}, "admin", "mine").status == 200
        session.run("gone").refused(404)
