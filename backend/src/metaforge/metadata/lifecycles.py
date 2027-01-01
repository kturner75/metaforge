"""State lifecycles declared on an entity (MF-ADR-0023).

A lifecycle names the picklist field it controls, the state a record starts in,
the actors, and the transitions: who may move a record from which state to which.
The states themselves stay on the field, as its options.

This module only declares and checks them. ``available_transitions`` and
``apply_transition`` in validation/transitions.py list and make the moves, and
``validate_record`` refuses any other change of the field. The MetaForge server
doesn't enforce lifecycles on its own saves yet. An app makes a move like this::

    result = apply_transition(entity, stored, "launch", Actor("ann", "person"), query)
    if result.ok:
        with db.transaction():
            # UPDATE ... WHERE id = :id AND status = :from_state; no row: roll back
            save_if_still(result.log.from_state, result.record)
            insert_log(result.log.to_dict())

The shape rules are also in ``stateLifecycleDef`` and ``transitionDef`` in
schemas/_defs.schema.json; change both together. The rest, which compares one part
of the metadata with another, is checked only here.
"""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from metaforge.metadata.loader import FieldDefinition, ValidatorConfig

logger = logging.getLogger(__name__)

# Who can make a move: a signed-in person, an AI agent, or the system itself.
KINDS: tuple[str, ...] = ("person", "agent", "system")
# Agents make a move only when it says so.
DEFAULT_KINDS: tuple[str, ...] = ("person", "system")

# The role names of ROLE_HIERARCHY in auth/permissions.py, which the light core
# can't import. A test keeps the two the same.
BASE_ROLES: tuple[str, ...] = ("readonly", "user", "manager", "admin")

# As for field names; the same pattern as in the JSON Schema.
_NAME_PATTERN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SEVERITIES = ("error", "warning", "info")


@dataclass
class Transition:
    """One named move of a lifecycle."""

    name: str
    from_states: list[str]
    to_state: str
    by: list[str] = field(default_factory=list)  # actors and base roles; empty if system-only
    kinds: list[str] = field(default_factory=lambda: list(DEFAULT_KINDS))
    guard: str | None = None
    message: str | None = None  # shown when the guard fails
    validators: list[ValidatorConfig] = field(default_factory=list)
    effects: list[str] = field(default_factory=list)


@dataclass
class StateLifecycle:
    """The states one picklist field can move through, and who may move it."""

    name: str
    field: str
    initial: str
    # Actor name to the expression that says whether the caller is one.
    actors: dict[str, str]
    transitions: list[Transition]


def resolve_lifecycles(
    data: Any, *, entity_name: str, fields: list[FieldDefinition]
) -> dict[str, StateLifecycle]:
    """Parse and check an entity's ``lifecycles`` value; raise ValueError on a mistake.

    ``fields`` are the entity's resolved fields, blocks included. A state no record
    can reach is only logged as a warning.
    """
    entity = f"entity '{entity_name}'"
    _check_map(data, entity, "'lifecycles'")
    lifecycles = {}
    for name, value in data.items():
        _check_name(name, f"{entity}: lifecycle name")
        lifecycles[name] = _parse_lifecycle(name, value, f"{entity} lifecycle '{name}'")

    controlled: dict[str, str] = {}  # field name -> lifecycle name
    moves: dict[str, str] = {}  # transition name -> lifecycle name
    for name, lifecycle in lifecycles.items():
        where = f"{entity} lifecycle '{name}'"
        _check_states(lifecycle, where, fields)
        if lifecycle.field in controlled:
            raise ValueError(
                f"{where}: field '{lifecycle.field}' is already controlled by lifecycle "
                f"'{controlled[lifecycle.field]}'; a field can have only one"
            )
        controlled[lifecycle.field] = name
        _check_by(lifecycle, where)
        for transition in lifecycle.transitions:
            if transition.name in moves:
                raise ValueError(
                    f"{where} transition '{transition.name}': the name is already used in "
                    f"lifecycle '{moves[transition.name]}'. A transition's name is used once in "
                    "an entity; a move from several states lists them in 'from'"
                )
            moves[transition.name] = name
        _check_expressions(lifecycle, where, {f.name for f in fields})

    for name, lifecycle in lifecycles.items():
        _check_moves(lifecycle, f"{entity} lifecycle '{name}'", fields)
    return lifecycles


# ---------------------------------------------------------------------------
# The shape: what the JSON Schema refuses too
# ---------------------------------------------------------------------------


