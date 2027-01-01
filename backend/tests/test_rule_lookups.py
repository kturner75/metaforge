"""count(), exists(), lookup() and the caller's identity in rules (MF-073).

Most cases save a category through the API and the MCP tools, on SQLite and
PostgreSQL, and give the same record to validate_record(), with a callback that
answers from the lists the same caller gets. The answers have to agree.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add rows under fresh ids and remove only those.
"""

from __future__ import annotations

from datetime import date

import pytest

from metaforge.auth.permissions import _reads_data
from metaforge.hooks import HookRegistry, HookResult
from metaforge.metadata.loader import (
    DefaultConfig,
    EntityPermissions,
    FieldPermissions,
    HookConfig,
    MetadataLoader,
    ValidatorConfig,
)
from metaforge.persistence.draft import DraftAdapter
from metaforge.validation import UserContext, validate_record
from metaforge.validation.integration import EntityLifecycleFactory
from metaforge.validation.record import AsyncQueryCallbackError

from .test_links_within_tenant import (  # noqa: F401
    add,
    connected,
    database,
    save,
    saved,
)
from .test_links_within_tenant import caller as people_and_companies  # noqa: F401
from .test_tenant_accounts import be, password_hash, rows  # noqa: F401


@pytest.fixture
def caller(people_and_companies):  # noqa: F811
    """An admin of tenant A, which has the companies Acme and Zeta; B has Beta-secret."""
    be(people_and_companies, "admin", people_and_companies.a)
    return people_and_companies


def put(model, monkeypatch, place: str, rule: str) -> None:
    """Make ``rule`` the only rule of an entity, in one of the places a rule can be."""
    overwrite = {"field": "description", "policy": "overwrite"}
    validators = {
        "warning": ("expression", {"rule": rule}, "No", "NO", "warning"),
        "required": ("conditionalRequired", {"field": "description", "when": rule}, "", "NEEDED"),
        "immutable": ("immutable", {"fields": ["name"], "when": rule}, "", "LOCKED"),
    }
    defaults = {
        "default when": {**overwrite, "value": "filled", "when": rule},
        "default": {**overwrite, "expression": rule},
    }
    chosen = [ValidatorConfig(*validators[place])] if place in validators else []
    monkeypatch.setattr(model, "validators", chosen)
    chosen = [DefaultConfig(**defaults[place])] if place in defaults else []
    monkeypatch.setattr(model, "defaults", chosen)


FIELD = {
    "warning": None,
    "required": "description",
    "immutable": None,
    "default when": "description",
    "default": "description",
}


def callback(caller):
    """What an app would pass: its own rows, here the lists this caller gets."""

    def query(entity, filter, tenant_id):
        assert tenant_id in (caller.a, None)  # None from a check that isn't a rule
        names = {f.name for f in caller.loader.get_entity(entity).fields}
        assert all(c["op"] == "eq" and c["field"] in names for c in filter["and"])
        listed = caller.query(entity, limit=1000)["data"]
        return [r for r in listed if all(r[c["field"]] == c["value"] for c in filter["and"])]

    return query


def embedded(caller, data: dict, original: dict | None = None, query=None):
    user_id = "caller" if caller.is_api else caller.session.user_id
    return validate_record(
        caller.loader.get_entity("Category"),
        {**(original or {}), **data},
        "update" if original else "create",
        query or callback(caller),
        original=original,
        user_context=UserContext(caller.a, user_id, ["admin"]),
    )


def found(errors) -> list[tuple]:
    return [(e.code, e.field, e.severity.value) for e in errors]


# ---------------------------------------------------------------------------
# Answers (rules 1 to 4, 6)
# ---------------------------------------------------------------------------

