"""Permission checking for entity access."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from metaforge.metadata.loader import account_entity
from metaforge.validation import UserContext
from metaforge.validation.expressions.functions import QUERY_FUNCTIONS
from metaforge.validation.expressions.lexer import LexerError
from metaforge.validation.expressions.parser import (
    ASTNode,
    FunctionCall,
    Identifier,
    ParseError,
    parse,
)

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

# The only fields a role below admin reads of these entities, whatever the metadata says
READABLE_BELOW_ADMIN = {"User": {"id", "name"}, "TenantMembership": set()}

# Fields nobody sees or sets through the API or the MCP tools, whatever their role
# or the field policies in the metadata. The server itself still can: sign-in,
# registration and password changes use the database adapter directly.
SECRET_FIELDS = {"User": {"passwordHash"}}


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
    account = account_entity(entity_name)

    # When auth is not required and no user context, allow access to non-global entities
    if not user_context:
        if not auth_required:
            # Allow unauthenticated access when auth is not configured
            if entity_scope != "global" and not account:
                return True, None
        return False, "Authentication required"

    user_level = _user_role_level(user_context)

    # Handle User, Tenant and TenantMembership: only within the active tenant
    if account:
        if not user_context.tenant_id:
            return False, "No active tenant. Please select a tenant."
        if entity_model and entity_model.primary_key != "id":
            return False, f"{entity_name} needs 'id' as its primary key"  # it's how they link
        if account == "Tenant" and operation == "create":
            return False, "Tenants can't be created here"
        if operation == "read" and account != "TenantMembership":
            return True, None
        if user_level < ROLE_HIERARCHY["admin"]:
            return False, f"Admin role required to {operation} {entity_name}"
        return True, None

    # Handle other global entities
    if entity_scope == "global":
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


def _names_in(text: str) -> set[str]:
    """The names a piece of metadata refers to, as a database compares them.

    Case, quotes and a schema prefix don't matter: ``user``, ``"user"`` and
    ``main.user`` can all be the same table, so each of them gives ``user``.
    """
    return set(re.findall(r"\w+", text.lower()))


def secret_fields(entity_model: EntityModel) -> set[str]:
    """Names of the entity's fields that no role may see or set.

    Another entity can be stored in the same table under a different spelling of
    its name, so any name that refers to the table counts, and likewise for a
    column. A secret counts even if the entity doesn't declare it, because a
    record holds every column of its table.
    """
    tables = _names_in(entity_model.name)
    names = {
        secret
        for entity_name, secrets in SECRET_FIELDS.items()
        if entity_name.lower() in tables
        for secret in secrets
    }
    if not names:
        return names
    columns = {name.lower() for name in names}
    return names | {f.name for f in entity_model.fields if columns & _names_in(f.name)}


def _only_readable(entity_model: EntityModel, user_context: UserContext | None) -> set[str] | None:
    """The only columns the user's role can read; None if the field policies decide."""
    if _user_role_level(user_context) >= ROLE_HIERARCHY["admin"]:
        return None
    return READABLE_BELOW_ADMIN.get(account_entity(entity_model.name) or "")


def without_secret_fields(data: dict, entity_model: EntityModel) -> dict:
    """What a caller sent, less the fields no role may set."""
    secrets = secret_fields(entity_model)
    return {name: value for name, value in data.items() if name not in secrets}


def without_primary_key(data: dict, entity_model: EntityModel) -> dict:
    """What a caller sent for an update, less the primary key.

    The record being updated is the one the caller named, never one in the data.
    Merged over the stored record, this keeps the stored key.
    """
    return {name: value for name, value in data.items() if name != entity_model.primary_key}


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
    if entity_model:
        only = _only_readable(entity_model, user_context)
        if field_def.name in secret_fields(entity_model) or (
            only is not None and field_def.name not in only
        ):
            return {"read": False, "write": False}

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
    hidden = {name for name, policy in policies.items() if user_level < _role_level(policy.read)}
    only = _only_readable(entity_model, user_context)
    if only is not None:
        hidden |= {f.name for f in entity_model.fields if f.name not in only}
    return hidden | secret_fields(entity_model)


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
            value is a field of the related entity, so that entity's permissions
            and field policies decide whether the user can read it.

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
    only = _only_readable(entity_model, user_context)
    if only is not None:  # a record can hold columns the entity doesn't declare
        result = {name: value for name, value in result.items() if name in only}

    if metadata_loader is not None:
        for field in entity_model.fields:
            related = metadata_loader.get_entity(field.relation.entity) if field.relation else None
            if related is None:
                continue
            if user_context is not None:  # without a caller there is no role to check
                may_read, _ = can_access_entity(
                    related.name, related.scope, "read", user_context, entity_model=related
                )
                if not may_read:
                    result.pop(f"{field.name}_display", None)
                    continue
            # Any case, as in the database; and nothing that isn't one of its fields
            readable = {f.name.lower() for f in readable_entity(related, user_context).fields}
            if field.relation.display_field.lower() not in readable:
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


def hidden_content(
    processed: dict[str, Any],
    submitted: dict[str, Any],
    supplied: dict[str, Any],
    entity_model: EntityModel,
    user_context: UserContext | None,
) -> dict[str, Any] | None:
    """The hidden part of what a warning token covers; None if nothing is hidden.

    The caller sees the processed record without these values, so the token has to
    notice when one is about to be saved differently. A value filled in from the
    clock alone is new each time: for that one, the rule that filled it counts.

    What the caller sent is kept apart from the values it became. Otherwise
    sending the right guess at a stored value would be accepted, and confirm it.

    Args:
        processed: The record to save, defaults applied
        submitted: The record before defaults (on update, merged with the stored one)
        supplied: The caller's own data, after any write policy
    """
    hidden = unreadable_fields(entity_model, user_context)
    if not hidden:
        return None
    values, clock = {}, {}
    for name in hidden & processed.keys():
        filled_in = processed[name] != submitted.get(name)
        if filled_in and (rules := _clock_rules(entity_model, name)):
            clock[name] = rules
        else:
            values[name] = processed[name]
    sent = {name: value for name, value in supplied.items() if name in hidden}
    return {"values": values, "clock": clock, "sent": sent}


def _clock_rules(entity_model: EntityModel, name: str) -> list[str]:
    """What fills a field in, if none of it reads the record or the user; else []."""
    field = next((f for f in entity_model.fields if f.name == name), None)
    if field is None or (field.default is not None and not field.auto):
        return []
    rules = []
    for default in entity_model.defaults:
        if default.field == name:
            if default.when or not default.expression or _reads_data(default.expression):
                return []
            rules.append(default.expression)
    return [*rules, "now"] if field.auto == "now" else rules


def _reads_data(expression: str) -> bool:
    """Whether an expression reads a field, a record, other records or the user context."""
    try:
        return _names_data(parse(expression))
    except (LexerError, ParseError):
        return True


def _names_data(node: Any) -> bool:
    """Whether a parsed expression names anything but functions, at any depth.

    The functions that read records count as well.
    """
    if isinstance(node, Identifier):
        return True
    if isinstance(node, FunctionCall) and node.name in QUERY_FUNCTIONS:
        return True
    if isinstance(node, ASTNode):
        return any(_names_data(child) for child in vars(node).values())
    if isinstance(node, dict):
        return any(_names_data(child) for child in node.values())
    return isinstance(node, list) and any(_names_data(child) for child in node)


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

    data = without_secret_fields(data, entity_model)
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
