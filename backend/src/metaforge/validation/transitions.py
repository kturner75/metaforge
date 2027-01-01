"""List and make the moves of an entity's lifecycles, without a database (MF-ADR-0023).

``apply_transition`` decides whether an actor may make a move on a stored record
now, and returns the changed record, a log line and the names of the effects. It
saves nothing and runs no effect. The caller saves the record and the log line in
one transaction, and only if the record is still in the state the move started from::

    result = apply_transition(entity, stored, "launch", Actor("ann", "person"), query)
    if result.ok:
        with db.transaction():
            # UPDATE ... WHERE id = :id AND status = :from_state; no row: roll back
            save_if_still(result.log.from_state, result.record)
            insert_log(result.log.to_dict())
        run(result.effects)

The record is already validated: don't pass it through ``validate_record`` again,
which refuses a changed state.

The checks run in this order: the record's state, then the actor, then whether the
record is ready (the guard, the move's validators and the record's ordinary rules).
A rule or validator that can't run blocks the move.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal

from metaforge.metadata.lifecycles import BASE_ROLES, KINDS, StateLifecycle, Transition
from metaforge.metadata.loader import EntityModel
from metaforge.validation.expressions.evaluator import rule_holds
from metaforge.validation.integration import create_message_interpolator
from metaforge.validation.record import (
    QueryCallback,
    _check_record,
    _ensure_registered,
    _query_service,
)
from metaforge.validation.types import (
    AsyncQueryCallbackError,
    Operation,
    QueryService,
    UserContext,
    ValidationError,
)

logger = logging.getLogger(__name__)

Refusal = Literal["wrong_state", "not_allowed", "not_ready"]


@dataclass(frozen=True)
class Actor:
    """Who makes a move.

    ``kind`` is ``"person"``, ``"agent"`` (an AI agent) or ``"system"``. It has no
    default: work it out from how the call arrived, never from what the caller says.
    """

    id: str | None
    kind: str
    tenant_id: str | None = None
    roles: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"Actor kind {self.kind!r} is not one of {', '.join(KINDS)}")


@dataclass(frozen=True)
class AvailableTransition:
    """A move the actor may make from the record's state.

    ``ready`` says whether it would succeed now; if not, ``errors`` says what blocks it.
    """

    name: str
    lifecycle: str
    to_state: str
    ready: bool
    errors: list[ValidationError] = field(default_factory=list)
    warnings: list[ValidationError] = field(default_factory=list)


@dataclass(frozen=True)
class TransitionLogEntry:
    """One line for the app's log of moves."""

    entity: str
    record_id: Any
    lifecycle: str
    transition: str
    from_state: str
    to_state: str
    actor_id: str | None
    actor_kind: str
    acted_as: str  # the name in ``by`` that the actor matched, or "system"
    tenant_id: str | None
    at: str  # UTC, ISO 8601
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TransitionResult:
    """Outcome of ``apply_transition``.

    When ``ok``, save ``record`` and ``log`` and then run ``effects``. Otherwise
    ``refusal`` says which check stopped the move and ``errors`` why, and there is
    nothing to save. Warnings never block.
    """

    ok: bool
    refusal: Refusal | None = None
    errors: list[ValidationError] = field(default_factory=list)
    warnings: list[ValidationError] = field(default_factory=list)
    record: dict[str, Any] | None = None
    log: TransitionLogEntry | None = None
    effects: list[str] = field(default_factory=list)


def available_transitions(
    entity: EntityModel,
    record: dict[str, Any],
    actor: Actor,
    query: QueryCallback | QueryService | None = None,
) -> list[AvailableTransition]:
    """The moves ``actor`` may make on the stored ``record`` now, in the YAML's order.

    Moves from another state, or for somebody else, are left out. A move is ready
    exactly when ``apply_transition`` would make it. See there for the arguments.
    """
    available = []
    for lifecycle in entity.lifecycles.values():
        for transition in lifecycle.transitions:
            result = _decide(entity, record, lifecycle, transition, actor, query)
            if result.refusal in ("wrong_state", "not_allowed"):
                continue
            available.append(
                AvailableTransition(
                    name=transition.name,
                    lifecycle=lifecycle.name,
                    to_state=transition.to_state,
                    ready=result.ok,
                    errors=result.errors,
                    warnings=result.warnings,
                )
            )
    return available


def apply_transition(
    entity: EntityModel,
    record: dict[str, Any],
    transition_name: str,
    actor: Actor,
    query: QueryCallback | QueryService | None = None,
    *,
    reason: str | None = None,
) -> TransitionResult:
    """Make one move on a record, and return what to save.

    When a default's lookup can't run, the record as it would be saved isn't known, so
    the move is refused with the guard's error, if any, and the default's, and the
    validators and ordinary rules aren't run.

    Args:
        entity: The entity's metadata (``MetadataLoader.get_entity``).
        record: The stored record, with all its fields. Not modified.
        transition_name: The move's name in the entity's ``lifecycles``.
        actor: Who makes the move.
        query: What ``validate_record`` takes: a sync callback or a query service.
            Without it, a rule or validator that needs other records blocks the move.
        reason: Why, in the actor's words; for the log only.

    Raises:
        ValueError: if the entity has no transition of that name
        AsyncQueryCallbackError: if ``query`` is an async callback
    """
    moves = {t.name: (lc, t) for lc in entity.lifecycles.values() for t in lc.transitions}
    if transition_name not in moves:
        raise ValueError(
            f"Entity '{entity.name}' has no transition {transition_name!r}; "
            f"its transitions are {', '.join(moves) or 'none'}"
        )
    return _decide(entity, record, *moves[transition_name], actor, query, reason)


