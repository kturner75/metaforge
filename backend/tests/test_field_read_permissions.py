"""A field the caller's role can't read stays hidden in every read (MF-057).

Filters, sorts and aggregates refuse a hidden field with the same reply as a
field that doesn't exist, and no record comes back holding one. Each case runs
on SQLite and PostgreSQL, through the API and the MCP tools.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add rows under fresh ids and remove only those.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from metaforge.metadata.loader import (
    DefaultConfig,
    EntityPermissions,
    FieldPermissions,
    ValidatorConfig,
)

from .test_query_filters import COUNT, _set_database, cond, group

BACKEND_DIR = Path(__file__).parent.parent

SECRET = "hidden-note"
UNKNOWN = "nickname"

# What only a manager may read here: a text, a picklist with a needs-action
# order, a datetime, and the relation that keeps tenants apart.
HIDDEN = ["notes", "status", "updatedAt", "tenantId"]


def _hide(entity, names: list[str]) -> None:
    """Let only managers read these fields of a loaded entity."""
    entity.permissions = entity.permissions or EntityPermissions()
    for name in names:
        entity.permissions.field_policies[name] = FieldPermissions(read="manager", write="manager")


# ---------------------------------------------------------------------------
# One interface over the two entry points
# ---------------------------------------------------------------------------


class ApiSession:
    """Calls the API. ``role`` is set per test; every reply is its JSON body."""

    role: str | None = "user"
    user_id = "user-1"

    def __init__(self, client, module, tenant):
        self.client, self.module, self.tenant = client, module, tenant
        self.db, self.loader = module.db, module.metadata_loader

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        tokens = self.module.jwt_service.generate_token_pair(
            user_id=self.user_id, tenant_id=self.tenant, role=self.role
        )
        headers = {"Authorization": f"Bearer {tokens.access_token}"}
        response = self.client.request(method, path, json=body, headers=headers)
        reply = response.json()
        if "detail" in reply:
            assert response.status_code == 400, reply
            return {"error": reply["detail"]}
        return reply

    def query(self, **request) -> dict:
        return self._call("POST", "/api/query/Contact", request)

    def aggregate(self, group_by=None, date_trunc=None, **request) -> dict:
        body = {"groupBy": group_by, "dateTrunc": date_trunc, **request}
        return self._call("POST", "/api/aggregate/Contact", body)

    def get(self, id: str) -> dict:
        return self._call("GET", f"/api/entities/Contact/{id}")

    def create(self, data: dict, token: str | None = None) -> dict:
        body = {"data": data, "acknowledgeWarnings": token}
        return self._call("POST", "/api/entities/Contact", body)

    def update(self, id: str, data: dict, token: str | None = None) -> dict:
        body = {"data": data, "acknowledgeWarnings": token}
        return self._call("PUT", f"/api/entities/Contact/{id}", body)

    def delete(self, id: str) -> dict:
        return self._call("DELETE", f"/api/entities/Contact/{id}")


class McpSession:
    """Calls the tools through FastMCP, as a connected client does."""

    role: str | None = "user"
    user_id = "user-1"

    def __init__(self, mcp, services, tenant, monkeypatch):
        self.mcp, self.tenant, self.monkeypatch = mcp, tenant, monkeypatch
        self.db, self.loader = services.db, services.metadata_loader

    def _call(self, tool: str, **request) -> dict:
        if self.role is None:
            self.monkeypatch.delenv("METAFORGE_MCP_USER_ID", raising=False)
        else:
            self.monkeypatch.setenv("METAFORGE_MCP_USER_ID", self.user_id)
            self.monkeypatch.setenv("METAFORGE_MCP_ROLE", self.role)

        async def call():
            async with Client(self.mcp) as client:
                return await client.call_tool(tool, {"entity": "Contact", **request})

        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(call()).structured_content
        finally:
            loop.close()

    def query(self, **request) -> dict:
        return self._call("query_records", **request)

    def aggregate(self, **request) -> dict:
        return self._call("aggregate_records", **request)

    def get(self, id: str) -> dict:
        return self._call("get_record", id=id)

    def create(self, data: dict, token: str | None = None) -> dict:
        return self._call("create_record", data=data, acknowledge_token=token)

    def update(self, id: str, data: dict, token: str | None = None) -> dict:
        return self._call("update_record", id=id, data=data, acknowledge_token=token)

    def delete(self, id: str) -> dict:
        return self._call("delete_record", id=id)


@contextmanager
def _api_session(tenant: str, monkeypatch):
    from fastapi.testclient import TestClient

    from metaforge.api.app import app

    module = sys.modules["metaforge.api.app"]
    monkeypatch.delenv("METAFORGE_DISABLE_AUTH", raising=False)
    try:
        with TestClient(app) as client:
            yield ApiSession(client, module, tenant)
    finally:
        module.jwt_service = None


@contextmanager
def _mcp_session(tenant: str, monkeypatch):
    import metaforge.mcp.server as server_module

    monkeypatch.setenv("METAFORGE_MCP_TENANT_ID", tenant)
    server_module._services = None
    services = server_module._get_services()
    try:
        yield McpSession(server_module.mcp, services, tenant, monkeypatch)
    finally:
        services.db.close()
        services.draft_db.close()
        server_module._services = None


@pytest.fixture(scope="module", params=["sqlite", "postgresql"])
def database(request, tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        _set_database(request.param, tmp_path_factory.mktemp("db"), monkeypatch)
        monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret-of-at-least-32-bytes!")
        monkeypatch.chdir(BACKEND_DIR)
        yield request.param


@pytest.fixture(scope="module", params=["api", "mcp"])
def open_session(request, database):
    tenant = f"t-{uuid.uuid4().hex}"
    connect = _api_session if request.param == "api" else _mcp_session
    with pytest.MonkeyPatch.context() as monkeypatch:
        with connect(tenant, monkeypatch) as session:
            _hide(session.loader.get_entity("Contact"), HIDDEN)
            _hide(session.loader.get_entity("Company"), ["name"])
            yield session


@pytest.fixture
def session(open_session):
    """Two contacts in the caller's tenant, one with a company, and one elsewhere."""
    session = open_session
    session.role = "user"
    contact = session.loader.get_entity("Contact")
    company = session.loader.get_entity("Company")
    tenants = [session.tenant, f"{session.tenant}-other"]
    for tenant in tenants:  # a saved contact's tenant has to exist
        row = {"id": tenant, "name": tenant, "slug": tenant, "active": 1}
        session.db.create(session.loader.get_entity("Tenant"), row)
    acme = {"id": uuid.uuid4().hex, "tenantId": session.tenant, "name": "Acme"}
    session.company = session.db.create(company, acme, tenant_id=session.tenant)["id"]
    for tenant, last, status, company_id in [
        (tenants[0], "Ames", "active", session.company),
        (tenants[0], "Bell", "lead", None),
        (tenants[1], "Other", "active", None),
    ]:
        row = {
            "id": uuid.uuid4().hex,
            "tenantId": tenant,
            "firstName": "Ann",
            "lastName": last,
            "email": "ann@example.com",
            "status": status,
            "companyId": company_id,
            "notes": SECRET,
            "createdAt": "2026-03-14T09:00:00",
            "updatedAt": "2026-04-15T09:00:00",
        }
        setattr(session, last.lower(), session.db.create(contact, row, tenant_id=tenant)["id"])
    try:
        yield session
    finally:
        session.db.rollback()
        for tenant in tenants:
            mine = {"conditions": [cond("tenantId", "eq", tenant)]}
            for entity in (contact, company):
                for row in session.db.query(entity, filter=mine)["data"]:
                    session.db.delete(entity, row["id"])
            session.db.delete(session.loader.get_entity("Tenant"), tenant)


