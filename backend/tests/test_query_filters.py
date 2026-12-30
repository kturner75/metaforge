"""Filters, sorts and aggregates only name what the entity has (MF-050).

Four cases, each run on SQLite and PostgreSQL through the API and the MCP tools:

1. A field the entity doesn't have is refused, wherever a request can name one.
2. An unknown operator is refused, never dropped.
3. An "or" filter stays an "or" once the tenant condition is added.
4. Nested groups work.

The PostgreSQL runs need DATABASE_URL to point at a PostgreSQL database and are
skipped otherwise. They add rows under fresh tenant ids and remove only those.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from metaforge.metadata.loader import EntityModel, FieldDefinition, MetadataLoader
from metaforge.metadata.status import resolve_sort
from metaforge.persistence.config import DatabaseConfig, create_adapter
from metaforge.persistence.filters import MAX_FILTER_DEPTH, build_where

BACKEND_DIR = Path(__file__).parent.parent
VIEWS_DIR = BACKEND_DIR.parent / "metadata" / "views"

# Read at import: the fixtures change the variable while a test runs.
_PG_URL = os.environ.get("DATABASE_URL", "")

COUNT = [{"field": "*", "aggregate": "count", "label": "count"}]


def cond(field: str, operator: str, value: Any = None) -> dict:
    return {"field": field, "operator": operator, "value": value}


def group(operator: str, *conditions: dict) -> dict:
    return {"operator": operator, "conditions": list(conditions)}


def nested(depth: int, condition: dict) -> dict:
    """``condition`` inside ``depth`` groups, one inside the other."""
    filter = condition
    for _ in range(depth):
        filter = group("and", filter)
    return filter


def _set_database(kind: str, tmp_path: Path, monkeypatch) -> None:
    if kind == "sqlite":
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("METAFORGE_DB_PATH", str(tmp_path / "test.db"))
        return
    if not _PG_URL.startswith("postgresql"):
        pytest.skip("DATABASE_URL is not a postgresql:// URL")
    monkeypatch.setenv("DATABASE_URL", _PG_URL)


# ---------------------------------------------------------------------------
# One interface over the two entry points
# ---------------------------------------------------------------------------


@dataclass
class Reply:
    """What a caller got back: rows, or the reason the request was refused."""

    data: list[dict] | None
    error: str | None


class ApiCaller:
    def __init__(self, client):
        self.client = client

    def _reply(self, response) -> Reply:
        if response.status_code == 200:
            return Reply(response.json()["data"], None)
        assert response.status_code == 400, response.text
        return Reply(None, response.json()["detail"])

    def query(self, **request) -> Reply:
        return self._reply(self.client.post("/api/query/Contact", json=request))

    def aggregate(self, **request) -> Reply:
        body = {
            {"group_by": "groupBy", "date_trunc": "dateTrunc"}.get(k, k): v
            for k, v in request.items()
        }
        return self._reply(self.client.post("/api/aggregate/Contact", json=body))


class McpCaller:
    """Calls the tools through FastMCP, as a connected client does."""

    def __init__(self, mcp):
        self.mcp = mcp

    def _call(self, tool: str, request: dict) -> Reply:
        async def call():
            async with Client(self.mcp) as client:
                return await client.call_tool(tool, {"entity": "Contact", **request})

        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(call()).structured_content
        finally:
            loop.close()
        return Reply(result.get("data"), result.get("error"))

    def query(self, **request) -> Reply:
        return self._call("query_records", request)

    def aggregate(self, **request) -> Reply:
        return self._call("aggregate_records", request)


def _seed(db, loader, tenant: str, other: str) -> None:
    """Three contacts in the caller's tenant and two in another one."""
    contact = loader.get_entity("Contact")
    rows = [
        (tenant, "Ann", "Ames", "active"),
        (tenant, "Bo", "Bell", "lead"),
        (tenant, "Cy", "Cole", "inactive"),
        (other, "Ann", "Other", "active"),
        (other, "Bo", "Other", "lead"),
    ]
    for tenant_id, first, last, status in rows:
        data = {
            "id": uuid.uuid4().hex,
            "tenantId": tenant_id,
            "firstName": first,
            "lastName": last,
            "status": status,
            "createdAt": "2026-03-14T09:00:00",
        }
        db.create(contact, data, tenant_id=tenant_id)


