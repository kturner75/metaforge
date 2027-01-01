# AGENTS.md

Instructions for coding agents working in MetaForge: a metadata-driven full-stack framework (FastAPI backend in `backend/`, React and TypeScript frontend in `frontend/`, YAML metadata in `metadata/`).

## Start here: Notion is the source of truth

Kevin keeps decisions, guidance and backlogs in Notion so that every agent can reach them. Read these through the Notion MCP before you plan a change:

- **Start here:** https://www.notion.so/436064dd143281228490e876aa105b36 (how Kevin works, where things live, the rules every project follows)
- **ADRs (all decisions):** https://www.notion.so/436064dd1432811f9d2cfe669f203e5a — filter by Project = MetaForge. This repo's ADRs are MF-ADR-0001 to MF-ADR-0021. ADRs live only in Notion; there is no `docs/adr/` here any more.
- **Tasks (one shared backlog):** https://www.notion.so/3d0064dd143280c1a8d4d070d92fbf3f — this project's cards start with `MF-`.
- **Project page and brief:** https://www.notion.so/3f4064dd14328188822cd684ae6f6926
- **Guidance docs (vision, roadmap, UI principles):** the Docs database, linked from the project page.

Docs split (CP-ADR-005): what changes with the code or is needed to build and run lives here (README, CONTRIBUTING, changelog, test setup, this file). Intent and guidance live in Notion.

`CLAUDE.md` is a symlink to this file (CP-ADR-003). Edit `AGENTS.md` only.

## Critical rules (backup copy; Start here is the full list)

- Every new branch gets a **draft PR**. All work merges to `main`, and a merge waits on Kevin's yes.
- Read the ADRs that touch your change before changing code, and link the ADR key (for example MF-ADR-0019) in the PR. A new decision is a new ADR in Notion, never a file in this repo.
- Keep the Notion card's Status current as work moves. Mark it Done only when the work is merged.
- Follow-ups, known gaps and "later" work become cards on this project's Notion backlog. Check for a duplicate card first, and give a new card the next free `MF-###` key (highest existing key for the prefix, searched across all statuses, plus one).
- Never commit secrets, API keys or `.env` files.

A bare `ADR-0009` in code comments, tests or repo docs means `MF-ADR-0009` in Notion.

## Project Overview