def stored(session, id: str) -> dict:
    return session.db.get(session.loader.get_entity("Contact"), id)


def assert_nothing_hidden(record: dict) -> None:
    assert not {*HIDDEN, "tenantId_display", "companyId_display"} & set(record)
    assert SECRET not in json.dumps(record)


# ---------------------------------------------------------------------------
# Naming a hidden field
# ---------------------------------------------------------------------------

# Every place a request can name a field, as (tool, request naming ``f``).
PLACES: dict[str, Any] = {
    "filter": lambda f: ("query", {"filter": group("and", cond(f, "eq", SECRET))}),
    "filter-or": lambda f: (
        "query",
        {"filter": group("or", cond(f, "startsWith", "h"), cond("lastName", "eq", "Ames"))},
    ),
    "filter-nested": lambda f: (
        "query",
        {"filter": group("or", group("and", group("or", cond(f, "isNotNull"))))},
    ),
    "sort": lambda f: ("query", {"sort": [{"field": f, "direction": "desc"}]}),
    "sort-second": lambda f: ("query", {"sort": [{"field": "lastName"}, {"field": f}]}),
    "sort-rank": lambda f: ("query", {"sort": [{"field": f, "rank": ["lead", "active"]}]}),
    "sort-action-order": lambda f: ("query", {"sort": [{"field": f, "by": "actionOrder"}]}),
    "aggregate-filter": lambda f: (
        "aggregate",
        {"measures": COUNT, "filter": group("and", cond(f, "eq", SECRET))},
    ),
    "group-by": lambda f: ("aggregate", {"measures": COUNT, "group_by": [f]}),
    "group-by-second": lambda f: ("aggregate", {"measures": COUNT, "group_by": ["lastName", f]}),
    "date-trunc": lambda f: (
        "aggregate",
        {"measures": COUNT, "group_by": [f], "date_trunc": {f: "month"}},
    ),
    "date-trunc-unused": lambda f: ("aggregate", {"measures": COUNT, "date_trunc": {f: "day"}}),
    "measure-max": lambda f: ("aggregate", {"measures": [{"field": f, "aggregate": "max"}]}),
    "measure-min": lambda f: ("aggregate", {"measures": [{"field": f, "aggregate": "min"}]}),
    "measure-count": lambda f: ("aggregate", {"measures": [{"field": f, "aggregate": "count"}]}),
    "measure-labelled": lambda f: (
        "aggregate",
        {"measures": [*COUNT, {"field": f, "aggregate": "max", "label": "id"}]},
    ),
    "no-measures": lambda f: ("aggregate", {"group_by": [f]}),
}

