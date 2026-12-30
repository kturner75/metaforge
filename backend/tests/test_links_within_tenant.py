"""A link only leads to records the caller's tenant can reach (MF-062).

Saving treats another tenant's record as one that doesn't exist, and its name
never comes back. Each case runs on SQLite and PostgreSQL, through the API and
the MCP tools.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add rows under fresh ids and remove only those.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from fastmcp import Client

import metaforge.mcp.server as server
from metaforge.datasets import DatasetLoader
from metaforge.metadata.loader import (
    DefaultConfig,
    EntityPermissions,
    MetadataLoader,
    RelationConfig,
    ValidatorConfig,
)
from metaforge.validation import UserContext, validate_record

from .test_field_read_permissions import _api_session, _mcp_session
from .test_password_hash_hidden import Caller
from .test_query_filters import _set_database, cond, group
from .test_tenant_accounts import _add, _with_people, be, password_hash, rows  # noqa: F401

BACKEND_DIR = Path(__file__).parent.parent
NOT_FOUND = "REFERENCE_NOT_FOUND"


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
            caller = Caller(session)
            caller.monkeypatch = monkeypatch
            yield caller


@pytest.fixture
def caller(connected, password_hash):  # noqa: F811
    """Tenant A (the caller's) and tenant B, with people, a company and a category in each."""
    people = _with_people(connected, password_hash)
    caller = next(people)
    caller.acme = add(caller, "Company", caller.a, name="Acme")
    caller.zeta = add(caller, "Company", caller.a, name="Zeta")
    caller.beta = add(caller, "Company", caller.b, name="Beta-secret")
    caller.ours = add(caller, "Category", caller.a, name="Ours")
    caller.theirs = add(caller, "Category", caller.b, name="Theirs-secret")
    be(caller, "user", caller.a)
    try:
        yield caller
    finally:
        caller.db.rollback()
        for entity in ("Contact", "Company", "Category"):
            for tenant in (caller.a, caller.b):
                for row in rows(caller, entity, tenantId=tenant):
                    caller.db.delete(caller.loader.get_entity(entity), row["id"])
        next(people, None)


def add(caller: Caller, entity: str, tenant: str, **row) -> str:
    """A record as the database holds it, whatever it links to."""
    return _add(caller, entity, tenantId=tenant, **row)


def contact(caller: Caller, tenant: str | None = None, **row) -> str:
    names = {"firstName": "Ann", "lastName": "Ames", "fullName": "Ann Ames"}
    return add(caller, "Contact", tenant or caller.a, **names, **row)


def field_of(caller: Caller, entity: str, name: str):
    return next(f for f in caller.loader.get_entity(entity).fields if f.name == name)


def link(caller, monkeypatch, entity: str, field: str, to: str, on_delete="restrict") -> None:
    """Make a field of the loaded metadata a link to another entity."""
    definition = field_of(caller, entity, field)
    monkeypatch.setattr(definition, "type", "relation")
    monkeypatch.setattr(definition, "relation", RelationConfig(to, "name", on_delete))


def save(caller: Caller, entity: str, data: dict, id: str | None = None, token=None) -> tuple:
    """The whole answer to a create, or to an update of ``id``: HTTP status and body."""
    if not caller.is_api:
        if id is None:
            return None, caller.create(data, token, entity=entity)
        return None, caller.update(id, data, token, entity=entity)
    headers = {}
    if caller.session.role is not None:
        tokens = caller.session.module.jwt_service.generate_token_pair(
            user_id="caller", tenant_id=caller.session.tenant, role=caller.session.role
        )
        headers = {"Authorization": f"Bearer {tokens.access_token}"}
    path = f"/api/entities/{entity}" + (f"/{id}" if id else "")
    body = {"data": data, "acknowledgeWarnings": token}
    reply = caller.http("PUT" if id else "POST", path, body, headers)
    return reply.status_code, reply.json()


def saved(answer: tuple) -> dict:
    assert "data" in answer[1] and "warnings" not in answer[1], answer
    return answer[1]["data"]


def codes(answer: tuple, kind: str = "errors") -> list[tuple]:
    return sorted((e["code"], e["field"]) for e in answer[1][kind])


def refused_as_missing(caller, entity, field, outside, data=None, id=None) -> tuple:
    """Linking to ``outside`` is refused, with the whole answer an unused id gets."""
    missing = uuid.uuid4().hex
    answer = save(caller, entity, {**(data or {}), field: outside}, id)
    unused = save(caller, entity, {**(data or {}), field: missing}, id)
    assert json.dumps(answer).replace(outside, "ID") == json.dumps(unused).replace(missing, "ID")
    assert codes(answer).count((NOT_FOUND, field)) == 1
    assert "secret" not in json.dumps(answer)
    if caller.is_api:
        assert answer[0] == 422
    return answer


NEW = {"firstName": "Cy", "lastName": "Cole"}


# ---------------------------------------------------------------------------
# Saving (rules 1 and 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["user", "admin"])
def test_create_refuses_a_link_to_another_tenant(caller, role):
    be(caller, role, caller.a)
    answer = refused_as_missing(caller, "Contact", "companyId", caller.beta, NEW)
    assert codes(answer) == [(NOT_FOUND, "companyId")]
    assert rows(caller, "Contact", tenantId=caller.a) == []


def test_update_refuses_a_link_to_another_tenant(caller):
    id = contact(caller, companyId=caller.acme)
    answer = refused_as_missing(caller, "Contact", "companyId", caller.beta, id=id)
    assert codes(answer) == [(NOT_FOUND, "companyId")]
    assert rows(caller, "Contact", id=id)[0]["companyId"] == caller.acme


def test_other_errors_and_warnings_stay_the_same(caller, monkeypatch):
    warning = ValidatorConfig("expression", {"rule": "phone != null"}, "No phone", "W", "warning")
    monkeypatch.setattr(
        caller.loader.get_entity("Contact"),
        "validators",
        [*caller.loader.get_entity("Contact").validators, warning],
    )
    data = {"firstName": "Cy", "status": "active"}
    answer = refused_as_missing(caller, "Contact", "companyId", caller.beta, data)
    expected = {(NOT_FOUND, "companyId"), ("EMAIL_REQUIRED_FOR_ACTIVE", "email")}
    assert expected < set(codes(answer)) and len(codes(answer)) == 3
    assert codes(answer, "warnings") == [("W", None)]


def test_a_unique_link_does_not_tell_the_two_apart(caller, monkeypatch):
    contact(caller, caller.b, companyId=caller.beta)
    unique = ValidatorConfig("unique", {"fields": ["companyId"], "scope": "global"}, code="TAKEN")
    monkeypatch.setattr(caller.loader.get_entity("Contact"), "validators", [unique])
    answer = refused_as_missing(caller, "Contact", "companyId", caller.beta, NEW)
    assert codes(answer) == [(NOT_FOUND, "companyId")]
    contact(caller, companyId=caller.acme)
    assert codes(save(caller, "Contact", {**NEW, "companyId": caller.acme})) == [
        ("TAKEN", "companyId")
    ]


def test_a_link_filled_in_by_a_default_is_checked(caller, monkeypatch):
    model = caller.loader.get_entity("Contact")
    default = DefaultConfig("companyId", value=caller.beta, policy="overwrite")
    monkeypatch.setattr(model, "defaults", [*model.defaults, default])
    assert codes(save(caller, "Contact", NEW)) == [(NOT_FOUND, "companyId")]


@pytest.mark.parametrize("entity", ["Contact", "Category"])
def test_a_record_stays_in_the_callers_tenant(caller, entity):
    data = {**NEW, "companyId": caller.acme} if entity == "Contact" else {"name": "New"}
    refused_as_missing(caller, entity, "tenantId", caller.b, data)
    mine = contact(caller, companyId=caller.acme) if entity == "Contact" else caller.ours
    refused_as_missing(caller, entity, "tenantId", caller.b, id=mine)
    assert rows(caller, entity, id=mine)[0]["tenantId"] == caller.a
    assert saved(save(caller, entity, data))["tenantId"] == caller.a
    assert saved(save(caller, entity, {**data, "tenantId": caller.a}))["tenantId"] == caller.a


def test_a_link_to_a_person_needs_a_membership(caller, monkeypatch):
    link(caller, monkeypatch, "Company", "website", "User")
    for outsider in (caller.bob, caller.nell):
        refused_as_missing(caller, "Company", "website", outsider, {"name": "New"})
        refused_as_missing(caller, "Company", "website", outsider, id=caller.acme)
    for person in (caller.ann, caller.sam):
        assert saved(save(caller, "Company", {"website": person}, caller.acme))["website"] == person


def test_a_link_to_a_tenant_is_only_to_the_callers_own(caller, monkeypatch):
    link(caller, monkeypatch, "Company", "website", "Tenant")
    refused_as_missing(caller, "Company", "website", caller.b, id=caller.acme)
    assert saved(save(caller, "Company", {"website": caller.a}, caller.acme))


# ---------------------------------------------------------------------------
# Links to the record's own type (rule 2)
# ---------------------------------------------------------------------------


@pytest.fixture
def tree(caller, monkeypatch):
    """Categories sit under each other, and each belongs to its tenant."""
    link(caller, monkeypatch, "Category", "parentId", "Category", "cascade")
    link(caller, monkeypatch, "Category", "tenantId", "Tenant", "cascade")
    return caller


def test_a_parent_with_another_owner_is_just_not_found(tree):
    created = refused_as_missing(tree, "Category", "parentId", tree.theirs, {"name": "New"})
    updated = refused_as_missing(tree, "Category", "parentId", tree.theirs, id=tree.ours)
    assert codes(created) == codes(updated) == [(NOT_FOUND, "parentId")]


def test_a_loop_through_another_tenant_is_just_not_found(tree):
    above = add(tree, "Category", tree.b, name="Above-secret", parentId=tree.ours)
    answer = refused_as_missing(tree, "Category", "parentId", above, id=tree.ours)
    assert codes(answer) == [(NOT_FOUND, "parentId")]


MISMATCH = [("PARENT_OWNER_MISMATCH", "parentId")]


@pytest.fixture(params=["tenantId", "description"])
def owned(request, tree, monkeypatch):
    """The tree with a stored parent in tenant B, and an owner field both could share.

    The owner is the tenant itself, or a company as well.
    """
    tree.owner, tree.outside = request.param, tree.b
    if tree.owner == "description":
        link(tree, monkeypatch, "Category", "tenantId", "Tenant")
        link(tree, monkeypatch, "Category", "description", "Company", "cascade")
        tree.outside = tree.beta
    theirs = add(tree, "Category", tree.b, name="Top-secret", description=tree.beta)
    tree.under = add(tree, "Category", tree.a, name="Under", parentId=theirs, description=tree.acme)
    return tree


def test_an_owner_out_of_reach_never_matches_the_stored_parents(owned):
    answer = refused_as_missing(owned, "Category", owned.owner, owned.outside, id=owned.under)
    assert codes(answer) == [*MISMATCH, (NOT_FOUND, owned.owner)]


@pytest.mark.parametrize("owned", ["description"], indirect=True)
def test_an_owner_out_of_reach_never_matches_a_new_parents(owned):
    """The new parent is the caller's own, with a stored owner in tenant B."""
    parent = add(owned, "Category", owned.a, name="Mine", description=owned.beta)
    data = {"name": "New", "parentId": parent}
    created = refused_as_missing(owned, "Category", "description", owned.beta, data)
    assert codes(created) == [*MISMATCH, (NOT_FOUND, "description")]


def test_a_new_parent_and_owner_out_of_reach_are_both_not_found(owned):
    for data, id in (({"name": "New"}, None), ({}, owned.ours)):
        both = {**data, owned.owner: owned.outside, "parentId": owned.theirs}
        answer = refused_as_missing(owned, "Category", owned.owner, owned.outside, both, id)
        assert codes(answer) == sorted([(NOT_FOUND, owned.owner), (NOT_FOUND, "parentId")])
        refused_as_missing(owned, "Category", "parentId", owned.theirs, both, id)


@pytest.mark.parametrize("owned", ["description"], indirect=True)
def test_owners_inside_the_tenant_still_have_to_match(owned):
    parent = add(owned, "Category", owned.a, name="Mine", description=owned.acme)
    data = {"name": "New", "parentId": parent}
    assert codes(save(owned, "Category", {**data, "description": owned.zeta})) == MISMATCH
    assert saved(save(owned, "Category", {**data, "description": owned.acme}))


def test_the_hierarchy_checks_still_work_inside_a_tenant(tree):
    child = saved(save(tree, "Category", {"name": "Child", "parentId": tree.ours}))["id"]
    looped = save(tree, "Category", {"parentId": child}, tree.ours)
    assert codes(looped) == [("HIERARCHY_LOOP", "parentId")]


# ---------------------------------------------------------------------------
# Links that were already stored (rule 3)
# ---------------------------------------------------------------------------


def test_a_stored_link_across_tenants_can_stay(caller):
    id = contact(caller, companyId=caller.beta)
    assert saved(save(caller, "Contact", {"lastName": "Bell"}, id))["companyId"] == caller.beta
    form = {**caller.get(id, "Contact")["data"], "lastName": "Cole"}
    after = saved(save(caller, "Contact", form, id))
    assert (after["lastName"], after["companyId"]) == ("Cole", caller.beta)
    # Once changed, it can't come back
    saved(save(caller, "Contact", {"companyId": caller.acme}, id))
    refused_as_missing(caller, "Contact", "companyId", caller.beta, id=id)


def test_a_stored_link_to_someone_who_left_can_stay(caller, monkeypatch):
    link(caller, monkeypatch, "Company", "website", "User")
    company = add(caller, "Company", caller.a, name="Old", website=caller.bob)
    after = saved(save(caller, "Company", {"name": "New", "website": caller.bob}, company))
    assert (after["name"], after["website"]) == ("New", caller.bob)


def test_another_field_cannot_take_over_a_stored_link(caller, monkeypatch):
    link(caller, monkeypatch, "Contact", "phone", "Company")
    id = contact(caller, companyId=caller.beta)
    answer = refused_as_missing(caller, "Contact", "phone", caller.beta, id=id)
    assert codes(answer) == [(NOT_FOUND, "phone")]


def test_a_stored_link_to_a_deleted_record_is_still_refused(caller):
    id = contact(caller, companyId=uuid.uuid4().hex)
    answer = save(caller, "Contact", {"lastName": "Bell"}, id)
    assert codes(answer) == [(NOT_FOUND, "companyId")]


# ---------------------------------------------------------------------------
# Names (rules 4 and 5)
# ---------------------------------------------------------------------------


def shown(caller: Caller, id: str, entity: str = "Contact") -> dict:
    """A record as a single record and in a list, which have to agree."""
    record = caller.get(id, entity)["data"]
    listed = caller.query(entity, filter=group("and", cond("id", "eq", id)))["data"]
    assert listed == [record]
    return record


def test_no_name_from_another_tenant(caller):
    crossing = shown(caller, contact(caller, companyId=caller.beta))
    gone = shown(caller, contact(caller, companyId=uuid.uuid4().hex))
    assert crossing["companyId"] == caller.beta
    assert crossing["companyId_display"] is gone["companyId_display"] is None
    assert crossing["tenantId_display"] == f"Tenant {caller.a}"
    assert shown(caller, contact(caller, companyId=caller.acme))["companyId_display"] == "Acme"
    selected = caller.query("Contact", fields=["id", "companyId"])["data"]
    assert {row["companyId_display"] for row in selected} == {"Acme", None}
    under = add(caller, "Category", caller.a, name="Under", parentId=caller.theirs)
    assert shown(caller, under, "Category")["parentId_display"] is None


def test_names_of_people_only_from_the_tenant(caller, monkeypatch):
    link(caller, monkeypatch, "Company", "website", "User")
    link(caller, monkeypatch, "Company", "phone", "Tenant")
    for person, name in ((caller.ann, "ann"), (caller.sam, "sam"), (caller.bob, None)):
        company = add(caller, "Company", caller.a, name="X", website=person, phone=caller.b)
        record = shown(caller, company, "Company")
        assert (record["website"], record["website_display"]) == (person, name)
        assert (record["phone"], record["phone_display"]) == (caller.b, None)


def run_dataset(caller: Caller, name: str) -> list[dict]:
    if caller.is_api:
        return caller._api("POST", f"/api/datasets/{name}/run", {})["data"]
    caller.query("Contact")  # signs the caller in

    async def call():
        async with Client(caller.session.mcp) as client:
            return await client.call_tool("run_dataset", {"name": name})

    loop = asyncio.new_event_loop()  # asyncio.run() would unset the one other tests share
    try:
        return loop.run_until_complete(call()).structured_content["data"]
    finally:
        loop.close()


def test_a_dataset_shows_the_same_names(caller, monkeypatch):
    document = {
        "dataset": {
            "name": "with-company",
            "entity": "Contact",
            "fields": ["companyId", "companyId.name"],
        }
    }
    loader = DatasetLoader.from_documents([document], model=caller.loader)
    holder = caller.session.module if caller.is_api else server._get_services()
    monkeypatch.setattr(holder, "dataset_loader", loader)
    for company in (caller.acme, caller.beta, uuid.uuid4().hex):
        contact(caller, companyId=company)
    in_dataset = {
        r["values"]["companyId"]: r["values"]["companyId.name"]
        for r in run_dataset(caller, "with-company")
    }
    in_list = {r["companyId"]: r["companyId_display"] for r in caller.query("Contact")["data"]}
    assert in_dataset == in_list
    assert sorted(in_list.values(), key=str) == ["Acme", None, None]


def test_no_name_from_an_entity_the_role_cannot_read(caller, monkeypatch):
    company = caller.loader.get_entity("Company")
    monkeypatch.setattr(company, "permissions", EntityPermissions(read="manager"))
    id = contact(caller, companyId=caller.acme)
    record = shown(caller, id)
    assert record["companyId"] == caller.acme
    assert "companyId_display" not in record
    be(caller, "manager", caller.a)
    assert shown(caller, id)["companyId_display"] == "Acme"


def test_one_lookup_per_link_field(caller, monkeypatch):
    looked_up = []
    lookup = caller.db._lookup_display_values

    def counted(entity, *args):
        looked_up.append(entity.name)
        return lookup(entity, *args)

    monkeypatch.setattr(caller.db, "_lookup_display_values", counted)
    for company in (caller.acme, caller.zeta, caller.beta):
        contact(caller, companyId=company)
    assert len(caller.query("Contact")["data"]) == 3
    assert sorted(looked_up) == ["Company", "Tenant"]


# ---------------------------------------------------------------------------
# Without a caller (rule 6), and what stays as it was (rule 7)
# ---------------------------------------------------------------------------


@pytest.fixture
def nobody(caller, monkeypatch):
    """Sign-in switched off, or MCP tools without a configured user."""
    link(caller, monkeypatch, "Company", "website", "User")
    caller.session.role = None
    if caller.is_api:
        monkeypatch.setattr(caller.session.module, "jwt_service", None)
        monkeypatch.setattr(
            caller,
            "_api",
            lambda method, path, body=None: caller.http(method, path, body).json(),
        )
    return caller


def test_without_a_caller_links_and_names_are_not_limited(nobody):
    data = {**NEW, "tenantId": nobody.a, "companyId": nobody.beta}
    record = shown(nobody, saved(save(nobody, "Contact", data))["id"])
    assert record["companyId_display"] == "Beta-secret"
    unused = save(nobody, "Contact", {**data, "companyId": uuid.uuid4().hex})
    assert codes(unused) == [(NOT_FOUND, "companyId")]


def test_without_a_caller_owners_are_compared_as_stored(owned, nobody):
    unused = save(nobody, "Category", {owned.owner: uuid.uuid4().hex}, owned.under)
    assert codes(unused) == [*MISMATCH, (NOT_FOUND, owned.owner)]
    assert saved(save(nobody, "Category", {owned.owner: owned.outside}, owned.under))


def test_without_a_caller_a_global_name_shows(nobody, monkeypatch):
    monkeypatch.setattr(nobody.loader.get_entity("Category"), "scope", "global")
    link(nobody, monkeypatch, "Contact", "companyId", "Category")
    record = shown(nobody, contact(nobody, companyId=nobody.theirs))
    assert record["companyId_display"] == "Theirs-secret"


def test_without_a_caller_people_and_tenants_have_no_name(nobody):
    data = {"name": "New", "tenantId": nobody.a, "website": nobody.ann}
    record = shown(nobody, saved(save(nobody, "Company", data))["id"], "Company")
    assert (record["website"], record["tenantId"]) == (nobody.ann, nobody.a)
    assert record["website_display"] is record["tenantId_display"] is None


def test_global_entities_stay_open(caller, monkeypatch):
    monkeypatch.setattr(caller.loader.get_entity("Category"), "scope", "global")
    link(caller, monkeypatch, "Contact", "companyId", "Category")
    created = saved(save(caller, "Contact", {**NEW, "companyId": caller.theirs}))
    assert shown(caller, created["id"])["companyId_display"] == "Theirs-secret"


def test_an_entity_without_a_tenant_field_stays_open(caller, monkeypatch):
    company = caller.loader.get_entity("Company")
    fields = [f for f in company.fields if f.name != "tenantId"]
    monkeypatch.setitem(caller.loader.entities, "Company", replace(company, fields=fields))
    created = saved(save(caller, "Contact", {**NEW, "companyId": caller.beta}))
    assert shown(caller, created["id"])["companyId_display"] == "Beta-secret"


def test_links_inside_the_tenant_work_as_before(caller):
    created = saved(save(caller, "Contact", {**NEW, "companyId": caller.acme}))
    moved = saved(save(caller, "Contact", {"companyId": caller.zeta}, created["id"]))
    assert shown(caller, moved["id"])["companyId_display"] == "Zeta"
    # Emptying the link asks to confirm a warning, and that still works
    _, asked = save(caller, "Contact", {"companyId": None}, created["id"])
    assert [w["code"] for w in asked["warnings"]] == ["NO_COMPANY"]
    token = asked["acknowledgmentToken"]
    emptied = saved(save(caller, "Contact", {"companyId": None}, created["id"], token))
    assert emptied["companyId"] is None


def test_email_addresses_are_still_unique_across_tenants(caller):
    be(caller, "admin", caller.a)
    taken = {"name": "Bob", "email": f"bob-{caller.mark}@example.com"}
    assert codes(save(caller, "User", taken)) == [("DUPLICATE_EMAIL", "email")]


def test_a_hosts_query_function_gets_the_same_arguments():
    """validate_record() in another app has its own data and its own rules for it."""
    folder = {
        "entity": "Folder",
        "abbreviation": "FLD",
        "fields": [
            {"name": "id", "type": "id", "primaryKey": True},
            {"name": "code", "type": "text"},
            {"name": "ownerId", "type": "relation"},
            {"name": "parentId", "type": "relation"},
        ],
        "validators": [{"type": "unique", "params": {"fields": ["code", "ownerId"]}}],
    }
    for field, to in ((folder["fields"][2], "User"), (folder["fields"][3], "Folder")):
        field["relation"] = {"entity": to, "onDelete": "cascade"}
    calls = []

    def query(entity, filter, tenant_id):
        calls.append((entity, filter, tenant_id))
        named = {c["field"]: c["value"] for c in filter["and"]}
        return [] if "code" in named else [{"id": named["id"], "ownerId": "U1", "parentId": None}]

    def eq(field, value):
        return {"field": field, "op": "eq", "value": value}

    model = MetadataLoader.from_documents([folder]).get_entity("Folder")
    record = {"id": "F2", "code": "a", "ownerId": "U1", "parentId": "F1"}
    result = validate_record(
        model,
        record,
        query=query,
        user_context=UserContext(tenant_id="T1", user_id="U1", roles=["user"]),
    )
    assert result.valid and not result.skipped
    assert calls == [
        ("Folder", {"and": [eq("code", "a"), eq("ownerId", "U1")]}, "T1"),
        ("User", {"and": [eq("id", "U1")]}, None),
        ("Folder", {"and": [eq("id", "F1")]}, None),
        ("Folder", {"and": [eq("id", "F1")]}, None),
        ("Folder", {"and": [eq("id", "F1")]}, None),
    ]
