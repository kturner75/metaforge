"""MetaForge MCP server — tool definitions for AI agents.

Tools are organized into three categories:
- Metadata discovery: list_entities, get_entity_metadata
- Read operations: query_records, get_record, aggregate_records, list/get_view_configs,
  list_datasets, run_dataset
- Write operations: create/update/delete_record, create/update_view_config
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import WithJsonSchema

from metaforge.auth.accounts import (
    account_errors,
    create_user_no_commit,
    find_record,
    shared_account_error,
)
from metaforge.auth.datasets import DEFAULT_LIMIT, DatasetReader
from metaforge.auth.permissions import (
    apply_field_read_policy,
    can_access_entity,
    hidden_content,
    readable_entity,
    readable_rows,
    readable_selection,
    unreadable_fields,
    without_primary_key,
    without_secret_fields,
)
from metaforge.auth.signing_key import warn_if_signing_key_random
from metaforge.datasets import DatasetError
from metaforge.mcp.bootstrap import MetaForgeServices, get_mcp_user_context, initialize_services
from metaforge.metadata.loader import account_entity
from metaforge.metadata.status import (
    primary_status_field,
    resolve_sort,
    serialize_options,
    serialize_status,
)
from metaforge.persistence.cascade import delete_with_relations
from metaforge.persistence.filters import InvalidQueryError, with_tenant_filter
from metaforge.validation import Operation
from metaforge.views.types import (
    ConfigScope,
    ConfigSource,
    DataPattern,
    OwnerType,
    SavedConfig,
)


@asynccontextmanager
async def _lifespan(server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    """Runs once when the server starts. The services still wait for the first tool call."""
    warn_if_signing_key_random()
    yield {}


mcp = FastMCP(
    name="MetaForge",
    lifespan=_lifespan,
    instructions=(
        "MetaForge is a metadata-driven framework for data-centric applications. "
        "Workflow: (1) call list_entities to discover entities, "
        "(2) call get_entity_metadata to understand fields/types/validation, "
        "(3) use query_records or aggregate_records to read data, "
        "(4) use create/update/delete_record to write data, "
        "(5) use create_view_config to build live dashboards and views.\n\n"
        "Datasets: named selections of records, their parents' fields and their children, "
        "defined in metadata. list_datasets shows the ones you can run and their parameters; "
        "run_dataset(name, parameters) runs one. Prefer a dataset that fits over writing the "
        "same filter yourself.\n\n"
        "Entity Design Sandbox (ADR-0013): draft_entity(yaml) → generate_fake_data(entity, count) "
        "→ iterate with update_draft_entity(name, yaml) → promote_entity(name) or dismiss_entity(name). "
        "Draft entities appear in the UI with a DRAFT badge immediately after draft_entity().\n\n"
        "Filter format: {\"operator\": \"and\", \"conditions\": ["
        "{\"field\": \"status\", \"operator\": \"eq\", \"value\": \"active\"}]}\n"
        "Filter operators: eq, neq, gt, gte, lt, lte, in, notIn, contains, "
        "startsWith, isNull, isNotNull, between\n"
        "Records without a value match neq and notIn.\n"
        "A condition can also be a group of its own, with \"operator\" \"and\" or \"or\".\n"
        "Sort format: [{\"field\": \"name\", \"direction\": \"asc\"}]\n"
        "Measure format: [{\"field\": \"id\", \"aggregate\": \"count\"}]\n"
        "Aggregates: count, sum, avg, min, max"
    ),
)

# Lazy-initialized services
_services: MetaForgeServices | None = None


def _get_services() -> MetaForgeServices:
    global _services
    if _services is None:
        _services = initialize_services()
    return _services


def _resolve_adapter(svc: MetaForgeServices, entity_model: Any) -> Any:
    """Return draft_db for draft entities, db for production entities."""
    if entity_model.is_draft:
        return svc.draft_db
    return svc.db


def _resolve_lifecycle(svc: MetaForgeServices, entity_model: Any) -> Any:
    """Return the lifecycle factory appropriate for the entity's DB tier."""
    if entity_model.is_draft:
        return svc.draft_lifecycle_factory
    return svc.lifecycle_factory


