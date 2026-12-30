"""Datasets in the light core (MF-052): what the shared cases can't show as data.

Loading from files and documents, the Python API (access, records passed), the
Python values a host may hold, and that a run changes nothing it is given. What
a dataset selects and returns is in the shared cases (``test_dataset_cases.py``).
"""

from __future__ import annotations

import copy
import time
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from metaforge.core import filters as filter_format
from metaforge.datasets import (
    ALL_FIELDS,
    Condition,
    DatasetAccessError,
    DatasetDefinition,
    DatasetDefinitionError,
    DatasetError,
    DatasetLoader,
    DatasetRecordError,
    Group,
    ReadAccess,
    run_dataset,
)
from metaforge.metadata.loader import MetadataLoader
from metaforge.metadata.validator import _load_schema, validate_metadata_dir
from metaforge.persistence import filters as query_filters
from tests.dataset_cases import load_cases, load_dataset

ENTITIES = [
    {
        "entity": "Client",
        "abbreviation": "CLI",
        "fields": [
            {"name": "id", "type": "id", "primaryKey": True},
            {"name": "legalName", "type": "name"},
            {"name": "pbm", "type": "text"},
        ],
    },
    {
        "entity": "BenefitPlan",
        "abbreviation": "BPL",
        "fields": [
            {"name": "id", "type": "id", "primaryKey": True},
            {"name": "clientId", "type": "relation", "relation": {"entity": "Client"}},
            {"name": "planName", "type": "name"},
            {"name": "genericRxCopay", "type": "currency"},
            {"name": "effectiveDate", "type": "date"},
            {"name": "lastReviewedAt", "type": "datetime"},
            {"name": "active", "type": "checkbox"},
            {
                "name": "networks",
                "type": "multi_picklist",
                "options": [
                    {"value": "national", "label": "National"},
                    {"value": "regional", "label": "Regional"},
                ],
            },
        ],
    },
]
EVERYTHING = ReadAccess({"BenefitPlan": ALL_FIELDS, "Client": ALL_FIELDS})

PLANS = {"dataset": {"name": "plans", "entity": "BenefitPlan", "fields": ["planName"]}}
CHEAP = {
    "filter": {
        "name": "cheap",
        "entity": "BenefitPlan",
        "conditions": [{"field": "genericRxCopay", "operator": "lt", "value": 10}],
    }
}


@pytest.fixture
def model() -> MetadataLoader:
    return MetadataLoader.from_documents(ENTITIES)


def plans(**keys: Any) -> dict[str, Any]:
    return copy.deepcopy({"dataset": {**PLANS["dataset"], **keys}})


def where(field: str, operator: str, value: Any = None) -> dict[str, Any]:
    condition = {"field": field, "operator": operator}
    if value is not None:
        condition["value"] = value
    return {"conditions": [condition]}


def load(document: dict, model: MetadataLoader | None = None, *filters: dict) -> DatasetDefinition:
    return DatasetLoader.from_documents([document], filters, model=model).list_datasets()[0]


def select(model: MetadataLoader, filter: dict[str, Any], *stored: dict[str, Any]) -> list[int]:
    """The positions of the plans a filter selects."""
    records = [{"id": str(position), **values} for position, values in enumerate(stored)]
    result = run_dataset(
        load(plans(filter=filter), model),
        {"BenefitPlan": records, "Client": []},
        model=model,
        access=EVERYTHING,
    )
    return [int(row.id) for row in result.rows]


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