# Each is true for the new category {"name": "New", "description": <Acme's id>}
TRUE = [
    'count("Company", {}) == 2',
    'count("Company", {"name": "Acme"}) == 1',
    'count("Company", {"name": "Acme", "industry": "retail"}) == 0',
    'count("Company", {"name": "Beta-secret"}) == 0',
    'exists("Company", {"id": description})',
    'exists("Company", {"name": "Zeta"}) && !exists("Company", {"name": "Beta-secret"})',
    'lookup("Company", "name", {"id": description}) == "Acme"',
    'exists("Company", {}) && lookup("Company", "website", {"id": description}) == null',
    'exists("Company", {}) && lookup("Company", "name", {"name": "Beta-secret"}) == null',
    # Accounts are global, but a list only shows the tenant's own
    'count("User", {}) == 3 && count("Tenant", {}) == 1 && count("TenantMembership", {}) == 3',
    'exists("User", {"name": "ann", "active": true}) && !exists("User", {"name": "bob"})',
    # A null that comes out of a field matches nothing, though Old has no parent either
    'count("Category", {"parentId": parentId}) == 0',
    '!exists("Category", {"id": id}) && lookup("Category", "name", {"id": id}) == null',
    # Only the filter that is used counts
    'count("Company", if(parentId == null, {"name": "Zeta"}, {"name": null})) == 1',
    'count("Company", if(parentId == null, {"name": parentId}, {"name": null})) == 0',
    # More than a page; and not the new record itself
    'count("Category", {"description": today()}) == 60 && count("Category", {"name": "New"}) == 0',
    'count("Category", {"sortOrder": 2 + 3}) == 1',
    'context.tenantId == tenantId && context.userId != null && "admin" in context.roles',
]


@pytest.mark.parametrize("rule", TRUE)
def test_a_rule_gives_the_same_right_answer_everywhere(caller, monkeypatch, rule):
    if "today" in rule:
        for number in range(60):
            add(caller, "Category", caller.a, name=f"{number}", description=f"{date.today()}")
    add(caller, "Category", caller.a, name="Old", sortOrder=5)
    add(caller, "Category", caller.b, name="Old", sortOrder=5)
    model = caller.loader.get_entity("Category")
    data = {"name": "New", "description": caller.acme}

    put(model, monkeypatch, "warning", f"!({rule})")
    there = embedded(caller, data)
    assert there.valid and [w.code for w in there.warnings] == ["NO"]
    answer = save(caller, "Category", data)[1]
    assert [w["code"] for w in answer["warnings"]] == ["NO"] and answer["valid"], answer

    put(model, monkeypatch, "warning", rule)
    there = embedded(caller, data)
    assert there.valid and not there.warnings
    assert saved(save(caller, "Category", data))["name"] == "New"


def effect(place: str, errors: list[tuple], record: dict) -> bool:
    if place.startswith("default"):
        return not errors and record["description"] in ("filled", 1, "1", "true")
    return errors == [("NEEDED", "description") if place == "required" else ("LOCKED", "name")]


@pytest.mark.parametrize("place", ["required", "immutable", "default when", "default"])
def test_every_kind_of_rule_sees_records_and_the_caller(caller, monkeypatch, place):
    """Also when what the caller sent, or the record, has a "context" of its own."""
    model = caller.loader.get_entity("Category")
    rule = (
        'exists("Company", {"name": "Zeta"}) && context.userId != null'
        ' && context.userId != "fake" && record.context.userId == "fake"'
    )
    if place == "default":  # a text field
        rule = f'if({rule}, "filled", "no")'
    put(model, monkeypatch, place, rule)
    data = {"name": "Changed", "context": {"userId": "fake"}}
    there = embedded(caller, data, original=rows(caller, "Category", id=caller.ours)[0])
    assert effect(place, [(e.code, e.field) for e in there.errors], there.record)
    answer = save(caller, "Category", data, caller.ours)[1]
    errors = [(e["code"], e["field"]) for e in answer.get("errors", [])]
    assert effect(place, errors, answer.get("data")), answer


# ---------------------------------------------------------------------------
# Rules that couldn't run (rules 2 and 5)
# ---------------------------------------------------------------------------

BROKEN = [
    'count("Nope", {}) == 0',
    'count("Company", {"nope": 1}) == 0',
    'lookup("Company", "nope", {"name": "Acme"}) == null',
    'lookup("Company", "name", {}) != "Acme"',
    'count("Company", {"website": null}) == 2',
    'exists("Company", {"name": ["Acme"]})',
    'exists("Company", {"name": {"is": "Acme"}})',
    'count("Company", "Acme") == 0',
    'count(5, {}) == 0',
    'lookup("Company", 5, {"name": "Acme"}) == null',
    'count("Company") == 2',
    'lookup("Company", {"name": "Acme"}) == null',
    # A null in the filter that is used, however it gets there
    'count("Company", if(true, {"name": null}, {"name": "Zeta"})) == 0',
    'count("Company", first([{"name": null}])) == 0',
]