def _serialize_field(field) -> dict[str, Any]:
    """Serialize a FieldDefinition to a dict."""
    result: dict[str, Any] = {
        "name": field.name,
        "displayName": field.display_name,
        "description": field.description,
        "type": field.type,
        "primaryKey": field.primary_key,
        "readOnly": field.read_only,
        "validation": {
            "required": field.validation.required,
            "min": field.validation.min,
            "max": field.validation.max,
            "minLength": field.validation.min_length,
            "maxLength": field.validation.max_length,
            "pattern": field.validation.pattern,
        },
        "options": serialize_options(field.options),
        "status": serialize_status(field),
        "relation": {
            "entity": field.relation.entity,
            "displayField": field.relation.display_field,
            "onDelete": field.relation.on_delete,
        } if field.relation else None,
        "extensions": field.extensions,
    }
    return result


def _apply_tenant_filter(
    entity_model, user_context, filter: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Limit a filter to the MCP user's tenant, for tenant-scoped entities and accounts."""
    tenant_id = user_context.tenant_id if user_context else None
    return with_tenant_filter(entity_model, tenant_id, filter)


def _account_refusal(entity_model, operation: str, user_context) -> str | None:
    """Why the MCP user can't do this to a user, tenant or membership; None if they can."""
    if not account_entity(entity_model.name):
        return None
    _, refusal = can_access_entity(
        entity_model.name, entity_model.scope, operation, user_context, entity_model=entity_model
    )
    return refusal


def _not_valid(errors) -> dict[str, Any]:
    return {"valid": False, "errors": [e.to_dict() for e in errors], "warnings": []}


# =============================================================================
# Metadata Discovery Tools
# =============================================================================


@mcp.tool()
def list_entities() -> list[dict[str, str]]:
    """List all available entities in MetaForge.

    Returns entity names, display names, and plural names.
    Call this first to discover what data is available.
    """
    svc = _get_services()
    result = []
    for name in svc.metadata_loader.list_entities():
        entity = svc.metadata_loader.get_entity(name)
        if entity:
            result.append({
                "name": entity.name,
                "displayName": entity.display_name,
                "pluralName": entity.plural_name,
            })
    return result


@mcp.tool()
def get_entity_metadata(entity: str) -> dict[str, Any]:
    """Get complete field definitions, validation rules, and relationships for an entity.

    Use this to understand what fields exist, their types, validation rules,
    picklist options, and relationships before querying or creating records.
    """
    svc = _get_services()
    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}

    fields = [_serialize_field(f) for f in entity_model.fields]
    return {
        "entity": entity_model.name,
        "displayName": entity_model.display_name,
        "pluralName": entity_model.plural_name,
        "description": entity_model.description,
        "primaryKey": entity_model.primary_key,
        "scope": entity_model.scope,
        "statusField": primary.name if (primary := primary_status_field(entity_model)) else None,
        "fields": fields,
        "extensions": entity_model.extensions,
    }


# =============================================================================
# Read Tools
# =============================================================================


