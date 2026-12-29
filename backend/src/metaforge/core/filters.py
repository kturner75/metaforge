"""The filter format's names and limits, shared by queries and datasets.

``persistence/filters.py`` turns a filter into SQL and ``metaforge.datasets``
checks and runs one in memory. Both read the same shape, so the names live here,
where the light core can import them without the database adapters.
"""

from __future__ import annotations

GROUP_OPERATORS = ("and", "or")

CONDITION_OPERATORS = (
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "notIn",
    "contains",
    "startsWith",
    "isNull",
    "isNotNull",
    "between",
)

# Far deeper than a person would write; keeps a runaway filter a clear error.
MAX_FILTER_DEPTH = 50
