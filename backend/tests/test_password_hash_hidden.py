"""No caller sees or sets a user's password hash (MF-060).

It holds for every role, admins included, and whatever field policies the metadata has.
Sign-in, registration, password change and password reset still use the hash inside the
server.
Each case runs on SQLite and PostgreSQL, through the API and the MCP tools.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add rows under fresh ids and remove only those.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from metaforge.auth import set_password_reset_sender
from metaforge.auth.password import PasswordService
from metaforge.auth.permissions import (
    apply_field_read_policy,
    apply_field_write_policy,
    get_field_access,
    unreadable_fields,
)
from metaforge.metadata.loader import (
    EntityPermissions,
    FieldPermissions,
    MetadataLoader,
    ValidatorConfig,
)
from metaforge.validation import UserContext

from .test_field_read_permissions import ApiSession, _api_session, _mcp_session
from .test_query_filters import COUNT, _set_database, cond, group

BACKEND_DIR = Path(__file__).parent.parent

FIELD = "passwordHash"
UNKNOWN = "nickname"
ROLES = ["readonly", "user", "manager", "admin"]

PASSWORD, NEW_PASSWORD, FORGED_PASSWORD = "first-password", "second-password", "forged-password"
HASH = PasswordService().hash(PASSWORD)
FORGED = PasswordService().hash(FORGED_PASSWORD)


class Caller:
    """The same requests through the API or the MCP tools; every reply is a dict."""

    def __init__(self, session):
        self.session, self.db, self.loader = session, session.db, session.loader
        self.is_api = isinstance(session, ApiSession)

    def http(self, method: str, path: str, body: dict | None = None, headers=None) -> Any:
        return self.session.client.request(method, path, json=body, headers=headers)

    def _api(
        self, method: str, path: str, body: dict | None = None, user_id: str = "caller"
    ) -> dict:
        tokens = self.session.module.jwt_service.generate_token_pair(
            user_id=user_id, tenant_id=self.session.tenant, role=self.session.role
        )
        headers = {"Authorization": f"Bearer {tokens.access_token}"}
        reply = self.http(method, path, body, headers).json()
        return {"error": reply["detail"]} if "detail" in reply else reply

    def query(self, entity: str = "User", **request) -> dict:
        if self.is_api:
            return self._api("POST", f"/api/query/{entity}", request)
        return self.session._call("query_records", entity=entity, **request)

    def aggregate(self, entity: str = "User", group_by=None, date_trunc=None, **request) -> dict:
        if self.is_api:
            body = {"groupBy": group_by, "dateTrunc": date_trunc, **request}
            return self._api("POST", f"/api/aggregate/{entity}", body)
        return self.session._call(
            "aggregate_records", entity=entity, group_by=group_by, date_trunc=date_trunc, **request
        )

    def get(self, id: str, entity: str = "User") -> dict:
        if self.is_api:
            return self._api("GET", f"/api/entities/{entity}/{id}")
        return self.session._call("get_record", entity=entity, id=id)

    def create(self, data: dict, token: str | None = None, entity: str = "User") -> dict:
        if self.is_api:
            body = {"data": data, "acknowledgeWarnings": token}
            return self._api("POST", f"/api/entities/{entity}", body)
        return self.session._call(
            "create_record", entity=entity, data=data, acknowledge_token=token
        )

    def update(self, id: str, data: dict, token: str | None = None, entity: str = "User") -> dict:
        if self.is_api:
            body = {"data": data, "acknowledgeWarnings": token}
            return self._api("PUT", f"/api/entities/{entity}/{id}", body)
        return self.session._call(
            "update_record", entity=entity, id=id, data=data, acknowledge_token=token
        )

    def stored(self, id: str) -> dict:
        return self.db.get(self.loader.get_entity("User"), id)


@pytest.fixture(scope="module", params=["sqlite", "postgresql"])
def database(request, tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        _set_database(request.param, tmp_path_factory.mktemp("db"), monkeypatch)
        monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret-of-at-least-32-bytes!")
        monkeypatch.chdir(BACKEND_DIR)
        yield request.param


@pytest.fixture(scope="module", params=["api", "mcp"])
def connected(request, database):
    connect = _api_session if request.param == "api" else _mcp_session
    with pytest.MonkeyPatch.context() as monkeypatch:
        with connect(f"t-{uuid.uuid4().hex}", monkeypatch) as session:
            yield Caller(session)


@pytest.fixture(scope="module")
def connected_api(database):
    with pytest.MonkeyPatch.context() as monkeypatch:
        with _api_session(f"t-{uuid.uuid4().hex}", monkeypatch) as session:
            yield Caller(session)


def _with_account(caller: Caller):
    """Give the caller a user in their tenant, and clean up every user made for it."""
    caller.session.role = "admin"
    caller.mark = uuid.uuid4().hex
    caller.email = f"{caller.mark}@example.com"
    caller.id = uuid.uuid4().hex
    user = caller.loader.get_entity("User")
    row = {"id": caller.id, "email": caller.email, FIELD: HASH, "name": "Ann", "active": 1}
    caller.db.create(user, row)
    membership = caller.loader.get_entity("TenantMembership")
    link = {"userId": caller.id, "tenantId": caller.session.tenant, "role": "user"}
    caller.db.create(membership, {"id": uuid.uuid4().hex, **link})
    try:
        yield caller
    finally:
        caller.db.rollback()
        joined = {"conditions": [cond("tenantId", "eq", caller.session.tenant)]}
        for row in caller.db.query(membership, filter=joined)["data"]:
            caller.db.delete(membership, row["id"])
        mine = {"conditions": [cond("email", "contains", caller.mark)]}
        for row in caller.db.query(user, filter=mine)["data"]:
            caller.db.delete(user, row["id"])


@pytest.fixture
def caller(connected):
    yield from _with_account(connected)


@pytest.fixture
def api(connected_api):
    yield from _with_account(connected_api)


@pytest.fixture
def spellings(database) -> list[str]:
    """The names that reach the hash's column. SQLite takes any case, and quotes."""
    return [FIELD, FIELD.lower(), f'"{FIELD}"'] if database == "sqlite" else [FIELD]


