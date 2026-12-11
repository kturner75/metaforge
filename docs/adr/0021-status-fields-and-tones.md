# ADR-0021: Status Fields, Tones, and the Status Filter

## Status
Accepted (Dec 11, 2026)

## Context

Engram's campaign page got a status filter on its Slices table (Engram PR 107, Dec 11): a row of small outlined buttons above the list, [All 5] [● 2 disputed] [● 1 to review] [● 2 approved]. One button per state that has items, in needs-action order, each with a dot in its state's color. Pressing one shows only those items and fills the button; pressing it again, or All, clears it. If the picked state empties, the list falls back to All. The list itself is sorted the same way, so what needs action comes first. Engram wrote this down as the `StatusFilter` pattern in its `docs/design/ui-principles.md`, serving principles 4 (lead with what needs action), 8 (readable contrast) and 9 (what can be pressed looks pressable).

Engram had to hand-code the state list, the colors and the order on that one screen. MetaForge's promise is that a list view comes from metadata, so any entity with a status should get the same filter with no screen code (MF-031).

### What MetaForge has today

- **Picklist options** are `{ value, label, color }` (`_defs.schema.json` `picklistOption`). `color` is a free-form string. Nothing in the backend, the frontend or the shipped metadata reads it, and no host (Engram, mfgen) sets it.
- **No notion of a status field.** A picklist named `status` is just a picklist. Kanban and the status charts pick their group-by field from view config.
- **Theme tokens** live in `frontend/src/App.css` (`--ink`, `--muted`, `--brand`, `--danger`, …). There are no tokens for status meaning.
- **Sorting** is by field value only (`sort: [{field, direction}]`), so a picklist sorts alphabetically by stored value.
- **Entity lifecycles** (ADR-0019, MF-012) are accepted but not built. Their sketch lists states as bare strings and names the field the lifecycle controls.

### What a state needs to carry

To draw the filter and sort the list, a view needs, for each possible value of a status field: its label, what it *means* (so the theme can pick a color), where it falls in needs-action order, and whether it is an end state. The decisions below put that on the option, and mark the field itself as a status.

## Decision

### 1. Status metadata lives on the option shape, and lifecycle states reuse it

A picklist option gains three optional properties:

```yaml
- name: status
  type: picklist
  status: true
  options:
    - value: lead
      label: Lead
      tone: info
    - value: active
      label: Active
      tone: success
    - value: inactive
      label: Inactive
      closed: true
```

- **`tone`**: one of `neutral`, `info`, `warning`, `success`, `danger`. Optional; an option without one is `neutral`.
- **`actionOrder`**: an integer; lower means it needs action sooner. Optional; see section 4 for the default.
- **`closed`**: `true` for end states (approved, cancelled, inactive). Optional, default `false`.

These are allowed on any picklist option, not only a status field's, so a kanban column or a badge can use the tone later without new metadata.

When MF-012 builds lifecycles, a lifecycle's states use this same shape. A bare string (`draft`) stays shorthand for `{ value: draft }`. Whether the states are written on the lifecycle and the field's options are derived from them, or the other way round, is MF-012's call; either way there is one list per field and it has this shape. A field a lifecycle controls is a status field without having to say so.

### 2. A fixed list of five tones; themes choose only the colors

The tone list is fixed for now: `neutral`, `info`, `warning`, `success`, `danger`. The schema enforces it, and the loader rejects anything else.

Metadata never carries a color. The frontend theme maps each tone to tokens (`--tone-neutral`, `--tone-info`, `--tone-warning`, `--tone-success`, `--tone-danger`), defined once in `App.css` alongside the existing tokens. Contrast is checked once, in the theme: a tone's dot or border must meet 3:1 against the surfaces it sits on (WCAG 2.2 non-text contrast), and button text stays in the foreground color, so labels read in every state whatever the tone. A dark theme, when MetaForge has one, maps the same five tones to its own colors.

The existing `color` property on picklist options is **deprecated**. The schema keeps accepting it for one minor release so no host's metadata breaks; the loader logs a deprecation warning and nothing reads it. It is removed in the release after.

### 3. A field is marked as a status; list views show the filter by default, with an override

A field carries a status designation:

```yaml
status: true                     # shorthand
status: { listFilter: false }    # a status, but list views don't show the filter by default
```

Rules, checked at load time:

- Only `picklist` fields can be a status (not `multi_picklist`: a record is in one state at a time).
- An entity may have more than one status field (ADR-0019 already allows several lifecycles, such as collection status and delivery status). The **first** status field in field order is the entity's *primary* status, which is the one list views use by default.
- `status` is returned by `GET /api/metadata/{entity}` and by the MCP `get_entity_metadata` tool, with the option properties above, so hosts and agents read the same thing.

**Default behavior.** A query view in the `grid`, `card-list` or `search-list` style whose entity has a primary status with `listFilter` not set to `false` shows the status filter above the list, and, when the view declares no `data.sort`, sorts the list in needs-action order.

