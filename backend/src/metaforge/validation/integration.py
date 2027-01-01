"""Integration between metadata loader and validation system.

This module bridges the gap between:
- Metadata loader types (ValidatorConfig, DefaultConfig)
- Validation system types (ValidatorDefinition, DefaultDefinition)
- Persistence layer (PersistenceAdapter)
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from metaforge.metadata.loader import (
    DefaultConfig,
    EntityModel,
    FieldDefinition,
    HookConfig,
    ValidatorConfig,
)
from metaforge.validation.services import (
    DefaultDefinition,
    DefaultingService,
    DefaultPolicy,
    EntityLifecycle,
    MessageInterpolator,
    ValidationService,
)
from metaforge.validation.types import (
    Operation,
    QueryService,
    Severity,
    UserContext,
    ValidationContext,
    ValidatorDefinition,
)
from metaforge.validation.validators.field_constraints import (
    FieldConstraintValidator,
    generate_field_validators,
)

if TYPE_CHECKING:
    # Persistence is server-side (ADR-0015); hooks.types imports
    # metaforge.validation, so importing it here at load time would be circular.
    from metaforge.hooks.types import HookDefinition
    from metaforge.persistence.adapter import PersistenceAdapter


# =============================================================================
# Type Converters
# =============================================================================


def validator_config_to_definition(config: ValidatorConfig) -> ValidatorDefinition:
    """Convert metadata ValidatorConfig to validation ValidatorDefinition."""
    return ValidatorDefinition(
        type=config.type,
        params=config.params,
        message=config.message,
        code=config.code,
        severity=Severity(config.severity),
        on=[Operation(op) for op in config.on],
        when=config.when,
    )


def default_config_to_definition(config: DefaultConfig) -> DefaultDefinition:
    """Convert metadata DefaultConfig to validation DefaultDefinition."""
    return DefaultDefinition(
        field=config.field,
        value=config.value,
        expression=config.expression,
        policy=DefaultPolicy(config.policy),
        when=config.when,
        on=[Operation(op) for op in config.on],
    )


def hook_config_to_definition(config: HookConfig) -> HookDefinition:
    """Convert metadata HookConfig to HookDefinition."""
    from metaforge.hooks.types import HookDefinition

    return HookDefinition(
        name=config.name,
        on=[Operation(op) for op in config.on],
        when=config.when,
        description=config.description,
    )


def get_auto_fields(entity: EntityModel) -> dict[str, str]:
    """Extract auto-populated field definitions from entity metadata."""
    auto_fields: dict[str, str] = {}
    for field in entity.fields:
        if field.auto:
            auto_fields[field.name] = field.auto
    return auto_fields


def get_field_labels(entity: EntityModel) -> dict[str, str]:
    """Extract field labels for message interpolation."""
    return {f.name: f.display_name for f in entity.fields}


def get_field_options(entity: EntityModel) -> dict[str, list[dict[str, str]]]:
    """Extract picklist options for message interpolation."""
    options: dict[str, list[dict[str, str]]] = {}
    for field in entity.fields:
        if field.options:
            options[field.name] = field.options
    return options


def get_validator_definitions(entity: EntityModel) -> list[ValidatorDefinition]:
    """Validator definitions declared in an entity's metadata."""
    return [validator_config_to_definition(v) for v in entity.validators]


def get_default_definitions(entity: EntityModel) -> list[DefaultDefinition]:
    """Default definitions declared in an entity's metadata."""
    return [default_config_to_definition(d) for d in entity.defaults]


def get_static_defaults(entity: EntityModel) -> list[DefaultDefinition]:
    """Static defaults from field definitions (applied on create only)."""
    defaults: list[DefaultDefinition] = []
    for field in entity.fields:
        if field.default is not None and not field.auto:
            defaults.append(
                DefaultDefinition(
                    field=field.name,
                    value=field.default,
                    policy=DefaultPolicy.DEFAULT,
                    on=[Operation.CREATE],
                )
            )
    return defaults


def get_relation_validators(entity: EntityModel) -> list[ValidatorDefinition]:
    """Auto-generated checks for relation fields.

    Every relation gets a ``referenceExists`` check. A relation to the entity's
    own type with ``onDelete: cascade`` is a hierarchy (a record sits under
    another of its kind), and also gets ``sameOwnerParent`` (the parent has the
    same owner, where an owner is any other cascade link) and
    ``noHierarchyLoop`` (a record never sits under itself).
    """
    validators: list[ValidatorDefinition] = []
    for field in entity.fields:
        if field.type == "relation" and field.relation:
            validators.append(
                ValidatorDefinition(
                    type="referenceExists",
                    params={
                        "field": field.name,
                        "entity": field.relation.entity,
                    },
                    message=f"Referenced {field.relation.entity} not found",
                    code="REFERENCE_NOT_FOUND",
                    severity=Severity.ERROR,
                    on=[Operation.CREATE, Operation.UPDATE],
                )
            )
    validators.extend(get_hierarchy_validators(entity))
    return validators


def _is_hierarchy(entity: EntityModel, field: FieldDefinition) -> bool:
    return (
        field.type == "relation"
        and field.relation is not None
        and field.relation.entity == entity.name
        and field.relation.on_delete == "cascade"
    )