@pytest.fixture
def same_table(database) -> list[str]:
    """Other entity names that are stored in the same table as ``User``."""
    if database == "sqlite":
        return ["main.user", "main.[user]", 'main."user"', '"user"', "[user]", "`user`", "user"]
    return ["user"]


def assert_no_hash(reply: dict) -> None:
    text = json.dumps(reply)
    assert f'"{FIELD.lower()}"' not in text.lower()
    assert "$2" not in text  # how a bcrypt hash starts


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ROLES)
def test_no_role_reads_the_hash(caller, role):
    caller.session.role = role
    mine = group("and", cond("id", "eq", caller.id))

    record = caller.get(caller.id)
    assert record["data"]["name"] == "Ann"
    assert_no_hash(record)

    rows = caller.query(filter=mine)
    assert [row["name"] for row in rows["data"]] == ["Ann"]
    assert_no_hash(rows)

    assert caller.query(filter=mine, fields=["name", FIELD])["data"] == [{"name": "Ann"}]
    assert caller.query(filter=mine, fields=[FIELD])["data"] == [{}]


# Every place a request can name a field, as (tool, request naming ``f``).
PLACES: dict[str, Any] = {
    "filter": lambda f: ("query", {"filter": group("and", cond(f, "startsWith", "$2"))}),
    "filter-nested": lambda f: (
        "query",
        {"filter": group("or", cond("name", "eq", "x"), group("and", cond(f, "isNotNull")))},
    ),
    "sort": lambda f: ("query", {"sort": [{"field": f, "direction": "desc"}]}),
    "sort-second": lambda f: ("query", {"sort": [{"field": "email"}, {"field": f}]}),
    "sort-rank": lambda f: ("query", {"sort": [{"field": f, "rank": [HASH]}]}),
    "aggregate-filter": lambda f: (
        "aggregate",
        {"measures": COUNT, "filter": group("and", cond(f, "eq", HASH))},
    ),
    "group-by": lambda f: ("aggregate", {"measures": COUNT, "group_by": [f]}),
    "date-trunc": lambda f: ("aggregate", {"measures": COUNT, "date_trunc": {f: "day"}}),
    "measure-min": lambda f: ("aggregate", {"measures": [{"field": f, "aggregate": "min"}]}),
    "measure-max": lambda f: ("aggregate", {"measures": [{"field": f, "aggregate": "max"}]}),
    "measure-count": lambda f: ("aggregate", {"measures": [{"field": f, "aggregate": "count"}]}),
}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("place", PLACES)
def test_no_role_can_name_the_hash(caller, place, role):
    caller.session.role = role
    tool, request = PLACES[place](FIELD)
    reply = getattr(caller, tool)(**request)
    tool, request = PLACES[place](UNKNOWN)
    unknown = getattr(caller, tool)(**request)
    assert set(reply) == {"error"}
    assert reply["error"] == unknown["error"].replace(UNKNOWN, FIELD)