def _check_map(data: Any, where: str, what: str) -> None:
    if not isinstance(data, dict):
        raise ValueError(f"{where}: {what} must be a map, got {type(data).__name__}")


def _check_keys(data: Any, where: str, *, required: Iterable[str], optional: Iterable[str]) -> None:
    _check_map(data, where, "the definition")
    allowed = [*required, *optional]
    unknown = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise ValueError(
            f"{where}: unknown setting(s) {', '.join(unknown)}; allowed: {', '.join(allowed)}"
        )
    missing = [key for key in required if key not in data]
    if missing:
        raise ValueError(f"{where}: {', '.join(missing)} missing")


def _check_name(name: Any, where: str) -> None:
    if not isinstance(name, str) or not _NAME_PATTERN.match(name):
        raise ValueError(
            f"{where} {name!r} must start with a letter or '_' and use only letters, digits and '_'"
        )


def _text(value: Any, where: str, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}: '{key}' must be non-empty text, got {value!r}")
    return value


def _list(value: Any, where: str, key: str, *, allow_empty: bool = False) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{where}: '{key}' must be a list, got {value!r}")
    if not value and not allow_empty:
        raise ValueError(f"{where}: '{key}' must have at least one item")
    return value


def _texts(value: Any, where: str, key: str, *, allow_empty: bool = False) -> list[str]:
    return [_text(v, where, key) for v in _list(value, where, key, allow_empty=allow_empty)]


def _parse_lifecycle(name: str, data: Any, where: str) -> StateLifecycle:
    _check_keys(data, where, required=("field", "initial", "transitions"), optional=("actors",))
    actors = data.get("actors", {})
    _check_map(actors, where, "'actors'")
    for actor, expression in actors.items():
        _check_name(actor, f"{where}: actor name")
        if actor in BASE_ROLES:
            raise ValueError(
                f"{where} actor '{actor}': an actor can't have the name of a base role "
                f"({', '.join(BASE_ROLES)})"
            )
        _text(expression, where, f"actors.{actor}")
    return StateLifecycle(
        name=name,
        field=_text(data["field"], where, "field"),
        initial=_text(data["initial"], where, "initial"),
        actors=dict(actors),
        transitions=[
            _parse_transition(t, where, position)
            for position, t in enumerate(_list(data["transitions"], where, "transitions"), 1)
        ],
    )


def _parse_transition(data: Any, lifecycle: str, position: int) -> Transition:
    # A transition without a usable name is named by its place in the list.
    name = data.get("name") if isinstance(data, dict) else None
    where = f"{lifecycle} transition {repr(name) if name and isinstance(name, str) else position}"
    _check_keys(
        data,
        where,
        required=("name", "from", "to"),
        optional=("by", "kinds", "guard", "message", "validators", "effects"),
    )
    _check_name(name, f"{where}: name")
    from_value = data["from"]
    kinds = _texts(data.get("kinds", list(DEFAULT_KINDS)), where, "kinds")
    for kind in kinds:
        if kind not in KINDS:
            raise ValueError(f"{where}: kind '{kind}' is not one of {', '.join(KINDS)}")
    system_only = all(kind == "system" for kind in kinds)
    if system_only and "by" in data:
        raise ValueError(
            f"{where}: 'by' isn't allowed when 'kinds' is only system, "
            "because nobody it names could make the move"
        )
    if not system_only and "by" not in data:
        raise ValueError(
            f"{where}: 'by' is missing; name the actors or roles that may make the move, "
            "or set kinds: [system]"
        )
    if ("guard" in data) != ("message" in data):
        given, needed = ("guard", "message") if "guard" in data else ("message", "guard")
        raise ValueError(f"{where}: '{given}' needs a '{needed}'")
    return Transition(
        name=name,
        from_states=(
            [_text(from_value, where, "from")]
            if isinstance(from_value, str)
            else _texts(from_value, where, "from")
        ),
        to_state=_text(data["to"], where, "to"),
        by=[] if system_only else _texts(data["by"], where, "by"),
        kinds=kinds,
        guard=_text(data["guard"], where, "guard") if "guard" in data else None,
        message=_text(data["message"], where, "message") if "message" in data else None,
        validators=[
            _parse_validator(v, f"{where} validator {i}")
            for i, v in enumerate(
                _list(data.get("validators", []), where, "validators", allow_empty=True), 1
            )
        ],
        effects=_texts(data.get("effects", []), where, "effects", allow_empty=True),
    )