**Opt-in styles.** `kanban` and `calendar` views don't show the filter by default, but can turn it on with `styleConfig.statusFilter` (below). On a calendar it limits which events show; its counts cover every record the view loads, not just the month on screen, because the month is the calendar's own state and the counts come from the server. On a kanban board it limits which cards show; when the board is grouped by the same status field, pressing a state leaves just that column. `tree` doesn't take the filter for now: hiding a parent would hide its children, and there is no agreed rule for that yet.

**Override on the view.** A view can turn the filter off, point it at another status field, or hide closed records until someone picks them:

```yaml
styleConfig:
  statusFilter: false                    # off for this view

styleConfig:
  statusFilter:
    field: deliveryStatus                # a different status field (must be a status)
    hideClosed: true                     # "All" counts and shows open states only; closed states keep their buttons
```

The view setting wins over the field's `listFilter`, so a field can be off by default and one view can still turn it on with `statusFilter: true` or `statusFilter: { field: ... }`.

### 4. Needs-action order

The filter's buttons and the default sort both follow one order: open states before closed ones, then by `actionOrder`, then by the order the options are declared. With no `actionOrder` anywhere, that is simply "declared order, closed states last", which suits most entities without any extra metadata. `actionOrder` is for when the declared order follows the life of a record (draft, submitted, approved) but the needs-action order differs (submitted first).

The sort runs on the server, so it holds across pages: a sort spec gains an optional `by: actionOrder` (`{ field: status, by: actionOrder }`), which the persistence adapters turn into a `CASE` over the field's options. Clicking a column header replaces it, as with any default sort.

### 5. How the filter behaves and where its counts come from

MetaForge's filter follows Engram's `StatusFilter` pattern exactly: All N first; one outlined button per state that has records, in needs-action order, with a dot in its tone; pressing one filters and fills it; pressing it again, or All, clears it; if the picked state empties, it falls back to All. Labels come from the option's `label`.

The counts cover the whole result set, not the current page. The frontend gets them from the aggregate endpoint (`count` grouped by the status field) under the same filters the list uses, including `contextFilter` and any user filters, but leaving out the status filter itself, so the other buttons keep their counts while one is pressed. The picked state is applied as an ordinary filter on the list query.

Two edge cases, settled in the build: the query API takes one level of conditions, so a view whose own filter is an `or` of several conditions shows no status filter (adding an `and` condition would change what it means). And a view with `hideClosed` doesn't show records that have no status, since the list query leaves out closed values with `notIn`, which skips empty values too; with a default on the field (as the demo Contact has), that case is rare.

## Consequences

### Positive
- Any entity with a status field gets the filter and a needs-action sort in every grid, card list and search list, with no screen code. Kanban boards and calendars can turn it on with one line.
- Tones carry meaning instead of colors, so a theme change, a dark mode or a contrast fix happens once, in the theme.
- Lifecycle states (MF-012) arrive with their presentation already defined.
- Hosts (Engram, mfgen) and agents read status metadata through the same API and MCP output.

### Negative
- Picklist options grow three properties, and authors (and AI) have to learn what a tone is for.
- The list needs one extra aggregate query for the counts.
- Five tones may prove too few. Adding a tone later is a schema change plus a theme token, not a breaking one.

### Risks
- `actionOrder` and declared order can disagree in ways that surprise an author. The loader could warn when `actionOrder` values repeat; it does not reject them.
- An entity with many states (ten or more) gives a long row of buttons. The filter only shows states that have records, which limits it in practice; a "more" overflow is left until a real entity needs it.

### Alternatives Considered
- **Colors on options (keeping `color`).** Rejected: hex values in metadata can't follow a theme or dark mode, and contrast would be checked per option by each author instead of once.
- **A theme-extensible tone list.** Rejected for now: a fixed list keeps metadata portable between apps and lets the loader validate it. Revisit if a real app needs a sixth meaning.
- **Opting in on each view instead of a field designation.** Rejected: every list view would repeat the same line, and new views would miss it. The field says what it is; views only say when they differ.
- **Detecting status by name (a picklist called `status`).** Rejected: names vary (`stage`, `state`, `deliveryStatus`) and an implicit rule is hard for AI authors to predict.
- **Deriving needs-action order from tone (danger first, success last).** Rejected as the default: tone says what a state means, not how urgent it is, and an "info" state can need action before a "warning" one. Declared order is more predictable.

### Implementation outline (after acceptance)
1. Backend: schema (`picklistOption` tone/actionOrder/closed, `fieldDef.status`, `color` deprecation), loader checks, API and MCP output, `by: actionOrder` sort in both adapters, tests.
2. Frontend: `--tone-*` theme tokens with a contrast test, a `StatusFilter` component, wiring into grid, card list and search list (counts from the aggregate endpoint, view override), tests.
3. Metadata and docs: tones on the demo Contact `status`, CLAUDE.md and `docs/` notes, version bump.

### Dependencies
- ADR-0008 (UI component configuration), ADR-0019 (entity lifecycles), Engram `docs/design/ui-principles.md` (StatusFilter pattern, principles 4, 8, 9)