def test_no_user_gets_the_hash(caller):
    if caller.is_api:
        assert caller.http("GET", f"/api/entities/User/{caller.id}").status_code == 403
        assert caller.http("POST", "/api/query/User", {}).status_code == 403
        caller.session.role = "admin"
        assert_no_hash(caller.get(caller.id))
        assert_no_hash(caller.query())
        for place in PLACES:
            tool, request = PLACES[place](FIELD)
            assert f"'{FIELD}'" in getattr(caller, tool)(**request)["error"]
        return
    caller.session.role = None
    refused = {"error": "Authentication required"}
    assert caller.get(caller.id) == caller.query() == refused
    for place in PLACES:
        tool, request = PLACES[place](FIELD)
        assert getattr(caller, tool)(**request) == refused


def test_metadata_cannot_open_the_hash_up(caller, monkeypatch):
    everyone = FieldPermissions(read="readonly", write="readonly")
    user = caller.loader.get_entity("User")
    monkeypatch.setattr(user, "permissions", EntityPermissions(field_policies={FIELD: everyone}))
    assert_no_hash(caller.get(caller.id))
    assert "error" in caller.query(sort=[{"field": FIELD}])
    assert_no_hash(caller.update(caller.id, {"name": "Bea", FIELD: FORGED}))
    assert caller.stored(caller.id)[FIELD] == HASH


def test_a_relation_cannot_display_the_hash(caller, spellings, monkeypatch):
    membership = caller.loader.get_entity("TenantMembership")
    link = next(f for f in membership.fields if f.name == "userId")
    id = uuid.uuid4().hex
    row = {"id": id, "userId": caller.id, "tenantId": caller.session.tenant, "role": "user"}
    caller.db.create(membership, row)
    try:
        for name in spellings:
            monkeypatch.setattr(link, "relation", replace(link.relation, display_field=name))
            record = caller.get(id, "TenantMembership")
            rows = caller.query("TenantMembership", filter=group("and", cond("id", "eq", id)))
            assert record["data"]["userId"] == rows["data"][0]["userId"] == caller.id
            assert_no_hash(record)
            assert_no_hash(rows)
    finally:
        caller.db.delete(membership, id)


