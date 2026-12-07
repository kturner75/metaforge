# ADR-0018: Record Labels

## Status
Proposed

## Context

Hosts keep needing to show one record instance by a human-readable name, without knowing anything about the entity: a breadcrumb, a parent above a focused record, a card for each child, a chip for each `refers_to` link, a line in a review list, a reference inside an interview prompt. Engram's planned drill-down view (EN-074) needs all of these at once, for any campaign schema.

Most entities have such a name, separate from the generated primary key. Sometimes it is one field (`legalName`). Sometimes it is several (`lastName, firstName`). Sometimes it only makes sense with its parent: a plan year is "Acme Dental (Jan 2026)", made of the parent plan's name and the record's own effective date.

### What MetaForge has today

MetaForge already has a single-field version of this:

- **`labelField` on the entity.** `entity.schema.json` allows it; `MetadataLoader` reads it into `EntityModel.label_field` ("Human-readable record label for breadcrumbs and titles"). If it is not declared, the loader picks the first `name`-type field. `GET /api/metadata/{entity}` returns it.
- **Frontend helpers.** `frontend/src/lib/entityUtils.ts` has `getLabelField()` (declared, then first `name` field, then `id`) and `getRecordLabel()`. `EntityCrudScreen` uses them for the breadcrumb.
- **Composite labels by stored computed field.** `contact.yaml` declares a read-only `fullName` field, fills it with a `concat(firstName, " ", lastName)` default (`policy: overwrite`, on create and update), and points `labelField` at it.
- **`displayField` on relations.** Each relation field names the column to show for the target record. It defaults to the literal `name`. The persistence layers select that column and add `{field}_display` to each row; if the target has no such column the lookup quietly returns nothing.
- **Message templates (ADR-0005).** `{field}`, `{field:raw}`, `{field:label}` and `{original.field}` placeholders, with presentation by type (picklist labels, formatted dates, a relation shown by its display field).
- **`titleField` on view styles (ADR-0008).** Per view, for cards, kanban, search lists and calendars.

Gaps:

- A label can only be one field. Anything else needs a stored column and a default, which goes stale when it depends on a parent.
- `labelField` is not checked at load time. Engram's modeler checks it itself (`modeler/checks.py`).
- The MCP `get_entity_metadata` tool does not return `labelField`.
- A relation's `displayField` is set independently of the target's `labelField`, and the `name` default fails silently for targets without a `name` column. Engram's modeler works around this by copying the parent's `labelField` into each new link's `displayField`.
- There is no shared function that turns a record into its label, so each consumer writes its own.

### What the hosts do today

- **Engram.** `interview/state.py` `record_label()` joins the record's *identity* fields with spaces (identity comes from collection config, else `labelField`), and falls back to "Line Item 2". The review screens and interview prompts use it. `campaigns/drafts.py` names the campaign after the root record's `labelField` value (EN-029). The modeler shows `labelField` as "Shown as".
- **mfgen.** Its UI passes `labelField` to the recipe wizard, and `QuickPoolCreator` *writes* pasted values into the `labelField` field to make pool records quickly.

Two consequences matter for this decision. Engram mixes up "how a record is named" with "how a record is matched across sources". And both hosts treat `labelField` as a field you can write to, not only read.

## Decision

### 1. Keep `labelField` as the writable single field
`labelField` stays as it is: the one field that best names a record, and the one a host fills when it creates a record from just a name (mfgen quick paste, Engram's "what should we call it?"). It is also the field to sort and search by. Nothing here changes its meaning.

The loader now rejects a `labelField` that names no field on the entity (after blocks are expanded). The MCP `get_entity_metadata` tool returns it, like the HTTP API already does.

### 2. Add an optional `recordLabel` template
An entity may declare `recordLabel`, a display template:

```yaml
entity: Contact
labelField: lastName
recordLabel: "{lastName}, {firstName}"
```

The template uses ADR-0005's placeholder syntax and presentation rules, so `{status}` shows the picklist label and `{hireDate}` shows a formatted date. `{field:raw}` is allowed. `{field:label}` (the field's caption) and `{original.*}` are not, because neither makes sense in a record's name.

It is read-only. A host that needs to *write* a name writes `labelField`.

### 3. A parent or linked record contributes through its relation field
A token that names a relation field renders the target record's label, as ADR-0005 already says a relation is presented by its display:

```yaml
entity: PlanYear
recordLabel: "{planId} [({effectiveFrom:month})]"
fields:
  - name: planId
    type: relation
    relation: { entity: Plan, onDelete: cascade }
  - name: effectiveFrom
    type: date
```

renders "Acme Dental (Jan 2026)". The token uses the relation *field*, not the target entity's name, because an entity can link to the same type twice (`billToId`, `shipToId`).

Dotted paths into a related record's other fields (`{planId.carrier}`) are left out for now. The target's own label covers the cases we have; paths can come later without changing the syntax.

### 4. A short list of named formats
A modifier after the colon picks a named format: `date` (the default for dates), `month` ("Jan 2026"), `year`, `iso`. Named formats behave the same in Python and TypeScript. Free-form patterns like `%b %Y` are left out, because strftime and `Intl` patterns differ and a template would render differently on each side.

### 5. Optional sections
Text in square brackets is dropped when any token inside it renders empty. `"{planId} [({effectiveFrom:month})]"` becomes "Acme Dental" until the date is known, instead of "Acme Dental ()". After rendering, whitespace is collapsed and the ends trimmed. A literal bracket is written `\[`.

### 6. One fallback chain
A record's label is the first non-empty result of:

1. `recordLabel`, rendered;
2. the value of `labelField` (declared, or the first `name`-type field the loader picks);
3. `"{displayName} {primary key}"`, for example "Plan Year 42".

The chain lives in MetaForge, so every host gets the same answer. A host can still put its own words around it (Engram's "Line Item 2" for a record that does not have a key yet).

### 7. Computed on read, never stored
The label is rendered when it is asked for. It is not a column and is never written. That keeps a child's label correct the moment its parent is renamed, and needs no migration when a template changes.

The cost is that a template label cannot be sorted or filtered in SQL. When an entity needs that, the existing pattern still applies: a read-only field filled by a default (like `Contact.fullName`), with `labelField` pointing at it.

### 8. A pure rendering function in the light core
`metaforge.labels.render_label(entity, values, related_labels=...)` takes plain values and returns a string. It does not touch the database, so Engram can label interview records whose values live in its own claim store, and mfgen can label preview rows before they are saved.

The persistence layers feed it in batches: one query per target entity per page, as `{field}_display` already works, never one query per row. Parent tokens nest at most three levels deep, which covers plan → plan year → enrollment. The loader rejects a template cycle (A's label uses B, B's uses A) and any token that names no field. A token that names a relation to the entity itself (`{parentLineId}` on InvoiceLine) is a cycle under that rule and is rejected too; a nested type puts its owner in its label instead (`{invoiceId} › {sku}`), as Engram ADR-0018 settles for self-links.

The API adds `_label` to each row and `{field}_label` for each relation field only when a query asks for labels, so existing responses don't change and queries that don't need labels skip the parent lookups. The frontend's `getRecordLabel()` reads `_label` first and keeps its current single-field logic as the fallback.

### 9. A relation's default display becomes the target's label
When a relation does not declare `displayField`, it shows the target record's label (rule 6) instead of the literal `name` column. A declared `displayField` keeps working exactly as it does today. This removes the silent blank for targets without a `name` column, and the need for hosts to copy `labelField` into each link.

### 10. A label is not a key
A label is for people: it need not be unique, it can change, and it may depend on a parent. Matching the same record across sources (Engram's collection `identity`), deduplication and upserts need a natural key, which is unique and stable. That is a separate concept and gets its own ADR if MetaForge takes it on. Neither one defaults to the other inside MetaForge. A host may still choose to use `labelField` as its identity when nothing else is configured, as Engram does today.

## Consumers

- **Engram drill-down (EN-074):** breadcrumb, parent, focused record, child cards and `refers_to` chips all use the record label, so the view stays generic.
- **Engram review screens and interview prompts:** `record_label()` can call `render_label()` and keep `identity` only for matching.
- **Engram campaign subject (EN-029):** keeps using the `labelField` value, which is a value someone entered, not a display string.
- **mfgen:** previews and pool pickers show the record label. Quick paste keeps writing `labelField`.
- **MetaForge UI:** breadcrumbs, relation selects and the tree view's default node label.

## Alternatives Considered

- **Let `labelField` take a template.** One key instead of two. But mfgen and Engram write to `labelField`, and you can't write to a template, so every consumer would need to check which kind it has. Rejected.
- **A list of fields (`labelFields: [lastName, firstName]`) with a separator.** Simple and easy to validate, but it can't write "Last, First", can't format a date, and can't say where a parent's name goes.
- **An expression in the ADR-0002 DSL (`concat(lastName, ", ", firstName)`).** More power (`if`, `coalesce`), and the evaluator exists. But it is noisier to read and write, doesn't present picklists and dates the ADR-0005 way, and has no clean way to bring in a parent's label. A `recordLabelExpression` could be added later for the rare case that needs logic.
- **Only stored computed fields (today's `Contact.fullName` pattern).** Sortable and searchable, already works. But it needs a column and a default per entity, and a label that uses a parent goes stale when the parent changes. Kept as the escape hatch for sorting (rule 7), not as the main answer.
- **Let each host keep its own label in `extensions` (ADR-0016).** No MetaForge change, but every host writes its own renderer and the answers drift apart, which is what this ADR is meant to stop.
- **Call the key `label`.** Shorter, but on a field `label` already means the caption (ADR-0005, `{field:label}`), and `displayName` already names the entity type. `recordLabel` says which one it is.

## Consequences

### Positive
- Any record can be named generically, which the drill-down view and similar screens need.
- One rendering path for MetaForge's UI, Engram and mfgen, instead of three.
- Parent-based labels stay correct without stored copies or migrations.
- Existing YAML keeps working: `labelField`, inference and declared `displayField` values behave as before.

### Negative
- Template labels can't be sorted or searched in SQL; those entities still need a stored field.
- Showing a page of children with parent-based labels costs extra queries (bounded per target entity, not per row).
- A small template grammar to keep identical in Python and TypeScript (brackets, named formats), unless the frontend always uses the server's `_label`.
- `entity.schema.json` must allow `recordLabel` (the entity object has `additionalProperties: false`).

### Risks
- Changing the default relation display from `name` to the target's label can change what existing screens show where a target has a `name` column but a different `labelField`. Mitigation: the loader can log relations that rely on the default, and an entity can pin `displayField: name`.

## Related ADRs

- ADR-0002: Expression Language DSL (alternative considered)
- ADR-0003: Defaulting Lifecycle (stored computed fields)
- ADR-0005: Message Interpolation (placeholder syntax and presentation)
- ADR-0008: UI Component Configuration (`titleField` per view)
- ADR-0016: Extensions Map (alternative considered)
