"""Load dataset and saved filter definitions (MF-052)."""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from metaforge.core.filters import MAX_FILTER_DEPTH
from metaforge.datasets.check import (
    Model,
    check_dataset,
    check_dataset_structure,
    check_filter,
    check_filter_structure,
)
from metaforge.datasets.types import (
    ALL_FIELDS,
    Condition,
    DatasetDefinition,
    DatasetDefinitionError,
    FilterDefinition,
    Group,
    Include,
    Parameter,
    ParameterRef,
)
from metaforge.datasets.values import is_empty
from metaforge.metadata.validator import _json_path, _load_registry, _load_schema

logger = logging.getLogger(__name__)

# Each group is a map and a list; the rest leaves room around the groups.
_MAX_DOCUMENT_DEPTH = 2 * MAX_FILTER_DEPTH + 10


class DatasetLoader:
    """Loads ``datasets/*.yaml`` and ``filters/*.yaml`` under one metadata path::

        loader = DatasetLoader("metadata", model=metadata_loader)
        loader.load_all()
        dataset = loader.get_dataset("plans-needing-pharmacy-review")

    ``datasets_dir`` and ``filters_dir`` name the directories instead, and
    :meth:`from_documents` loads definitions a host keeps elsewhere. With
    ``model`` (a loaded :class:`~metaforge.metadata.loader.MetadataLoader`),
    loading also checks every field, operator, option and parameter; without it,
    only what the definitions say by themselves. A run checks them either way.

    Unlike file layouts, nothing is skipped or replaced: a file that isn't a
    definition and a second definition with the same name are errors. A
    directory that does not exist is skipped.

    A server that must start whatever its files hold passes ``keep_valid=True``.
    A definition that can't be loaded is then logged with its file and left out,
    and the others stay. Of two with one name, neither is kept. One that only
    doesn't fit the model is logged too but stays, so running it says what is
    wrong instead of that it doesn't exist.
    """

    def __init__(
        self,
        metadata_path: Path | str | None = None,
        *,
        datasets_dir: Path | str | None = None,
        filters_dir: Path | str | None = None,
        model: Model | None = None,
        keep_valid: bool = False,
        _documents: tuple[list[Any], list[Any]] | None = None,
    ):
        if metadata_path is None and datasets_dir is None and _documents is None:
            raise ValueError(
                "DatasetLoader needs metadata_path or datasets_dir (or use from_documents)"
            )
        base = Path(metadata_path) if metadata_path is not None else None
        self.datasets_dir = _directory(datasets_dir, base, "datasets")
        self.filters_dir = _directory(filters_dir, base, "filters")
        self.model = model
        self.keep_valid = keep_valid
        self._documents = _documents
        self.datasets: dict[str, DatasetDefinition] = {}
        self.filters: dict[str, FilterDefinition] = {}

    @classmethod
    def from_documents(
        cls,
        datasets: Iterable[dict[str, Any]],
        filters: Iterable[dict[str, Any]] = (),
        *,
        model: Model | None = None,
    ) -> DatasetLoader:
        """Load documents in the same shape as the YAML files.

        They are copied, so later changes to them don't reach the loader, and
        :meth:`reload` reads that copy again.
        """
        try:
            documents = copy.deepcopy((list(datasets), list(filters)))
        except RecursionError as exc:
            raise DatasetDefinitionError("a dataset or filter is nested too deeply") from exc
        loader = cls(model=model, _documents=documents)
        loader.load_all()
        return loader

    def load_all(self) -> None:
        """Load every definition. If it fails, what was loaded before stays."""
        if self._documents is not None:
            dataset_docs = [("", document) for document in self._documents[0]]
            filter_docs = [("", document) for document in self._documents[1]]
        else:
            dataset_docs = _read_directory(self.datasets_dir, self._report)
            filter_docs = _read_directory(self.filters_dir, self._report)

        filters = self._load("filter", filter_docs, parse_filter, check_filter)

        def parse(document: Any, *, source: str) -> DatasetDefinition:
            return parse_dataset(document, filters, source=source)

        datasets = self._load("dataset", dataset_docs, parse, check_dataset)
        self.filters, self.datasets = filters, datasets

    def _load(
        self,
        kind: str,
        documents: list[tuple[str, Any]],
        parse: Callable[..., Any],
        check: Callable[[Any, Model], Any],
    ) -> dict[str, Any]:
        found: dict[str, Any] = {}
        twice: set[str] = set()
        for source, document in documents:
            try:
                definition = parse(document, source=source)
            except DatasetDefinitionError as exc:
                self._report(exc)
                continue
            name = definition.name
            if name in found:
                twice.add(name)
                self._report(
                    DatasetDefinitionError(
                        f"{kind} '{name}'{source} is defined twice",
                        dataset=name if kind == "dataset" else None,
                    )
                )
                continue
            if self.model is not None:
                try:
                    check(definition, self.model)
                except DatasetDefinitionError as exc:
                    self._report(exc, source)
            found[name] = definition
        return {name: definition for name, definition in found.items() if name not in twice}

    def _report(self, error: DatasetDefinitionError, source: str = "") -> None:
        """Raise what is wrong with a definition, or log it when the others are to stay."""
        if not self.keep_valid:
            raise error
        logger.error("Dataset metadata: %s%s", error, source)

    def reload(self) -> None:
        """Read the definitions again from the same place."""
        self.load_all()

    def get_dataset(self, name: str) -> DatasetDefinition | None:
        return self.datasets.get(name)

    def list_datasets(self) -> list[DatasetDefinition]:
        return list(self.datasets.values())

    def get_filter(self, name: str) -> FilterDefinition | None:
        return self.filters.get(name)

    def list_filters(self) -> list[FilterDefinition]:
        return list(self.filters.values())


