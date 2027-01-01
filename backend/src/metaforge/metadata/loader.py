"""Load and resolve entity metadata from files or in-memory documents."""

import copy
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from metaforge.metadata.lifecycles import StateLifecycle, resolve_lifecycles
from metaforge.metadata.status import StatusConfig, check_options, resolve_status

logger = logging.getLogger(__name__)

# Namespace keys under `extensions`, e.g. the embedding app's name.
# Must match extensionsMap.propertyNames in schemas/_defs.schema.json.
EXTENSION_NAMESPACE_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]*$")


@dataclass
class FieldUI:
    component: str | None = None
    format: str | None = None
    mode: str | None = None
    alignment: str | None = None
    visible: bool = True


@dataclass
class FieldUIConfig:
    display: FieldUI = field(default_factory=FieldUI)
    edit: FieldUI = field(default_factory=FieldUI)
    filter: FieldUI = field(default_factory=FieldUI)
    grid: FieldUI = field(default_factory=FieldUI)


@dataclass
class ValidationRules:
    required: bool = False
    min: float | None = None
    max: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None


@dataclass
class RelationConfig:
    """Configuration for a relation field."""

    entity: str  # The related entity name
    display_field: str = "name"  # Field or expression for display
    on_delete: str = "restrict"  # "restrict" | "cascade" | "setNull"


@dataclass
class FieldDefinition:
    name: str
    type: str
    display_name: str
    primary_key: bool = False
    read_only: bool = False
    default: Any = None
    auto: str | None = None  # "now", "context.userId", "context.tenantId"
    options: list[dict] | None = None
    validation: ValidationRules = field(default_factory=ValidationRules)
    ui: FieldUIConfig = field(default_factory=FieldUIConfig)
    relation: RelationConfig | None = None
    permissions: "FieldPermissions | None" = None
    description: str = ""
    # Host-owned metadata keyed by namespace; MetaForge never interprets it.
    extensions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Set when the field is a status (ADR-0021), as is any field a lifecycle
    # controls; None otherwise.
    status: StatusConfig | None = None

    def extension(self, namespace: str) -> dict[str, Any]:
        """Return this field's extension data for ``namespace`` ({} if none)."""
        return self.extensions.get(namespace, {})


@dataclass
class ValidatorConfig:
    """Validator definition from YAML metadata."""

    type: str
    params: dict[str, Any] = field(default_factory=dict)
    message: str = ""
    code: str = ""
    severity: str = "error"
    on: list[str] = field(default_factory=lambda: ["create", "update"])
    when: str | None = None


@dataclass
class DefaultConfig:
    """Default definition from YAML metadata."""

    field: str
    value: Any = None
    expression: str | None = None
    policy: str = "default"  # "default" or "overwrite"
    when: str | None = None
    on: list[str] = field(default_factory=lambda: ["create", "update"])


@dataclass
class HookConfig:
    """Hook definition from YAML metadata."""

    name: str
    on: list[str] = field(default_factory=lambda: ["create", "update"])
    when: str | None = None
    description: str = ""


@dataclass
class FieldPermissions:
    """Per-field access control policy."""

    read: str = "readonly"   # Minimum role to read this field
    write: str = "readonly"  # Minimum role to write this field


@dataclass
class EntityPermissions:
    """Entity-level and field-level permission configuration."""

    read: str = "readonly"
    create: str = "user"
    update: str = "user"
    delete: str = "manager"
    # Field policies keyed by field name for O(1) lookup
    field_policies: dict[str, FieldPermissions] = field(default_factory=dict)


