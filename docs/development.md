# Development Setup

Practical reference for running MetaForge locally — database config, seed data, and test credentials.

## Running the Stack

```bash
# Backend (from /backend)
pip install -e ".[dev]"
uvicorn metaforge.api:app --reload      # http://localhost:8000

# Frontend (from /frontend)
npm install
npm run dev                              # http://localhost:5173
```

---

## Database Configuration

The backend resolves the database URL in this priority order:

| Priority | Mechanism | Example |
|---|---|---|
| 1 | `DATABASE_URL` env var | `postgresql://user@localhost/metaforge` |
| 2 | `METAFORGE_DB_PATH` env var (legacy SQLite) | `/path/to/metaforge.db` |
| 3 | Default (no env vars) | `{project_root}/data/metaforge.db` |

**Source:** `backend/src/metaforge/persistence/config.py`

### PostgreSQL (recommended for dev)

PostgreSQL 17 runs via Homebrew. The dev database is `metaforge`:

```bash
# Create the database (first time only)
createdb metaforge

# Set for the shell session that starts the backend.
# The process environment is what the server reads; an IDE run config is optional.
export DATABASE_URL=postgresql://kevinturner@localhost/metaforge
```

### When a statement fails

A statement that fails undoes itself and nothing else, so the next request works and the uncommitted work of a save or delete stays. PostgreSQL would refuse everything until a rollback, so in `persistence/postgresql.py` every statement runs inside `reading()` or `undo_on_error()`; never `await` inside one of them.
A filter value the database can't use gets a 400 that names the field and what it needs. The database decides, so the two differ: SQLite compares a number with a text field, PostgreSQL refuses to.

### SQLite (fallback)

No configuration needed — if `DATABASE_URL` is unset the backend creates `data/metaforge.db` at the project root automatically.

---

## Seed Scripts

All seed scripts respect `DATABASE_URL`. Run them in order:

```bash
cd backend

# 1. Auth — tenant + all four role users
DATABASE_URL=postgresql://kevinturner@localhost/metaforge \
  python -m metaforge.scripts.seed_auth

# 2. Contacts — 10 companies + 29 contacts (varied status/industry)
DATABASE_URL=postgresql://kevinturner@localhost/metaforge \
  python -m metaforge.scripts.seed_contacts

# 3. Categories — 20 categories in a 3-level hierarchy (for tree view)
DATABASE_URL=postgresql://kevinturner@localhost/metaforge \
  python -m metaforge.scripts.seed_categories
```

Add `--reset` to any script to wipe and recreate its data.

---

## Test Credentials

All users belong to the **Demo Company** tenant (`slug: demo`).

| Email | Password | Role | Notes field (ADR-0010) |
|---|---|---|---|
| `admin@example.com` | `admin123` | admin | read ✓ write ✓ |
| `manager@example.com` | `manager123` | manager | read ✓ write ✓ |
| `user@example.com` | `user123` | user | read ✓ write ✗ |
| `readonly@example.com` | `readonly123` | readonly | read ✗ write ✗ |

The `notes` field on Contact has field-level policies applied — useful for manually verifying permission enforcement across the role hierarchy.

### Who can manage accounts

`User`, `Tenant` and `TenantMembership` are global entities, but the API and the MCP tools only reach the tenant you are signed in to:

- An admin manages the people and memberships of that tenant and can update the tenant. Other roles see people's ids and names, and the tenant.
- An account that also belongs to another tenant can't be changed or deleted. Its membership in your tenant can.
- Add a new person with `POST /api/auth/register` and your own `tenant_id`, or create a `User` record: that person joins your tenant with the `user` role. An existing account from outside can't be added this way.
- Create tenants with the seed script or on the server, not through the API or the MCP tools.
- The MCP tools need `METAFORGE_MCP_USER_ID` and `METAFORGE_MCP_TENANT_ID` to reach these three entities.

Links between records follow the same line, for every entity. A new or changed link has to name a record your tenant can reach, or it is "not found"; a link that was already stored can stay. A linked record's name (`<field>_display`) is empty when your tenant can't reach that record, and left out when your role can't read its entity.

### Quick login test

```bash
curl -s -X POST http://localhost:8000/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "admin@example.com", "password": "admin123"}' \
  | python3 -m json.tool
```

---

## Signing Key

`METAFORGE_SECRET_KEY` signs the sign-in tokens (access and refresh), the password reset tokens, and the tokens that confirm a warning when a record is saved. Anyone who knows the key can sign in as anyone, so keep it out of the repository and the logs.

Make a value once and set it in the environment of the server:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Without it (missing, blank, or one of the public defaults of earlier versions) each server process makes its own random key when it starts and logs a warning. That is fine for local development, with two effects:

- After a restart, people sign in again, and open reset links and warning confirmations stop working. `uvicorn --reload` restarts the server on every code change. A metadata reload keeps the key.
- Processes don't accept each other's tokens.

Set it to the same value on every process when the server is shared or deployed, runs with more than one worker (`uvicorn --workers`), or should keep people signed in across restarts and `--reload`. Changing the value signs everyone out.

The MCP server reads the same setting. It has no sign-in and uses the key only to confirm warnings, so a random key there means confirming again after a restart. For local use it doesn't need the API's value, since each server confirms the warnings it gave itself. An MCP client may not pass your shell's environment on: set the value where the client's configuration lists the server's environment (`env` in Claude Desktop). The warning goes to stderr, never to the MCP output.

---

## Password Reset

MetaForge creates reset tokens but sends no email. The host app registers one sender before the server starts, in the module that provides `app`:

```python
# hostapp/main.py, run with: uvicorn hostapp.main:app
from metaforge.api import app  # noqa: F401
from metaforge.auth import set_password_reset_sender

def send_reset_email(email: str, name: str, token: str) -> None:
    ...  # email a link to your reset page, which posts the token

set_password_reset_sender(send_reset_email)
```

- `POST /api/auth/reset-password/request` with `email` gives the same answer whether or not the email has an account. The sender gets the token only when it does.
- `POST /api/auth/reset-password/confirm` with `reset_token` and `new_password` sets the new password.
- The sender runs after the response. It can be a plain or an async function; an async one must not block. Failures are logged without the token or the error message, so log details in the sender if you need them, but never the token.
- Registering again replaces the sender. With none registered, startup logs a warning and tokens go nowhere.

For local development only, `METAFORGE_DEV_EXPOSE_RESET_TOKEN=1` (or `true`, `yes`) adds the token to the answer as `reset_token`. Anyone who can reach the server can then reset any password, so never set it on a shared or deployed server.

---

## Seed Data Overview

### Companies (10)

| Name | Industry |
|---|---|
| Acme Corp | Technology |
| Globex Industries | Manufacturing |
| Initech Solutions | Technology |
| Umbrella Financial | Finance |
| Soylent Media | Media |
| Vandelay Import | Retail |
| Prestige Worldwide | Consulting |
| Bluth Company | Real Estate |
| Pied Piper Inc | Technology |
| Dunder Mifflin | Manufacturing |

### Contacts (29)

- **15 active**, **9 leads**, **5 inactive**
- Spread across all 10 companies + 3 standalone contacts
- All have notes, phone numbers, and email addresses

### Categories (20)

Three-level hierarchy for tree-view testing:
- **Technology** → Frontend (React, Vue, Angular), Backend (Python, Node.js, Go), DevOps (Docker, Kubernetes)
- **Business** → Marketing (Content, SEO), Sales (Enterprise, Inside), Finance
