# MetaForge Framework Specification – Initial Implementation Guide
(Working name: MetaForge – a metadata-driven full-stack framework for data-centric web applications)

## 1. Core Principles & Goals
- Metadata is the single source of truth: Entities, fields, blocks, views, validations, defaults, and UI hints defined in YAML/JSON.
- Designed for data-centric apps (CRMs, admin panels, reporting tools, internal dashboards).
- Monolith-first architecture for simplicity, easier deployment, and lower ops overhead.
- Highly configurable/self-service: End-users/power users customize filters, views, dashboards via UI without dev intervention.
- Clear contracts: Backend persistence & API, frontend UI components.
- Minimal app code: Framework abstracts 80-90% of CRUD/UI boilerplate; custom code only for edge cases (e.g., custom validators or renderers).
- AI-native:
    - Dev-time: Guided prompts to generate entities/screens/views.
    - Runtime: NL questions → dynamic query → render in same components → save as view.
- Acceleration target: 5x+ dev speed, especially on frontend self-service grids/forms.

## 2. Tech Stack (Initial Choices)
### Backend
- Language: Python 3.12+
- Persistence: Tables are created from metadata at startup. SQLite is the default (`data/metaforge.db`). Set `DATABASE_URL` to a `postgresql://` URL to use PostgreSQL. Storage types are text, integer, and real (PostgreSQL maps real to double precision). Address and attachment values are stored as text.
- Metadata store: YAML files in `/metadata/` (entities, blocks, views, screens). Runtime user-saved views live in the database.

### Frontend
- Framework: React
- Styling/Theming support
- UI Components designed to work hand-in-hand with the entity metadata
    - Search List, Edit Forms, Data Grids
    - User Configurable Filters, Views that leverage entity metadata

### Local Dev
Nothing in the project depends on a specific IDE. From the repo root:

```bash
# Backend (http://localhost:8000)
cd backend
pip install -e ".[dev]"
uvicorn metaforge.api:app --reload

# Frontend (http://localhost:5173), in another shell
cd frontend
npm install
npm run dev
```

`.[dev]` pulls in the `server` extra (API, auth, persistence, migrations, MCP, CLI).

### Embedding MetaForge in another app
A host that only needs MetaForge's rules installs the light core (pyyaml and jsonschema; see MF-ADR-0015 in Notion):

```bash
pip install "metaforge @ git+https://github.com/kturner75/metaforge.git@v0.2.0#subdirectory=backend"
```

```python
from metaforge.metadata.loader import MetadataLoader
from metaforge.validation import referenced_fields, validate_record

loader = MetadataLoader(entities_dir="schema", blocks_dir="schema/blocks")
loader.load_all()

result = validate_record(loader.get_entity("Vendor"), {"name": "Acme"})
result.valid, result.errors, result.warnings  # defaults applied in result.record
result.skipped  # unique/referenceExists checks, unless you pass query=...

referenced_fields('status == "active" && len(name) > 3')  # {"status", "name"}
```

`validate_record` is synchronous and needs no database. Pass `query=fn` (`fn(entity, filter, tenant_id) -> rows`) to run uniqueness and reference checks against your own data.

Rules that read other records use the same callback. For example, this one lets a plan be approved only when it has no open steps:

```yaml
validators:
  - type: expression
    params:
      rule: 'status != "approved" || count("Step", {"planId": id, "status": "open"}) == 0'
    message: "Close every step first"
```

`count(entity, filter)`, `exists(entity, filter)` and `lookup(entity, field, filter)` get the records whose fields equal the filter's values, limited to the caller's tenant. Your callback applies that limit itself, from `tenant_id`, and should raise for an entity or field it doesn't know. Without a callback, uniqueness and reference checks are skipped, but a rule that needs records makes the record invalid with an `EXPRESSION_ERROR`. Rules can also read who is asking, from `user_context`: `context.userId`, `context.tenantId` and `context.roles`.

An entity can also declare **lifecycles**: which moves a picklist field's states allow, and who may make them. The loader checks them and returns them in `loader.get_entity("Campaign").lifecycles`. The format is in `stateLifecycleDef` in `backend/src/metaforge/metadata/schemas/_defs.schema.json`, and [AGENTS.md](AGENTS.md) has an example.