# Requests with a second mistake: whichever is reported, it's the same one.
MIXED: dict[str, Any] = {
    "bad-operator": lambda f: ("query", {"filter": group("and", cond(f, "like", "x"))}),
    "bad-operator-first": lambda f: (
        "query",
        {"filter": group("and", cond("lastName", "like", "x"), cond(f, "eq", "x"))},
    ),
    "bad-list": lambda f: ("query", {"filter": group("and", cond(f, "in", "x"))}),
    "bare-condition": lambda f: ("query", {"filter": cond(f, "eq", "x")}),
    "bad-sort-by": lambda f: ("query", {"sort": [{"field": f, "by": "size"}]}),
    "bad-rank": lambda f: ("query", {"sort": [{"field": f, "rank": 3}]}),
    "sort-and-filter": lambda f: (
        "query",
        {"sort": [{"field": f}], "filter": group("xor", cond(f, "eq", "x"))},
    ),
    "bad-trunc-level": lambda f: ("aggregate", {"date_trunc": {f: "decade"}}),
    "bad-aggregate": lambda f: ("aggregate", {"measures": [{"field": f, "aggregate": "median"}]}),
}


def ask(session, places: dict, place: str, field: str) -> dict:
    tool, request = places[place](field)
    return getattr(session, tool)(**request)


@pytest.mark.parametrize("field", HIDDEN)
@pytest.mark.parametrize("place", PLACES)
def test_hidden_field_is_refused_as_an_unknown_one(session, place, field):
    reply = ask(session, PLACES, place, field)
    unknown = ask(session, PLACES, place, UNKNOWN)
    assert set(reply) == {"error"}
    assert reply["error"] == unknown["error"].replace(UNKNOWN, field)
    assert f"'{field}'" in reply["error"]


@pytest.mark.parametrize("place", MIXED)
def test_hidden_and_unknown_match_when_more_is_wrong(session, place):
    for field in HIDDEN:
        reply = ask(session, MIXED, place, field)
        unknown = ask(session, MIXED, place, UNKNOWN)
        assert set(reply) == {"error"}
        assert reply["error"] == unknown["error"].replace(UNKNOWN, field)


def test_a_role_that_can_read_the_field_can_still_name_it(session):
    session.role = "manager"
    notes = group("and", cond("notes", "eq", SECRET))
    by_action = [{"field": "status", "by": "actionOrder"}]
    rows = session.query(filter=notes, sort=by_action)["data"]
    assert [r["lastName"] for r in rows] == ["Bell", "Ames"]
    top = [{"field": "notes", "aggregate": "max", "label": "top"}]
    assert session.aggregate(measures=top)["data"] == [{"top": SECRET}]
    reply = session.aggregate(
        measures=COUNT,
        group_by=["updatedAt"],
        date_trunc={"updatedAt": "month"},
        filter=notes,
    )
    assert reply["data"] == [{"updatedAt": "2026-04", "count": 2}]


def test_a_label_may_be_the_name_of_a_hidden_field(session):
    """A label is the caller's own text, so it is neither refused nor removed."""
    measures = [{"field": "id", "aggregate": "count", "label": "notes"}]
    assert session.aggregate(measures=measures)["data"] == [{"notes": 2}]