@dataclass
class EntityModel:
    name: str
    display_name: str
    plural_name: str
    primary_key: str
    fields: list[FieldDefinition]
    abbreviation: str = ""  # 2-5 chars, uppercase, globally unique
    auditable: bool = False
    scope: str = "tenant"  # "tenant" or "global"
    validators: list[ValidatorConfig] = field(default_factory=list)
    defaults: list[DefaultConfig] = field(default_factory=list)
    hooks: dict[str, list[HookConfig]] = field(default_factory=dict)
    label_field: str | None = None  # Human-readable record label for breadcrumbs and titles
    permissions: "EntityPermissions | None" = None
    is_draft: bool = False  # True when loaded from metadata/drafts/
    description: str = ""
    # Host-owned metadata keyed by namespace; MetaForge never interprets it.
    extensions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # State lifecycles by name (MF-ADR-0023). validate_record and apply_transition
    # enforce them; the server's own saves don't yet.
    lifecycles: dict[str, StateLifecycle] = field(default_factory=dict)

    def extension(self, namespace: str) -> dict[str, Any]:
        """Return this entity's extension data for ``namespace`` ({} if none)."""
        return self.extensions.get(namespace, {})


def is_tenant_filtered(entity: EntityModel) -> bool:
    """Whether reads of this entity are limited to the caller's tenant.

    Only a tenant-scoped entity with a ``tenantId`` field can be: an entity that
    leaves out the field (a sandbox draft, say) has no column to filter on, and
    filtering on it anyway fails every query. Writes already skip it the same way.
    """
    return entity.scope == "tenant" and any(f.name == "tenantId" for f in entity.fields)


# The entities that say who belongs to which tenant
ACCOUNT_ENTITIES = ("User", "Tenant", "TenantMembership")


def account_entity(entity_name: str) -> str | None:
    """Which of ACCOUNT_ENTITIES an entity holds the records of; None for any other.

    An entity can be stored in the same table under another spelling of its name
    (``user``, ``"user"`` and ``main.user`` all can), so each spelling counts.
    """
    tables = {word.replace("_", "") for word in re.findall(r"\w+", entity_name.lower())}
    return next((name for name in ACCOUNT_ENTITIES if name.lower() in tables), None)


