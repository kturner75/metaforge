"""Listing and making lifecycle moves in the library, without a database (MF-ADR-0023).

The main case is the campaign of test_lifecycles.py. Every move tried here goes
through ``move()``, which also checks that the list agrees with it and that nothing
passed in has changed.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from datetime import datetime, timedelta

import pytest

from metaforge.metadata.lifecycles import resolve_lifecycles
from metaforge.validation import (
    Actor,
    Severity,
    UserContext,
    ValidationError,
    ValidatorRegistry,
    apply_transition,
    available_transitions,
    register_canned_validators,
    validate_record,
)
from metaforge.validation.integration import AdapterQueryService
from metaforge.validation.record import AsyncQueryCallbackError

from .test_library_seam import SERVER_ONLY, _run_blocked, _Store
from .test_lifecycles import BILLING, CAMPAIGN_YAML, GONE, LC, _campaign, _load, _second
from .test_links_within_tenant import (  # noqa: F401
    add,
    caller,
    connected,
    database,
    save,
)
from .test_tenant_accounts import password_hash, rows  # noqa: F401

STATES = ["draft", "collecting", "ready_for_approval", "approved", "delivered", "cancelled"]
FROM = {
    "launch": ["draft"],
    "submit": ["collecting"],
    "approve": ["ready_for_approval"],
    "markDelivered": ["approved"],
    "cancel": ["draft", "collecting"],
}
OWNER = Actor("ann", "person", "T1")
DELEGATES = _Store({"CampaignDelegate": [{"campaign_id": "C1", "person_id": "dee"}]})
LAUNCH = f"{LC}.transitions.0"


class Check:
    """A validator of the app: finds what it is given, or raises it."""

    def __init__(self, found):
        self.found = found

    async def validate(self, ctx, query):
        if isinstance(self.found, Exception):
            raise self.found
        return self.found(ctx) if callable(self.found) else self.found


@pytest.fixture
def register(monkeypatch):
    """Registers validators for one test; the campaign's own find nothing."""
    register_canned_validators()

    def add_check(name, found):
        monkeypatch.setitem(ValidatorRegistry._factories, name, lambda definition: Check(found))

    add_check("engram.launchChecklist", [])
    add_check("engram.reviewGate", [])
    return add_check


def stored(status="draft", **values) -> dict:
    return {"id": "C1", "owner_id": "ann", "status": status, **values}


def move(entity, record, name, actor=OWNER, query=DELEGATES, **kwargs):
    before = copy.deepcopy((entity, record))
    result = apply_transition(entity, record, name, actor, query, **kwargs)
    listed = {t.name: t for t in available_transitions(entity, record, actor, query)}
    assert (entity, record) == before
    assert result.ok == (result.refusal is None) == (not result.errors)
    if result.ok:
        assert listed[name].ready and not listed[name].errors
    else:
        assert all(e.message.strip() and e.severity is Severity.ERROR for e in result.errors)
        assert (result.record, result.log, result.effects) == (None, None, [])
        assert (name in listed) == (result.refusal == "not_ready")
    if name in listed:
        found = (listed[name].ready, listed[name].errors, listed[name].warnings)
        assert found == (result.ok, result.errors, result.warnings)
    return result


def codes(errors) -> list[tuple]:
    return [(e.code, e.field) for e in errors]


# ---------------------------------------------------------------------------
# The campaign: every state, every move, everybody
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize(
    ("actor", "acted_as"),
    [
        (OWNER, "owner"),
        (Actor("dee", "person", "T1"), "delegate"),
        (Actor("out", "person", "T1", ("admin",)), None),
        (Actor("ann", "agent", "T1"), None),  # no move names agents
        (Actor(None, "system"), "system"),
    ],
    ids=["owner", "delegate", "outsider", "agent", "system"],
)
def test_the_campaign(register, actor, acted_as, state):
    entity = _load(_campaign())
    for name, states in FROM.items():
        result = move(entity, stored(state), name, actor)
        if state not in states:
            expected = "wrong_state"
        elif acted_as is None or (name == "markDelivered" and acted_as != "system"):
            expected = "not_allowed"
        else:
            expected = None
            assert (result.log.acted_as, result.log.from_state) == (acted_as, state)
            assert result.record == stored(result.log.to_state)
        assert result.refusal == expected, (name, result)


