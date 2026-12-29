"""Password reset tokens go to the account's owner, not to the caller (MF-064).

Each case runs on SQLite and PostgreSQL, through the API, signed out. The
PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add users under fresh emails and remove only those.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from .test_query_filters import _set_database

BACKEND_DIR = Path(__file__).parent.parent
EXPOSE = "METAFORGE_DEV_EXPOSE_RESET_TOKEN"
PASSWORD = "first-password"


def _app_module():
    from metaforge.api.app import app  # noqa: F401  (ensures the module is imported)

    return sys.modules["metaforge.api.app"]


def _post(client, path: str, **body):
    return client.post(f"/api/auth/{path}", json=body)


def _request_reset(client, email: str):
    return _post(client, "reset-password/request", email=email)


def _login_status(client, email: str, password: str) -> int:
    return _post(client, "login", email=email, password=password).status_code


@contextmanager
def _running_app():
    """The app with auth on, one user signed up, and that user's email."""
    module = _app_module()
    email = f"ann-{uuid.uuid4().hex}@example.com"
    try:
        with TestClient(module.app) as client:
            user = _post(client, "register", email=email, password=PASSWORD, name="Ann")
            assert user.status_code == 201, user.text
            try:
                yield client, email
            finally:
                module.db.rollback()
                user_entity = module.metadata_loader.get_entity("User")
                module.db.delete(user_entity, user.json()["user_id"])
    finally:
        module.jwt_service = None


@pytest.fixture(params=["sqlite", "postgresql"])
def database(request, tmp_path, monkeypatch):
    _set_database(request.param, tmp_path, monkeypatch)
    monkeypatch.delenv("METAFORGE_DISABLE_AUTH", raising=False)
    monkeypatch.delenv(EXPOSE, raising=False)
    monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret-of-at-least-32-bytes!")
    monkeypatch.chdir(BACKEND_DIR)


@pytest.fixture
def running(database):
    with _running_app() as client_and_email:
        yield client_and_email


@pytest.fixture
def set_sender():
    # Imported here so the tests that need no sender also run on older code.
    from metaforge.auth import set_password_reset_sender

    yield set_password_reset_sender
    set_password_reset_sender(None)


class TestTheAnswer:
    def test_holds_no_token(self, running):
        client, email = running
        reply = _request_reset(client, email)
        assert reply.status_code == 200
        assert list(reply.json()) == ["message"]

    def test_does_not_tell_who_has_an_account(self, running):
        client, email = running
        known = _request_reset(client, email)
        unknown = _request_reset(client, f"nobody-{uuid.uuid4().hex}@example.com")
        assert unknown.status_code == known.status_code
        assert unknown.content == known.content
        assert dict(unknown.headers) == dict(known.headers)

    def test_only_the_development_setting_adds_the_token(self, running, monkeypatch):
        client, email = running
        exposed = {}
        for value in ["1", "true", "YES", "", "0", "false", "no", "on", "dev"]:
            monkeypatch.setenv(EXPOSE, value)
            exposed[value] = "reset_token" in _request_reset(client, email).json()
        assert [value for value, is_exposed in exposed.items() if is_exposed] == [
            "1",
            "true",
            "YES",
        ]

        monkeypatch.setenv(EXPOSE, "1")
        token = _request_reset(client, email).json()["reset_token"]
        body = {"reset_token": token, "new_password": "second-password"}
        assert _post(client, "reset-password/confirm", **body).status_code == 200
        assert _login_status(client, email, "second-password") == 200
        unknown = _request_reset(client, "nobody@example.com")
        assert unknown.status_code == 200
        assert list(unknown.json()) == ["message"]