# ---------------------------------------------------------------------------
# Reading files
# ---------------------------------------------------------------------------


class _UniqueKeyLoader(yaml.SafeLoader):
    """Refuses a repeated key. YAML keeps the last one, which would drop a condition."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen = set()
        for key_node, _ in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                if key_node.value in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"'{key_node.value}' appears twice", key_node.start_mark
                    )
                seen.add(key_node.value)
        return super().construct_mapping(node, deep)


def _directory(explicit: Path | str | None, base: Path | None, name: str) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    return base / name if base is not None else None


def _read_directory(
    path: Path | None, report: Callable[[DatasetDefinitionError], None]
) -> list[tuple[str, Any]]:
    """(source for messages, document) of each YAML file."""
    documents = []
    if path is not None and path.exists():
        for file in sorted(path.glob("*.yaml")):
            try:
                with open(file, encoding="utf-8") as stream:
                    document = yaml.load(stream, Loader=_UniqueKeyLoader)
            # ValueError: not UTF-8, or a date that doesn't exist
            except (yaml.YAMLError, RecursionError, ValueError, OSError) as exc:
                error = DatasetDefinitionError(f"{file} can't be read: {exc}")
                error.__cause__ = exc
                report(error)
                continue
            documents.append((f" ({file})", document))
    return documents


# ---------------------------------------------------------------------------
# Parsing (also usable standalone, e.g. in tests)
# ---------------------------------------------------------------------------


def parse_filter(document: Any, *, source: str = "") -> FilterDefinition:
    """Parse a ``filter:`` document. The model isn't needed, so it isn't checked."""
    data = _validated(document, "filter", source)
    definition = FilterDefinition(
        name=data["name"],
        entity=data["entity"],
        filter=_parse_group(data),
        parameters=tuple(_parse_parameters(data, f"filter '{data['name']}'{source}")),
        description=data.get("description", ""),
    )
    check_filter_structure(definition, source=source)
    return definition


def parse_dataset(
    document: Any, filters: Mapping[str, FilterDefinition] | None = None, *, source: str = ""
) -> DatasetDefinition:
    """Parse a ``dataset:`` document, expanding the saved filters it uses."""
    data = _validated(document, "dataset", source)
    name = data["name"]
    label = f"dataset '{name}'{source}"
    parameters = {p.name: p for p in _parse_parameters(data, label, dataset=name)}

    def use(filter_name: str, entity: str) -> Group:
        saved = (filters or {}).get(filter_name)
        if saved is None:
            raise DatasetDefinitionError(
                f"{label}: there is no saved filter '{filter_name}'", dataset=name
            )
        if saved.entity != entity:
            raise DatasetDefinitionError(
                f"{label}: filter '{filter_name}' is for {saved.entity}, not {entity}",
                dataset=name,
            )
        for parameter in saved.parameters:
            known = parameters.setdefault(parameter.name, parameter)
            # repr tells 1 from True and 10 from 10.0, which compare as equal
            if known != parameter or repr(known.default) != repr(parameter.default):
                raise DatasetDefinitionError(
                    f"{label}: parameter '{parameter.name}' is declared differently "
                    f"in filter '{filter_name}'",
                    dataset=name,
                )
        return saved.filter

    def parse_selection(selection: dict[str, Any]) -> dict[str, Any]:
        fields, group = selection["fields"], selection.get("filter")
        return {
            "entity": selection["entity"],
            "fields": fields if fields == ALL_FIELDS else tuple(fields),
            "filter": None if group is None else _parse_group(group, selection["entity"], use),
        }

    root = parse_selection(data)
    include = tuple(
        Include(**parse_selection(item), via=item.get("via")) for item in data.get("include", ())
    )
    dataset = DatasetDefinition(
        name=name,
        **root,
        include=include,
        parameters=tuple(parameters.values()),
        version=int(data.get("version", 1)),  # JSON Schema counts 1.0 as whole
        description=data.get("description", ""),
    )
    check_dataset_structure(dataset, source=source)
    return dataset


def _parse_group(data: dict[str, Any], entity: str = "", use: Any = None) -> Group:
    if "use" in data:
        return use(data["use"], entity)
    return Group(
        operator=data.get("operator", "and").lower(),
        conditions=tuple(
            _parse_group(item, entity, use)
            if "conditions" in item or "use" in item
            else Condition(item["field"], item["operator"], _parse_value(item.get("value")))
            for item in data["conditions"]
        ),
    )


def _parse_value(value: Any) -> Any:
    if isinstance(value, dict):
        return ParameterRef(value["param"])
    if isinstance(value, list):
        return tuple(_parse_value(item) for item in value)
    return value


def _parse_parameters(
    data: dict[str, Any], label: str, dataset: str | None = None
) -> Iterable[Parameter]:
    for name, declared in data.get("parameters", {}).items():
        default = declared.get("default")
        if "default" in declared and is_empty(default):
            raise DatasetDefinitionError(
                f"{label}: the default of parameter '{name}' is empty", dataset=dataset
            )
        yield Parameter(
            name=name,
            required=declared.get("required", True),
            default=tuple(default) if isinstance(default, list) else default,
            description=declared.get("description", ""),
        )


# ---------------------------------------------------------------------------
# JSON Schema
# ---------------------------------------------------------------------------


@lru_cache(maxsize=2)
def _validator(kind: str) -> Draft202012Validator:
    return Draft202012Validator(_load_schema(f"{kind}.schema.json"), registry=_load_registry())


def _validated(document: Any, kind: str, source: str) -> dict[str, Any]:
    """The checked contents of a ``dataset:`` or ``filter:`` document, as a plain copy."""
    inner = document.get(kind) if isinstance(document, Mapping) else None
    name = inner.get("name") if isinstance(inner, Mapping) else None
    known = isinstance(name, str) and bool(name.strip())
    label = (f"{kind} '{name}'" if known else f"a {kind} without a name") + source
    dataset = name if known and kind == "dataset" else None

    try:
        plain = _plain(document)
    except ValueError as exc:
        raise DatasetDefinitionError(f"{label}: {exc}", dataset=dataset) from exc
    errors = sorted(
        _validator(kind).iter_errors(plain), key=lambda error: list(map(str, error.path))
    )
    if errors:
        problems = [_describe(plain, error) for error in errors]
        raise DatasetDefinitionError(
            f"{label}: {'; '.join(text for text, _ in problems)}",
            dataset=dataset,
            field=next((field for _, field in problems if field), None),
        )
    return plain[kind]


def _plain(value: Any, depth: int = 0) -> Any:
    """A copy made of dicts and lists, refusing what the format can't hold."""
    if depth > _MAX_DOCUMENT_DEPTH:
        raise ValueError(
            f"it is nested too deeply; filter groups can be at most {MAX_FILTER_DEPTH} deep"
        )
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):  # YAML reads a bare on, yes or 1 as another type
                raise ValueError(f"the key {key!r} isn't text; put it in quotes")
        return {key: _plain(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item, depth + 1) for item in value]
    return value


def _describe(document: Any, error: Any) -> tuple[str, str | None]:
    """A schema error in words, and the field of the condition it is in."""
    field, node = None, document
    for step in error.absolute_path:
        node = node[step]
        if isinstance(node, dict) and isinstance(node.get("field"), str):
            field = node["field"]
    message = error.message
    if error.validator == "not":  # the one in the schemas is the value of isNull and isNotNull
        message = "isNull and isNotNull take no value"
    elif error.validator is None:  # the one "false" is a list as an item of a condition's list
        message = "a list can't hold another list"
    where = _json_path(error)
    about = f" (field '{field}')" if field else ""
    return (f"at {where}{about}: {message}" if where else message), field
