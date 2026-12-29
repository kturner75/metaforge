"""How a dataset's conditions read and compare values (MF-052).

A stored value and the value a condition compares it with are both read into
one Python form per field type, so 10, 10.0 and "10.00" are equal and dates
compare as dates. Reading raises ``ValueError`` with a message that finishes
the sentence "field 'x' ...". It never guesses.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from metaforge.metadata.loader import FieldDefinition

_TEXT = {"id", "uuid", "string", "name", "text", "description", "email", "phone", "url"}
_NUMBER = {"number", "currency", "percent"}
_BOOLEAN = {"checkbox", "boolean"}

_NULL_OPERATORS = ("isNull", "isNotNull")
_EQUALITY = ("eq", "neq", "in", "notIn")
_ORDERED = ("eq", "neq", "gt", "gte", "lt", "lte", "between", "in", "notIn")
_OPERATORS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(_TEXT, (*_EQUALITY, "contains", "startsWith")),
    **dict.fromkeys((*_NUMBER, "date", "datetime"), _ORDERED),
    **dict.fromkeys(("picklist", "relation"), _EQUALITY),
    **dict.fromkeys(_BOOLEAN, ("eq", "neq")),
    "multi_picklist": ("contains",),
}

# The forms the "required" and format rules in field_constraints.py accept.
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATETIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}.*")
_DECIMAL = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")


def allowed_operators(field_type: str) -> tuple[str, ...]:
    """The operators a field type allows. Every type allows isNull and isNotNull."""
    return (*_OPERATORS.get(field_type, ()), *_NULL_OPERATORS)


def value_kind(field_type: str) -> str:
    """How a field type's values are read: ``text``, ``number``, ``boolean``, ``date``,
    ``datetime``, ``options``, or ``other`` for a value that is only ever empty or not."""
    if field_type in _TEXT or field_type in ("picklist", "relation"):
        return "text"
    if field_type in _NUMBER:
        return "number"
    if field_type in _BOOLEAN:
        return "boolean"
    if field_type == "multi_picklist":
        return "options"
    return field_type if field_type in ("date", "datetime") else "other"


def operand_shape(operator: str) -> str:
    """What an operator compares with: ``none``, ``single``, ``list`` or ``pair``."""
    if operator in _NULL_OPERATORS:
        return "none"
    return {"in": "list", "notIn": "list", "between": "pair"}.get(operator, "single")


def is_empty(value: Any) -> bool:
    """Null, blank text or an empty list (a missing value is read as null).

    Blank text is what the "required" rule in field_constraints.py calls blank.
    """
    if isinstance(value, str):
        return value.strip() == ""
    return value is None or (isinstance(value, (list, tuple, set, frozenset)) and not value)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read_key(value: Any) -> str | None:
    """A record's id, or a relation's value, as text; None when empty."""
    return None if is_empty(value) else _read_stored_text(value)


def read_stored(field: FieldDefinition, value: Any) -> Any:
    """A record's value in the form its field type compares in; None when empty."""
    if is_empty(value):
        return None
    if field.type == "multi_picklist":
        return _read_options(value) or None
    if field.type in _TEXT or field.type in ("picklist", "relation"):
        return _read_stored_text(value)
    reader = _READERS.get(field.type)
    return reader(value) if reader else value  # nothing to compare: only empty or not


def read_operand(field: FieldDefinition, shape: str, value: Any) -> Any:
    """What a condition compares with, checked against the field."""
    if shape == "single":
        return _read_single(field, value)
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"needs a list of {'two ' if shape == 'pair' else ''}values")
    if shape == "pair" and len(value) != 2:
        raise ValueError("needs a list of two values")
    values = [_read_single(field, item) for item in value]
    return tuple(values) if shape == "pair" else frozenset(values)


def _read_single(field: FieldDefinition, value: Any) -> Any:
    if is_empty(value):
        raise ValueError("can't be compared with an empty value; use isNull or isNotNull")
    reader = _READERS.get(field.type)
    if reader:
        return reader(value)
    # An unquoted number, date or yes/no in YAML isn't text: 007 would become 7.
    if isinstance(value, UUID):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError(f"needs text, not {value!r}; put it in quotes")
    if field.type in ("picklist", "multi_picklist"):
        options = [str(option.get("value")) for option in field.options or ()]
        if value not in options:  # with no options at all, no value is known
            raise ValueError(f"has no option '{value}'. Options: {', '.join(options) or 'none'}")
    return value


def _read_stored_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, UUID)) and not isinstance(value, bool):
        return str(value)
    raise ValueError("needs text")


def _read_number(value: Any) -> Decimal:
    number = None
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        number = Decimal(value)
    elif isinstance(value, float):
        number = Decimal(repr(value))
    elif isinstance(value, str) and _DECIMAL.fullmatch(value.strip()):
        try:
            number = Decimal(value.strip())
        except ArithmeticError:  # an exponent no number can have
            pass
    if number is None or not number.is_finite():
        raise ValueError("needs a number")
    return number


def _read_boolean(value: Any) -> bool:
    if isinstance(value, int) and value in (0, 1):  # bool is an int
        return bool(value)
    if value in ("true", "false"):
        return value == "true"
    raise ValueError("needs true or false")


def _read_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and _DATE.fullmatch(value.strip()):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    raise ValueError("needs a date (YYYY-MM-DD)")


def _read_datetime(value: Any) -> datetime:
    """A moment in UTC. One without a time zone is read as UTC, as MetaForge stores it."""
    try:
        if isinstance(value, str) and _DATETIME.fullmatch(value.strip()):
            value = datetime.fromisoformat(value.strip())
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=UTC)
            return value.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise ValueError("needs a date and time (YYYY-MM-DDTHH:MM)")


def _read_options(value: Any) -> frozenset[str]:
    """A multi_picklist's options, from a list or from the JSON text a database stores."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            value = None
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError("needs a list of options")
    return frozenset(_read_stored_text(option) for option in value)


_READERS: dict[str, Callable[[Any], Any]] = {
    **dict.fromkeys(_NUMBER, _read_number),
    **dict.fromkeys(_BOOLEAN, _read_boolean),
    "date": _read_date,
    "datetime": _read_datetime,
}


# ---------------------------------------------------------------------------
# Comparing
# ---------------------------------------------------------------------------


def matches(operator: str, stored: Any, operand: Any) -> bool:
    """Compare two read values. An empty one (None) matches only isNull, neq and notIn."""
    if operator == "isNull":
        return stored is None
    if stored is None:
        return operator in ("neq", "notIn")
    return _COMPARE[operator](stored, operand)


_COMPARE: dict[str, Callable[[Any, Any], bool]] = {
    "isNotNull": lambda stored, _: True,
    "eq": lambda stored, value: stored == value,
    "neq": lambda stored, value: stored != value,
    "gt": lambda stored, value: stored > value,
    "gte": lambda stored, value: stored >= value,
    "lt": lambda stored, value: stored < value,
    "lte": lambda stored, value: stored <= value,
    "between": lambda stored, pair: pair[0] <= stored <= pair[1],
    "in": lambda stored, values: stored in values,
    "notIn": lambda stored, values: stored not in values,
    "contains": lambda stored, value: value in stored,  # part of a text, or one of the options
    "startsWith": lambda stored, value: stored.startswith(value),
}
