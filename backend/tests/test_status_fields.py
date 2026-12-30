"""Tests for MF-032: status fields, tones and the needs-action sort (ADR-0021).

Covers:
  - the loader reads ``status`` and checks tone / actionOrder / closed on options
  - the JSON Schemas accept the new keys and reject bad values
  - the shared helpers (needs-action order, serialization, sort resolution)
  - the SQLite adapter sorts by actionOrder
  - /api/metadata, /api/query and the MCP tools expose and use all of it
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import pytest
import yaml

from metaforge.metadata.loader import EntityModel, FieldDefinition, MetadataLoader
from metaforge.metadata.status import (
    TONES,
    StatusConfig,
    action_ordered_values,
    primary_status_field,
    rank_case,
    resolve_sort,
    serialize_options,
    serialize_status,
)
from metaforge.metadata.validator import validate_yaml_file
from metaforge.persistence.sqlite import SQLiteAdapter

TICKET_YAML = """\
entity: Ticket
abbreviation: TKT
fields:
  - name: id
    type: id
    primaryKey: true
  - name: title
    type: name
  - name: state
    type: picklist
    status: true
    options:
      - value: new
        label: New
        tone: info
        actionOrder: 2
      - value: blocked
        label: Blocked
        tone: danger
        actionOrder: 1
      - value: waiting
        label: Waiting
      - value: done
        label: Done
        tone: success
        closed: true
  - name: priority
    type: picklist
    status:
      listFilter: false
    options:
      - value: low
        label: Low
      - value: high
        label: High
        tone: warning
