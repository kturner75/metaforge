"""Status fields and tones (ADR-0021, MF-031).

A picklist option can carry a ``tone`` (what the state means, never a color),
an ``actionOrder`` (lower needs action sooner) and a ``closed`` flag (an end
state). A picklist field marked ``status`` is a status; the first one in field
order is the entity's primary status, which list views filter by default.

This module holds the rules shared by the loader, the API, the MCP server and
the persistence adapters, so the needs-action order is computed in one place.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from metaforge.metadata.loader import EntityModel, FieldDefinition

# The fixed tone list. Themes map each tone to a color; metadata never does.
TONES: tuple[str, ...] = ("neutral", "info", "warning", "success", "danger")
DEFAULT_TONE = "neutral"

# The one alternate sort key a sort spec can name: {"field": f, "by": "actionOrder"}.
SORT_BY_ACTION_ORDER = "actionOrder"


@dataclass
class StatusConfig:
    """A field's status designation. ``status: true`` is ``StatusConfig()``."""

    list_filter: bool = True  # list views show the status filter by default


def option_tone(option: dict[str, Any]) -> str:
    """The option's tone, neutral when it declares none."""
    return option.get("tone") or DEFAULT_TONE


def action_ordered_values(options: list[dict[str, Any]] | None) -> list[str]:
    """Option values in needs-action order.

    Open states come before closed ones, then by ``actionOrder`` (options
    without one sort after those with one), then in declared order.
    """
    if not options:
        return []

    def key(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int]:
        index, option = item
        order = option.get("actionOrder")
        return (
            1 if option.get("closed") else 0,
            0 if order is not None else 1,
            order if order is not None else 0,
            index,
        )

    return [str(o["value"]) for _, o in sorted(enumerate(options), key=key)]


def status_fields(entity: EntityModel) -> list[FieldDefinition]:
    """The entity's status fields, in field order."""
    return [f for f in entity.fields if f.status is not None]


def primary_status_field(entity: EntityModel) -> FieldDefinition | None:
    """The first status field in field order, or None."""
    fields = status_fields(entity)
    return fields[0] if fields else None


def serialize_status(field: FieldDefinition) -> dict[str, Any] | None:
    """The ``status`` value returned by the metadata API and MCP."""
    if field.status is None:
        return None
    return {"listFilter": field.status.list_filter}


def serialize_options(options: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Picklist options as served: every option has an explicit tone.

    ``actionOrder`` and ``closed`` are passed through when declared; ``color``
    is deprecated and left out, so new clients never start reading it.
    """
    if options is None:
        return None
    served = []
    for option in options:
        item = {k: v for k, v in option.items() if k != "color"}
        item["tone"] = option_tone(option)
        served.append(item)
    return served


def resolve_status(data: Any, *, field_name: str, field_type: str) -> StatusConfig | None:
    """Parse a field's ``status`` value; raise ValueError on a bad one."""
    if data is None or data is False:
        return None
    if field_type != "picklist":
        raise ValueError(
            f"field '{field_name}': only a picklist can be a status "
            f"(it is a {field_type}). A record is in one state at a time, "
            "so multi_picklist can't be one either."
        )
    if data is True:
        return StatusConfig()
    if isinstance(data, dict):
        unknown = set(data) - {"listFilter"}
        if unknown:
            raise ValueError(
                f"field '{field_name}': unknown status setting(s) {sorted(unknown)}; "
                "only 'listFilter' is allowed"
            )
        list_filter = data.get("listFilter", True)
        if not isinstance(list_filter, bool):
            raise ValueError(f"field '{field_name}': status.listFilter must be true or false")
        return StatusConfig(list_filter=list_filter)
    raise ValueError(
        f"field '{field_name}': status must be true, false or {{listFilter: true|false}}"
    )


def check_options(options: Any, *, field_name: str) -> list[str]:
    """Check tone, actionOrder and closed on each option.

    Raises ValueError on a bad value; returns warnings (deprecated ``color``,
    repeated ``actionOrder``) for the caller to log.
    """
    warnings: list[str] = []
    if not options:
        return warnings
    seen_orders: dict[int, str] = {}
    for option in options:
        if not isinstance(option, dict):
            continue
        value = option.get("value")
        where = f"field '{field_name}' option '{value}'"
        tone = option.get("tone")
        if tone is not None and tone not in TONES:
            raise ValueError(f"{where}: tone '{tone}' is not one of {', '.join(TONES)}")
        order = option.get("actionOrder")
        if order is not None:
            if isinstance(order, bool) or not isinstance(order, int):
                raise ValueError(f"{where}: actionOrder must be a whole number")
            if order in seen_orders:
                warnings.append(
                    f"{where}: actionOrder {order} repeats option '{seen_orders[order]}'; "
                    "the declared order breaks the tie"
                )
            seen_orders[order] = str(value)
        closed = option.get("closed")
        if closed is not None and not isinstance(closed, bool):
            raise ValueError(f"{where}: closed must be true or false")
        if "color" in option:
            warnings.append(
                f"{where}: 'color' is deprecated and ignored; use a tone "
                f"({', '.join(TONES)}) instead (ADR-0021)"
            )
    return warnings


def resolve_sort(entity: EntityModel, sort: list[dict] | None) -> list[dict] | None:
    """Expand ``{"field": f, "by": "actionOrder"}`` for the adapters.

    The spec gains ``rank``: the field's values in needs-action order, which an
    adapter turns into a CASE expression. Values not in the list sort last. A
    ``rank`` the caller sent is dropped: the order comes from the metadata.
    Raises ValueError for an unknown ``by`` or a field without options.
    """
    if not sort:
        return sort
    resolved = []
    for spec in sort:
        by = spec.get("by")
        if by is None:
            resolved.append({k: v for k, v in spec.items() if k != "rank"})
            continue
        if by != SORT_BY_ACTION_ORDER:
            raise ValueError(f"sort by '{by}' is not supported; use '{SORT_BY_ACTION_ORDER}'")
        field_def = next((f for f in entity.fields if f.name == spec.get("field")), None)
        if field_def is None or not field_def.options:
            raise ValueError(
                f"sort by actionOrder needs a picklist field; '{spec.get('field')}' has no options"
            )
        resolved.append({**spec, "rank": action_ordered_values(field_def.options)})
    return resolved


def rank_case(column_sql: str, rank: list[str], placeholder: str) -> tuple[str, list[str]]:
    """A CASE expression giving each ranked value its position; others sort last."""
    whens = " ".join(f"WHEN {placeholder} THEN {i}" for i in range(len(rank)))
    return f"CASE {column_sql} {whens} ELSE {len(rank)} END", list(rank)
