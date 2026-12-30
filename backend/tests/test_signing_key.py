"""No token is signed or accepted with a key that is in the source code (MF-067).

Every server here is a fresh process with its own project folder and SQLite database:
``signing_key_process.py`` for the API, ``python -m metaforge.mcp`` for the MCP server.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from .signing_key_process import DRAFT, OLD_KEYS, resign

TESTS_DIR = Path(__file__).parent
REPO_METADATA = TESTS_DIR.parent.parent / "metadata"
SETTING = "METAFORGE_SECRET_KEY"

# Every way to have no usable key, and keys of one's own (short, and with outer spaces)
NO_KEY = {"unset": None, "empty": "", "spaces": "   ", "old-dev": OLD_KEYS[0], "old": OLD_KEYS[1]}
OWN_KEY = {"own": "a-key-of-our-own-with-32-bytes-or-more", "own-short": " short key "}


def _project(folder: Path) -> Path:
    shutil.copytree(REPO_METADATA, folder / "metadata")
    return folder


def _environment(folder: Path, setting: str | None) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name != "DATABASE_URL" and not name.startswith("METAFORGE_")
    }
    env["METAFORGE_DB_PATH"] = str(folder / "data" / "test.db")
    if setting is not None:
        env[SETTING] = setting
    return env


def _warnings(text: str) -> int:
    return text.count(f"{SETTING} is ")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


class ApiRun:
    """What one API process did, and what it wrote per phase."""

    def __init__(self, folder: Path, setting: str | None):
        facts = folder / "facts.json"
        done = subprocess.run(
            [sys.executable, str(TESTS_DIR / "signing_key_process.py"), str(facts)],
            capture_output=True,
            text=True,
            cwd=_project(folder),
            env=_environment(folder, setting),
            timeout=120,
        )
        assert done.returncode == 0, done.stderr
        self.facts = json.loads(facts.read_text())
        self.stdout = done.stdout
        _, *phases = done.stderr.split("\n== ")
        self.logged = dict(phase.split("\n", 1) for phase in phases)


@pytest.fixture(scope="module")
def api_run(tmp_path_factory):
    runs: dict[str, ApiRun] = {}

    def run(name: str) -> ApiRun:
        if name not in runs:
            setting = {**NO_KEY, **OWN_KEY}[name]
            runs[name] = ApiRun(tmp_path_factory.mktemp(name), setting)
        return runs[name]

    return run


@pytest.mark.parametrize("name", [*NO_KEY, *OWN_KEY])
class TestApi:
    def test_refuses_tokens_signed_with_an_old_key(self, api_run, name):
        facts = api_run(name).facts
        refused = {"access": 401, "refresh": 401, "reset": 400, "warning": 422}
        assert facts["forged"] == {old: refused for old in OLD_KEYS}
        assert facts["forged_password"] == 401
        assert facts["key_is_public"] is False
        if NO_KEY.get(name):  # a value that is refused as a key signs nothing either
            assert facts["made_with_setting"] == {"access": 401, "warning": 422}

    def test_sign_in_reset_and_warnings_work(self, api_run, name):
        facts = api_run(name).facts
        assert (facts["sign_in"], facts["refresh"], facts["signed_out"]) == (200, 200, 401)
        assert (facts["reset"], facts["old_password"], facts["new_password"]) == (200, 401, 200)
        assert (facts["warned"], facts["confirmed"]) == (202, 201)
        assert facts["key_is_public"] is False

    def test_reloads_and_a_second_start_keep_the_key(self, api_run, name):
        facts = api_run(name).facts
        assert facts["reloads"] == [200, 200]
        assert facts["after_reload"] == {"access": 200, "warning": 201}
        assert facts["after_restart"] == {
            "access": 200,
            "refresh": 200,
            "reset": 200,
            "warning": 201,
        }
        assert facts["new_sign_in"] == 200
        assert facts["one_key"] is True
        assert facts["key_is_public"] is False


@pytest.mark.parametrize("name", NO_KEY)
class TestApiWithoutAKey:
    def test_each_start_warns_once(self, api_run, name):
        run = api_run(name)
        counts = {phase: _warnings(text) for phase, text in run.logged.items()}
        assert counts == {"start 1": 1, "running 1": 0, "reload": 0, "start 2": 1, "running 2": 0}
        for part in ("sign in again after a restart", "other's tokens", f"Set {SETTING}"):
            assert part in run.logged["start 1"]
        assert run.stdout == ""

    def test_the_key_is_random_and_stays_inside(self, api_run, name):
        facts = api_run(name).facts
        assert facts["key_bytes"] >= 32
        assert facts["key_is_public"] is False
        assert facts["key_is_setting"] is False
        shown = [facts["key_logged"], facts["key_returned"], facts["key_in_files"]]
        assert shown == [False, False, False]


def test_every_process_makes_its_own_key(api_run):
    digests = {api_run(name).facts["key_digest"] for name in NO_KEY}
    assert len(digests) == len(NO_KEY)


@pytest.mark.parametrize("name", OWN_KEY)
def test_a_key_of_ones_own_is_used_as_given(api_run, name):
    """Holds on older versions too: nothing changes for these servers."""
    run = api_run(name)
    assert run.facts["key_is_setting"] is True
    assert run.facts["made_with_setting"] == {"access": 200, "warning": 201}
    assert [_warnings(text) for text in run.logged.values()] == [0] * 5


def test_warns_with_auth_turned_off_too(tmp_path, monkeypatch, caplog):
    from fastapi.testclient import TestClient

    from metaforge.api import app

    monkeypatch.chdir(_project(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv(SETTING, raising=False)
    monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
    for _ in range(2):
        caplog.clear()
        with TestClient(app):
            assert _warnings(caplog.text) == 1


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


# Both ways to start it
MCP_COMMANDS = {
    "python -m": ["-m", "metaforge.mcp"],
    "metaforge mcp": ["-c", "from metaforge.cli import main; main()", "mcp"],
}


class McpRun:
    """An MCP server process on stdio, spoken to in plain JSON-RPC."""

    def __init__(self, folder: Path, setting: str | None, command: str = "python -m"):
        self._errors = folder / "stderr.txt"
        self.stdout: list[str] = []
        with self._errors.open("w") as errors:
            self._process = subprocess.Popen(
                [sys.executable, *MCP_COMMANDS[command]],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
                cwd=_project(folder),
                env=_environment(folder, setting),
            )
        self._send(
            "initialize",
            protocolVersion="2025-03-26",
            capabilities={},
            clientInfo={"name": "test", "version": "1"},
        )
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _write(self, message: dict) -> None:
        self._process.stdin.write(json.dumps(message) + "\n")
        self._process.stdin.flush()

    def _send(self, method: str, **params) -> dict:
        number = len(self.stdout) + 1000
        self._write({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        while line := self._process.stdout.readline():
            self.stdout.append(line)
            if (message := json.loads(line)).get("id") == number:
                return message["result"]
        raise AssertionError(self.logged())

    def tool(self, tool: str, **arguments) -> dict:
        reply = self._send("tools/call", name=tool, arguments=arguments)
        return json.loads(reply["content"][0]["text"])

    def logged(self) -> str:
        return self._errors.read_text()

    def close(self) -> str:
        """Stop the server and return what it logged."""
        try:
            self._process.stdin.close()
            self.stdout += self._process.stdout.readlines()
            self._process.wait(timeout=30)
        finally:
            self._process.kill()
            self._process.wait()
            self._process.stdout.close()
        return self.logged()


@pytest.mark.parametrize("command", MCP_COMMANDS)
@pytest.mark.parametrize("name", [*NO_KEY, *OWN_KEY])
def test_mcp_server_warns_when_it_starts(tmp_path, name, command):
    """Right after the handshake, and also when no tool is ever called."""
    expected = 1 if name in NO_KEY else 0
    server = McpRun(tmp_path, {**NO_KEY, **OWN_KEY}[name], command)
    try:
        assert _warnings(server.logged()) == expected
        assert not (tmp_path / "data").exists()  # the databases wait for the first tool call
    finally:
        logged = server.close()

    assert _warnings(logged) == expected
    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in server.stdout)


@pytest.mark.parametrize("name", [*NO_KEY, *OWN_KEY])
def test_mcp_server(tmp_path, name):
    setting = {**NO_KEY, **OWN_KEY}[name]
    server = McpRun(tmp_path, setting)
    try:
        warned = server.tool(
            "create_record", entity="Contact", data={"firstName": "Cy", "lastName": "Cole"}
        )
        assert warned["requiresAcknowledgment"] is True
        new = {"entity": "Contact", "data": warned["data"]}
        token = warned["acknowledgmentToken"]
        saved = server.tool("create_record", **new, acknowledge_token=token)

        change = {"entity": "Contact", "id": saved["data"]["id"], "data": {"lastName": "Coe"}}
        warned = server.tool("update_record", **change)
        update_token = warned["acknowledgmentToken"]

        for old in OLD_KEYS:
            forged = [
                server.tool("create_record", **new, acknowledge_token=resign(token, old)),
                server.tool("update_record", **change, acknowledge_token=resign(update_token, old)),
            ]
            codes = [reply.get("errors", [{}])[0].get("code") for reply in forged]
            assert codes == ["ACKNOWLEDGMENT_INVALID"] * 2

        changed = server.tool("update_record", **change, acknowledge_token=update_token)
        assert changed["data"]["lastName"] == "Coe"

        assert "error" not in server.tool("draft_entity", yaml=DRAFT)  # reloads the metadata
        again = server.tool("create_record", **new, acknowledge_token=token)
        assert again["data"]["lastName"] == "Cole"
    finally:
        logged = server.close()

    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in server.stdout)
    assert _warnings(logged) == (1 if name in NO_KEY else 0)


@pytest.mark.parametrize("name", [*NO_KEY, *OWN_KEY])
def test_mcp_services_share_the_key_across_starts_and_reloads(tmp_path, monkeypatch, caplog, name):
    from metaforge.mcp.bootstrap import initialize_services, reload_metadata

    setting = {**NO_KEY, **OWN_KEY}[name]
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
    if setting is None:
        monkeypatch.delenv(SETTING, raising=False)
    else:
        monkeypatch.setenv(SETTING, setting)
    caplog.set_level(logging.DEBUG)
    _project(tmp_path)

    keys = set()
    for _ in range(2):
        caplog.clear()
        services = initialize_services(tmp_path)
        try:
            keys.add(services.acknowledgment_service.secret_key)
            for _ in range(2):
                keys.add(services.lifecycle_factory.secret_key)
                keys.add(services.draft_lifecycle_factory.secret_key)
                reload_metadata(services)
        finally:
            services.db.close()
            services.draft_db.close()
        assert _warnings(caplog.text) == 0  # the server warns when it starts

    [key] = keys
    assert key not in OLD_KEYS
    assert (key == setting) is (name in OWN_KEY)
    if name in NO_KEY:
        assert len(key.encode()) >= 32
        assert key not in caplog.text


def test_the_lifecycle_factory_has_no_key_of_its_own():
    from metaforge.validation.integration import EntityLifecycleFactory

    assert EntityLifecycleFactory(None, None).secret_key is None
    assert EntityLifecycleFactory(None, None, "given").secret_key == "given"
