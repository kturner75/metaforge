"""Datasets for a signed-in caller, the same through the API and the MCP tools (MF-053).

A dataset carries no permissions (MF-ADR-0022). What a caller may read comes only
from who they are: the entities their role can read, the fields of those their
role can see, and the records of their own tenant. Nothing in a request can add
to that, and a request key that isn't known is refused.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from metaforge.auth.permissions import readable_entity
from metaforge.datasets import (
    DatasetDefinitionError,
    DatasetError,
    DatasetLoader,
    DatasetParameterError,
    DatasetRow,
    ReadAccess,
    check_dataset,
)
from metaforge.datasets.check import BoundDataset, iter_conditions
from metaforge.metadata.loader import EntityModel, MetadataLoader
from metaforge.persistence.adapter import PersistenceAdapter
from metaforge.validation import UserContext

DEFAULT_LIMIT = 25
REQUEST_KEYS = ("parameters", "limit", "offset")


class DatasetNotFoundError(DatasetError):
    """There is no dataset with this name."""


@dataclass
class DatasetReader:
    """The datasets as one caller sees them.

    ``can_read`` says whether the caller may read an entity at all; the API and
    the MCP server each pass the rule their own queries follow.
    """

    datasets: DatasetLoader
    model: MetadataLoader
    user_context: UserContext | None
    can_read: Callable[[EntityModel], bool]
    adapter_for: Callable[[EntityModel], PersistenceAdapter]

    def access(self) -> ReadAccess:
        """What the caller may read, for every entity of the model."""
        entities = [self.model.get_entity(name) for name in self.model.list_entities()]
        return ReadAccess(
            {
                entity.name: [f.name for f in readable_entity(entity, self.user_context).fields]
                for entity in entities
                if self.can_read(entity)
            }
        )

    def list(self) -> dict[str, Any]:
        """The datasets whose own entity the caller may read, without their filters."""
        access = self.access()
        return {
            "datasets": [
                {
                    "name": dataset.name,
                    "description": dataset.description,
                    "entity": dataset.entity,
                    "version": dataset.version,
                    "parameters": [
                        {
                            "name": parameter.name,
                            "required": parameter.required,
                            "default": _plain(parameter.default),
                            "description": parameter.description,
                        }
                        for parameter in dataset.parameters
                    ],
                }
                for dataset in self.datasets.list_datasets()
                if access.can_read(dataset.entity)
            ]
        }

    def run(self, name: str, request: Any) -> dict[str, Any]:
        """Run a dataset. ``request`` holds what the caller sent; see REQUEST_KEYS.

        Raises DatasetNotFoundError or one of the errors of a run.
        """
        dataset = self.datasets.get_dataset(name)
        if dataset is None:
            raise DatasetNotFoundError(f"There is no dataset '{name}'", dataset=name)
        request = self._checked(name, request)
        entity = self._one_database(name, check_dataset(dataset, self.model))
        page = self.adapter_for(entity).run_dataset(
            dataset,
            model=self.model,
            access=self.access(),
            tenant_id=self.user_context.tenant_id if self.user_context else None,
            parameters=request.get("parameters"),
            limit=request.get("limit", DEFAULT_LIMIT),
            offset=request.get("offset", 0),
        )
        return {
            "name": page.dataset,
            "version": page.version,
            "parameters": _plain(page.parameters),
            "data": [_row(row, bool(dataset.include)) for row in page.rows],
            "leftOut": [{"entity": item.entity, "field": item.field} for item in page.left_out],
            "pagination": {
                "total": page.total,
                "limit": page.limit,
                "offset": page.offset,
                "hasMore": page.has_more,
            },
        }

    @staticmethod
    def _checked(name: str, request: Any) -> dict[str, Any]:
        def refuse(problem: str) -> DatasetParameterError:
            return DatasetParameterError(f"dataset '{name}': {problem}", dataset=name)

        if request is None:
            return {}
        if not isinstance(request, dict):
            raise refuse(f"a request is an object with {', '.join(REQUEST_KEYS)}")
        try:  # half of a character pair can't be sent back, even in an error
            json.dumps(request, ensure_ascii=False, default=str).encode()
        except UnicodeEncodeError as exc:
            raise refuse("the request holds text that isn't valid") from exc
        for key in request:
            if key not in REQUEST_KEYS:
                raise refuse(f"unknown key '{key}'. Allowed: {', '.join(REQUEST_KEYS)}")
        if not isinstance(request.get("parameters"), (dict, type(None))):
            raise refuse("'parameters' must be an object of names and values")
        return request

    def _one_database(self, name: str, bound: BoundDataset) -> EntityModel:
        """The dataset's entity, once everything it reads is known to be in one database."""
        used = [bound.root.entity]
        for selection in (bound.root, *bound.includes):
            used.append(selection.entity)
            paths = [*selection.fields, *(c.field for c in iter_conditions(selection.filter))]
            used += [path.parent for path in paths if path.parent]
        drafts = sorted({entity.name for entity in used if entity.is_draft})
        live = sorted({entity.name for entity in used if not entity.is_draft})
        if drafts and live:
            raise DatasetDefinitionError(
                f"dataset '{name}': reads draft entities ({', '.join(drafts)}) together with "
                f"live ones ({', '.join(live)}), which are kept in separate databases. "
                "Promote the drafts first",
                dataset=name,
            )
        return used[0]


def _row(row: DatasetRow, with_children: bool) -> dict[str, Any]:
    result: dict[str, Any] = {"id": row.id, "values": row.values}
    if with_children:
        result["children"] = {
            entity: [_row(child, False) for child in children]
            for entity, children in row.children.items()
        }
    return result


def _plain(value: Any) -> Any:
    """A parameter's value as JSON has it: YAML can give a date or a tuple."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value.isoformat() if isinstance(value, date) else value