# ---------------------------------------------------------------------------
# Tenants stay apart when the role can't see tenantId
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filter",
    [None, group("or", cond("id", "isNotNull"), cond("lastName", "eq", "Other"))],
    ids=["none", "or"],
)
def test_tenant_condition_holds_when_tenant_id_is_hidden(session, filter):
    assert "tenantId" in HIDDEN
    rows = session.query(filter=filter)["data"]
    assert sorted(r["lastName"] for r in rows) == ["Ames", "Bell"]
    assert session.aggregate(measures=COUNT, filter=filter)["data"] == [{"count": 2}]
    assert "data" not in session.query(filter=group("and", cond("tenantId", "isNotNull")))


# ---------------------------------------------------------------------------
# Records that come back
# ---------------------------------------------------------------------------


def test_query_leaves_hidden_fields_out(session):
    rows = session.query()["data"]
    assert len(rows) == 2
    for row in rows:
        assert_nothing_hidden(row)
        assert row["email"] == "ann@example.com"


def test_selected_hidden_fields_are_left_out_not_refused(session):
    rows = session.query(fields=["lastName", "notes", "tenantId"], sort=[{"field": "lastName"}])
    assert rows["data"] == [{"lastName": "Ames"}, {"lastName": "Bell"}]
    assert "error" in session.query(fields=["lastName", UNKNOWN])


class TestSelectingOnlyHiddenFields:
    """Each row is empty, and the rest of the query works as usual."""

    @pytest.mark.parametrize("fields", [["notes"], ["notes", "status", "tenantId"]])
    def test_rows_are_empty(self, session, fields):
        reply = session.query(fields=fields)
        assert reply["data"] == [{}, {}]
        assert reply["pagination"]["total"] == 2

    def test_pages_still_add_up(self, session):
        first = session.query(fields=["notes"], limit=1)
        assert first["data"] == [{}]
        assert first["pagination"] == {"total": 2, "limit": 1, "offset": 0, "hasMore": True}
        last = session.query(fields=["notes"], limit=1, offset=1)
        assert last["data"] == [{}]
        assert last["pagination"] == {"total": 2, "limit": 1, "offset": 1, "hasMore": False}
        past_the_end = session.query(fields=["notes"], limit=1, offset=2)
        assert past_the_end["data"] == []

    def test_filter_and_sort_still_apply(self, session):
        ames = group("and", cond("lastName", "eq", "Ames"))
        assert session.query(fields=["notes"], filter=ames)["data"] == [{}]
        assert "Unknown" in session.query(fields=["notes"], sort=[{"field": "status"}])["error"]
        assert "Unknown" in session.query(fields=["notes", UNKNOWN])["error"]

    def test_a_hidden_primary_key(self, session, monkeypatch):
        policies = session.loader.get_entity("Contact").permissions.field_policies
        monkeypatch.setitem(policies, "id", FieldPermissions(read="manager"))
        assert session.query(fields=["notes"])["data"] == [{}, {}]
        assert session.query(fields=["id"])["data"] == [{}, {}]
        by_name = [{"field": "lastName"}]
        rows = session.query(fields=["id", "lastName"], sort=by_name)["data"]
        assert rows == [{"lastName": "Ames"}, {"lastName": "Bell"}]

    def test_every_field_hidden(self, session, monkeypatch):
        contact = session.loader.get_entity("Contact")
        for field in contact.fields:
            policy = FieldPermissions(read="manager")
            monkeypatch.setitem(contact.permissions.field_policies, field.name, policy)
        reply = session.query(fields=["id", "lastName"])
        assert reply["data"] == [{}, {}]
        assert reply["pagination"]["total"] == 2


def test_get_leaves_hidden_fields_out(session):
    record = session.get(session.ames)["data"]
    assert_nothing_hidden(record)
    assert record["lastName"] == "Ames"
    session.role = "manager"
    assert session.get(session.ames)["data"]["notes"] == SECRET


def test_display_value_follows_the_related_entitys_policy(session):
    """The role can read the relation, but not the company's name."""
    for record in (
        session.get(session.ames)["data"],
        session.query(filter=group("and", cond("lastName", "eq", "Ames")))["data"][0],
    ):
        assert record["companyId"] == session.company
        assert "companyId_display" not in record
    session.role = "manager"
    assert session.get(session.ames)["data"]["companyId_display"] == "Acme"