def _unseed(db, loader, tenants: list[str]) -> None:
    db.rollback()
    contact = loader.get_entity("Contact")
    for tenant in tenants:
        mine = {"conditions": [cond("tenantId", "eq", tenant)]}
        for row in db.query(contact, filter=mine)["data"]:
            db.delete(contact, row["id"])


@pytest.fixture(scope="module", params=["sqlite", "postgresql"])
def database(request, tmp_path_factory):
    with pytest.MonkeyPatch.context() as monkeypatch:
        _set_database(request.param, tmp_path_factory.mktemp("db"), monkeypatch)
        monkeypatch.chdir(BACKEND_DIR)
        yield request.param


@pytest.fixture(scope="module", params=["api", "mcp"])
def signed_in(request, database):
    """A caller signed in to a tenant with three contacts, and its adapter.

    Shared by the module, because the tests only read.
    """
    tenant, other = f"t-{uuid.uuid4().hex}", f"t-{uuid.uuid4().hex}"
    with pytest.MonkeyPatch.context() as monkeypatch:
        connect = _api_caller if request.param == "api" else _mcp_caller
        with connect(tenant, monkeypatch) as (caller, db, loader):
            try:
                _seed(db, loader, tenant, other)
                yield caller, db
            finally:
                _unseed(db, loader, [tenant, other])


@contextmanager
def _api_caller(tenant: str, monkeypatch):
    from fastapi.testclient import TestClient

    from metaforge.api.app import app

    module = sys.modules["metaforge.api.app"]
    monkeypatch.delenv("METAFORGE_DISABLE_AUTH", raising=False)
    monkeypatch.setenv("METAFORGE_SECRET_KEY", "test-secret")
    try:
        with TestClient(app) as client:
            tokens = module.jwt_service.generate_token_pair(
                user_id="user-1", tenant_id=tenant, role="admin"
            )
            client.headers["Authorization"] = f"Bearer {tokens.access_token}"
            yield ApiCaller(client), module.db, module.metadata_loader
    finally:
        module.jwt_service = None


@contextmanager
def _mcp_caller(tenant: str, monkeypatch):
    import metaforge.mcp.server as server_module

    monkeypatch.setenv("METAFORGE_MCP_USER_ID", "user-1")
    monkeypatch.setenv("METAFORGE_MCP_TENANT_ID", tenant)
    monkeypatch.setenv("METAFORGE_MCP_ROLE", "admin")
    server_module._services = None
    services = server_module._get_services()
    try:
        yield McpCaller(server_module.mcp), services.db, services.metadata_loader
    finally:
        services.db.close()
        services.draft_db.close()
        server_module._services = None


@pytest.fixture
def caller(signed_in):
    caller, db = signed_in
    yield caller
    db.rollback()  # so one failed statement can't fail the tests after it


def last_names(reply: Reply) -> list[str]:
    assert reply.error is None, reply.error
    return sorted(row["lastName"] for row in reply.data)


def refused(reply: Reply, *mentions: str) -> None:
    assert reply.data is None
    for text in mentions:
        assert text in reply.error


# ---------------------------------------------------------------------------
# Case 1: field names
# ---------------------------------------------------------------------------


