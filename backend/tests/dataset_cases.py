"""Loads and checks the shared dataset cases (MF-052).

The cases are data, in ``fixtures/datasets/*.yaml`` (see the README there). A
way of running a dataset passes them by giving :func:`check_case` a function
that runs one; nothing here knows how.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from metaforge.datasets import (
    DatasetAccessError,
    DatasetDefinition,
    DatasetDefinitionError,
    DatasetLoader,
    DatasetParameterError,
    DatasetRecordError,
    DatasetResult,
    DatasetRow,
    ReadAccess,
)
from metaforge.metadata.loader import MetadataLoader

CASES_DIR = Path(__file__).parent / "fixtures" / "datasets"

ERRORS = {
    "definition": DatasetDefinitionError,
    "parameter": DatasetParameterError,
    "access": DatasetAccessError,
    "record": DatasetRecordError,
}

# (dataset, records, model, access, parameters) -> result
Execute = Callable[
    [DatasetDefinition, dict[str, list[dict]], MetadataLoader, ReadAccess, dict[str, Any]],
    DatasetResult,
]


def load_cases() -> list[Any]:
    """Every case as a pytest parameter, with its file's model, records and access."""
    cases = []
    for file in sorted(CASES_DIR.glob("*.yaml")):
        shared = yaml.safe_load(file.read_text(encoding="utf-8"))
        for case in shared.pop("cases"):
            cases.append(pytest.param({**shared, **case}, id=f"{file.stem}: {case['name']}"))
    return cases


def load_dataset(
    case: dict[str, Any], model: MetadataLoader, *, checked: bool = True
) -> DatasetDefinition:
    loader = DatasetLoader.from_documents(
        [{"dataset": case["dataset"]}],
        [{"filter": saved} for saved in case.get("filters", [])],
        model=model if checked else None,
    )
    return loader.list_datasets()[0]


def check_case(case: dict[str, Any], execute: Execute) -> None:
    """Load a case's definitions, run its dataset and compare with ``expect``."""
    model = MetadataLoader.from_documents(case["model"]["entities"])
    expect = case["expect"]

    def run() -> DatasetResult:
        return execute(
            load_dataset(case, model),
            case["records"],
            model,
            ReadAccess(case["access"]),
            case.get("parameters", {}),
        )

    if "error" in expect:
        with pytest.raises(ERRORS[expect["error"]]) as raised:
            run()
        for words in expect["mentions"]:
            assert words in str(raised.value)
        return

    result = run()
    assert result.dataset == case["dataset"]["name"]
    if "ids" in expect:
        _assert_same([row.id for row in result.rows], expect["ids"])
    else:
        _assert_same([_plain(row) for row in result.rows], expect["rows"])
    left_out = [{"entity": item.entity, "field": item.field} for item in result.left_out]
    _assert_same(left_out, expect.get("leftOut", []))
    for key in ("version", "parameters"):
        if key in expect:
            assert getattr(result, key) == expect[key]


def _plain(row: DatasetRow) -> dict[str, Any]:
    """A row in the shape ``expect`` writes it."""
    plain: dict[str, Any] = {"id": row.id, "values": row.values}
    if row.children:
        plain["children"] = {name: [_plain(r) for r in rows] for name, rows in row.children.items()}
    return plain


def _assert_same(actual: list[Any], expected: list[Any]) -> None:
    assert _same(actual, expected), f"got {actual}\nexpected {expected}"


def _same(actual: Any, expected: Any) -> bool:
    """Whether two results are equal, taking no notice of the order of any list of rows."""
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _same(actual[key], expected[key]) for key in actual
        )
    if not (isinstance(actual, list) and isinstance(expected, list)):
        return actual == expected
    rest = list(expected)
    for item in actual:
        match = next((at for at, other in enumerate(rest) if _same(item, other)), None)
        if match is None:
            return False
        del rest[match]
    return not rest
