"""Tests for MF-075: lifecycles in entity metadata (MF-ADR-0023).

Every example and mistake goes through the JSON Schema and the loader, and says
which of them refuses it.
"""

from __future__ import annotations

import copy
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from metaforge.metadata.loader import EntityModel, MetadataLoader, ValidatorConfig
from metaforge.metadata.status import (
    StatusConfig,
    primary_status_field,
    resolve_sort,
    serialize_status,
)
from metaforge.metadata.validator import validate_yaml_file
from tests.test_library_seam import SCHEMAS_DIR, SERVER_ONLY, _run_blocked

CAMPAIGN_YAML = """\
entity: Campaign
fields:
  - { name: id, type: id, primaryKey: true }
  - { name: owner_id, type: text }
  - name: status
    type: picklist
    options:
      - { value: draft, label: Draft }
      - { value: collecting, label: Collecting, tone: info }
      - { value: ready_for_approval, label: Ready for approval, tone: warning }
      - { value: approved, label: Approved, tone: success }
      - { value: delivered, label: Delivered, tone: success, closed: true }
      - { value: cancelled, label: Cancelled, closed: true }

lifecycles:
  collection:
    field: status
    initial: draft
    actors:
      owner: "owner_id == context.userId"
      delegate: "exists('CampaignDelegate', {'campaign_id': id, 'person_id': context.userId})"
    transitions:
      - name: launch
        from: draft
        to: collecting
        by: [owner, delegate]
        validators: [{ type: engram.launchChecklist }]
        effects: [activateGrants, cutSlices, sendInvitations]
      - name: submit
        from: collecting
        to: ready_for_approval
        by: [owner, delegate]
        validators: [{ type: engram.reviewGate }]
      - name: approve
        from: ready_for_approval
        to: approved
        by: [owner, delegate]
        validators: [{ type: engram.reviewGate }]
        effects: [expireGrants, deliver]
      - name: markDelivered
        from: approved
        to: delivered
        kinds: [system]
      - name: cancel
        from: [draft, collecting]
        to: cancelled
        by: [owner, delegate]
        effects: [expireGrants]
"""

OWNED_BLOCK = {"block": "Owned", "fields": [{"name": "reviewerId", "type": "text"}]}

LC = "lifecycles.collection"
LAUNCH = f"{LC}.transitions.0"
DELIVERED = f"{LC}.transitions.3"  # the system-only move
GONE = object()  # remove the key


def _campaign(changes: dict[str, Any] | None = None) -> dict:
    """The example with values replaced, added or removed at dotted paths."""
    doc = yaml.safe_load(CAMPAIGN_YAML)
    for path, value in (changes or {}).items():
        *parents, last = [int(p) if p.isdigit() else p for p in path.split(".")]
        target = doc
        for part in parents:
            target = target[part]
        if value is GONE:
            del target[last]
        elif isinstance(target, list) and last == len(target):
            target.append(copy.deepcopy(value))
        else:
            target[last] = copy.deepcopy(value)
    return doc


def _load(doc: dict) -> EntityModel:
    return MetadataLoader.from_documents([doc], [OWNED_BLOCK]).get_entity("Campaign")


def _schema_accepts(tmp_path: Path, doc: dict) -> bool:
    path = tmp_path / "Campaign.yaml"
    path.write_text(yaml.safe_dump(doc))
    return validate_yaml_file(path, "entity.schema.json") == []


def _second(**changes: Any) -> dict:
    """A second lifecycle, on a field of its own."""
    move = {"name": "pay", "from": "unpaid", "to": "paid", "by": ["admin"]}
    return {"field": "billing", "initial": "unpaid", "transitions": [move], **changes}


def _move(start: str, end: str) -> dict:
    return {"name": f"{start}_to_{end}", "from": start, "to": end, "by": ["user"]}


BILLING = {
    "name": "billing",
    "type": "picklist",
    "options": [{"value": "unpaid", "label": "Unpaid"}, {"value": "paid", "label": "Paid", "closed": True}],
}