MetaForge is a metadata-driven full-stack framework for data-centric web applications (CRMs, admin panels, dashboards). Metadata in YAML is the single source of truth for entities, fields, validations, and UI behavior. See MetaForge Vision in Notion (https://www.notion.so/436064dd1432810c88f2ee6e9abfa981) for the full vision, architecture, and AI roadmap.

## Development Commands

### Backend (from `/backend`)
```bash
pip install -e ".[dev]"      # Install with dev dependencies
uvicorn metaforge.api:app --reload  # Run dev server on :8000
pytest                       # Run tests
pytest tests/test_foo.py -k test_name  # Run single test
ruff check src               # Lint
ruff format src              # Format
```

### Frontend (from `/frontend`)
```bash
npm install                  # Install dependencies
npm run dev                  # Run dev server on :5173
npm run build                # Production build
npm test                     # Run tests
npm run lint                 # Lint
```

On every pull request and on pushes to `main`, `.github/workflows/tests.yml` runs two checks:
`backend` (`uv lock --check`, `uv sync --frozen --extra dev`, `ruff check src`, `pytest`) and
`frontend` (`npm ci`, `npm test -- --run`, `npm run build`). The backend tests run there with a
PostgreSQL 17 service, so both PostgreSQL and SQLite are tested. A local run skips the PostgreSQL
tests unless `DATABASE_URL` points at a PostgreSQL database.

## Releases
Bump `version` in `backend/pyproject.toml` (and `__version__` in `metaforge/__init__.py`), then run
`uv lock` in `backend/` and commit `backend/uv.lock` with the version bump in a PR.
When it merges, `.github/workflows/tag-release.yml` pushes the matching `vX.Y.Z` tag, which mfgen
and Engram pin. No manual tagging.

## Tech Stack

- **Backend**: Python 3.12+, FastAPI, SQLAlchemy (SQLite for dev, PostgreSQL for prod)
- **Frontend**: React 18, TanStack Query, Vite, TypeScript
- **Metadata**: YAML files in `/metadata/` directory

## Architecture

### Metadata-Driven Design
- Entities defined in `/metadata/entities/*.yaml`
- Reusable blocks in `/metadata/blocks/*.yaml` (AuditTrail, AddressBlock, ContactInfo)
- Runtime user-saved views stored in database

### Rich Field Types
`text`, `name`, `description`, `email`, `phone`, `url`, `checkbox`, `picklist`, `multi_picklist`, `date`, `datetime`, `currency`, `percent`, `number`, `address`, `attachment`, `relation`

### API Pattern
- Generic query: `POST /query/{entity}` with fields, filter, sort, groupBy, aggregate
- Standard REST CRUD: `POST/GET/PUT/DELETE /entities/{entity}`

### Key React Components
- `<EntityGrid>` - Auto-generates columns/formatters/filters from metadata
- `<EntityForm>` - Create/edit with validation from metadata
- `<EntityDetail>` - Display entity details

## Design Goals
- Monolith-first for simplicity
- Framework handles 80-90% of CRUD/UI boilerplate
- End-users customize filters/views/dashboards without dev intervention
- AI-assisted entity/screen generation at dev-time

## Style Implementation Status

Each style belongs to a data pattern and is registered in `frontend/src/components/styles/index.ts`.
Cross-cutting features (contextFilter, compact mode) work across all implemented styles.

### Completed
| Pattern | Style | Component | YAML example |
|-----------|---------------|---------------|-------------------------------|
| query | grid | QueryGrid | contact-grid.yaml |
| query | card-list | CardList | contact-cards.yaml |
| query | search-list | SearchList | contact-search-list.yaml |
| query | kanban | KanbanBoard | contact-kanban.yaml |
| record | detail | RecordDetail | contact-detail.yaml |
| record | form | RecordForm | contact-form.yaml |
| aggregate | kpi-card | KpiCard | contact-count.yaml |
| aggregate | bar-chart | BarChart | contact-status-bar.yaml |
| aggregate | pie-chart | PieChart | contact-status-pie.yaml |
| aggregate | summary-grid | SummaryGrid | contact-status-summary.yaml |
| compose | detail-page | DetailPage | company-detail-page.yaml |
| compose | dashboard | Dashboard | contacts-dashboard.yaml |
| query | tree | TreeView | category-tree.yaml |
| query | calendar | CalendarView | contact-calendar.yaml |
| aggregate | time-series | TimeSeries | contact-created-timeseries.yaml |
| aggregate | funnel | Funnel | contact-status-funnel.yaml |

All 16 styles are implemented. The backend aggregate endpoint supports `dateTrunc` for time bucketing.
A Category entity with self-referential `parentId` was added for tree-view demonstration.

## Entity Lifecycle Hooks (MF-ADR-0009)

Hooks provide extension points in the entity save/delete lifecycle for logic beyond defaults and validation.

### Hook Points
- **`beforeSave`**: After validation, before persist. Can modify record or abort.
- **`afterSave`**: After persist, same transaction. Can update related records or abort (rolls back).
- **`afterCommit`**: After commit, fire-and-forget. For notifications, external syncs.
- **`beforeDelete`**: Before delete. Can abort.

### Key Files
- `backend/src/metaforge/hooks/types.py` — `HookContext`, `HookResult`, `HookDefinition`
- `backend/src/metaforge/hooks/registry.py` — `HookRegistry` + `@hook` decorator
- `backend/src/metaforge/hooks/service.py` — `HookService` orchestration
- `backend/src/metaforge/hooks/__init__.py` — Public API, `register_builtin_hooks()`

### Declaring Hooks in Entity YAML
```yaml
hooks:
  beforeSave:
    - name: computeContractValue
      on: [create, update]
      when: 'amount > 0'
      description: "Recalculate total value"
```

### Registering Hook Implementations
```python
from metaforge.hooks import hook, HookContext, HookResult

@hook("computeContractValue")
async def compute_contract_value(ctx: HookContext) -> HookResult:
    return HookResult(update={"totalValue": computed_total})
```

## Navigation & Screens (MF-ADR-0011)

Screens are defined in `metadata/screens/*.yaml` and are the routable entry points for the application.
Each screen has a `type` (entity, dashboard, admin, custom), navigation placement (`nav.section`, `nav.order`, `nav.icon`),
and optional view config references (`views.list`, `views.detail`, etc.).

- **Backend**: `ScreenConfigLoader` loads YAML, `GET /api/navigation` returns permission-filtered nav tree, `GET /api/screens/:slug` returns screen definition
- **Frontend**: `useNavigation()` hook drives the `Sidebar` (sections with icons), `useScreen()` provides screen config to `EntityCrudScreen`
- **Auto-generation**: Entities without screen YAML get default screens in an "Entities" section
- **Backward compatibility**: `routeConfig.ts` serves as final fallback for entity name resolution

## Status Fields & Tones (MF-ADR-0021)

A picklist option can carry a **tone** (`neutral` default, `info`, `warning`, `success`, `danger`:
what the state means, never a color), an **actionOrder** (lower needs action sooner) and
**closed** (an end state). A picklist field marked **`status`** is a status; the first one in field
order is the entity's primary status (`statusField` in `GET /api/metadata/{entity}` and MCP).

```yaml
- name: status
  type: picklist
  status: true                  # or { listFilter: false }: a status, no filter by default
  options:
    - { value: lead, label: Lead, tone: info, actionOrder: 1 }
    - { value: active, label: Active, tone: success, actionOrder: 2 }
    - { value: inactive, label: Inactive, closed: true }
```

- **Status filter**: grid, card-list and search-list views show `[All 29] [● 9 lead] [● 15 active] …`
  above the list by default; kanban and calendar opt in. A view overrides it with
  `styleConfig.statusFilter: false | true | { field, hideClosed }`; the view wins over `listFilter`.
  Tree never shows it. Owned by `ConfiguredComponent`; logic in `frontend/src/lib/status.ts`.
- **Needs-action order**: open before closed, then `actionOrder`, then declared order. A sort spec
  `{ field: status, by: actionOrder }` runs it on the server (a CASE in the adapters); views with no
  `data.sort` get it by default.
- **Counts** come from the aggregate endpoint under the view's own filter, without the pick.
- **Theme**: `--tone-*` tokens in `App.css`, each 3:1 against the panel (checked by `status.test.ts`).
  `color` on options is deprecated and ignored.
- Key files: `backend/src/metaforge/metadata/status.py`, `frontend/src/lib/status.ts`,
  `frontend/src/components/StatusFilter.tsx`.

## Lifecycles (MF-ADR-0023)

An entity can declare **lifecycles**: for a picklist field, the state a record starts in and the
moves it allows, with who may make each one. The states are the field's options, and the field is a
status without saying so (`status: { listFilter: false }` on it is kept).

The library lists and makes the moves (below), and `validate_record` refuses any other change of the
field. **The MetaForge server doesn't enforce lifecycles on its own saves yet:** through its API and
MCP tools the field can still be changed like any other.

```yaml
lifecycles:
  review:
    field: status                 # a picklist; one lifecycle per field
    initial: draft
    actors:                       # optional: name -> expression about the record and the caller
      owner: "ownerId == context.userId"
    transitions:
      - name: submit              # used once in the entity
        from: [draft, returned]   # one state or a list
        to: submitted
        by: [owner, manager]      # actors and base roles; left out when kinds is [system]
        kinds: [person, agent]    # person, agent, system; default [person, system]
        guard: "amount > 0"       # guard and message go together
        message: "Enter an amount first"
        validators: [{ type: myapp.complete }]
        effects: [notifyReviewer]
      - { name: return, from: submitted, to: returned, by: [manager] }
      - { name: approve, from: submitted, to: approved, by: [manager] }   # that option is closed: true
```

Making a move, in the light core and without a database:
```python
from metaforge.validation import Actor, apply_transition, available_transitions

actor = Actor(user.id, "person")  # person, agent or system: from how the call arrived
available_transitions(entity, stored, actor, query)  # each with ready, errors and warnings

result = apply_transition(entity, stored, "submit", actor, query, reason="All done")
if not result.ok:
    return result.refusal, result.errors  # wrong_state, not_allowed or not_ready
with db.transaction():  # both, or neither
    # UPDATE ... WHERE id = :id AND status = :from_state; if no row changed, roll back
    save_if_still(result.log.from_state, result.record)
    insert_log(result.log.to_dict())
run(result.effects)  # only names; the app runs them
```

- The checks run in order: the state, then the actor, then the guard, the move's validators and the
  record's ordinary rules, which see the record as it would be saved. A rule or validator that can't
  run blocks the move, also one that `validate_record` would only list in `skipped`.
- An agent needs `agent` in `kinds` and a match in `by`. The system needs only its kind. An actor
  without an id matches nobody.
- `result.record` is already validated: save it, and don't run it through `validate_record` again,
  which refuses a changed state (`STATE_CHANGE_REFUSED`). On an update it needs `original` to tell.
  A new record gets the initial state and can't have another (`INITIAL_STATE_REQUIRED`).
- `query` is the same callback for both, or a query service that answers right away, such as the
  server's `AdapterQueryService`.
- A mistake stops the load with a `ValueError` naming the entity, lifecycle and transition or actor.
  Validator types, effect names and the entities read by `count()`, `exists()` and `lookup()` aren't
  looked up, because they can belong to the embedding app.
- The shape is checked by the JSON Schema and by the loader, which must accept the same files. Checks
  against the rest of the entity (states, field, actors, names, expressions) are in the loader only.
- A state with no move to another state must have `closed: true` on its option; otherwise the load
  stops, because records would get stuck there. A state that can't be reached from `initial` only
  logs a warning. Both are checked in the loader only.
- Not the same thing as the save pipeline's `EntityLifecycle` or the hooks above.
- Key files: `backend/src/metaforge/metadata/lifecycles.py` (`StateLifecycle`, `Transition`, the
  checks; `EntityModel.lifecycles` holds them by name), `stateLifecycleDef` and `transitionDef` in
  `backend/src/metaforge/metadata/schemas/_defs.schema.json`, `backend/tests/test_lifecycles.py`;
  `backend/src/metaforge/validation/transitions.py` (the moves), which shares `_check_record` in
  `validation/record.py` with `validate_record`, and `backend/tests/test_transitions.py`.

## File Layouts (MF-020)

A **file layout** is metadata describing how a flat file (delimited or fixed-width) maps to and from
entity values. Layouts live in `metadata/layouts/*.yaml`, are loaded by `LayoutLoader` (wired into
`api/app.py` and `mcp/bootstrap.py` startup + `/api/admin/metadata/reload`), and validated by
`layout.schema.json`. The engine works **both directions** and fails loudly on drift.

### Key Files
- `backend/src/metaforge/layouts/types.py` — dataclasses, `CellLocation` provenance, error types
- `backend/src/metaforge/layouts/transforms.py` — declarative bidirectional transform registry
- `backend/src/metaforge/layouts/coercion.py` — string ↔ typed value, keyed on the entity field type
- `backend/src/metaforge/layouts/reader.py` — `read()` → records + provenance; `LayoutReadError`
- `backend/src/metaforge/layouts/writer.py` — `write()` → bytes in the same layout; `write_iter()` /
  `write_lines()` stream it line by line (MF-024)
- `backend/src/metaforge/layouts/loader.py` — `LayoutLoader` (+ `from_documents()`) + `parse_layout()`

### Usage
```python
from metaforge.layouts import LayoutLoader, read, write

loader = LayoutLoader(metadata_path / "layouts"); loader.load_all()
layout = loader.get_layout("ContactCsv")

result = read(layout, csv_bytes, entity=contact_model)   # file -> records (+ provenance)
out = write(layout, result.data, entity=contact_model)   # records -> file bytes

for line in write_iter(layout, rows, entity=contact_model):  # stream: any iterable, one line out
    sink.write(line)                                          # at a time; joins to write()'s bytes

loader = LayoutLoader.from_documents(layout_dicts)          # layouts kept as data (DB rows)
```
`write_lines()` yields `WrittenLine(line, kind, record_type, entity, index)` for line provenance. In a
multi-record layout with several `data` record types (a parent followed by its children), wrap each
record in `LayoutRecord(values, record_type)` (type code, or entity name if unique); a plain dict goes
to the first data record type.
Reading raises `LayoutReadError` (strict, default) on missing/unexpected columns, fixed-width length
drift, unknown record types, trailer-count mismatch, or uncoercible values; pass `strict=False` to
collect `ReadResult.errors` instead. For a layout using only invertible transforms,
`read(write(records)) == records`.

### YAML shape
```yaml
layout: ContactCsv          # unique name
entity: Contact             # target entity (for type coercion)
format:
  kind: delimited           # delimited | fixed
  delimiter: ","            # delimited
  hasHeader: true
  # fixed: recordLength, lineTerminator
mapping:
  - field: firstName        # entity field
    column: first_name      # delimited: header name or integer index
    # fixed:  at: { offset: 0, width: 20 }   # offset/width are BYTE positions
    required: true
    transform:
      - trim: {}
      - dateFormat: { from: "%Y%m%d" }
    # expression: "upper(trim(value))"   # read escape hatch (DSL; `value` = raw cell)
    # writeExpression: "lower(value)"    # needed to write an expression field
```

Multi-record files add a `recordType` selector plus a `records` list (each with `type`, `kind` of
`data`/`header`/`trailer`, its own `mapping`, and optional `recordCountField` on the trailer). A
`const` field is a literal (e.g. a record-type marker) and takes a `column`/`at` to tell the writer
where it belongs.

### Transform catalog (all bidirectional)
`trim`, `pad` (width/char/side), `dateFormat` (`from`/`to`), `impliedDecimals` (places), `lookup`
(code↔value map, `default`, `strict`), `upper`, `lower`, `replace`, `default`, `number`. Transforms
run in order on read and in reverse on write; non-invertible ones (`trim`, case) write as identity.
See MF-ADR-0014 in Notion.

## Datasets (MF-ADR-0022, MF-052)

A **dataset** is metadata naming an entity, which of its records to select and which fields to
return. A **saved filter** is a selection that datasets for the same entity can share. They live in
`metadata/datasets/*.yaml` and `metadata/filters/*.yaml`, are loaded by `DatasetLoader` and validated
by `dataset.schema.json` and `filter.schema.json`, whose descriptions document the format. The light
core checks them and runs them over records in memory, for thousands of records. The server runs them
as database queries (MF-053): `GET /api/datasets`, `POST /api/datasets/{name}/run` and the MCP tools
`list_datasets` and `run_dataset`. Both reloads read them again.

### Key Files
- `backend/src/metaforge/datasets/types.py`: definitions, `ReadAccess`, results, errors
- `backend/src/metaforge/datasets/loader.py`: `DatasetLoader` (+ `from_documents()`), parsing
- `backend/src/metaforge/datasets/check.py`: checks against the model, on load and on every run
- `backend/src/metaforge/datasets/values.py`: operators per field type, reading and comparing values
- `backend/src/metaforge/datasets/plan.py`: `plan_run()`, what every run settles before it reads a record
- `backend/src/metaforge/datasets/run.py`: `run_dataset()`, in memory
- `backend/src/metaforge/persistence/datasets.py`: the same run as SQL, for both adapters'
  `run_dataset()`. A changed rule in `values.py` needs its PostgreSQL form here; SQLite calls `values.py`
- `backend/src/metaforge/auth/datasets.py`: `DatasetReader`, shared by the API and the MCP tools
- `backend/src/metaforge/core/filters.py`: operator names and nesting limit, shared with queries
- `backend/tests/fixtures/datasets/`: the shared cases (see its README). Every way of running a
  dataset must pass them unchanged, so a rule that changes what comes back starts with a case there

### YAML shape
```yaml
dataset:
  name: plans-needing-pharmacy-review
  entity: BenefitPlan
  parameters:
    pbm: { required: true }         # or { default: A }; a run never goes without a value
  filter:                           # or { use: <saved filter> }, also as one item of a group
    operator: and
    conditions:
      - { field: clientId.pbm, operator: eq, value: { param: pbm } }   # one step up, to a parent
      - operator: or
        conditions:
          - { field: planType, operator: eq, value: hdhp }
          - { field: genericRxCopay, operator: isNull }
  fields: [planName, clientId.legalName]                               # or "*"
  # include: [{ entity: Child, via: planId, fields: [name] }]          # one level down
```

### Rules worth knowing
- The host passes **only records the caller may read**, and a `ReadAccess` saying which fields.
  Unreadable fields and child types are left out and listed in `result.left_out`; a filter on one,
  or an include through one, is refused. The `permissions` in entity YAML aren't looked at.
- Empty (missing, null, blank text, empty list) matches only `isNull`, `neq` and `notIn`.
- A datetime without a time zone is read as UTC. Text is exact about upper and lower case.
- A stored value a condition reads that isn't of its field's type stops the run, even when another
  condition already settles the answer. A value that is only returned is returned as stored. Children
  are read only for selected parents.
- An empty list given as a parameter counts as missing, so it can't switch a `notIn` off.
- On the server the access comes only from the signed-in caller, and the tenant rule holds for the
  dataset's entity, every parent and every child. Another tenant's parent reads as empty.
- The server logs a definition file it can't load and keeps the others. One that no longer fits the
  model stays, and running it says which field is gone.
- A dataset can't mix draft and live entities: they are in separate databases.
- In `/api/query` and `/api/aggregate` filters too, records without a value (null) match `neq` and
  `notIn`. A view with `hideClosed` therefore shows, and counts, records with no status.

## MCP Server

The MCP (Model Context Protocol) server exposes MetaForge's APIs to AI agents (Claude Desktop, etc.).
It calls the same services as the FastAPI app directly — no HTTP layer.

### Running
```bash
python -m metaforge.mcp                  # stdio transport (Claude Desktop)
python -m metaforge.mcp --transport sse  # SSE transport (web clients)
metaforge mcp                            # CLI entry point
```

### Claude Desktop Config
```json
{
  "mcpServers": {
    "metaforge": {
      "command": "python",
      "args": ["-m", "metaforge.mcp"],
      "cwd": "/path/to/metaforge/backend"
    }
  }
}
```

### Tools (19 total)
- **Discovery**: `list_entities`, `get_entity_metadata`
- **Read**: `query_records`, `get_record`, `aggregate_records`, `list_view_configs`, `get_view_config`, `list_datasets`, `run_dataset`
- **Write**: `create_record`, `update_record`, `delete_record`, `create_view_config`, `update_view_config`
- **Sandbox**: `draft_entity`, `update_draft_entity`, `generate_fake_data`, `promote_entity`, `dismiss_entity`

### Key Files
- `backend/src/metaforge/mcp/bootstrap.py` — Service initialization
- `backend/src/metaforge/mcp/server.py` — FastMCP tool definitions
- `backend/src/metaforge/mcp/__main__.py` — Entry point

## Entity Design Sandbox (MF-ADR-0013)

The sandbox is the primary workflow for designing new entities. Use it whenever you are adding an entity to an application built on MetaForge. Do not go straight to writing YAML files in `metadata/entities/` — draft first, iterate visually, then promote.

### When to use draft vs. scaffold

| Situation | Use |
|-----------|-----|
| Designing a new entity whose shape is uncertain | `draft_entity` via MCP — iterate until it feels right, then promote |
| Adding a field to an existing production entity | Edit the YAML directly + `metaforge migrate generate && apply` |
| Scaffolding boilerplate for a well-understood entity | `metaforge new entity Foo` (CLI), then refine the YAML |
| Rebuilding a draft from scratch | `dismiss_entity` then `draft_entity` again — no migration cleanup needed |

### The design loop

```
1. draft_entity(yaml)          → entity appears in UI with DRAFT badge, empty table
2. generate_fake_data(name, N) → table fills with realistic records; check the UI
3. update_draft_entity(name, yaml)  → iterate: add fields, tighten validations, rename
   (repeat 2–3 until satisfied)
4a. promote_entity(name)       → YAML moves to entities/, table created in prod DB, DRAFT badge gone
4b. dismiss_entity(name)       → draft YAML + table deleted, no trace left
```

Start the dev server and keep the app open in a browser while running these tools. Changes are visible immediately after each call — no server restart required.

### Prerequisites

Both the backend dev server and the MCP server must be running:

```bash
# Terminal 1 — backend API
cd backend && uvicorn metaforge.api:app --reload

# Terminal 2 — frontend
cd frontend && npm run dev

# Claude Desktop — MCP server runs via stdio (configured in claude_desktop_config.json)
```

### Minimal valid entity YAML

Every entity needs `entity`, `abbreviation`, `displayName`, `pluralName`, and at least an `id` field. The abbreviation becomes the ID prefix (e.g. `DL` → `DL-00001`).

```yaml
entity: Deal
abbreviation: DL
displayName: Deal
pluralName: Deals
fields:
  - name: id
    type: id
    displayName: ID
    primaryKey: true
  - name: name
    type: name
    displayName: Deal Name
    validation:
      required: true
```

### Common entity archetypes with example YAML

#### Reference / lookup table (picklist source)
Short, stable list. No audit trail needed. Self-contained.

```yaml
entity: Industry
abbreviation: IND
displayName: Industry
pluralName: Industries
fields:
  - name: id
    type: id
    displayName: ID
    primaryKey: true
  - name: name
    type: name
    displayName: Industry Name
    validation:
      required: true
      maxLength: 100
  - name: code
    type: text
    displayName: Code
    validation:
      required: true
      maxLength: 10
      pattern: '^[A-Z0-9]+$'
```

#### Core business entity (picklists + relations + audit trail)
Most application entities look like this. Use `includes: [{block: AuditTrail}]` for created/updated timestamps.

```yaml
entity: Deal
abbreviation: DL
displayName: Deal
pluralName: Deals
includes:
  - block: AuditTrail
fields:
  - name: id
    type: id
    displayName: ID
    primaryKey: true
  - name: name
    type: name
    displayName: Deal Name
    validation:
      required: true
  - name: stage
    type: picklist
    displayName: Stage
    validation:
      required: true
    options:
      - value: prospecting
        label: Prospecting
      - value: qualifying
        label: Qualifying
      - value: proposal
        label: Proposal
      - value: closed_won
        label: Closed Won
      - value: closed_lost
        label: Closed Lost
  - name: amount
    type: currency
    displayName: Amount
  - name: closeDate
    type: date
    displayName: Close Date
  - name: contactId
    type: relation
    displayName: Contact
    relation:
      entity: Contact
      displayField: fullName
      onDelete: setNull
  - name: companyId
    type: relation
    displayName: Company
    relation:
      entity: Company
      displayField: name
      onDelete: setNull
```

#### Hierarchical entity (self-referential parent)
Used for org charts, categories, account hierarchies.

```yaml
entity: OrgUnit
abbreviation: OU
displayName: Org Unit
pluralName: Org Units
fields:
  - name: id
    type: id
    displayName: ID
    primaryKey: true
  - name: name
    type: name
    displayName: Name
    validation:
      required: true
  - name: type
    type: picklist
    displayName: Type
    options:
      - value: division
        label: Division
      - value: department
        label: Department
      - value: team
        label: Team
  - name: parentId
    type: relation
    displayName: Parent Unit
    relation:
      entity: OrgUnit
      displayField: name
      onDelete: setNull
```

#### Junction / M2M table
No display name needed beyond the two FK fields. Minimal fields.

```yaml
entity: TaskAllotment
abbreviation: TSAL
displayName: Task Allotment
pluralName: Task Allotments
fields:
  - name: id
    type: id
    displayName: ID
    primaryKey: true
  - name: taskId
    type: relation
    displayName: Task
    relation:
      entity: Task
      displayField: name
      onDelete: cascade
    validation:
      required: true
  - name: allotmentId
    type: relation
    displayName: Allotment
    relation:
      entity: Allotment
      displayField: name
      onDelete: cascade
    validation:
      required: true
  - name: amount
    type: currency
    displayName: Amount
```

### Generating fake data for relations

If an entity has relation fields, draft and seed the *target* entities first so `generate_fake_data` can pick real IDs:

```
draft_entity(yaml=COMPANY_YAML)
generate_fake_data("Company", count=5)

draft_entity(yaml=CONTACT_YAML)   # has companyId relation
generate_fake_data("Contact", count=20)  # picks from the 5 companies
```

### After promote: add a screen YAML

Promote creates the entity but not a screen. Add a screen YAML to get it into the nav:

```yaml
# metadata/screens/deals.yaml
slug: deals
name: Deals
type: entity
entityName: Deal
nav:
  section: Sales
  order: 2
  label: Deals
  icon: dollar-sign
```

Then `POST /api/admin/metadata/reload` (or restart the server) to pick it up.

## Coding Style & Conventions

- Python uses 4-space indentation; Ruff is configured with a 100-char line length. Backend tests follow `test_*.py` naming in `backend/tests/`.
- Frontend uses 2-space indentation and single quotes in TS/TSX. React components are PascalCase; hooks are `useX`. New frontend tests follow Vitest defaults (`*.test.tsx`).
- Keep metadata filenames aligned with the `entity:` name.
- Metadata in `/metadata` drives both backend and UI behavior; update it alongside code changes.
- Local development uses SQLite by default; production targets PostgreSQL.
- PRs include a short summary, testing notes, the ADR keys touched, and screenshots for UI changes.