@pytest.mark.parametrize("record", [stored(None), stored(""), stored("gone"), {"id": "C1"}])
def test_a_record_without_a_known_state_cannot_move(register, record):
    entity = _load(_campaign())
    assert available_transitions(entity, record, OWNER, DELEGATES) == []
    result = move(entity, record, "launch")
    assert (result.refusal, codes(result.errors)) == ("wrong_state", [("WRONG_STATE", "status")])


def test_what_a_move_returns(register):
    entity = _load(_campaign())
    result = move(entity, stored(note="x"), "launch", reason="Ready")
    assert result.record == stored("collecting", note="x")
    assert result.effects == ["activateGrants", "cutSlices", "sendInvitations"]
    line = json.loads(json.dumps(result.log.to_dict()))
    assert datetime.fromisoformat(line.pop("at")).utcoffset() == timedelta(0)
    assert line == {
        "entity": "Campaign",
        "record_id": "C1",
        "lifecycle": "collection",
        "transition": "launch",
        "from_state": "draft",
        "to_state": "collecting",
        "actor_id": "ann",
        "actor_kind": "person",
        "acted_as": "owner",
        "tenant_id": "T1",
        "reason": "Ready",
    }
    listed = available_transitions(entity, stored(), OWNER, DELEGATES)
    assert [(t.name, t.lifecycle, t.to_state) for t in listed] == [
        ("launch", "collection", "collecting"),
        ("cancel", "collection", "cancelled"),
    ]


def test_mistakes_of_the_caller():
    with pytest.raises(ValueError, match="Campaign.*'lunch'.*launch, submit"):
        apply_transition(_load(_campaign()), stored(), "lunch", OWNER)
    plain = _load(_campaign({"lifecycles": GONE}))
    assert available_transitions(plain, stored(), OWNER) == []
    with pytest.raises(TypeError, match="kind"):
        Actor("ann")
    with pytest.raises(ValueError, match="robot"):
        Actor("ann", "robot")


# ---------------------------------------------------------------------------
# Who
# ---------------------------------------------------------------------------

BROKEN = {f"{LC}.actors.owner": "-owner_id == 1"}
BY_ROLE = {f"{LAUNCH}.by": ["manager", "owner"]}
AGENTS = {f"{LAUNCH}.kinds": ["agent"]}


@pytest.mark.parametrize(
    ("changes", "actor", "acted_as"),
    [
        # Nobody's record, and nobody's id
        ({}, Actor(None, "person"), None),
        ({}, Actor("", "person"), None),
        (BY_ROLE, Actor(None, "person", roles=("admin",)), None),
        # Roles: that one or higher, the highest counts, unknown ones don't
        (BY_ROLE, Actor("x", "person", roles=("manager",)), "manager"),
        (BY_ROLE, Actor("x", "person", roles=("boss", "readonly", "admin")), "manager"),
        (BY_ROLE, Actor("x", "person", roles=("user", "boss")), None),
        (BY_ROLE, Actor("x", "person"), None),
        # An agent needs its kind and a match; then people can't
        (AGENTS, Actor("dee", "agent"), "delegate"),
        (AGENTS, Actor("out", "agent"), None),
        (AGENTS, Actor("dee", "person"), None),
        (AGENTS, Actor(None, "system"), None),
        # A check that can't run matches nobody, and the next name is tried
        (BROKEN, Actor("dee", "person"), "delegate"),
        (BROKEN, Actor("ann", "person"), None),
    ],
)
def test_who_may_make_a_move(register, changes, actor, acted_as):
    record = stored(owner_id=actor.id if changes is BROKEN or actor.id == "" else None)
    result = move(_load(_campaign(changes)), record, "launch", actor)
    if acted_as:
        assert result.log.acted_as == acted_as
        return
    assert (result.refusal, codes(result.errors)) == ("not_allowed", [("NOT_ALLOWED", None)])
    broken = changes is BROKEN
    assert ("the check for owner couldn't run" in result.errors[0].message) == broken


def test_a_check_without_a_callback_matches_nobody(register):
    result = move(_load(_campaign()), stored(), "launch", Actor("dee", "person"), query=None)
    assert result.refusal == "not_allowed"
    assert "the check for delegate couldn't run" in result.errors[0].message