class TestDelivery:
    @pytest.mark.parametrize("kind", ["sync", "async", "async-object"])
    def test_a_delivered_token_resets_the_password(self, running, set_sender, caplog, kind):
        caplog.set_level(logging.DEBUG)
        client, email = running
        sent = []

        def send(*message):
            sent.append(message)

        async def send_async(*message):
            sent.append(message)

        class Sender:
            async def __call__(self, *message):
                sent.append(message)

        set_sender({"sync": send, "async": send_async, "async-object": Sender()}[kind])

        unknown = _request_reset(client, "nobody@example.com")
        assert sent == []
        known = _request_reset(client, email)
        assert (unknown.status_code, unknown.content) == (known.status_code, known.content)

        [(to, name, token)] = sent
        assert (to, name) == (email, "Ann")
        assert token not in known.text

        body = {"reset_token": token, "new_password": "second-password"}
        assert _post(client, "reset-password/confirm", **body).status_code == 200
        assert _login_status(client, email, PASSWORD) == 401
        assert _login_status(client, email, "second-password") == 200
        assert token not in caplog.text

    def test_a_failure_changes_nothing_and_logs_no_token(self, running, set_sender, caplog):
        caplog.set_level(logging.DEBUG)
        client, email = running
        tokens = []

        def fail(email, name, token):
            tokens.append(token)
            raise RuntimeError(f"could not send {token}")

        before = _request_reset(client, email)
        set_sender(fail)
        failed = _request_reset(client, email)

        assert (failed.status_code, failed.content) == (before.status_code, before.content)
        assert "Password reset delivery failed" in caplog.text
        assert "RuntimeError" in caplog.text
        assert len(tokens) == 1
        assert tokens[0] not in caplog.text

    @pytest.mark.parametrize("kind", ["sync", "async"])
    def test_the_answer_does_not_wait_for_delivery(self, running, set_sender, kind):
        """The sender waits for the finished answer, so the reverse order times out."""
        _, email = running
        answered = threading.Event()
        in_time = []

        def send(*message):
            in_time.append(answered.wait(5))

        async def send_async(*message):
            for _ in range(500):
                if answered.is_set():
                    break
                await asyncio.sleep(0.01)
            in_time.append(answered.is_set())

        set_sender(send if kind == "sync" else send_async)
        body = json.dumps({"email": email}).encode()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/auth/reset-password/request",
            "raw_path": b"/api/auth/reset-password/request",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("test", 1),
            "server": ("test", 80),
        }

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send_response(message):
            if message["type"] == "http.response.body" and not message.get("more_body"):
                answered.set()

        asyncio.run(_app_module().app(scope, receive, send_response))
        assert in_time == [True]


class TestStartup:
    def test_each_start_uses_the_current_setting_and_sender(
        self, database, set_sender, monkeypatch
    ):
        first, second = [], []
        set_sender(lambda *message: first.append(message))
        monkeypatch.setenv(EXPOSE, "1")
        with _running_app() as (client, email):
            assert "reset_token" in _request_reset(client, email).json()
        assert len(first) == 1

        set_sender(lambda *message: second.append(message))
        monkeypatch.delenv(EXPOSE)
        with _running_app() as (client, email):
            assert list(_request_reset(client, email).json()) == ["message"]
        assert len(first) == 1
        assert [to for to, _, _ in second] == [email]

    def test_warns_once_when_tokens_have_nowhere_to_go(
        self, database, set_sender, monkeypatch, caplog
    ):
        def warnings_at_start() -> int:
            caplog.clear()
            with TestClient(_app_module().app):
                pass
            return caplog.text.count("Password reset tokens are not delivered")

        try:
            assert warnings_at_start() == 1

            set_sender(lambda *message: None)
            assert warnings_at_start() == 0

            set_sender(None)
            monkeypatch.setenv(EXPOSE, "1")
            assert warnings_at_start() == 0

            monkeypatch.delenv(EXPOSE)
            monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
            assert warnings_at_start() == 0
        finally:
            _app_module().jwt_service = None


def test_registration_sign_in_and_password_change_still_work(running, set_sender):
    client, email = running  # registered through the API
    sent = []
    set_sender(lambda *message: sent.append(message))
    assert _login_status(client, email, PASSWORD) == 200

    module = _app_module()
    user_entity = module.metadata_loader.get_entity("User")
    same_email = {"conditions": [{"field": "email", "operator": "eq", "value": email}]}
    [user] = module.db.query(user_entity, filter=same_email)["data"]
    tokens = module.jwt_service.generate_token_pair(user_id=user["id"])
    changed = client.post(
        "/api/auth/change-password",
        json={"current_password": PASSWORD, "new_password": "second-password"},
        headers={"Authorization": f"Bearer {tokens.access_token}"},
    )
    assert changed.status_code == 200
    assert _login_status(client, email, "second-password") == 200

    _request_reset(client, email)
    body = {"reset_token": sent[0][2], "new_password": "third-password"}
    assert _post(client, "reset-password/confirm", **body).status_code == 200
    assert _login_status(client, email, "second-password") == 401
    assert _login_status(client, email, "third-password") == 200