class TestDocuments:
    def test_documents_are_copied(self, model) -> None:
        document, saved = plans(filter={"use": "cheap"}), copy.deepcopy(CHEAP)
        loader = DatasetLoader.from_documents([document], [saved], model=model)
        before = loader.get_dataset("plans")
        document["dataset"]["fields"].append("nope")
        saved["filter"]["conditions"].clear()
        loader.reload()
        assert loader.get_dataset("plans") == before

    def test_lookups(self) -> None:
        loader = DatasetLoader.from_documents([PLANS], [CHEAP])
        assert [d.name for d in loader.list_datasets()] == ["plans"]
        assert [f.name for f in loader.list_filters()] == ["cheap"]
        assert loader.get_filter("cheap").entity == "BenefitPlan"
        assert loader.get_dataset("other") is None
        assert loader.get_filter("other") is None

    def test_a_second_definition_with_the_same_name(self) -> None:
        with pytest.raises(DatasetDefinitionError, match="dataset 'plans' is defined twice"):
            DatasetLoader.from_documents([PLANS, PLANS])
        with pytest.raises(DatasetDefinitionError, match="filter 'cheap' is defined twice"):
            DatasetLoader.from_documents([], [CHEAP, CHEAP])

    @pytest.mark.parametrize(
        "document",
        [None, {}, [], "plans", {"datasets": PLANS["dataset"]}, {**PLANS, "view": {}}, CHEAP],
    )
    def test_a_document_that_is_not_a_dataset_is_never_skipped(self, document) -> None:
        with pytest.raises(DatasetDefinitionError, match="dataset"):
            DatasetLoader.from_documents([document])

    def test_a_dataset_without_a_name(self) -> None:
        for name in ({}, {"name": " "}, {"name": 7}):
            document = {"dataset": {"entity": "BenefitPlan", "fields": ["planName"], **name}}
            with pytest.raises(DatasetDefinitionError, match="without a name.*name"):
                DatasetLoader.from_documents([document])

    def test_a_key_that_is_not_text(self) -> None:
        # What YAML makes of a parameter called on
        with pytest.raises(DatasetDefinitionError, match="dataset 'plans'.*True"):
            load(plans(parameters={True: {}}))

    def test_a_saved_filter_error_names_the_filter(self, model) -> None:
        saved = {"filter": {**CHEAP["filter"], **where("copay", "isNull")}}
        with pytest.raises(DatasetDefinitionError, match="filter 'cheap'.*copay"):
            DatasetLoader.from_documents([], [saved], model=model)

    def test_a_saved_filter_declares_its_own_parameters(self) -> None:
        saved = {"filter": {**CHEAP["filter"], **where("planName", "eq", {"param": "name"})}}
        with pytest.raises(DatasetDefinitionError, match="filter 'cheap'.*planName.*'name'"):
            load(plans(parameters={"name": {}}, filter={"use": "cheap"}), None, saved)

    def test_errors_carry_the_dataset_and_the_field(self, model) -> None:
        with pytest.raises(DatasetDefinitionError) as raised:
            load(plans(fields=["copay"]), model)
        assert (raised.value.dataset, raised.value.field) == ("plans", "copay")

    def test_defaults_that_look_equal_are_still_different(self) -> None:
        saved = {
            "filter": {
                **CHEAP["filter"],
                "parameters": {"value": {"default": 1}},
                **where("genericRxCopay", "eq", {"param": "value"}),
            }
        }
        document = plans(parameters={"value": {"default": True}}, filter={"use": "cheap"})
        with pytest.raises(DatasetDefinitionError, match="'value' is declared differently"):
            load(document, None, saved)


class TestNesting:
    @staticmethod
    def nested(depth: int) -> dict[str, Any]:
        filter = where("planName", "eq", "Gold PPO")
        for _ in range(depth - 1):
            filter = {"conditions": [filter]}
        return filter

    def test_as_deep_as_a_query_allows(self, model) -> None:
        filter = self.nested(filter_format.MAX_FILTER_DEPTH)
        assert select(model, filter, {"planName": "Gold PPO"}, {"planName": "Other"}) == [0]

    @pytest.mark.parametrize("extra", [1, 20, 5000])
    def test_deeper_is_a_clear_error(self, extra: int) -> None:
        with pytest.raises(DatasetDefinitionError, match="nested"):
            document = plans()
            document["dataset"]["filter"] = self.nested(filter_format.MAX_FILTER_DEPTH + extra)
            load(document)

    def test_a_saved_filter_adds_to_the_depth(self) -> None:
        saved = {"filter": {**CHEAP["filter"], **self.nested(filter_format.MAX_FILTER_DEPTH)}}
        load(plans(filter={"use": "cheap"}), None, saved)
        with pytest.raises(DatasetDefinitionError, match="dataset 'plans'.*nested"):
            load(plans(filter={"conditions": [{"use": "cheap"}]}), None, saved)


