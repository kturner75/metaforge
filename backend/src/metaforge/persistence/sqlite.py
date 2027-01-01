"""SQLite persistence adapter."""

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from metaforge.datasets import DatasetDefinition, ReadAccess
from metaforge.datasets.check import Model
from metaforge.metadata.loader import EntityModel, FieldDefinition
from metaforge.core.types import get_storage_type
from metaforge.persistence.adapter import UncommittedWork
from metaforge.persistence.cascade import chunks, plan_delete
from metaforge.persistence.datasets import (
    DatasetPage,
    SQLiteConditions,
    SQLiteDialect,
    run_dataset_query,
)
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
from metaforge.metadata.status import rank_case


# A value sqlite3 can't pass on: a list or an object (which error depends on the Python
# version), a number that is too large, text that isn't valid Unicode
_VALUE_ERRORS = (
    sqlite3.InterfaceError,
    sqlite3.ProgrammingError,
    OverflowError,
    UnicodeEncodeError,
)


def _is_value_error(exc: Exception) -> bool:
    return isinstance(exc, _VALUE_ERRORS)


def _is_long_pattern(exc: Exception) -> bool:
    """Whether the text to look for is longer than SQLite's LIKE takes."""
    return (
        isinstance(exc, sqlite3.OperationalError)
        and str(exc) == "LIKE or GLOB pattern too complex"
    )