def test_saved_records_leave_hidden_fields_out(session):
    """No warning on these two, so the save goes straight through."""
    new = {"firstName": "Cy", "lastName": "Cole", "companyId": session.company}
    created = session.create(new)["data"]
    assert_nothing_hidden(created)
    assert stored(session, created["id"])["status"] == "lead"

    updated = session.update(session.ames, {"lastName": "Amos"})["data"]
    assert_nothing_hidden(updated)
    assert updated["lastName"] == "Amos"
    after = stored(session, session.ames)
    assert (after["notes"], after["status"]) == (SECRET, "active")


# ---------------------------------------------------------------------------
# Warnings to acknowledge
# ---------------------------------------------------------------------------


def assert_refused(reply: dict) -> None:
    assert [e["code"] for e in reply["errors"]] == ["ACKNOWLEDGMENT_INVALID"]
    assert_nothing_hidden(reply)


class TestAcknowledgment:
    """The warning reply holds nothing hidden, and acknowledging it still saves."""

    def test_create(self, session):
        """updatedAt is hidden, so the second call has to fill it in again."""
        warned = session.create({"firstName": "Cy", "lastName": "Cole"})
        assert warned["requiresAcknowledgment"] is True
        assert [w["code"] for w in warned["warnings"]] == ["NO_COMPANY"]
        assert_nothing_hidden(warned["data"])
        assert warned["data"]["fullName"] == "Cy Cole"

        saved = session.create(warned["data"], warned["acknowledgmentToken"])["data"]
        assert_nothing_hidden(saved)
        after = stored(session, saved["id"])
        assert (after["status"], after["tenantId"]) == ("lead", session.tenant)

    @pytest.mark.parametrize("resubmit", ["returned", "original"])
    def test_update(self, session, resubmit):
        original = {"lastName": "Bello"}
        warned = session.update(session.bell, original)
        assert warned["requiresAcknowledgment"] is True
        assert_nothing_hidden(warned["data"])
        assert warned["data"]["lastName"] == "Bello"

        data = warned["data"] if resubmit == "returned" else original
        saved = session.update(session.bell, data, warned["acknowledgmentToken"])["data"]
        assert_nothing_hidden(saved)
        after = stored(session, session.bell)
        assert (after["lastName"], after["notes"], after["status"]) == ("Bello", SECRET, "lead")
        assert after["tenantId"] == session.tenant

    def test_changed_data_needs_a_new_review(self, session):
        warned = session.update(session.bell, {"lastName": "Bello"})
        changed = {**warned["data"], "lastName": "Belli"}
        assert_refused(session.update(session.bell, changed, warned["acknowledgmentToken"]))
        assert stored(session, session.bell)["lastName"] == "Bell"

    def test_a_stored_hidden_value_that_changed_needs_a_new_review(self, session):
        warned = session.update(session.bell, {"lastName": "Bello"})
        contact = session.loader.get_entity("Contact")
        # Without updatedAt the save isn't stamped, so the note is all that differs
        unstamped = replace(contact, fields=[f for f in contact.fields if f.name != "updatedAt"])
        session.db.update(unstamped, session.bell, {"notes": "changed-meanwhile"})
        reply = session.update(session.bell, warned["data"], warned["acknowledgmentToken"])
        assert_refused(reply)
        after = stored(session, session.bell)
        assert (after["lastName"], after["notes"]) == ("Bell", "changed-meanwhile")

    def test_another_tenant_cannot_use_the_token(self, session, monkeypatch):
        """The record shown is the same in both tenants, because tenantId is hidden."""
        warned = session.create({"firstName": "Cy", "lastName": "Cole"})
        other = f"{session.tenant}-other"
        monkeypatch.setattr(session, "tenant", other)
        monkeypatch.setenv("METAFORGE_MCP_TENANT_ID", other)
        assert_refused(session.create(warned["data"], warned["acknowledgmentToken"]))

    def test_the_token_is_not_tied_to_a_user(self, session, monkeypatch):
        warned = session.update(session.bell, {"lastName": "Bello"})
        monkeypatch.setattr(session, "user_id", "user-2")
        reply = session.update(session.bell, warned["data"], warned["acknowledgmentToken"])
        assert reply["data"]["lastName"] == "Bello"


def computed(field: str, expression: str, **rule) -> DefaultConfig:
    return DefaultConfig(field=field, expression=expression, **rule)


