"""Checks on what a query may name, and the WHERE clause both adapters use.

A request names fields, operators and labels as plain text, and that text ends
up in SQL. Every name is checked against the entity first, so a query can only
refer to fields the entity has, and anything unknown is refused rather than
skipped: a condition that is dropped returns records the caller asked to leave
out.

A filter is a group, and a group can hold other groups::

    {"operator": "and", "conditions": [
        {"field": "status", "operator": "eq", "value": "active"},
        {"operator": "or", "conditions": [...]},
    ]}

``operator`` defaults to ``and``. No filter, ``{}`` and an empty group all mean
"no condition".
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from metaforge.metadata.loader import EntityModel, is_tenant_filtered

GROUP_OPERATORS = ("and", "or")

_COMPARISONS = {"eq": "=", "neq": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}

CONDITION_OPERATORS = (
    *_COMPARISONS,
    "in",
    "notIn",
    "contains",
    "startsWith",
    "isNull",
    "isNotNull",
    "between",
)

# Far deeper than a person would write; keeps a runaway filter a clear error.
MAX_FILTER_DEPTH = 50


class InvalidQueryError(ValueError):
    """The request names something the entity or the filter format doesn't have."""


def check_field(entity: EntityModel, name: Any, where: str) -> str:
    """Return ``name`` if it is one of the entity's fields; raise otherwise."""
    if not isinstance(name, str) or all(f.name != name for f in entity.fields):
        raise InvalidQueryError(f"Unknown field '{name}' in {where} for entity '{entity.name}'")
    return name


def check_query(entity: EntityModel, fields: list[str] | None, sort: list[dict] | None) -> None:
    """Check the selected and sorted fields of a query."""
    for name in fields or []:
        check_field(entity, name, "fields")
    for spec in sort or []:
        check_field(entity, spec.get("field"), "sort")


def check_measure(entity: EntityModel, measure: dict, allowed: set[str]) -> tuple[str, str, str]:
    """Return a measure's aggregate function, field and label, all checked.

    The label is the caller's own text, not a field, so the adapter must quote it.
    """
    aggregate = str(measure.get("aggregate") or "").lower()
    if aggregate not in allowed:
        raise InvalidQueryError(
            f"Unsupported aggregate function '{aggregate}'. Allowed: {', '.join(sorted(allowed))}"
        )
    name = measure.get("field")
    if not (aggregate == "count" and name == "*"):
        check_field(entity, name, "measures")
    label = measure.get("label") or f"{aggregate}_{name}"
    if not isinstance(label, str) or "\0" in label:
        raise InvalidQueryError("A measure's label must be plain text")
    return aggregate, name, label


def quote_identifier(name: str) -> str:
    """``name`` as a double-quoted SQL identifier, whatever characters it holds."""
    return '"' + name.replace('"', '""') + '"'


def with_tenant_filter(
    entity: EntityModel, tenant_id: str | None, filter: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Limit a caller's filter to one tenant (ADR-0006).

    The tenant condition is an outer "and" around the caller's whole filter, so
    the caller's own operator keeps its meaning and can't widen the result.
    Global entities, and entities without a tenantId field, are left alone.
    """
    if not tenant_id or not is_tenant_filtered(entity):
        return filter
    conditions: list[dict[str, Any]] = [{"field": "tenantId", "operator": "eq", "value": tenant_id}]
    if filter:
        _group_conditions(filter)  # refuse a bare condition here, as without a tenant
        conditions.append(filter)
    return {"operator": "and", "conditions": conditions}


def build_where(
    entity: EntityModel,
    filter: dict[str, Any] | None,
    column: Callable[[str], str],
    placeholder: str,
) -> tuple[str, list[Any]]:
    """The ``WHERE`` clause for a filter (with a leading space) and its values.

    ``column`` turns a checked field name into the adapter's SQL for it. Returns
    an empty string when there is no condition. Raises InvalidQueryError.
    """
    if not filter:
        return "", []
    sql, values = _build_group(entity, filter, column, placeholder, depth=1)
    return (f" WHERE {sql}" if sql else ""), values


def _group_conditions(group: Any) -> list[Any]:
    conditions = group.get("conditions") if isinstance(group, dict) else None
    if not isinstance(conditions, list):
        raise InvalidQueryError(
            "A filter needs a list of conditions: "
            '{"operator": "and", "conditions": [{"field", "operator", "value"}]}'
        )
    return conditions


def _build_group(
    entity: EntityModel,
    group: Any,
    column: Callable[[str], str],
    placeholder: str,
    depth: int,
) -> tuple[str, list[Any]]:
    conditions = _group_conditions(group)
    if depth > MAX_FILTER_DEPTH:
        raise InvalidQueryError(f"Filter groups are nested more than {MAX_FILTER_DEPTH} deep")
    operator = group.get("operator", "and")
    if not isinstance(operator, str) or operator.lower() not in GROUP_OPERATORS:
        raise InvalidQueryError(
            f"Unknown filter group operator '{operator}'. Allowed: {', '.join(GROUP_OPERATORS)}"
        )

    parts: list[str] = []
    values: list[Any] = []
    for item in conditions:
        if not isinstance(item, dict):
            raise InvalidQueryError("Each of a filter's conditions must be a condition or a group")
        if "conditions" in item:
            sql, item_values = _build_group(entity, item, column, placeholder, depth + 1)
            sql = f"({sql})" if sql else ""
        else:
            sql, item_values = _build_condition(entity, item, column, placeholder)
        if sql:  # only an empty group has none
            parts.append(sql)
            values.extend(item_values)
    return f" {operator.upper()} ".join(parts), values


def _build_condition(
    entity: EntityModel,
    condition: dict[str, Any],
    column: Callable[[str], str],
    placeholder: str,
) -> tuple[str, list[Any]]:
    name = check_field(entity, condition.get("field"), "filter")
    operator = condition.get("operator")
    if operator not in CONDITION_OPERATORS:
        raise InvalidQueryError(
            f"Unknown filter operator '{operator}' for field '{name}'. "
            f"Allowed: {', '.join(CONDITION_OPERATORS)}"
        )
    value = condition.get("value")
    field = column(name)

    if operator in _COMPARISONS:
        return f"{field} {_COMPARISONS[operator]} {placeholder}", [value]
    if operator == "contains":
        return f"{field} LIKE {placeholder}", [f"%{value}%"]
    if operator == "startsWith":
        return f"{field} LIKE {placeholder}", [f"{value}%"]
    if operator == "isNull":
        return f"{field} IS NULL", []
    if operator == "isNotNull":
        return f"{field} IS NOT NULL", []

    # The rest take a list.
    if not isinstance(value, (list, tuple)) or (operator == "between" and len(value) != 2):
        expected = "a list of two values" if operator == "between" else "a list of values"
        raise InvalidQueryError(f"Filter operator '{operator}' for field '{name}' needs {expected}")
    if operator == "between":
        return f"{field} BETWEEN {placeholder} AND {placeholder}", list(value)
    if not value:  # PostgreSQL has no empty IN (); nothing is in an empty list
        return ("1 = 0" if operator == "in" else "1 = 1"), []
    marks = ", ".join(placeholder for _ in value)
    return f"{field} {'IN' if operator == 'in' else 'NOT IN'} ({marks})", list(value)