def refused(caller, place: str, data: dict) -> str:
    """Saving is refused over the one rule, and nothing changes. Returns the message."""
    before = rows(caller, "Category", tenantId=caller.a)
    status, answer = save(caller, "Category", data, caller.ours)
    assert status in (422, None) and answer["valid"] is False, answer
    (error,) = answer["errors"]
    assert (error["code"], error["field"]) == ("EXPRESSION_ERROR", FIELD[place])
    assert error["severity"] == "error" and answer["warnings"] == []
    assert rows(caller, "Category", tenantId=caller.a) == before
    return error["message"]


# All of them in a warning, and two in every other place
IN_PLACES = [("warning", rule) for rule in BROKEN] + [
    (place, rule) for place in FIELD if place != "warning" for rule in (BROKEN[0], BROKEN[4])
]


@pytest.mark.parametrize(("place", "rule"), IN_PLACES)
def test_a_rule_that_could_not_run_refuses_the_save(caller, monkeypatch, place, rule):
    put(caller.loader.get_entity("Category"), monkeypatch, place, rule)
    data = {"name": "Changed", "description": ""}
    assert "couldn't run" in refused(caller, place, data)
    there = embedded(caller, data, original=rows(caller, "Category", id=caller.ours)[0])
    assert found(there.errors) == [("EXPRESSION_ERROR", FIELD[place], "error")]
    assert not there.valid and not there.warnings and "couldn't run" in there.errors[0].message


@pytest.mark.parametrize("filter", ['{"sortOrder": "many"}', '{"name": 5}', '{"name": true}'])
def test_a_value_the_field_cannot_hold_is_refused_on_both_databases(caller, monkeypatch, filter):
    rule = f'!exists("Category", {filter})'
    put(caller.loader.get_entity("Category"), monkeypatch, "warning", rule)
    assert "needs to be" in refused(caller, "warning", {"name": "Changed"})


def test_a_message_never_quotes_what_the_caller_cannot_read(caller, monkeypatch):
    model = caller.loader.get_entity("Category")
    caller.db.update(model, caller.ours, {"description": "hidden-text"})
    # A value of another record
    put(model, monkeypatch, "warning", '-lookup("Company", "name", {"name": "Zeta"}) == 1')
    message = refused(caller, "warning", {"name": "Changed"})
    assert "not shown" in message and "Zeta" not in message
    # A field of this one
    put(model, monkeypatch, "required", 'exists("Company", {"name": -description})')
    assert "hidden-text" in refused(caller, "required", {"name": "Changed"})
    policies = {"description": FieldPermissions(read="manager", write="manager")}
    monkeypatch.setattr(model, "permissions", EntityPermissions(field_policies=policies))
    be(caller, "user", caller.a)
    assert refused(caller, "required", {"name": "Changed"}) == "Expression evaluation failed"


NOTES = 'lookup("Company", "notes", {"name": "Acme"})'
QUOTING = [
    f"exists({NOTES}, {{}})",
    f'lookup("Company", {NOTES}, {{"name": "Zeta"}}) == null',
]


@pytest.fixture
def noted(caller, monkeypatch):
    """Acme has notes that the caller's role can't read."""
    company = caller.loader.get_entity("Company")
    caller.db.update(company, caller.acme, {"notes": "reserved-note"})
    policies = {"notes": FieldPermissions(read="manager", write="manager")}
    monkeypatch.setattr(company, "permissions", EntityPermissions(field_policies=policies))
    be(caller, "user", caller.a)
    return caller


@pytest.mark.parametrize("place", ["warning", "default"])
@pytest.mark.parametrize("rule", QUOTING)
def test_a_message_never_quotes_what_was_looked_up(noted, monkeypatch, place, rule):
    put(noted.loader.get_entity("Category"), monkeypatch, place, rule)
    message = refused(noted, place, {"name": "Changed"})
    assert "couldn't run" in message and "reserved" not in message