class TestAcknowledgingAHiddenDefault:
    """A hidden value the server fills in has to come out the same both times."""

    # Both spellings show as CY, but the hidden note keeps the caller's own.
    SPELLING = [
        computed("notes", "firstName", policy="overwrite"),
        computed("firstName", "upper(firstName)", policy="overwrite"),
    ]

    @pytest.fixture
    def contact(self, session):
        return session.loader.get_entity("Contact")

    @pytest.mark.parametrize("operation", ["create", "update"])
    def test_computed_from_what_the_caller_sent(self, session, monkeypatch, contact, operation):
        monkeypatch.setattr(contact, "defaults", self.SPELLING)
        shown, acknowledge = start(session, operation, {"firstName": "Cy"})
        assert shown["firstName"] == "CY"
        assert_refused(acknowledge({**shown, "firstName": "cY"}))
        assert_refused(acknowledge(shown))  # "CY" would be saved as the note too
        saved = acknowledge({**shown, "firstName": "Cy"})["data"]
        assert saved["firstName"] == "CY"
        assert stored(session, saved["id"])["notes"] == "Cy"

    def test_a_default_that_changed(self, session, monkeypatch, contact):
        shown, acknowledge = start(session, "create", {"firstName": "Cy"})
        status = next(f for f in contact.fields if f.name == "status")
        with monkeypatch.context() as changed:
            changed.setattr(status, "default", "inactive")
            assert_refused(acknowledge(shown))
        saved = acknowledge(shown)["data"]
        assert stored(session, saved["id"])["status"] == "lead"

    # Quoted text is only text, even when it spells something an expression can read
    @pytest.mark.parametrize(
        "text", ["seen", "record created", "original", "firstName context.userId"]
    )
    @pytest.mark.parametrize("policy", ["default", "overwrite"])
    def test_filled_in_from_the_clock(self, session, monkeypatch, contact, policy, text):
        """It differs each time, so its rule has to be the same instead."""
        stamp = [computed("notes", f'concat("{text} ", now())', policy=policy)]
        monkeypatch.setattr(contact, "defaults", stamp)
        shown, acknowledge = start(session, "create", {"firstName": "Cy"})
        with monkeypatch.context() as changed:
            other = [computed("notes", 'concat("read ", now())', policy=policy)]
            changed.setattr(contact, "defaults", other)
            assert_refused(acknowledge(shown))
        saved = acknowledge(shown)["data"]
        assert stored(session, saved["id"])["notes"].startswith(f"{text} ")

    @pytest.mark.parametrize(
        "mixed",
        [
            computed("notes", "concat(firstName, now())", policy="overwrite"),
            computed("notes", "concat(record.firstName, now())", policy="overwrite"),
            computed("notes", "concat(record, now())", policy="overwrite"),
            computed("notes", 'concat(record["firstName"], now())', policy="overwrite"),
            computed("notes", 'concat("record ", [firstName], now())', policy="overwrite"),
            computed("notes", "concat(now())", when='firstName == "cY"', policy="overwrite"),
        ],
        ids=["field", "record-field", "record", "record-index", "quoted-and-field", "condition"],
    )
    def test_a_clock_does_not_excuse_other_changes(self, session, monkeypatch, contact, mixed):
        monkeypatch.setattr(contact, "defaults", [mixed, self.SPELLING[1]])
        shown, acknowledge = start(session, "create", {"firstName": "Cy"})
        assert_refused(acknowledge({**shown, "firstName": "cY"}))


def start(session, operation: str, data: dict):
    """Save up to the warning: the record shown, and a way to acknowledge it."""
    if operation == "create":
        data = {"firstName": "Cy", "lastName": "Cole", **data}
        save = session.create
    else:
        data = {"lastName": "Bello", **data}

        def save(data, token=None):
            return session.update(session.bell, data, token)

    warned = save(data)
    assert warned["requiresAcknowledgment"] is True
    assert_nothing_hidden(warned["data"])
    return warned["data"], lambda data: save(data, warned["acknowledgmentToken"])


