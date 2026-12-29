"""MetaForge datasets (MF-052).

A *dataset* is metadata naming an entity, which of its records to select and
which fields to return. A *saved filter* is a selection that datasets can share.
The light core loads, checks and runs both over records in memory:

    from metaforge.datasets import ALL_FIELDS, DatasetLoader, ReadAccess, run_dataset

    loader = DatasetLoader("metadata", model=metadata_loader)
    loader.load_all()

    result = run_dataset(
        loader.get_dataset("plans-needing-pharmacy-review"),
        {"BenefitPlan": plans, "Client": clients},  # only records the caller may read
        model=metadata_loader,
        access=ReadAccess({"BenefitPlan": ALL_FIELDS, "Client": ["legalName", "pbm"]}),
        parameters={"pbm": "A"},
    )
    result.rows      # each with id, values and children
    result.left_out  # what the caller may not read

    DatasetLoader.from_documents(dataset_dicts, filter_dicts)  # kept as data

A dataset that doesn't fit the model, a missing parameter and a value that can't
be read are errors, never a wider or shorter result.
"""

from metaforge.datasets.check import check_dataset, check_filter
from metaforge.datasets.loader import DatasetLoader, parse_dataset, parse_filter
from metaforge.datasets.run import run_dataset
from metaforge.datasets.types import (
    ALL_FIELDS,
    Condition,
    DatasetAccessError,
    DatasetDefinition,
    DatasetDefinitionError,
    DatasetError,
    DatasetParameterError,
    DatasetRecordError,
    DatasetResult,
    DatasetRow,
    FilterDefinition,
    Group,
    Include,
    LeftOut,
    Parameter,
    ParameterRef,
    ReadAccess,
)

__all__ = [
    # Loader
    "DatasetLoader",
    "parse_dataset",
    "parse_filter",
    # Engine
    "check_dataset",
    "check_filter",
    "run_dataset",
    # The caller's access
    "ALL_FIELDS",
    "ReadAccess",
    # Definitions
    "Condition",
    "DatasetDefinition",
    "FilterDefinition",
    "Group",
    "Include",
    "Parameter",
    "ParameterRef",
    # Results
    "DatasetResult",
    "DatasetRow",
    "LeftOut",
    # Errors
    "DatasetAccessError",
    "DatasetDefinitionError",
    "DatasetError",
    "DatasetParameterError",
    "DatasetRecordError",
]
