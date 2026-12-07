# ADR-0020: Deletes Follow Every Relation Rule All the Way Down; a Relation to Its Own Entity Is Never Required

## Status
Proposed

Written for MF-028 on 2026-12-07. Builds step 1 of Engram ADR-0018 (self-links as hierarchy or reference), sections 4.1 and 4.2.

## Context

Relations carry an `onDelete` rule: `restrict`, `cascade` or `setNull`. Before this change, `handle_delete_relations` in both persistence adapters looked only at records pointing **directly** at the one being deleted:

- A `cascade` ran one `DELETE ... WHERE fk = ?` on the direct children. The children's own rules never ran, so deleting a Plan removed its Plan Years but left their Enrollments behind. Nothing caught it, because MetaForge creates no database foreign keys.
- Each cascade and each `setNull` **committed on its own**. If a later relation then returned a `restrict` error, the API answered 422 but the children were already gone.
- `restrict` counted every pointer, including pointers from records that the same delete was about to remove.

Self-links make this sharper. Engram ADR-0018 lets a type contain records of its own kind (a bundle line with component lines under it, a department tree), so a hierarchy can be any depth, and data can even hold a loop (A under B, B under A).

A relation from an entity to itself that is `required` can never be satisfied for the first record: there is no other record yet to point at. Today such metadata loads, and the first save fails with a validation error that doesn't say why.

## Decision

### 1. Plan the whole delete, then apply it

`metaforge.persistence.cascade.plan_delete()` works out everything a delete implies before anything changes:

1. **Collect.** Starting from the record, follow every `cascade` relation that points at it, then every `cascade` that points at those records, breadth first. Each record is visited once (keyed by entity and primary key), so loops in the metadata (a type to itself, two types to each other) and loops in the data both end.
2. **Check.** Run the `restrict` and `setNull` rules for every collected record, counting only rows that **survive** the delete. A credit line that restricts the line it reverses doesn't block deleting the invoice both sit on. A `setNull` on a required field is still an error.
3. **Apply** only when no rule blocks: null the surviving pointers, then delete the collected records, deepest batch first. The record itself is still deleted by the caller, which commits, as before.

Nothing inside `handle_delete_relations` commits any more, so a blocked delete leaves the database exactly as it was.

The planner is database-agnostic. Each adapter supplies one lookup, `_select_referencing_ids(entity, fk_field, values)`, plus `_delete_ids` and `_nullify_ids`. Lookups and writes go in `IN (...)` batches of 500, under SQLite's oldest parameter limit, so a wide tree costs one query per relation per level, not one per record.

Messages: a block on the record itself reads as before ("Cannot delete: 1 Contacts reference this Company"). A block further down says where it is ("Cannot delete: 1 Claims reference Enrollments that would be deleted along with this Plan").

### 2. The loader rejects a required relation to the entity itself

`MetadataLoader` raises at load time for a `relation` field whose target is its own entity and whose `validation.required` is true, saying the first record could never be saved. An optional self-relation is fine: a top-level record leaves it empty.

### 3. DDL intake keeps a `NOT NULL` self key optional

Intake used to map every `NOT NULL` foreign key to `required: true`. For a key to its own table that would now produce metadata the loader refuses, so intake leaves it optional and adds a note on the field ("NOT NULL key to its own table kept optional"). This matches Engram ADR-0018 rule 1, where such a key imports as a reference flagged for a look.

## Alternatives Considered

- **Recurse inside the existing per-relation loop.** Smallest diff, but a `restrict` found three levels down would arrive after the upper levels were already deleted and committed. Rejected for the plan-then-apply split.
- **Real database foreign keys with `ON DELETE CASCADE`.** Would recurse for free in PostgreSQL, but MetaForge creates no foreign keys today, SQLite enforces them only with a pragma, and `restrict` needs MetaForge's own messages. A bigger change than this step needs.
- **A depth limit instead of a visited set.** Simple, but it would silently stop on a deep legitimate tree and still repeat work on a loop. The visited set handles both.
- **Reject a required self-relation only when it also cascades.** The problem is the same whatever the delete rule: the first record can't be saved.

## Consequences

### Positive
- Deleting a record removes everything that belongs to it, at any depth, including self-hierarchies.
- A blocked delete no longer leaves half its children deleted.
- Pointers from records that are going anyway no longer block a delete.
- Metadata that can never hold its first record fails at load with a clear reason.

### Negative
- A delete now reads every relation pointing at each collected entity, so a large tree costs more queries than the old single statement (still batched, never per record).
- Metadata that already had a required self-relation stops loading and must be made optional.

### Risks
- **A cascade that wasn't meant as ownership** now reaches further than before. That was always the stated rule; it just wasn't applied below the first level.
- **Lookups that fail are treated as "nothing refers"**, as before (for example a draft entity whose table was never created). In PostgreSQL a failed statement aborts the transaction, so the caller's delete would then fail loudly rather than silently.

## Related ADRs

- ADR-0009: Hook System (the delete endpoint's order: validators, `beforeDelete` hooks, relation rules, delete)
- ADR-0017: Shared Schema Intake (where the `NOT NULL` self key rule lands)
- ADR-0018: Record Labels (a self-relation token counts as a cycle; see its section 8)
- Engram ADR-0018: Self-Links Are Either a Hierarchy or a Reference
