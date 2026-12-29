"""Permission checking for entity access."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from metaforge.validation import UserContext

if TYPE_CHECKING:
    from metaforge.metadata.loader import EntityModel, FieldDefinition, MetadataLoader


# Role hierarchy - higher number = more permissions
# Higher roles automatically have all permissions of lower roles
ROLE_HIERARCHY = {
    "readonly": 1,
    "user": 2,
    "manager": 3,
    "admin": 4,
}

# Global entities that require admin role for write operations
GLOBAL_ENTITIES = {"User", "Tenant", "TenantMembership"}


def _role_level(role: str | None) -> int:
    """Return numeric level for a role name, 0 if unknown/None."""
    return ROLE_HIERARCHY.get(role or "", 0)


def _user_role_level(user_context: UserContext | None) -> int:
    """Return the numeric role level for the current user."""
    if not user_context or not user_context.roles:
        return 0
    return _role_level(user_context.roles[0])


def can_access_entity(
    entity_name: str,
    entity_scope: str,
    operation: str,
    user_context: UserContext | None,
    auth_required: bool = True,
    entity_model: "EntityModel | None" = None,
) -> tuple[bool, str | None]:
    """Check if the user can perform an operation on an entity.

    Args:
        entity_name: Name of the entity
        entity_scope: "global" or "tenant"
        operation: "read", "create", "update", or "delete"
        user_context: The authenticated user context (None if unauthenticated)
        auth_required: Whether authentication is required (False allows unauthenticated access)
        entity_model: Optional entity model for per-entity permission overrides

    Returns:
        Tuple of (allowed, error_message). error_message is None if allowed.
    """
    # When auth is not required and no user context, allow access to non-global entities
    if not user_context:
        if not auth_required:
            # Allow unauthenticated access when auth is not configured
            if entity_scope != "global" and entity_name not in GLOBAL_ENTITIES:
                return True, None
        return False, "Authentication required"

    user_level = _user_role_level(user_context)

    # Handle global entities (User, Tenant, TenantMembership)
    if entity_scope == "global" or entity_name in GLOBAL_ENTITIES:
        if operation == "read":
            return True, None
        else:
            if user_level < ROLE_HIERARCHY["admin"]:
                return False, f"Admin role required to {operation} {entity_name}"
            return True, None

    # Handle tenant-scoped entities
    if not user_context.tenant_id:
        return False, "No active tenant. Please select a tenant."

    # Determine minimum role thresholds — use entity permissions if declared, else defaults
    perms = entity_model.permissions if entity_model else None
    thresholds: dict[str, str] = {
        "read": perms.read if perms else "readonly",
        "create": perms.create if perms else "user",
        "update": perms.update if perms else "user",
        "delete": perms.delete if perms else "manager",
    }

    required_role = thresholds.get(operation, "readonly")
    required_level = _role_level(required_role)

    if user_level < required_level:
        return False, f"{required_role.capitalize()} role or higher required to {operation} records"

    return True, None


def has_role_or_higher(user_context: UserContext | None, required_role: str) -> bool:
    """Check if user has the required role or a higher one.

    Args:
        user_context: The user context
        required_role: The minimum required role

    Returns:
        True if user has the required role or higher
    """
    if not user_context or not user_context.roles:
        return False

    user_role = user_context.roles[0]
    user_level = ROLE_HIERARCHY.get(user_role, 0)
    required_level = ROLE_HIERARCHY.get(required_role, 999)

    return user_level >= required_level


def get_effective_tenant_filter(
    entity_scope: str,
    user_context: UserContext | None,
) -> dict | None:
    """Get the tenant filter to apply to queries.

    For tenant-scoped entities, returns a filter to restrict
    results to the user's active tenant.

    Args:
        entity_scope: "global" or "tenant"
        user_context: The user context

    Returns:
        Filter dict to merge with query, or None for global entities
    """
    if entity_scope == "global":
        return None

    if not user_context or not user_context.tenant_id:
        # No tenant context - return impossible filter to prevent data leak
        return {"tenantId": {"eq": "__no_tenant__"}}

    return {"tenantId": {"eq": user_context.tenant_id}}


def get_field_access(
    field_def: "FieldDefinition",
    user_context: UserContext | None,
    entity_model: "EntityModel | None" = None,
) -> dict[str, bool]:
    """Return the effective read/write access for a field given the user's role.

    Args:
        field_def: The field definition
        user_context: The authenticated user context
        entity_model: Optional entity model for entity-level field policies

    Returns:
        {"read": bool, "write": bool}
    """
    user_level = _user_role_level(user_context)

    # Look up field policy: entity-level policies take precedence over field-level
    field_name = field_def.name
    field_policy = None

    if entity_model and entity_model.permissions:
        field_policy = entity_model.permissions.field_policies.get(field_name)

    if field_policy is None and field_def.permissions:
        field_policy = field_def.permissions

    if field_policy is None:
        # No policy — full access (subject to readOnly flag)
        return {
            "read": True,
            "write": not field_def.read_only and not field_def.primary_key,
        }

    can_read = user_level >= _role_level(field_policy.read)
    can_write = (
        can_read
        and not field_def.read_only
        and not field_def.primary_key
        and user_level >= _role_level(field_policy.write)
    )
    return {"read": can_read, "write": can_write}


def unreadable_fields(entity_model: EntityModel, user_context: UserContext | None) -> set[str]:
    """Names of the entity's fields the user's role cannot read."""
    policies = {f.name: f.permissions for f in entity_model.fields if f.permissions}
    if entity_model.permissions:  # entity-level policies win, as in get_field_access()
        policies.update(entity_model.permissions.field_policies)
    user_level = _user_role_level(user_context)
    return {name for name, policy in policies.items() if user_level < _role_level(policy.read)}


def readable_entity(entity_model: EntityModel, user_context: UserContext | None) -> EntityModel:
    """The entity as the user's role sees it: without the fields it cannot read.

    Check what a caller's query names against this, and a field they can't read
    is refused exactly as a field that doesn't exist. Build the tenant filter
    from the full entity, because ``tenantId`` can be one of the hidden fields.
    """
    hidden = unreadable_fields(entity_model, user_context)
    if not hidden:
        return entity_model
    return replace(entity_model, fields=[f for f in entity_model.fields if f.name not in hidden])


def readable_selection(
    fields: list[str] | None, entity_model: EntityModel, user_context: UserContext | None
) -> list[str] | None:
    """The fields a query asked for, less the ones the user's role cannot read.

    A selected field is left out of the result rather than refused (ADR-0010).
    When none are left the query reads every field, as with no selection, and
    readable_rows() empties the rows.
    """
    if not fields:
        return fields
    hidden = unreadable_fields(entity_model, user_context)
    return [name for name in fields if name not in hidden]


def apply_field_read_policy(
    record: dict,
    entity_model: "EntityModel | None",
    user_context: UserContext | None,
    metadata_loader: MetadataLoader | None = None,
) -> dict:
    """Strip fields the user cannot read from a record dict.

    Args:
        record: The raw record dict from the database
        entity_model: The entity model for field policy lookup
        user_context: The authenticated user context
        metadata_loader: Pass it for a record with hydrated relations. A display
            value is a field of the related entity, so that entity's policy
            decides whether the user can read it.

    Returns:
        A copy of the record with restricted fields removed
    """
    if entity_model is None:
        return record

    result = dict(record)
    for field_name in unreadable_fields(entity_model, user_context):
        result.pop(field_name, None)
        # Also strip any hydrated display value
        result.pop(f"{field_name}_display", None)

    if metadata_loader is not None:
        for field in entity_model.fields:
            related = metadata_loader.get_entity(field.relation.entity) if field.relation else None
            if related and field.relation.display_field in unreadable_fields(related, user_context):
                result.pop(f"{field.name}_display", None)

    return result


def readable_rows(
    rows: list[dict],
    fields: list[str] | None,
    entity_model: EntityModel,
    user_context: UserContext | None,
    metadata_loader: MetadataLoader,
) -> list[dict]:
    """A query's hydrated rows without what the user's role cannot read.

    ``fields`` is the caller's own selection. If they can read none of it, each
    row is empty, so the count and the pages still add up.
    """
    if fields and not readable_selection(fields, entity_model, user_context):
        return [{} for _ in rows]
    return [
        apply_field_read_policy(row, entity_model, user_context, metadata_loader) for row in rows
    ]


def acknowledged_content(
    shown: dict[str, Any],
    supplied: dict[str, Any],
    stored: dict[str, Any] | None,
    entity_model: EntityModel,
    user_context: UserContext | None,
) -> dict[str, Any]:
    """What a warning token covers: the record shown, and the hidden values behind it.

    Hidden values are the ones the caller sent and the ones already stored. Those
    the server fills in follow from these, the caller and the clock, so they are
    left out: a timestamp differs each time. Sent and stored values are kept
    apart, so sending the right guess at a stored value still changes the content.

    Args:
        shown: The processed record, after the read policy
        supplied: The caller's data, after any write policy
        stored: The record before an update, None on create
    """
    hidden = unreadable_fields(entity_model, user_context)
    if not hidden:
        return shown
    return {
        "shown": shown,
        "supplied": {k: v for k, v in supplied.items() if k in hidden},
        "stored": {k: v for k, v in (stored or {}).items() if k in hidden},
        "caller": [user_context.user_id, user_context.tenant_id, user_context.roles]
        if user_context
        else None,
    }


def apply_field_write_policy(
    data: dict,
    entity_model: "EntityModel | None",
    user_context: UserContext | None,
) -> dict:
    """Strip fields the user cannot write from an incoming payload.

    Args:
        data: The write payload from the client
        entity_model: The entity model for field policy lookup
        user_context: The authenticated user context

    Returns:
        A copy of the data with write-restricted fields removed
    """
    if entity_model is None:
        return data

    perms = entity_model.permissions
    if perms is None or not perms.field_policies:
        return data

    user_level = _user_role_level(user_context)
    result = dict(data)

    for field_name, policy in perms.field_policies.items():
        # Cannot write if below write threshold OR below read threshold
        if user_level < _role_level(policy.read) or user_level < _role_level(policy.write):
            result.pop(field_name, None)

    return result
