"""Dataset and saved filter definitions, the caller's access, results and errors (MF-052).

Definitions are frozen: a run can't change them, and the same one can serve
many runs. In a loaded dataset every saved filter it uses is already expanded.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

# Every field of an entity, for a dataset's ``fields`` and for ReadAccess.
ALL_FIELDS = "*"

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DatasetError(Exception):
    """Base class. The message names the dataset and, where there is one, the field."""

    def __init__(self, message: str, *, dataset: str | None = None, field: str | None = None):
        super().__init__(message)
        self.dataset = dataset
        self.field = field


class DatasetDefinitionError(DatasetError):
    """A dataset or saved filter is invalid, or doesn't fit the model."""


class DatasetParameterError(DatasetError):
    """A run's parameter value is missing, unknown or not valid for its field."""


class DatasetAccessError(DatasetError):
    """The caller's access wasn't stated, or doesn't allow the run."""


class DatasetRecordError(DatasetError):
    """The records passed to a run are incomplete or hold a value that can't be read."""


# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParameterRef:
    """``{ param: <name> }`` in a condition's value."""

    name: str


@dataclass(frozen=True)
class Condition:
    """One comparison. A list value is held as a tuple."""

    field: str
    operator: str
    value: Any = None


@dataclass(frozen=True)
class Group:
    """Conditions and groups joined by ``and`` or ``or``; none means no condition."""

    operator: str
    conditions: tuple[Condition | Group, ...]


@dataclass(frozen=True)
class Parameter:
    """A value each run needs, from the caller or from ``default`` (None: no default)."""

    name: str
    required: bool = True
    default: Any = None
    description: str = field(default="", compare=False)


@dataclass(frozen=True)
class Include:
    """A child record type returned with each selected record."""

    entity: str
    fields: tuple[str, ...] | str
    via: str | None = None
    filter: Group | None = None


@dataclass(frozen=True)
class FilterDefinition:
    """A saved filter."""

    name: str
    entity: str
    filter: Group
    parameters: tuple[Parameter, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class DatasetDefinition:
    """A dataset. ``parameters`` includes those of the saved filters it uses."""

    name: str
    entity: str
    fields: tuple[str, ...] | str
    filter: Group | None = None
    parameters: tuple[Parameter, ...] = ()
    include: tuple[Include, ...] = ()
    version: int = 1
    description: str = ""


# ---------------------------------------------------------------------------
# The caller's access
# ---------------------------------------------------------------------------


class ReadAccess:
    """Which fields the caller may read, per entity::

        ReadAccess({"BenefitPlan": ALL_FIELDS, "Client": ["legalName", "pbm"]})

    An entity that isn't mentioned, or has no readable field, can't be read.
    This is the host's own statement: the roles in an entity's ``permissions``
    block belong to the server and aren't looked at.
    """

    def __init__(self, entities: Mapping[str, str | Iterable[str]]):
        if not isinstance(entities, Mapping):
            raise DatasetAccessError(
                "ReadAccess needs a map of entity name to the fields the caller may read"
            )
        self._entities: dict[str, frozenset[str] | None] = {}  # None: every field
        for entity, fields in entities.items():
            if isinstance(fields, str) and fields == ALL_FIELDS:
                self._entities[entity] = None
                continue
            names = None if fields is None or isinstance(fields, str) else frozenset(fields)
            if names is None or ALL_FIELDS in names:
                raise DatasetAccessError(
                    f"The access for '{entity}' must be a list of field names, "
                    f"or '{ALL_FIELDS}' alone for all of them"
                )
            self._entities[entity] = names

    def can_read(self, entity: str, field: str | None = None) -> bool:
        """Whether the caller may read a field, or anything of the entity at all."""
        if entity not in self._entities:
            return False
        names = self._entities[entity]
        if names is None:
            return True
        return bool(names) if field is None else field in names


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LeftOut:
    """Something the dataset asks for that the caller may not read.

    ``field`` is None when the whole included child type was left out. For a
    path, it is the part that can't be read: the relation field, the parent's
    field, or one entry for each.
    """

    entity: str
    field: str | None = None


@dataclass
class DatasetRow:
    """One selected record.

    ``values`` is keyed by field as the dataset writes it (``clientId.pbm``) and
    holds only what the caller may read. ``id`` is None when the caller may not
    read the primary key, which is then listed as left out. ``children`` holds a
    list for each included child entity the caller may read.
    """

    id: Any
    values: dict[str, Any]
    children: dict[str, list[DatasetRow]] = field(default_factory=dict)


@dataclass
class DatasetResult:
    """What a run returned. The order of ``rows`` is not part of the contract."""

    dataset: str
    version: int
    parameters: dict[str, Any]
    rows: list[DatasetRow]
    left_out: list[LeftOut]
