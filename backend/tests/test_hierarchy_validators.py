"""Record rules for a type that can sit under another of its kind.

A self link with ``onDelete: cascade`` is a hierarchy: a Task can sit under
another Task, and deleting one deletes the ones under it. Two rules keep the
tree sound, and MetaForge adds them on its own, like ``referenceExists``:

- ``sameOwnerParent``: the parent has the same owner (any other cascade link).
- ``noHierarchyLoop``: a record never sits under itself, however far down.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from metaforge.metadata.loader import MetadataLoader
from metaforge.validation import validate_record
from metaforge.validation.integration import get_relation_validators
from metaforge.validation.registry import ValidatorRegistry
from metaforge.validation.types import Operation, ValidationContext, ValidatorDefinition
from metaforge.validation.validators.canned import (
    NoHierarchyLoopValidator,
    SameOwnerParentValidator,
    register_canned_validators,
)

PROJECT = """\
entity: Project
abbreviation: PRJ
fields:
  - name: id
    type: id
    primaryKey: true
  - name: name
    type: name
"""

TASK = """\
entity: Task
displayName: Task
pluralName: Tasks
abbreviation: TSK
fields:
  - name: id
    type: id
    primaryKey: true
  - name: name
    type: name
  - name: projectId
    type: relation
    displayName: Project
    relation: {entity: Project, onDelete: cascade}
  - name: parentTaskId
    type: relation
    displayName: Part of
    relation: {entity: Task, onDelete: cascade}
  - name: blockedById
    type: relation
    displayName: Blocked by
    relation: {entity: Task}
"""

# A type with a hierarchy and no owner: only the loop rule applies.
FOLDER = """\
entity: Folder
abbreviation: FLD
fields:
  - name: code
    type: string
    primaryKey: true
  - name: name
    type: name
  - name: parentFolderCode
    type: relation
    relation: {entity: Folder, onDelete: cascade}
