"""Databases for dataset tests: tables made from a model, filled and dropped (MF-053)."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import pytest

from metaforge.metadata.loader import MetadataLoader
from metaforge.persistence import DatabaseConfig, PersistenceAdapter, create_adapter

# Read at import: other tests change the variable while they run.
_PG_URL = os.environ.get("DATABASE_URL", "")


class Database:
    """An adapter whose tables exist only while a test holds records in them."""

    def __init__(self, adapter: PersistenceAdapter):
        self.adapter = adapter

    @contextmanager
    def holding(
        self, model: MetadataLoader, records: Mapping[str, list[dict[str, Any]]]
    ) -> Iterator[PersistenceAdapter]:
        entities = [model.get_entity(name) for name in model.list_entities()]
        try:
            for entity in entities:
                self.adapter.initialize_entity(entity)
            for name, rows in records.items():
                for row in rows:
                    self.adapter.create_no_commit(model.get_entity(name), row)
            self.adapter.commit()
            yield self.adapter
        finally:
            self.adapter.rollback()
            for entity in entities:
                table = self.adapter._table_name(entity.name)
                self.adapter.conn.execute(f"DROP TABLE IF EXISTS {table}")
            self.adapter.commit()


@contextmanager
def open_database(kind: str) -> Iterator[Database]:
    """SQLite in memory, or a schema of its own in the database at DATABASE_URL."""
    if kind == "sqlite":
        adapter = create_adapter(DatabaseConfig("sqlite:///:memory:"))
        adapter.connect()
        try:
            yield Database(adapter)
        finally:
            adapter.close()
        return
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not a postgresql:// URL")
    adapter = create_adapter(DatabaseConfig(_PG_URL))
    adapter.connect()
    schema = f"datasets_{uuid.uuid4().hex}"
    try:
        adapter.conn.execute(f"CREATE SCHEMA {schema}")
        adapter.conn.execute(f"SET search_path TO {schema}")
        adapter.commit()
        yield Database(adapter)
    finally:
        adapter.rollback()
        adapter.conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        adapter.commit()
        adapter.close()