class SQLiteAdapter:
    """Simple SQLite persistence adapter."""

    def __init__(self, db_path: Path | str = ":memory:"):
        self.db_path = str(db_path)
        self.conn: sqlite3.Connection | None = None
        self._sequence_service: SequenceService | None = None
        self._dataset_conditions = SQLiteConditions()
        self._work = UncommittedWork()

    def connect(self) -> None:
        """Establish database connection."""
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._dataset_conditions.register(self.conn)
        # Initialize sequence service
        self._sequence_service = SequenceService(self.conn)
        self._finish_work(undone=True)

    def close(self) -> None:
        """Close database connection."""
        if self.conn:
            self.conn.close()
            self.conn = None
        self._finish_work(undone=True)

    def uncommitted_work(self) -> UncommittedWork:
        """See ``PersistenceAdapter.uncommitted_work()``."""
        return self._work

    def _finish_work(self, *, undone: bool) -> None:
        """Record how the current uncommitted work ended and start a fresh tracker."""
        self._work.undone = undone
        self._work = UncommittedWork()

    @contextmanager
    def undo_on_error(self, *, then_commit: bool = False) -> Iterator[None]:
        """See ``PersistenceAdapter.undo_on_error()``."""
        within = self.conn.in_transaction
        if within:
            self.conn.execute("SAVEPOINT undo_on_error")
        try:
            yield
            if then_commit:
                self.commit()  # fails when the file is locked, and leaves all pending
        except BaseException:
            if not within:
                self.conn.rollback()  # holds nothing but this block's work
            elif self.conn.in_transaction:  # some errors end the transaction by themselves
                self.conn.execute("ROLLBACK TO undo_on_error")
                self.conn.execute("RELEASE undo_on_error")
            else:
                self._finish_work(undone=True)
            raise
        if within and self.conn.in_transaction:
            self.conn.execute("RELEASE undo_on_error")

    def has_uncommitted_work(self) -> bool:
        """See ``PersistenceAdapter.has_uncommitted_work()``.

        sqlite3 opens a transaction for a write, not for a read, and leaves it open
        when the write fails. So the methods below undo a write that fails.
        """
        return self.conn.in_transaction

    @contextmanager
    def _answering(self, entity: EntityModel, filter: dict | None) -> Iterator[None]:
        """Say so if the reason a read fails is a value in the filter."""
        try:
            yield
        except Exception as exc:
            for same, needs in ((_is_value_error, None), (_is_long_pattern, "shorter text")):
                if same(exc):
                    explain_refused_value(
                        entity,
                        filter,
                        str,
                        "?",
                        lambda *test: self._refuses(entity, same, *test),
                        needs,
                    )
            raise

    def _refuses(
        self,
        entity: EntityModel,
        same: Callable[[Exception], bool],
        where: str,
        values: list[Any],
    ) -> bool:
        """Whether this condition fails the same way when it is the only one."""
        sql = f"SELECT 1 FROM {self._table_name(entity.name)} WHERE {where} LIMIT 1"
        try:
            self.conn.execute(sql, values).fetchall()
        except Exception as exc:
            return same(exc)
        return False

    def initialize_entity(self, entity: EntityModel) -> None:
        """Create table for entity if it doesn't exist."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        columns = []
        for field in entity.fields:
            storage_type = get_storage_type(field.type)
            col_def = f"{field.name} {storage_type}"
            if field.primary_key:
                col_def += " PRIMARY KEY"
            columns.append(col_def)

        table_name = self._table_name(entity.name)
        sql = f"CREATE TABLE IF NOT EXISTS {table_name} ({', '.join(columns)})"
        self.conn.execute(sql)
        self.commit()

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
            tenant_id: Tenant ID for sequence scoping (for tenant-scoped entities)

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

        # Build INSERT
        fields = [f for f in entity.fields if f.name in data]
        field_names = [f.name for f in fields]
        placeholders = ["?" for _ in fields]
        values = [stored_value(f.type, data[f.name]) for f in fields]

        table_name = self._table_name(entity.name)
        sql = f"INSERT INTO {table_name} ({', '.join(field_names)}) VALUES ({', '.join(placeholders)})"

        with self.undo_on_error():
            self.conn.execute(sql, values)
        self.commit()

        return self.get(entity, data[pk])

    def get(self, entity: EntityModel, id: str) -> dict[str, Any] | None:
        """Fetch a single record by ID."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"SELECT * FROM {table_name} WHERE {pk} = ?"

        cursor = self.conn.execute(sql, [id])
        row = cursor.fetchone()

        if row:
            return dict(row)
        return None

    def update(self, entity: EntityModel, id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        """Update an existing record."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        # Add audit timestamp
        if "updatedAt" in [f.name for f in entity.fields]:
            data["updatedAt"] = datetime.utcnow().isoformat()

        # Don't update primary key; read-only fields can be updated by the system
        # (e.g., computed fields like fullName)
        updatable = [
            f for f in entity.fields
            if f.name in data and not f.primary_key
        ]

        if not updatable:
            return self.get(entity, id)

        set_clause = ", ".join([f"{f.name} = ?" for f in updatable])
        values = [stored_value(f.type, data[f.name]) for f in updatable]
        values.append(id)

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"UPDATE {table_name} SET {set_clause} WHERE {pk} = ?"

        with self.undo_on_error():
            self.conn.execute(sql, values)
        self.commit()

        return self.get(entity, id)

    def delete(self, entity: EntityModel, id: str) -> bool:
        """Delete a record."""
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"DELETE FROM {table_name} WHERE {pk} = ?"

        with self.undo_on_error():
            cursor = self.conn.execute(sql, [id])
        self.commit()

        return cursor.rowcount > 0

    # -----------------------------------------------------------------
    # Transaction management for hook system
    # -----------------------------------------------------------------

    def next_id(self, entity: EntityModel, tenant_id: str | None = None) -> str:
        """Take the next id for an entity from its sequence. This commits."""
        if not self._sequence_service:
            raise RuntimeError("Database not connected")
        value = self._sequence_service.next_id(
            entity_name=entity.name,
            abbreviation=entity.abbreviation,
            scope=entity.scope,
            tenant_id=tenant_id,
        )
        self._finish_work(undone=False)
        return value

    def create_no_commit(
        self,
        entity: EntityModel,
        data: dict[str, Any],
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a new record without committing.

        Same as create() but skips conn.commit(). The caller is
        responsible for calling commit() or rollback().
        """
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
        field_names = [f.name for f in fields]
        placeholders = ["?" for _ in fields]
        values = [stored_value(f.type, data[f.name]) for f in fields]

        table_name = self._table_name(entity.name)
        cols = ", ".join(field_names)
        phs = ", ".join(placeholders)
        sql = f"INSERT INTO {table_name} ({cols}) VALUES ({phs})"

        with self.undo_on_error():
            self.conn.execute(sql, values)
            # No commit — caller manages transaction
            return self.get(entity, data[pk])

    def update_no_commit(
        self, entity: EntityModel, id: str, data: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Update a record without committing.

        Same as update() but skips conn.commit().
        """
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

        set_clause = ", ".join([f"{f.name} = ?" for f in updatable])
        values = [stored_value(f.type, data[f.name]) for f in updatable]
        values.append(id)

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"UPDATE {table_name} SET {set_clause} WHERE {pk} = ?"

        with self.undo_on_error():
            self.conn.execute(sql, values)
            # No commit — caller manages transaction
            return self.get(entity, id)

    def delete_no_commit(self, entity: EntityModel, id: str) -> bool:
        """Delete a record without committing.

        Same as delete() but skips conn.commit().
        """
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        sql = f"DELETE FROM {table_name} WHERE {pk} = ?"

        with self.undo_on_error():
            cursor = self.conn.execute(sql, [id])
        # No commit — caller manages transaction

        return cursor.rowcount > 0

    def commit(self) -> None:
        """Commit the current transaction."""
        if not self.conn:
            raise RuntimeError("Database not connected")
        self.conn.commit()
        self._finish_work(undone=False)

    def rollback(self) -> None:
        """Roll back the current transaction."""
        if not self.conn:
            raise RuntimeError("Database not connected")
        self.conn.rollback()
        self._finish_work(undone=True)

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
            for batch in chunks(values):
                marks = ", ".join("?" for _ in batch)
                sql = f"SELECT {pk} FROM {table_name} WHERE {fk_field} IN ({marks})"
                found.extend(row[0] for row in self.conn.execute(sql, batch).fetchall())
        except sqlite3.OperationalError as exc:
            # No table or column (e.g. a draft that was never created): nothing refers.
            # After any other error nobody knows, so the delete must not go on.
            if str(exc).startswith(("no such table", "no such column")):
                return []
            raise
        return found

    def _delete_ids(self, entity: EntityModel, ids: list[Any]) -> None:
        """Delete rows by primary key, without committing."""
        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        for batch in chunks(ids):
            marks = ", ".join("?" for _ in batch)
            self.conn.execute(f"DELETE FROM {table_name} WHERE {pk} IN ({marks})", batch)

    def _nullify_ids(self, entity: EntityModel, fk_field: str, ids: list[Any]) -> None:
        """Set ``fk_field`` to null on rows by primary key, without committing."""
        table_name = self._table_name(entity.name)
        pk = entity.primary_key
        for batch in chunks(ids):
            marks = ", ".join("?" for _ in batch)
            self.conn.execute(
                f"UPDATE {table_name} SET {fk_field} = NULL WHERE {pk} IN ({marks})", batch
            )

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

        # SELECT clause
        if fields:
            select_fields = ", ".join(fields)
        else:
            select_fields = "*"

        # WHERE clause
        where_clause, where_values = build_where(entity, filter, str, "?")

        # ORDER BY clause
        order_clause = ""
        order_values: list[Any] = []
        if sort:
            order_parts = []
            for s in sort:
                direction = "DESC" if s.get("direction") == "desc" else "ASC"
                if "rank" in s:  # needs-action order (ADR-0021), from resolve_sort()
                    case_sql, case_values = rank_case(s["field"], s["rank"], "?")
                    order_parts.append(f"{case_sql} {direction}")
                    order_values.extend(case_values)
                else:
                    order_parts.append(f"{s['field']} {direction}")
            order_clause = f" ORDER BY {', '.join(order_parts)}"

        # Pagination
        limit_clause = ""
        if limit:
            limit_clause = f" LIMIT {limit} OFFSET {offset}"

        # Execute query
        sql = f"SELECT {select_fields} FROM {table_name}{where_clause}{order_clause}{limit_clause}"
        count_sql = f"SELECT COUNT(*) FROM {table_name}{where_clause}"
        with self._answering(entity, filter):
            cursor = self.conn.execute(sql, where_values + order_values)
            rows = [dict(row) for row in cursor.fetchall()]

            # Get total count
            total = self.conn.execute(count_sql, where_values).fetchone()[0]

        return {
            "data": rows,
            "pagination": {
                "total": total,
                "limit": limit,
                "offset": offset,
                "hasMore": (offset + len(rows)) < total if limit else False,
            },
        }

    ALLOWED_AGGREGATES = {"count", "sum", "avg", "min", "max"}

    DATE_TRUNC_FORMATS: dict[str, str] = {
        "day": "%Y-%m-%d",
        "week": "%Y-W%W",
        "month": "%Y-%m",
        "year": "%Y",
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
                      aggregate must be one of: count, sum, avg, min, max.
                      For count, field can be "*" to count all rows.
            filter: Optional filter (same format as query())
            date_trunc: Optional mapping of field names to truncation levels
                        (day, week, month, year). When a groupBy field has a
                        date_trunc entry, it is wrapped in strftime() so that
                        datetime values are bucketed to the specified level.

        Returns:
            {"data": [...], "total": N} where each data item has
            the group_by fields plus measure result columns.
        """
        if not self.conn:
            raise RuntimeError("Database not connected")

        table_name = self._table_name(entity.name)

        # Validate date_trunc fields and levels
        if date_trunc:
            for field, level in date_trunc.items():
                check_field(entity, field, "dateTrunc")
                if level not in self.DATE_TRUNC_FORMATS:
                    raise ValueError(
                        f"Unsupported dateTrunc level '{level}' for field '{field}'. "
                        f"Allowed: {', '.join(sorted(self.DATE_TRUNC_FORMATS))}"
                    )

        # Validate group_by fields exist in entity
        if group_by:
            for gf in group_by:
                check_field(entity, gf, "groupBy")

        where_clause, where_values = build_where(entity, filter, str, "?")

        # Only once everything the caller did supply has been checked
        if not measures:
            return {"data": [], "total": 0}

        # Build SELECT and GROUP BY parts, applying date truncation where needed
        select_parts: list[str] = []
        group_parts: list[str] = []
        if group_by:
            for gf in group_by:
                trunc_level = (date_trunc or {}).get(gf)
                if trunc_level:
                    fmt = self.DATE_TRUNC_FORMATS[trunc_level]
                    expr = f"strftime('{fmt}', {gf})"
                    select_parts.append(f"{expr} AS {gf}")
                    group_parts.append(expr)
                else:
                    select_parts.append(gf)
                    group_parts.append(gf)

        for m in measures:
            agg, agg_field, label = check_measure(entity, m, self.ALLOWED_AGGREGATES)
            alias = quote_identifier(label)

            if agg == "count" and agg_field == "*":
                select_parts.append(f"COUNT(*) AS {alias}")
            elif agg == "count":
                select_parts.append(f"COUNT({agg_field}) AS {alias}")
            else:
                select_parts.append(f"{agg.upper()}({agg_field}) AS {alias}")

        select_clause = ", ".join(select_parts)

        # GROUP BY clause
        group_clause = ""
        if group_parts:
            group_clause = f" GROUP BY {', '.join(group_parts)}"

        # ORDER BY truncated group fields for chronological output
        order_clause = ""
        if group_parts:
            order_clause = f" ORDER BY {', '.join(group_parts)}"

        sql = f"SELECT {select_clause} FROM {table_name}{where_clause}{group_clause}{order_clause}"
        with self._answering(entity, filter):
            cursor = self.conn.execute(sql, where_values)
            rows = [dict(row) for row in cursor.fetchall()]

        return {"data": rows, "total": len(rows)}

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
            SQLiteDialect(self, self._dataset_conditions),
            dataset,
            model=model,
            access=access,
            tenant_id=tenant_id,
            parameters=parameters,
            limit=limit,
            offset=offset,
        )

    def drop_entity_table(self, entity_name: str) -> None:
        """Drop the table for an entity (used by the sandbox to discard draft data)."""
        if not self.conn:
            raise RuntimeError("Database not connected")
        table_name = self._table_name(entity_name)
        self.conn.execute(f"DROP TABLE IF EXISTS {table_name}")
        self.commit()

    def _table_name(self, entity_name: str) -> str:
        """Convert entity name to table name."""
        # Simple snake_case conversion
        result = []
        for i, char in enumerate(entity_name):
            if char.isupper() and i > 0:
                result.append("_")
            result.append(char.lower())
        return "".join(result)

    def hydrate_relations(
        self,
        records: list[dict[str, Any]],
        entity: EntityModel,
        metadata_loader: Any,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Hydrate relation fields with display values.

        For each relation field, looks up the related record and adds
        a `{fieldName}_display` field with the display value.

        Args:
            records: List of records to hydrate
            entity: The entity metadata
            metadata_loader: Metadata loader for resolving related entities
            tenant_id: The caller's tenant. A link to a record it can't reach
                gets no display value; without a tenant, that is people and tenants

        Returns:
            Records with display values added
        """
        if not records:
            return records

        # Find relation fields
        relation_fields = [
            f for f in entity.fields
            if f.type == "relation" and f.relation
        ]

        if not relation_fields:
            return records

        # For each relation field, batch lookup the display values
        for field in relation_fields:
            related_entity = metadata_loader.get_entity(field.relation.entity)
            if not related_entity:
                continue

            # Collect all unique IDs for this relation
            ids = list({
                r.get(field.name)
                for r in records
                if r.get(field.name) is not None
            })

            if not ids:
                continue

            # Lookup the related records
            display_field = field.relation.display_field
            related_records = self._lookup_display_values(
                related_entity, ids, display_field, tenant_id
            )

            # Map ID -> display value
            display_map = {
                r["id"]: r.get("_display", r.get(display_field, ""))
                for r in related_records
            }

            # Add display values to records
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
        """Lookup display values for a list of IDs.

        Args:
            entity: The entity to lookup
            ids: List of primary key values
            display_field: The field to use for display
            tenant_id: The caller's tenant

        Returns:
            List of records with id and display field
        """
        if not self.conn or not ids:
            return []

        table_name = self._table_name(entity.name)
        pk = entity.primary_key

        # Only records the caller's tenant can reach, as in a list of them
        reach, values = build_where(entity, with_tenant_filter(entity, tenant_id, None), str, "?")
        where = f"{reach} AND" if reach else " WHERE"

        # Build query
        placeholders = ", ".join(["?" for _ in ids])
        sql = f"SELECT {pk} as id, {display_field} as _display FROM {table_name}{where} {pk} IN ({placeholders})"

        try:
            cursor = self.conn.execute(sql, [*values, *ids])
            return [dict(row) for row in cursor.fetchall()]
        except Exception:
            # If display field doesn't exist, return empty
            return []
