"""Check a dataset or saved filter against the model (MF-052).

The loader runs these checks when it has a model, and every run repeats them, so
a field that is gone from the model is an error and never a wider result. A
check returns the definition bound to the model's entities and fields, which is
what a run works from. Only the dataset's name is taken on trust.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from metaforge.core.filters import CONDITION_OPERATORS, GROUP_OPERATORS, MAX_FILTER_DEPTH
from metaforge.datasets.types import (
    ALL_FIELDS,
    Condition,
    DatasetDefinition,
    DatasetDefinitionError,
    FilterDefinition,
    Group,
    Parameter,
    ParameterRef,
)
from metaforge.datasets.values import allowed_operators, is_empty, operand_shape, read_operand
from metaforge.metadata.loader import EntityModel, FieldDefinition


class Model(Protocol):
    """Where the entities come from: a loaded ``MetadataLoader``."""

    def get_entity(self, name: str) -> EntityModel | None: ...


# ---------------------------------------------------------------------------
# A definition bound to the model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BoundField:
    """A field as the definition writes it, and where its value is.

    For a path (``clientId.pbm``), ``link`` is the relation field on ``entity``
    and ``field`` belongs to ``parent``. Otherwise both are None.
    """

    path: str
    entity: EntityModel
    field: FieldDefinition
    link: FieldDefinition | None = None
    parent: EntityModel | None = None


@dataclass(frozen=True)
class BoundCondition:
    field: BoundField
    operator: str
    value: Any  # as written: literals and ParameterRefs


@dataclass(frozen=True)
class BoundGroup:
    operator: str
    conditions: tuple[BoundCondition | BoundGroup, ...]


@dataclass(frozen=True)
class ParameterUse:
    """A place a parameter's value is compared: the field, and one value or a list."""

    field: BoundField
    shape: str


@dataclass(frozen=True)
class BoundSelection:
    """An entity's records to select and fields to return; ``link`` is an include's via."""

    entity: EntityModel
    fields: tuple[BoundField, ...]
    filter: BoundGroup | None
    link: FieldDefinition | None = None


