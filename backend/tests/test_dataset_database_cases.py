"""The shared dataset cases, run as database queries (MF-053).

The same files, records and expectations as in memory (``test_dataset_cases.py``).
The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They work in a schema of their own and drop only that.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from tests.dataset_cases import check_case, load_cases
from tests.dataset_databases import open_database


@pytest.fixture(scope="module", params=["sqlite", "postgresql"])
def database(request):
    with open_database(request.param) as adapter:
        yield adapter


@pytest.mark.parametrize("case", load_cases())
def test_case(database, case: dict[str, Any]) -> None:
    def execute(dataset, records, model, access, parameters):
        with database.holding(model, copy.deepcopy(records)) as adapter:
            page = adapter.run_dataset(
                dataset, model=model, access=access, tenant_id=None, parameters=parameters
            )
            assert page.total == len(page.rows)
            return page

    check_case(case, execute)