# ---------------------------------------------------------------------------
# What loads
# ---------------------------------------------------------------------------


def test_the_example_loads_the_same_from_files_and_documents(tmp_path):
    from metaforge.metadata.lifecycles import StateLifecycle, Transition

    (tmp_path / "entities").mkdir()
    path = tmp_path / "entities" / "Campaign.yaml"
    path.write_text(CAMPAIGN_YAML)
    assert validate_yaml_file(path, "entity.schema.json") == []
    files = MetadataLoader(tmp_path)
    files.load_all()
    entity = files.get_entity("Campaign")
    assert entity == _load(_campaign())

    assert list(entity.lifecycles) == ["collection"]
    lifecycle = entity.lifecycles["collection"]
    assert isinstance(lifecycle, StateLifecycle)
    assert (lifecycle.name, lifecycle.field, lifecycle.initial) == ("collection", "status", "draft")
    assert lifecycle.actors == {
        "owner": "owner_id == context.userId",
        "delegate": "exists('CampaignDelegate', "
        "{'campaign_id': id, 'person_id': context.userId})",
    }
    names = [t.name for t in lifecycle.transitions]
    assert names == ["launch", "submit", "approve", "markDelivered", "cancel"]
    assert lifecycle.transitions[0] == Transition(
        name="launch",
        from_states=["draft"],
        to_state="collecting",
        by=["owner", "delegate"],
        kinds=["person", "system"],
        guard=None,
        message=None,
        validators=[ValidatorConfig(type="engram.launchChecklist")],
        effects=["activateGrants", "cutSlices", "sendInvitations"],
    )
    assert lifecycle.transitions[3].by == []
    assert lifecycle.transitions[3].kinds == ["system"]
    assert lifecycle.transitions[4].from_states == ["draft", "collecting"]


@pytest.mark.parametrize(
    "changes",
    [
        {"lifecycles": {}},
        {"lifecycles": GONE},
    ],
    ids=["empty", "left out"],
)
def test_no_lifecycles(tmp_path, changes):
    doc = _campaign(changes)
    entity = _load(doc)
    assert _schema_accepts(tmp_path, doc)
    assert entity.lifecycles == {}
    assert primary_status_field(entity) is None


RIGHT = {
    "roles in by": {f"{LAUNCH}.by": ["readonly", "user", "manager", "admin", "owner"]},
    "no actors": {
        f"{LC}.actors": GONE,
        **{f"{LC}.transitions.{i}.by": ["user"] for i in (0, 1, 2, 4)},
    },
    "a move to the same state": {f"{LC}.transitions.5": _move("draft", "draft")},
    "every kind": {f"{LAUNCH}.kinds": ["person", "agent", "system"]},
    "guard on a block field, record and original": {
        "includes": [{"block": "Owned"}],
        f"{LAUNCH}.guard": "reviewerId != null && record.reviewerId != original.owner_id",
        f"{LAUNCH}.message": "Choose a reviewer",
    },
    "fields in brackets": {
        f"{LC}.actors.owner": "record['owner_id'] == context.userId",
        f"{LAUNCH}.guard": "original['status'] == 'draft'",
        f"{LAUNCH}.message": "m",
    },
    "a validator with every setting": {
        f"{LAUNCH}.validators": [
            {
                "type": "x",
                "params": {"a": [1]},
                "message": "m",
                "code": "C",
                "severity": "warning",
            }
        ]
    },
    "empty validators and effects": {f"{LAUNCH}.validators": [], f"{LAUNCH}.effects": []},
    "two lifecycles on two fields": {"fields.3": BILLING, "lifecycles.billing": _second()},
}


@pytest.mark.parametrize("changes", RIGHT.values(), ids=RIGHT)
def test_right_files_are_accepted_by_both(tmp_path, changes):
    doc = _campaign(changes)
    assert len(_load(doc).lifecycles) == len(doc["lifecycles"])
    assert _schema_accepts(tmp_path, doc)