@dataclass
class BoundDataset:
    root: BoundSelection
    includes: list[BoundSelection] = field(default_factory=list)
    parameter_uses: dict[str, list[ParameterUse]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Checks that need no model
# ---------------------------------------------------------------------------


def check_dataset_structure(dataset: DatasetDefinition, *, source: str = "") -> None:
    """What can be wrong with a dataset whatever the model says.

    ``source`` says where the definition is from, for the error.
    """
    checker = _Checker.for_dataset(dataset, source=source)
    groups = [dataset.filter, *(include.filter for include in dataset.include)]
    checker.check_parameters(dataset.parameters, [g for g in groups if g is not None])
    for selection in (dataset, *dataset.include):
        if selection.fields != ALL_FIELDS:
            for name in selection.fields:
                checker.split_path(name)
    seen: set[str] = set()
    for include in dataset.include:
        if include.entity in seen:
            raise checker.error(f"includes '{include.entity}' more than once")
        seen.add(include.entity)


def check_filter_structure(definition: FilterDefinition, *, source: str = "") -> None:
    """What can be wrong with a saved filter whatever the model says."""
    checker = _Checker(f"filter '{definition.name}'{source}")
    checker.check_parameters(definition.parameters, [definition.filter])


# ---------------------------------------------------------------------------
# Checks against the model
# ---------------------------------------------------------------------------


def check_dataset(dataset: DatasetDefinition, model: Model) -> BoundDataset:
    """Check a dataset against the model; raise DatasetDefinitionError if it doesn't fit."""
    check_dataset_structure(dataset)
    checker = _Checker.for_dataset(dataset, model)
    entity = checker.get_entity(dataset.entity)
    bound = BoundDataset(
        root=BoundSelection(
            entity,
            checker.bind_fields(entity, dataset.fields),
            checker.bind_group(entity, dataset.filter),
        )
    )
    for include in dataset.include:
        child = checker.get_entity(include.entity)
        bound.includes.append(
            BoundSelection(
                child,
                checker.bind_fields(child, include.fields),
                checker.bind_group(child, include.filter),
                checker.find_link(child, entity, include.via),
            )
        )
    checker.check_parameter_types(dataset.parameters)
    bound.parameter_uses = checker.uses
    return bound


def check_filter(definition: FilterDefinition, model: Model) -> None:
    """Check a saved filter against the model."""
    check_filter_structure(definition)
    checker = _Checker(f"filter '{definition.name}'", model=model)
    checker.bind_group(checker.get_entity(definition.entity), definition.filter)
    checker.check_parameter_types(definition.parameters)


def iter_conditions(group: Any) -> Iterator[Any]:
    """Every condition of a group and the groups in it."""
    for item in group.conditions if group is not None else ():
        if isinstance(item, (Group, BoundGroup)):
            yield from iter_conditions(item)
        else:
            yield item


def fill_parameters(value: Any, values: Mapping[str, Any]) -> Any:
    """A condition's value with each ParameterRef replaced."""
    if isinstance(value, ParameterRef):
        return values[value.name]
    if isinstance(value, tuple):
        return [fill_parameters(item, values) for item in value]
    return value


def _parameter_shapes(condition: Condition) -> Iterator[tuple[str, str]]:
    """Each parameter in a condition's value, and what its own value must be."""
    if isinstance(condition.value, ParameterRef):
        yield condition.value.name, operand_shape(condition.operator)
    elif isinstance(condition.value, tuple):
        for item in condition.value:
            if isinstance(item, ParameterRef):
                yield item.name, "single"


class _Checker:
    """Checks one definition; every error starts with what is being checked."""

    def __init__(self, label: str, *, dataset: str | None = None, model: Model | None = None):
        self.label = label
        self.dataset = dataset
        self.model = model
        self.uses: dict[str, list[ParameterUse]] = {}

    @classmethod
    def for_dataset(
        cls, dataset: DatasetDefinition, model: Model | None = None, *, source: str = ""
    ) -> _Checker:
        return cls(f"dataset '{dataset.name}'{source}", dataset=dataset.name, model=model)

    def error(self, message: str, field: str | None = None) -> DatasetDefinitionError:
        return DatasetDefinitionError(f"{self.label}: {message}", dataset=self.dataset, field=field)

    # -- structure ----------------------------------------------------------

    def split_path(self, name: str) -> tuple[str | None, str]:
        """(relation field or None, field) of a field name or path."""
        parts = name.split(".") if isinstance(name, str) else []
        if not parts or not all(parts):
            raise self.error(f"'{name}' isn't a field name", name)
        if len(parts) > 2:
            raise self.error(
                f"field '{name}' goes more than one step up; "
                "a path is <relation field>.<field of the parent>",
                name,
            )
        return (parts[0], parts[1]) if len(parts) == 2 else (None, parts[0])

    def check_group(self, group: Group, depth: int = 1) -> None:
        if depth > MAX_FILTER_DEPTH:
            raise self.error(f"filter groups are nested more than {MAX_FILTER_DEPTH} deep")
        if group.operator not in GROUP_OPERATORS:
            raise self.error(f"unknown filter group operator '{group.operator}'")
        for item in group.conditions:
            if isinstance(item, Group):
                self.check_group(item, depth + 1)
            else:
                self.split_path(item.field)
                if item.operator not in CONDITION_OPERATORS:
                    raise self.error(
                        f"field '{item.field}' has an unknown operator '{item.operator}'",
                        item.field,
                    )

    def check_parameters(self, parameters: tuple[Parameter, ...], groups: list[Group]) -> None:
        """Also checks the groups' own structure, before walking them."""
        for group in groups:
            self.check_group(group)
        declared: set[str] = set()
        for parameter in parameters:
            if parameter.name in declared:
                raise self.error(f"parameter '{parameter.name}' is declared twice")
            declared.add(parameter.name)
            if not parameter.required and is_empty(parameter.default):
                raise self.error(
                    f"parameter '{parameter.name}' isn't required and has no default, "
                    "so its condition could be switched off; give it a default"
                )
        used: dict[str, str] = {}
        for group in groups:
            for condition in iter_conditions(group):
                for name, shape in _parameter_shapes(condition):
                    if name not in declared:
                        raise self.error(
                            f"field '{condition.field}' is compared with parameter '{name}', "
                            "which isn't declared",
                            condition.field,
                        )
                    if used.setdefault(name, shape) != shape:
                        raise self.error(
                            f"parameter '{name}' is used both as a list and as one value, "
                            f"at field '{condition.field}'",
                            condition.field,
                        )
        for parameter in parameters:
            if parameter.name not in used:
                raise self.error(f"no condition uses parameter '{parameter.name}'")

    # -- model --------------------------------------------------------------

    def get_entity(self, name: str) -> EntityModel:
        entity = self.model.get_entity(name) if self.model is not None else None
        if entity is None:
            raise self.error(f"the model has no entity '{name}'")
        return entity

    def get_field(self, entity: EntityModel, name: str, path: str) -> FieldDefinition:
        for candidate in entity.fields:
            if candidate.name == name:
                return candidate
        where = "" if name == path else f" (in '{path}')"
        raise self.error(f"{entity.name} has no field '{name}'{where}", path)

    def bind_field(self, entity: EntityModel, path: str) -> BoundField:
        link_name, name = self.split_path(path)
        if link_name is None:
            return BoundField(path, entity, self.get_field(entity, name, path))
        link = self.get_field(entity, link_name, path)
        if link.type != "relation" or link.relation is None:
            raise self.error(
                f"field '{path}' goes through '{link_name}', which isn't a relation", path
            )
        parent = self.get_entity(link.relation.entity)
        return BoundField(path, entity, self.get_field(parent, name, path), link, parent)

    def bind_fields(
        self, entity: EntityModel, names: tuple[str, ...] | str
    ) -> tuple[BoundField, ...]:
        if names == ALL_FIELDS:
            return tuple(BoundField(f.name, entity, f) for f in entity.fields)
        if isinstance(names, str) or not names:
            raise self.error(f"'fields' for {entity.name} must be a list of names, or '*'")
        return tuple(self.bind_field(entity, name) for name in names)

    def bind_group(self, entity: EntityModel, group: Group | None) -> BoundGroup | None:
        if group is None:
            return None
        return BoundGroup(
            group.operator,
            tuple(
                self.bind_group(entity, item)
                if isinstance(item, Group)
                else self.bind_condition(entity, item)
                for item in group.conditions
            ),
        )

    def bind_condition(self, entity: EntityModel, condition: Condition) -> BoundCondition:
        bound = self.bind_field(entity, condition.field)
        path, operator, value = condition.field, condition.operator, condition.value
        allowed = allowed_operators(bound.field.type)
        if operator not in allowed:
            raise self.error(
                f"field '{path}' ({bound.field.type}) doesn't allow operator '{operator}'. "
                f"Allowed: {', '.join(allowed)}",
                path,
            )
        shape = operand_shape(operator)
        if shape == "none":
            if value is not None:
                raise self.error(f"field '{path}': '{operator}' takes no value", path)
            return BoundCondition(bound, operator, None)

        uses = list(_parameter_shapes(condition))
        for name, use_shape in uses:
            self.uses.setdefault(name, []).append(ParameterUse(bound, use_shape))
        if not isinstance(value, ParameterRef):
            try:
                if shape == "pair" and isinstance(value, tuple) and len(value) != 2:
                    raise ValueError("needs a list of two values")
                if uses:  # check the literals here, and the parameters where they get values
                    for item in value:
                        if not isinstance(item, ParameterRef):
                            read_operand(bound.field, "single", item)
                    if shape == "single":
                        raise ValueError(f"needs one value for '{operator}', not a list")
                else:
                    read_operand(bound.field, shape, value)
            except ValueError as exc:
                raise self.error(f"field '{path}' {exc}", path) from exc
        return BoundCondition(bound, operator, value)

    def find_link(self, child: EntityModel, parent: EntityModel, via: str | None):
        """The child's relation field that points at the parent."""
        links = [
            f
            for f in child.fields
            if f.type == "relation" and f.relation and f.relation.entity == parent.name
        ]
        if via is not None:
            self.get_field(child, via, via)
            for link in links:
                if link.name == via:
                    return link
            raise self.error(
                f"'{via}' of included {child.name} isn't a relation to {parent.name}", via
            )
        if len(links) == 1:
            return links[0]
        if not links:
            raise self.error(f"included {child.name} has no relation to {parent.name}")
        raise self.error(
            f"included {child.name} has several relations to {parent.name} "
            f"({', '.join(link.name for link in links)}); name one with 'via'"
        )

    def check_parameter_types(self, parameters: tuple[Parameter, ...]) -> None:
        for parameter in parameters:
            uses = self.uses[parameter.name]
            first = uses[0].field
            for use in uses[1:]:
                if use.field.field.type != first.field.type:
                    raise self.error(
                        f"parameter '{parameter.name}' is compared with fields of different "
                        f"types: '{first.path}' ({first.field.type}) and "
                        f"'{use.field.path}' ({use.field.field.type})",
                        use.field.path,
                    )
            if parameter.default is None:
                continue
            for use in uses:
                try:
                    read_operand(use.field.field, use.shape, parameter.default)
                except ValueError as exc:
                    raise self.error(
                        f"the default of parameter '{parameter.name}' doesn't fit: "
                        f"field '{use.field.path}' {exc}",
                        use.field.path,
                    ) from exc