class TestFiles:
    DATASET = """\
dataset:
  name: plans
  entity: BenefitPlan
  filter: { use: cheap }
  fields: [planName]
"""
    FILTER = """\
filter:
  name: cheap
  entity: BenefitPlan
  conditions: [{ field: genericRxCopay, operator: lt, value: 10 }]
"""

    @pytest.fixture
    def root(self, tmp_path: Path) -> Path:
        (tmp_path / "datasets").mkdir()
        (tmp_path / "filters").mkdir()
        (tmp_path / "datasets" / "plans.yaml").write_text(self.DATASET)
        (tmp_path / "filters" / "cheap.yaml").write_text(self.FILTER)
        return tmp_path

    def test_load_and_reload(self, root: Path, model) -> None:
        loader = DatasetLoader(root, model=model)
        loader.load_all()
        assert loader.get_dataset("plans").filter == loader.get_filter("cheap").filter

        (root / "filters" / "cheap.yaml").write_text(self.FILTER.replace("10", "20"))
        loader.reload()
        assert loader.get_dataset("plans").filter.conditions[0].value == 20

        (root / "datasets" / "plans.yaml").unlink()
        loader.reload()
        assert loader.list_datasets() == []

    def test_a_failed_reload_keeps_what_was_loaded(self, root: Path) -> None:
        loader = DatasetLoader(root)
        loader.load_all()
        (root / "filters" / "cheap.yaml").unlink()
        with pytest.raises(DatasetDefinitionError, match="cheap"):
            loader.reload()
        assert loader.get_dataset("plans") is not None

    def test_keep_valid_leaves_out_only_what_is_wrong(self, root: Path, model, caplog) -> None:
        datasets, filters = root / "datasets", root / "filters"
        (datasets / "alone.yaml").write_text(
            "dataset: { name: alone, entity: BenefitPlan, fields: [planName] }"
        )
        loader = DatasetLoader(root, model=model, keep_valid=True)
        loader.load_all()
        assert {d.name for d in loader.list_datasets()} == {"alone", "plans"}
        assert not caplog.records

        broken = {
            "unparsed": b"dataset: [",
            "bytes": b"dataset: { name: \xff }",
            "day": b"dataset: { name: day, version: 2026-02-31 }",
            "empty": b"",
            "unknown-key": b"dataset: { name: x, entity: BenefitPlan, fields: [planName], sort: a}",
        }
        for name, content in broken.items():
            (datasets / f"{name}.yaml").write_bytes(content)
        (filters / "cheap.yaml").write_text("filter: [")  # and with it the dataset that uses it
        loader.reload()
        assert [d.name for d in loader.list_datasets()] == ["alone"]
        assert loader.list_filters() == []
        for name in (*broken, "cheap", "plans"):
            assert f"{name}.yaml" in caplog.text
        assert all(record.levelname == "ERROR" for record in caplog.records)

    @pytest.mark.parametrize("value", ["[[{ label: abc }]]", "[[a]]", "[a, [{ param: p }]]"])
    def test_a_list_in_a_list_is_an_error_in_that_file(
        self, root: Path, model, caplog, value: str
    ) -> None:
        """It was a KeyError, which stopped a server from starting."""
        bad = f"conditions: [{{ field: planName, operator: in, value: {value} }}]"
        (root / "datasets" / "bad-dataset.yaml").write_text(
            f"dataset: {{ name: b, entity: BenefitPlan, fields: [planName], filter: {{ {bad} }} }}"
        )
        with pytest.raises(DatasetDefinitionError, match="bad-dataset.yaml.*'planName'.*list"):
            DatasetLoader(root).load_all()
        (root / "filters" / "bad-filter.yaml").write_text(
            f"filter: {{ name: bad, entity: BenefitPlan, {bad} }}"
        )
        loader = DatasetLoader(root, model=model, keep_valid=True)
        loader.load_all()
        assert [d.name for d in loader.list_datasets()] == ["plans"]
        assert [f.name for f in loader.list_filters()] == ["cheap"]
        assert "bad-dataset.yaml" in caplog.text and "bad-filter.yaml" in caplog.text

    def test_a_structural_error_names_its_file(self, root: Path, model, caplog) -> None:
        unused = "parameters: { spare: {} }"
        (root / "datasets" / "a.yaml").write_text(
            f"dataset: {{ name: a, entity: BenefitPlan, fields: [planName], {unused} }}"
        )
        with pytest.raises(DatasetDefinitionError, match=r"'a' \(.*a\.yaml\): .*'spare'"):
            DatasetLoader(root).load_all()
        (root / "filters" / "b.yaml").write_text(
            f"filter: {{ name: b, entity: BenefitPlan, conditions: [], {unused} }}"
        )
        with pytest.raises(DatasetDefinitionError, match=r"'b' \(.*b\.yaml\): .*'spare'"):
            DatasetLoader(root).load_all()
        loader = DatasetLoader(root, model=model, keep_valid=True)
        loader.load_all()
        assert [d.name for d in loader.list_datasets()] == ["plans"]
        assert "a.yaml" in caplog.text and "b.yaml" in caplog.text

    def test_keep_valid_keeps_neither_of_two_with_one_name(self, root: Path, caplog) -> None:
        (root / "datasets" / "second.yaml").write_text(self.DATASET)
        loader = DatasetLoader(root, keep_valid=True)
        loader.load_all()
        assert loader.list_datasets() == []
        assert "second.yaml" in caplog.text and "defined twice" in caplog.text

    def test_keep_valid_keeps_one_the_model_left_behind(self, root: Path, model, caplog) -> None:
        text = self.DATASET.replace("planName", "gone")
        (root / "datasets" / "plans.yaml").write_text(text)
        loader = DatasetLoader(root, model=model, keep_valid=True)
        loader.load_all()
        assert "gone" in caplog.text and "plans.yaml" in caplog.text
        records = {"BenefitPlan": [], "Client": []}
        with pytest.raises(DatasetDefinitionError, match="gone"):
            run_dataset(loader.get_dataset("plans"), records, model=model, access=EVERYTHING)

    def test_named_directories(self, root: Path) -> None:
        loader = DatasetLoader(datasets_dir=root / "datasets", filters_dir=root / "filters")
        loader.load_all()
        assert loader.get_dataset("plans") is not None

    def test_a_directory_that_is_not_there_is_skipped(self, tmp_path: Path) -> None:
        loader = DatasetLoader(tmp_path / "metadata")
        loader.load_all()
        assert loader.list_datasets() == []

    def test_somewhere_to_load_from_is_needed(self) -> None:
        with pytest.raises(ValueError, match="metadata_path or datasets_dir"):
            DatasetLoader()

    def test_the_same_name_in_two_files(self, root: Path) -> None:
        (root / "datasets" / "plans2.yaml").write_text(self.DATASET)
        with pytest.raises(DatasetDefinitionError, match="'plans'.*plans2.yaml.*twice"):
            DatasetLoader(root).load_all()

    @pytest.mark.parametrize("text", ["", "# nothing yet\n", "dataset:\n", "dataset: [\n"])
    def test_a_file_without_a_dataset_is_an_error(self, root: Path, text: str) -> None:
        (root / "datasets" / "empty.yaml").write_text(text)
        with pytest.raises(DatasetDefinitionError, match="empty.yaml"):
            DatasetLoader(root).load_all()

    def test_a_repeated_key_is_an_error(self, root: Path) -> None:
        # Plain YAML keeps the last one, which would drop the first filter unnoticed
        (root / "datasets" / "plans.yaml").write_text(self.DATASET + "  filter: { conditions: [] }")
        with pytest.raises(DatasetDefinitionError, match="'filter' appears twice"):
            DatasetLoader(root).load_all()

    def test_metadata_validation_covers_both_directories(self, root: Path) -> None:
        assert validate_metadata_dir(root) == []
        (root / "datasets" / "plans.yaml").write_text(self.DATASET.replace("fields", "columns"))
        (root / "filters" / "cheap.yaml").write_text(self.FILTER.replace("lt", "below"))
        issues = validate_metadata_dir(root)
        assert {issue.file.name for issue in issues} == {"plans.yaml", "cheap.yaml"}


