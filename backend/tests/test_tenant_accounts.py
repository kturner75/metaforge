"""An admin manages the people of their own tenant and no other (MF-066).

Users, tenants and memberships are global entities, but a caller only reaches
those of the tenant they are signed in to. Each case runs on SQLite and
PostgreSQL, through the API and the MCP tools.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add rows under fresh ids and remove only those.
"""

from __future__ import annotations

import json
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from metaforge.auth import can_access_entity, get_field_access
from metaforge.auth.permissions import unreadable_fields
from metaforge.hooks import HookResult, HookService
from metaforge.metadata.loader import HookConfig
from metaforge.persistence.filters import with_tenant_filter
from metaforge.validation import UserContext

from .test_field_read_permissions import _api_session, _mcp_session
from .test_password_hash_hidden import Caller
from .test_query_filters import COUNT, _set_database, cond, group

BACKEND_DIR = Path(__file__).parent.parent
SECRET_KEY = "test-secret-of-at-least-32-bytes!"
PASSWORD = "first-password"

ACCOUNTS = ["User", "Tenant", "TenantMembership"]
BELOW_ADMIN = ["readonly", "user", "manager"]
ROLES = [*BELOW_ADMIN, "admin"]


@pytest.fixture(scope="module", params=["sqlite", "postgresql"])
def database(request, tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        _set_database(request.param, tmp_path_factory.mktemp("db"), monkeypatch)
        monkeypatch.setenv("METAFORGE_SECRET_KEY", SECRET_KEY)
        monkeypatch.chdir(BACKEND_DIR)
        yield request.param


@pytest.fixture(scope="module", params=["api", "mcp"])
def connected(request, database):
    connect = _api_session if request.param == "api" else _mcp_session
    with pytest.MonkeyPatch.context() as monkeypatch:
        with connect(f"t-{uuid.uuid4().hex}", monkeypatch) as session:
            caller = Caller(session)
            caller.monkeypatch = monkeypatch
            yield caller


@pytest.fixture(scope="module")
def connected_api(database):
    """The API with sign-in routes made for this secret key.

    The routes are added once per start and the first ones answer, so without
    this an earlier test's key would sign the tokens.
    """
    import metaforge.auth.endpoints as endpoints
    from metaforge.api.app import app

    with pytest.MonkeyPatch.context() as monkeypatch:
        others = [r for r in app.router.routes if "/api/auth/" not in getattr(r, "path", "")]
        monkeypatch.setattr(app.router, "routes", others)
        monkeypatch.setattr(endpoints.router, "routes", [])
        with _api_session(f"t-{uuid.uuid4().hex}", monkeypatch) as session:
            yield Caller(session)


def _add(caller: Caller, entity: str, **row) -> str:
    row = {"id": uuid.uuid4().hex, **row}
    return caller.db.create(caller.loader.get_entity(entity), row)["id"]


def _add_user(caller: Caller, name: str) -> str:
    password_hash = caller.password_hash
    email = f"{name}-{caller.mark}@example.com"
    return _add(caller, "User", email=email, name=name, active=1, passwordHash=password_hash)


def _join(caller: Caller, user: str, tenant: str, role: str = "user") -> str:
    return _add(caller, "TenantMembership", userId=user, tenantId=tenant, role=role)


@pytest.fixture(scope="module")
def password_hash():
    from metaforge.auth.password import PasswordService

    return PasswordService().hash(PASSWORD)


def _with_people(caller: Caller, password_hash: str):
    """Tenant A (the caller's) and tenant B, with someone in each, in both and in none."""
    caller.password_hash, caller.mark = password_hash, uuid.uuid4().hex
    caller.a, caller.b = f"a-{caller.mark}", f"b-{caller.mark}"
    for id in (caller.a, caller.b):
        _add(caller, "Tenant", id=id, name=f"Tenant {id}", slug=id, active=1)
    caller.boss = _add_user(caller, "boss")
    caller.ann = _add_user(caller, "ann")
    caller.bob = _add_user(caller, "bob")  # only in B
    caller.sam = _add_user(caller, "sam")  # in both
    caller.nell = _add_user(caller, "nell")  # in none
    caller.boss_in_a = _join(caller, caller.boss, caller.a, "admin")
    caller.ann_in_a = _join(caller, caller.ann, caller.a)
    caller.sam_in_a = _join(caller, caller.sam, caller.a)
    caller.bob_in_b = _join(caller, caller.bob, caller.b, "admin")
    caller.sam_in_b = _join(caller, caller.sam, caller.b)
    be(caller, "admin", caller.a)
    try:
        yield caller
    finally:
        caller.db.rollback()
        user = caller.loader.get_entity("User")
        membership = caller.loader.get_entity("TenantMembership")
        mine = {"conditions": [cond("email", "contains", caller.mark)]}
        for row in caller.db.query(user, filter=mine)["data"]:
            caller.db.delete(user, row["id"])
        for tenant in (caller.a, caller.b):
            for row in rows(caller, "TenantMembership", tenantId=tenant):
                caller.db.delete(membership, row["id"])
            caller.db.delete(caller.loader.get_entity("Tenant"), tenant)


@pytest.fixture
def caller(connected, password_hash):
    yield from _with_people(connected, password_hash)


@pytest.fixture
def api(connected_api, password_hash):
    yield from _with_people(connected_api, password_hash)


def be(caller: Caller, role: str | None, tenant: str | None) -> None:
    """Sign the caller in with this role and tenant."""
    caller.session.role, caller.session.tenant = role, tenant
    if not caller.is_api:
        if tenant:
            caller.monkeypatch.setenv("METAFORGE_MCP_TENANT_ID", tenant)
        else:
            caller.monkeypatch.delenv("METAFORGE_MCP_TENANT_ID", raising=False)


def rows(caller: Caller, entity: str, **values) -> list[dict]:
    """What the database holds, whoever asks."""
    where = {"conditions": [cond(name, "eq", value) for name, value in values.items()]}
    return caller.db.query(caller.loader.get_entity(entity), filter=where)["data"]


def everything(caller: Caller) -> dict:
    """Every account the test made, to show that a refusal changed nothing."""
    mine = {"conditions": [cond("email", "contains", caller.mark)]}
    users = caller.db.query(caller.loader.get_entity("User"), filter=mine)["data"]
    state = {("User", row["id"]): row for row in users}
    for tenant in (caller.a, caller.b):
        for entity, column in (("Tenant", "id"), ("TenantMembership", "tenantId")):
            for row in rows(caller, entity, **{column: tenant}):
                state[entity, row["id"]] = row
    return state


def delete(caller: Caller, entity: str, id: str) -> dict:
    if caller.is_api:
        return caller._api("DELETE", f"/api/entities/{entity}/{id}")
    return caller.session._call("delete_record", entity=entity, id=id)


def ids(reply: dict) -> set[str]:
    return {row["id"] for row in reply["data"]}


def codes(reply: dict) -> list[tuple]:
    return [(e["code"], e["field"]) for e in reply["errors"]]


def record_of(caller: Caller, entity: str) -> tuple[str, str]:
    """Ids of a record in the caller's tenant and of one in tenant B."""
    return {
        "User": (caller.ann, caller.bob),
        "Tenant": (caller.a, caller.b),
        "TenantMembership": (caller.ann_in_a, caller.bob_in_b),
    }[entity]


# ---------------------------------------------------------------------------
# Reading (rules 1 to 5)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ROLES)
def test_only_people_in_the_tenant(caller, role):
    be(caller, role, caller.a)
    people = {caller.boss, caller.ann, caller.sam}
    reply = caller.query()
    assert ids(reply) == people
    assert reply["pagination"]["total"] == len(people)
    assert caller.aggregate(measures=COUNT)["data"] == [{"count": len(people)}]

    # Naming someone, sorting and an "or" don't widen it
    anyone = group("or", cond("id", "isNotNull"), cond("name", "eq", "bob"))
    assert ids(caller.query(filter=anyone, sort=[{"field": "name"}])) == people
    for outsider in (caller.bob, caller.nell):
        named = group("and", cond("id", "eq", outsider))
        assert caller.query(filter=named)["pagination"]["total"] == 0
        assert caller.aggregate(measures=COUNT, filter=named)["data"] == [{"count": 0}]
    names = caller.aggregate(measures=COUNT, group_by=["name"])["data"]
    assert {row["name"] for row in names} == {"boss", "ann", "sam"}


def test_an_admin_sees_the_same_fields_as_before(caller):
    record = caller.get(caller.ann)["data"]
    assert record["email"] == f"ann-{caller.mark}@example.com"
    declared = {f.name for f in caller.loader.get_entity("User").fields}
    assert set(record) == declared - {"passwordHash"}
    by_email = group("and", cond("email", "startsWith", "ann-"))
    assert ids(caller.query(filter=by_email, sort=[{"field": "email"}])) == {caller.ann}


@pytest.mark.parametrize("role", BELOW_ADMIN)
def test_other_roles_see_only_names(caller, role):
    be(caller, role, caller.a)
    assert caller.get(caller.ann)["data"] == {"id": caller.ann, "name": "ann"}
    assert all(set(row) == {"id", "name"} for row in caller.query()["data"])
    assert caller.query(fields=["name", "email"], sort=[{"field": "name"}])["data"] == [
        {"name": "ann"},
        {"name": "boss"},
        {"name": "sam"},
    ]
    hidden = [f.name for f in caller.loader.get_entity("User").fields]
    for name in set(hidden) - {"id", "name"}:
        for reply in (
            caller.query(filter=group("and", cond(name, "isNotNull"))),
            caller.query(sort=[{"field": name}]),
            caller.aggregate(measures=COUNT, filter=group("and", cond(name, "isNotNull"))),
            caller.aggregate(measures=COUNT, group_by=[name]),
            caller.aggregate(measures=[{"field": name, "aggregate": "min"}]),
        ):
            assert f"'{name}'" in reply["error"]


def test_memberships_of_the_tenant_for_admins_only(caller):
    mine = {caller.boss_in_a, caller.ann_in_a, caller.sam_in_a}
    reply = caller.query("TenantMembership")
    assert ids(reply) == mine
    assert reply["pagination"]["total"] == 3
    assert {row["userId_display"] for row in reply["data"]} == {"boss", "ann", "sam"}
    assert {row["tenantId_display"] for row in reply["data"]} == {f"Tenant {caller.a}"}
    by_tenant = caller.aggregate("TenantMembership", measures=COUNT, group_by=["tenantId"])
    assert by_tenant["data"] == [{"tenantId": caller.a, "count": 3}]
    theirs = group("and", cond("tenantId", "eq", caller.b))
    assert ids(caller.query("TenantMembership", filter=theirs)) == set()

    for role in BELOW_ADMIN:
        be(caller, role, caller.a)
        for reply in (
            caller.get(caller.ann_in_a, "TenantMembership"),
            caller.query("TenantMembership"),
            caller.aggregate("TenantMembership", measures=COUNT),
        ):
            assert reply == {"error": "Admin role required to read TenantMembership"}


@pytest.mark.parametrize("role", ROLES)
def test_only_the_tenant_itself(caller, role):
    be(caller, role, caller.a)
    assert ids(caller.query("Tenant")) == {caller.a}
    assert caller.query("Tenant")["pagination"]["total"] == 1
    assert caller.aggregate("Tenant", measures=COUNT)["data"] == [{"count": 1}]
    assert caller.get(caller.a, "Tenant")["data"]["slug"] == caller.a


@pytest.mark.parametrize("entity", ACCOUNTS)
def test_someone_elses_record_is_like_one_that_does_not_exist(caller, entity):
    before = everything(caller)
    mine, theirs = record_of(caller, entity)
    outside = [theirs, *([caller.nell] if entity == "User" else [])]
    for call in (
        lambda id: caller.get(id, entity),
        lambda id: caller.update(id, {"name": "x", "role": "admin"}, entity=entity),
        lambda id: delete(caller, entity, id),
    ):
        unknown = call("no-such-id")
        assert set(unknown) == {"error"}
        for id in outside:
            assert json.dumps(call(id)).replace(id, "no-such-id") == json.dumps(unknown)
    assert everything(caller) == before
    assert caller.get(mine, entity)["data"]["id"] == mine


@pytest.mark.parametrize("entity", ACCOUNTS)
def test_no_active_tenant_is_no_access(caller, entity):
    before = everything(caller)
    mine, _ = record_of(caller, entity)
    sessions = [(role, None, "No active tenant") for role in ROLES]
    if not caller.is_api:  # the tools without a configured user
        sessions += [(None, None, "Authentication"), (None, caller.a, "Authentication")]
    for role, tenant, message in sessions:
        be(caller, role, tenant)
        for reply in (
            caller.get(mine, entity),
            caller.query(entity),
            caller.aggregate(entity, measures=COUNT),
            caller.create({"name": "x"}, entity=entity),
            caller.update(mine, {"name": "x"}, entity=entity),
            delete(caller, entity, mine),
        ):
            assert message in reply["error"]
    assert everything(caller) == before


def test_the_filter_itself_is_closed_without_a_tenant(caller):
    for entity in ACCOUNTS:
        model = caller.loader.get_entity(entity)
        for tenant in (None, ""):
            scoped = with_tenant_filter(model, tenant, None)
            assert caller.db.query(model, filter=scoped)["pagination"]["total"] == 0


def test_another_entity_on_the_same_tables_is_limited_too(caller, database, monkeypatch):
    for entity, table in (("User", "user"), ("TenantMembership", "tenant_membership")):
        mine, theirs = record_of(caller, entity)
        spellings = [table, f'"{table}"', f"main.{table}"] if database == "sqlite" else [table]
        for name in spellings:
            for scope in ("global", "tenant"):
                twin = replace(caller.loader.get_entity(entity), name=name, scope=scope)
                monkeypatch.setitem(caller.loader.entities, name, twin)
                be(caller, "admin", caller.a)
                assert mine in ids(caller.query(name))
                assert theirs not in ids(caller.query(name))
                assert "not found" in caller.get(theirs, name)["error"]
                assert "not found" in caller.update(theirs, {"name": "x"}, entity=name)["error"]
                be(caller, "admin", None)
                assert "No active tenant" in caller.query(name)["error"]


def test_a_membership_cannot_move_through_another_spelling(caller, database, monkeypatch):
    if database != "sqlite":
        pytest.skip("PostgreSQL column names have one spelling")
    model = caller.loader.get_entity("TenantMembership")
    fields = [replace(f, name=f.name.lower()) for f in model.fields]
    for f in fields:
        f.relation = None  # so no reference check of its own
    twin = replace(model, name="tenant_membership", fields=fields, validators=[])
    monkeypatch.setitem(caller.loader.entities, twin.name, twin)
    before = everything(caller)
    for data in ({"tenantid": caller.b}, {"userid": caller.bob}):
        reply = caller.update(caller.ann_in_a, data, entity=twin.name)
        assert [e["code"] for e in reply["errors"]] == ["REFERENCE_NOT_FOUND"]
    assert everything(caller) == before


def test_an_account_entity_needs_id_as_its_key(caller, monkeypatch):
    """Changing records by another column could reach many people at once."""
    twin = replace(caller.loader.get_entity("User"), name="user", primary_key="active")
    monkeypatch.setitem(caller.loader.entities, "user", twin)
    before = everything(caller)
    assert "primary key" in caller.update("1", {"name": "x"}, entity="user")["error"]
    assert everything(caller) == before


# ---------------------------------------------------------------------------
# Changing (rules 6 to 9)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", BELOW_ADMIN)
@pytest.mark.parametrize("entity", ACCOUNTS)
def test_only_admins_change_anything(caller, entity, role):
    before = everything(caller)
    be(caller, role, caller.a)
    mine, _ = record_of(caller, entity)
    assert "error" in caller.create({"name": "x"}, entity=entity)
    assert "Admin role" in caller.update(mine, {"name": "x"}, entity=entity)["error"]
    assert "Admin role" in delete(caller, entity, mine)["error"]
    assert everything(caller) == before


def test_an_admin_manages_memberships_of_their_tenant(caller):
    saved = caller.update(caller.ann_in_a, {"role": "manager"}, entity="TenantMembership")
    assert saved["data"]["role"] == "manager"
    # The whole record sent back, as a form does
    again = caller.update(caller.ann_in_a, saved["data"], entity="TenantMembership")
    assert again["data"]["role"] == "manager"
    # Someone who is also in B: only the membership here changes
    caller.update(caller.sam_in_a, {"role": "readonly"}, entity="TenantMembership")
    [in_b] = rows(caller, "TenantMembership", id=caller.sam_in_b)
    assert in_b["role"] == "user"
    assert delete(caller, "TenantMembership", caller.sam_in_a) == {"success": True}
    assert rows(caller, "TenantMembership", userId=caller.sam) == [in_b]


def test_an_admin_can_add_a_membership_for_someone_already_in_the_tenant(caller, monkeypatch):
    """The metadata allows one each, so this drops that rule to reach the save."""
    data = {"userId": caller.ann, "tenantId": caller.a, "role": "readonly"}
    reply = caller.create(data, entity="TenantMembership")
    assert codes(reply) == [("DUPLICATE_MEMBERSHIP", "userId")]
    monkeypatch.setattr(caller.loader.get_entity("TenantMembership"), "validators", [])
    saved = caller.create(data, entity="TenantMembership")["data"]
    assert (saved["userId"], saved["tenantId"]) == (caller.ann, caller.a)


def test_a_membership_links_only_the_tenant_and_its_people(caller):
    """Anyone and any tenant outside gets the reply a made-up id gets, word for word."""
    before = everything(caller)
    good = {"userId": caller.ann, "tenantId": caller.a, "role": "admin"}
    calls = [
        lambda data: caller.create({**good, **data}, entity="TenantMembership"),
        lambda data: caller.update(caller.ann_in_a, data, entity="TenantMembership"),
    ]
    user, tenant = ("REFERENCE_NOT_FOUND", "userId"), ("REFERENCE_NOT_FOUND", "tenantId")
    for call in calls:
        unknown = call({"userId": "no-such-id"})
        assert codes(unknown) == [user]
        assert call({"userId": caller.bob}) == call({"userId": caller.nell}) == unknown
        unknown = call({"tenantId": "no-such-id"})
        assert codes(unknown) == [tenant]
        assert call({"tenantId": caller.b}) == unknown
        # Someone who is in B, and in B already: not a duplicate either
        unknown = call({"userId": "no-such-id", "tenantId": "no-such-id"})
        assert codes(unknown) == [user, tenant]
        assert call({"userId": caller.bob, "tenantId": caller.b}) == unknown
        assert codes(call({"userId": 5})) == codes(call({"userId": [caller.bob]})) == [user]
    assert everything(caller) == before


def test_an_admin_manages_people_only_in_their_tenant(caller):
    saved = caller.update(caller.ann, {"name": "Anna", "active": 0})
    assert (saved["data"]["name"], saved["data"]["active"]) == ("Anna", 0)
    assert delete(caller, "User", caller.ann) == {"success": True}
    assert rows(caller, "User", id=caller.ann) == []
    assert rows(caller, "TenantMembership", userId=caller.ann) == []


def test_someone_in_two_tenants_is_changed_by_neither(caller):
    before = everything(caller)
    for tenant in (caller.a, caller.b):
        be(caller, "admin", tenant)
        for reply in (
            caller.update(caller.sam, {"email": f"stolen-{caller.mark}@example.com"}),
            caller.update(caller.sam, {"active": 0}),
            delete(caller, "User", caller.sam),
        ):
            assert "also belongs to another tenant" in reply["error"]
    assert everything(caller) == before


def _new_user(caller: Caller, name: str = "cy", **more) -> dict:
    # "active" is given because its default doesn't save on PostgreSQL
    return {"email": f"{name}-{caller.mark}@example.com", "name": name, "active": 1, **more}


def test_a_new_user_joins_the_admins_tenant(caller):
    made = caller.create(_new_user(caller, tenantId=caller.b, role="admin"))["data"]
    [link] = rows(caller, "TenantMembership", userId=made["id"])
    assert (link["tenantId"], link["role"]) == (caller.a, "user")
    assert made["id"].startswith("USR-") and link["id"].startswith("TM-")
    assert caller.get(made["id"])["data"]["email"] == f"cy-{caller.mark}@example.com"


def test_a_new_user_and_the_membership_are_saved_together(caller, monkeypatch):
    before = everything(caller)
    save = type(caller.db).create_no_commit

    def fail_on_membership(self, entity, *args, **kwargs):
        if entity.name == "TenantMembership":
            raise RuntimeError("no room")
        return save(self, entity, *args, **kwargs)

    monkeypatch.setattr(type(caller.db), "create_no_commit", fail_on_membership)
    with pytest.raises(Exception, match="no room"):
        caller.create(_new_user(caller))
    caller.db.commit()  # nothing is left to be committed by the next request
    assert everything(caller) == before


def test_a_hook_that_stops_a_new_user_stops_the_membership(api, monkeypatch):
    before = everything(api)
    joined = []

    async def stop(self, point, definitions, context):
        joined.extend(rows(api, "TenantMembership", userId=context.record["id"]))
        return HookResult(abort="Not today")

    monkeypatch.setattr(HookService, "run_hooks", stop)
    hooks = {"afterSave": [HookConfig(name="stop", on=["create"])]}
    monkeypatch.setattr(api.loader.get_entity("User"), "hooks", hooks)
    assert api.create(_new_user(api))["errors"][0]["message"] == "Not today"
    assert [row["tenantId"] for row in joined] == [api.a]  # it was there to be undone
    api.db.commit()
    assert everything(api) == before


def test_a_new_users_id_does_not_tell_which_ids_are_taken(caller):
    """An id nobody has gets the reply anyone else's gets, word for word."""
    left_behind = uuid.uuid4().hex  # no account, but still a membership in B
    _join(caller, left_behind, caller.b, "admin")
    before = everything(caller)
    # Alone, and with something else for the usual validation to find
    for more in ({}, {"name": None}, {"email": f"ann-{caller.mark}@example.com"}):
        unused = caller.create(_new_user(caller, **{**more, "id": "USR-99999"}))
        assert codes(unused) == [("ID_NOT_ALLOWED", "id")]
        for id in (caller.bob, caller.nell, caller.ann, left_behind, "", 5):
            assert caller.create(_new_user(caller, **{**more, "id": id})) == unused
    assert everything(caller) == before


def test_a_new_users_id_gets_the_same_status_either_way(api):
    def status(id: str) -> tuple:
        tokens = api.session.module.jwt_service.generate_token_pair(api.boss, api.a, "admin")
        headers = {"Authorization": f"Bearer {tokens.access_token}"}
        response = api.http("POST", "/api/entities/User", {"data": _new_user(api, id=id)}, headers)
        return response.status_code, response.content

    before = everything(api)
    unused = status("USR-99999")
    assert unused[0] == 422
    assert status(api.bob) == status(api.nell) == unused
    assert everything(api) == before


def test_a_new_user_without_an_id_gets_the_next_one(caller):
    made = caller.create(_new_user(caller, id=None))["data"]
    assert made["id"].startswith("USR-")
    assert len(rows(caller, "TenantMembership", userId=made["id"])) == 1


def test_nobody_creates_a_tenant_but_an_admin_updates_their_own(caller):
    slug = f"c-{caller.mark}"
    for role in ROLES:
        be(caller, role, caller.a)
        reply = caller.create({"name": "C", "slug": slug, "active": 1}, entity="Tenant")
        assert reply == {"error": "Tenants can't be created here"}
    assert rows(caller, "Tenant", slug=slug) == []
    assert caller.update(caller.a, {"name": "Ours"}, entity="Tenant")["data"]["name"] == "Ours"
    assert delete(caller, "Tenant", caller.a) == {"success": True}
    assert rows(caller, "TenantMembership", tenantId=caller.a) == []
    assert len(rows(caller, "TenantMembership", tenantId=caller.b)) == 2


# ---------------------------------------------------------------------------
# Metadata (rules 1 and 11)
# ---------------------------------------------------------------------------


def test_metadata_offers_what_will_be_allowed(api):
    everything_, nothing = (True, True, True), (False, False, False)
    for role in ROLES:
        for tenant in (api.a, None):
            be(api, role, tenant)
            allowed = role == "admin" and tenant
            for entity, expected in (
                ("User", everything_),
                ("TenantMembership", everything_),
                ("Tenant", (False, True, True)),
            ):
                operations = api._api("GET", f"/api/metadata/{entity}")["operations"]
                got = tuple(operations[name] for name in ("create", "update", "delete"))
                assert got == (expected if allowed else nothing), (role, tenant, entity)


def test_metadata_reports_the_fields_a_role_can_read(api):
    for role in ROLES:
        be(api, role, api.a)
        readable = {}
        for entity in ACCOUNTS:
            fields = api._api("GET", f"/api/metadata/{entity}")["fields"]
            readable[entity] = {f["name"] for f in fields if f["access"]["read"]}
        declared = {e: {f.name for f in api.loader.get_entity(e).fields} for e in ACCOUNTS}
        assert readable["Tenant"] == declared["Tenant"]
        if role == "admin":
            assert readable["User"] == declared["User"] - {"passwordHash"}
            assert readable["TenantMembership"] == declared["TenantMembership"]
        else:
            assert readable["User"] == {"id", "name"}
            assert readable["TenantMembership"] == set()


def test_only_these_three_are_limited(api):
    """Any other entity keeps its rules, a global one included."""
    admin, reader = UserContext(roles=["admin"]), UserContext(roles=["readonly"])
    for name in ("Currency", "UserPreference", "TenantType", "Superuser"):
        model = replace(api.loader.get_entity("Company"), name=name, scope="global")
        assert can_access_entity(name, "global", "create", admin, entity_model=model)[0]
        assert can_access_entity(name, "global", "read", reader, entity_model=model)[0]
        assert not can_access_entity(name, "global", "create", reader, entity_model=model)[0]
        assert unreadable_fields(model, reader) == set()
        assert all(get_field_access(f, reader, model)["read"] for f in model.fields)
        assert with_tenant_filter(model, None, None) is None
        assert with_tenant_filter(model, "t1", None) is None


# ---------------------------------------------------------------------------
# Signing in (rule 10, and what has to keep working)
# ---------------------------------------------------------------------------


def _auth(api: Caller, path: str, token: str | None = None, **body):
    headers = {"Authorization": f"Bearer {token}"} if token else None
    return api.http("POST" if body else "GET", f"/api/auth/{path}", body or None, headers)


def _sign_in(api: Caller, name: str, tenant: str | None = None, password: str = PASSWORD):
    email = f"{name}-{api.mark}@example.com"
    return _auth(api, "login", email=email, password=password, tenant_id=tenant)


def _claims(api: Caller, response) -> tuple:
    assert response.status_code == 200, response.text
    claims = api.session.module.jwt_service.decode_token(response.json()["access_token"])
    return claims.user_id, claims.tenant_id, claims.role


def test_an_admin_cannot_become_admin_of_another_tenant(api):
    """The whole attack, with real tokens."""
    token = _sign_in(api, "boss").json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    before = everything(api)
    data = {"userId": api.boss, "tenantId": api.b, "role": "admin"}
    response = api.http("POST", "/api/entities/TenantMembership", {"data": data}, headers)
    assert response.status_code == 422
    path = f"/api/entities/User/{api.bob}"
    assert api.http("PUT", path, {"data": {"name": "x"}}, headers).status_code == 404
    assert api.http("GET", path, None, headers).status_code == 404
    assert everything(api) == before
    assert _sign_in(api, "boss", api.b).status_code == 403


def test_registering_into_a_tenant_is_for_its_own_admin(api):
    def register(name: str, token: str | None, tenant: str):
        body = {"email": f"{name}-{api.mark}@example.com", "password": PASSWORD, "name": name}
        return _auth(api, "register", token, tenant_id=tenant, role="manager", **body)

    boss, ann = (_sign_in(api, name).json()["access_token"] for name in ("boss", "ann"))
    before = everything(api)
    unknown = register("cy", boss, "no-such-id")
    other = register("cy", boss, api.b)
    assert (other.status_code, other.json()) == (unknown.status_code, unknown.json())
    assert (other.status_code, other.json()) == (400, {"detail": "Tenant not found"})
    assert register("cy", ann, api.a).status_code == 403
    assert register("cy", None, api.a).status_code == 403
    assert everything(api) == before

    made = register("cy", boss, api.a)
    assert made.status_code == 201, made.text
    assert (made.json()["tenant_id"], made.json()["role"]) == (api.a, "manager")
    assert _claims(api, _sign_in(api, "cy")) == (made.json()["user_id"], api.a, "manager")


def test_registering_yourself_and_me_need_no_tenant(api):
    body = {"email": f"dee-{api.mark}@example.com", "password": PASSWORD, "name": "dee"}
    made = _auth(api, "register", **body)
    assert made.status_code == 201, made.text
    id = made.json()["user_id"]
    assert rows(api, "TenantMembership", userId=id) == []
    signed_in = _sign_in(api, "dee")
    assert _claims(api, signed_in) == (id, None, None)
    me = _auth(api, "me", signed_in.json()["access_token"]).json()
    assert (me["userId"], me["email"], me["tenants"]) == (id, body["email"], [])


def test_signing_in_and_switching_tenants(api):
    assert _claims(api, _sign_in(api, "sam", api.a)) == (api.sam, api.a, "user")
    signed_in = _sign_in(api, "sam", api.b)
    assert _claims(api, signed_in) == (api.sam, api.b, "user")
    refresh = signed_in.json()["refresh_token"]
    switched = _auth(api, "refresh", refresh_token=refresh, tenant_id=api.a)
    assert _claims(api, switched) == (api.sam, api.a, "user")
    me = _auth(api, "me", switched.json()["access_token"]).json()
    assert {t["id"] for t in me["tenants"]} == {api.a, api.b}
    ann = _sign_in(api, "ann").json()["refresh_token"]
    assert _auth(api, "refresh", refresh_token=ann, tenant_id=api.b).status_code == 403


def test_changing_a_password_works_for_someone_in_two_tenants(api):
    token = _sign_in(api, "sam").json()["access_token"]
    body = {"current_password": PASSWORD, "new_password": "second-password"}
    assert _auth(api, "change-password", token, **body).status_code == 200
    assert _sign_in(api, "sam").status_code == 401
    assert _sign_in(api, "sam", password="second-password").status_code == 200


def test_the_seed_script_still_makes_its_accounts(tmp_path, monkeypatch):
    from metaforge.auth.password import PasswordService
    from metaforge.metadata.loader import MetadataLoader
    from metaforge.persistence.config import DatabaseConfig, create_adapter
    from metaforge.scripts import seed_auth

    url = f"sqlite:///{tmp_path / 'seed.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    for arguments in ([], ["--reset"]):
        monkeypatch.setattr(sys, "argv", ["seed_auth", *arguments])
        seed_auth.main()
    loader = MetadataLoader(BACKEND_DIR.parent / "metadata")
    loader.load_all()
    db = create_adapter(DatabaseConfig(url=url))
    db.connect()
    try:
        seeded = SimpleNamespace(db=db, loader=loader)
        [tenant] = rows(seeded, "Tenant")
        roles = [row["role"] for row in rows(seeded, "TenantMembership", tenantId=tenant["id"])]
        assert sorted(roles) == ["admin", "manager", "readonly", "user"]
        assert len(rows(seeded, "User")) == 4
        [admin] = rows(seeded, "User", email="admin@example.com")
        assert PasswordService().verify("admin123", admin["passwordHash"])
    finally:
        db.close()
