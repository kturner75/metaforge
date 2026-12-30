"""Plan a delete through every relation's ``onDelete`` rule, all the way down.

Deleting a record runs the delete rules of everything that points at it, and of
everything that points at *those* records, recursively (MF-028, Engram
ADR-0018 §4.1). A cascade from Plan to Plan Year to Enrollment, or a bundle
line with component lines that have components of their own, is removed in one
delete.

The plan is worked out before anything changes:

1. **Collect** every record that cascades from the one being deleted. A record
   already collected is never visited again, so a loop of cascades (a type that
   points at itself, or two types that point at each other) ends.
2. **Check** the ``restrict`` and ``setNull`` rules against the records that
   *survive* the delete. A record that is being deleted anyway doesn't block it:
   a credit line that restricts the line it reverses goes when both sit on the
   deleted invoice.
3. **Apply** only when nothing blocks: null the pointers, then delete the
   collected records, deepest first. The record itself is left to the caller,
   ``delete_with_relations()``, which commits or undoes all of it together. A
   blocked delete changes nothing.

The planner is database-agnostic. Each adapter supplies one lookup,
``select_ids(entity, fk_field, values)``, returning the primary keys of the
rows of ``entity`` whose ``fk_field`` is one of ``values``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from metaforge.metadata.loader import EntityModel, FieldDefinition

if TYPE_CHECKING:
    from metaforge.persistence.adapter import PersistenceAdapter

SelectIds = Callable[[EntityModel, str, list[Any]], list[Any]]

# Keep IN (...) lists well under SQLite's oldest parameter cap (999).
CHUNK_SIZE = 500


def chunks(values: list[Any], size: int = CHUNK_SIZE) -> Iterable[list[Any]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


@dataclass
class DeletePlan:
    """What a delete would do, worked out before anything changes."""

    errors: list[str] = field(default_factory=list)
    # (entity, primary keys) batches in the order they were found; apply in reverse.
    deletes: list[tuple[EntityModel, list[Any]]] = field(default_factory=list)
    # (entity, fk field, primary keys of the surviving rows to null)
    nullify: list[tuple[EntityModel, str, list[Any]]] = field(default_factory=list)

    @property
    def deleted_count(self) -> int:
        return sum(len(ids) for _, ids in self.deletes)


def _incoming(metadata_loader: Any) -> dict[str, list[tuple[EntityModel, FieldDefinition]]]:
    """Relation fields keyed by the entity they point at."""
    incoming: dict[str, list[tuple[EntityModel, FieldDefinition]]] = {}
    for name in metadata_loader.list_entities():
        other = metadata_loader.get_entity(name)
        if not other:
            continue
        for f in other.fields:
            if f.type == "relation" and f.relation and f.relation.entity:
                incoming.setdefault(f.relation.entity, []).append((other, f))
    return incoming


def plan_delete(
    entity: EntityModel,
    id: Any,
    metadata_loader: Any,
    select_ids: SelectIds,
) -> DeletePlan:
    """Work out every change deleting ``entity``/``id`` implies, or why it can't happen."""
    plan = DeletePlan()
    incoming = _incoming(metadata_loader)
    entities: dict[str, EntityModel] = {entity.name: entity}

    # Records being deleted, by entity. Keyed by str() so an integer key read
    # back from the database matches the string id the caller passed in.
    deleting: dict[str, dict[str, Any]] = {entity.name: {str(id): id}}

    # 1. Collect the cascade, breadth first, each record once.
    queue: list[tuple[EntityModel, list[Any]]] = [(entity, [id])]
    while queue:
        target, batch = queue.pop(0)
        for other, f in incoming.get(target.name, []):
            if f.relation.on_delete != "cascade":
                continue
            seen = deleting.setdefault(other.name, {})
            entities[other.name] = other
            found = []
            for key in select_ids(other, f.name, batch):
                if str(key) not in seen:
                    seen[str(key)] = key
                    found.append(key)
            if found:
                plan.deletes.append((other, found))
                queue.append((other, found))

    # 2. Check restrict / setNull against the rows that survive.
    # The record itself is checked on its own so its messages read as before.
    groups: list[tuple[EntityModel, list[Any], bool]] = [(entity, [id], True)]
    for target_name, ids in deleting.items():
        rest = [v for k, v in ids.items() if not (target_name == entity.name and k == str(id))]
        if rest:
            groups.append((entities[target_name], rest, False))

    for target, values, is_root in groups:
        for other, f in incoming.get(target.name, []):
            rule = f.relation.on_delete
            if rule == "cascade":
                continue
            going = deleting.get(other.name, {})
            survivors = [k for k in select_ids(other, f.name, values) if str(k) not in going]
            if not survivors:
                continue
            if rule == "setNull":
                if f.validation.required:
                    plan.errors.append(
                        f"Cannot delete: {other.name}.{f.name} "
                        f"is required and cannot be set to null"
                    )
                else:
                    plan.nullify.append((other, f.name, survivors))
            else:  # restrict, and anything unknown is treated as restrict
                if is_root:
                    plan.errors.append(
                        f"Cannot delete: {len(survivors)} {other.plural_name} "
                        f"reference this {entity.name}"
                    )
                else:
                    plan.errors.append(
                        f"Cannot delete: {len(survivors)} {other.plural_name} "
                        f"reference {target.plural_name} that would be deleted "
                        f"along with this {entity.name}"
                    )

    plan.errors = list(dict.fromkeys(plan.errors))
    # The record itself is not in plan.deletes: the caller deletes it.
    return plan


class _NotDeleted(Exception):
    """Ends the block below, so what it changed is undone."""


def delete_with_relations(
    adapter: PersistenceAdapter, entity: EntityModel, id: str, metadata_loader: Any
) -> tuple[bool, list[str]]:
    """Run the delete rules, delete the record and commit: all of it, or none.

    Returns:
        Whether the record was deleted, and the rules that stopped it if any did
    """
    errors: list[str] = []
    try:
        with adapter.undo_on_error(then_commit=True):
            errors = adapter.handle_delete_relations(entity, id, metadata_loader)
            if errors or not adapter.delete_no_commit(entity, id):
                raise _NotDeleted
    except _NotDeleted:
        return False, errors
    return True, []
