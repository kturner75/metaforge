"""One server process for test_signing_key.py: starts the API twice and reports what it did.

Run in a process of its own, because the auth routes keep the services of the first start:

    python signing_key_process.py <facts file>

The working directory needs a metadata/ folder. Facts go to the file as JSON. The markers on
stderr show which phase logged what. The signing key itself is never reported.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import os
import sys
import time
from pathlib import Path

import jwt
from fastapi.testclient import TestClient

OLD_KEYS = ["dev-secret-key-change-in-production", "default-secret-key-change-in-production"]
DRAFT = """
entity: Gadget
abbreviation: GDT
displayName: Gadget
pluralName: Gadgets
fields:
  - {name: id, type: id, displayName: ID, primaryKey: true}
  - {name: name, type: name, displayName: Name}
"""


def mark(phase: str) -> None:
    print(f"\n== {phase}", file=sys.stderr, flush=True)


def forge(key: str, user_id: str, kind: str, **claims) -> str:
    """A sign-in or reset token made by someone who only knows ``key``."""
    now = int(time.time())
    body = {"sub": user_id, "iat": now, "exp": now + 600, "type": kind, **claims}
    return jwt.encode(body, key, algorithm="HS256")


def resign(token: str, key: str) -> str:
    """The same warning token, signed with ``key``."""
    payload = token.rpartition(".")[0]
    return f"{payload}.{hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()[:16]}"


def main(facts_file: str) -> None:
    log = io.StringIO()
    handlers = [logging.StreamHandler(sys.stderr), logging.StreamHandler(log)]
    logging.basicConfig(level=logging.DEBUG, handlers=handlers)

    import metaforge.api  # noqa: F401  (the package exports the app, not the module)

    module = sys.modules["metaforge.api.app"]
    facts: dict = {}
    replies: list[str] = []
    sent: list[str] = []

    from metaforge.auth import set_password_reset_sender

    set_password_reset_sender(lambda email, name, token: sent.append(token))

    def call(client, method: str, path: str, token: str | None = None, **body):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        extra = {"json": body} if method == "POST" else {}
        reply = client.request(method, f"/api/{path}", headers=headers, **extra)
        replies.append(reply.text)
        return reply

    def me(client, token: str | None) -> int:
        return call(client, "GET", "auth/me", token).status_code

    def login(client, password: str):
        return call(client, "POST", "auth/login", email="ann@example.com", password=password)

    def confirm_reset(client, token: str, password: str) -> int:
        body = {"reset_token": token, "new_password": password}
        return call(client, "POST", "auth/reset-password/confirm", **body).status_code

    def factory_keys() -> set[str]:
        return {module.lifecycle_factory.secret_key, module.draft_lifecycle_factory.secret_key}

    def save(client, token: str, data: dict, acknowledge: str | None = None):
        body = {"data": data, "acknowledgeWarnings": acknowledge}
        return call(client, "POST", "entities/Contact", token, **body)

    mark("start 1")
    with TestClient(module.app) as client:
        mark("running 1")
        body = {"email": "ann@example.com", "password": "first-password", "name": "Ann"}
        user_id = call(client, "POST", "auth/register", **body).json()["user_id"]
        entity = module.metadata_loader.get_entity
        tenant = module.db.create(entity("Tenant"), {"name": "T", "slug": "t", "active": 1})
        membership = {"userId": user_id, "tenantId": tenant["id"], "role": "admin"}
        module.db.create(entity("TenantMembership"), membership)

        # Sign-in, refresh, sign-out (the client drops its tokens) and a password reset
        signed_in = login(client, "first-password").json()
        access, refresh = signed_in["access_token"], signed_in["refresh_token"]
        refreshed = call(client, "POST", "auth/refresh", refresh_token=refresh)
        facts["sign_in"] = me(client, access)
        facts["refresh"] = me(client, refreshed.json()["access_token"])
        facts["signed_out"] = me(client, None)
        for _ in range(2):  # the second token is for the second start
            call(client, "POST", "auth/reset-password/request", email="ann@example.com")
        facts["reset"] = confirm_reset(client, sent[0], "second-password")
        facts["old_password"] = login(client, "first-password").status_code
        facts["new_password"] = login(client, "second-password").status_code

        # A warning, confirmed with the token that came with it
        warned = save(client, access, {"firstName": "Cy", "lastName": "Cole"})
        facts["warned"] = warned.status_code
        shown, acknowledge = warned.json()["data"], warned.json()["acknowledgmentToken"]
        facts["confirmed"] = save(client, access, shown, acknowledge).status_code

        # Tokens forged with each key that was ever in the source
        facts["forged"] = {
            old: {
                "access": me(
                    client, forge(old, user_id, "access", tenant_id=tenant["id"], role="admin")
                ),
                "refresh": call(
                    client, "POST", "auth/refresh", refresh_token=forge(old, user_id, "refresh")
                ).status_code,
                "reset": confirm_reset(client, forge(old, user_id, "reset"), "forged-password"),
                "warning": save(client, access, shown, resign(acknowledge, old)).status_code,
            }
            for old in OLD_KEYS
        }
        facts["forged_password"] = login(client, "forged-password").status_code

        # Tokens signed with the setting itself, as the version before this one did
        if value := os.environ.get("METAFORGE_SECRET_KEY"):
            facts["made_with_setting"] = {
                "access": me(client, forge(value, user_id, "access")),
                "warning": save(client, access, shown, resign(acknowledge, value)).status_code,
            }

        # Both kinds of metadata reload
        key = module.jwt_service._secret_key
        keys = {key, module.acknowledgment_service.secret_key} | factory_keys()
        mark("reload")
        reloaded = call(client, "POST", "admin/metadata/reload", access)
        keys |= factory_keys()
        drafted = call(client, "POST", "admin/sandbox/draft", access, yaml=DRAFT)
        keys |= factory_keys()
        facts["reloads"] = [reloaded.status_code, drafted.status_code]
        facts["after_reload"] = {
            "access": me(client, access),
            "warning": save(client, access, shown, acknowledge).status_code,
        }

    mark("start 2")
    with TestClient(module.app) as client:
        mark("running 2")
        keys |= {module.jwt_service._secret_key, module.acknowledgment_service.secret_key}
        keys |= factory_keys()
        facts["after_restart"] = {
            "access": me(client, access),
            "refresh": call(client, "POST", "auth/refresh", refresh_token=refresh).status_code,
            "reset": confirm_reset(client, sent[1], "third-password"),
            "warning": save(client, access, shown, acknowledge).status_code,
        }
        facts["new_sign_in"] = me(client, login(client, "third-password").json()["access_token"])

    facts["one_key"] = len(keys) == 1
    facts["key_bytes"] = len(key.encode())
    facts["key_is_public"] = key in OLD_KEYS or not key.strip()
    facts["key_is_setting"] = key == os.environ.get("METAFORGE_SECRET_KEY")
    facts["key_returned"] = any(key in reply for reply in replies)
    facts["key_logged"] = key in log.getvalue()
    files = [path for path in Path.cwd().rglob("*") if path.is_file()]
    facts["key_in_files"] = any(key.encode() in path.read_bytes() for path in files)
    # Only a digest leaves the process, to compare two processes
    facts["key_digest"] = hashlib.sha256(key.encode()).hexdigest()
    Path(facts_file).write_text(json.dumps(facts))


if __name__ == "__main__":
    main(sys.argv[1])