def test_the_model_shares_nothing_with_the_documents():
    from metaforge.metadata.lifecycles import resolve_lifecycles

    doc = _campaign(
        {
            f"{LAUNCH}.from": ["draft"],
            f"{LAUNCH}.kinds": ["person"],
            f"{LAUNCH}.validators.0.params": {"roles": ["owner"]},
        }
    )
    before = copy.deepcopy(doc)
    fields = _load(doc).fields
    lifecycle = resolve_lifecycles(doc["lifecycles"], entity_name="Campaign", fields=fields)[
        "collection"
    ]
    launch = lifecycle.transitions[0]
    launch.validators[0].params["roles"].append("x")
    lists = (launch.from_states, launch.by, launch.kinds, launch.effects, launch.validators)
    for values in (*lists, lifecycle.transitions):
        values.append("x")
    lifecycle.actors["x"] = "x"
    assert doc == before


# ---------------------------------------------------------------------------
# What is refused
# ---------------------------------------------------------------------------

BOTH, LOADER = "schema and loader", "loader"
UNKNOWN_STATE = "is not an option of field 'status'; the options are draft, collecting"

# name: (changes to the example, who refuses it, part of the loader's message)
MISTAKES: dict[str, tuple[dict[str, Any], str, str]] = {
    # The field
    "field missing": ({f"{LC}.field": GONE}, BOTH, "'collection': field missing"),
    "field doesn't exist": ({f"{LC}.field": "state"}, LOADER, "field 'state' doesn't exist"),
    "text field": ({f"{LC}.field": "owner_id"}, LOADER, "must be a picklist (it is a text)"),
    "multi_picklist": ({"fields.2.type": "multi_picklist"}, LOADER, "must be a picklist"),
    "no options": ({"fields.2.options": GONE}, LOADER, "has no options"),
    "two lifecycles on one field": (
        {
            "lifecycles.second": _second(
                field="status",
                initial="draft",
                transitions=[{"name": "x", "from": "draft", "to": "draft", "by": ["user"]}],
            )
        },
        LOADER,
        "'second': field 'status' is already controlled by lifecycle 'collection'",
    ),
    # The states
    "initial missing": ({f"{LC}.initial": GONE}, BOTH, "initial missing"),
    "initial not an option": ({f"{LC}.initial": "new"}, LOADER, f"state 'new' {UNKNOWN_STATE}"),
    "from not an option": (
        {f"{LC}.transitions.4.from": ["draft", "new"]},
        LOADER,
        f"transition 'cancel': from state 'new' {UNKNOWN_STATE}",
    ),
    "to not an option": (
        {f"{LAUNCH}.to": "new"},
        LOADER,
        f"transition 'launch': to state 'new' {UNKNOWN_STATE}",
    ),
    "empty from": ({f"{LAUNCH}.from": []}, BOTH, "'from' must have at least one item"),
    "list of to": ({f"{LAUNCH}.to": ["draft"]}, BOTH, "'to' must be non-empty text"),
    # Who
    "by missing": ({f"{LAUNCH}.by": GONE}, BOTH, "transition 'launch': 'by' is missing"),
    "by missing for agents": (
        {f"{DELIVERED}.kinds": ["agent", "system"]},
        BOTH,
        "'by' is missing",
    ),
    "by empty": ({f"{LAUNCH}.by": []}, BOTH, "'by' must have at least one item"),
    "by on a system-only move": ({f"{DELIVERED}.by": ["owner"]}, BOTH, "'by' isn't allowed"),
    "empty by on a system-only move": ({f"{DELIVERED}.by": []}, BOTH, "'by' isn't allowed"),
    "by names nobody": (
        {f"{LAUNCH}.by": ["boss"]},
        LOADER,
        "'by' names 'boss', which is neither a declared actor (owner, delegate) "
        "nor a role (readonly, user, manager, admin)",
    ),
    "unknown kind": ({f"{LAUNCH}.kinds": ["robot"]}, BOTH, "kind 'robot' is not one of person"),
    "no kinds": ({f"{DELIVERED}.kinds": []}, BOTH, "'kinds' must have at least one item"),
    **{
        f"actor named {role}": (
            {f"{LC}.actors.{role}": "true"},
            BOTH,
            f"actor '{role}': an actor can't have the name of a base role",
        )
        for role in ("readonly", "user", "manager", "admin")
    },
    # Names and keys
    "same name in one lifecycle": (
        {f"{LC}.transitions.1.name": "launch"},
        LOADER,
        "transition 'launch': the name is already used in lifecycle 'collection'",
    ),
    "same name in two lifecycles": (
        {
            "fields.3": BILLING,
            "lifecycles.billing": _second(
                transitions=[{"name": "launch", "from": "unpaid", "to": "paid", "by": ["user"]}]
            ),
        },
        LOADER,
        "'billing' transition 'launch': the name is already used in lifecycle 'collection'",
    ),
    "bad lifecycle name": ({"lifecycles.a-b": _second()}, BOTH, "lifecycle name 'a-b'"),
    "bad actor name": ({f"{LC}.actors.a-b": "true"}, BOTH, "actor name 'a-b'"),
    "bad transition name": ({f"{LAUNCH}.name": "a b"}, BOTH, "name 'a b' must start with"),
    "name missing": ({f"{LAUNCH}.name": GONE}, BOTH, "transition 1: name missing"),
    "no transitions": ({f"{LC}.transitions": []}, BOTH, "'transitions' must have at least one"),
    "unknown lifecycle key": ({f"{LC}.states": []}, BOTH, "unknown setting(s) states; allowed: "),
    "unknown transition key": ({f"{LAUNCH}.when": "true"}, BOTH, "unknown setting(s) when"),
    "validator with on": (
        {f"{LAUNCH}.validators.0.on": ["create"]},
        BOTH,
        "transition 'launch' validator 1: unknown setting(s) on",
    ),
    "validator without a type": ({f"{LAUNCH}.validators": [{}]}, BOTH, "type missing"),
    "validator severity": ({f"{LAUNCH}.validators.0.severity": "bad"}, BOTH, "severity 'bad'"),
    # Expressions
    "actor doesn't parse": (
        {f"{LC}.actors.owner": "owner_id =="},
        LOADER,
        "'collection' actor 'owner': can't parse \"owner_id ==\"",
    ),
    "actor with a stray character": ({f"{LC}.actors.owner": "id # 1"}, LOADER, "can't parse"),
    "actor reads an unknown field": (
        {f"{LC}.actors.owner": "ownerId == context.userId"},
        LOADER,
        "actor 'owner': reads ownerId, which the entity doesn't have; its fields are id, owner_id",
    ),
    "guard doesn't parse": (
        {f"{LAUNCH}.guard": "(", f"{LAUNCH}.message": "m"},
        LOADER,
        "transition 'launch' guard: can't parse",
    ),
    "guard reads unknown fields": (
        {
            f"{LAUNCH}.guard": "record.a == 1 && original.b == 2 && count('X', {'k': c}) == 0",
            f"{LAUNCH}.message": "m",
        },
        LOADER,
        "transition 'launch' guard: reads a, b, c, which",
    ),
    "actor reads an unknown field in brackets": (
        {f"{LC}.actors.owner": "record['assignee_id'] == context.userId"},
        LOADER,
        "actor 'owner': reads assignee_id, which",
    ),
    "guard reads an unknown field in brackets": (
        {f"{LAUNCH}.guard": "original['priority'] == 'high'", f"{LAUNCH}.message": "m"},
        LOADER,
        "transition 'launch' guard: reads priority, which",
    ),
    "guard without message": ({f"{LAUNCH}.guard": "true"}, BOTH, "'guard' needs a 'message'"),
    "message without guard": ({f"{LAUNCH}.message": "m"}, BOTH, "'message' needs a 'guard'"),
}


