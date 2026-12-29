"""An update always applies to the record it names (MF-069).

A primary key in the data is ignored, whatever it holds, so the unique rules leave out
the record being updated and no other. Each case runs on SQLite and PostgreSQL, through
the API and the MCP tools.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add rows under fresh ids and remove only those.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

from metaforge.hooks import HookService
from metaforge.metadata.loader import (
    FieldPermissions,
    HookConfig,
    MetadataLoader,
    ValidatorConfig,
)

from .test_field_read_permissions import _api_session, _mcp_session
from .test_password_hash_hidden import Caller
from .test_query_filters import _set_database
from .test_tenant_accounts import _add, _with_people, be, codes, everything, rows

BACKEND_DIR = Path(__file__).parent.parent

OTHER = "the other record's id"
# What the data holds as the primary key
SENT = [OTHER, "no-such-id", None, "", 5, True, ["x"], {"x": 1}]
sent_ids = pytest.mark.parametrize("sent", SENT, ids=str)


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
def caller(connected):
    yield from _with_people(connected, "not-a-hash")


def _id(sent, other: str):
    return other if sent == OTHER else sent


def _unique(*fields: str, scope: str = "tenant") -> ValidatorConfig:
    params = {"fields": list(fields), "scope": scope}
    return ValidatorConfig(type="unique", params=params, message="Taken", code="TAKEN")


# ---------------------------------------------------------------------------
# Unique values (rules 1, 2 and 4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entity", ["User", "Tenant", "TenantMembership"])
def test_a_value_another_record_has_is_refused(caller, entity):
    """One rule over one field, one over a tenant's own, and one over several fields."""
    id, other, change, error = {
        "User": (
            caller.ann,
            caller.bob,
            {"email": f"bob-{caller.mark}@example.com"},
            ("DUPLICATE_EMAIL", "email"),
        ),
        "Tenant": (caller.a, caller.b, {"slug": caller.b}, ("DUPLICATE_SLUG", "slug")),
        "TenantMembership": (
            caller.ann_in_a,
            caller.sam_in_a,
            {"userId": caller.sam},
            ("DUPLICATE_MEMBERSHIP", "userId"),
        ),
    }[entity]
    before = everything(caller)
    whole = caller.get(id, entity)["data"]
    usual = caller.update(id, change, entity=entity)
    assert codes(usual) == [error]
    for data in (change, {**whole, **change}):
        for sent in SENT:
            reply = caller.update(id, {**data, "id": _id(sent, other)}, entity=entity)
            assert reply == usual, sent
    assert everything(caller) == before


@sent_ids
def test_the_record_named_is_the_one_saved(caller, sent):
    """Its own unique value is no obstacle, in part of the record or all of it."""
    before = everything(caller)
    whole = caller.get(caller.ann)["data"]
    key = {"id": _id(sent, caller.bob)}
    name, part, all_of_it = "ann", {"name": "Anna"}, {**whole, "name": "Ann"}
    for data in (whole, all_of_it, key, {**whole, **key}, {**part, **key}, {**all_of_it, **key}):
        saved = caller.update(caller.ann, data)["data"]
        assert saved["id"] == caller.ann
        assert saved["email"] == whole["email"]
        name = data.get("name", name)
        assert saved["name"] == name
    after = everything(caller)
    changed = {name for name in before if before[name] != after[name]}
    assert after.keys() == before.keys()
    assert changed == {("User", caller.ann)}


@sent_ids
def test_a_rule_within_a_tenant(caller, sent, monkeypatch):
    contact = caller.loader.get_entity("Contact")
    monkeypatch.setattr(contact, "validators", [_unique("email", "lastName")])
    name = {"firstName": "Cy", "lastName": "Lee", "status": "lead"}
    made = []

    def add(email: str, tenant: str) -> str:
        made.append(_add(caller, "Contact", email=email, tenantId=tenant, **name))
        return made[-1]

    try:
        mine, other = add("mine@example.com", caller.a), add("other@example.com", caller.a)
        theirs = add("theirs@example.com", caller.b)
        key = {"id": _id(sent, other)}
        taken = caller.update(mine, {**key, "email": "other@example.com"}, entity="Contact")
        assert codes(taken) == [("TAKEN", "email")]
        [row] = rows(caller, "Contact", id=mine)
        assert row["email"] == "mine@example.com"

        # One that only another tenant's record has is free here, as before
        key = {"id": _id(sent, theirs)}
        free = caller.update(mine, {**key, "email": "theirs@example.com"}, entity="Contact")
        assert (free["data"]["id"], free["data"]["email"]) == (mine, "theirs@example.com")
        again = caller.update(mine, {**free["data"], **key}, entity="Contact")
        assert again["data"]["id"] == mine
    finally:
        for id in made:
            caller.db.delete(contact, id)


# ---------------------------------------------------------------------------
# Drafts, and a key with another name
# ---------------------------------------------------------------------------


