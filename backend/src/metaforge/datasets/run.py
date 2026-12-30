"""Run a dataset over records in memory (MF-052).

Meant for a host with thousands of records at hand. The host passes only
records the caller may read, and states which fields the caller may read. The
run never changes what it is given.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from metaforge.datasets.check import BoundField, BoundGroup, Model
from metaforge.datasets.plan import PlannedSelection, plan_run
from metaforge.datasets.types import (
    DatasetDefinition,
    DatasetRecordError,
    DatasetResult,
    DatasetRow,
    ReadAccess,
)
from metaforge.datasets.values import is_empty, matches, read_key, read_stored
from metaforge.metadata.loader import EntityModel

Record = Mapping[str, Any]


def run_dataset(
    dataset: DatasetDefinition,
    records: Mapping[str, Iterable[Record]],
    *,
    model: Model,
    access: ReadAccess,
    parameters: Mapping[str, Any] | None = None,
) -> DatasetResult:
    """Select a dataset's records and return the fields the caller may read.

    Args:
        dataset: From ``DatasetLoader.get_dataset()``.
        records: Records by entity name, for the dataset's entity and every
            parent and included child it needs, even when the list is empty.
            **Pass only records the caller may read**: a run filters by the
            dataset and hides fields, but can't tell whose a record is.
        model: The entities, as a loaded ``MetadataLoader``. The dataset is
            checked against it again on every run.
        access: Which fields the caller may read. Never optional.
        parameters: Values for the dataset's parameters.

    Raises:
        DatasetDefinitionError: The dataset doesn't fit the model.
        DatasetAccessError: No access was given, or the dataset's own entity, a
            field it filters on or the link of an include can't be read.
        DatasetParameterError: A value is missing, unknown or not valid.
        DatasetRecordError: Records are missing, or a value that a condition or
            link reads isn't of its field's type.
    """
    plan = plan_run(dataset, model=model, access=access, parameters=parameters)
    run = _Run(dataset.name, records, access)
    root = run.prepare(plan.root)
    children = [run.prepare(include) for include in plan.includes]

    rows = []
    for position, record in enumerate(root.records):
        if not run.selects(root, position, record):
            continue
        row = run.build_row(root, position, record)
        key = run.key(root.entity, position, record, root.entity.primary_key) if children else None
        for child in children:
            row.children[child.entity.name] = [
                run.build_row(child, at, item)
                for at, item in (child.by_parent.get(key, ()) if key is not None else ())
                if run.selects(child, at, item)
            ]
        rows.append(row)
    return DatasetResult(
        dataset=dataset.name,
        version=dataset.version,
        parameters=copy.deepcopy(plan.parameters),
        rows=rows,
        left_out=plan.left_out,
    )


# ---------------------------------------------------------------------------
# Reading the records
# ---------------------------------------------------------------------------


@dataclass
class _Selection:
    """One entity's part of a run: what to read, and its records."""

    entity: EntityModel
    records: list[Record]
    fields: list[BoundField]
    filter: BoundGroup | None
    operands: dict[int, Any]  # by id() of the bound condition
    by_parent: dict[str, list[tuple[int, Record]]]