WORKED_EXAMPLE = """\
dataset:
  name: plans-needing-pharmacy-review
  entity: BenefitPlan
  parameters:
    pbm: { required: true }
  filter:
    operator: and
    conditions:
      - { field: clientId.pbm, operator: eq, value: { param: pbm } }
      - operator: or
        conditions:
          - { field: planType, operator: eq, value: hdhp }
          - { field: genericRxCopay, operator: isNull }
  fields: [planName, planType, genericRxCopay, brandRxCoinsurance, clientId.legalName]
"""


def test_the_worked_example_as_a_file(tmp_path: Path) -> None:
    """The decision's YAML, word for word, gives the rows of its table."""
    case = next(c.values[0] for c in load_cases() if "pharmacy review" in c.id)
    model = MetadataLoader.from_documents(case["model"]["entities"])
    (tmp_path / "datasets").mkdir()
    (tmp_path / "datasets" / "review.yaml").write_text(WORKED_EXAMPLE)
    loader = DatasetLoader(tmp_path, model=model)
    loader.load_all()
    result = run_dataset(
        loader.get_dataset("plans-needing-pharmacy-review"),
        case["records"],
        model=model,
        access=EVERYTHING,
        parameters={"pbm": "A"},
    )
    assert {row.values["planName"] for row in result.rows} == {"Saver HDHP", "Value EPO"}


def test_operator_names_are_shared_with_queries() -> None:
    for name in ("GROUP_OPERATORS", "CONDITION_OPERATORS", "MAX_FILTER_DEPTH"):
        assert getattr(query_filters, name) is getattr(filter_format, name)
    schema = _load_schema("filter.schema.json")["$defs"]["condition"]["properties"]["operator"]
    assert set(schema["enum"]) == set(filter_format.CONDITION_OPERATORS)


# ---------------------------------------------------------------------------
# The model, checked again on every run
# ---------------------------------------------------------------------------