@mcp.tool()
def query_records(
    entity: str,
    fields: list[str] | None = None,
    filter: dict[str, Any] | None = None,
    sort: list[dict[str, Any]] | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """Query records with filtering, sorting, and pagination.

    Call get_entity_metadata first to know valid field names and types.

    Args:
        entity: Entity name (e.g. "Contact", "Company").
        fields: Optional list of field names to return. None returns all fields.
        filter: Optional filter. See server instructions for format.
        sort: Optional sort. Format: [{"field": "name", "direction": "asc"}].
            Add "by": "actionOrder" to sort a status picklist in needs-action order.
        limit: Max records to return (default 25).
        offset: Number of records to skip for pagination.
    """
    svc = _get_services()
    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}

    user_context = get_mcp_user_context()
    if refusal := _account_refusal(entity_model, "read", user_context):
        return {"error": refusal}
    # The caller can only name fields their role can read
    readable = readable_entity(entity_model, user_context)

    try:
        sort = resolve_sort(readable, sort)
    except ValueError as e:
        return {"error": str(e)}

    adapter = _resolve_adapter(svc, entity_model)
    try:
        result = adapter.query(
            readable,
            fields=readable_selection(fields, entity_model, user_context),
            filter=_apply_tenant_filter(entity_model, user_context, filter),
            sort=sort,
            limit=limit,
            offset=offset,
        )
    except InvalidQueryError as e:
        return {"error": str(e)}
    tenant_id = user_context.tenant_id if user_context else None
    rows = adapter.hydrate_relations(
        result["data"], entity_model, svc.metadata_loader, tenant_id
    )
    result["data"] = readable_rows(rows, fields, entity_model, user_context, svc.metadata_loader)
    return result


@mcp.tool()
def get_record(entity: str, id: str) -> dict[str, Any]:
    """Get a single record by ID with hydrated relation display values.

    Args:
        entity: Entity name (e.g. "Contact").
        id: Record ID (e.g. "CON-00001").
    """
    svc = _get_services()
    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}

    user_context = get_mcp_user_context()
    if refusal := _account_refusal(entity_model, "read", user_context):
        return {"error": refusal}

    adapter = _resolve_adapter(svc, entity_model)
    record = find_record(adapter, entity_model, id, user_context)
    if not record:
        return {"error": f"Record '{id}' not found in {entity}"}

    # Tenant isolation check
    if entity_model.scope == "tenant" and user_context and user_context.tenant_id:
        if record.get("tenantId") and record["tenantId"] != user_context.tenant_id:
            return {"error": f"Record '{id}' not found in {entity}"}

    tenant_id = user_context.tenant_id if user_context else None
    hydrated = adapter.hydrate_relations([record], entity_model, svc.metadata_loader, tenant_id)
    record = hydrated[0] if hydrated else record
    return {
        "data": apply_field_read_policy(record, entity_model, user_context, svc.metadata_loader)
    }