@pytest.mark.parametrize(("changes", "refused_by", "message"), MISTAKES.values(), ids=MISTAKES)
def test_mistakes(tmp_path, changes, refused_by, message):
    doc = _campaign(changes)
    with pytest.raises(ValueError) as error:
        _load(doc)
    assert str(error.value).startswith("entity 'Campaign'")
    assert message in str(error.value)
    assert _schema_accepts(tmp_path, doc) == (refused_by == LOADER)


OPTION, MOVE = "fields.2.options", f"{LC}.transitions"
PAUSED = {"value": "paused", "label": "Paused"}
HELD = {"value": "held", "label": "Held"}
CLOSED = {**PAUSED, "closed": True}

# name: (changes to the example, states without a way out, states without a way in)
STATES_WITHOUT_MOVES: dict[str, tuple[dict[str, Any], str, str]] = {
    "the example": ({}, "", ""),
    "no moves": ({f"{OPTION}.6": PAUSED}, "paused", "paused"),
    "two without moves": (
        {f"{OPTION}.6": PAUSED, f"{OPTION}.7": HELD},
        "paused, held",
        "paused, held",
    ),
    "only a way out": (
        {f"{OPTION}.6": PAUSED, f"{MOVE}.5": _move("paused", "draft")}, "", "paused"
    ),
    "only a way in": ({f"{OPTION}.6": PAUSED, f"{MOVE}.5": _move("draft", "paused")}, "paused", ""),
    "closed with a way in": (
        {f"{OPTION}.6": CLOSED, f"{MOVE}.5": _move("draft", "paused")}, "", ""
    ),
    "closed with a way in and out": (
        {
            f"{OPTION}.6": CLOSED,
            f"{MOVE}.5": _move("draft", "paused"),
            f"{MOVE}.6": _move("paused", "draft"),
        },
        "",
        "",
    ),
    "closed with no way in": ({f"{OPTION}.6": CLOSED}, "", "paused"),
    "only a move to itself": (
        {f"{OPTION}.6": PAUSED, f"{MOVE}.5": _move("paused", "paused")}, "paused", "paused"
    ),
    "two that lead only to each other": (
        {
            f"{OPTION}.6": PAUSED,
            f"{OPTION}.7": HELD,
            f"{MOVE}.5": _move("paused", "held"),
            f"{MOVE}.6": _move("held", "paused"),
        },
        "",
        "paused, held",
    ),
}


