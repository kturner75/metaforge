"""Synchronous, database-free record validation for host applications (ADR-0015).

``validate_record`` runs the same steps as the server's save path (defaults,
auto fields, field rules, metadata validators, message interpolation) without
an event loop, a ``PersistenceAdapter`` or the server stack::

    from metaforge.metadata.loader import MetadataLoader
    from metaforge.validation import validate_record

    loader = MetadataLoader(entities_dir="schema")
    loader.load_all()
    result = validate_record(loader.get_entity("Vendor"), {"name": "Acme"})
    if not result.valid:
        for error in result.errors:
            print(error.field, error.message)

Validators that need data (``unique``, ``referenceExists``, ``noActiveChildren``,
``sameOwnerParent``, ``noHierarchyLoop``) call the host's ``query`` callback.
Without one they are skipped, logged as a warning and listed in
``RecordValidation.skipped``; they never fail the record.

A rule that calls ``count()``, ``exists()`` or ``lookup()`` uses the same callback.
Its answer can't be guessed, so when such a call can't run, for want of a callback
or for any other reason, the record isn't valid and ``errors`` says why.

A field that a lifecycle controls (MF-ADR-0023) starts in the initial state and is
only changed by ``apply_transition`` (``validation/transitions.py``), so here a
changed one is an error. Both run the same steps, in ``_check_record``.

Why it is sync without ``asyncio.run``: the validators are coroutines, but none
of them awaits anything except the query service, and here the query service
answers right away. So each coroutine finishes on its first step and is driven
by hand. That works inside a host's running event loop too (a FastAPI
handler), where ``asyncio.run`` would refuse.
"""

from __future__ import annotations

import copy
import inspect
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from metaforge.metadata.lifecycles import StateLifecycle, Transition
from metaforge.metadata.loader import EntityModel, ValidatorConfig
from metaforge.validation.expressions.builtins import register_all_builtins
from metaforge.validation.expressions.evaluator import QueryFunctionError, run_without_waiting
from metaforge.validation.integration import (
    create_message_interpolator,
    get_auto_fields,
    get_default_definitions,
    get_relation_validators,
    get_static_defaults,
    validator_config_to_definition,
)
from metaforge.validation.registry import ValidatorRegistry
from metaforge.validation.services import (
    DefaultDefinition,
    DefaultingService,
    refused_by_default,
)
from metaforge.validation.types import (
    AsyncQueryCallbackError,
    Operation,
    QueryService,
    Severity,
    UserContext,
    ValidationContext,
    ValidationError,
    ValidationResult,
    ValidatorDefinition,
)
from metaforge.validation.validators import register_canned_validators
from metaforge.validation.validators.field_constraints import generate_field_validators

logger = logging.getLogger(__name__)

QueryCallback = Callable[[str, dict[str, Any], "str | None"], Sequence[dict[str, Any]]]
"""``query(entity, filter, tenant_id) -> matching records``.

``filter`` is MetaForge's validation filter, for example
``{"and": [{"field": "email", "op": "eq", "value": "a@b.co"},
{"field": "id", "op": "neq", "value": "VEN-1"}]}``. Ops used by the canned
validators are ``eq`` and ``neq``. ``tenant_id`` is set when a
validator is tenant-scoped and a ``user_context`` was given.

For ``count()``, ``exists()`` and ``lookup()`` in a rule, ``op`` is always ``eq``,
an empty ``and`` list asks for every record, dates come as ISO text, and
``tenant_id`` is the caller's tenant whatever the entity. Return only records that
tenant can reach, each with the field that ``lookup()`` asks for, and raise for an
entity or field you don't have: the rule then counts as one that couldn't run.
The callback isn't told which field ``lookup()`` asks for, so one the entity doesn't
have is refused as soon as a record matches, and gives null when none does. The
server compares a text such as ``"5"`` as a number for a number field.
"""


@dataclass(frozen=True)
class SkippedValidator:
    """A validator that did not run, and why."""

    type: str
    field: str | None
    reason: str


@dataclass
class RecordValidation:
    """Outcome of ``validate_record``.

    ``record`` is the input with defaults and auto fields applied. ``validation``
    holds errors (block the save) and warnings (need acknowledgment), with
    messages interpolated. ``skipped`` lists validators that could not run.
    """

    record: dict[str, Any]
    validation: ValidationResult
    skipped: list[SkippedValidator] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return self.validation.valid

    @property
    def errors(self) -> list[ValidationError]:
        return self.validation.errors

    @property
    def warnings(self) -> list[ValidationError]:
        return self.validation.warnings


class _QueryUnavailable(Exception):
    """Raised by the stand-in query service when the host gave no callback."""


