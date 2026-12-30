"""Datasets as database queries, beyond the shared cases (MF-053).

Many stored values get the same answer in memory and from each database, and a
run leaves its connection as it found it. PostgreSQL needs DATABASE_URL.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from metaforge.datasets import (
    DatasetDefinitionError,
    DatasetLoader,
    DatasetRecordError,
    ReadAccess,
    run_dataset,
)
from metaforge.metadata.loader import MetadataLoader
from tests.dataset_databases import open_database


def options(*values: str) -> list[dict[str, str]]:
    return [{"value": value, "label": value} for value in values]


TAGS = ["a", "1", "0", "é", "😀", 'q"\\/', "a.b", "tab\t", "A"]
THING = {
    "entity": "Thing",
    "fields": [
        {"name": "id", "type": "id", "primaryKey": True},
        {"name": "text", "type": "name"},
        {"name": "number", "type": "number"},
        {"name": "flag", "type": "checkbox"},
        {"name": "day", "type": "date"},
        {"name": "moment", "type": "datetime"},
        {"name": "tags", "type": "multi_picklist", "options": options(*TAGS)},
        {"name": "size", "type": "picklist", "options": options("s", "S", "l")},
        {"name": "parentId", "type": "relation", "relation": {"entity": "Thing"}},
    ],
}
EVERYTHING = ReadAccess({"Thing": [field["name"] for field in THING["fields"]]})

# Stored values, whether or not they are of the field's type
STORED: dict[str, list[Any]] = {
    "text": [
        *["a", "A", "ab", "b", "é", "e\u0301", "😀", "50%", "a_b", "a\\b", "a'b", 'a"b', "\ue000"],
        *["", " ", "\t\n", "\u00a0", "\u3000", "\x1c", "\u200b", "\ufeff", "0", " a ", None],
    ],
    "number": [
        *[0, -0.0, 1, 10, 0.1, 0.3, 0.1 + 0.2, 1e-7, 1e22, 1e300, 5e-324, -5, 2**53, None],
        *[float("inf"), float("-inf")],
    ],
    "flag": [0, 1, 2, -1, None],
    "day": [
        *["2026-03-01", " 2026-03-01\n", "2024-02-29", "2000-02-29", "0001-01-01", "9999-12-31"],
        *["2026-02-29", "1900-02-29", "0000-01-01", "2026-04-31", "2026-13-01", "2026-3-1"],
        *["20260301", "2026-03-01T00:00", "٢٠٢٦-٠٣-٠١", "soon", "", " ", None],
    ],
    "moment": [
        *["2026-03-01T10:00", "2026-03-01 10:00:00", "2026-03-01T10:00:00Z", "2026-03-01"],
        *["2026-03-01T12:00:00+02:00", "2026-03-01T05:30-0430", "2026-03-01T10:00:00.000001"],
        *["2026-03-01T10:00:00.1234567", "2026-03-01T10:00:00,5", "2026-03-01T10:00:00.5+00:00"],
        *["2026-03-01T10:00+02:00:30", "2026-03-01T24:00", "2026-03-01T23:60", "2026-02-29T10:00"],
        *["0001-01-01T00:00+01:00", "9999-12-31T23:30-01:00", "0001-01-01T00:00", "now", "", None],
        *["2026-03-01T10:00:61", " 2026-03-01T10:00 ", "2026-03-01x10:00", "2026-03-01T10"],
    ],
    "tags": [
        *["[]", " [ ] ", "", None, '["a"]', '["a", "1"]', "[1]", "[0]", "[-0]", "[-1]", "[01]"],
        *['["\\u0061"]', '["\\u00e9"]', '["\\u00E9"]', '["é"]', '["\\ud83d\\ude00"]', '["😀"]'],
        *['["q\\"\\\\/"]', '["q\\"\\\\\\/"]', '["tab\\t"]', '["tab\\u0009"]', '["tab\t"]'],
        *['["a.b"]', '["axb"]', '["b", "x,\\"a\\""]', '["A"]', '["b"]', "[true]", "[1.5]"],
        *["[null]", '{"a": 1}', '"a"', "a", '["a",]', '["a"] x', '[["a"]]', "[1e0]", '["a" "b"]'],
    ],
    "size": ["s", "S", "l", "xl", "", None],
}
COMPARED: dict[str, list[tuple[str, Any]]] = {
    "text": [
        *[(o, v) for o in ("eq", "neq", "contains", "startsWith") for v in ("a", "%", "_", "\\")],
        *[
            ("eq", v)
            for v in ("é", "e\u0301", "😀", " a ", "a'b", 'a"b', "\u200b", "a\0", "\ud800")
        ],
        *[("contains", v) for v in ("a_", "'", '"', "\0", "\ud83d")],
        *[("neq", "a\0"), ("in", ["a", "A", "x\0"]), ("notIn", ["a", "\ud800"])],
    ],
    "number": [
        *[
            (operator, value)
            for operator in ("eq", "neq", "gt", "gte", "lt", "lte")
            for value in (0, "0.1", 0.3, "0.30000000000000001", "1e400", "-1e400", 2**53 + 1)
        ],
        *[("between", ["0.1", "0.3"]), ("between", [5, 1]), ("in", [0.1, "1e22"]), ("notIn", [1])],
    ],
    "flag": [("eq", True), ("eq", False), ("neq", True), ("neq", "false")],
    "day": [
        *[(operator, "2024-02-29") for operator in ("eq", "neq", "gt", "gte", "lt", "lte")],
        *[("between", ["2000-01-01", "2024-02-29"]), ("in", ["0001-01-01"])],
        ("notIn", ["2026-03-01", "9999-12-31"]),
    ],
    "moment": [
        *[
            (operator, value)
            for operator in ("eq", "neq", "gt", "gte", "lt", "lte")
            for value in ("2026-03-01T10:00", "2026-03-01T12:00:00.000001+02:00")
        ],
        *[("between", ["2026-03-01T09:59", "2026-03-01T10:00Z"]), ("in", ["0001-01-01T00:00"])],
        ("notIn", ["2026-03-01T10:00:00.123456"]),
    ],
    "tags": [("contains", tag) for tag in TAGS],
    "size": [("eq", "s"), ("neq", "S"), ("in", ["s", "l"]), ("notIn", ["s"])],
}


@pytest.fixture(scope="module")
def model() -> MetadataLoader:
    return MetadataLoader.from_documents([THING])


@pytest.fixture(scope="module", params=["sqlite", "postgresql"])
def database(request):
    with open_database(request.param) as database:
        if request.param == "postgresql":  # what a run compares mustn't depend on it
            database.adapter.conn.execute("SET timezone TO 'Asia/Tokyo'")
            database.adapter.commit()
        yield database


def make(model, *conditions: dict[str, Any], operator: str = "and", fields: Any = ("id",), **more):
    document = {"name": "things", "entity": "Thing", "fields": list(fields), **more}
    if conditions:
        document["filter"] = {"operator": operator, "conditions": list(conditions)}
    return DatasetLoader.from_documents([{"dataset": document}], model=model).list_datasets()[0]


def query(adapter, dataset, model, **more):
    return adapter.run_dataset(dataset, model=model, access=EVERYTHING, tenant_id=None, **more)


@pytest.mark.parametrize("field", STORED)
def test_every_stored_value_gets_the_answer_it_gets_in_memory(database, model, field) -> None:
    def in_memory(dataset, rows):
        return run_dataset(dataset, {"Thing": rows}, model=model, access=EVERYTHING)

    rows = [{"id": f"{n:03}", field: value} for n, value in enumerate(STORED[field])]
    readable, unreadable = [], []
    empty = make(model, {"field": field, "operator": "isNull"})
    for row in rows:
        try:
            in_memory(empty, [row])
            readable.append(row)
        except DatasetRecordError:
            unreadable.append(row)
    assert bool(unreadable) == (field not in ("text", "size"))

    tests = [("isNull", None), ("isNotNull", None), *COMPARED[field]]
    with database.holding(model, {"Thing": readable}) as adapter:
        for operator, value in tests:
            condition = {"field": field, "operator": operator}
            if value is not None:
                condition["value"] = value
            dataset = make(model, condition, fields=["id", field])
            expected, actual = in_memory(dataset, readable), query(adapter, dataset, model)
            assert [r.id for r in actual.rows] == [r.id for r in expected.rows], condition

    for row in unreadable:
        with database.holding(model, {"Thing": [row]}) as adapter:
            for condition in (
                {"field": field, "operator": "isNull"},
                dict(
                    zip(("field", "operator", "value"), (field, *COMPARED[field][0]), strict=True)
                ),
            ):
                with pytest.raises(DatasetRecordError) as raised:
                    query(adapter, make(model, condition), model)
                with pytest.raises(DatasetRecordError) as expected:
                    in_memory(make(model, condition), [row])
                assert str(raised.value) == str(expected.value)


INVOICE = {
    "entity": "Invoice",
    "fields": [
        {"name": "id", "type": "number", "primaryKey": True},
        {"name": "name", "type": "name"},
    ],
}
LINE = {
    "entity": "Line",
    "fields": [
        {"name": "id", "type": "id", "primaryKey": True},
        {"name": "invoiceId", "type": "relation", "relation": {"entity": "Invoice"}},
    ],
}


def test_a_number_as_the_primary_key(database) -> None:
    """An id has to be text only to find children by, so only when some are read."""
    model = MetadataLoader.from_documents([INVOICE, LINE])
    rows = [{"id": 10, "name": "one"}, {"id": 9, "name": "two"}, {"id": 2.5, "name": "three"}]
    invoices = {"name": "invoices", "entity": "Invoice", "fields": ["name"]}
    include = [{"entity": "Line", "fields": ["id"]}]
    loader = DatasetLoader.from_documents(
        [{"dataset": invoices}, {"dataset": {**invoices, "name": "lines", "include": include}}],
        model=model,
    )
    alone, with_lines = loader.get_dataset("invoices"), loader.get_dataset("lines")
    no_lines = ReadAccess({"Invoice": ["id", "name"]})
    everything = ReadAccess({"Invoice": ["id", "name"], "Line": ["id", "invoiceId"]})
    with database.holding(model, {"Invoice": rows}) as adapter:
        # What a run in memory gets is what the database holds: a number comes back as a float
        records = {"Invoice": adapter.query(model.get_entity("Invoice"))["data"], "Line": []}
        for dataset, access in ((alone, everything), (alone, no_lines), (with_lines, no_lines)):
            page = adapter.run_dataset(dataset, model=model, access=access, tenant_id=None)
            assert [(r.id, r.values["name"]) for r in page.rows] == [
                (2.5, "three"),
                (9, "two"),
                (10, "one"),
            ]
            in_memory = run_dataset(dataset, records, model=model, access=access)
            assert {r.id: r.values for r in in_memory.rows} == {r.id: r.values for r in page.rows}
            assert in_memory.left_out == page.left_out

        with pytest.raises(DatasetRecordError, match="'id' needs text"):
            run_dataset(with_lines, records, model=model, access=everything)
        with pytest.raises(DatasetRecordError, match="'id' needs text, but Invoice record '2.5'"):
            adapter.run_dataset(with_lines, model=model, access=everything, tenant_id=None)


def test_pages_come_in_one_order(database, model) -> None:
    ids = ["b", "B", "a", "_", "é", "10", "9", "Z", "z", "~"]
    with database.holding(model, {"Thing": [{"id": id} for id in ids]}) as adapter:
        dataset, seen = make(model), []
        for offset in range(0, len(ids), 3):
            seen += [r.id for r in query(adapter, dataset, model, limit=3, offset=offset).rows]
    assert seen == sorted(ids)


def test_all_children_of_a_large_page(database, model) -> None:
    """More parents than one query asks for, and children in primary key order."""
    parents = [{"id": f"p{n:04}", "flag": 1} for n in range(1203)]
    children = [
        {"id": f"c{n:04}{part}", "parentId": f"p{n:04}"} for n in range(1203) for part in "ba"
    ]
    include = [{"entity": "Thing", "via": "parentId", "fields": ["id"]}]
    dataset = make(model, {"field": "flag", "operator": "eq", "value": True}, include=include)
    with database.holding(model, {"Thing": parents + children}) as adapter:
        page = query(adapter, dataset, model)
    assert page.total == 1203
    for row in page.rows:
        number = row.id[1:]
        assert [c.id for c in row.children["Thing"]] == [f"c{number}a", f"c{number}b"]


def test_a_failed_run_keeps_pending_work(database, model) -> None:
    things = model.get_entity("Thing")
    dataset = make(model, {"field": "day", "operator": "eq", "value": "2026-03-01"})
    with database.holding(model, {"Thing": [{"id": "1", "day": "soon"}]}) as adapter:
        adapter.create_no_commit(things, {"id": "2", "day": "2026-03-01"})
        with pytest.raises(DatasetRecordError):
            query(adapter, dataset, model)
        assert adapter.get(things, "2") is not None
        adapter.rollback()
        assert adapter.get(things, "2") is None  # a run didn't commit it either


def test_a_column_the_table_lacks(database, model) -> None:
    newer = {**THING, "fields": [*THING["fields"], {"name": "colour", "type": "name"}]}
    model_now = MetadataLoader.from_documents([newer])
    access = ReadAccess({"Thing": ["id", "colour"]})
    dataset = make(model_now, {"field": "colour", "operator": "neq", "value": "red"})
    with database.holding(model, {"Thing": [{"id": "1"}]}) as adapter:
        adapter.create_no_commit(model.get_entity("Thing"), {"id": "2"})
        with pytest.raises(DatasetDefinitionError, match="migration"):
            adapter.run_dataset(dataset, model=model_now, access=access, tenant_id=None)
        assert adapter.get(model.get_entity("Thing"), "2") is not None


def test_names_are_quoted(database) -> None:
    odd = ["100%", "%s", 'say "hi"', "select", "back`tick", "semi;colon", "id' OR 1=1"]
    name = "Order"
    entity = {
        "entity": name,
        "fields": [
            {"name": "id", "type": "id", "primaryKey": True},
            *[{"name": field, "type": "name"} for field in odd],
        ],
    }
    model = MetadataLoader.from_documents([entity])
    adapter = database.adapter
    quote = {"SQLiteAdapter": "`"}.get(type(adapter).__name__, '"')
    columns = ", ".join(
        f"{quote}{field.replace(quote, quote * 2)}{quote} TEXT" for field in ["id", *odd]
    )
    table = f"{quote}{adapter._table_name(name).strip(quote)}{quote}"  # a word SQL has too
    access = ReadAccess({name: ["id", *odd]})
    try:
        adapter.conn.execute(f"CREATE TABLE {table} ({columns})")
        mark = "?" if quote == "`" else "%s"
        marks = ", ".join([mark] * (len(odd) + 1))
        adapter.conn.execute(f"INSERT INTO {table} VALUES ({marks})", ["1", *odd])
        for field in odd:
            condition = {"field": field, "operator": "eq", "value": field}
            document = {
                "name": "odd",
                "entity": name,
                "fields": "*",
                "filter": {"conditions": [condition]},
            }
            loader = DatasetLoader.from_documents([{"dataset": document}], model=model)
            page = adapter.run_dataset(
                loader.get_dataset("odd"), model=model, access=access, tenant_id=None, limit=5
            )
            assert page.rows[0].values == {"id": "1", **{field: field for field in odd}}
    finally:
        adapter.conn.execute(f"DROP TABLE IF EXISTS {table}")
        adapter.commit()


def test_ten_thousand_records(database, model) -> None:
    rows = [
        {
            "id": f"{n:05}",
            "text": f"thing {n}",
            "number": n / 10,
            "day": f"2026-{n % 12 + 1:02}-{n % 28 + 1:02}",
            "parentId": f"{n // 10:05}",
        }
        for n in range(10_000)
    ]
    dataset = make(
        model,
        {"field": "day", "operator": "gte", "value": "2026-06-01"},
        {"field": "number", "operator": "lt", "value": 900},
        {"field": "parentId.text", "operator": "contains", "value": "7"},
        fields=["text", "parentId.text"],
    )
    with database.holding(model, {"Thing": rows}) as adapter:
        started = time.perf_counter()
        page = query(adapter, dataset, model, limit=25)
        took = time.perf_counter() - started
    in_memory = run_dataset(dataset, {"Thing": rows}, model=model, access=EVERYTHING)
    assert page.total == len(in_memory.rows) > 1000
    assert [r.values for r in page.rows] == [r.values for r in in_memory.rows[:25]]
    print(f"10,000 records: {took:.3f} s")
    assert took < 2