@pytest.mark.parametrize(
    ("changes", "no_way_out", "no_way_in"), STATES_WITHOUT_MOVES.values(), ids=STATES_WITHOUT_MOVES
)
def test_states_without_moves(tmp_path, caplog, changes, no_way_out, no_way_in):
    doc = _campaign(changes)
    where = "entity 'Campaign' lifecycle 'collection': "
    with caplog.at_level(logging.WARNING):
        if no_way_out:
            with pytest.raises(ValueError) as error:
                _load(doc)
            assert str(error.value).startswith(f"{where}no move leads out of {no_way_out}, so")
            assert "add a move to another state, or mark the option closed: true" in str(
                error.value
            )
        else:
            assert _load(doc).lifecycles
    warning = f"{where}no moves lead from the initial state 'draft' to {no_way_in}"
    assert [r.getMessage() for r in caplog.records] == ([warning] if no_way_in else [])
    assert _schema_accepts(tmp_path, doc)


def test_values_of_the_wrong_type_are_refused_by_both(tmp_path):
    """Put odd values in every place; the schema and the loader agree on each one."""
    everything = {
        f"{LAUNCH}.guard": "true",
        f"{LAUNCH}.message": "m",
        f"{LAUNCH}.kinds": ["person"],
        f"{LAUNCH}.validators.0": {
            "type": "x", "params": {}, "message": "m", "code": "C", "severity": "info"
        },
    }
    whole = _campaign(everything)
    places = ["lifecycles", LC, LAUNCH, f"{LAUNCH}.validators.0", f"{LC}.actors.owner"]
    places += [f"{LC}.{key}" for key in whole["lifecycles"]["collection"]]
    launch = whole["lifecycles"]["collection"]["transitions"][0]
    places += [f"{LAUNCH}.{key}" for key in launch]
    places += [f"{LAUNCH}.validators.0.{key}" for key in launch["validators"][0]]
    # Right in shape: no lifecycles, no validators or effects, no params
    fine = {("lifecycles", "{}"), (f"{LAUNCH}.validators", "[]"), (f"{LAUNCH}.effects", "[]")}
    fine.add((f"{LAUNCH}.validators.0.params", "{}"))
    # Right in shape, but 'by' then names actors nobody declared
    loader_only = {(f"{LC}.actors", "{}")}

    for place in places:
        for value in (None, 5, True, "", [], {}, [None], [5], [""], [[]], [{}]):
            case = (place, repr(value))
            doc = _campaign({**everything, place: value})
            try:
                _load(doc)
                loads = True
            except ValueError:
                loads = False
            assert loads == (case in fine), case
            assert _schema_accepts(tmp_path, doc) == (case in fine | loader_only), case