class TestCase1UnknownFields:
    # Not a field, a field in the wrong case, and names that aren't identifiers.
    NAMES = ["nickname", "firstname", "first name", 'first"Name', "", "*"]

    @pytest.mark.parametrize("name", NAMES)
    def test_query_refuses_the_name_everywhere(self, caller, name):
        refused(caller.query(filter=group("and", cond(name, "eq", "x"))), "field", f"'{name}'")
        refused(caller.query(fields=["id", name]), "field", f"'{name}'")
        refused(caller.query(sort=[{"field": name, "direction": "asc"}]), "field", f"'{name}'")

    @pytest.mark.parametrize("name", NAMES)
    def test_aggregate_refuses_the_name_everywhere(self, caller, name):
        bad_filter = group("and", cond(name, "eq", "x"))
        refused(caller.aggregate(measures=COUNT, filter=bad_filter), "field", f"'{name}'")
        refused(caller.aggregate(measures=COUNT, group_by=[name]), "field", f"'{name}'")
        refused(
            caller.aggregate(measures=[{"field": name, "aggregate": "max"}]), "field", f"'{name}'"
        )
        refused(
            caller.aggregate(measures=COUNT, group_by=["createdAt"], date_trunc={name: "month"}),
            "field",
            f"'{name}'",
        )

    def test_nested_field_is_checked_too(self, caller):
        bad = group("or", cond("status", "eq", "lead"), group("and", cond("nickname", "eq", 1)))
        refused(caller.query(filter=bad), "'nickname'")
        refused(caller.aggregate(measures=COUNT, filter=bad), "'nickname'")

    def test_condition_without_a_field(self, caller):
        bad = {"conditions": [{"operator": "eq", "value": "x"}]}
        refused(caller.query(filter=bad), "field")
        refused(caller.aggregate(measures=COUNT, filter=bad), "field")

    def test_sort_without_a_field(self, caller):
        refused(caller.query(sort=[{"direction": "asc"}]), "field")

    @pytest.mark.parametrize(
        "direction, expected",
        [("asc", ["Cole", "Ames", "Bell"]), ("desc", ["Bell", "Ames", "Cole"])],
    )
    def test_sort_by_the_callers_own_rank(self, caller, direction, expected):
        """Values in the order given; the ones left out come last."""
        reply = caller.query(
            fields=["lastName"],
            sort=[{"field": "lastName", "rank": ["Cole", "Ames"], "direction": direction}],
        )
        assert [r["lastName"] for r in reply.data] == expected

    def test_action_order_comes_from_the_metadata(self, caller):
        reply = caller.query(
            fields=["status"],
            sort=[{"field": "status", "by": "actionOrder", "rank": ["inactive", "active"]}],
        )
        assert [r["status"] for r in reply.data] == ["lead", "active", "inactive"]

    @pytest.mark.parametrize("rank", ["Cole", 3, None, [], [["Cole"]], {"Cole": 1}])
    def test_sort_rank_of_the_wrong_shape(self, caller, rank):
        refused(caller.query(sort=[{"field": "lastName", "rank": rank}]), "rank", "'lastName'")

    def test_ranked_sort_checks_the_field(self, caller):
        refused(caller.query(sort=[{"field": "nickname", "rank": ["a"]}]), "'nickname'")

    def test_system_fields_are_fields(self, caller):
        reply = caller.query(
            fields=["id", "tenantId", "createdAt", "lastName"],
            filter=group("and", cond("id", "isNotNull"), cond("tenantId", "isNotNull")),
            sort=[{"field": "id"}, {"field": "createdAt", "direction": "desc"}],
        )
        assert last_names(reply) == ["Ames", "Bell", "Cole"]

    @pytest.mark.parametrize("label", ["Total contacts", "50% off", 'the "count"', "group"])
    def test_measure_label_can_hold_spaces_and_punctuation(self, caller, label):
        """These short labels come back as given.

        That isn't true of every label: PostgreSQL cuts a name to 63 bytes.
        """
        reply = caller.aggregate(measures=[{"field": "id", "aggregate": "count", "label": label}])
        assert reply.data == [{label: 3}]

    def test_measure_without_a_label(self, caller):
        reply = caller.aggregate(measures=[{"field": "*", "aggregate": "count"}])
        assert reply.data == [{"count_*": 3}]

    def test_group_by_and_date_trunc_still_work(self, caller):
        reply = caller.aggregate(
            measures=COUNT, group_by=["createdAt"], date_trunc={"createdAt": "month"}
        )
        assert reply.data == [{"createdAt": "2026-03", "count": 3}]