class TestModelChecks:
    @pytest.mark.parametrize(
        "case", [c for c in load_cases() if c.values[0]["expect"].get("error") == "definition"]
    )
    def test_a_definition_loaded_without_a_model_is_refused_by_the_run(self, case) -> None:
        model = MetadataLoader.from_documents(case["model"]["entities"])
        with pytest.raises(DatasetDefinitionError) as raised:
            run_dataset(
                load_dataset(case, model, checked=False),
                case["records"],
                model=model,
                access=ReadAccess(case["access"]),
                parameters=case.get("parameters"),
            )
        if "filters" not in case:  # loading names the saved filter, a run the dataset
            assert all(words in str(raised.value) for words in case["expect"]["mentions"])

    @pytest.mark.parametrize(
        "keys",
        [
            {"fields": ["planName", "genericRxCopay"]},
            {"filter": where("genericRxCopay", "gt", 5)},
        ],
    )
    def test_a_field_gone_from_the_model_stops_the_run(self, model, keys) -> None:
        dataset = load(plans(**keys), model)
        entities = copy.deepcopy(ENTITIES)
        entities[1]["fields"] = [f for f in entities[1]["fields"] if f["name"] != "genericRxCopay"]
        with pytest.raises(DatasetDefinitionError, match="'plans'.*genericRxCopay"):
            run_dataset(
                dataset,
                {"BenefitPlan": []},
                model=MetadataLoader.from_documents(entities),
                access=EVERYTHING,
            )

    @pytest.mark.parametrize("options", [[], None, [{"value": "ppo", "label": "PPO"}]])
    def test_an_option_gone_from_the_model_stops_the_run(self, options) -> None:
        case = next(c.values[0] for c in load_cases() if "pharmacy review" in c.id)
        dataset = load_dataset(case, MetadataLoader.from_documents(case["model"]["entities"]))
        entities = copy.deepcopy(case["model"]["entities"])
        plan_type = next(f for f in entities[1]["fields"] if f["name"] == "planType")
        plan_type["options"] = options
        with pytest.raises(DatasetDefinitionError, match="pharmacy-review'.*planType.*'hdhp'"):
            run_dataset(
                dataset,
                case["records"],
                model=MetadataLoader.from_documents(entities),
                access=EVERYTHING,
                parameters={"pbm": "A"},
            )

    @pytest.mark.parametrize("options", [[], None])
    def test_a_multi_picklist_option_gone_from_the_model(self, model, options) -> None:
        dataset = load(plans(filter=where("networks", "contains", "national")), model)
        entities = copy.deepcopy(ENTITIES)
        entities[1]["fields"][-1]["options"] = options
        with pytest.raises(DatasetDefinitionError, match="'plans'.*networks.*'national'"):
            run_dataset(
                dataset,
                {"BenefitPlan": [{"id": "P1", "networks": ["national"]}]},
                model=MetadataLoader.from_documents(entities),
                access=EVERYTHING,
            )

    def test_every_field_takes_in_later_ones(self, model) -> None:
        dataset = load(plans(fields="*"), model)
        entities = copy.deepcopy(ENTITIES)
        entities[1]["fields"].append({"name": "tier", "type": "text"})
        result = run_dataset(
            dataset,
            {"BenefitPlan": [{"id": "P1", "tier": "gold"}]},
            model=MetadataLoader.from_documents(entities),
            access=EVERYTHING,
        )
        assert result.rows[0].values["tier"] == "gold"

    def test_a_definition_built_in_python_is_checked_too(self, model) -> None:
        for broken in (
            {"fields": "planName"},
            {"fields": ()},
            {"filter": Group("nor", ())},
            {"filter": Group("and", (Condition("planName", "like", "x"),))},
            {"filter": Group("and", (Condition("planName", "eq"),))},
            {"filter": Group("and", (Condition("planName", "isNull", "x"),))},
        ):
            keys = {"name": "plans", "entity": "BenefitPlan", "fields": ("planName",), **broken}
            with pytest.raises(DatasetDefinitionError, match="dataset 'plans'"):
                run_dataset(
                    DatasetDefinition(**keys), {"BenefitPlan": []}, model=model, access=EVERYTHING
                )

    def test_a_dataset_that_was_not_found(self, model) -> None:
        with pytest.raises(TypeError, match="DatasetDefinition"):
            run_dataset(None, {"BenefitPlan": []}, model=model, access=EVERYTHING)


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------