@mcp.tool()
def aggregate_records(
    entity: str,
    group_by: list[str] | None = None,
    measures: list[dict[str, str]] | None = None,
    filter: dict[str, Any] | None = None,
    date_trunc: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Aggregate records with GROUP BY and aggregate functions.

    Args:
        entity: Entity name.
        group_by: Fields to group by (e.g. ["status"]).
        measures: Aggregate measures. Format: [{"field": "id", "aggregate": "count"}].
            Supported aggregates: count, sum, avg, min, max.
        filter: Optional filter (same format as query_records).
        date_trunc: Optional date bucketing. Format: {"createdAt": "month"}.
            Supported: day, week, month, year.
    """
    svc = _get_services()
    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}

    user_context = get_mcp_user_context()
    if refusal := _account_refusal(entity_model, "read", user_context):
        return {"error": refusal}

    try:
        return _resolve_adapter(svc, entity_model).aggregate(
            readable_entity(entity_model, user_context),  # only fields their role can read
            group_by=group_by,
            measures=measures,
            filter=_apply_tenant_filter(entity_model, user_context, filter),
            date_trunc=date_trunc,
        )
    except ValueError as e:
        return {"error": str(e)}


@mcp.tool()
def list_view_configs(
    entity_name: str | None = None,
    pattern: str | None = None,
    style: str | None = None,
) -> list[dict[str, Any]]:
    """List saved view/dashboard configurations.

    Args:
        entity_name: Filter by entity (e.g. "Contact").
        pattern: Filter by data pattern: query, aggregate, record, compose.
        style: Filter by style: grid, card-list, kanban, bar-chart, pie-chart, etc.
    """
    svc = _get_services()
    configs = svc.config_store.list(
        entity_name=entity_name,
        pattern=pattern,
        style=style,
    )
    return [c.to_dict() for c in configs]


@mcp.tool()
def get_view_config(config_id: str) -> dict[str, Any]:
    """Get a single view configuration by ID.

    Args:
        config_id: The config ID (e.g. "contact-grid" for YAML configs,
            or a UUID for user-created ones).
    """
    svc = _get_services()
    config = svc.config_store.get(config_id)
    if not config:
        return {"error": f"Config '{config_id}' not found"}
    return config.to_dict()


def _dataset_reader(svc: MetaForgeServices) -> DatasetReader:
    """The datasets as the MCP user sees them."""
    user_context = get_mcp_user_context()

    def can_read(entity_model) -> bool:
        if user_context is None:  # as in query_records: anything but the accounts
            return account_entity(entity_model.name) is None
        allowed, _ = can_access_entity(
            entity_model.name, entity_model.scope, "read", user_context, entity_model=entity_model
        )
        return allowed

    return DatasetReader(
        svc.dataset_loader,
        svc.metadata_loader,
        user_context,
        can_read,
        lambda entity_model: _resolve_adapter(svc, entity_model),
    )


@mcp.tool()
def list_datasets() -> dict[str, Any]:
    """List the datasets you can run: named selections of records defined in metadata.

    Each has a name, description, entity, version and the parameters a run takes.
    A parameter whose default is null needs a value.
    """
    return _dataset_reader(_get_services()).list()


# Checked by DatasetReader, so a wrong value gets the same answer as through the API
_WholeNumber = Annotated[Any, WithJsonSchema({"type": "integer"})]
_WholeNumberOrNull = Annotated[
    Any, WithJsonSchema({"anyOf": [{"type": "integer"}, {"type": "null"}]})
]


@mcp.tool()
def run_dataset(
    name: str,
    parameters: dict[str, Any] | None = None,
    limit: _WholeNumberOrNull = DEFAULT_LIMIT,
    offset: _WholeNumber = 0,
) -> dict[str, Any]:
    """Run a dataset and return the records it selects.

    Each record has its id, its values by field (a parent's field as
    "companyId.name") and, for a dataset that includes them, its children by
    entity. "leftOut" lists what the dataset names but you may not read.

    Args:
        name: Dataset name, from list_datasets.
        parameters: Values for the dataset's parameters, by name.
        limit: Max records to return (default 25). null returns all of them.
        offset: Number of records to skip for pagination.
    """
    request = {"parameters": parameters, "limit": limit, "offset": offset}
    try:
        return _dataset_reader(_get_services()).run(name, request)
    except DatasetError as e:
        return {"error": str(e)}


# =============================================================================
# Write Tools
# =============================================================================


@mcp.tool()
async def create_record(
    entity: str,
    data: dict[str, Any],
    acknowledge_token: str | None = None,
) -> dict[str, Any]:
    """Create a new record with full validation.

    Runs defaults, field constraints, and custom validators.
    If warnings are returned with requiresAcknowledgment=true, call again
    with the same data plus the acknowledgmentToken as acknowledge_token.

    Args:
        entity: Entity name (e.g. "Contact").
        data: Field values. Use get_entity_metadata to see required fields and valid values.
        acknowledge_token: Token from a previous call that returned warnings.
    """
    svc = _get_services()
    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}

    user_context = get_mcp_user_context()
    if refusal := _account_refusal(entity_model, "create", user_context):
        return {"error": refusal}
    data = without_secret_fields(data, entity_model)

    adapter = _resolve_adapter(svc, entity_model)
    if errors := account_errors(
        adapter, svc.metadata_loader, entity_model, data, Operation.CREATE, user_context
    ):
        return _not_valid(errors)

    # Validation pipeline (same as app.py create_entity)
    lf = _resolve_lifecycle(svc, entity_model)
    validators = (
        lf.get_validators(entity_model)
        + lf.get_relation_validators(entity_model)
    )
    field_validators = lf.get_field_validators(entity_model)
    defaults = (
        lf.get_static_defaults(entity_model)
        + lf.get_defaults(entity_model)
    )
    auto_fields = lf.get_auto_fields(entity_model)

    hidden = unreadable_fields(entity_model, user_context)
    lifecycle = lf.create_lifecycle(entity_model, user_context, hidden)
    result = await lifecycle.prepare(
        record=data,
        operation=Operation.CREATE,
        entity_name=entity,
        defaults=defaults,
        auto_fields=auto_fields,
        validators=validators,
        user_context=user_context,
        field_validators=field_validators,
    )

    if not result.validation.valid:
        return {
            "valid": False,
            "errors": [e.to_dict() for e in result.validation.errors],
            "warnings": [w.to_dict() for w in result.validation.warnings],
        }

    if result.validation.warnings:
        shown = apply_field_read_policy(result.record, entity_model, user_context)
        unseen = hidden_content(result.record, data, data, entity_model, user_context)
        if acknowledge_token:
            try:
                svc.acknowledgment_service.verify_token(
                    acknowledge_token, entity, shown, result.validation.warnings, unseen
                )
            except Exception:
                return {
                    "valid": False,
                    "errors": [
                        {"message": "Please review the warnings again",
                         "code": "ACKNOWLEDGMENT_INVALID"},
                    ],
                    "warnings": [w.to_dict() for w in result.validation.warnings],
                }
        else:
            token = svc.acknowledgment_service.generate_token(
                entity, shown, result.validation.warnings, unseen
            )
            return {
                "valid": True,
                "requiresAcknowledgment": True,
                "warnings": [w.to_dict() for w in result.validation.warnings],
                "acknowledgmentToken": token,
                "data": shown,
            }

    tenant_id = user_context.tenant_id if user_context else None
    if account_entity(entity_model.name) == "User":  # a new person joins the admin's tenant
        saved = create_user_no_commit(
            adapter, svc.metadata_loader, entity_model, result.record, tenant_id
        )
        adapter.commit()
    else:
        saved = adapter.create(entity_model, result.record, tenant_id=tenant_id)
    return {"data": apply_field_read_policy(saved, entity_model, user_context)}


@mcp.tool()
async def update_record(
    entity: str,
    id: str,
    data: dict[str, Any],
    acknowledge_token: str | None = None,
) -> dict[str, Any]:
    """Update an existing record with validation.

    Only include fields you want to change; existing values are preserved.

    Args:
        entity: Entity name.
        id: Record ID to update.
        data: Fields to update. Omitted fields keep their current values.
        acknowledge_token: Token from a previous call that returned warnings.
    """
    svc = _get_services()
    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}

    user_context = get_mcp_user_context()
    if refusal := _account_refusal(entity_model, "update", user_context):
        return {"error": refusal}

    adapter = _resolve_adapter(svc, entity_model)
    original = find_record(adapter, entity_model, id, user_context)
    if not original:
        return {"error": f"Record '{id}' not found in {entity}"}

    # Tenant isolation check
    if entity_model.scope == "tenant" and user_context and user_context.tenant_id:
        if original.get("tenantId") and original["tenantId"] != user_context.tenant_id:
            return {"error": f"Record '{id}' not found in {entity}"}

    if refusal := shared_account_error(
        adapter, svc.metadata_loader, entity_model, id, user_context
    ):
        return {"error": refusal}

    # Merge original with updates
    data = without_primary_key(without_secret_fields(data, entity_model), entity_model)
    merged_data = {**original, **data}
    if errors := account_errors(
        adapter, svc.metadata_loader, entity_model, merged_data, Operation.UPDATE, user_context
    ):
        return _not_valid(errors)

    lf = _resolve_lifecycle(svc, entity_model)
    validators = (
        lf.get_validators(entity_model)
        + lf.get_relation_validators(entity_model)
    )
    field_validators = lf.get_field_validators(entity_model)
    defaults = lf.get_defaults(entity_model)  # No static defaults on update
    auto_fields = lf.get_auto_fields(entity_model)

    hidden = unreadable_fields(entity_model, user_context)
    lifecycle = lf.create_lifecycle(entity_model, user_context, hidden)
    result = await lifecycle.prepare(
        record=merged_data,
        operation=Operation.UPDATE,
        entity_name=entity,
        defaults=defaults,
        auto_fields=auto_fields,
        validators=validators,
        original=original,
        user_context=user_context,
        field_validators=field_validators,
    )

    if not result.validation.valid:
        return {
            "valid": False,
            "errors": [e.to_dict() for e in result.validation.errors],
            "warnings": [w.to_dict() for w in result.validation.warnings],
        }

    if result.validation.warnings:
        shown = apply_field_read_policy(result.record, entity_model, user_context)
        unseen = hidden_content(result.record, merged_data, data, entity_model, user_context)
        if acknowledge_token:
            try:
                svc.acknowledgment_service.verify_token(
                    acknowledge_token, entity, shown, result.validation.warnings, unseen
                )
            except Exception:
                return {
                    "valid": False,
                    "errors": [
                        {"message": "Please review the warnings again",
                         "code": "ACKNOWLEDGMENT_INVALID"},
                    ],
                    "warnings": [w.to_dict() for w in result.validation.warnings],
                }
        else:
            token = svc.acknowledgment_service.generate_token(
                entity, shown, result.validation.warnings, unseen
            )
            return {
                "valid": True,
                "requiresAcknowledgment": True,
                "warnings": [w.to_dict() for w in result.validation.warnings],
                "acknowledgmentToken": token,
                "data": shown,
            }

    saved = adapter.update(entity_model, id, result.record)
    return {"data": apply_field_read_policy(saved, entity_model, user_context)}


@mcp.tool()
async def delete_record(entity: str, id: str) -> dict[str, Any]:
    """Delete a record. May fail due to relation constraints.

    Args:
        entity: Entity name.
        id: Record ID to delete.
    """
    svc = _get_services()
    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}

    user_context = get_mcp_user_context()
    if refusal := _account_refusal(entity_model, "delete", user_context):
        return {"error": refusal}

    adapter = _resolve_adapter(svc, entity_model)
    record = find_record(adapter, entity_model, id, user_context)
    if not record:
        return {"error": f"Record '{id}' not found in {entity}"}

    # Tenant isolation check
    if entity_model.scope == "tenant" and user_context and user_context.tenant_id:
        if record.get("tenantId") and record["tenantId"] != user_context.tenant_id:
            return {"error": f"Record '{id}' not found in {entity}"}

    if refusal := shared_account_error(
        adapter, svc.metadata_loader, entity_model, id, user_context
    ):
        return {"error": refusal}

    # Run delete validators
    lf = _resolve_lifecycle(svc, entity_model)
    all_validators = lf.get_validators(entity_model)
    delete_validators = [v for v in all_validators if Operation.DELETE in v.on]

    if delete_validators:
        hidden = unreadable_fields(entity_model, user_context)
        lifecycle = lf.create_lifecycle(entity_model, user_context, hidden)
        result = await lifecycle.prepare(
            record=record,
            operation=Operation.DELETE,
            entity_name=entity,
            defaults=[],
            auto_fields={},
            validators=delete_validators,
            user_context=user_context,
        )
        if not result.validation.valid:
            return {
                "valid": False,
                "errors": [e.to_dict() for e in result.validation.errors],
            }

    # Handle relation constraints and delete the record, all or nothing
    deleted, relation_errors = delete_with_relations(
        adapter, entity_model, id, svc.metadata_loader
    )
    if relation_errors:
        return {
            "valid": False,
            "errors": [
                {"message": msg, "code": "DELETE_RESTRICTED"}
                for msg in relation_errors
            ],
        }

    if not deleted:
        return {"error": f"Record '{id}' not found in {entity}"}

    return {"success": True}


@mcp.tool()
def create_view_config(
    name: str,
    pattern: str,
    style: str,
    data_config: dict[str, Any],
    style_config: dict[str, Any],
    entity_name: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Create a new view configuration that renders immediately in the UI.

    This is the primary way AI agents create live dashboards, grids, charts, etc.

    Args:
        name: Human-readable name for the view.
        pattern: Data pattern — query, aggregate, record, or compose.
        style: Presentation style — grid, card-list, kanban, bar-chart, pie-chart,
            kpi-card, summary-grid, time-series, funnel, detail, form,
            dashboard, detail-page, search-list, tree, calendar.
        data_config: Data fetching configuration (entity, filter, sort, limit, etc.).
        style_config: Presentation configuration (columns, colors, layout, etc.).
        entity_name: Entity this view is for (e.g. "Contact").
        description: Optional description.
    """
    svc = _get_services()
    user_context = get_mcp_user_context()

    config = SavedConfig(
        id="",
        name=name,
        description=description,
        entity_name=entity_name,
        pattern=DataPattern(pattern),
        style=style,
        owner_type=OwnerType.GLOBAL,
        owner_id=None,
        tenant_id=user_context.tenant_id if user_context else None,
        scope=ConfigScope.GLOBAL,
        data_config=data_config,
        style_config=style_config,
        source=ConfigSource.DATABASE,
        created_by=user_context.user_id if user_context else None,
        updated_by=user_context.user_id if user_context else None,
    )
    created = svc.config_store.create(config)
    return created.to_dict()


@mcp.tool()
def update_view_config(
    config_id: str,
    name: str | None = None,
    description: str | None = None,
    data_config: dict[str, Any] | None = None,
    style_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update an existing view configuration. Cannot modify YAML-sourced configs.

    Args:
        config_id: ID of the config to update.
        name: New name (optional).
        description: New description (optional).
        data_config: New data config (optional, replaces entire data_config).
        style_config: New style config (optional, replaces entire style_config).
    """
    svc = _get_services()
    existing = svc.config_store.get(config_id)
    if not existing:
        return {"error": f"Config '{config_id}' not found"}

    if existing.source == ConfigSource.YAML:
        return {"error": "Cannot modify YAML-sourced configs. Create a new config instead."}

    updates: dict[str, Any] = {}
    if name is not None:
        updates["name"] = name
    if description is not None:
        updates["description"] = description
    if data_config is not None:
        updates["data_config"] = data_config
    if style_config is not None:
        updates["style_config"] = style_config

    user_context = get_mcp_user_context()
    updates["updated_by"] = user_context.user_id if user_context else None

    updated = svc.config_store.update(config_id, updates)
    if not updated:
        return {"error": "Update failed"}

    return updated.to_dict()


# =============================================================================
# Entity Design Sandbox Tools (ADR-0013)
# =============================================================================


@mcp.tool()
def draft_entity(yaml: str) -> dict[str, Any]:
    """Create a new draft entity from YAML.

    Writes the YAML to metadata/drafts/, creates its table in the draft DB,
    and hot-reloads metadata so the entity is immediately available in the UI
    (marked DRAFT).

    Call generate_fake_data next to seed realistic records.

    Args:
        yaml: Full entity YAML string. Must include an ``entity:`` key with the
            entity name, an ``abbreviation:`` key, and field definitions.

    Example::

        draft_entity(yaml=\"\"\"
        entity: Deal
        abbreviation: DL
        displayName: Deal
        pluralName: Deals
        fields:
          - name: id
            type: id
            primaryKey: true
          - name: name
            type: name
            displayName: Deal Name
            validation:
              required: true
          - name: stage
            type: picklist
            displayName: Stage
            options:
              - value: prospecting
                label: Prospecting
              - value: closed_won
                label: Closed Won
          - name: amount
            type: currency
            displayName: Amount
        \"\"\")
    """
    svc = _get_services()
    if not svc.sandbox:
        return {"error": "Sandbox service not initialized"}
    return svc.sandbox.draft_entity(yaml)


@mcp.tool()
def update_draft_entity(name: str, yaml: str) -> dict[str, Any]:
    """Replace an existing draft entity's YAML and recreate its table.

    Draft data is cleared because the schema may have changed. Use this
    to add fields, rename fields, or update validations after reviewing
    the initial draft.

    Args:
        name: Entity name (e.g. ``"Deal"``).
        yaml: Updated full entity YAML string.
    """
    svc = _get_services()
    if not svc.sandbox:
        return {"error": "Sandbox service not initialized"}
    return svc.sandbox.update_draft_entity(name, yaml)


@mcp.tool()
def generate_fake_data(
    entity: str,
    count: int = 10,
    locale: str = "en_US",
    seed: int | None = None,
) -> dict[str, Any]:
    """Seed realistic fake records into a draft entity.

    Uses the Faker library to generate field values that respect the entity's
    field types, picklist options, and validation bounds. Relation fields are
    left empty when no related records exist in the draft or production DB.

    Args:
        entity: Entity name (e.g. ``"Deal"``).
        count: Number of records to generate (1–500; default 10).
        locale: Faker locale for localized data (default ``"en_US"``).
            Examples: ``"en_GB"``, ``"de_DE"``, ``"ja_JP"``.
        seed: Optional integer seed for reproducible output.
    """
    if count <= 0:
        return {"error": "count must be at least 1"}
    if count > 500:
        return {"error": "count must not exceed 500"}

    svc = _get_services()
    if not svc.fake_data:
        return {"error": "Fake data service not initialized"}

    entity_model = svc.metadata_loader.get_entity(entity)
    if not entity_model:
        return {"error": f"Entity '{entity}' not found"}
    if not entity_model.is_draft:
        return {"error": f"Entity '{entity}' is not a draft. Fake data only targets draft entities."}

    try:
        records = svc.fake_data.generate(
            entity_model,
            count,
            svc.draft_db,
            locale=locale,
            seed=seed,
        )
        user_context = get_mcp_user_context()
        records = [apply_field_read_policy(r, entity_model, user_context) for r in records]
        return {"generated": True, "entity": entity, "count": len(records), "records": records}
    except Exception as e:
        return {"error": f"Fake data generation failed: {e}"}


@mcp.tool()
def promote_entity(name: str, generate_doc: bool = False) -> dict[str, Any]:
    """Promote a draft entity to production.

    Steps performed automatically:
    1. Copy YAML from ``metadata/drafts/`` → ``metadata/entities/``
    2. Create table in the production database
    3. Delete the draft YAML and drop the draft table
    4. Hot-reload metadata (DRAFT badge disappears from the UI)
    5. Optionally write ``docs/entities/{name}.md``

    This action is not automatically reversible. To undo, delete the
    production YAML and run ``metaforge migrate`` manually.

    Args:
        name: Entity name to promote (e.g. ``"Deal"``).
        generate_doc: If True, write a Markdown reference doc to
            ``docs/entities/{name}.md``.
    """
    svc = _get_services()
    if not svc.sandbox:
        return {"error": "Sandbox service not initialized"}
    return svc.sandbox.promote_entity(name, generate_doc=generate_doc)


@mcp.tool()
def dismiss_entity(name: str) -> dict[str, Any]:
    """Discard a draft entity and all its data.

    Deletes the draft YAML, drops the draft table, and hot-reloads metadata.
    No production data is affected.

    Args:
        name: Entity name to dismiss (e.g. ``"Deal"``).
    """
    svc = _get_services()
    if not svc.sandbox:
        return {"error": "Sandbox service not initialized"}
    return svc.sandbox.dismiss_entity(name)