`apply_transition` makes a move on a stored record, and `available_transitions` lists the ones an actor may make now. Neither saves anything, so your app saves the record and the log line in one transaction, and only if the status is still the one the move started from:

```python
from metaforge.validation import Actor, apply_transition

result = apply_transition(entity, campaign, "launch", Actor(user.id, "person"), query)
if result.ok:
    with db.transaction():
        # UPDATE ... WHERE id = :id AND status = :from_state; if no row changed, roll back
        save_if_still(result.log.from_state, result.record)
        insert_log(result.log.to_dict())
    run(result.effects)  # names of things for your app to do
else:
    result.refusal, result.errors  # wrong_state, not_allowed or not_ready, and why
```

`result.record` is already validated. Don't pass it to `validate_record`, which refuses an update that changes the status, and a new record that doesn't start in the initial state. The MetaForge server doesn't enforce lifecycles on its own saves yet.

The light core also runs **datasets** (from v0.7.0): a named selection of records and fields, defined in YAML or in documents you keep yourself.

```python
from metaforge.datasets import ALL_FIELDS, DatasetLoader, ReadAccess, run_dataset

datasets = DatasetLoader.from_documents([{
    "dataset": {
        "name": "plans-by-pbm",
        "entity": "BenefitPlan",
        "parameters": {"pbm": {"required": True}},
        "filter": {"conditions": [
            {"field": "clientId.pbm", "operator": "eq", "value": {"param": "pbm"}},
        ]},
        "fields": ["planName", "clientId.legalName"],
    }
}], model=loader)  # or DatasetLoader("metadata", model=loader) for datasets/ and filters/

result = run_dataset(
    datasets.get_dataset("plans-by-pbm"),
    {"BenefitPlan": plans, "Client": clients},  # lists of dicts
    model=loader,
    access=ReadAccess({"BenefitPlan": ALL_FIELDS, "Client": ["legalName", "pbm"]}),
    parameters={"pbm": "A"},
)
[row.values for row in result.rows]  # [{"planName": ..., "clientId.legalName": ...}]
result.left_out  # fields the dataset names but the caller may not read
```

Pass only records the caller may read: a run hides fields, but it can't tell whose a record is. The format is described in `backend/src/metaforge/metadata/schemas/dataset.schema.json` and `filter.schema.json`.