# ---------------------------------------------------------------------------
# Ready
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("guard", "expected"),
    [
        ('status == "draft" && original.status == "draft" && context.userId == "ann"', None),
        ('status == "collecting"', ("GUARD_FAILED", "Not from Draft, ann")),
        ("owner_id > 5", ("EXPRESSION_ERROR", "The guard of 'launch' couldn't run")),
        ("count('Nope', 5) == 0", ("EXPRESSION_ERROR", "The guard of 'launch' couldn't run")),
    ],
)
def test_the_guard_reads_the_stored_record(register, guard, expected):
    changes = {f"{LAUNCH}.guard": guard, f"{LAUNCH}.message": "Not from {status}, {owner_id}"}
    result = move(_load(_campaign(changes)), stored(), "launch")
    if expected is None:
        assert result.ok, result
        return
    (error,) = result.errors
    assert (result.refusal, error.code) == ("not_ready", expected[0])
    assert error.message.startswith(expected[1])


def test_everything_that_blocks_is_collected_in_order(register):
    seen = []

    def checklist(ctx):
        seen.append((ctx.record["status"], ctx.record["note"], ctx.original_record["status"]))
        return [
            ValidationError("Add a topic to {status}", "TOPIC"),
            ValidationError("Was {original.status}", "PEOPLE"),
            ValidationError("Short", "SHORT", severity=Severity.WARNING),
        ]

    register("engram.launchChecklist", checklist)
    rule = 'status != "collecting" || original.status != "draft"'
    changes = {
        f"{LAUNCH}.guard": "false",
        f"{LAUNCH}.message": "No",
        "fields.3": {"name": "note", "type": "text"},
        "fields.4": {"name": "title", "type": "text", "validation": {"required": True}},
        "defaults": [{"field": "note", "expression": 'concat("now ", status)'}],
        "validators": [
            {"type": "expression", "params": {"rule": rule}, "message": "Rule", "code": "RULE"}
        ],
    }
    result = move(_load(_campaign(changes)), stored(), "launch")
    assert set(seen) == {("collecting", "now collecting", "draft")}
    assert result.refusal == "not_ready"
    assert [e.code for e in result.errors] == ["GUARD_FAILED", "TOPIC", "PEOPLE", "REQUIRED", "RULE"]
    messages = [e.message for e in result.errors]
    assert messages[1:3] == ["Add a topic to Collecting", "Was Draft"]
    assert [w.code for w in result.warnings] == ["SHORT"]

    register("engram.launchChecklist", lambda ctx: checklist(ctx)[2:])
    for path in (f"{LAUNCH}.guard", f"{LAUNCH}.message", "validators"):
        del changes[path]
    result = move(_load(_campaign(changes)), stored(title="T"), "launch")
    assert result.ok and [w.code for w in result.warnings] == ["SHORT"]
    assert result.record == stored("collecting", title="T", note="now collecting")


class Waiting:
    """A query service that needs an event loop."""

    async def query(self, entity, filter, tenant_id=None):
        await asyncio.sleep(0)
        return []

    async def exists(self, entity, filter, tenant_id=None):
        return bool(await self.query(entity, filter, tenant_id))


UNIQUE = {"type": "unique", "params": {"fields": ["owner_id"], "scope": "global"}}


@pytest.mark.parametrize(
    ("changes", "query", "named"),
    [
        ({f"{LAUNCH}.validators.0.type": "nobody.knows"}, DELEGATES, "nobody.knows.*registered"),
        ({f"{LAUNCH}.validators.0.severity": "info"}, DELEGATES, "launchChecklist.*info"),
        ({f"{LAUNCH}.validators.0.type": "no.factory"}, DELEGATES, "no.factory.*bad params"),
        ({f"{LAUNCH}.validators.0.type": "raises"}, DELEGATES, "raises.*boom"),
        ({f"{LAUNCH}.validators.0": UNIQUE}, None, "unique.*no query callback"),
        ({"validators": [UNIQUE]}, None, "unique.*no query callback"),
        ({"validators": [UNIQUE]}, Waiting(), "unique.*answers right away"),
        ({"validators": [{"type": "nobody.knows"}]}, DELEGATES, "nobody.knows.*registered"),
        ({"validators": [{"type": "no.factory"}]}, DELEGATES, "no.factory.*bad params"),
        (
            {"defaults": [{"field": "owner_id", "policy": "overwrite", "expression": "count('X')"}]},
            DELEGATES,
            "count.* couldn't run",
        ),
    ],
)
def test_what_cannot_run_blocks_the_move(register, monkeypatch, changes, query, named):
    def no_factory(definition):
        raise KeyError("bad params")

    monkeypatch.setitem(ValidatorRegistry._factories, "no.factory", no_factory)
    register("raises", RuntimeError("boom"))
    result = move(_load(_campaign(changes)), stored(), "launch", query=query)
    assert result.refusal == "not_ready" and len(result.errors) == 1, result
    assert re.search(named, result.errors[0].message), result.errors