"""


@pytest.fixture
def metadata_dir(tmp_path: Path) -> Path:
    for sub in ("entities", "drafts", "blocks"):
        (tmp_path / sub).mkdir()
    return tmp_path


def _load(metadata_dir: Path, entity_yaml: str) -> MetadataLoader:
    (metadata_dir / "entities" / "entity.yaml").write_text(entity_yaml)
    loader = MetadataLoader(metadata_dir)
    loader.load_all()
    return loader


def _field(entity: EntityModel, name: str) -> FieldDefinition:
    return next(f for f in entity.fields if f.name == name)


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


class TestLoaderReadsStatus:
    def test_status_true_and_list_filter_override(self, metadata_dir):
        entity = _load(metadata_dir, TICKET_YAML).get_entity("Ticket")
        assert _field(entity, "state").status == StatusConfig(list_filter=True)
        assert _field(entity, "priority").status == StatusConfig(list_filter=False)
        assert _field(entity, "title").status is None

    def test_first_status_field_is_primary(self, metadata_dir):
        entity = _load(metadata_dir, TICKET_YAML).get_entity("Ticket")
        assert primary_status_field(entity).name == "state"

    def test_no_status_field(self, metadata_dir):
        yaml_text = "entity: Thing\nabbreviation: THG\nfields:\n  - name: id\n    type: id\n"
        entity = _load(metadata_dir, yaml_text).get_entity("Thing")
        assert primary_status_field(entity) is None

    def test_status_false_is_not_a_status(self, metadata_dir):
        yaml_text = TICKET_YAML.replace("    status: true\n", "    status: false\n")
        entity = _load(metadata_dir, yaml_text).get_entity("Ticket")
        assert _field(entity, "state").status is None

    @pytest.mark.parametrize("field_type", ["text", "multi_picklist"])
    def test_only_a_picklist_can_be_a_status(self, metadata_dir, field_type):
        yaml_text = (
            "entity: Bad\nabbreviation: BAD\nfields:\n"
            f"  - name: code\n    type: {field_type}\n    status: true\n"
        )
        with pytest.raises(ValueError, match="only a picklist can be a status"):
            _load(metadata_dir, yaml_text)

    def test_unknown_status_setting(self, metadata_dir):
        yaml_text = TICKET_YAML.replace("      listFilter: false\n", "      showAll: false\n")
        with pytest.raises(ValueError, match="unknown status setting"):
            _load(metadata_dir, yaml_text)

    def test_bad_tone_names_the_option(self, metadata_dir):
        yaml_text = TICKET_YAML.replace("tone: danger", "tone: red")
        with pytest.raises(ValueError, match="'Ticket.state' option 'blocked': tone 'red'"):
            _load(metadata_dir, yaml_text)

    def test_bad_action_order(self, metadata_dir):
        yaml_text = TICKET_YAML.replace("actionOrder: 1", "actionOrder: first")
        with pytest.raises(ValueError, match="actionOrder must be a whole number"):
            _load(metadata_dir, yaml_text)

    def test_bad_closed(self, metadata_dir):
        yaml_text = TICKET_YAML.replace("closed: true", "closed: sometimes")
        with pytest.raises(ValueError, match="closed must be true or false"):
            _load(metadata_dir, yaml_text)

    def test_color_and_repeated_order_only_warn(self, metadata_dir, caplog):
        yaml_text = TICKET_YAML.replace("actionOrder: 2", "actionOrder: 1").replace(
            "        label: Waiting\n", "        label: Waiting\n        color: '#999'\n"
        )
        with caplog.at_level(logging.WARNING):
            entity = _load(metadata_dir, yaml_text).get_entity("Ticket")
        assert entity is not None
        assert "'color' is deprecated" in caplog.text
        assert "actionOrder 1 repeats option 'new'" in caplog.text


# ---------------------------------------------------------------------------
# JSON Schema
# ---------------------------------------------------------------------------


def _write(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.dump(data))
    return path


def _entity_with(tmp_path: Path, field: dict) -> Path:
    return _write(
        tmp_path / "entities" / "E.yaml",
        {"entity": "E", "fields": [{"name": "id", "type": "id"}, field]},
    )


class TestSchema:
    def test_ticket_is_valid(self, tmp_path):
        f = tmp_path / "entities" / "Ticket.yaml"
        f.parent.mkdir(parents=True)
        f.write_text(TICKET_YAML)
        assert validate_yaml_file(f, "entity.schema.json") == []

    @pytest.mark.parametrize("tone", TONES)
    def test_every_tone_is_valid(self, tmp_path, tone):
        field = {
            "name": "s",
            "type": "picklist",
            "options": [{"value": "a", "label": "A", "tone": tone}],
        }
        assert validate_yaml_file(_entity_with(tmp_path, field), "entity.schema.json") == []

    @pytest.mark.parametrize(
        "field",
        [
            {"name": "s", "type": "picklist", "options": [{"value": "a", "tone": "red"}]},
            {"name": "s", "type": "picklist", "options": [{"value": "a", "actionOrder": "1"}]},
            {"name": "s", "type": "picklist", "options": [{"value": "a", "closed": "yes"}]},
            {"name": "s", "type": "picklist", "status": "yes"},
            {"name": "s", "type": "picklist", "status": {"showAll": True}},
            {"name": "s", "type": "picklist", "status": {"listFilter": "no"}},
        ],
    )
    def test_bad_values_rejected(self, tmp_path, field):
        assert validate_yaml_file(_entity_with(tmp_path, field), "entity.schema.json") != []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_needs_action_order(self):
        options = [
            {"value": "new", "actionOrder": 2},
            {"value": "done", "closed": True, "actionOrder": 0},
            {"value": "waiting"},
            {"value": "blocked", "actionOrder": 1},
            {"value": "archived", "closed": True},
        ]
        # Open before closed; ordered before unordered; declared order breaks ties.
        assert action_ordered_values(options) == ["blocked", "new", "waiting", "done", "archived"]

    def test_no_order_keeps_declared_order(self):
        options = [{"value": "b"}, {"value": "a"}, {"value": "c"}]
        assert action_ordered_values(options) == ["b", "a", "c"]
        assert action_ordered_values(None) == []

    def test_serialize_options_fills_tone_and_drops_color(self):
        served = serialize_options(
            [{"value": "a", "label": "A", "color": "#f00"}, {"value": "b", "tone": "danger"}]
        )
        assert served == [
            {"value": "a", "label": "A", "tone": "neutral"},
            {"value": "b", "tone": "danger"},
        ]
        assert serialize_options(None) is None

    def test_serialize_status(self):
        on = FieldDefinition(name="s", type="picklist", display_name="S", status=StatusConfig())
        off = FieldDefinition(name="t", type="picklist", display_name="T")
        assert serialize_status(on) == {"listFilter": True}
        assert serialize_status(off) is None

    def test_resolve_sort_adds_rank(self, metadata_dir):
        entity = _load(metadata_dir, TICKET_YAML).get_entity("Ticket")
        sort = [{"field": "state", "by": "actionOrder"}, {"field": "title"}]
        assert resolve_sort(entity, sort) == [
            {"field": "state", "by": "actionOrder", "rank": ["blocked", "new", "waiting", "done"]},
            {"field": "title"},
        ]
        assert resolve_sort(entity, None) is None

    def test_resolve_sort_errors(self, metadata_dir):
        entity = _load(metadata_dir, TICKET_YAML).get_entity("Ticket")
        with pytest.raises(ValueError, match="not supported"):
            resolve_sort(entity, [{"field": "state", "by": "tone"}])
        with pytest.raises(ValueError, match="needs a picklist field"):
            resolve_sort(entity, [{"field": "title", "by": "actionOrder"}])

    def test_rank_case(self):
        sql, params = rank_case('"state"', ["b", "a"], "%s")
        assert sql == 'CASE "state" WHEN %s THEN 0 WHEN %s THEN 1 ELSE 2 END'
        assert params == ["b", "a"]


# ---------------------------------------------------------------------------
# SQLite adapter
# ---------------------------------------------------------------------------


_PG_URL = os.environ.get("DATABASE_URL", "")


def _adapter(kind: str):
    if kind == "sqlite":
        return SQLiteAdapter(":memory:")
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not a postgresql:// URL")
    from metaforge.persistence import DatabaseConfig, create_adapter

    return create_adapter(DatabaseConfig(url=_PG_URL))


def _drop_pg(adapter) -> None:
    adapter.conn.execute(f"DROP TABLE IF EXISTS {adapter._table_name('Ticket')}")
    adapter.conn.commit()


class TestAdapterSort:
    @pytest.fixture(params=["sqlite", "postgresql"])
    def setup(self, request, metadata_dir):
        entity = _load(metadata_dir, TICKET_YAML).get_entity("Ticket")
        adapter = _adapter(request.param)
        adapter.connect()
        if request.param == "postgresql":
            _drop_pg(adapter)
        adapter.initialize_entity(entity)
        for title, state in [
            ("one", "done"),
            ("two", "new"),
            ("three", "waiting"),
            ("four", "blocked"),
            ("five", "new"),
            ("six", None),
        ]:
            adapter.create(entity, {"title": title, "state": state})
        yield adapter, entity
        if request.param == "postgresql":
            _drop_pg(adapter)
        adapter.close()

    def test_sorts_in_needs_action_order(self, setup):
        adapter, entity = setup
        sort = resolve_sort(entity, [{"field": "state", "by": "actionOrder"}, {"field": "title"}])
        result = adapter.query(entity, sort=sort)
        assert [r["title"] for r in result["data"]] == [
            "four",
            "five",
            "two",
            "three",
            "one",
            "six",
        ]

    def test_descending_and_filtered(self, setup):
        adapter, entity = setup
        sort = resolve_sort(
            entity,
            [{"field": "state", "by": "actionOrder", "direction": "desc"}, {"field": "title"}],
        )
        result = adapter.query(
            entity,
            filter={"conditions": [{"field": "state", "operator": "neq", "value": "new"}]},
            sort=sort,
        )
        titles = [r["title"] for r in result["data"]]
        assert titles == ["six", "one", "three", "four"]  # six has no state, so it isn't new
        assert result["pagination"]["total"] == 4


# ---------------------------------------------------------------------------
# API and MCP
# ---------------------------------------------------------------------------


def _make_contact_status(monkeypatch, loader):
    """Give the sample Contact's status picklist tones, an order and the designation."""
    contact = loader.get_entity("Contact")
    status = _field(contact, "status")
    options = [
        {"value": "active", "label": "Active", "tone": "success", "actionOrder": 2},
        {"value": "inactive", "label": "Inactive", "closed": True},
        {"value": "lead", "label": "Lead", "tone": "info", "actionOrder": 1},
    ]
    monkeypatch.setattr(status, "options", options)
    monkeypatch.setattr(status, "status", StatusConfig())