The server runs the datasets in `metadata/datasets/` as database queries, for the signed-in caller (see [Persistence & API Contract](#4-persistence--api-contract)).

Database URL, seed scripts, and test logins are in [docs/development.md](docs/development.md). Use whatever virtualenv you create; the seed commands below assume a repo-root `.venv`.

### Auth Setup (Local Dev)
- Seed a test user + tenant memberships:
  - `cd backend && ../.venv/bin/python -m metaforge.scripts.seed_auth`
- The script prints example `curl` commands + UI credentials for login.
- Default UI login (if unchanged):
  - `admin@example.com / admin123`
  - `user@example.com / user123`
- If login fails (e.g., demo data already existed), reset passwords:
  - `cd backend && ../.venv/bin/python -m metaforge.scripts.seed_auth --reset`
- `METAFORGE_SECRET_KEY` signs the sign-in and reset tokens. Local development works without it:
  the server makes a random key and logs a warning, and people sign in again after a restart.
  Set it on any shared or deployed server: see [Signing Key](docs/development.md#signing-key).
- Password reset needs a sender from the host app: see [Password Reset](docs/development.md#password-reset).

## 3. Metadata Schema (YAML Example)
Entities defined in `/metadata/entities/*.yaml`

```yaml
entity: Invoice
abbreviation: INV
displayName: Invoice
pluralName: Invoices

includes:
  - block: AuditTrail

fields:
  - name: id
    type: id
    primaryKey: true
  - name: amount
    type: currency
    validation:
      required: true
      min: 0
  - name: dueDate
    type: date
  - name: status
    type: picklist
    options:
      - { value: pending, label: Pending }
      - { value: paid, label: Paid }
      - { value: overdue, label: Overdue }
    default: pending
  - name: customerId
    type: relation
    relation:
      entity: Customer
      displayField: name
      onDelete: setNull

defaults:
  - field: dueDate
    expression: addDays(today(), 30)
    policy: if_null

hooks:
  beforeSave:
    - name: recalculateTotals
      on: [create, update]
```

The loader reads `includes`, `fields`, `defaults`, and `hooks`. It does not read a field-level `calculated` key or an entity-level `lifecycle` block. Computed values are `defaults` expressions (`addDays`, `today`, `concat`, and the other functions in `validation/expressions/builtins.py`). Save and delete side effects are hook declarations (ADR-0009) plus a Python function registered with `@hook`. Relations are `relation` fields, not a top-level `relations` list. Picklist `options` are `{value, label}` objects. `metadata/blocks/address.yaml` still has a `calculated` entry on `latLong`; the loader drops it. An `auditable` flag is stored on the entity model and does not pull in AuditTrail — include the block explicitly.

Entities and fields also accept a `description` and an `extensions` map for metadata owned by an embedding app. Each key under `extensions` is a namespace the host chooses (lowercase, e.g. its own name; `metaforge` is reserved) holding an object MetaForge stores and returns through the API and MCP but never interprets (ADR-0016):

```yaml
fields:
  - name: ein
    type: string
    description: Federal Employer Identification Number.
    extensions:
      hostapp:
        help: "Format: 12-3456789."
```

Rich field types (the registry in `backend/src/metaforge/core/types.py`):

id, uuid, string, name, text, description, email, phone, url, checkbox, boolean, picklist, multi_picklist, date, datetime, currency, percent, number, address, attachment, relation

Blocks (reusable): /metadata/blocks/*.yaml

AuditTrail: createdBy/At, updatedBy/At (auto-populated via context)
AddressBlock: street, city, state (picklist), postalCode, country, latLong
ContactInfo: firstName, lastName, email, phone

## 4. Persistence & API Contract

Adapter interface: Load metadata → generate tables/models → CRUD + query.
Generic endpoint: `POST /api/query/{entity}`
Payload: `{ fields, filter, sort, groupBy, aggregate, limit, offset }`
Relation fields come back with hydrated display values. Formatting follows the field-type registry.
Records without a value (null) match the filter operators `neq` and `notIn` (from v0.8.0), and no other comparison.

Datasets: `GET /api/datasets` lists the ones the caller can run, with their parameters. `POST /api/datasets/{name}/run` runs one:

```json
{ "parameters": { "industry": "finance" }, "limit": 25, "offset": 0 }
```

Each key can be left out, and `"limit": null` returns every record. The answer has `data` (each record's `id`, `values`, and `children` for a dataset that includes them), `leftOut` (what the dataset names but the caller can't read) and `pagination`. Errors: 404 unknown dataset, 403 not readable by the caller, 400 wrong parameters or page, 422 a definition that doesn't fit the model or a stored value the filter can't read.

CRUD: `POST /api/entities/{entity}`, `GET /api/entities/{entity}/{id}`, `PUT` and `DELETE` on the same path.
Migrations: Alembic diff from metadata changes (preview/apply).

## 5. UI Components & Self-Service

Screens render through the style registry in `frontend/src/components/styles/`. Query grids are `QueryGrid` (`query/grid`). Create and edit use `RecordForm` (`record/form`). A single record uses `RecordDetail` (`record/detail`). Dashboards are YAML for the `compose/dashboard` style (see `metadata/views/contacts-dashboard.yaml`). There is no `EntityDetail` component and no drag-and-drop dashboard builder.

`EntityGrid` and `EntityForm` are still in the tree. `EntityGrid` takes `entity`, plus optional `fields`, `defaultFilter`, `defaultSort`, and `onRowClick`. Both render from metadata with `FieldRenderer`. They do not use TanStack Table, React Hook Form, or Zod. Those three packages are listed in `frontend/package.json` and are not imported anywhere under `frontend/src`. Grids are HTML tables. Forms keep field state in React and check constraints from metadata.

Saved views are metadata: YAML files, plus database rows for user-saved configs.

## 6. AI Integration Hooks

Dev-time: `metaforge new entity`, plus the MCP server (`python -m metaforge.mcp`, or `metaforge mcp`) for metadata, CRUD, and the design sandbox. A proposal for packaging that server with Cursor skills and YAML rules is in [docs/design/cursor-plugin.md](docs/design/cursor-plugin.md).

Runtime natural-language chat (a question turned into a query and a saved view) is not built. The in-product agent-skills runtime in ADR-0007 is accepted and unimplemented.

## 7. Artifact Structure
Should be clean and organized for metadata (entities, validators, components, views)