def test_another_failure_still_skips_a_default(caller, monkeypatch):
    model = caller.loader.get_entity("Category")
    put(model, monkeypatch, "default when", 'exists("Company", {})')
    wrong = DefaultConfig("name", value="No", policy="overwrite", when="name > 5")
    monkeypatch.setattr(model, "defaults", [wrong, *model.defaults])
    record = saved(save(caller, "Category", {"name": "New"}))
    assert (record["name"], record["description"]) == ("New", "filled")


# ---------------------------------------------------------------------------
# Hooks (rules 4 to 6)
# ---------------------------------------------------------------------------


@pytest.fixture
def hooked(caller, monkeypatch):
    """Adds a hook to the category; returns the names it ran for. Only the API has hooks."""
    if not caller.is_api:
        pytest.skip("the MCP tools run no hooks")
    kept, ran = HookRegistry._hooks.copy(), []

    async def hook(ctx):
        ran.append(ctx.record["name"])
        return HookResult()

    def declare(point: str, when: str) -> list:
        on = ["create", "update", "delete"]
        hooks = {point: [HookConfig("mf073", on=on, when=when)]}
        monkeypatch.setattr(caller.loader.get_entity("Category"), "hooks", hooks)
        return ran

    HookRegistry._hooks["mf073"] = hook
    yield declare
    HookRegistry._hooks.clear()
    HookRegistry._hooks.update(kept)


def delete(caller, id: str) -> dict:
    return caller._api("DELETE", f"/api/entities/Category/{id}")


@pytest.mark.parametrize(
    ("point", "stored"),
    [("beforeSave", 0), ("afterSave", 1), ("afterCommit", 1), ("beforeDelete", 1)],
)
def test_a_hooks_condition(caller, hooked, point, stored):
    when = f'count("Category", {{"name": "New"}}) == {stored} && context.userId == "caller"'
    ran = hooked(point, when)
    id = saved(save(caller, "Category", {"name": "New"}))["id"]
    if point == "beforeDelete":
        assert delete(caller, id) == {"success": True}
    assert ran == ["New"]


@pytest.mark.parametrize("point", ["beforeSave", "afterSave", "beforeDelete", "afterCommit"])
def test_a_hooks_condition_that_could_not_run(caller, hooked, monkeypatch, caplog, point):
    ran = hooked(point, 'count("Nope", {}) == 0')
    before = rows(caller, "Category", tenantId=caller.a)
    send = {
        "beforeDelete": lambda: delete(caller, caller.ours),
        "afterSave": lambda: save(caller, "Category", {"name": "Changed"}, caller.ours)[1],
    }.get(point, lambda: save(caller, "Category", {"name": "New"})[1])
    answer = send()
    if point == "afterCommit":  # also so on main: it is too late to refuse anything
        assert answer["data"]["name"] == "New" and ran == []
        assert "when condition failed" in caplog.text
        return
    (error,) = answer["errors"]
    assert error["code"] == "HOOK_ABORT" and "Unknown entity 'Nope'" in error["message"]
    caller.db.commit()
    assert ran == [] and rows(caller, "Category", tenantId=caller.a) == before
    policies = {"description": FieldPermissions(read="admin", write="admin")}
    hidden = EntityPermissions(field_policies=policies)
    monkeypatch.setattr(caller.loader.get_entity("Category"), "permissions", hidden)
    be(caller, "manager", caller.a)
    assert send()["errors"][0]["message"] == "Hook 'mf073' failed"


@pytest.mark.parametrize("rule", QUOTING)
def test_a_hooks_message_never_quotes_what_was_looked_up(noted, hooked, rule):
    hooked("beforeSave", rule)
    (error,) = save(noted, "Category", {"name": "New"})[1]["errors"]
    assert error["code"] == "HOOK_ABORT" and "couldn't run" in error["message"]
    assert "reserved" not in error["message"]


def test_a_drafts_hook_reads_from_the_draft_database(caller, hooked, monkeypatch):
    drafts = DraftAdapter(":memory:")
    drafts.connect()
    for entity in ("Category", "Tenant"):
        drafts.initialize_entity(caller.loader.get_entity(entity))
    tenant = caller.loader.get_entity("Tenant")
    drafts.create(tenant, {"id": caller.a, "name": "A", "slug": "a", "active": 1})
    module = caller.session.module
    factory = EntityLifecycleFactory(drafts, caller.loader)
    monkeypatch.setattr(module, "draft_db", drafts)
    monkeypatch.setattr(module, "draft_lifecycle_factory", factory)
    monkeypatch.setattr(caller.loader.get_entity("Category"), "is_draft", True)
    ran = hooked("afterSave", 'count("Category", {"name": "New"}) == 1')
    saved(save(caller, "Category", {"name": "New"}))
    assert ran == ["New"]
    drafts.close()