def get_hierarchy_validators(entity: EntityModel) -> list[ValidatorDefinition]:
    """Record rules for a type that can sit under another of its kind."""
    owners = [
        f
        for f in entity.fields
        if f.type == "relation"
        and f.relation is not None
        and f.relation.on_delete == "cascade"
        and f.relation.entity != entity.name
    ]
    one = entity.display_name
    many = entity.plural_name
    validators: list[ValidatorDefinition] = []
    for field in entity.fields:
        if not _is_hierarchy(entity, field):
            continue
        if owners:
            owner_names = " and ".join(f.display_name for f in owners)
            validators.append(
                ValidatorDefinition(
                    type="sameOwnerParent",
                    params={
                        "field": field.name,
                        "entity": entity.name,
                        "ownerFields": [f.name for f in owners],
                        "pkField": entity.primary_key,
                    },
                    message=f"A {one} can only sit under a {one} with the same {owner_names}",
                    code="PARENT_OWNER_MISMATCH",
                    severity=Severity.ERROR,
                    on=[Operation.CREATE, Operation.UPDATE],
                )
            )
        validators.append(
            ValidatorDefinition(
                type="noHierarchyLoop",
                params={
                    "field": field.name,
                    "entity": entity.name,
                    "pkField": entity.primary_key,
                },
                message=f"A {one} can't sit under itself or one of the {many} under it",
                code="HIERARCHY_LOOP",
                severity=Severity.ERROR,
                on=[Operation.CREATE, Operation.UPDATE],
            )
        )
    return validators


def create_message_interpolator(
    entity: EntityModel, hidden_fields: Collection[str] = ()
) -> MessageInterpolator:
    """Message interpolator that knows an entity's field labels and options."""
    return MessageInterpolator(
        field_labels=get_field_labels(entity),
        field_options=get_field_options(entity),
        hidden_fields=hidden_fields,
    )


# =============================================================================
# QueryService Implementation
# =============================================================================


