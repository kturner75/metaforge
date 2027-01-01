"""PostgreSQL persistence adapter.

Uses psycopg v3 (psycopg[binary]>=3.1.0) for database access.
Mirrors SQLiteAdapter method-for-method with PostgreSQL-specific SQL:
  - %s placeholders instead of ?
  - DATE_TRUNC() instead of strftime()
  - INSERT ... ON CONFLICT DO UPDATE for sequences
  - dict_row cursor factory for dict-based row access

Identifier quoting strategy
----------------------------
PostgreSQL folds unquoted identifiers to lowercase. MetaForge uses
camelCase field names (e.g. ``firstName``, ``createdAt``), so every
table name and column name in DDL and DML must be double-quoted to
preserve the original casing and avoid conflicts with reserved words
such as ``user``, ``order``, ``group``, and ``default``.

Helper methods:
  ``_table_name(entity_name)`` → ``"snake_case_name"``
  ``_col(name)``               → ``"name"`` (quoted column identifier)
  ``_select_cols(entity)``     → comma-separated list of
                                  ``"col" AS "col"`` expressions so that
                                  dict_row always yields the original
                                  camelCase keys even though PostgreSQL
                                  stores column names in lowercase.
"""

from __future__ import annotations

import selectors
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from threading import RLock
from typing import Any

from metaforge.core.types import get_storage_type
from metaforge.datasets import DatasetDefinition, ReadAccess
from metaforge.datasets.check import Model
from metaforge.metadata.loader import EntityModel
from metaforge.metadata.status import rank_case
from metaforge.persistence.adapter import UncommittedWork
from metaforge.persistence.cascade import chunks, plan_delete
from metaforge.persistence.datasets import DatasetPage, PostgreSQLDialect, run_dataset_query
from metaforge.persistence.filters import (
    build_where,
    check_field,
    check_measure,
    check_query,
    explain_refused_value,
    quote_identifier,
    stored_value,
    with_tenant_filter,
)
from metaforge.persistence.sequences import SequenceService

# Missing table and missing column
_NOT_THERE = {"42P01", "42703"}
# What a value of the wrong type fails with, besides psycopg's DataError: no such
# operator, mismatched types, no cast, unknown type, ambiguous operator
_WRONG_TYPE = {"42883", "42804", "42846", "42P18", "42725"}


def _is_value_error(exc: Exception) -> bool:
    """Whether a statement failed over what was in it, not over the server or its tables."""
    import psycopg

    if isinstance(exc, (psycopg.DataError, UnicodeEncodeError)):
        return True
    if not isinstance(exc, psycopg.ProgrammingError):
        return False
    # Without a code it comes from psycopg itself, which can't send such a value
    return exc.sqlstate is None or exc.sqlstate in _WRONG_TYPE


def _has_unread_data(conn: Any) -> bool:
    """Whether the socket has unread bytes or EOF; idle, healthy ones have none."""
    import psycopg

    try:
        fd = conn.fileno()
        if fd < 0:
            return True
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            return bool(selector.select(0))
    except (psycopg.OperationalError, psycopg.InterfaceError, OSError, ValueError):
        return True


def _col(name: str) -> str:
    """Return a double-quoted PostgreSQL column identifier.

    Example: _col("firstName") → '"firstName"'
    """
    return quote_identifier(name)