def test_another_entity_on_the_same_table_hides_the_hash(
    caller, same_table, spellings, monkeypatch
):
    """However the entity names the table, and whatever fields it declares."""
    user = caller.loader.get_entity("User")
    others = [f for f in user.fields if f.name != FIELD]
    hash_field = next(f for f in user.fields if f.name == FIELD)
    mine = group("and", cond("email", "eq", caller.email))
    for entity in same_table:
        for name in (*spellings, None):
            extra = [replace(hash_field, name=name)] if name else []
            # Its own prefix, as each name counts its ids from one
            prefix = uuid.uuid4().hex[:8]
            twin = replace(user, name=entity, abbreviation=prefix, fields=[*others, *extra])
            monkeypatch.setitem(caller.loader.entities, entity, twin)

            record = caller.get(caller.id, entity)
            assert record["data"]["email"] == caller.email
            assert_no_hash(record)
            rows = caller.query(entity, filter=mine)
            assert [row["email"] for row in rows["data"]] == [caller.email]
            assert_no_hash(rows)
            assert caller.query(entity, filter=mine, fields=[name or FIELD])["data"] == [{}]

            for place in PLACES:
                tool, request = PLACES[place](name or FIELD)
                reply = getattr(caller, tool)(entity, **request)
                assert "Unknown field" in reply["error"], (entity, name, place)

            forged = {FIELD: FORGED, name or FIELD: FORGED}
            edited = caller.update(caller.id, {"name": "Bea", **forged}, entity=entity)
            assert edited["data"]["name"] == "Bea"
            assert_no_hash(edited)
            assert caller.stored(caller.id)[FIELD] == HASH

            row = {"email": f"{prefix}-{caller.email}", "name": "Cy", "active": 1}
            created = caller.create({**row, **forged}, entity=entity)
            assert created["data"]["name"] == "Cy"
            assert_no_hash(created)
            assert caller.stored(created["data"]["id"])[FIELD] is None


def test_only_the_user_table_is_covered():
    fields = [{"name": "id", "type": "id", "primaryKey": True}, {"name": FIELD}]
    for name in ("User", "UserPreference", "Superuser", "user_note", "Contact"):
        document = {"entity": name, "abbreviation": "OWN", "fields": fields}
        entity = MetadataLoader.from_documents([document]).get_entity(name)
        covered = name == "User"
        assert unreadable_fields(entity, None) == ({FIELD} if covered else set())
        kept = {} if covered else {FIELD: "x"}
        assert apply_field_write_policy({FIELD: "x"}, entity, None) == kept


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def test_no_role_sets_the_hash_on_an_edit(caller):
    for role in ROLES:
        caller.session.role = role
        reply = caller.update(caller.id, {"name": role, FIELD: FORGED})
        assert_no_hash(reply)
        assert caller.stored(caller.id)[FIELD] == HASH
    assert reply["data"]["name"] == "admin"


def test_no_role_sets_the_hash_on_a_new_user(caller):
    for role in ROLES:
        caller.session.role = role
        row = {"email": f"{role}-{caller.email}", "name": "Cy", "active": 1}
        reply = caller.create({**row, FIELD: FORGED})
        assert_no_hash(reply)
        mine = group("and", cond("email", "eq", row["email"]))
        saved = caller.db.query(caller.loader.get_entity("User"), filter=mine)["data"]
        assert all(user[FIELD] is None for user in saved)
    assert reply["data"]["name"] == saved[0]["name"] == "Cy"


class TestWarnings:
    """A save that first asks the caller to accept a warning."""

    @pytest.fixture(autouse=True)
    def warning(self, caller, monkeypatch):
        message = "[{passwordHash}{passwordHash:raw}{original.passwordHash}]"
        rule = ValidatorConfig(
            type="expression",
            params={"rule": "false"},
            message=message,
            code="LOOK",
            severity="warning",
        )
        monkeypatch.setattr(caller.loader.get_entity("User"), "validators", [rule])

    def test_accepting_one_keeps_the_stored_hash(self, caller):
        data = {"name": "Bea", FIELD: FORGED}
        asked = caller.update(caller.id, data)
        assert asked["requiresAcknowledgment"] is True
        assert asked["warnings"][0]["message"] == "[]"
        assert_no_hash(asked)

        # Sent again as the UI does (the record it was shown), or as it was first sent
        for again in (asked["data"], data):
            token = caller.update(caller.id, again)["acknowledgmentToken"]
            saved = caller.update(caller.id, again, token)
            assert saved["data"]["name"] == "Bea"
            assert_no_hash(saved)
            assert caller.stored(caller.id)[FIELD] == HASH

    def test_accepting_one_on_a_new_user_sets_no_hash(self, caller):
        row = {"email": f"new-{caller.email}", "name": "Cy", "active": 1}
        asked = caller.create({**row, FIELD: FORGED})
        assert_no_hash(asked)
        saved = caller.create({**asked["data"], FIELD: FORGED}, asked["acknowledgmentToken"])
        assert saved["data"]["name"] == "Cy"
        assert_no_hash(saved)
        assert caller.stored(saved["data"]["id"])[FIELD] is None


