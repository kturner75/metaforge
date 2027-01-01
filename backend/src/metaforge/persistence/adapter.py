"""PersistenceAdapter Protocol — shared interface for all database adapters."""

from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any, Protocol, runtime_checkable

from metaforge.datasets import DatasetDefinition, ReadAccess
from metaforge.datasets.check import Model
from metaforge.metadata.loader import EntityModel
from metaforge.persistence.datasets import DatasetPage


class UncommittedWork:
    """Outcome of the adapter's current uncommitted work.

    A save takes the current instance right after writing its record. When the
    transaction ends, the adapter sets ``undone`` and replaces it with a fresh
    instance, so later commits or rollbacks do not overwrite how earlier work ended.
    """

    def __init__(self) -> None:
        self.undone = False


@runtime_checkable
class PersistenceAdapter(Protocol):
    """Interface all persistence adapters must implement.

    Matches the public API of SQLiteAdapter. Adapters for other databases
    (e.g., PostgreSQL) must conform to this protocol.
    """

    # Raw connection handle. Type varies by adapter (sqlite3.Connection,
    # sqlalchemy.engine.Connection, etc.). Used by SavedConfigStore and
    # SequenceService until they are refactored to use the adapter directly.
    conn: Any

    def connect(self) -> None: ...

    def close(self) -> None: ...

    def initialize_entity(self, entity: EntityModel) -> None: ...

    def create(
        self,
        entity: EntityModel,
        data: dict[str, Any],
        tenant_id: str | None = None,
    ) -> dict[str, Any]: ...

    def get(self, entity: EntityModel, id: str) -> dict[str, Any] | None: ...

    def update(
        self, entity: EntityModel, id: str, data: dict[str, Any]
    ) -> dict[str, Any] | None: ...

    def delete(self, entity: EntityModel, id: str) -> bool: ...

    def query(
        self,
        entity: EntityModel,
        fields: list[str] | None = None,
        filter: dict | None = None,
        sort: list[dict] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]: ...

    def aggregate(
        self,
        entity: EntityModel,
        group_by: list[str] | None = None,
        measures: list[dict] | None = None,
        filter: dict | None = None,
        date_trunc: dict[str, str] | None = None,
    ) -> dict[str, Any]: ...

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
    ) -> DatasetPage: ...

    def hydrate_relations(
        self,
        records: list[dict[str, Any]],
        entity: EntityModel,
        metadata_loader: Any,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def handle_delete_relations(
        self,
        entity: EntityModel,
        id: str,
        metadata_loader: Any,
    ) -> list[str]: ...

    def next_id(self, entity: EntityModel, tenant_id: str | None = None) -> str: ...

    # Transaction management for hook system

    def create_no_commit(
        self,
        entity: EntityModel,
        data: dict[str, Any],
        tenant_id: str | None = None,
    ) -> dict[str, Any]: ...

    def update_no_commit(
        self, entity: EntityModel, id: str, data: dict[str, Any]
    ) -> dict[str, Any] | None: ...

    def delete_no_commit(self, entity: EntityModel, id: str) -> bool: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def has_uncommitted_work(self) -> bool:
        """Whether something was written and not yet committed; reading doesn't count."""
        ...

    def uncommitted_work(self) -> UncommittedWork:
        """Return the outcome tracker for the adapter's current uncommitted work."""
        ...

    def undo_on_error(self, *, then_commit: bool = False) -> AbstractContextManager[None]:
        """A block whose writes are undone if it ends in an error, and nothing else is.

        Uncommitted work from before the block stays, and can still be committed.
        ``then_commit`` commits after it. Nothing inside may commit (taking an id
        from a sequence does) or await.
        """
        ...