"""


@pytest.fixture
def loader(tmp_path: Path) -> MetadataLoader:
    (tmp_path / "entities").mkdir()
    for name, text in {"Project": PROJECT, "Task": TASK, "Folder": FOLDER}.items():
        (tmp_path / "entities" / f"{name}.yaml").write_text(text)
    loader = MetadataLoader(tmp_path)
    loader.load_all()
    return loader


@pytest.fixture
def task(loader: MetadataLoader):
    return loader.get_entity("Task")


@pytest.fixture
def folder(loader: MetadataLoader):
    return loader.get_entity("Folder")


class _Store:
    """In-memory query callback using the validation filter format."""

    def __init__(self, rows: dict[str, list[dict]]):
        self.rows = rows
        self.calls = 0

    def __call__(self, entity: str, filter: dict, tenant_id: str | None) -> list[dict]:
        self.calls += 1
        return [
            row
            for row in self.rows.get(entity, [])
            if all(row.get(c["field"]) == c["value"] for c in filter.get("and", []))
        ]


class _AsyncStore:
    """The same store behind the async QueryService protocol."""

    def __init__(self, rows: dict[str, list[dict]]):
        self.sync = _Store(rows)

    async def query(self, entity, filter, tenant_id=None):
        return self.sync(entity, filter, tenant_id)

    async def exists(self, entity, filter, tenant_id=None):
        return bool(self.sync(entity, filter, tenant_id))

    async def count(self, entity, filter, tenant_id=None):
        return len(self.sync(entity, filter, tenant_id))


def _codes(errors) -> set[str]:
    return {e.code for e in errors}


# A tree in project P1: T1 > T2 > T3, plus T9 in project P2.
TASKS = [
    {"id": "T1", "projectId": "P1", "parentTaskId": None},
    {"id": "T2", "projectId": "P1", "parentTaskId": "T1"},
    {"id": "T3", "projectId": "P1", "parentTaskId": "T2"},
    {"id": "T9", "projectId": "P2", "parentTaskId": None},
]


def _store() -> _Store:
    return _Store({"Task": [dict(r) for r in TASKS], "Project": [{"id": "P1"}, {"id": "P2"}]})


class TestGeneratedRules:
    def test_hierarchy_gets_both_rules(self, task) -> None:
        defs = {(d.type, d.params["field"]): d for d in get_relation_validators(task)}

        owner = defs[("sameOwnerParent", "parentTaskId")]
        assert owner.params == {
            "field": "parentTaskId",
            "entity": "Task",
            "ownerFields": ["projectId"],
            "pkField": "id",
        }
        assert owner.code == "PARENT_OWNER_MISMATCH"
        assert owner.message == "A Task can only sit under a Task with the same Project"
        assert owner.on == [Operation.CREATE, Operation.UPDATE]

        loop = defs[("noHierarchyLoop", "parentTaskId")]
        assert loop.code == "HIERARCHY_LOOP"
        assert loop.message == "A Task can't sit under itself or one of the Tasks under it"

    def test_plain_self_link_and_owner_get_reference_check_only(self, task) -> None:
        types = {(d.type, d.params["field"]) for d in get_relation_validators(task)}
        assert ("referenceExists", "blockedById") in types
        assert ("referenceExists", "projectId") in types
        assert not {
            t for t in types if t[1] in ("blockedById", "projectId") and t[0] != "referenceExists"
        }

    def test_no_owner_means_loop_rule_only(self, folder) -> None:
        defs = [d for d in get_relation_validators(folder) if d.type != "referenceExists"]
        assert [(d.type, d.params["pkField"]) for d in defs] == [("noHierarchyLoop", "code")]


class TestValidateRecord:
    def test_parent_in_same_project_is_fine(self, task) -> None:
        out = validate_record(
            task, {"id": "T4", "name": "x", "projectId": "P1", "parentTaskId": "T3"}, query=_store()
        )
        assert out.valid, out.errors

    def test_parent_in_another_project_is_refused(self, task) -> None:
        out = validate_record(
            task, {"id": "T4", "name": "x", "projectId": "P1", "parentTaskId": "T9"}, query=_store()
        )
        assert _codes(out.errors) == {"PARENT_OWNER_MISMATCH"}
        assert out.errors[0].field == "parentTaskId"

    def test_no_parent_is_fine(self, task) -> None:
        out = validate_record(task, {"id": "T4", "name": "x", "projectId": "P1"}, query=_store())
        assert out.valid, out.errors

    def test_missing_parent_reports_reference_only(self, task) -> None:
        out = validate_record(
            task,
            {"id": "T4", "name": "x", "projectId": "P1", "parentTaskId": "NOPE"},
            query=_store(),
        )
        assert _codes(out.errors) == {"REFERENCE_NOT_FOUND"}

    def test_sitting_under_itself_is_refused(self, task) -> None:
        original = dict(TASKS[0], name="x")
        out = validate_record(
            task, {**original, "parentTaskId": "T1"}, "update", _store(), original=original
        )
        assert _codes(out.errors) == {"HIERARCHY_LOOP"}

    def test_moving_under_a_descendant_is_refused(self, task) -> None:
        original = dict(TASKS[0], name="x")
        out = validate_record(
            task, {**original, "parentTaskId": "T3"}, "update", _store(), original=original
        )
        assert _codes(out.errors) == {"HIERARCHY_LOOP"}
        assert out.errors[0].message == (
            "A Task can't sit under itself or one of the Tasks under it"
        )

    def test_moving_to_another_branch_is_fine(self, task) -> None:
        store = _store()
        store.rows["Task"].append({"id": "T5", "projectId": "P1", "parentTaskId": "T1"})
        original = dict(TASKS[2], name="x")  # T3, under T2
        out = validate_record(
            task, {**original, "parentTaskId": "T5"}, "update", store, original=original
        )
        assert out.valid, out.errors

    def test_new_record_can_sit_anywhere_in_its_project(self, task) -> None:
        out = validate_record(
            task, {"name": "x", "projectId": "P1", "parentTaskId": "T3"}, query=_store()
        )
        assert out.valid, out.errors

    def test_type_without_owner_checks_loops_by_its_own_key(self, folder) -> None:
        store = _Store(
            {
                "Folder": [
                    {"code": "A", "parentFolderCode": None},
                    {"code": "B", "parentFolderCode": "A"},
                ]
            }
        )
        original = {"code": "A", "name": "a", "parentFolderCode": None}
        out = validate_record(
            folder, {**original, "parentFolderCode": "B"}, "update", store, original=original
        )
        # referenceExists still looks targets up by "id", so it also fires here.
        assert "HIERARCHY_LOOP" in _codes(out.errors)
        assert "PARENT_OWNER_MISMATCH" not in _codes(out.errors)

    def test_checks_skip_without_query(self, task) -> None:
        out = validate_record(
            task, {"id": "T4", "name": "x", "projectId": "P1", "parentTaskId": "T9"}
        )
        assert out.valid
        skipped = {(s.type, s.field) for s in out.skipped}
        assert ("sameOwnerParent", "parentTaskId") in skipped
        assert ("noHierarchyLoop", "parentTaskId") in skipped


class TestLoopValidator:
    @pytest.fixture(autouse=True)
    def _registry(self):
        ValidatorRegistry.clear()
        register_canned_validators()
        yield
        ValidatorRegistry.clear()

    def _validator(self, **params) -> NoHierarchyLoopValidator:
        definition = ValidatorDefinition(
            type="noHierarchyLoop",
            params={"field": "parentTaskId", "entity": "Task", **params},
        )
        validator = ValidatorRegistry.create(definition)
        assert isinstance(validator, NoHierarchyLoopValidator)
        return validator

    async def test_existing_loop_above_does_not_hang(self) -> None:
        # Bad data already holds a loop (A > B > A); saving C under A must end.
        store = _AsyncStore(
            {
                "Task": [
                    {"id": "A", "parentTaskId": "B"},
                    {"id": "B", "parentTaskId": "A"},
                ]
            }
        )
        ctx = ValidationContext(
            entity_name="Task",
            record={"id": "C", "parentTaskId": "A"},
            operation=Operation.UPDATE,
            original_record={"id": "C", "parentTaskId": None},
        )
        assert await self._validator().validate(ctx, store) == []

    async def test_unchanged_parent_is_not_walked(self) -> None:
        store = _AsyncStore({"Task": [dict(r) for r in TASKS]})
        ctx = ValidationContext(
            entity_name="Task",
            record={"id": "T3", "parentTaskId": "T2", "name": "renamed"},
            operation=Operation.UPDATE,
            original_record={"id": "T3", "parentTaskId": "T2"},
        )
        assert await self._validator().validate(ctx, store) == []
        assert store.sync.calls == 0

    async def test_max_depth_stops_the_walk(self) -> None:
        chain = [{"id": f"N{i}", "parentTaskId": f"N{i + 1}"} for i in range(10)]
        store = _AsyncStore({"Task": chain})
        ctx = ValidationContext(
            entity_name="Task",
            record={"id": "X", "parentTaskId": "N0"},
            operation=Operation.UPDATE,
            original_record={"id": "X", "parentTaskId": None},
        )
        assert await self._validator(maxDepth=3).validate(ctx, store) == []
        assert store.sync.calls == 3

    async def test_same_owner_registered(self) -> None:
        validator = ValidatorRegistry.create(
            ValidatorDefinition(
                type="sameOwnerParent",
                params={"field": "parentTaskId", "entity": "Task", "ownerFields": ["projectId"]},
            )
        )
        assert isinstance(validator, SameOwnerParentValidator)
        assert validator.code == "PARENT_OWNER_MISMATCH" and validator.pk_field == "id"