@pytest.mark.parametrize("path", [f"{LAUNCH}.validators.0", "validators"])
def test_a_factory_cannot_change_the_metadata(register, monkeypatch, path):
    def factory(definition):
        definition.params["nested"].append(definition.params.pop("field"))
        return Check([])

    monkeypatch.setitem(ValidatorRegistry._factories, "takes.params", factory)
    config = {"type": "takes.params", "params": {"field": "owner_id", "nested": []}}
    changes = {path: [config] if path == "validators" else config}
    assert move(_load(_campaign(changes)), stored(), "launch").ok


@pytest.mark.parametrize(
    ("changes", "message", "expected"),
    [
        ({f"{LAUNCH}.guard": "false", f"{LAUNCH}.message": "{memo}"}, None, ("GUARD_FAILED", None)),
        ({}, "", ("TOPIC", "owner_id")),
        ({}, " {memo} ", ("TOPIC", "owner_id")),
    ],
)
def test_a_blank_message_is_replaced(register, changes, message, expected):
    found = [] if message is None else [ValidationError(message, "TOPIC", "owner_id")]
    register("engram.launchChecklist", found)
    result = move(_load(_campaign(changes)), stored(), "launch")
    assert codes(result.errors) == [expected]
    assert "'launch'" in result.errors[0].message


def test_an_async_callback_is_the_callers_mistake(register):
    async def query(entity, filter, tenant_id):
        return []

    with pytest.raises(AsyncQueryCallbackError):
        apply_transition(_load(_campaign()), stored(), "launch", Actor("dee", "person"), query)


# ---------------------------------------------------------------------------
# validate_record
# ---------------------------------------------------------------------------

REFUSED = [("STATE_CHANGE_REFUSED", "status")]
NOT_INITIAL = [("INITIAL_STATE_REQUIRED", "status")]
STATUS_DEFAULT = {"field": "status", "value": "approved", "policy": "overwrite"}


@pytest.mark.parametrize(
    ("changes", "operation", "record", "original", "expected", "status"),
    [
        ({}, "create", {}, None, [], "draft"),
        ({}, "create", {"status": ""}, None, [], "draft"),
        ({}, "create", {"status": "draft"}, None, [], "draft"),
        ({}, "create", {"status": "approved"}, None, NOT_INITIAL, "approved"),
        # After the field's own default, and before the rules
        ({"fields.2.default": "approved"}, "create", {}, None, NOT_INITIAL, "approved"),
        ({"defaults": [STATUS_DEFAULT]}, "create", {}, None, NOT_INITIAL, "approved"),
        (
            {"defaults": [{**STATUS_DEFAULT, "policy": "default"}]},
            *("create", {}, None, [], "draft"),
        ),
        ({}, "update", stored("approved", owner_id="x"), stored("approved"), [], "approved"),
        ({}, "update", stored("collecting"), stored(), REFUSED, "collecting"),
        ({}, "update", stored(None), stored(), REFUSED, None),
        ({}, "update", stored(""), stored(), REFUSED, ""),
        ({}, "update", {"id": "C1"}, stored(), REFUSED, None),
        ({}, "update", {"id": "C1"}, stored(None), [], None),
        ({}, "update", stored(), None, REFUSED, "draft"),
        ({"defaults": [STATUS_DEFAULT]}, "update", stored(), stored(), REFUSED, "approved"),
        ({}, "delete", stored("approved"), stored(), [], "approved"),
        # Without lifecycles, as before
        ({"lifecycles": GONE}, "create", {}, None, [], None),
        ({"lifecycles": GONE}, "update", stored("approved"), stored(), [], "approved"),
    ],
)
def test_only_a_move_changes_the_state(changes, operation, record, original, expected, status):
    out = validate_record(_load(_campaign(changes)), record, operation, original=original)
    assert codes(out.errors) == expected
    assert out.valid == (not expected) and out.record.get("status") == status
    assert all(e.message.startswith("Status") for e in out.errors)