@pytest.mark.parametrize("operation", ["create", "update"])
class TestAcknowledgingAHiddenInput:
    """The caller sends a field they can't read along with the rest.

    The API ignores it, as the write policy says. The MCP tools take it, so there
    it has to be the same both times.
    """

    def test_the_same_value_saves(self, session, operation):
        shown, acknowledge = start(session, operation, {"notes": "first-note"})
        saved = acknowledge({**shown, "notes": "first-note"})["data"]
        assert_nothing_hidden(saved)
        before = None if operation == "create" else SECRET
        kept = "first-note" if isinstance(session, McpSession) else before
        assert stored(session, saved["id"])["notes"] == kept

    # A new value, one left out, and the value already stored
    @pytest.mark.parametrize("second", [{"notes": "second-note"}, {}, {"notes": SECRET}])
    def test_a_changed_value_needs_a_new_review(self, session, operation, second):
        shown, acknowledge = start(session, operation, {"notes": "first-note"})
        reply = acknowledge({**shown, **second})
        if isinstance(session, McpSession):
            assert_refused(reply)
        else:
            assert stored(session, reply["data"]["id"])["notes"] != "second-note"

    @pytest.mark.parametrize("added", ["second-note", SECRET])
    def test_a_value_sent_only_the_second_time(self, session, operation, added):
        """Refused even when it equals the stored one, or the reply would confirm it."""
        shown, acknowledge = start(session, operation, {})
        reply = acknowledge({**shown, "notes": added})
        if isinstance(session, McpSession):
            assert_refused(reply)
        else:
            assert stored(session, reply["data"]["id"])["notes"] in (None, SECRET)


# ---------------------------------------------------------------------------
# Validation messages
# ---------------------------------------------------------------------------


class TestMessages:
    """A hidden value in a message is blank, as a field without a value is."""

    TEMPLATE = "{notes:label}=[{notes}|{notes:raw}|{original.notes}|{status}] {email}"

    def use(self, session, monkeypatch, severity: str, on: list[str]) -> None:
        rule = ValidatorConfig(
            type="expression",
            params={"rule": f'notes != "{SECRET}"'},  # so it only fails if it reads the note
            message=self.TEMPLATE,
            code="NOTED",
            severity=severity,
            on=on,
        )
        monkeypatch.setattr(session.loader.get_entity("Contact"), "validators", [rule])

    @pytest.mark.parametrize("severity", ["warning", "error"])
    def test_update(self, session, monkeypatch, severity):
        self.use(session, monkeypatch, severity, ["update"])
        reply = session.update(session.bell, {"firstName": "Bo"})
        messages = [m["message"] for m in reply[f"{severity}s"]]
        assert messages == ["Notes=[|||] ann@example.com"]
        assert SECRET not in json.dumps(reply)

        session.role = "manager"
        reply = session.update(session.bell, {"firstName": "Bo"})
        messages = [m["message"] for m in reply[f"{severity}s"]]
        assert messages == [f"Notes=[{SECRET}|{SECRET}|{SECRET}|Lead] ann@example.com"]

    def test_a_refused_acknowledgment(self, session, monkeypatch):
        self.use(session, monkeypatch, "warning", ["update"])
        reply = session.update(session.bell, {"firstName": "Bo"}, "1.2.3")
        assert_refused(reply)
        assert [w["message"] for w in reply["warnings"]] == ["Notes=[|||] ann@example.com"]

    def test_delete(self, session, monkeypatch):
        contact = session.loader.get_entity("Contact")
        monkeypatch.setattr(contact.permissions, "delete", "user")
        self.use(session, monkeypatch, "error", ["delete"])
        reply = session.delete(session.bell)
        assert [e["message"] for e in reply["errors"]] == ["Notes=[|||] ann@example.com"]

    def test_a_stored_option_that_was_retired(self, session, monkeypatch):
        """The save still fails, but the message doesn't quote the stored value."""
        contact = session.loader.get_entity("Contact")
        status = next(f for f in contact.fields if f.name == "status")
        kept = [o for o in status.options if o["value"] != "lead"]
        monkeypatch.setattr(status, "options", kept)

        reply = session.update(session.bell, {"firstName": "Bo"})
        assert [(e["code"], e["field"]) for e in reply["errors"]] == [("INVALID_OPTION", "status")]
        assert reply["errors"][0]["message"] == "The value is not a valid option for Status"
        assert "lead" not in json.dumps(reply)
        assert stored(session, session.bell)["firstName"] == "Ann"

        session.role = "manager"
        reply = session.update(session.bell, {"firstName": "Bo"})
        assert reply["errors"][0]["message"] == "'lead' is not a valid option for Status"

    @pytest.mark.parametrize("operation", ["create", "update"])
    def test_a_hidden_single_select_still_takes_one_value(self, session, operation):
        """The API ignores what this role sends; the tools have to refuse a list."""
        data = {"firstName": "Bo", "lastName": "List", "companyId": session.company}
        data["status"] = ["lead"]
        if operation == "create":
            reply = session.create(data)
        else:
            reply = session.update(session.bell, data)
        if isinstance(session, McpSession):
            assert reply["valid"] is False
            assert [(e["code"], e["message"]) for e in reply["errors"]] == [
                ("FIELD_VALIDATOR_ERROR", "Field validator error")
            ]
            rows = session.db.query(session.loader.get_entity("Contact"))["data"]
            assert "List" not in {row["lastName"] for row in rows}
        else:
            assert stored(session, reply["data"]["id"])["status"] == "lead"

    def test_an_expression_that_fails_on_a_hidden_value(self, session, monkeypatch):
        rule = ValidatorConfig(type="expression", params={"rule": "-notes < 0"})
        monkeypatch.setattr(session.loader.get_entity("Contact"), "validators", [rule])
        reply = session.update(session.bell, {"firstName": "Bo"})
        assert [e["message"] for e in reply["errors"]] == ["Expression evaluation failed"]
        session.role = "manager"
        reply = session.update(session.bell, {"firstName": "Bo"})
        assert SECRET in reply["errors"][0]["message"]

    def test_text_the_caller_sent_is_not_filled_in_with_hidden_values(self, session, monkeypatch):
        """A message can quote the caller's own value, placeholders and all."""
        policies = session.loader.get_entity("Contact").permissions.field_policies
        monkeypatch.delitem(policies, "status")
        reply = session.update(session.bell, {"status": "{notes:raw}{original.notes}"})
        assert [e["field"] for e in reply["errors"]] == ["status"]
        assert SECRET not in json.dumps(reply)