class PostgreSQLAdapter:
    """PostgreSQL persistence adapter using psycopg v3."""

    def __init__(self, url: str):
        # Accept both postgresql:// and postgresql+psycopg:// URLs.
        # psycopg.connect() wants a plain libpq DSN or postgres:// URL,
        # so strip the +psycopg driver suffix when present.
        self.url = url.replace("postgresql+psycopg://", "postgresql://")
        self.conn: Any = None
        self._sequence_service: SequenceService | None = None
        # Worker threads share the connection, and transaction blocks have to close
        # in the order they were opened. Reentrant, because the methods nest.
        self._lock = RLock()
        self._depth = 0
        self._uncommitted = False
        self._work = UncommittedWork()

    def _open(self) -> None:
        """Open a connection and its sequence service, putting both in place together."""
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(self.url, row_factory=dict_row)
        try:
            conn.autocommit = False
            sequence_service = SequenceService(conn, dialect="postgresql")
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise
        self.conn = conn
        self._sequence_service = sequence_service

    def _conn_lost(self) -> bool:
        """Whether the current connection is closed or in an unknown state."""
        from psycopg.pq import TransactionStatus

        return (
            self.conn.closed
            or self.conn.info.transaction_status == TransactionStatus.UNKNOWN
        )

    def _ensure_connected(self) -> None:
        """Replace a lost connection before an outermost block when nothing is uncommitted.

        Must be called with ``self._lock`` held and ``self._depth == 0``.
        """
        if not self.conn:
            raise RuntimeError("Database not connected")

        import psycopg
        from psycopg.pq import TransactionStatus

        if self._uncommitted:
            if self._conn_lost():
                raise psycopg.OperationalError(
                    "Database connection was lost with uncommitted work; "
                    "commit or roll back before continuing"
                )
            return

        lost = self._conn_lost()
        if not lost and self.conn.info.transaction_status == TransactionStatus.IDLE:
            if _has_unread_data(self.conn):
                try:
                    with self.conn.transaction():
                        self.conn.execute("SELECT 1")
                except (psycopg.OperationalError, psycopg.InterfaceError):
                    lost = self._conn_lost()
                    if not lost:
                        raise

        if lost:
            if not self.conn.closed:
                try:
                    self.conn.close()
                except Exception:
                    pass
            self._open()

    def connect(self) -> None:
        """Establish database connection."""
        with self._lock:
            self._open()
            self._uncommitted = False
            self._finish_work(undone=True)

    def close(self) -> None:
        """Close database connection."""
        with self._lock:
            if self.conn:
                self.conn.close()
                self.conn = None
            self._sequence_service = None
            self._uncommitted = False
            self._finish_work(undone=True)

    def uncommitted_work(self) -> UncommittedWork:
        """See ``PersistenceAdapter.uncommitted_work()``."""
        with self._lock:
            return self._work

    def _finish_work(self, *, undone: bool) -> None:
        """Record how the current uncommitted work ended and start a fresh tracker."""
        self._work.undone = undone
        self._work = UncommittedWork()

    # ------------------------------------------------------------------
    # Undoing a statement that fails, and reconnecting after a cut
    #
    # After an error PostgreSQL refuses everything until a rollback, and a
    # rollback of the connection would also take the uncommitted work of a save
    # or delete. So every statement runs in one of these blocks, which undo
    # only what ran inside them. Never await inside one: another request would
    # use the connection in between.
    #
    # At the start of an outermost block (reading, undo_on_error, next_id,
    # has_uncommitted_work), a lost connection is replaced when nothing is
    # uncommitted: an idle connection is checked without a round trip via
    # selectors, probing with SELECT 1 only when the socket has unread data.
    # A nested block never reconnects. If uncommitted work was written before
    # the connection was lost, every call raises until commit() or rollback()
    # ends that save, or the outermost block that wrote it fails and undoes it.
    # ------------------------------------------------------------------

    @contextmanager
    def reading(self) -> Iterator[None]:
        """For statements that only read: a savepoint, or a transaction if none is open."""
        import psycopg

        with self._lock:
            if self._depth == 0:
                self._ensure_connected()
            self._depth += 1
            try:
                with self.conn.transaction():
                    yield
                    if self._conn_lost():
                        raise psycopg.OperationalError("Database connection was lost")
            finally:
                self._depth -= 1

    @contextmanager
    def undo_on_error(self, *, then_commit: bool = False) -> Iterator[None]:
        """For statements that write; see ``PersistenceAdapter.undo_on_error()``."""
        import psycopg
        from psycopg.pq import TransactionStatus

        with self._lock:
            if self._depth == 0:
                self._ensure_connected()
            had_uncommitted = self._uncommitted
            self._depth += 1
            try:
                if self.conn.info.transaction_status == TransactionStatus.IDLE:
                    # Not transaction(): with none open that commits, and the caller decides
                    try:
                        yield
                        if self._conn_lost():
                            raise psycopg.OperationalError("Database connection was lost")
                    except BaseException:
                        if not self._conn_lost():
                            try:
                                self.conn.rollback()  # holds nothing but this block's work
                            except (psycopg.OperationalError, psycopg.InterfaceError):
                                if not self._conn_lost():
                                    raise
                        if not had_uncommitted:
                            self._uncommitted = False
                        raise
                else:
                    try:
                        with self.conn.transaction():
                            yield
                            if self._conn_lost():
                                raise psycopg.OperationalError("Database connection was lost")
                    except BaseException:
                        if not had_uncommitted:
                            self._uncommitted = False
                        raise
                if then_commit:
                    try:
                        self.conn.commit()
                    except BaseException:
                        self._finish_work(undone=True)
                        raise
                    else:
                        self._finish_work(undone=False)
                    finally:
                        self._uncommitted = False
                elif self.conn.info.transaction_status != TransactionStatus.IDLE:
                    self._uncommitted = True
            finally:
                self._depth -= 1

    def has_uncommitted_work(self) -> bool:
        """See ``PersistenceAdapter.has_uncommitted_work()``."""
        import psycopg
        from psycopg.pq import TransactionStatus

        with self._lock:
            if self._depth == 0:
                self._ensure_connected()
            self._depth += 1
            try:
                if self._conn_lost():
                    raise psycopg.OperationalError("the connection is closed")
                if self.conn.info.transaction_status != TransactionStatus.INTRANS:
                    return False
                # Open, but maybe only by a read outside these blocks. A write takes an id.
                sql = "SELECT pg_current_xact_id_if_assigned() IS NOT NULL AS written"
                with self.reading():
                    return self.conn.execute(sql).fetchone()["written"]
            finally:
                self._depth -= 1

    @contextmanager
    def _answering(self, entity: EntityModel, filter: dict | None) -> Iterator[None]:
        """Read, and say so if the reason it fails is a value in the filter."""
        try:
            with self.reading():
                yield
        except Exception as exc:
            if _is_value_error(exc):
                explain_refused_value(
                    entity, filter, _col, "%s", lambda *test: self._refuses(entity, *test)
                )
            raise

    def _refuses(self, entity: EntityModel, where: str, values: list[Any]) -> bool:
        """Whether this condition fails over its value when it is the only one."""
        sql = f"SELECT 1 FROM {self._table_name(entity.name)} WHERE {where} LIMIT 1"
        try:
            with self.reading():
                self.conn.execute(sql, values)
        except Exception as exc:
            return _is_value_error(exc)
        return False

    # ------------------------------------------------------------------
    # Identifier helpers
    # ------------------------------------------------------------------

    def _table_name(self, entity_name: str) -> str:
        """Convert entity name to a double-quoted snake_case table name.

        Quoting prevents conflicts with PostgreSQL reserved words
        (e.g. 'user', 'order', 'group') while preserving exact case.
        """
        result = []
        for i, char in enumerate(entity_name):
            if char.isupper() and i > 0:
                result.append("_")
            result.append(char.lower())
        snake = "".join(result)
        return f'"{snake}"'

    def _select_cols(self, entity: EntityModel) -> str:
        """Build a SELECT column list that preserves camelCase key names.

        PostgreSQL stores column names in lowercase so ``SELECT *``
        returns lowercased keys. By aliasing each column back to its
        original name we ensure dict_row returns ``{"firstName": ...}``
        instead of ``{"firstname": ...}``.

        Example output::
            "id" AS "id", "firstName" AS "firstName", "createdAt" AS "createdAt"
        """
        parts = [f'{_col(f.name)} AS {_col(f.name)}' for f in entity.fields]
        return ", ".join(parts)

    # ------------------------------------------------------------------
    # Entity initialization
    # ------------------------------------------------------------------

    def initialize_entity(self, entity: EntityModel) -> None:
        """Create table for entity if it doesn't exist."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        columns = []
        for field in entity.fields:
            storage_type = get_storage_type(field.type)
            # Map SQLite storage types to PostgreSQL equivalents
            pg_type = _sqlite_to_pg_type(storage_type)
            col_def = f"{_col(field.name)} {pg_type}"
            if field.primary_key:
                col_def += " PRIMARY KEY"
            columns.append(col_def)

        table_name = self._table_name(entity.name)
        sql = f"CREATE TABLE IF NOT EXISTS {table_name} ({', '.join(columns)})"
        with self.undo_on_error(then_commit=True):
            self.conn.execute(sql)

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def create(
        self,
        entity: EntityModel,
        data: dict[str, Any],
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a new record.

        Args:
            entity: Entity metadata
            data: Record data
            tenant_id: Tenant ID for sequence scoping

        Returns:
            The created record with generated ID
        """
        if not self.conn or not self._sequence_service:
            raise RuntimeError("Database not connected")

        # Generate sequence-based ID if not provided
        pk = entity.primary_key
        if pk not in data or data[pk] is None:
            data[pk] = self.next_id(entity, tenant_id)

        # Add audit timestamps
        now = datetime.utcnow().isoformat()
        if "createdAt" in [f.name for f in entity.fields]:
            data.setdefault("createdAt", now)
        if "updatedAt" in [f.name for f in entity.fields]:
            data.setdefault("updatedAt", now)

        # Build INSERT with quoted column names
        fields = [f for f in entity.fields if f.name in data]
        quoted_cols = ", ".join(_col(f.name) for f in fields)
        placeholders = ", ".join("%s" for _ in fields)
        values = [stored_value(f.type, data[f.name]) for f in fields]

        table_name = self._table_name(entity.name)
        sql = f"INSERT INTO {table_name} ({quoted_cols}) VALUES ({placeholders})"

        with self.undo_on_error(then_commit=True):
            self.conn.execute(sql, values)

        return self.get(entity, data[pk])  # type: ignore[return-value]

    def get(self, entity: EntityModel, id: str) -> dict[str, Any] | None:
        """Fetch a single record by ID."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        select_cols = self._select_cols(entity)
        sql = f"SELECT {select_cols} FROM {table_name} WHERE {_col(pk)} = %s"

        with self.reading():
            row = self.conn.execute(sql, [id]).fetchone()

        return dict(row) if row else None

    def update(self, entity: EntityModel, id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        """Update an existing record."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        # Add audit timestamp
        if "updatedAt" in [f.name for f in entity.fields]:
            data["updatedAt"] = datetime.utcnow().isoformat()

        updatable = [
            f for f in entity.fields
            if f.name in data and not f.primary_key
        ]

        if not updatable:
            return self.get(entity, id)

        set_clause = ", ".join([f"{_col(f.name)} = %s" for f in updatable])
        values = [stored_value(f.type, data[f.name]) for f in updatable]
        values.append(id)

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"UPDATE {table_name} SET {set_clause} WHERE {_col(pk)} = %s"

        with self.undo_on_error(then_commit=True):
            self.conn.execute(sql, values)

        return self.get(entity, id)

    def delete(self, entity: EntityModel, id: str) -> bool:
        """Delete a record."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"DELETE FROM {table_name} WHERE {_col(pk)} = %s"

        with self.undo_on_error(then_commit=True):
            cursor = self.conn.execute(sql, [id])

        return cursor.rowcount > 0

    # -----------------------------------------------------------------
    # Transaction management for hook system
    # -----------------------------------------------------------------

    def next_id(self, entity: EntityModel, tenant_id: str | None = None) -> str:
        """Take the next id for an entity from its sequence. This commits."""
        from psycopg.pq import TransactionStatus

        with self._lock:
            if self._depth == 0:
                self._ensure_connected()
            if not self._sequence_service:
                raise RuntimeError("Database not connected")
            had_uncommitted = self._uncommitted
            self._depth += 1
            try:
                value = self._sequence_service.next_id(
                    entity_name=entity.name,
                    abbreviation=entity.abbreviation,
                    scope=entity.scope,
                    tenant_id=tenant_id,
                )
            except BaseException:
                if (
                    had_uncommitted
                    and not self._conn_lost()
                    and self.conn.info.transaction_status == TransactionStatus.IDLE
                ):
                    self._uncommitted = False
                    self._finish_work(undone=True)
                raise
            else:
                self._uncommitted = False
                self._finish_work(undone=False)
                return value
            finally:
                self._depth -= 1

    def create_no_commit(
        self,
        entity: EntityModel,
        data: dict[str, Any],
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a new record without committing."""
        if not self.conn or not self._sequence_service:
            raise RuntimeError("Database not connected")

        pk = entity.primary_key
        if pk not in data or data[pk] is None:
            data[pk] = self.next_id(entity, tenant_id)

        now = datetime.utcnow().isoformat()
        if "createdAt" in [f.name for f in entity.fields]:
            data.setdefault("createdAt", now)
        if "updatedAt" in [f.name for f in entity.fields]:
            data.setdefault("updatedAt", now)

        fields = [f for f in entity.fields if f.name in data]
        quoted_cols = ", ".join(_col(f.name) for f in fields)
        placeholders = ", ".join("%s" for _ in fields)
        values = [stored_value(f.type, data[f.name]) for f in fields]

        table_name = self._table_name(entity.name)
        sql = f"INSERT INTO {table_name} ({quoted_cols}) VALUES ({placeholders})"

        # No commit — caller manages transaction
        with self.undo_on_error():
            self.conn.execute(sql, values)
            return self.get(entity, data[pk])  # type: ignore[return-value]

    def update_no_commit(
        self, entity: EntityModel, id: str, data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Update a record without committing."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        if "updatedAt" in [f.name for f in entity.fields]:
            data["updatedAt"] = datetime.utcnow().isoformat()

        updatable = [
            f for f in entity.fields
            if f.name in data and not f.primary_key
        ]

        if not updatable:
            return self.get(entity, id)

        set_clause = ", ".join([f"{_col(f.name)} = %s" for f in updatable])
        values = [stored_value(f.type, data[f.name]) for f in updatable]
        values.append(id)

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"UPDATE {table_name} SET {set_clause} WHERE {_col(pk)} = %s"

        # No commit — caller manages transaction
        with self.undo_on_error():
            self.conn.execute(sql, values)
            return self.get(entity, id)

    def delete_no_commit(self, entity: EntityModel, id: str) -> bool:
        """Delete a record without committing."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"DELETE FROM {table_name} WHERE {_col(pk)} = %s"

        # No commit — caller manages transaction
        with self.undo_on_error():
            cursor = self.conn.execute(sql, [id])

        return cursor.rowcount > 0

    def commit(self) -> None:
        """Commit the current transaction.

        Raises if the connection was lost; never commits on a new connection.
        Clears uncommitted-work state so the next outermost block may reconnect.
        """
        if not self.conn:
            raise RuntimeError("Database not connected")
        import psycopg
        from psycopg.pq import TransactionStatus

        with self._lock:
            try:
                if self._uncommitted and self._conn_lost():
                    raise psycopg.OperationalError(
                        "Database connection was lost with uncommitted work"
                    )
                if (
                    not self._conn_lost()
                    and self.conn.info.transaction_status == TransactionStatus.IDLE
                    and _has_unread_data(self.conn)
                ):
                    with self.conn.transaction():
                        self.conn.execute("SELECT 1")
                else:
                    self.conn.commit()
            except BaseException:
                self._finish_work(undone=True)
                raise
            else:
                self._finish_work(undone=False)
            finally:
                self._uncommitted = False

    def rollback(self) -> None:
        """Roll back the current transaction.

        Succeeds quietly if the connection was lost (the server has already undone
        the transaction) and clears uncommitted-work state so the next outermost
        block may reconnect.
        """
        if not self.conn:
            raise RuntimeError("Database not connected")
        import psycopg

        with self._lock:
            try:
                if not self._conn_lost():
                    self.conn.rollback()
            except (psycopg.OperationalError, psycopg.InterfaceError):
                if not self._conn_lost():
                    raise
            self._uncommitted = False
            self._finish_work(undone=True)

    # ------------------------------------------------------------------
    # Relation handling
    # ------------------------------------------------------------------

    def handle_delete_relations(
        self,
        entity: EntityModel,
        id: str,
        metadata_loader: Any,
    ) -> list[str]:
        """Run the onDelete rules of everything that points at this record.

        Cascades go all the way down (a cascaded child's own rules run too),
        with a guard against loops; see ``persistence/cascade.py``. Restrict
        and required-setNull rules are checked against the records that
        survive the delete, before anything changes, so a blocked delete
        leaves the database as it was. Nothing is committed here: the caller
        deletes the record itself and commits.

        Returns:
            List of error messages (empty if delete can proceed)
        """
        if not self.conn:
            raise RuntimeError("Database not connected")

        plan = plan_delete(entity, id, metadata_loader, self._select_referencing_ids)
        if plan.errors:
            return plan.errors

        with self.undo_on_error():
            for other, fk_field, ids in plan.nullify:
                self._nullify_ids(other, fk_field, ids)
            for other, ids in reversed(plan.deletes):
                self._delete_ids(other, ids)
        return []

    def _select_referencing_ids(
        self, entity: EntityModel, fk_field: str, values: list[Any]
    ) -> list[Any]:
        """Primary keys of the rows whose ``fk_field`` is one of ``values``."""
        if not self.conn or not values:
            return []

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        found: list[Any] = []
        try:
            with self.reading():
                for batch in chunks(values):
                    marks = ", ".join("%s" for _ in batch)
                    sql = (
                        f"SELECT {_col(pk)} FROM {table_name}"
                        f" WHERE {_col(fk_field)} IN ({marks})"
                    )
                    for row in self.conn.execute(sql, batch).fetchall():
                        # dict_row gives a dict keyed by column name
                        found.append(next(iter(row.values())) if isinstance(row, dict) else row[0])
        except Exception as exc:
            # No table or column (e.g. a draft that was never created): nothing refers.
            # After any other error nobody knows, so the delete must not go on.
            if getattr(exc, "sqlstate", None) in _NOT_THERE:
                return []
            raise
        return found

    def _delete_ids(self, entity: EntityModel, ids: list[Any]) -> None:
        """Delete rows by primary key, without committing."""
        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        for batch in chunks(ids):
            marks = ", ".join("%s" for _ in batch)
            self.conn.execute(
                f"DELETE FROM {table_name} WHERE {_col(pk)} IN ({marks})", batch
            )

    def _nullify_ids(self, entity: EntityModel, fk_field: str, ids: list[Any]) -> None:
        """Set ``fk_field`` to null on rows by primary key, without committing."""
        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        for batch in chunks(ids):
            marks = ", ".join("%s" for _ in batch)
            self.conn.execute(
                f"UPDATE {table_name} SET {_col(fk_field)} = NULL"
                f" WHERE {_col(pk)} IN ({marks})",
                batch,
            )

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def query(
        self,
        entity: EntityModel,
        fields: list[str] | None = None,
        filter: dict | None = None,
        sort: list[dict] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Query records with filtering, sorting, and pagination."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        check_query(entity, fields, sort)
        table_name = self._table_name(entity.name)

        # SELECT clause — always use explicit aliases to preserve camelCase
        if fields:
            select_fields = ", ".join(
                f"{_col(f)} AS {_col(f)}" for f in fields
            )
        else:
            select_fields = self._select_cols(entity)

        # WHERE clause
        where_clause, where_values = build_where(entity, filter, _col, "%s")

        # ORDER BY clause
        order_clause = ""
        order_values: list[Any] = []
        if sort:
            order_parts = []
            for s in sort:
                direction = "DESC" if s.get("direction") == "desc" else "ASC"
                if "rank" in s:  # needs-action order (ADR-0021), from resolve_sort()
                    case_sql, case_values = rank_case(_col(s["field"]), s["rank"], "%s")
                    order_parts.append(f"{case_sql} {direction}")
                    order_values.extend(case_values)
                else:
                    order_parts.append(f"{_col(s['field'])} {direction}")
            order_clause = f" ORDER BY {', '.join(order_parts)}"

        # Pagination
        limit_clause = ""
        if limit:
            limit_clause = f" LIMIT {limit} OFFSET {offset}"

        sql = (
            f"SELECT {select_fields} FROM {table_name}"
            f"{where_clause}{order_clause}{limit_clause}"
        )
        count_sql = f"SELECT COUNT(*) FROM {table_name}{where_clause}"
        with self._answering(entity, filter):
            cursor = self.conn.execute(sql, where_values + order_values)
            rows = [dict(row) for row in cursor.fetchall()]

            # Get total count
            count_row = self.conn.execute(count_sql, where_values).fetchone()
        if isinstance(count_row, dict):
            total = list(count_row.values())[0]
        else:
            total = count_row[0]

        return {
            "data": rows,
            "pagination": {
                "total": total,
                "limit": limit,
                "offset": offset,
                "hasMore": (offset + len(rows)) < total if limit else False,
            },
        }

    # ------------------------------------------------------------------
    # Aggregate
    # ------------------------------------------------------------------

    ALLOWED_AGGREGATES = {"count", "sum", "avg", "min", "max"}

    # PostgreSQL DATE_TRUNC level names
    DATE_TRUNC_LEVELS: dict[str, str] = {
        "day": "day",
        "week": "week",
        "month": "month",
        "year": "year",
    }

    def aggregate(
        self,
        entity: EntityModel,
        group_by: list[str] | None = None,
        measures: list[dict] | None = None,
        filter: dict | None = None,
        date_trunc: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Aggregate records with GROUP BY and aggregate functions.

        Args:
            entity: Entity metadata
            group_by: Fields to group by
            measures: List of {"field", "aggregate", "label?"} dicts.
            filter: Optional filter
            date_trunc: Optional mapping of field names to truncation levels
                        (day, week, month, year). Uses DATE_TRUNC() on PostgreSQL.

        Returns:
            {"data": [...], "total": N}
        """
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)

        # Validate date_trunc fields and levels
        if date_trunc:
            for field, level in date_trunc.items():
                check_field(entity, field, "dateTrunc")
                if level not in self.DATE_TRUNC_LEVELS:
                    raise ValueError(
                        f"Unsupported dateTrunc level '{level}' for field '{field}'. "
                        f"Allowed: {', '.join(sorted(self.DATE_TRUNC_LEVELS))}"
                    )

        # Validate group_by fields
        if group_by:
            for gf in group_by:
                check_field(entity, gf, "groupBy")

        where_clause, where_values = build_where(entity, filter, _col, "%s")

        # Only once everything the caller did supply has been checked
        if not measures:
            return {"data": [], "total": 0}

        # Build SELECT and GROUP BY parts, quoting column references
        select_parts: list[str] = []
        group_parts: list[str] = []
        if group_by:
            for gf in group_by:
                trunc_level = (date_trunc or {}).get(gf)
                if trunc_level:
                    pg_level = self.DATE_TRUNC_LEVELS[trunc_level]
                    # Cast to timestamp for DATE_TRUNC; TEXT columns need explicit cast
                    expr = f"DATE_TRUNC('{pg_level}', {_col(gf)}::timestamp)"
                    # Return as text to match SQLite strftime output format
                    if trunc_level == "day":
                        select_parts.append(
                            f"TO_CHAR({expr}, 'YYYY-MM-DD') AS {_col(gf)}"
                        )
                    elif trunc_level == "week":
                        select_parts.append(
                            f'TO_CHAR({expr}, \'YYYY-"W"IW\') AS {_col(gf)}'
                        )
                    elif trunc_level == "month":
                        select_parts.append(
                            f"TO_CHAR({expr}, 'YYYY-MM') AS {_col(gf)}"
                        )
                    elif trunc_level == "year":
                        select_parts.append(
                            f"TO_CHAR({expr}, 'YYYY') AS {_col(gf)}"
                        )
                    group_parts.append(expr)
                else:
                    select_parts.append(f"{_col(gf)} AS {_col(gf)}")
                    group_parts.append(_col(gf))

        for m in measures:
            agg, agg_field, label = check_measure(entity, m, self.ALLOWED_AGGREGATES)
            # A literal % is doubled: psycopg reads a single one as a placeholder
            alias = _col(label).replace("%", "%%")

            if agg == "count" and agg_field == "*":
                select_parts.append(f"COUNT(*) AS {alias}")
            elif agg == "count":
                select_parts.append(f"COUNT({_col(agg_field)}) AS {alias}")
            else:
                select_parts.append(
                    f"{agg.upper()}({_col(agg_field)}) AS {alias}"
                )

        select_clause = ", ".join(select_parts)

        # GROUP BY clause
        group_clause = f" GROUP BY {', '.join(group_parts)}" if group_parts else ""

        # ORDER BY
        order_clause = f" ORDER BY {', '.join(group_parts)}" if group_parts else ""

        sql = (
            f"SELECT {select_clause} FROM {table_name}"
            f"{where_clause}{group_clause}{order_clause}"
        )
        with self._answering(entity, filter):
            cursor = self.conn.execute(sql, where_values)
            rows = [dict(row) for row in cursor.fetchall()]

        return {"data": rows, "total": len(rows)}

    # ------------------------------------------------------------------
    # Datasets
    # ------------------------------------------------------------------

    def run_dataset(
        self,
        dataset: DatasetDefinition,
        *,
        model: Model,
        access: ReadAccess,
        tenant_id: str | None,
        parameters: Mapping[str, Any] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> DatasetPage:
        """Run a dataset (MF-053); see ``persistence/datasets.py``."""
        if not self.conn:
            raise RuntimeError("Database not connected")
        return run_dataset_query(
            PostgreSQLDialect(self),
            dataset,
            model=model,
            access=access,
            tenant_id=tenant_id,
            parameters=parameters,
            limit=limit,
            offset=offset,
        )

    # ------------------------------------------------------------------
    # Relation hydration
    # ------------------------------------------------------------------

    def hydrate_relations(
        self,
        records: list[dict[str, Any]],
        entity: EntityModel,
        metadata_loader: Any,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Hydrate relation fields with display values the caller's tenant can reach."""
        if not records:
            return records

        relation_fields = [
            f for f in entity.fields
            if f.type == "relation" and f.relation
        ]

        if not relation_fields:
            return records

        for field in relation_fields:
            related_entity = metadata_loader.get_entity(field.relation.entity)
            if not related_entity:
                continue

            ids = list({
                r.get(field.name)
                for r in records
                if r.get(field.name) is not None
            })

            if not ids:
                continue

            display_field = field.relation.display_field
            related_records = self._lookup_display_values(
                related_entity, ids, display_field, tenant_id
            )

            display_map = {
                r["id"]: r.get("_display", r.get(display_field, ""))
                for r in related_records
            }

            display_key = f"{field.name}_display"
            for record in records:
                fk_value = record.get(field.name)
                if fk_value and fk_value in display_map:
                    record[display_key] = display_map[fk_value]
                else:
                    record[display_key] = None

        return records

    def _lookup_display_values(
        self,
        entity: EntityModel,
        ids: list[str],
        display_field: str,
        tenant_id: str | None,
    ) -> list[dict[str, Any]]:
        """Lookup display values for a list of IDs."""
        if not self.conn or not ids:
            return []

        table_name = self._table_name(entity.name)
        pk = entity.primary_key

        # Only records the caller's tenant can reach, as in a list of them
        reach, values = build_where(entity, with_tenant_filter(entity, tenant_id, None), _col, "%s")
        where = f"{reach} AND" if reach else " WHERE"

        placeholders = ", ".join(["%s" for _ in ids])
        sql = (
            f"SELECT {_col(pk)} AS {_col('id')},"
            f" {_col(display_field)} AS {_col('_display')}"
            f" FROM {table_name}{where} {_col(pk)} IN ({placeholders})"
        )

        try:
            with self.reading():
                cursor = self.conn.execute(sql, [*values, *ids])
                return [dict(row) for row in cursor.fetchall()]
        except Exception:
            return []  # only names to show, so the records come back without them


# ------------------------------------------------------------------
# Type mapping helper
# ------------------------------------------------------------------

def _sqlite_to_pg_type(sqlite_type: str) -> str:
    """Map SQLite column types to PostgreSQL equivalents.

    SQLite uses TEXT, INTEGER, REAL as storage types.
    PostgreSQL uses TEXT, INTEGER, DOUBLE PRECISION.
    """
    mapping = {
        "TEXT": "TEXT",
        "INTEGER": "INTEGER",
        "REAL": "DOUBLE PRECISION",
        "NUMERIC": "NUMERIC",
        "BLOB": "BYTEA",
    }
    return mapping.get(sqlite_type.upper(), "TEXT")