# ---------------------------------------------------------------------------
# validate_record() by itself (rules 3 to 5)
# ---------------------------------------------------------------------------


@pytest.fixture
def plan():
    fields = [{"name": "id", "type": "id", "primaryKey": True}] + [
        {"name": name, "type": "text"} for name in ("name", "description", "status")
    ]
    document = {"entity": "Plan", "abbreviation": "PL", "fields": fields}
    return MetadataLoader.from_documents([document]).get_entity("Plan")


OPEN_STEPS = 'status != "approved" || count("Step", {"planId": id, "due": today()}) == 0'
APPROVED = {"id": "P1", "name": "Plan", "status": "approved"}


def test_what_the_callback_gets(plan, monkeypatch):
    calls = []

    def query(*call):
        calls.append(call)
        return [{"id": "S1"}]

    put(plan, monkeypatch, "warning", f'({OPEN_STEPS}) || count("Step", {{}}) == 1')
    there = validate_record(plan, APPROVED, query=query, user_context=UserContext("t1"))
    assert there.valid and not there.warnings
    conditions = [("planId", "P1"), ("due", date.today().isoformat())]
    filter = {"and": [{"field": f, "op": "eq", "value": v} for f, v in conditions]}
    assert calls == [("Step", filter, "t1"), ("Step", {"and": []}, "t1")]


@pytest.mark.parametrize("place", FIELD)
def test_without_a_callback_a_rule_is_an_error(plan, monkeypatch, place):
    put(plan, monkeypatch, place, OPEN_STEPS)
    unique = ValidatorConfig("unique", {"fields": ["name"]}, "Taken", "TAKEN")
    monkeypatch.setattr(plan, "validators", [*plan.validators, unique])
    update = {"operation": "update", "original": APPROVED}
    there = validate_record(plan, APPROVED, **update)
    assert found(there.errors) == [("EXPRESSION_ERROR", FIELD[place], "error")]
    assert "no query callback was given to read Step records" in there.errors[0].message
    assert not there.valid
    # Only a call that is reached counts, and one about a null needs no records
    draft = validate_record(plan, {**APPROVED, "status": "draft"}, **update)
    new = validate_record(plan, {**APPROVED, "id": None}, **update)
    for other in (draft, new):
        assert "EXPRESSION_ERROR" not in [e.code for e in other.errors]
        assert [s.type for s in other.skipped] == ["unique"]


@pytest.mark.parametrize("place", FIELD)
async def test_inside_an_event_loop(plan, monkeypatch, place):
    """A callback that raises is an error; an async one is the app's mistake."""
    put(plan, monkeypatch, place, OPEN_STEPS)
    update = {"operation": "update", "original": APPROVED}

    def failing(entity, filter, tenant_id):
        raise RuntimeError("the store is closed")

    there = validate_record(plan, APPROVED, query=failing, **update)
    assert found(there.errors) == [("EXPRESSION_ERROR", FIELD[place], "error")]
    assert "the store is closed" in there.errors[0].message

    async def waiting(entity, filter, tenant_id):
        return []

    with pytest.raises(AsyncQueryCallbackError):
        validate_record(plan, APPROVED, query=waiting, **update)


def test_without_a_caller_the_context_is_empty(plan, monkeypatch):
    rule = 'context.userId == null && context.tenantId == null && !("x" in context.roles)'
    put(plan, monkeypatch, "warning", f'{rule} && record.context.userId == "x"')
    theirs = {"userId": "x", "tenantId": "x", "roles": ["x"]}
    there = validate_record(plan, {"name": "Plan", "context": theirs})
    assert there.valid and not there.warnings


def test_a_default_that_counts_records_reads_data():
    """Its value is compared when a warning is confirmed, unlike one from the clock."""
    assert _reads_data('count("Step", {})') and _reads_data('1 + lookup("Step", "size", {})')
    assert not _reads_data("now()")
