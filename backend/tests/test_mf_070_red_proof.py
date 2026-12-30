import pytest

from tests.dataset_databases import open_database


def test_postgresql_failure_turns_check_red():
    with open_database("postgresql") as database:
        row = database.adapter.conn.execute("SELECT version() AS version").fetchone()
        assert row is not None
        pytest.fail(f"Intentional failure against PostgreSQL: {row['version']}")


def test_sqlite_passes():
    with open_database("sqlite") as database:
        row = database.adapter.conn.execute("SELECT sqlite_version() AS version").fetchone()
        assert row is not None
        assert row["version"]