@pytest.fixture
def draft(caller, monkeypatch):
    """Makes a draft entity with two records, "one" and "two"."""
    if caller.is_api:
        db = sys.modules["metaforge.api.app"].draft_db
    else:
        db = sys.modules["metaforge.mcp.server"]._get_services().draft_db
    made = []

    def make(key: str, *validators: ValidatorConfig):
        name = f"Draft{uuid.uuid4().hex}"
        fields = [
            {"name": key, "type": "id", "primaryKey": True},
            {"name": "label", "type": "text"},
            {"name": "note", "type": "text"},
        ]
        loader = MetadataLoader.from_documents([{"entity": name, "fields": fields}])
        entity = loader.get_entity(name)
        entity.is_draft, entity.validators = True, list(validators)
        monkeypatch.setitem(caller.loader.entities, name, entity)
        db.initialize_entity(entity)
        made.append(name)
        for id in ("one", "two"):
            db.create(entity, {key: id, "label": f"label {id}"})
        return name, lambda id: db.get(entity, id)

    yield make
    for name in made:
        db.drop_entity_table(name)


@sent_ids
def test_a_draft(caller, draft, sent):
    name, stored = draft("id", _unique("label"))
    key = {"id": _id(sent, "two")}
    taken = caller.update("one", {**key, "label": "label two"}, entity=name)
    assert codes(taken) == [("TAKEN", "label")]
    assert stored("one")["label"] == "label one"
    saved = caller.update("one", {**key, "label": "label one", "note": "new"}, entity=name)
    assert (saved["data"]["id"], saved["data"]["note"]) == ("one", "new")
    assert stored("two")["note"] is None


@sent_ids
def test_a_key_with_another_name(caller, draft, sent):
    rule = ValidatorConfig(type="expression", params={"rule": "code == original.code"})
    name, stored = draft("code", rule)
    data = {"code": _id(sent, "two"), "note": "new"}
    saved = caller.update("one", data, entity=name)
    assert (saved["data"]["code"], saved["data"]["note"]) == ("one", "new")
    assert stored("two")["note"] is None


# ---------------------------------------------------------------------------
# Rules, messages, hooks and warnings (rules 3 and 4)
# ---------------------------------------------------------------------------


@sent_ids
def test_everything_sees_the_real_id(caller, sent, monkeypatch):
    user = caller.loader.get_entity("User")
    same = ValidatorConfig(type="expression", params={"rule": "id == original.id"})
    look = ValidatorConfig(
        type="expression",
        params={"rule": "false"},
        message="Look at {id}",
        code="LOOK",
        severity="warning",
    )
    monkeypatch.setattr(user, "validators", [*user.validators, same, look])
    points = ["beforeSave", "afterSave", "afterCommit"]
    monkeypatch.setattr(user, "hooks", {p: [HookConfig(name="see", on=["update"])] for p in points})
    seen = []

    async def see(self, point, definitions, context):
        ids = (context.record["id"], context.original["id"], "id" in context.changes)
        seen.append((point, *ids))

    monkeypatch.setattr(HookService, "run_hooks", see)

    key = {"id": _id(sent, caller.bob)}
    asked = caller.update(caller.ann, {**key, "name": "Anna"})
    assert asked["requiresAcknowledgment"] is True
    assert [w["message"] for w in asked["warnings"]] == [f"Look at {caller.ann}"]
    assert asked["data"]["id"] == caller.ann
    assert seen == []

    # Confirmed with the record that was shown, whatever id it has now
    token = asked["acknowledgmentToken"]
    saved = caller.update(caller.ann, {**asked["data"], **key}, token)
    assert (saved["data"]["id"], saved["data"]["name"]) == (caller.ann, "Anna")
    if caller.is_api:
        assert seen == [(point, caller.ann, caller.ann, False) for point in points]


@sent_ids
def test_confirming_a_warning_when_the_role_cannot_see_the_id(caller, sent, monkeypatch):
    """The id in the data isn't part of what is confirmed."""
    contact = caller.loader.get_entity("Contact")
    [key_field] = [f for f in contact.fields if f.name == "id"]
    monkeypatch.setattr(key_field, "permissions", FieldPermissions("manager", "manager"))
    be(caller, "user", caller.a)
    row = {"tenantId": caller.a, "firstName": "Cy", "lastName": "Lee", "status": "lead"}
    id = _add(caller, "Contact", **row)
    try:
        key = {"id": _id(sent, "someone-else")}
        asked = caller.update(id, {**key, "lastName": "Low"}, entity="Contact")
        assert [w["code"] for w in asked["warnings"]] == ["NO_COMPANY"]
        assert "id" not in asked["data"]
        token = asked["acknowledgmentToken"]
        saved = caller.update(id, asked["data"], token, entity="Contact")
        assert saved["data"]["lastName"] == "Low"
    finally:
        caller.db.delete(contact, id)
