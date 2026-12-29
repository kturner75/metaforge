"""An admin manages the people of the tenant they are signed in to, and no other.

``User``, ``Tenant`` and ``TenantMembership`` say who belongs where. They are global
entities, but the API and the MCP tools only reach the caller's own tenant in them:
``can_access_entity()`` decides who may do what, ``with_tenant_filter()`` limits the
records, and this module adds what a single change needs. Each function leaves every
other entity alone.

Sign-in, registration and the seed script use the database adapter directly, because
they have to find people and memberships in any tenant.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from metaforge.metadata.loader import EntityModel, MetadataLoader, account_entity
from metaforge.persistence.filters import with_tenant_filter
from metaforge.validation import Operation, UserContext, ValidationError

if TYPE_CHECKING:
    from metaforge.persistence.adapter import PersistenceAdapter

# What someone gets in the tenant when an admin creates their account as a record
NEW_USER_ROLE = "user"

SHARED_ACCOUNT = (
    "This person also belongs to another tenant, so their account can't be changed or "
    "deleted here. You can change or remove their membership in your own tenant."
)


def find_record(
    adapter: PersistenceAdapter, entity: EntityModel, id: str, user_context: UserContext | None
) -> dict[str, Any] | None:
    """The record with this id; None if there is none or it is outside the caller's tenant."""
    if not account_entity(entity.name):
        return adapter.get(entity, id)
    tenant_id = user_context.tenant_id if user_context else None
    by_id = {"conditions": [{"field": "id", "operator": "eq", "value": id}]}
    found = adapter.query(entity, filter=with_tenant_filter(entity, tenant_id, by_id), limit=1)
    return found["data"][0] if found["data"] else None


def account_errors(
    adapter: PersistenceAdapter,
    metadata_loader: MetadataLoader,
    entity: EntityModel,
    record: dict[str, Any],
    operation: Operation,
    user_context: UserContext | None,
) -> list[ValidationError]:
    """What stops this record from being saved, before the usual validation.

    A membership can only link the caller's tenant to someone who is already in it.
    Any other id is "not found", whether or not it exists. Checking first keeps the
    usual validation from telling the two apart, say with a duplicate membership.

    Args:
        record: The record to save (on update, merged with the stored one)
    """
    account = account_entity(entity.name)
    if account == "TenantMembership":
        return [
            ValidationError(f"Referenced {other} not found", "REFERENCE_NOT_FOUND", column)
            for column, other in (("userId", "User"), ("tenantId", "Tenant"))
            for value in _values(record, column)
            if not isinstance(value, str)
            or not find_record(adapter, metadata_loader.get_entity(other), value, user_context)
        ]
    if account == "User" and operation == Operation.CREATE:
        # A new account must not take over memberships an earlier one left behind
        for id in _values(record, "id"):
            if (
                not isinstance(id, str)
                or adapter.get(entity, id)
                or _memberships(adapter, metadata_loader, id)
            ):
                return [ValidationError("This id can't be used", "ID_NOT_AVAILABLE", "id")]
    return []


def shared_account_error(
    adapter: PersistenceAdapter,
    metadata_loader: MetadataLoader,
    entity: EntityModel,
    id: str,
    user_context: UserContext | None,
) -> str | None:
    """Why the caller can't change or delete this account; None if they can.

    Someone in several tenants has one account, so changing it reaches into each.
    """
    if account_entity(entity.name) != "User":
        return None
    tenant_id = user_context.tenant_id if user_context else None
    memberships = _memberships(adapter, metadata_loader, id)
    return SHARED_ACCOUNT if any(m["tenantId"] != tenant_id for m in memberships) else None


def create_user_no_commit(
    adapter: PersistenceAdapter,
    metadata_loader: MetadataLoader,
    entity: EntityModel,
    data: dict[str, Any],
    tenant_id: str,
) -> dict[str, Any]:
    """Create a user and their membership in the tenant. The caller commits both."""
    membership = metadata_loader.get_entity("TenantMembership")
    # Taking an id from a sequence commits, so take both before the first insert
    if data.get("id") is None:
        data["id"] = adapter.next_id(entity, tenant_id)
    link = {
        "id": adapter.next_id(membership, tenant_id),
        "userId": data["id"],
        "tenantId": tenant_id,
        "role": NEW_USER_ROLE,
    }
    try:
        user = adapter.create_no_commit(entity, data, tenant_id=tenant_id)
        adapter.create_no_commit(membership, link, tenant_id=tenant_id)
    except Exception:
        adapter.rollback()
        raise
    return user


def _memberships(
    adapter: PersistenceAdapter, metadata_loader: MetadataLoader, user_id: Any
) -> list[dict[str, Any]]:
    """Every membership this person has, in any tenant."""
    theirs = {"conditions": [{"field": "userId", "operator": "eq", "value": user_id}]}
    return adapter.query(metadata_loader.get_entity("TenantMembership"), filter=theirs)["data"]


def _values(record: dict[str, Any], column: str) -> list[Any]:
    """The values a record gives a column, however another entity on the table spells it."""
    return [
        value
        for name, value in record.items()
        if value is not None and column.lower() in re.findall(r"\w+", name.lower())
    ]