@pytest.mark.parametrize("no_measures", [{}, {"measures": []}], ids=["omitted", "empty"])
class TestAggregateWithoutMeasures:
    """Asking for no measures gives no rows, but the rest is still checked."""

    @pytest.mark.parametrize(
        "bad, mention",
        [
            ({"filter": group("and", cond("nickname", "eq", "x"))}, "'nickname'"),
            ({"filter": group("and", cond("status", "equals", "lead"))}, "'equals'"),
            ({"filter": group("xor", cond("status", "eq", "lead"))}, "'xor'"),
            ({"filter": group("or", group("and", cond("nickname", "eq", "x")))}, "'nickname'"),
            ({"filter": cond("status", "eq", "lead")}, "conditions"),
            ({"group_by": ["status", "nickname"]}, "'nickname'"),
            ({"date_trunc": {"nickname": "month"}}, "'nickname'"),
            ({"group_by": ["createdAt"], "date_trunc": {"createdAt": "decade"}}, "'decade'"),
        ],
        ids=[
            "filter-field",
            "filter-operator",
            "group-operator",
            "nested-field",
            "filter-shape",
            "group-by",
            "date-trunc-field",
            "date-trunc-level",
        ],
    )
    def test_refused(self, caller, no_measures, bad, mention):
        refused(caller.aggregate(**no_measures, **bad), mention)

    @pytest.mark.parametrize(
        "good",
        [
            {},
            {
                "filter": group("or", cond("status", "eq", "lead"), cond("id", "isNotNull")),
                "group_by": ["createdAt"],
                "date_trunc": {"createdAt": "month"},
            },
        ],
        ids=["bare", "everything-valid"],
    )
    def test_a_valid_request_is_still_an_empty_result(self, caller, no_measures, good):
        reply = caller.aggregate(**no_measures, **good)
        assert (reply.data, reply.error) == ([], None)


# ---------------------------------------------------------------------------
# Case 2: operators
# ---------------------------------------------------------------------------