class TestAccess:
    def test_leaving_it_out_is_an_error(self, model) -> None:
        with pytest.raises(TypeError, match="access"):
            run_dataset(load(PLANS), {"BenefitPlan": []}, model=model)

    @pytest.mark.parametrize("access", [None, {}, {"BenefitPlan": "*"}, "*", True])
    def test_only_a_read_access_will_do(self, model, access) -> None:
        with pytest.raises(DatasetAccessError, match="dataset 'plans'.*access"):
            run_dataset(load(PLANS), {"BenefitPlan": []}, model=model, access=access)

    @pytest.mark.parametrize("fields", ["planName", None, ["*"], ["planName", "*"]])
    def test_fields_must_be_a_list_or_all_of_them(self, fields) -> None:
        with pytest.raises(DatasetAccessError, match="BenefitPlan"):
            ReadAccess({"BenefitPlan": fields})
        with pytest.raises(DatasetAccessError):
            ReadAccess(fields)

    def test_later_changes_to_the_hosts_lists_do_not_reach_it(self) -> None:
        readable = {"BenefitPlan": ["planName"]}
        access = ReadAccess(readable)
        readable["BenefitPlan"].append("genericRxCopay")
        readable["Client"] = "*"
        assert access.can_read("BenefitPlan", "planName")
        assert not access.can_read("BenefitPlan", "genericRxCopay")
        assert not access.can_read("Client")

    def test_an_error_does_not_show_an_id_the_caller_may_not_read(self, model) -> None:
        with pytest.raises(DatasetRecordError) as raised:
            run_dataset(
                load(plans(filter=where("genericRxCopay", "gt", 5)), model),
                {"BenefitPlan": [{"id": "SECRET-1", "genericRxCopay": "ten"}]},
                model=model,
                access=ReadAccess({"BenefitPlan": ["planName", "genericRxCopay"]}),
            )
        assert "SECRET-1" not in str(raised.value)
        assert "record number 1" in str(raised.value)


# ---------------------------------------------------------------------------
# The records passed
# ---------------------------------------------------------------------------

CLIENTS = {
    "dataset": {
        "name": "clients",
        "entity": "Client",
        "fields": ["legalName"],
        "include": [{"entity": "BenefitPlan", "fields": ["planName", "networks"]}],
    }
}


class TestRecords:
    @pytest.mark.parametrize(
        ("document", "records", "missing"),
        [
            (PLANS, {}, "BenefitPlan"),
            (PLANS, {"BenefitPlan": None}, "BenefitPlan"),
            (plans(fields=["clientId.pbm"]), {"BenefitPlan": []}, "Client"),
            (plans(filter=where("clientId.pbm", "isNull")), {"BenefitPlan": []}, "Client"),
            (CLIENTS, {"Client": []}, "BenefitPlan"),
        ],
    )
    def test_records_for_every_entity_it_needs(self, model, document, records, missing) -> None:
        name = document["dataset"]["name"]
        with pytest.raises(DatasetRecordError, match=f"dataset '{name}'.*{missing}"):
            run_dataset(load(document, model), records, model=model, access=EVERYTHING)

    def test_only_for_what_the_caller_may_read(self, model) -> None:
        result = run_dataset(
            load(CLIENTS, model),
            {"Client": [{"id": "C1", "legalName": "Acme Corp"}]},
            model=model,
            access=ReadAccess({"Client": ALL_FIELDS}),
        )
        assert result.rows[0].children == {}
        assert [(item.entity, item.field) for item in result.left_out] == [("BenefitPlan", None)]

    @pytest.mark.parametrize("records", [[["id", "P1"]], [None], {"id": "P1"}, "P1"])
    def test_records_must_be_maps(self, model, records) -> None:
        with pytest.raises(DatasetRecordError, match="'plans'.*BenefitPlan"):
            run_dataset(load(PLANS), {"BenefitPlan": records}, model=model, access=EVERYTHING)

    def test_any_iterable_and_entities_it_does_not_need(self, model) -> None:
        records = {"BenefitPlan": ({"id": f"P{n}"} for n in range(3)), "Invoice": None}
        result = run_dataset(load(PLANS), records, model=model, access=EVERYTHING)
        assert [row.id for row in result.rows] == ["P0", "P1", "P2"]

    def test_two_parents_with_one_id(self, model) -> None:
        records = {
            "BenefitPlan": [{"id": "P1", "clientId": "C1"}],
            "Client": [{"id": "C1", "pbm": "A"}, {"id": "C1", "pbm": "B"}],
        }
        with pytest.raises(DatasetRecordError, match="'plans'.*Client record 'C1'"):
            run_dataset(
                load(plans(fields=["clientId.pbm"])), records, model=model, access=EVERYTHING
            )

    def test_a_link_that_can_not_be_read(self, model) -> None:
        records = {"BenefitPlan": [{"id": "P1", "clientId": {"id": "C1"}}], "Client": []}
        for document in (plans(fields=["clientId.pbm"]), CLIENTS):
            with pytest.raises(DatasetRecordError, match="clientId.*BenefitPlan record 'P1'"):
                run_dataset(load(document), records, model=model, access=EVERYTHING)

    def test_a_run_changes_nothing_it_is_given(self, model) -> None:
        records = {
            "Client": [{"id": "C1", "legalName": "Acme Corp"}],
            "BenefitPlan": [{"id": "P1", "clientId": "C1", "networks": ["national"]}],
        }
        document = copy.deepcopy(CLIENTS)
        document["dataset"]["parameters"] = {"ids": {}}
        document["dataset"]["filter"] = where("id", "in", {"param": "ids"})
        dataset, parameters = load(document, model), {"ids": ["C1"]}
        access = ReadAccess({"Client": ["id", "legalName"], "BenefitPlan": ALL_FIELDS})
        given = (records, dataset, parameters, access._entities)
        before = copy.deepcopy(given)

        result = run_dataset(dataset, records, model=model, access=access, parameters=parameters)
        assert given == before

        # Nor does changing the result afterwards
        result.rows[0].children["BenefitPlan"][0].values["networks"].append("regional")
        result.parameters["ids"].append("C2")
        assert given == before

    def test_ten_thousand_plans_and_clients(self, model) -> None:
        count = 10_000
        records = {
            "Client": [{"id": f"C{n}", "pbm": "AB"[n % 2]} for n in range(count)],
            "BenefitPlan": [{"id": f"P{n}", "clientId": f"C{n}"} for n in range(count)],
        }
        by_parent = load(plans(filter=where("clientId.pbm", "eq", "A")), model)
        started = time.perf_counter()
        up = run_dataset(by_parent, records, model=model, access=EVERYTHING)
        down = run_dataset(load(CLIENTS, model), records, model=model, access=EVERYTHING)
        elapsed = time.perf_counter() - started
        assert len(up.rows) == count / 2
        assert all(len(row.children["BenefitPlan"]) == 1 for row in down.rows)
        assert elapsed < 5  # a fraction of a second; pairing every plan with every client isn't


