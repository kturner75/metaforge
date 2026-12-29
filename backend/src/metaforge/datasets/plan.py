"""What a run settles before it reads a record (MF-052, MF-053).

Both ways of running a dataset, in memory and as a database query, start from
:func:`plan_run`. The definition is checked against the model, the caller's
access against the definition and the parameters against their fields here and
nowhere else, so the two can't disagree about any of them.
"""

from __future__ import annotations

from collections.abc import Mapping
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
    LeftOut,
    ReadAccess,
)
from metaforge.datasets.values import is_empty, operand_shape, read_operand
from metaforge.metadata.loader import EntityModel, FieldDefinition


@dataclass
class PlannedSelection:
    """One entity's part of a run: the readable fields, and the filter ready to compare.

    ``link`` is the child's relation field to the dataset's entity, for an include.
    """

    entity: EntityModel
    fields: list[BoundField]
    filter: BoundGroup | None
    link: FieldDefinition | None
    operands: dict[int, Any]  # what each condition compares with, by id() of the condition

    def conditions(self) -> list[BoundCondition]:
        return list(iter_conditions(self.filter))


@dataclass
class RunPlan:
    """A run that is allowed and complete. ``includes`` holds only readable child types."""

    dataset: DatasetDefinition
    access: ReadAccess
    parameters: dict[str, Any]
    root: PlannedSelection
    includes: list[PlannedSelection]
    left_out: list[LeftOut]


def plan_run(
    dataset: DatasetDefinition,
    *,
    model: Model,
    access: ReadAccess,
    parameters: Mapping[str, Any] | None,
) -> RunPlan:
    """Check a run and settle what it reads and returns.

    Raises DatasetDefinitionError, DatasetAccessError or DatasetParameterError.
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
    root = _plan_selection(bound.root, values, access, left_out)
    children = [_plan_selection(include, values, access, left_out) for include in includes]
    for include in bound.includes:
        if not access.can_read(include.entity.name):
            left_out[LeftOut(include.entity.name)] = None
    return RunPlan(dataset, access, values, root, children, list(left_out))


def _plan_selection(
    bound: BoundSelection,
    parameters: dict[str, Any],
    access: ReadAccess,
    left_out: dict[LeftOut, None],
) -> PlannedSelection:
    fields = []
    for item in bound.fields:
        unreadable = _unreadable(item, access)
        left_out.update(dict.fromkeys(unreadable))
        if not unreadable:
            fields.append(item)
    entity = bound.entity
    if not access.can_read(entity.name, entity.primary_key):
        left_out[LeftOut(entity.name, entity.primary_key)] = None
    return PlannedSelection(
        entity=entity,
        fields=fields,
        filter=bound.filter,
        link=bound.link,
        operands={id(c): _operand(c, parameters) for c in iter_conditions(bound.filter)},
    )


def _operand(condition: BoundCondition, parameters: dict[str, Any]) -> Any:
    shape = operand_shape(condition.operator)
    if shape == "none":
        return None
    value = fill_parameters(condition.value, parameters)
    return read_operand(condition.field.field, shape, value)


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
