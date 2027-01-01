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

A record without a value matches ``neq`` and ``notIn``, and no other comparison
(MF-ADR-0022). Only null counts as "without" here; datasets also count blank text.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

from metaforge.core.filters import CONDITION_OPERATORS, GROUP_OPERATORS, MAX_FILTER_DEPTH
from metaforge.core.types import get_storage_type
from metaforge.metadata.loader import EntityModel, account_entity, is_tenant_filtered

_COMPARISONS = {"eq": "=", "neq": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_BOOLEAN_TYPES = ("boolean", "checkbox")


def stored_value(field_type: str | None, value: Any) -> Any:
    """What the database stores for ``value`` in a field of ``field_type``.

    Boolean and checkbox fields are stored in INTEGER columns as 1 or 0.
    """
    if field_type not in _BOOLEAN_TYPES:
        return value
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        if value == "true":
            return 1
        if value == "false":
            return 0
    return value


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
        name = check_field(entity, spec.get("field"), "sort")
        if "rank" in spec and not _is_rank(spec["rank"]):
            raise InvalidQueryError(f"The sort rank for field '{name}' must be a list of values")


def _is_rank(rank: Any) -> bool:
    """Whether a sort's ``rank`` is an order of single values, for rank_case()."""
    return (
        isinstance(rank, (list, tuple))
        and len(rank) > 0
        and not any(isinstance(value, (list, tuple, dict)) for value in rank)
    )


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


class _TenantFilter(dict):
    """The group with_tenant_filter() adds, so its depth isn't the caller's."""


class _TenantCondition(dict):
    """The condition with_tenant_filter() adds.

    The server chose its field, so it isn't checked against what the caller can
    read: tenants stay apart even for a role that can't see ``tenantId``.
    """


class _MemberCondition(_TenantCondition):
    """Only people with a membership in the tenant; the users' own table has no tenant."""


def _tenant_condition(entity: EntityModel, tenant_id: str | None) -> _TenantCondition | None:
    """What limits an entity's records to one tenant; None if nothing does."""
    account = account_entity(entity.name)
    if account and not tenant_id:  # no tenant means no accounts, never all of them
        return _TenantCondition(field="id", operator="in", value=[])
    if account == "User":
        return _MemberCondition(value=tenant_id)
    if account == "Tenant":
        return _TenantCondition(field="id", operator="eq", value=tenant_id)
    if tenant_id and (account or is_tenant_filtered(entity)):
        return _TenantCondition(field="tenantId", operator="eq", value=tenant_id)
    return None


def with_tenant_filter(
    entity: EntityModel, tenant_id: str | None, filter: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Limit a caller's filter to one tenant (ADR-0006).

    The tenant condition is an outer "and" around the caller's whole filter, so
    the caller's own operator keeps its meaning and can't widen the result.
    Users, tenants and memberships are limited too, although they are global: to
    the people in the tenant, the tenant itself and its own memberships. Other
    global entities, and entities without a tenantId field, are left alone. Pass
    the full entity, not one narrowed to the caller's role.
    """
    own = _tenant_condition(entity, tenant_id)
    if own is None:
        return filter
    conditions: list[dict[str, Any]] = [own]
    if filter:
        _group_conditions(filter)  # refuse a bare condition here, as without a tenant
        conditions.append(filter)
    return _TenantFilter(operator="and", conditions=conditions)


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
    depth = 0 if isinstance(filter, _TenantFilter) else 1
    sql, values = _build_group(entity, filter, column, placeholder, depth)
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
    if isinstance(condition, _MemberCondition):
        members = (
            f"SELECT {column('userId')} FROM {column('tenant_membership')}"
            f" WHERE {column('tenantId')} = {placeholder}"
        )
        return f"{column('id')} IN ({members})", [condition["value"]]
    name = condition.get("field")
    if not isinstance(condition, _TenantCondition):
        check_field(entity, name, "filter")
    operator = condition.get("operator")
    if operator not in CONDITION_OPERATORS:
        raise InvalidQueryError(
            f"Unknown filter operator '{operator}' for field '{name}'. "
            f"Allowed: {', '.join(CONDITION_OPERATORS)}"
        )
    value = condition.get("value")
    field = column(name)
    field_type = next((f.type for f in entity.fields if f.name == name), None)

    if operator == "neq" and value is not None:  # a missing value isn't that value (MF-053)
        return f"({field} != {placeholder} OR {field} IS NULL)", [stored_value(field_type, value)]
    if operator in _COMPARISONS:
        return f"{field} {_COMPARISONS[operator]} {placeholder}", [stored_value(field_type, value)]
    if operator == "contains":
        return f"{field} LIKE {placeholder}", [f"%{value}%"]
    if operator == "startsWith":
        return f"{field} LIKE {placeholder}", [f"{value}%"]
    if operator == "isNull":
        return f"{field} IS NULL", []
    if operator == "isNotNull":
        return f"{field} IS NOT NULL", []

    # The rest take a list.
    if operator == "between":
        valid = isinstance(value, (list, tuple)) and len(value) == 2
        expected = "a list of two values"
    else:
        valid = isinstance(value, (list, tuple, set, frozenset))
        expected = "a list of values"
    if not valid:
        raise InvalidQueryError(f"Filter operator '{operator}' for field '{name}' needs {expected}")
    items = [stored_value(field_type, item) for item in value]
    if operator == "between":
        return f"{field} BETWEEN {placeholder} AND {placeholder}", items
    if not items:  # PostgreSQL has no empty IN (); nothing is in an empty list
        return ("1 = 0" if operator == "in" else "1 = 1"), []
    marks = ", ".join(placeholder for _ in items)
    if operator == "in":
        return f"{field} IN ({marks})", items
    if any(item is None for item in items):  # matches nothing, as before
        return f"{field} NOT IN ({marks})", items
    return f"({field} NOT IN ({marks}) OR {field} IS NULL)", items


# ---------------------------------------------------------------------------
# Values a database refuses
#
# The databases differ in what they compare (SQLite answers a number compared
# with text, PostgreSQL doesn't), so the database decides: nothing is refused up
# front. Only once a query has failed is the reason looked for here.
# ---------------------------------------------------------------------------


def explain_refused_value(
    entity: EntityModel,
    filter: dict[str, Any] | None,
    column: Callable[[str], str],
    placeholder: str,
    refuses: Callable[[str, list[Any]], bool],
    needs: str | None = None,
) -> None:
    """Raise InvalidQueryError if a query failed over a value in the caller's filter.

    ``refuses`` runs one condition by itself and tells whether the database can't
    answer it because of its value. ``needs`` is what the refused value has to be, for
    when the failure itself tells; otherwise it follows from the field. Does nothing when
    the failure has another cause, or lies in a condition the caller didn't write.
    """
    types = {f.name: f.type for f in entity.fields}
    for condition in _callers_conditions(filter):
        name, operator = condition["field"], condition["operator"]
        storage = get_storage_type(types[name])
        needed = needs or _what_it_needs(storage, operator, condition.get("value"))
        if needed and refuses(*_build_condition(entity, condition, column, placeholder)):
            raise InvalidQueryError(
                f"Filter operator '{operator}' for field '{name}' needs {needed}"
            )


def _callers_conditions(group: dict[str, Any] | None) -> Iterator[dict[str, Any]]:
    for item in group["conditions"] if group else ():
        if "conditions" in item:
            yield from _callers_conditions(item)
        elif not isinstance(item, _TenantCondition):
            yield item


def _what_it_needs(storage: str, operator: str, value: Any) -> str | None:
    """What a condition needs instead of its value; None if the value is as it should be."""
    if operator in ("isNull", "isNotNull"):
        return None
    if operator in ("contains", "startsWith"):
        return _one_value(storage, str(value)) if storage == "TEXT" else "a field that holds text"
    if operator not in ("in", "notIn", "between"):
        return _one_value(storage, value)
    needs = next((n for item in value if (n := _one_value(storage, item))), None)
    size = "two values" if operator == "between" else "values"
    return f"a list of {size}, each of them {needs}" if needs else None


def _one_value(storage: str, value: Any) -> str | None:
    if value is None:
        return None
    if storage == "TEXT":
        if not isinstance(value, str):
            return "text"
        return None if storable_text(value) else "text without NUL or other invalid characters"
    if storage == "INTEGER":
        value = stored_value("boolean", value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 2**63:
        return None
    return "true or false" if storage == "INTEGER" else "a number the database can store"


def value_to_compare(entity: EntityModel, name: str, value: Any) -> Any:
    """``value`` in the form the field stores, for a comparison in a rule.

    Lists leave it to the database whether a value fits the field, and the databases
    differ. A rule has to get one answer, so a value that doesn't fit is refused here.
    """
    field_type = next(f.type for f in entity.fields if f.name == name)
    storage = get_storage_type(field_type)
    value = stored_value(field_type, value)
    if storage != "TEXT" and isinstance(value, (str, Decimal)):
        try:
            value = float(value)
        except ValueError:
            pass
    if needs := _one_value(storage, value):
        raise InvalidQueryError(f"The filter's value for field '{name}' needs to be {needs}")
    return value


def storable_text(text: str) -> bool:
    """Whether PostgreSQL can hold this text; if not, no stored value is equal to it."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return "\0" not in text