# ---------------------------------------------------------------------------
# Python values
# ---------------------------------------------------------------------------


class TestStoredValues:
    def test_numbers_compare_as_decimals(self, model) -> None:
        stored = [{"genericRxCopay": v} for v in (10, 10.0, "10.00", Decimal("1E+1"), 10.01, None)]
        for value in (10, 10.0, "10.00", Decimal("10")):
            assert select(model, where("genericRxCopay", "eq", value), *stored) == [0, 1, 2, 3]
        exact = [{"genericRxCopay": 0.1}, {"genericRxCopay": Decimal("0.1000000000000000001")}]
        assert select(model, where("genericRxCopay", "eq", "0.1"), *exact) == [0]

    @pytest.mark.parametrize(
        "stored",
        [True, False, "ten", "$10", "1_0", "nan", float("nan"), float("inf"), Decimal("NaN"), [1]],
    )
    @pytest.mark.parametrize("operator", ["eq", "neq"])
    def test_what_is_not_a_number(self, model, stored, operator) -> None:
        with pytest.raises(DatasetRecordError, match="'plans'.*genericRxCopay.*'0'"):
            select(model, where("genericRxCopay", operator, 1), {"genericRxCopay": stored})

    def test_what_is_empty(self, model) -> None:
        stored = [{}, *({"genericRxCopay": v} for v in (None, "", " \t", [], 0, "0"))]
        assert select(model, where("genericRxCopay", "isNull"), *stored) == [0, 1, 2, 3, 4]

    def test_dates(self, model) -> None:
        stored = [{"effectiveDate": v} for v in (date(2026, 1, 1), "2026-01-01", "2025-12-31")]
        for value in (date(2026, 1, 1), "2026-01-01"):
            assert select(model, where("effectiveDate", "eq", value), *stored) == [0, 1]

    @pytest.mark.parametrize("stored", ["2026-02-30", "20260101", datetime(2026, 1, 1), 20260101])
    def test_what_is_not_a_date(self, model, stored) -> None:
        with pytest.raises(DatasetRecordError, match="'plans'.*effectiveDate.*'0'"):
            select(model, where("effectiveDate", "isNotNull"), {"effectiveDate": stored})

    def test_a_datetime_without_a_time_zone_is_utc(self, model) -> None:
        new_york = timezone(timedelta(hours=-5))
        same = [
            datetime(2026, 1, 1, 14),
            datetime(2026, 1, 1, 14, tzinfo=UTC),
            datetime(2026, 1, 1, 9, tzinfo=new_york),
            "2026-01-01T14:00:00",
            "2026-01-01 14:00",
            "2026-01-01T09:00:00-05:00",
            "2026-01-01T14:00:00Z",
        ]
        stored = [{"lastReviewedAt": v} for v in (*same, "2026-01-01T09:00:00")]
        for value in same:
            chosen = select(model, where("lastReviewedAt", "eq", value), *stored)
            assert chosen == list(range(len(same)))

    @pytest.mark.parametrize("stored", ["2026-01-01", date(2026, 1, 1), "2026-01-01T25:00", 5])
    def test_what_is_not_a_datetime(self, model, stored) -> None:
        with pytest.raises(DatasetRecordError, match="'plans'.*lastReviewedAt.*'0'"):
            select(model, where("lastReviewedAt", "isNotNull"), {"lastReviewedAt": stored})

    def test_checkboxes(self, model) -> None:
        stored = [{"active": v} for v in (True, 1, "true", False, 0, "false", None)]
        assert select(model, where("active", "eq", True), *stored) == [0, 1, 2]
        assert select(model, where("active", "eq", False), *stored) == [3, 4, 5]

    def test_options_as_a_list_or_as_json_text(self, model) -> None:
        stored = [{"networks": v} for v in (["national"], '["national"]', ["regional"], [], "[]")]
        assert select(model, where("networks", "contains", "national"), *stored) == [0, 1]
        assert select(model, where("networks", "isNull"), *stored) == [3, 4]

    def test_ids_that_are_not_text_still_find_their_records(self, model) -> None:
        shared = uuid.uuid4()
        records = {
            "Client": [{"id": 7, "pbm": "A"}, {"id": shared, "pbm": "B"}],
            "BenefitPlan": [
                {"id": 1, "clientId": 7},
                {"id": 2, "clientId": "7"},
                {"id": 3, "clientId": str(shared)},
            ],
        }
        result = run_dataset(
            load(plans(fields=["clientId.pbm"])), records, model=model, access=EVERYTHING
        )
        assert {row.id: row.values["clientId.pbm"] for row in result.rows} == {
            1: "A",
            2: "A",
            3: "B",
        }

    @pytest.mark.parametrize("stored", [True, 1.5, date(2026, 1, 1), {"name": "x"}])
    def test_what_is_not_text(self, model, stored) -> None:
        with pytest.raises(DatasetRecordError, match="'plans'.*planName.*'0'"):
            select(model, where("planName", "neq", "x"), {"planName": stored})