# ---------------------------------------------------------------------------
# Signing in and changing a password
# ---------------------------------------------------------------------------


def sign_in(api: Caller, password: str, email: str | None = None):
    credentials = {"email": email or api.email, "password": password}
    return api.http("POST", "/api/auth/login", credentials)


def assert_only_password(api: Caller, password: str) -> None:
    """The password signs in, the others don't, and an admin still sees no hash."""
    for candidate in (PASSWORD, NEW_PASSWORD, FORGED_PASSWORD):
        assert sign_in(api, candidate).status_code == (200 if candidate == password else 401)
    assert_no_hash(api.get(api.id))


def test_the_same_password_signs_in_after_an_edit(api):
    edited = api.update(api.id, {"name": "Bea", FIELD: FORGED})
    assert edited["data"]["name"] == "Bea"
    assert_only_password(api, PASSWORD)


def test_password_change_still_works(api):
    body = {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
    api.session.role = "readonly"
    reply = api._api("POST", "/api/auth/change-password", body, user_id=api.id)
    assert reply == {"message": "Password changed successfully"}
    assert_only_password(api, NEW_PASSWORD)


def test_password_reset_still_works(api):
    sent = []
    set_password_reset_sender(lambda *message: sent.append(message))
    try:
        api.http("POST", "/api/auth/reset-password/request", {"email": api.email})
    finally:
        set_password_reset_sender(None)
    [(email, _, token)] = sent
    assert email == api.email
    body = {"reset_token": token, "new_password": NEW_PASSWORD}
    response = api.http("POST", "/api/auth/reset-password/confirm", body)
    assert response.status_code == 200, response.text
    assert_only_password(api, NEW_PASSWORD)


def test_registration_still_works(api):
    email = f"new-{api.email}"
    body = {"email": email, "password": NEW_PASSWORD, "name": "Cy"}
    response = api.http("POST", "/api/auth/register", body)
    assert response.status_code == 201, response.text
    assert sign_in(api, NEW_PASSWORD, email).status_code == 200
    assert_no_hash(api.get(response.json()["user_id"]))


def test_a_host_applications_own_user_entity_is_covered():
    """Metadata a host passes in as documents, without a file or a field policy."""
    fields = [{"name": "id", "type": "id", "primaryKey": True}, {"name": FIELD}]
    document = {"entity": "User", "abbreviation": "USR", "fields": fields}
    user = MetadataLoader.from_documents([document]).get_entity("User")
    record = {"id": "u1", FIELD: HASH}
    for context in (None, *(UserContext(roles=[role]) for role in ROLES)):
        assert unreadable_fields(user, context) == {FIELD}
        assert get_field_access(user.fields[1], context, user) == {"read": False, "write": False}
        assert apply_field_read_policy(record, user, context) == {"id": "u1"}
        assert apply_field_write_policy(record, user, context) == {"id": "u1"}


@pytest.mark.parametrize("role", ROLES)
def test_metadata_reports_the_hash_as_closed(api, role):
    api.session.role = role
    fields = api._api("GET", "/api/metadata/User")["fields"]
    access = {f["name"]: f["access"] for f in fields}
    assert access[FIELD] == {"read": False, "write": False}
    assert access["name"] == {"read": True, "write": True}