def test_base_roles_are_the_ones_in_the_role_hierarchy():
    from metaforge.auth.permissions import ROLE_HIERARCHY
    from metaforge.metadata.lifecycles import BASE_ROLES

    defs = json.loads((SCHEMAS_DIR / "_defs.schema.json").read_text())["$defs"]
    assert list(BASE_ROLES) == list(ROLE_HIERARCHY) == defs["roleLevel"]["enum"]


# ---------------------------------------------------------------------------
# The controlled field is a status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, StatusConfig(list_filter=True)),
        ({"fields.2.status": False}, StatusConfig(list_filter=True)),
        ({"fields.2.status": {"listFilter": False}}, StatusConfig(list_filter=False)),
    ],
    ids=["not said", "status false", "listFilter false"],
)
def test_the_controlled_field_is_a_status(changes, expected):
    entity = _load(_campaign(changes))
    assert entity.lifecycles
    status = primary_status_field(entity)
    assert (status.name, status.status) == ("status", expected)
    assert serialize_status(status) == {"listFilter": expected.list_filter}
    ranked = resolve_sort(entity, [{"field": "status", "by": "actionOrder"}])[0]["rank"]
    assert ranked[-2:] == ["delivered", "cancelled"]


def _check_served(data: dict) -> None:
    """The metadata answer gains the status and nothing else."""
    assert data["statusField"] == "status"
    assert {f["name"]: f["status"] for f in data["fields"]} == {
        "id": None,
        "owner_id": None,
        "status": {"listFilter": True},
    }
    assert "lifecycles" not in data


@pytest.fixture
def server_env(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
    monkeypatch.chdir(Path(__file__).parent.parent)


def test_the_api_serves_the_status(server_env, monkeypatch):
    from fastapi.testclient import TestClient

    from metaforge.api.app import app

    with TestClient(app) as client:
        loader = sys.modules["metaforge.api.app"].metadata_loader
        monkeypatch.setitem(loader.entities, "Campaign", _load(_campaign()))
        _check_served(client.get("/api/metadata/Campaign").json())


def test_the_mcp_tools_serve_the_status(server_env, monkeypatch):
    import metaforge.mcp.server as server_module

    monkeypatch.setattr(server_module, "_services", None)
    services = server_module._get_services()
    try:
        monkeypatch.setitem(services.metadata_loader.entities, "Campaign", _load(_campaign()))
        _check_served(server_module.get_entity_metadata.fn("Campaign"))
    finally:
        services.db.close()


# ---------------------------------------------------------------------------
# The light core
# ---------------------------------------------------------------------------


def test_lifecycles_load_in_the_light_core():
    """Without the server's packages or jsonschema, and without the persistence layer."""
    result = _run_blocked(
        f"""
        import yaml
        from metaforge.metadata.loader import MetadataLoader

        assert "metaforge.validation" not in sys.modules
        loader = MetadataLoader.from_documents([yaml.safe_load({CAMPAIGN_YAML!r})])
        assert len(loader.get_entity("Campaign").lifecycles["collection"].transitions) == 5
        assert "metaforge.persistence" not in sys.modules
        print("ok")
        """,
        [*SERVER_ONLY, "jsonschema"],
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