@pytest.mark.parametrize(
    ("default", "field"),
    [(STATUS_DEFAULT, "status"), ({**STATUS_DEFAULT, "field": "billing", "value": "paid"}, "billing")],
)
def test_a_move_changes_only_its_own_field(register, default, field):
    changes = {"fields.3": BILLING, "lifecycles.money": _second()}
    record = stored(billing="unpaid")
    result = move(_load(_campaign(changes)), record, "launch")
    assert result.ok and result.record == {**record, "status": "collecting"}
    result = move(_load(_campaign({**changes, "defaults": [default]})), record, "launch")
    assert result.refusal == "not_ready"
    assert codes(result.errors) == [("STATE_CHANGE_REFUSED", field)]


# ---------------------------------------------------------------------------
# Where it runs
# ---------------------------------------------------------------------------


async def test_inside_a_running_event_loop(register):
    entity = _load(_campaign())
    assert move(entity, stored(), "launch", Actor("dee", "person")).ok
    result = move(entity, stored(), "launch", Actor("dee", "person"), Waiting())
    assert result.refusal == "not_allowed"


def test_with_the_servers_query_service(caller, monkeypatch):  # noqa: F811
    """A move and validate_record on a stored record, on SQLite and PostgreSQL."""
    model = caller.loader.get_entity("Category")
    state = next(f for f in model.fields if f.name == "description")
    options = [{"value": "open", "label": "Open"}, {"value": "shut", "label": "Shut", "closed": True}]
    monkeypatch.setattr(state, "type", "picklist")
    monkeypatch.setattr(state, "options", options)
    shut = {
        "name": "shut",
        "from": "open",
        "to": "shut",
        "by": ["known"],
        "guard": 'count("Company", {}) == 2',
        "message": "Two companies",
    }
    data = {
        "field": "description",
        "initial": "open",
        "actors": {"known": 'exists("Company", {"name": context.userId})'},
        "transitions": [shut],
    }
    parsed = resolve_lifecycles({"state": data}, entity_name="Category", fields=model.fields)
    monkeypatch.setattr(model, "lifecycles", parsed)
    parent = add(caller, "Category", caller.a, name="Parent", description="open")
    id = add(caller, "Category", caller.a, name="New", description="open", parentId=parent)
    record = rows(caller, "Category", id=id)[0]
    service = AdapterQueryService(caller.db, caller.loader)

    # Another tenant's company isn't a match
    outsider = Actor("Beta-secret", "person", caller.a)
    assert move(model, record, "shut", outsider, service).refusal == "not_allowed"
    result = move(model, record, "shut", Actor("Acme", "person", caller.a), service)
    assert result.ok, result
    caller.db.update(model, id, {"description": result.record["description"]})
    after = rows(caller, "Category", id=id)[0]
    assert after["description"] == "shut"

    user = UserContext(caller.a, "Acme", ["user"])

    def edit(**changes):
        return validate_record(
            model, {**after, **changes}, "update", service, original=after, user_context=user
        )

    assert edit(name="Changed").valid and edit(name="Changed").skipped == []
    assert codes(edit(description="open").errors) == [("STATE_CHANGE_REFUSED", "description")]
    # A link out of the tenant's reach: the same answer as the server's save
    here = edit(parentId=caller.theirs).errors
    there = save(caller, "Category", {"parentId": caller.theirs}, id)[1]["errors"]
    assert here and codes(here) == [(e["code"], e["field"]) for e in there]


def test_in_the_light_core():
    result = _run_blocked(
        f"""
        import yaml
        from metaforge.metadata.loader import MetadataLoader
        from metaforge.validation import Actor, apply_transition, available_transitions

        entity = MetadataLoader.from_documents([yaml.safe_load({CAMPAIGN_YAML!r})]).get_entity("Campaign")
        record, owner = {{"id": "C1", "owner_id": "ann", "status": "draft"}}, Actor("ann", "person")
        assert [t.ready for t in available_transitions(entity, record, owner)] == [False, True]
        assert apply_transition(entity, record, "cancel", owner).record["status"] == "cancelled"
        assert "metaforge.persistence" not in sys.modules
        print("ok")
        """,
        [*SERVER_ONLY, "jsonschema"],
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