class _CallbackQueryService:
    """Adapts a plain ``query`` callback to the async QueryService protocol."""

    def __init__(self, query: QueryCallback | None):
        self._query = query

    async def query(
        self, entity: str, filter: dict[str, Any], tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        if self._query is None:
            raise _QueryUnavailable(f"no query callback was given to read {entity} records")
        rows = self._query(entity, filter, tenant_id)
        if inspect.isawaitable(rows):
            if inspect.iscoroutine(rows):
                rows.close()
            raise AsyncQueryCallbackError(
                "validate_record's query callback must be a plain function, "
                "not async; use EntityLifecycle for async data access"
            )
        return list(rows)

    async def exists(
        self, entity: str, filter: dict[str, Any], tenant_id: str | None = None
    ) -> bool:
        return len(await self.query(entity, filter, tenant_id)) > 0

    async def count(self, entity: str, filter: dict[str, Any], tenant_id: str | None = None) -> int:
        return len(await self.query(entity, filter, tenant_id))


def _query_service(query: QueryCallback | QueryService | None) -> QueryService:
    """A callback, or none, as a query service; a service is used as it is."""
    return _CallbackQueryService(query) if query is None or callable(query) else query


def _definition_field(definition: ValidatorDefinition | ValidatorConfig) -> str | None:
    params = definition.params or {}
    if params.get("field"):
        return params["field"]
    fields = params.get("fields")
    if isinstance(fields, str):
        return fields
    if isinstance(fields, list) and fields:
        return fields[0]
    return None


def _ensure_registered() -> None:
    # Both are idempotent; hosts should not need a startup hook to validate.
    register_all_builtins()
    register_canned_validators()


def validate_record(
    entity: EntityModel,
    record: dict[str, Any],
    operation: Operation | str = Operation.CREATE,
    query: QueryCallback | QueryService | None = None,
    *,
    original: dict[str, Any] | None = None,
    user_context: UserContext | None = None,
) -> RecordValidation:
    """Apply defaults and auto fields to ``record`` and validate it.

    A field that a lifecycle controls gets the initial state on a create and must be
    in it, and an update can't change it. Only ``apply_transition`` does. What that
    returns is already validated: save it, and don't pass it through here again.

    Args:
        entity: The entity's metadata (``MetadataLoader.get_entity``).
        record: Field values. Not modified; the prepared copy is returned.
        operation: ``"create"``, ``"update"`` or ``"delete"`` (or ``Operation``).
            For an update, pass the full merged record and the stored one as
            ``original``, as the server does.
        query: Optional sync callback for data-dependent validators and rules. See
            ``QueryCallback``. Without it those validators are skipped, and a rule
            that calls ``count()``, ``exists()`` or ``lookup()`` is an error. Or a
            ``QueryService`` that answers right away, such as the server's
            ``AdapterQueryService``.
        original: The stored record, for updates (``original.x`` in rules,
            ``immutable`` validators). Needed when the entity has lifecycles.
        user_context: Tenant and user, for tenant-scoped checks and for rules
            that read ``context.userId``, ``context.tenantId`` or ``context.roles``.

    Returns:
        ``RecordValidation`` with the prepared record, errors, warnings and
        any skipped validators.
    """
    op = operation if isinstance(operation, Operation) else Operation(operation)
    return _check_record(
        entity, record, op, _query_service(query), original=original, user_context=user_context
    )


def _check_record(
    entity: EntityModel,
    record: dict[str, Any],
    op: Operation,
    query_service: QueryService,
    *,
    original: dict[str, Any] | None,
    user_context: UserContext | None,
    move: tuple[StateLifecycle, Transition] | None = None,
) -> RecordValidation:
    """The steps of ``validate_record``, which a lifecycle move shares.

    With ``move``, ``record`` is the stored record in its new state. The move's own
    validators then run first, and no validator is skipped: one that can't run is
    an error.
    """
    _ensure_registered()
    ctx = ValidationContext(
        entity_name=entity.name,
        record=dict(record),
        operation=op,
        user_context=user_context,
        original_record=original,
    )

    # Phase 1: defaults and auto fields (same order as EntityLifecycle.prepare)
    defaulting = DefaultingService(user_context, query_service)
    initial_states = [
        DefaultDefinition(field=lifecycle.field, value=lifecycle.initial, on=[Operation.CREATE])
        for lifecycle in entity.lifecycles.values()
    ]
    defaults = get_static_defaults(entity) + initial_states + get_default_definitions(entity)
    try:
        prepared = defaulting.apply_defaults(ctx.record, defaults, op, original)
    except QueryFunctionError as exc:
        return RecordValidation(record=ctx.record, validation=refused_by_default(ctx, exc))
    prepared = defaulting.apply_auto_fields(prepared, op, get_auto_fields(entity))
    ctx.record = prepared

    found: list[ValidationError] = []
    skipped: list[SkippedValidator] = []

    if move is not None:
        found.extend(_run_validators(move[1].validators, ctx, query_service, None))

    found.extend(_check_states(entity, ctx, move))

    # Layer 0: field rules (required, formats, bounds, picklist values)
    for validator in generate_field_validators(entity.fields):
        try:
            found.extend(run_without_waiting(validator.validate(ctx, query_service)))
        except Exception as exc:  # mirror ValidationService: report, don't raise
            found.append(
                ValidationError(
                    message=f"Field validator error: {exc}",
                    code="FIELD_VALIDATOR_ERROR",
                    severity=Severity.ERROR,
                )
            )

    # Layers 1 and 2: metadata validators plus auto-generated relation checks
    validators = [*entity.validators, *get_relation_validators(entity)]
    found.extend(_run_validators(validators, ctx, query_service, skipped if move is None else None))

    interpolator = create_message_interpolator(entity)

    def interpolated(e: ValidationError) -> ValidationError:
        return ValidationError(
            message=interpolator.interpolate(e.message, prepared, original),
            code=e.code,
            field=e.field,
            severity=e.severity,
        )

    errors = [interpolated(e) for e in found if e.severity == Severity.ERROR]
    warnings = [interpolated(e) for e in found if e.severity == Severity.WARNING]
    return RecordValidation(
        record=prepared,
        validation=ValidationResult(valid=not errors, errors=errors, warnings=warnings),
        skipped=skipped,
    )


def _check_states(
    entity: EntityModel,
    ctx: ValidationContext,
    move: tuple[StateLifecycle, Transition] | None,
) -> list[ValidationError]:
    """Errors for lifecycle fields that aren't in the state this save may leave them in."""
    errors: list[ValidationError] = []

    def refuse(field_name: str, code: str, reason: str) -> None:
        message = f"{{{field_name}:label}} {reason}"
        errors.append(ValidationError(message=message, code=code, field=field_name))

    for lifecycle in entity.lifecycles.values():
        value = ctx.record.get(lifecycle.field)
        if ctx.operation == Operation.CREATE:
            if value != lifecycle.initial:
                reason = f"must be '{lifecycle.initial}' on a new record"
                refuse(lifecycle.field, "INITIAL_STATE_REQUIRED", reason)
        elif ctx.operation == Operation.UPDATE:
            if move is not None and move[0].name == lifecycle.name:
                expected = move[1].to_state
            elif ctx.original_record is None:
                reason = (
                    "changes only through a transition, and without the stored record "
                    "(original) it isn't known whether it changed"
                )
                refuse(lifecycle.field, "STATE_CHANGE_REFUSED", reason)
                continue
            else:
                expected = ctx.original_record.get(lifecycle.field)
            if value != expected and not (value in (None, "") and expected in (None, "")):
                reason = "changes only through a transition"
                refuse(lifecycle.field, "STATE_CHANGE_REFUSED", reason)
    return errors


def _run_validators(
    validators: Sequence[ValidatorConfig | ValidatorDefinition],
    ctx: ValidationContext,
    query_service: QueryService,
    skipped: list[SkippedValidator] | None,
) -> list[ValidationError]:
    """What the validators that apply to this operation find.

    One that isn't registered, or needs a query callback nobody gave, is added to
    ``skipped``. Where that is None, as for a move, whatever keeps a validator from
    running is an error that names it.
    """
    found: list[ValidationError] = []
    for config in validators:
        step = "read"
        try:
            definition = (
                config
                if isinstance(config, ValidatorDefinition)
                else validator_config_to_definition(config)
            )
            if ctx.operation not in definition.on:
                continue
            step = "create"
            # A copy, because a factory of the app may change what it gets
            own = replace(definition, params=copy.deepcopy(definition.params))
            validator = ValidatorRegistry.create(own)
            step = "run"
            found.extend(run_without_waiting(validator.validate(ctx, query_service)))
        except AsyncQueryCallbackError:
            raise  # a misused callback is the host's bug, not a validation result
        except Exception as exc:
            if skipped is None:
                registered = ValidatorRegistry.is_registered(config.type)
                reason = (str(exc) or type(exc).__name__) if registered else "it isn't registered"
                found.append(
                    ValidationError(
                        message=f"Validator '{config.type}' couldn't run: {reason}",
                        code="VALIDATOR_ERROR",
                        field=_definition_field(config),
                    )
                )
            elif step == "run" and isinstance(exc, _QueryUnavailable):
                skip = SkippedValidator(
                    type=config.type,
                    field=_definition_field(config),
                    reason="needs data; no query callback given",
                )
                logger.warning(
                    "Skipped %s validator on %s.%s: %s",
                    skip.type,
                    ctx.entity_name,
                    skip.field,
                    skip.reason,
                )
                skipped.append(skip)
            elif step == "run":
                found.append(
                    ValidationError(
                        message=f"Validator error: {exc}",
                        code="VALIDATOR_ERROR",
                        severity=Severity.ERROR,
                    )
                )
            elif step == "create" and isinstance(exc, ValueError):
                skipped.append(
                    SkippedValidator(
                        type=config.type,
                        field=_definition_field(config),
                        reason="validator type is not registered",
                    )
                )
            else:
                raise
    return found