class AdapterQueryService:
    """QueryService implementation that wraps a PersistenceAdapter.

    This allows validators to query the database for uniqueness checks,
    reference validation, etc. Rules that call count(), exists() or lookup() have
    their own way in, ``query_for_rule()``, which follows the reach of lists.
    """

    def __init__(self, adapter: PersistenceAdapter, metadata_loader: Any):
        self.adapter = adapter
        self.metadata_loader = metadata_loader

    async def query(
        self,
        entity: str,
        filter: dict[str, Any],
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query records matching the filter."""
        entity_model = self.metadata_loader.get_entity(entity)
        if not entity_model:
            return []

        # Convert validation filter format to persistence filter format
        persistence_filter = self._convert_filter(filter, tenant_id, entity_model)

        result = self.adapter.query(
            entity_model,
            filter=persistence_filter,
        )
        return result.get("data", [])

    async def exists(
        self,
        entity: str,
        filter: dict[str, Any],
        tenant_id: str | None = None,
    ) -> bool:
        """Check if any record matches the filter."""
        results = await self.query(entity, filter, tenant_id)
        return len(results) > 0

    async def count(
        self,
        entity: str,
        filter: dict[str, Any],
        tenant_id: str | None = None,
    ) -> int:
        """Count records matching the filter."""
        results = await self.query(entity, filter, tenant_id)
        return len(results)

    def check_rule_names(self, entity: str, fields: Collection[str]) -> None:
        """Raise if a rule names an entity or a field that doesn't exist."""
        from metaforge.persistence.filters import check_field

        model = self.metadata_loader.get_entity(entity)
        if model is None:
            raise ValueError(f"Unknown entity '{entity}'")
        for name in fields:
            check_field(model, name, "a rule")

    async def query_for_rule(
        self, entity: str, filter: dict[str, Any], tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        """The records a rule's count(), exists() or lookup() is about.

        They are the ones a list shows to the tenant, whatever the caller's role may
        read. Call ``check_rule_names()`` first.
        """
        from metaforge.persistence.filters import value_to_compare, with_tenant_filter

        model = self.metadata_loader.get_entity(entity)
        conditions = [
            {
                "field": condition["field"],
                "operator": condition["op"],
                "value": value_to_compare(model, condition["field"], condition["value"]),
            }
            for condition in filter["and"]
        ]
        reach = with_tenant_filter(model, tenant_id, {"conditions": conditions})
        return self.adapter.query(model, filter=reach)["data"]

    async def link_in_reach(
        self,
        ctx: ValidationContext,
        field: str,
        entity: str | None = None,
        key: str = "id",
    ) -> bool:
        """Whether the record a link names is one the caller's tenant can reach.

        Reach is the rule lists follow, with_tenant_filter(). Only a new or changed
        link is held to it, so a record can still be edited around a link stored
        earlier. Without a caller there is no tenant to check.

        Args:
            entity: What the field links to; from the metadata if not given, where
                a field that isn't a relation is always in reach
            key: The linked entity's field that holds the link's value
        """
        from metaforge.persistence.filters import with_tenant_filter

        value = ctx.record.get(field)
        stored = ctx.original_record.get(field) if ctx.original_record else None
        if value is None or value == stored:
            return True
        if ctx.user_context is None or ctx.operation == Operation.DELETE:
            return True
        if entity is None:
            saved = self.metadata_loader.get_entity(ctx.entity_name)
            relations = {f.name: f.relation.entity for f in saved.fields if f.relation}
            entity = relations.get(field)
        linked = self.metadata_loader.get_entity(entity) if entity else None
        if linked is None:
            return True
        named = {"conditions": [{"field": key, "operator": "eq", "value": value}]}
        reach = with_tenant_filter(linked, ctx.user_context.tenant_id, named)
        return bool(self.adapter.query(linked, filter=reach, limit=1)["data"])

    def _convert_filter(
        self,
        filter: dict[str, Any],
        tenant_id: str | None,
        entity_model: EntityModel,
    ) -> dict[str, Any] | None:
        """Convert validation filter format to persistence filter format.

        Validation format: {"and": [{"field": "x", "op": "eq", "value": "y"}]}
        Persistence format: {"operator": "and", "conditions": [...]}
        """
        if not filter:
            return None

        conditions: list[dict[str, Any]] = []

        # Handle "and" filter
        if "and" in filter:
            for cond in filter["and"]:
                conditions.append({
                    "field": cond.get("field"),
                    "operator": cond.get("op"),
                    "value": cond.get("value"),
                })

        # Add tenant filter if entity is tenant-scoped
        if tenant_id and entity_model.scope == "tenant":
            # Check if entity has a tenantId field
            has_tenant_field = any(f.name == "tenantId" for f in entity_model.fields)
            if has_tenant_field:
                conditions.append({
                    "field": "tenantId",
                    "operator": "eq",
                    "value": tenant_id,
                })

        if not conditions:
            return None

        return {
            "operator": "and",
            "conditions": conditions,
        }


# =============================================================================
# Entity Lifecycle Factory
# =============================================================================


class EntityLifecycleFactory:
    """Factory for creating EntityLifecycle instances with proper configuration."""

    def __init__(
        self,
        adapter: PersistenceAdapter,
        metadata_loader: Any,
        secret_key: str | None = None,
    ):
        self.adapter = adapter
        self.metadata_loader = metadata_loader
        self.secret_key = secret_key
        self._query_service = AdapterQueryService(adapter, metadata_loader)

    @property
    def query_service(self) -> AdapterQueryService:
        """Reads records where this factory's entities are saved, for rules in hooks."""
        return self._query_service

    def create_lifecycle(
        self,
        entity: EntityModel,
        user_context: UserContext | None = None,
        hidden_fields: Collection[str] = (),
    ) -> EntityLifecycle:
        """Create an EntityLifecycle configured for the given entity.

        Validation reads every field. ``hidden_fields`` are only left out of the
        messages, for a user whose role can't read them.
        """
        interpolator = create_message_interpolator(entity, hidden_fields)

        # Create services
        defaulting_service = DefaultingService(user_context, self._query_service)
        validation_service = ValidationService(self._query_service)

        return EntityLifecycle(
            defaulting_service=defaulting_service,
            validation_service=validation_service,
            message_interpolator=interpolator,
        )

    def get_validators(self, entity: EntityModel) -> list[ValidatorDefinition]:
        """Get validator definitions for an entity."""
        return get_validator_definitions(entity)

    def get_defaults(self, entity: EntityModel) -> list[DefaultDefinition]:
        """Get default definitions for an entity."""
        return get_default_definitions(entity)

    def get_auto_fields(self, entity: EntityModel) -> dict[str, str]:
        """Get auto-populated field definitions."""
        return get_auto_fields(entity)

    def get_static_defaults(self, entity: EntityModel) -> list[DefaultDefinition]:
        """Get static defaults from field definitions."""
        return get_static_defaults(entity)

    def get_field_validators(
        self, entity: EntityModel
    ) -> list[FieldConstraintValidator]:
        """Get field constraint validators from field definitions.

        These validators (Layer 0) automatically enforce:
        - required fields
        - type-specific formats (email, phone, url)
        - numeric bounds (min/max)
        - string length (minLength/maxLength)
        - custom patterns
        - picklist valid values
        """
        return generate_field_validators(entity.fields)

    def get_relation_validators(
        self, entity: EntityModel
    ) -> list[ValidatorDefinition]:
        """Auto-generate FK validators for relation fields.

        For each relation field, generates a referenceExists validator
        to ensure the referenced entity exists.
        """
        return get_relation_validators(entity)

    def get_hook_definitions(
        self, entity: EntityModel, hook_point: str
    ) -> list[HookDefinition]:
        """Get hook definitions for an entity at a specific hook point.

        Args:
            entity: The entity model
            hook_point: One of beforeSave, afterSave, afterCommit, beforeDelete

        Returns:
            List of HookDefinition for the given hook point (empty if none declared)
        """
        hook_configs = entity.hooks.get(hook_point, [])
        return [hook_config_to_definition(h) for h in hook_configs]


# Backward-compat alias
SQLiteQueryService = AdapterQueryService
