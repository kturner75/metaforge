"""The shared dataset cases, run in memory (MF-052)."""

from __future__ import annotations

from typing import Any

import pytest

from metaforge.datasets import run_dataset
from tests.dataset_cases import check_case, load_cases


def _in_memory(dataset, records, model, access, parameters):
    return run_dataset(dataset, records, model=model, access=access, parameters=parameters)


@pytest.mark.parametrize("case", load_cases())
def test_case(case: dict[str, Any]) -> None:
    check_case(case, _in_memory)
