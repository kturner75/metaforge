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

from metaforge.datasets.check import (
    BoundCondition,
    BoundDataset,
    BoundField,
    BoundGroup,
    BoundSelection,
    Model,
    check_dataset,
    fill_parameters,
    iter_conditions,
)
from metaforge.datasets.types import (
    DatasetAccessError,
    DatasetDefinition,
    DatasetParameterError,
    DatasetRecordError,
    DatasetResult,
    DatasetRow,
    LeftOut,
    ReadAccess,
)
from metaforge.datasets.values import (
    is_empty,
    matches,
    operand_shape,
    read_key,
    read_operand,
    read_stored,
)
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
    if not isinstance(dataset, DatasetDefinition):
        raise TypeError("run_dataset needs a DatasetDefinition; is the dataset's name right?")
    bound = check_dataset(dataset, model)
    if not isinstance(access, ReadAccess):
        raise DatasetAccessError(
            f"dataset '{dataset.name}': state the caller's access with a ReadAccess",
            dataset=dataset.name,
        )
    includes = _check_access(dataset, bound, access)
    values = _parameter_values(dataset, bound, parameters)
    left_out: dict[LeftOut, None] = {}  # a set that keeps its order

    run = _Run(dataset.name, records, values, access, left_out)
    root = run.prepare(bound.root)
    children = [run.prepare(include) for include in includes]
    for include in bound.includes:
        if not access.can_read(include.entity.name):
            left_out[LeftOut(include.entity.name)] = None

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
        parameters=copy.deepcopy(values),
        rows=rows,
        left_out=list(left_out),
    )


# ---------------------------------------------------------------------------
# Before any record is read
# ---------------------------------------------------------------------------


def _unreadable(field: BoundField, access: ReadAccess) -> list[LeftOut]:
    """The parts of a field or path the caller may not read."""
    parts = [(field.parent or field.entity, field.field)]
    if field.link:
        parts.insert(0, (field.entity, field.link))
    return [
        LeftOut(entity.name, part.name)
        for entity, part in parts
        if not access.can_read(entity.name, part.name)
    ]


def _check_access(
    dataset: DatasetDefinition, bound: BoundDataset, access: ReadAccess
) -> list[BoundSelection]:
    """Refuse what would show more than the caller may read; return the readable includes."""

    def refuse(message: str, field: str | None = None) -> DatasetAccessError:
        return DatasetAccessError(
            f"dataset '{dataset.name}': {message}", dataset=dataset.name, field=field
        )

    if not access.can_read(bound.root.entity.name):
        raise refuse(f"the caller may not read {bound.root.entity.name}")
    includes = [i for i in bound.includes if access.can_read(i.entity.name)]
    for selection in (bound.root, *includes):
        name = selection.entity.name
        if selection.link and not access.can_read(name, selection.link.name):
            raise refuse(
                f"{name} is included through field '{selection.link.name}', "
                "which the caller may not read",
                selection.link.name,
            )
        for condition in iter_conditions(selection.filter):
            if _unreadable(condition.field, access):
                raise refuse(
                    f"the filter uses field '{condition.field.path}' of {name}, "
                    "which the caller may not read",
                    condition.field.path,
                )
    return includes


def _parameter_values(
    dataset: DatasetDefinition, bound: BoundDataset, given: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The value of each parameter, checked against every field it is compared with."""
    given = {} if given is None else given

    def refuse(message: str, field: str | None = None) -> DatasetParameterError:
        return DatasetParameterError(
            f"dataset '{dataset.name}': {message}", dataset=dataset.name, field=field
        )

    declared = {parameter.name for parameter in dataset.parameters}
    for name in given:
        if name not in declared:
            raise refuse(f"has no parameter '{name}'")
    values: dict[str, Any] = {}
    for parameter in dataset.parameters:
        value = given.get(parameter.name)
        if is_empty(value):
            value = parameter.default
        uses = bound.parameter_uses[parameter.name]
        if is_empty(value):
            path = uses[0].field.path
            raise refuse(
                f"parameter '{parameter.name}' needs a value (compared with field '{path}')", path
            )
        for use in uses:
            try:
                read_operand(use.field.field, use.shape, value)
            except ValueError as exc:
                path = use.field.path
                raise refuse(
                    f"parameter '{parameter.name}' doesn't fit: field '{path}' {exc}", path
                ) from exc
        values[parameter.name] = list(value) if isinstance(value, tuple) else value
    return values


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
        parameters: dict[str, Any],
        access: ReadAccess,
        left_out: dict[LeftOut, None],
    ):
        self.name = name
        self.passed = records
        self.parameters = parameters
        self.access = access
        self.left_out = left_out
        self.records: dict[str, list[Record]] = {}
        self.parents: dict[str, dict[str, tuple[int, Record]]] = {}

    def error(self, message: str, field: str | None = None) -> DatasetRecordError:
        return DatasetRecordError(
            f"dataset '{self.name}': {message}", dataset=self.name, field=field
        )

    def prepare(self, bound: BoundSelection) -> _Selection:
        """Settle what one selection returns and index the records it needs."""
        fields = []
        for item in bound.fields:
            unreadable = _unreadable(item, self.access)
            self.left_out.update(dict.fromkeys(unreadable))
            if not unreadable:
                fields.append(item)
        entity = bound.entity
        if not self.access.can_read(entity.name, entity.primary_key):
            self.left_out[LeftOut(entity.name, entity.primary_key)] = None

        conditions = list(iter_conditions(bound.filter))
        for item in (*fields, *(condition.field for condition in conditions)):
            if item.parent:
                self.index_parents(item.parent)
        selection = _Selection(
            entity=entity,
            records=self.get_records(entity),
            fields=fields,
            filter=bound.filter,
            operands={id(c): self.operand(c) for c in conditions},
            by_parent={},
        )
        if bound.link:
            for position, record in enumerate(selection.records):
                key = self.key(entity, position, record, bound.link.name)
                if key is not None:
                    selection.by_parent.setdefault(key, []).append((position, record))
        return selection

    def operand(self, condition: BoundCondition) -> Any:
        shape = operand_shape(condition.operator)
        if shape == "none":
            return None
        value = fill_parameters(condition.value, self.parameters)
        return read_operand(condition.field.field, shape, value)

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