# ---------------------------------------------------------------------------
# Internal callers read every field
# ---------------------------------------------------------------------------


def test_validation_still_reads_hidden_fields(session, monkeypatch):
    unique = ValidatorConfig(
        type="unique", params={"fields": ["lastName", "status"]}, code="TAKEN", message="Taken"
    )
    monkeypatch.setattr(session.loader.get_entity("Contact"), "validators", [unique])
    reply = session.create({"firstName": "Bo", "lastName": "Bell"})  # status defaults to lead
    assert [e["code"] for e in reply["errors"]] == ["TAKEN"]


def test_sign_in_still_reads_hidden_fields(database, monkeypatch):
    with _api_session("unused", monkeypatch) as session:
        account = session.loader.get_entity("User")
        _hide(account, [f.name for f in account.fields])
        id, email = uuid.uuid4().hex, f"{uuid.uuid4().hex}@example.com"
        password_hash = session.module.password_service.hash("a-password")
        row = {"id": id, "email": email, "passwordHash": password_hash, "name": "A", "active": 1}
        session.db.create(account, row)
        try:
            credentials = {"email": email, "password": "a-password"}
            response = session.client.post("/api/auth/login", json=credentials)
            assert response.status_code == 200, response.text
        finally:
            session.db.delete(account, id)


# ---------------------------------------------------------------------------
# No user at all
# ---------------------------------------------------------------------------


def _check_without_a_user(query, aggregate, get, id: str) -> None:
    """With the shipped metadata, nobody signed in ranks below readonly."""
    assert "notes" not in get(id)
    assert all("notes" not in row for row in query()["data"])
    by_notes = {"filter": group("and", cond("notes", "eq", SECRET))}
    assert "Unknown field 'notes'" in query(**by_notes)["error"]
    assert "Unknown field 'notes'" in aggregate(measures=COUNT, **by_notes)["error"]


def _add_contact(db, loader) -> str:
    row = {"id": "c1", "firstName": "Ann", "lastName": "Ames", "notes": SECRET}
    return db.create(loader.get_entity("Contact"), row)["id"]


def test_mcp_without_a_user_follows_the_policy(tmp_path, monkeypatch):
    _set_database("sqlite", tmp_path, monkeypatch)
    monkeypatch.chdir(BACKEND_DIR)
    with _mcp_session("unused", monkeypatch) as session:
        session.role = None
        id = _add_contact(session.db, session.loader)
        _check_without_a_user(
            session.query, session.aggregate, lambda i: session.get(i)["data"], id
        )


def test_api_with_auth_off_follows_the_policy(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from metaforge.api.app import app

    _set_database("sqlite", tmp_path, monkeypatch)
    monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
    monkeypatch.chdir(BACKEND_DIR)
    module = sys.modules["metaforge.api.app"]
    with TestClient(app) as client:

        def post(tool):
            def call(**request):
                reply = client.post(f"/api/{tool}/Contact", json=request).json()
                return {"error": reply["detail"]} if "detail" in reply else reply

            return call

        id = _add_contact(module.db, module.metadata_loader)
        _check_without_a_user(
            post("query"),
            post("aggregate"),
            lambda i: client.get(f"/api/entities/Contact/{i}").json()["data"],
            id,
        )