TEXT_TYPES = ["id", "uuid", "string", "name", "text", "description", "email", "phone", "url"]
NUMBER_TYPES = ["number", "currency", "percent"]


class TestFieldTypes:
    """The shared cases cover each kind of type; this covers every type of a kind."""

    @staticmethod
    def select(field_type: str, operator: str, value: Any, *stored: Any) -> list[int]:
        fields = [
            {"name": "key", "type": "id", "primaryKey": True},
            {"name": "value", "type": field_type},
        ]
        model = MetadataLoader.from_documents(
            [{"entity": "BenefitPlan", "abbreviation": "BPL", "fields": fields}]
        )
        dataset = load(plans(fields=["value"], filter=where("value", operator, value)), model)
        records = [{"key": n, "value": item} for n, item in enumerate(stored)]
        result = run_dataset(dataset, {"BenefitPlan": records}, model=model, access=EVERYTHING)
        return [row.id for row in result.rows]

    @pytest.mark.parametrize("field_type", TEXT_TYPES)
    @pytest.mark.parametrize(
        ("operator", "value", "expected"),
        [
            ("eq", "ab", [0]),
            ("neq", "ab", [1, 2, 3]),
            ("in", ["ab", "xab"], [0, 2]),
            ("notIn", ["ab", "xab"], [1, 3]),
            ("contains", "ab", [0, 2]),
            ("startsWith", "a", [0]),
            ("isNull", None, [3]),
            ("isNotNull", None, [0, 1, 2]),
        ],
    )
    def test_text(self, field_type, operator, value, expected) -> None:
        assert self.select(field_type, operator, value, "ab", "AB", "xab", None) == expected

    @pytest.mark.parametrize("field_type", NUMBER_TYPES)
    @pytest.mark.parametrize(
        ("operator", "value", "expected"),
        [
            ("eq", 9, [1]),
            ("neq", 9, [0, 2, 3]),
            ("gt", 9, [2]),
            ("gte", 9, [1, 2]),
            ("lt", 9, [0]),
            ("lte", 9, [0, 1]),
            ("between", [0, 9], [0, 1]),
            ("in", [0, 10], [0, 2]),
            ("notIn", [0, 10], [1, 3]),
            ("isNull", None, [3]),
            ("isNotNull", None, [0, 1, 2]),
        ],
    )
    def test_numbers(self, field_type, operator, value, expected) -> None:
        assert self.select(field_type, operator, value, 0, 9, 10, None) == expected

    @pytest.mark.parametrize("field_type", ["checkbox", "boolean"])
    def test_checkboxes(self, field_type) -> None:
        assert self.select(field_type, "eq", False, 1, 0, None) == [1]
        assert self.select(field_type, "neq", False, 1, 0, None) == [0, 2]

    def test_a_type_that_is_not_known_can_not_be_compared(self) -> None:
        with pytest.raises(DatasetError, match="'plans'.*value.*curency"):
            self.select("curency", "eq", "1")