class TestCase2UnknownOperators:
    @pytest.mark.parametrize("operator", ["equals", "EQ", "=", "", None])
    def test_condition_operator(self, caller, operator):
        bad = group("and", cond("status", operator, "lead"))
        refused(caller.query(filter=bad), "operator", "'status'")
        refused(caller.aggregate(measures=COUNT, filter=bad), "operator", "'status'")

    def test_one_bad_condition_refuses_the_whole_filter(self, caller):
        bad = group("and", cond("status", "eq", "lead"), cond("lastName", "like", "B%"))
        refused(caller.query(filter=bad), "'like'")

    def test_condition_without_an_operator(self, caller):
        bad = {"conditions": [{"field": "status", "value": "lead"}]}
        refused(caller.query(filter=bad), "operator", "'status'")
        refused(caller.aggregate(measures=COUNT, filter=bad), "operator", "'status'")

    @pytest.mark.parametrize("operator", ["xor", "not", "", None])
    def test_group_operator(self, caller, operator):
        conditions = (cond("status", "eq", "lead"), cond("status", "eq", "active"))
        bad = group(operator, *conditions)
        refused(caller.query(filter=bad), "operator")
        refused(caller.query(filter=group("and", bad)), "operator")
        refused(caller.aggregate(measures=COUNT, filter=bad), "operator")

    @pytest.mark.parametrize(
        "bad",
        [
            {"field": "status", "operator": "eq", "value": "lead"},
            {"and": [{"field": "status", "op": "eq", "value": "lead"}]},
            {"conditions": None},
            {"conditions": {"field": "status", "operator": "eq", "value": "lead"}},
            {"conditions": ["status"]},
        ],
        ids=["bare-condition", "other-format", "null", "not-a-list", "not-a-condition"],
    )
    def test_filter_that_would_be_ignored(self, caller, bad):
        """A filter in some other shape is refused, not treated as no filter."""
        refused(caller.query(filter=bad), "conditions")
        refused(caller.aggregate(measures=COUNT, filter=bad), "conditions")

    @pytest.mark.parametrize(
        "operator, value",
        [("in", "lead"), ("in", None), ("notIn", "lead"), ("between", ["a"]), ("between", "ab")],
    )
    def test_value_of_the_wrong_shape(self, caller, operator, value):
        bad = group("and", cond("status", operator, value))
        refused(caller.query(filter=bad), f"'{operator}'", "list")

    def test_unknown_aggregate_function(self, caller):
        refused(caller.aggregate(measures=[{"field": "id", "aggregate": "median"}]), "'median'")

    @pytest.mark.parametrize(
        "operator, value, expected",
        [
            ("eq", "Bell", ["Bell"]),
            ("neq", "Bell", ["Ames", "Cole"]),
            ("gt", "Bell", ["Cole"]),
            ("gte", "Bell", ["Bell", "Cole"]),
            ("lt", "Bell", ["Ames"]),
            ("lte", "Bell", ["Ames", "Bell"]),
            ("in", ["Ames", "Cole"], ["Ames", "Cole"]),
            ("in", [], []),
            ("notIn", ["Ames", "Cole"], ["Bell"]),
            ("notIn", [], ["Ames", "Bell", "Cole"]),
            ("contains", "ell", ["Bell"]),
            ("startsWith", "Co", ["Cole"]),
            ("isNull", None, []),
            ("isNotNull", None, ["Ames", "Bell", "Cole"]),
            ("between", ["B", "D"], ["Bell", "Cole"]),
        ],
    )
    def test_every_documented_operator_works(self, caller, operator, value, expected):
        reply = caller.query(filter=group("and", cond("lastName", operator, value)))
        assert last_names(reply) == expected

    @pytest.mark.parametrize("empty", [None, {}, {"operator": "or", "conditions": []}])
    def test_no_filter_is_still_no_filter(self, caller, empty):
        assert last_names(caller.query(filter=empty)) == ["Ames", "Bell", "Cole"]


# ---------------------------------------------------------------------------
# Case 3: "or" with the tenant condition
# ---------------------------------------------------------------------------


class TestCase3OrKeepsItsMeaning:
    EITHER = group("or", cond("firstName", "eq", "Ann"), cond("status", "eq", "lead"))

    def test_query(self, caller):
        """Both of the caller's matches, and none of the other tenant's."""
        assert last_names(caller.query(filter=self.EITHER)) == ["Ames", "Bell"]

    def test_aggregate(self, caller):
        reply = caller.aggregate(measures=COUNT, group_by=["status"], filter=self.EITHER)
        assert reply.data == [{"status": "active", "count": 1}, {"status": "lead", "count": 1}]

    @pytest.mark.parametrize("operator", ["or", "OR"])
    def test_or_cannot_widen_the_tenant(self, caller, operator):
        everything = group(operator, cond("id", "isNotNull"), cond("tenantId", "isNotNull"))
        assert last_names(caller.query(filter=everything)) == ["Ames", "Bell", "Cole"]
        assert caller.aggregate(measures=COUNT, filter=everything).data == [{"count": 3}]


# ---------------------------------------------------------------------------
# Case 4: nested groups
# ---------------------------------------------------------------------------


