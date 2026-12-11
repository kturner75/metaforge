"""Reads skip the tenant filter on an entity with no tenantId field.

A tenant-scoped entity that leaves out ``tenantId`` (every sandbox draft so far)
has no column to filter on. Filtering on it anyway made every list, relation
lookup and aggregate on such an entity fail with a 500 once a user was signed
in, which broke the draft screens and the relation pickers on their forms.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metaforge.metadata.loader import EntityModel, FieldDefinition, is_tenant_filtered

BACKEND_DIR = Path(__file__).parent.parent


def _entity(scope: str, with_tenant: bool) -> EntityModel:
    fields = [FieldDefinition(name="id", type="id", display_name="ID", primary_key=True)]
    if with_tenant:
        fields.append(FieldDefinition(name="tenantId", type="relation", display_name="Tenant"))
    return EntityModel(
        name="Thing",
        display_name="Thing",
        plural_name="Things",
        primary_key="id",
        fields=fields,
        scope=scope,
    )


@pytest.mark.parametrize(
    "scope, with_tenant, expected",
    [("tenant", True, True), ("tenant", False, False), ("global", True, False)],
)
def test_is_tenant_filtered(scope, with_tenant, expected):
    assert is_tenant_filtered(_entity(scope, with_tenant)) is expected


@pytest.fixture
def auth_client(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("METAFORGE_DISABLE_AUTH", raising=False)
    monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret")
    monkeypatch.chdir(BACKEND_DIR)

    from metaforge.api.app import app  # noqa: F401

    module = sys.modules["metaforge.api.app"]
    try:
        with TestClient(module.app) as client:
            tokens = module.jwt_service.generate_token_pair(
                user_id="user-1", tenant_id="tenant-1", role="admin"
            )
            client.headers["Authorization"] = f"Bearer {tokens.access_token}"
            yield client, module
    finally:
        module.jwt_service = None


def _tenantless_tenant_entity(module) -> str:
    for entity in module.metadata_loader.entities.values():
        if entity.scope == "tenant" and not is_tenant_filtered(entity):
            return entity.name
    pytest.skip("no tenant-scoped entity without a tenantId field in the sample metadata")


def test_query_and_aggregate_work_without_a_tenant_field(auth_client):
    client, module = auth_client
    name = _tenantless_tenant_entity(module)

    response = client.post(f"/api/query/{name}", json={"limit": 5})
    assert response.status_code == 200, response.text

    response = client.post(
        f"/api/aggregate/{name}",
        json={"measures": [{"field": "*", "aggregate": "count", "label": "count"}]},
    )
    assert response.status_code == 200, response.text


def test_tenant_entities_are_still_filtered(auth_client):
    client, _ = auth_client
    response = client.post("/api/query/Contact", json={"limit": 5})
    assert response.status_code == 200
    assert response.json()["data"] == []  # nothing in tenant-1