class TestApi:
    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
        monkeypatch.setenv("METAFORGE_DISABLE_AUTH", "1")
        monkeypatch.chdir(Path(__file__).parent.parent)

        from fastapi.testclient import TestClient

        from metaforge.api.app import app

        with TestClient(app) as client:
            _make_contact_status(monkeypatch, sys.modules["metaforge.api.app"].metadata_loader)
            yield client

    def test_metadata_serves_tones_and_status(self, client):
        data = client.get("/api/metadata/Contact").json()
        assert data["statusField"] == "status"
        status = _field_json(data, "status")
        assert status["status"] == {"listFilter": True}
        assert [o["tone"] for o in status["options"]] == ["success", "neutral", "info"]
        assert _field_json(data, "firstName")["status"] is None

    def test_query_sorts_by_action_order(self, client):
        for name, status in [("Ann", "inactive"), ("Bo", "active"), ("Cy", "lead")]:
            data = {"firstName": name, "lastName": "Test", "status": status}
            data["email"] = f"{name.lower()}@example.com"
            resp = client.post("/api/entities/Contact", json={"data": data})
            if resp.status_code == 202:  # acknowledge the "no company" warning
                body = resp.json()
                resp = client.post(
                    "/api/entities/Contact",
                    json={"data": body["data"], "acknowledgeWarnings": body["acknowledgmentToken"]},
                )
            assert resp.status_code == 201, resp.text
        resp = client.post(
            "/api/query/Contact",
            json={
                "fields": ["firstName", "status"],
                "sort": [{"field": "status", "by": "actionOrder"}],
            },
        )
        assert resp.status_code == 200, resp.text
        assert [r["status"] for r in resp.json()["data"]] == ["lead", "active", "inactive"]

    def test_query_rejects_unknown_sort_by(self, client):
        resp = client.post("/api/query/Contact", json={"sort": [{"field": "status", "by": "tone"}]})
        assert resp.status_code == 400
        assert "not supported" in resp.json()["detail"]


def _field_json(data: dict, name: str) -> dict:
    return next(f for f in data["fields"] if f["name"] == name)


class TestMcp:
    @pytest.fixture
    def services(self, tmp_path, monkeypatch):
        import metaforge.mcp.server as server_module

        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
        monkeypatch.chdir(Path(__file__).parent.parent)
        server_module._services = None
        svc = server_module._get_services()
        try:
            yield svc
        finally:
            if svc.db:
                svc.db.close()
            server_module._services = None

    def test_metadata_serves_tones_and_status(self, services, monkeypatch):
        import metaforge.mcp.server as server_module

        _make_contact_status(monkeypatch, services.metadata_loader)
        result = server_module.get_entity_metadata.fn("Contact")
        assert result["statusField"] == "status"
        status = _field_json(result, "status")
        assert status["status"] == {"listFilter": True}
        assert status["options"][1] == {
            "value": "inactive",
            "label": "Inactive",
            "closed": True,
            "tone": "neutral",
        }

    def test_query_rejects_bad_sort(self, services, monkeypatch):
        import metaforge.mcp.server as server_module

        result = server_module.query_records.fn(
            "Contact", sort=[{"field": "firstName", "by": "actionOrder"}]
        )
        assert "needs a picklist field" in result["error"]