def _decide(
    entity: EntityModel,
    record: dict[str, Any],
    lifecycle: StateLifecycle,
    transition: Transition,
    actor: Actor,
    query: QueryCallback | QueryService | None,
    reason: str | None = None,
) -> TransitionResult:
    """Check one move and make it: the one place that decides."""
    _ensure_registered()
    stored = copy.deepcopy(dict(record))  # validators of the app get to see it
    caller = {
        "user_context": UserContext(
            tenant_id=actor.tenant_id, user_id=actor.id, roles=list(actor.roles)
        ),
        "query_service": _query_service(query),
    }

    state = stored.get(lifecycle.field)
    if state not in transition.from_states:
        return _refused(transition, "wrong_state", _wrong_state(lifecycle, transition, state))

    acted_as, why_not = _acting_as(entity, stored, lifecycle, transition, actor, caller)
    if acted_as is None:
        error = ValidationError(message=why_not, code="NOT_ALLOWED")
        return _refused(transition, "not_allowed", error)

    errors = _check_guard(entity, stored, transition, caller)
    checked = _check_record(
        entity,
        {**stored, lifecycle.field: transition.to_state},
        Operation.UPDATE,
        original=stored,
        move=(lifecycle, transition),
        **caller,
    )
    errors += checked.errors
    if errors:
        return _refused(transition, "not_ready", *errors, warnings=checked.warnings)

    return TransitionResult(
        ok=True,
        warnings=checked.warnings,
        record=checked.record,
        log=TransitionLogEntry(
            entity=entity.name,
            record_id=stored.get(entity.primary_key),
            lifecycle=lifecycle.name,
            transition=transition.name,
            from_state=state,
            to_state=transition.to_state,
            actor_id=actor.id,
            actor_kind=actor.kind,
            acted_as=acted_as,
            tenant_id=actor.tenant_id,
            at=datetime.now(UTC).isoformat(),
            reason=reason,
        ),
        effects=list(transition.effects),
    )


def _refused(
    transition: Transition,
    refusal: Refusal,
    *errors: ValidationError,
    warnings: list[ValidationError] | None = None,
) -> TransitionResult:
    """A refusal; an error whose message turned out blank gets one that names the move."""
    fallback = f"'{transition.name}' isn't possible now"
    return TransitionResult(
        ok=False,
        refusal=refusal,
        errors=[e if e.message.strip() else replace(e, message=fallback) for e in errors],
        warnings=warnings or [],
    )


def _wrong_state(lifecycle: StateLifecycle, transition: Transition, state: Any) -> ValidationError:
    now = "it has no state" if state in (None, "") else f"it is '{state}'"
    return ValidationError(
        message=(
            f"'{transition.name}' needs a record that is "
            f"{' or '.join(repr(s) for s in transition.from_states)}, and {now}"
        ),
        code="WRONG_STATE",
        field=lifecycle.field,
    )


def _acting_as(
    entity: EntityModel,
    stored: dict[str, Any],
    lifecycle: StateLifecycle,
    transition: Transition,
    actor: Actor,
    caller: dict[str, Any],
) -> tuple[str | None, str]:
    """What the actor makes the move as, or None and the reason it may not."""
    if actor.kind not in transition.kinds:
        who = " or ".join(transition.kinds)
        return None, f"'{transition.name}' can be made by {who}, not by {actor.kind}"
    if actor.kind == "system":
        return "system", ""
    allowed = f"'{transition.name}' is only for {' or '.join(transition.by)}"
    # Without this, "ownerId == context.userId" holds when both are empty.
    if actor.id is None or actor.id == "":
        return None, f"{allowed}, and the {actor.kind} has no id"

    level = max((BASE_ROLES.index(r) for r in actor.roles if r in BASE_ROLES), default=-1)
    failed = []
    for name in transition.by:
        if name in BASE_ROLES:
            if level >= BASE_ROLES.index(name):
                return name, ""
            continue
        try:
            if rule_holds(lifecycle.actors[name], stored, stored, **caller):
                return name, ""
        except AsyncQueryCallbackError:
            raise
        except Exception as exc:  # it matches nobody, but another name still can
            # Why goes only to the log: it can quote a record the actor may not read.
            failed.append(f"the check for {name} couldn't run")
            logger.warning(
                "%s transition %s: %s: %s", entity.name, transition.name, failed[-1], exc
            )
    return None, "; ".join([allowed, *failed])


def _check_guard(
    entity: EntityModel, stored: dict[str, Any], transition: Transition, caller: dict[str, Any]
) -> list[ValidationError]:
    if transition.guard is None:
        return []
    try:
        if rule_holds(transition.guard, stored, stored, **caller):
            return []
    except AsyncQueryCallbackError:
        raise
    except Exception as exc:
        message = f"The guard of '{transition.name}' couldn't run: {exc}"
        return [ValidationError(message=message, code="EXPRESSION_ERROR")]
    message = create_message_interpolator(entity).interpolate(
        transition.message or "", stored, stored
    )
    return [ValidationError(message=message, code="GUARD_FAILED")]