def _parse_validator(data: Any, where: str) -> ValidatorConfig:
    from metaforge.metadata.loader import ValidatorConfig  # the loader imports this module

    texts = ("message", "code", "severity")
    _check_keys(data, where, required=("type",), optional=("params", *texts))
    params = data.get("params", {})
    _check_map(params, where, "'params'")
    given = {key: _text(data[key], where, key) for key in texts if key in data}
    if given.get("severity", "error") not in _SEVERITIES:
        raise ValueError(
            f"{where}: severity '{given['severity']}' is not one of {', '.join(_SEVERITIES)}"
        )
    return ValidatorConfig(
        type=_text(data["type"], where, "type"), params=copy.deepcopy(params), **given
    )


# ---------------------------------------------------------------------------
# One part of the metadata against another
# ---------------------------------------------------------------------------


def _check_states(lifecycle: StateLifecycle, where: str, fields: list[FieldDefinition]) -> None:
    controlled = next((f for f in fields if f.name == lifecycle.field), None)
    if controlled is None:
        raise ValueError(
            f"{where}: field '{lifecycle.field}' doesn't exist; "
            f"the fields are {', '.join(f.name for f in fields)}"
        )
    if controlled.type != "picklist":
        raise ValueError(
            f"{where}: field '{lifecycle.field}' must be a picklist (it is a {controlled.type})"
        )
    options = [o.get("value") for o in controlled.options or [] if isinstance(o, dict)]
    if not options:
        raise ValueError(f"{where}: field '{lifecycle.field}' has no options to use as states")

    def check(state: str, place: str) -> None:
        if state not in options:
            raise ValueError(
                f"{place} '{state}' is not an option of field '{lifecycle.field}'; "
                f"the options are {', '.join(str(o) for o in options)}"
            )

    check(lifecycle.initial, f"{where}: initial state")
    for transition in lifecycle.transitions:
        for state in transition.from_states:
            check(state, f"{where} transition '{transition.name}': from state")
        check(transition.to_state, f"{where} transition '{transition.name}': to state")


def _check_by(lifecycle: StateLifecycle, where: str) -> None:
    for transition in lifecycle.transitions:
        for who in transition.by:
            if who not in lifecycle.actors and who not in BASE_ROLES:
                raise ValueError(
                    f"{where} transition '{transition.name}': 'by' names '{who}', which is neither "
                    f"a declared actor ({', '.join(lifecycle.actors) or 'none declared'}) "
                    f"nor a role ({', '.join(BASE_ROLES)})"
                )


def _check_expressions(lifecycle: StateLifecycle, where: str, field_names: set[str]) -> None:
    # Imported here because the validation package imports the loader.
    from metaforge.validation.expressions import LexerError, ParseError, referenced_fields

    expressions = [(f"{where} actor '{a}'", e) for a, e in lifecycle.actors.items()]
    expressions += [
        (f"{where} transition '{t.name}' guard", t.guard)
        for t in lifecycle.transitions
        if t.guard is not None
    ]
    for place, expression in expressions:
        try:
            read = referenced_fields(expression)
        except (LexerError, ParseError) as exc:
            raise ValueError(f"{place}: can't parse \"{expression}\": {exc}") from exc
        unknown = sorted(read - field_names)
        if unknown:
            raise ValueError(
                f"{place}: reads {', '.join(unknown)}, which the entity doesn't have; "
                f"its fields are {', '.join(sorted(field_names))}"
            )


def _check_moves(lifecycle: StateLifecycle, where: str, fields: list[FieldDefinition]) -> None:
    """Warn about states no record can reach; refuse open states no record can leave."""
    controlled = next(f for f in fields if f.name == lifecycle.field)
    options = [o for o in controlled.options or [] if isinstance(o, dict) and "value" in o]
    # A move from a state to itself leads nowhere, so it counts for neither check.
    moves = [
        (state, t.to_state)
        for t in lifecycle.transitions
        for state in t.from_states
        if state != t.to_state
    ]

    reached = [lifecycle.initial]
    for state in reached:  # grows while it is read
        reached += {to for start, to in moves if start == state and to not in reached}
    unreached = [str(o["value"]) for o in options if o["value"] not in reached]
    if unreached:
        logger.warning(
            f"{where}: no moves lead from the initial state '{lifecycle.initial}' "
            f"to {', '.join(unreached)}"
        )

    left = [start for start, _ in moves]
    stuck = [str(o["value"]) for o in options if not o.get("closed") and o["value"] not in left]
    if stuck:
        raise ValueError(
            f"{where}: no move leads out of {', '.join(stuck)}, so records would get stuck there; "
            "add a move to another state, or mark the option closed: true"
        )