class TestCase4NestedGroups:
    @pytest.mark.parametrize(
        "filter, expected",
        [
            (
                group(
                    "and",
                    cond("lastName", "neq", "Ames"),
                    group("or", cond("status", "eq", "lead"), cond("status", "eq", "active")),
                ),
                ["Bell"],
            ),
            (
                group(
                    "or",
                    group("and", cond("firstName", "eq", "Ann"), cond("status", "eq", "active")),
                    group("and", cond("firstName", "eq", "Cy"), cond("status", "eq", "inactive")),
                ),
                ["Ames", "Cole"],
            ),
            (
                group(
                    "or",
                    cond("firstName", "eq", "Bo"),
                    group(
                        "and",
                        cond("firstName", "neq", "Bo"),
                        group("or", cond("status", "eq", "lead"), cond("lastName", "eq", "Cole")),
                    ),
                ),
                ["Bell", "Cole"],
            ),
            # An empty group adds no condition, inside another group as at the top.
            (group("or", cond("firstName", "eq", "Bo"), group("and")), ["Bell"]),
            # A group that leaves out its operator is an "and".
            (
                {"conditions": [{"conditions": [cond("firstName", "eq", "Bo")]}]},
                ["Bell"],
            ),
        ],
        ids=["or-in-and", "ands-in-or", "three-levels", "empty-group", "default-operator"],
    )
    def test_query_and_aggregate(self, caller, filter, expected):
        assert last_names(caller.query(filter=filter)) == expected
        assert caller.aggregate(measures=COUNT, filter=filter).data == [{"count": len(expected)}]

    def test_nesting_limit_counts_only_the_callers_groups(self, caller):
        """The tenant condition around the filter takes none of the allowance."""
        lead = cond("status", "eq", "lead")
        deepest = nested(MAX_FILTER_DEPTH, lead)
        assert last_names(caller.query(filter=deepest)) == ["Bell"]
        assert caller.aggregate(measures=COUNT, filter=deepest).data == [{"count": 1}]
        too_deep = nested(MAX_FILTER_DEPTH + 1, lead)
        refused(caller.query(filter=too_deep), "nested", str(MAX_FILTER_DEPTH))
        refused(caller.aggregate(measures=COUNT, filter=too_deep), "nested", str(MAX_FILTER_DEPTH))


# ---------------------------------------------------------------------------
# The adapters check too, so every caller is covered
# ---------------------------------------------------------------------------


class TestAdapter:
    @pytest.fixture
    def adapter(self, database):
        adapter = create_adapter(DatabaseConfig.from_env())
        adapter.connect()
        yield adapter
        adapter.close()

    @pytest.fixture
    def entity(self):
        """A global entity: no tenantId, so nothing but the caller's own filter."""
        names = ["id", "name"]
        return EntityModel(
            name=f"Probe{uuid.uuid4().hex}",
            display_name="Probe",
            plural_name="Probes",
            primary_key="id",
            fields=[
                FieldDefinition(name=n, type="text", display_name=n, primary_key=n == "id")
                for n in names
            ],
            scope="global",
        )

    def test_nesting_limit_is_the_same_without_a_tenant(self, adapter, entity):
        named = cond("name", "eq", "x")
        deepest = nested(MAX_FILTER_DEPTH, named)
        assert adapter.aggregate(entity, filter=deepest) == {"data": [], "total": 0}
        with pytest.raises(ValueError, match="nested"):
            adapter.query(entity, filter=nested(MAX_FILTER_DEPTH + 1, named))

    def test_in_takes_a_set_from_python_callers(self, entity):
        chosen = group("and", cond("name", "in", {"x"}))
        assert build_where(entity, chosen, str, "?") == (" WHERE name IN (?)", ["x"])

    def test_refuses_before_running_any_sql(self, adapter, entity):
        # The table doesn't exist, so reaching the database would fail differently.
        for request in (
            {"fields": ["nickname"]},
            {"sort": [{"field": "nickname"}]},
            {"filter": group("and", cond("nickname", "eq", "x"))},
            {"filter": group("and", cond("name", "equals", "x"))},
            {"filter": group("nor", cond("name", "eq", "x"))},
            {"fields": ["tenantId"]},
        ):
            with pytest.raises(ValueError):
                adapter.query(entity, **request)
        for request in (
            {"measures": [{"field": "nickname", "aggregate": "count"}]},
            {"measures": [{"field": "*", "aggregate": "sum"}]},
            {"measures": [{"field": "id", "aggregate": "count", "label": "a\0b"}]},
            {"measures": COUNT, "group_by": ["nickname"]},
            {"measures": COUNT, "date_trunc": {"nickname": "day"}},
            {"measures": COUNT, "filter": group("and", cond("name", "equals", "x"))},
        ):
            with pytest.raises(ValueError):
                adapter.aggregate(entity, **request)