class MetadataLoader:
    """Loads entity and block definitions from YAML files or documents.

    By default it reads ``entities/``, ``blocks/`` and ``drafts/`` under one
    ``metadata_path``. A host that keeps its metadata elsewhere (ADR-0015) can
    name the directories instead::

        MetadataLoader(entities_dir=root / "schema", blocks_dir=root / "schema" / "blocks")

    An explicit directory wins over the one derived from ``metadata_path``.
    Drafts are read only from ``drafts_dir``, or from ``metadata_path/drafts``
    when ``metadata_path`` is given. A directory that does not exist is skipped.
    Use :meth:`from_documents` to load an independent snapshot of documents
    provided by a host.
    """

    def __init__(
        self,
        metadata_path: Path | str | None = None,
        *,
        entities_dir: Path | str | None = None,
        blocks_dir: Path | str | None = None,
        drafts_dir: Path | str | None = None,
        _documents: tuple[list[dict], list[dict], list[dict]] | None = None,
    ):
        base = Path(metadata_path) if metadata_path is not None else None
        if base is None and entities_dir is None and _documents is None:
            raise ValueError("MetadataLoader needs metadata_path or entities_dir")

        self.metadata_path = base
        self.entities_dir: Path | None = (
            Path(entities_dir)
            if entities_dir is not None
            else (base / "entities" if base is not None else None)
        )
        self.blocks_dir: Path | None = (
            Path(blocks_dir) if blocks_dir is not None
            else (base / "blocks" if base is not None else None)
        )
        self.drafts_dir: Path | None = (
            Path(drafts_dir) if drafts_dir is not None
            else (base / "drafts" if base is not None else None)
        )
        self._documents = _documents
        self.entities: dict[str, EntityModel] = {}
        self.blocks: dict[str, list[dict]] = {}

    @classmethod
    def from_documents(
        cls,
        entities: Iterable[dict],
        blocks: Iterable[dict] = (),
        *,
        drafts: Iterable[dict] = (),
    ) -> "MetadataLoader":
        """Load entity and block documents in the same shape as YAML files."""
        snapshot = copy.deepcopy((list(entities), list(blocks), list(drafts)))
        loader = cls(_documents=snapshot)
        loader.load_all()
        return loader

    def load_all(self) -> None:
        """Load all blocks and entities."""
        if self._documents is None:
            entities = self._read_documents(self.entities_dir)
            blocks = self._read_documents(self.blocks_dir)
            drafts = self._read_documents(self.drafts_dir)
        else:
            entities, blocks, drafts = copy.deepcopy(self._documents)
        for data in blocks:
            if data and "block" in data:
                self.blocks[data["block"]] = data.get("fields", [])
        self._load_entities(entities, is_draft=False)
        self._load_entities(drafts, is_draft=True)
        self._validate_abbreviations()

    def reload(self) -> None:
        """Reload metadata from its source, replacing any previously loaded data.

        Safe to call on a live loader — clears accumulated state then re-runs
        load_all() so callers immediately see the updated definitions.
        """
        self.entities.clear()
        self.blocks.clear()
        self.load_all()

    def _validate_abbreviations(self) -> None:
        """Validate entity abbreviations are unique and properly formatted."""
        seen: dict[str, str] = {}  # abbreviation -> entity name

        for entity_name, entity in self.entities.items():
            abbrev = entity.abbreviation

            # Validate format: 2-5 uppercase alphanumeric characters
            if not abbrev:
                raise ValueError(f"Entity '{entity_name}' has no abbreviation")
            if len(abbrev) < 2 or len(abbrev) > 5:
                raise ValueError(
                    f"Entity '{entity_name}' abbreviation '{abbrev}' must be 2-5 characters"
                )
            if not abbrev.isalnum():
                raise ValueError(
                    f"Entity '{entity_name}' abbreviation '{abbrev}' must be alphanumeric"
                )

            # Check uniqueness
            if abbrev in seen:
                raise ValueError(
                    f"Duplicate abbreviation '{abbrev}' used by both "
                    f"'{seen[abbrev]}' and '{entity_name}'"
                )
            seen[abbrev] = entity_name

    @staticmethod
    def _read_documents(path: Path | None) -> Iterable[dict]:
        if path is not None and path.exists():
            for yaml_file in path.glob("*.yaml"):
                with open(yaml_file) as f:
                    yield yaml.safe_load(f)

    def _load_entities(self, documents: Iterable[dict], *, is_draft: bool) -> None:
        for data in documents:
            if data and "entity" in data:
                entity = self._resolve_entity(data, is_draft=is_draft)
                self.entities[entity.name] = entity

    def _resolve_entity(self, data: dict, is_draft: bool = False) -> EntityModel:
        """Resolve an entity definition, expanding blocks."""
        name = data["entity"]

        # Collect fields
        all_fields: list[dict] = []

        # Expand included blocks
        for include in data.get("includes", []):
            block_name = include["block"]
            prefix = include.get("prefix", "")

            if block_name in self.blocks:
                for block_field in self.blocks[block_name]:
                    field_copy = block_field.copy()
                    if prefix:
                        field_copy["name"] = prefix + field_copy["name"]
                    all_fields.append(field_copy)

        # Add entity's own fields
        all_fields.extend(data.get("fields", []))

        # Convert to FieldDefinition objects
        fields = [self._resolve_field(f, entity_name=name) for f in all_fields]

        # State lifecycles; the field each one controls is a status (MF-ADR-0021)
        lifecycles: dict[str, StateLifecycle] = {}
        if "lifecycles" in data:
            lifecycles = resolve_lifecycles(data["lifecycles"], entity_name=name, fields=fields)
        controlled = {lifecycle.field for lifecycle in lifecycles.values()}
        for f in fields:
            if f.name in controlled and f.status is None:
                f.status = StatusConfig()

        # Find primary key
        primary_key = "id"
        for f in fields:
            if f.primary_key:
                primary_key = f.name
                break

        # Parse validators
        validators = [
            self._resolve_validator(v) for v in data.get("validators", [])
        ]

        # Parse defaults
        defaults = [
            self._resolve_default(d) for d in data.get("defaults", [])
        ]

        # Parse or generate abbreviation
        abbreviation = data.get("abbreviation")
        if not abbreviation:
            # Auto-generate from name (first 3 chars, uppercase)
            abbreviation = name[:3].upper()
        else:
            abbreviation = abbreviation.upper()

        # Parse hooks
        hooks = self._resolve_hooks(data.get("hooks", {}))

        # Determine label field: explicit YAML value, or auto-detect first 'name'-type field
        label_field: str | None = data.get("labelField")
        if not label_field:
            for f in fields:
                if f.type == "name":
                    label_field = f.name
                    break

        # Parse entity-level permissions (optional)
        entity_permissions = self._resolve_entity_permissions(data.get("permissions"), fields)

        return EntityModel(
            name=name,
            display_name=data.get("displayName", name),
            plural_name=data.get("pluralName", name + "s"),
            primary_key=primary_key,
            fields=fields,
            abbreviation=abbreviation,
            auditable=data.get("auditable", False),
            scope=data.get("scope", "tenant"),
            validators=validators,
            defaults=defaults,
            hooks=hooks,
            label_field=label_field,
            permissions=entity_permissions,
            is_draft=is_draft,
            description=data.get("description") or "",
            extensions=self._resolve_extensions(data.get("extensions"), f"entity '{name}'"),
            lifecycles=lifecycles,
        )

    def _resolve_extensions(self, data: Any, owner: str) -> dict[str, dict[str, Any]]:
        """Validate and copy an ``extensions`` map.

        The map is keyed by namespace and each value is an object owned by the
        host app. MetaForge checks only the shape, so a typo fails at load time
        instead of being silently dropped. The contents are deep-copied so
        entities that include the same block never share mutable state.
        """
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(
                f"{owner}: 'extensions' must be a map of namespace to object, "
                f"got {type(data).__name__}"
            )
        result: dict[str, dict[str, Any]] = {}
        for namespace, value in data.items():
            if not isinstance(namespace, str) or not EXTENSION_NAMESPACE_PATTERN.match(namespace):
                raise ValueError(
                    f"{owner}: extension namespace {namespace!r} must be lowercase, "
                    "start with a letter and use only a-z, 0-9, '_', '-' or '.'"
                )
            if value is None:
                value = {}
            if not isinstance(value, dict):
                raise ValueError(
                    f"{owner}: extensions.{namespace} must be an object, "
                    f"got {type(value).__name__}"
                )
            result[namespace] = copy.deepcopy(value)
        return result

    def _resolve_field(self, data: dict, entity_name: str = "") -> FieldDefinition:
        """Convert field dict to FieldDefinition."""
        name = data["name"]
        field_type = data.get("type", "string")

        # Generate display name from field name
        display_name = data.get("displayName", self._to_display_name(name))

        # Parse validation
        validation_data = data.get("validation", {})
        validation = ValidationRules(
            required=validation_data.get("required", False),
            min=validation_data.get("min"),
            max=validation_data.get("max"),
            min_length=validation_data.get("minLength"),
            max_length=validation_data.get("maxLength"),
            pattern=validation_data.get("pattern"),
        )

        # Parse relation config
        relation_data = data.get("relation")
        relation = None
        if relation_data:
            relation = RelationConfig(
                entity=relation_data.get("entity", ""),
                display_field=relation_data.get("displayField", "name"),
                on_delete=relation_data.get("onDelete", "restrict"),
            )
            # A required pointer to its own kind can never be filled for the
            # first record (MF-028, Engram ADR-0018 §4.2).
            if entity_name and relation.entity == entity_name and validation.required:
                raise ValueError(
                    f"field '{entity_name}.{name}': a relation to {entity_name} itself "
                    "can't be required, because the first record could never be saved "
                    "(it would have no other record to point at). Make it optional; "
                    "a top-level record leaves it empty."
                )

        # Status designation and per-option status metadata (ADR-0021)
        qualified = f"{entity_name}.{name}" if entity_name else name
        status = resolve_status(data.get("status"), field_name=qualified, field_type=field_type)
        for warning in check_options(data.get("options"), field_name=qualified):
            logger.warning(warning)

        # Parse field-level permissions (optional)
        perm_data = data.get("permissions")
        field_permissions = None
        if perm_data:
            field_permissions = FieldPermissions(
                read=perm_data.get("read", "readonly"),
                write=perm_data.get("write", "readonly"),
            )

        return FieldDefinition(
            name=name,
            type=field_type,
            display_name=display_name,
            primary_key=data.get("primaryKey", False),
            read_only=data.get("readOnly", False),
            default=data.get("default"),
            auto=data.get("auto"),
            options=data.get("options"),
            validation=validation,
            relation=relation,
            permissions=field_permissions,
            description=data.get("description") or "",
            extensions=self._resolve_extensions(
                data.get("extensions"),
                f"field '{entity_name}.{name}'" if entity_name else f"field '{name}'",
            ),
            status=status,
        )

    def _get_on(self, data: dict, default: list[str] | None = None) -> list[str]:
        """Extract the 'on' field from a YAML dict.

        PyYAML parses the bare key `on:` as boolean True, so we check
        both the string key "on" and the boolean key True.
        """
        if default is None:
            default = ["create", "update"]
        on = data.get("on") or data.get(True, default)
        if isinstance(on, str):
            on = [on]
        return on

    def _resolve_validator(self, data: dict) -> ValidatorConfig:
        """Convert validator dict to ValidatorConfig."""
        return ValidatorConfig(
            type=data["type"],
            params=data.get("params", {}),
            message=data.get("message", ""),
            code=data.get("code", ""),
            severity=data.get("severity", "error"),
            on=self._get_on(data),
            when=data.get("when"),
        )

    def _resolve_default(self, data: dict) -> DefaultConfig:
        """Convert default dict to DefaultConfig."""
        return DefaultConfig(
            field=data["field"],
            value=data.get("value"),
            expression=data.get("expression"),
            policy=data.get("policy", "default"),
            when=data.get("when"),
            on=self._get_on(data),
        )

    def _resolve_entity_permissions(
        self,
        data: dict | None,
        fields: list[FieldDefinition],
    ) -> "EntityPermissions | None":
        """Parse the entity-level permissions block from YAML.

        Returns None only when no permissions are configured at either the
        entity level or individual field level.
        """
        # Check if any field has inline permissions
        fields_with_perms = [f for f in fields if f.permissions]

        if not data and not fields_with_perms:
            return None

        # Parse access block (use defaults when block absent)
        access = data.get("access", {}) if data else {}
        entity_perms = EntityPermissions(
            read=access.get("read", "readonly"),
            create=access.get("create", "user"),
            update=access.get("update", "user"),
            delete=access.get("delete", "manager"),
        )

        # Parse fieldPolicies list into a dict keyed by field name
        for policy in (data.get("fieldPolicies", []) if data else []):
            field_name = policy.get("field")
            if not field_name:
                continue
            entity_perms.field_policies[field_name] = FieldPermissions(
                read=policy.get("read", "readonly"),
                write=policy.get("write", "readonly"),
            )

        # Promote inline field-level permissions (entity-level block takes precedence)
        for f in fields_with_perms:
            if f.name not in entity_perms.field_policies:
                entity_perms.field_policies[f.name] = f.permissions  # type: ignore[arg-type]

        return entity_perms

    def _resolve_hooks(self, data: dict) -> dict[str, list[HookConfig]]:
        """Convert hooks dict from YAML to HookConfig lists by hook point."""
        valid_points = ("beforeSave", "afterSave", "afterCommit", "beforeDelete")
        hooks: dict[str, list[HookConfig]] = {}
        for point, hook_list in data.items():
            if point not in valid_points:
                continue
            if isinstance(hook_list, list):
                hooks[point] = [self._resolve_hook(h) for h in hook_list]
        return hooks

    def _resolve_hook(self, data: dict) -> HookConfig:
        """Convert hook dict to HookConfig."""
        return HookConfig(
            name=data["name"],
            on=self._get_on(data),
            when=data.get("when"),
            description=data.get("description", ""),
        )

    def _to_display_name(self, name: str) -> str:
        """Convert camelCase to Title Case."""
        result = []
        for i, char in enumerate(name):
            if char.isupper() and i > 0:
                result.append(" ")
            result.append(char)
        return "".join(result).title()

    def get_entity(self, name: str) -> EntityModel | None:
        """Get a resolved entity by name."""
        return self.entities.get(name)

    def list_entities(self) -> list[str]:
        """List all entity names."""
        return list(self.entities.keys())