class _Run:
    def __init__(
        self,
        name: str,
        records: Mapping[str, Iterable[Record]],
        access: ReadAccess,
    ):
        self.name = name
        self.passed = records
        self.access = access
        self.records: dict[str, list[Record]] = {}
        self.parents: dict[str, dict[str, tuple[int, Record]]] = {}

    def error(self, message: str, field: str | None = None) -> DatasetRecordError:
        return DatasetRecordError(
            f"dataset '{self.name}': {message}", dataset=self.name, field=field
        )

    def prepare(self, planned: PlannedSelection) -> _Selection:
        """Index the records one selection needs."""
        for item in (*planned.fields, *(c.field for c in planned.conditions())):
            if item.parent:
                self.index_parents(item.parent)
        entity = planned.entity
        selection = _Selection(
            entity=entity,
            records=self.get_records(entity),
            fields=planned.fields,
            filter=planned.filter,
            operands=planned.operands,
            by_parent={},
        )
        if planned.link:
            for position, record in enumerate(selection.records):
                key = self.key(entity, position, record, planned.link.name)
                if key is not None:
                    selection.by_parent.setdefault(key, []).append((position, record))
        return selection

    def get_records(self, entity: EntityModel) -> list[Record]:
        if entity.name not in self.records:
            passed = self.passed.get(entity.name) if isinstance(self.passed, Mapping) else None
            if passed is None or isinstance(passed, (str, Mapping)):
                raise self.error(
                    f"needs a list of the {entity.name} records the caller may read, even if empty"
                )
            records = list(passed)
            if not all(isinstance(record, Mapping) for record in records):
                raise self.error(f"each {entity.name} record must be a map of field to value")
            self.records[entity.name] = records
        return self.records[entity.name]

    def index_parents(self, entity: EntityModel) -> None:
        if entity.name in self.parents:
            return
        index: dict[str, tuple[int, Record]] = {}
        for position, record in enumerate(self.get_records(entity)):
            key = self.key(entity, position, record, entity.primary_key)
            if key is None:
                continue
            if key in index:
                where = self.describe(entity, position, record)
                raise self.error(f"{where} has the same id as another record passed")
            index[key] = (position, record)
        self.parents[entity.name] = index

    def describe(self, entity: EntityModel, position: int, record: Record) -> str:
        """Name a record for an error, by id only if the caller may read it."""
        value = record.get(entity.primary_key)
        if self.access.can_read(entity.name, entity.primary_key) and not is_empty(value):
            return f"{entity.name} record '{value}'"
        return f"{entity.name} record number {position + 1} of those passed"

    def key(self, entity: EntityModel, position: int, record: Record, name: str) -> str | None:
        try:
            return read_key(record.get(name))
        except ValueError as exc:
            where = self.describe(entity, position, record)
            raise self.error(
                f"field '{name}' {exc}, but {where} holds something else", name
            ) from exc

    # -- one record ---------------------------------------------------------

    def find(
        self, field: BoundField, position: int, record: Record
    ) -> tuple[EntityModel, int, Record] | None:
        """The record that holds a field's value: this one, its parent, or none."""
        if field.link is None:
            return field.entity, position, record
        key = self.key(field.entity, position, record, field.link.name)
        parent = self.parents[field.parent.name].get(key) if key is not None else None
        return (field.parent, *parent) if parent else None

    def selects(self, selection: _Selection, position: int, record: Record) -> bool:
        if selection.filter is None:
            return True
        return self.evaluate(selection, selection.filter, position, record) is not False

    def evaluate(
        self, selection: _Selection, group: BoundGroup, position: int, record: Record
    ) -> bool | None:
        """A group's answer; None when it holds no condition, which its own group skips.

        Every condition is evaluated, even when an earlier one settles the
        answer: otherwise the order of the conditions would decide whether a
        value that can't be read stops the run.
        """
        answers = []
        for item in group.conditions:
            if isinstance(item, BoundGroup):
                answer = self.evaluate(selection, item, position, record)
                if answer is not None:
                    answers.append(answer)
                continue
            stored = self.read(item.field, position, record)
            answers.append(matches(item.operator, stored, selection.operands[id(item)]))
        if not answers:
            return None
        return any(answers) if group.operator == "or" else all(answers)

    def read(self, field: BoundField, position: int, record: Record) -> Any:
        holder = self.find(field, position, record)
        if holder is None:
            return None
        try:
            return read_stored(field.field, holder[2].get(field.field.name))
        except ValueError as exc:
            where = self.describe(*holder)
            raise self.error(
                f"field '{field.path}' {exc}, but {where} holds something else", field.path
            ) from exc

    def build_row(self, selection: _Selection, position: int, record: Record) -> DatasetRow:
        values = {}
        for field in selection.fields:
            holder = self.find(field, position, record)
            value = holder[2].get(field.field.name) if holder else None
            values[field.path] = copy.deepcopy(value)
        entity = selection.entity
        readable = self.access.can_read(entity.name, entity.primary_key)
        return DatasetRow(
            id=copy.deepcopy(record.get(entity.primary_key)) if readable else None, values=values
        )