def test_sample_views_name_only_real_fields():
    """The shipped view configs all pass the checks."""
    from metaforge.persistence.sqlite import SQLiteAdapter
    from metaforge.views import ViewConfigLoader

    loader = MetadataLoader(VIEWS_DIR.parent)
    loader.load_all()
    views = ViewConfigLoader(VIEWS_DIR)
    views.load_all()
    adapter = SQLiteAdapter(":memory:")
    adapter.connect()

    checked = 0
    for config in views.list_configs():
        data = config.data_config
        entity = loader.get_entity(config.entity_name) if config.entity_name else None
        if entity is None:
            continue
        adapter.initialize_entity(entity)
        if data.get("measures"):
            adapter.aggregate(
                entity,
                group_by=data.get("groupBy"),
                measures=data["measures"],
                filter=data.get("filter"),
                date_trunc=data.get("dateTrunc"),
            )
        else:
            adapter.query(
                entity,
                fields=data.get("fields"),
                filter=data.get("filter"),
                sort=resolve_sort(entity, data.get("sort")),
            )
        checked += 1
    adapter.close()
    assert checked >= 10


class TestRecordsWithoutAValue:
    """Null matches neq and notIn, and no other comparison (MF-053)."""

    @pytest.fixture
    def no_status(self, signed_in):
        """The caller, while Bell has no status."""
        caller, db = signed_in
        loader = MetadataLoader(BACKEND_DIR.parent / "metadata")
        loader.load_all()
        contact = loader.get_entity("Contact")
        [bell] = caller.query(filter=group("and", cond("lastName", "eq", "Bell"))).data
        db.update(contact, bell["id"], {"status": None})
        yield caller
        db.rollback()
        db.update(contact, bell["id"], {"status": bell["status"]})

    @pytest.mark.parametrize(
        "operator, value, expected",
        [
            ("neq", "active", ["Bell", "Cole"]),
            ("notIn", ["active"], ["Bell", "Cole"]),
            ("notIn", ["active", "inactive"], ["Bell"]),
            ("notIn", [], ["Ames", "Bell", "Cole"]),
            # Comparing with null still matches nothing: that is what isNull is for
            ("neq", None, []),
            ("notIn", ["active", None], []),
            ("notIn", [None], []),
            ("eq", "active", ["Ames"]),
            ("eq", None, []),
            ("in", ["active", None], ["Ames"]),
            ("gt", "a", ["Ames", "Cole"]),
            ("contains", "active", ["Ames", "Cole"]),
            ("isNull", None, ["Bell"]),
            ("isNotNull", None, ["Ames", "Cole"]),
        ],
    )
    def test_query_and_aggregate(self, no_status, operator, value, expected):
        filter = group("and", cond("status", operator, value))
        assert last_names(no_status.query(filter=filter)) == expected
        counted = no_status.aggregate(measures=COUNT, filter=filter).data
        assert sum(row["count"] for row in counted) == len(expected)

    def test_inside_a_group(self, no_status):
        """The added test stays inside its own condition."""
        inner = [cond("status", "neq", "active"), cond("lastName", "eq", "Cole")]
        assert last_names(no_status.query(filter=group("and", *inner))) == ["Cole"]
