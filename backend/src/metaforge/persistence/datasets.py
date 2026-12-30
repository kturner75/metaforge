"""Run a dataset as database queries (MF-ADR-0022, MF-053).

The definition, the caller's access and the parameters are settled by
``metaforge.datasets.plan``, the same code a run in memory uses. This module
turns what is left into SQL, once for both databases; ``SQLiteDialect`` and
``PostgreSQLDialect`` say how each one tests a condition, and both must give the
answer ``metaforge.datasets.values`` gives. The shared cases check that.

How the SQL keeps the rules:

- Every record is read through :meth:`_Query.records_of`, which holds the
  caller's tenant rule. A parent from another tenant is therefore not joined and
  reads as empty, exactly like one that isn't there, and a child isn't returned.
- A path has its own left join per relation field, so two relations to the same
  entity, or one to the entity itself, stay apart.
- Each condition gives two answers: whether it matches, and whether the stored
  value can't be read as its field's type. One value that can't be read stops
  the run, whatever the other conditions say.
- Names come from the model and are quoted. Everything else is bound.
"""

from __future__ import annotations

import copy
import itertools
import math
import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol

from metaforge.core.types import get_storage_type
from metaforge.datasets.check import BoundCondition, BoundField, BoundGroup, Model
from metaforge.datasets.plan import PlannedSelection, RunPlan, plan_run
from metaforge.datasets.types import (
    DatasetDefinition,
    DatasetDefinitionError,
    DatasetParameterError,
    DatasetRecordError,
    DatasetResult,
    DatasetRow,
    ReadAccess,
)
from metaforge.datasets.values import (
    is_empty,
    matches,
    read_key,
    read_stored,
    value_kind,
)
from metaforge.metadata.loader import EntityModel, FieldDefinition
from metaforge.persistence.cascade import chunks
from metaforge.persistence.filters import build_where, quote_identifier, with_tenant_filter

_MAX_INTEGER = 2**63 - 1  # the largest either database takes as LIMIT or OFFSET


@dataclass
class DatasetPage(DatasetResult):
    """A run's result with its place among all the records the dataset selects."""

    total: int = 0
    limit: int | None = None
    offset: int = 0

    @property
    def has_more(self) -> bool:
        return self.limit is not None and self.offset + len(self.rows) < self.total


# ---------------------------------------------------------------------------
# Pieces of SQL
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sql:
    """SQL text with a placeholder for each of its bound values, in order."""

    text: str
    values: tuple[Any, ...] = ()


def compose(template: str, *parts: Sql) -> Sql:
    """``template`` with each ``{}`` replaced by a part. The template is never input."""
    texts = template.split("{}")
    assert len(texts) == len(parts) + 1, template
    text = texts[0] + "".join(part.text + after for part, after in zip(parts, texts[1:]))
    return Sql(text, tuple(value for part in parts for value in part.values))


def join(separator: str, parts: Iterable[Sql]) -> Sql:
    parts = list(parts)
    return Sql(
        separator.join(part.text for part in parts),
        tuple(value for part in parts for value in part.values),
    )


@dataclass(frozen=True)
class ConditionSql:
    """A condition's two answers. ``unreadable`` is None if every value can be read."""

    matches: Sql
    unreadable: Sql | None


class Dialect(Protocol):
    """What differs between the databases."""

    placeholder: str
    # Ends a subquery that the planner must finish before anything outside it
    # looks at a value, so a value in another tenant's record is never read.
    fence: str

    def name(self, identifier: str) -> str: ...

    def table(self, entity_name: str) -> str: ...

    def condition(
        self, field: FieldDefinition, column: Sql, operator: str, operand: Any
    ) -> ConditionSql: ...

    def order(self, field: FieldDefinition, column: Sql) -> Sql: ...

    def page(self, limit: int | None, offset: int) -> Sql: ...

    def execute(self, query: Sql) -> list[Mapping[str, Any]]: ...

    def transaction(self) -> AbstractContextManager[Any]: ...

    def close(self) -> None: ...


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


def run_dataset_query(
    dialect: Dialect,
    dataset: DatasetDefinition,
    *,
    model: Model,
    access: ReadAccess,
    tenant_id: str | None,
    parameters: Mapping[str, Any] | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> DatasetPage:
    """The database's counterpart of ``metaforge.datasets.run_dataset()``.

    Args:
        tenant_id: The caller's tenant; it limits the dataset's entity, every
            parent and every child as it does any other query. None is no tenant.
        limit: At most this many of the dataset's records, in primary key order,
            each with all of its selected children. None is all of them.

    Raises the same errors as a run in memory. A limit or offset that isn't
    usable is a DatasetParameterError.
    """
    plan = plan_run(dataset, model=model, access=access, parameters=parameters)
    _check_page(dataset, limit, offset)
    try:
        with dialect.transaction():
            return _run(dialect, plan, tenant_id, limit, offset)
    finally:
        dialect.close()


def _check_page(dataset: DatasetDefinition, limit: Any, offset: Any) -> None:
    def whole(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    problem = None
    if limit is not None and not (whole(limit) and limit > 0):
        problem = "'limit' must be a whole number above 0, or null for every record"
    elif not (whole(offset) and offset >= 0):
        problem = "'offset' must be a whole number, 0 or more"
    if problem:
        raise DatasetParameterError(f"dataset '{dataset.name}': {problem}", dataset=dataset.name)


def _run(
    dialect: Dialect, plan: RunPlan, tenant_id: str | None, limit: int | None, offset: int
) -> DatasetPage:
    root = _Query(dialect, plan, plan.root, tenant_id)
    total = root.count()
    page = dialect.page(limit, offset)
    records = root.select(root.matches, page)
    rows = [root.row(record) for record in records]
    keys = [root.read_key(record["key"]) for record in records] if plan.includes else []
    for include in plan.includes:
        children = _Query(dialect, plan, include, tenant_id).by_parent(
            [key for key in keys if key is not None]
        )
        for key, row in zip(keys, rows, strict=True):
            row.children[include.entity.name] = children.get(key, []) if key is not None else []
    return DatasetPage(
        dataset=plan.dataset.name,
        version=plan.dataset.version,
        parameters=copy.deepcopy(plan.parameters),
        rows=rows,
        left_out=plan.left_out,
        total=total,
        limit=limit,
        offset=offset,
    )


class _Query:
    """The queries for one selection: the dataset's own entity, or an included child type."""

    def __init__(
        self, dialect: Dialect, plan: RunPlan, selection: PlannedSelection, tenant_id: str | None
    ):
        self.dialect = dialect
        self.plan = plan
        self.selection = selection
        self.tenant_id = tenant_id
        self.conditions = selection.conditions()
        self.fields = selection.fields

        # One left join per relation field used, whatever entity it points at
        self.aliases: dict[str, str] = {}
        joins = []
        for item in (*self.fields, *(c.field for c in self.conditions)):
            if item.link and item.link.name not in self.aliases:
                alias = self.aliases[item.link.name] = f"t{len(self.aliases) + 1}"
                joins.append(self.join_parent(item, alias))
        entity = selection.entity
        self.key = self.column("t0", entity.primary_key)
        self.key_field = _field(entity, entity.primary_key)
        self.source = join("", [compose("{} AS t0", self.records_of(entity)), *joins])

        self.tests = {
            id(c): dialect.condition(
                c.field.field, self.value(c.field), c.operator, selection.operands[id(c)]
            )
            for c in self.conditions
        }
        self.matches = self.group(selection.filter)
        unreadable = [t.unreadable for t in self.tests.values() if t.unreadable is not None]
        self.unreadable = compose("({})", join(" OR ", unreadable)) if unreadable else None

    # -- building -----------------------------------------------------------

    def records_of(self, entity: EntityModel) -> Sql:
        """An entity's records, less those the caller's tenant rule keeps apart."""
        own = with_tenant_filter(entity, self.tenant_id, None)
        where, values = build_where(entity, own, self.dialect.name, self.dialect.placeholder)
        fence = self.dialect.fence if where else ""
        return Sql(
            f"(SELECT * FROM {self.dialect.table(entity.name)}{where}{fence})", tuple(values)
        )

    def join_parent(self, item: BoundField, alias: str) -> Sql:
        link = self.column("t0", item.link.name)
        # A blank link leads nowhere, even to a record with a blank id
        filled = self.dialect.condition(item.link, link, "isNotNull", None).matches
        key = self.column(alias, item.parent.primary_key)
        return compose(
            f" LEFT JOIN {{}} AS {alias} ON {{}} = {{}} AND {{}}",
            self.records_of(item.parent),
            key,
            link,
            filled,
        )

    def column(self, alias: str, name: str) -> Sql:
        return Sql(f"{alias}.{self.dialect.name(name)}")

    def value(self, item: BoundField) -> Sql:
        """Where a field's value is: on the record itself, or on the parent of its path."""
        return self.column(self.aliases[item.link.name] if item.link else "t0", item.field.name)

    def group(self, group: BoundGroup | None) -> Sql | None:
        """A group's test; None when it holds no condition, which its own group skips."""
        parts = []
        for item in group.conditions if group else ():
            if isinstance(item, BoundGroup):
                inner = self.group(item)
                if inner is not None:
                    parts.append(inner)
            else:
                parts.append(self.tests[id(item)].matches)
        if not parts:
            return None
        return compose("({})", join(" OR " if group.operator == "or" else " AND ", parts))

    # -- reading ------------------------------------------------------------

    def count(self) -> int:
        """How many records the selection matches, once every value read makes sense."""
        total, unreadable = self.matches, self.unreadable
        columns = [
            compose("COUNT(CASE WHEN {} THEN 1 END) AS total", total)
            if total is not None
            else Sql("COUNT(*) AS total")
        ]
        if unreadable is not None:
            columns.append(compose("COUNT(CASE WHEN {} THEN 1 END) AS unreadable", unreadable))
        row = self.dialect.execute(compose("SELECT {} FROM {}", join(", ", columns), self.source))[
            0
        ]
        if unreadable is not None and row["unreadable"]:
            raise self.unreadable_error(unreadable)
        return row["total"]

    def select(
        self, where: Sql | None, page: Sql | None = None, *extra: Sql
    ) -> list[Mapping[str, Any]]:
        """Records in primary key order, with ``key`` and ``field0``, ``field1``..."""
        columns = [compose("{} AS key", self.key)]
        for number, item in enumerate(self.fields):
            columns.append(compose(f"{{}} AS field{number}", self.value(item)))
        query = compose(
            "SELECT {} FROM {}{} ORDER BY {}{}",
            join(", ", [*columns, *extra]),
            self.source,
            compose(" WHERE {}", where) if where is not None else Sql(""),
            self.dialect.order(self.key_field, self.key),
            page or Sql(""),
        )
        return self.dialect.execute(query)

    def row(self, record: Mapping[str, Any]) -> DatasetRow:
        entity = self.selection.entity
        readable = self.plan.access.can_read(entity.name, entity.primary_key)
        return DatasetRow(
            id=record["key"] if readable else None,
            values={item.path: record[f"field{n}"] for n, item in enumerate(self.fields)},
        )

    def read_key(self, value: Any) -> str | None:
        """A record's id as its children's links hold it; the error is that of a run in memory."""
        try:
            return read_key(value)
        except ValueError as exc:
            field = self.selection.entity.primary_key
            raise self.wrong_value(self.selection.entity, value, field, str(exc)) from exc

    def by_parent(self, keys: list[str]) -> dict[str, list[DatasetRow]]:
        """An include's selected children of these parents, by the parent's id."""
        link = self.column("t0", self.selection.link.name)
        found: dict[str, list[DatasetRow]] = {}
        for some in chunks(keys):
            marks = ", ".join(self.dialect.placeholder for _ in some)
            wanted = compose("{} IN ({})", link, Sql(marks, tuple(some)))
            chosen, extra = self.matches, [compose("{} AS parent", link)]
            if self.unreadable is not None:  # one query, so a value can't change between two
                chosen = compose("({} OR {})", self.unreadable, self.matches)
                extra.append(
                    compose("CASE WHEN {} THEN 1 ELSE 0 END AS unreadable", self.unreadable)
                )
            where = compose("{} AND {}", wanted, chosen) if chosen is not None else wanted
            records = self.select(where, None, *extra)
            if self.unreadable is not None and any(record["unreadable"] for record in records):
                raise self.unreadable_error(compose("{} AND {}", wanted, self.unreadable))
            for record in records:
                found.setdefault(record["parent"], []).append(self.row(record))
        return found

    # -- a value that can't be read -----------------------------------------

    def unreadable_error(self, where: Sql) -> DatasetRecordError:
        """Say which value of which record it is, as a run in memory does."""
        columns, checked = [], []
        for condition in self.conditions:
            unreadable = self.tests[id(condition)].unreadable
            if unreadable is None:
                continue
            number, item = len(checked), condition.field
            holder = self.aliases[item.link.name] if item.link else "t0"
            holder_key = self.column(holder, (item.parent or item.entity).primary_key)
            columns += [
                compose(f"CASE WHEN {{}} THEN 1 ELSE 0 END AS unreadable{number}", unreadable),
                compose(f"{{}} AS value{number}", self.value(item)),
                compose(f"{{}} AS holder{number}", holder_key),
            ]
            checked.append(condition)
        found = self.dialect.execute(
            compose(
                "SELECT {} FROM {} WHERE {} ORDER BY {}{}",
                join(", ", columns),
                self.source,
                where,
                self.dialect.order(self.key_field, self.key),
                self.dialect.page(1, 0),
            )
        )
        for number, condition in enumerate(checked if found else ()):
            if found[0][f"unreadable{number}"]:
                return self.describe(
                    condition, found[0][f"value{number}"], found[0][f"holder{number}"]
                )
        name = self.plan.dataset.name
        return DatasetRecordError(
            f"dataset '{name}': a stored value the filter reads isn't of its field's type",
            dataset=name,
        )

    def describe(self, condition: BoundCondition, value: Any, key: Any) -> DatasetRecordError:
        item = condition.field
        entity = item.parent or item.entity
        problem = f"needs a {item.field.type}"
        try:
            read_stored(item.field, value)
        except ValueError as exc:
            problem = str(exc)
        return self.wrong_value(entity, key, item.path, problem)

    def wrong_value(
        self, entity: EntityModel, key: Any, field: str, problem: str
    ) -> DatasetRecordError:
        name = self.plan.dataset.name
        where = f"a {entity.name} record"
        if self.plan.access.can_read(entity.name, entity.primary_key) and not is_empty(key):
            where = f"{entity.name} record '{key}'"
        return DatasetRecordError(
            f"dataset '{name}': field '{field}' {problem}, but {where} holds something else",
            dataset=name,
            field=field,
        )


def _field(entity: EntityModel, name: str) -> FieldDefinition:
    return next(f for f in entity.fields if f.name == name)


def _out_of_step() -> DatasetDefinitionError:
    return DatasetDefinitionError(
        "the database's tables don't match the model; a migration may be missing"
    )


# ---------------------------------------------------------------------------
# SQLite: ask metaforge.datasets.values itself
# ---------------------------------------------------------------------------

_NO, _YES, _UNREADABLE = 0, 1, 2


class SQLiteConditions:
    """The SQL function that answers a condition with the code a run in memory uses.

    SQLite calls ``metaforge_condition(number, value)`` for each record. The
    number stands for a condition of a run in progress.
    """

    def __init__(self) -> None:
        self._numbers = itertools.count()
        self._open: dict[int, tuple[FieldDefinition, str, Any]] = {}

    def register(self, conn: sqlite3.Connection) -> None:
        conn.create_function("metaforge_condition", 2, self._answer, deterministic=True)

    def open(self, field: FieldDefinition, operator: str, operand: Any) -> int:
        number = next(self._numbers)
        self._open[number] = (field, operator, operand)
        return number

    def close(self, number: int) -> None:
        self._open.pop(number, None)

    def _answer(self, number: int, value: Any) -> int:
        field, operator, operand = self._open[number]
        try:
            stored = read_stored(field, value)
        except ValueError:
            return _UNREADABLE
        return _YES if matches(operator, stored, operand) else _NO


class SQLiteDialect:
    placeholder = "?"
    fence = ""  # the function above never fails, so the order of the tests doesn't matter

    def __init__(self, adapter: Any, conditions: SQLiteConditions):
        self.adapter = adapter
        self.conditions = conditions
        self.numbers: list[int] = []

    def name(self, identifier: str) -> str:
        # Not double quotes: SQLite reads a double-quoted name it doesn't know as
        # text, so a column the table lacks would be compared as its own name.
        return "`" + identifier.replace("`", "``") + "`"

    def table(self, entity_name: str) -> str:
        return self.name(self.adapter._table_name(entity_name))

    def condition(
        self, field: FieldDefinition, column: Sql, operator: str, operand: Any
    ) -> ConditionSql:
        number = self.conditions.open(field, operator, operand)
        self.numbers.append(number)
        answer = compose("metaforge_condition({}, {})", Sql("?", (number,)), column)
        return ConditionSql(
            compose(f"{{}} = {_YES}", answer), compose(f"{{}} = {_UNREADABLE}", answer)
        )

    def order(self, field: FieldDefinition, column: Sql) -> Sql:
        return column

    def page(self, limit: int | None, offset: int) -> Sql:
        rows = -1 if limit is None else min(limit, _MAX_INTEGER)
        return Sql(" LIMIT ? OFFSET ?", (rows, min(offset, _MAX_INTEGER)))

    def execute(self, query: Sql) -> list[Mapping[str, Any]]:
        try:
            return [dict(row) for row in self.adapter.conn.execute(query.text, query.values)]
        except sqlite3.OperationalError as exc:
            if str(exc).startswith("no such"):  # table or column
                raise _out_of_step() from exc
            raise

    def transaction(self) -> AbstractContextManager[Any]:
        return nullcontext()  # reading starts none, and a failure leaves it as it was

    def close(self) -> None:
        for number in self.numbers:
            self.conditions.close(number)


# ---------------------------------------------------------------------------
# PostgreSQL: the same rules, written as SQL that can't fail on any value
# ---------------------------------------------------------------------------

# What str.strip() removes, for "blank" and for reading dates.
_WHITESPACE = "".join(chr(code) for code in range(0x3001) if chr(code).isspace())

_LEAP_YEAR = "(?:[0-9]{2}(?:0[48]|[2468][048]|[13579][26])|(?:[02468][048]|[13579][26])00)"
# A day that exists, from year 1 as in Python, so the cast below can't fail.
_REAL_DATE = (
    "(?!0000)(?:"
    "[0-9]{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12][0-9]|3[01])"
    "|(?:0[469]|11)-(?:0[1-9]|[12][0-9]|30)"
    "|02-(?:0[1-9]|1[0-9]|2[0-8]))"
    f"|{_LEAP_YEAR}-02-29)"
)
# 1 date, 2 hour, 3 minute, 4 second, 5 fraction, 6 sign, 7 hours of the offset,
# then its minutes and seconds: 8 and 9 without colons, 10 and 11 with them.
_REAL_DATETIME = (
    f"^({_REAL_DATE})[T ]([01][0-9]|2[0-3]):([0-5][0-9])(?::([0-5][0-9]))?(?:[.,]([0-9]+))?"
    "(?:Z|([+-])([01][0-9]|2[0-3])"
    "(?:([0-5][0-9])([0-5][0-9])?|:([0-5][0-9])(?::([0-5][0-9]))?)?)?$"
)
_MOMENT = (
    "(SELECT CASE WHEN ts BETWEEN '0001-01-01'::timestamp"
    " AND '9999-12-31 23:59:59.999999'::timestamp THEN ts END FROM (SELECT"
    " g[1]::date + make_time(g[2]::int, g[3]::int, COALESCE(g[4], '0')::int)"
    " + rpad(left(COALESCE(g[5], '0'), 6), 6, '0')::int * interval '1 microsecond'"
    " + CASE g[6] WHEN '-' THEN 1 ELSE -1 END * make_interval("
    "hours => COALESCE(g[7], '0')::int,"
    " mins => COALESCE(g[8], g[10], '0')::int,"
    " secs => COALESCE(g[9], g[11], '0')::int) AS ts"
    " FROM regexp_match({}, {}) AS m(g)) AS moment)"
)

# A multi_picklist is a JSON list of texts and whole numbers. Its whole grammar
# fits in a pattern, so no JSON function has to accept the value first.
_SPACE = "[ \t\n\r]*"
_JSON_ITEM = r'(?:"(?:[^"\\\u0001-\u001f]|\\["\\/bfnrt]|\\u[0-9a-fA-F]{4})*"|-?(?:0|[1-9][0-9]*))'
_JSON_LIST = (
    rf"^{_SPACE}\[{_SPACE}(?:{_JSON_ITEM}{_SPACE}(?:,{_SPACE}{_JSON_ITEM}{_SPACE})*)?\]{_SPACE}$"
)
_JSON_EMPTY_LIST = rf"^{_SPACE}\[{_SPACE}\]{_SPACE}$"
_JSON_ESCAPES = {
    '"': '"', "\\": "\\", "/": "/", "\b": "b", "\f": "f", "\n": "n", "\r": "r", "\t": "t"
}  # fmt: skip


def _json_list_holding(option: str) -> str:
    """The pattern of a JSON list with this option in it, however it is escaped."""
    text = f'"{"".join(map(_json_character, option))}"'
    if re.fullmatch("0|-?[1-9][0-9]*", option):
        text = f"(?:{text}|{'-?0' if option == '0' else option})"
    return (
        rf"^{_SPACE}\[{_SPACE}(?:{_JSON_ITEM}{_SPACE},{_SPACE})*{text}{_SPACE}"
        rf"(?:,{_SPACE}{_JSON_ITEM}{_SPACE})*\]{_SPACE}$"
    )


def _json_character(character: str) -> str:
    ways = []
    if character not in '"\\' and character >= " " and _storable(character):
        plain = character.isalnum() or not character.isascii()
        ways.append(character if plain else "\\" + character)
    if character in _JSON_ESCAPES:
        escape = _JSON_ESCAPES[character]
        ways.append(r"\\" + (r"\\" if escape == "\\" else escape))
    units = character.encode("utf-16-be", "surrogatepass").hex()
    ways.append(
        "".join(
            r"\\u" + "".join(f"[{d}{d.upper()}]" if d.isalpha() else d for d in units[at : at + 4])
            for at in range(0, len(units), 4)
        )
    )
    return f"(?:{'|'.join(ways)})"


def _storable(text: str) -> bool:
    """Whether PostgreSQL can hold this text; if not, no stored value is equal to it."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return "\0" not in text


def _float_bounds(number: Decimal) -> tuple[float, float]:
    """The largest stored number at most ``number``, and the smallest at least it.

    A stored number stands for the decimal it is written as (0.1 is 0.1), and is
    compared exactly. They are the same float when one is written just so.
    """
    nearest = float(number)
    if math.isinf(nearest):  # further than any float goes
        nearest = math.copysign(math.nextafter(math.inf, 0), nearest)
    below = above = nearest
    while Decimal(repr(below)) > number:
        below = math.nextafter(below, -math.inf)
    while Decimal(repr(above)) < number and not math.isinf(above):
        above = math.nextafter(above, math.inf)
    return below, above


class PostgreSQLDialect:
    placeholder = "%s"
    fence = " OFFSET 0"

    _COMPARISONS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
    _OUT_OF_STEP = {"42P01", "42703", "42883", "42804", "42846"}  # table, column or type

    def __init__(self, adapter: Any):
        self.adapter = adapter

    def name(self, identifier: str) -> str:
        return quote_identifier(identifier).replace("%", "%%")  # psycopg reads % itself

    def table(self, entity_name: str) -> str:
        return self.name(self.adapter._table_name(entity_name)[1:-1])  # it comes quoted

    def condition(
        self, field: FieldDefinition, column: Sql, operator: str, operand: Any
    ) -> ConditionSql:
        kind = value_kind(field.type)
        value, empty, unreadable = self._read(field, kind, column)
        if operator in ("isNull", "isNotNull"):
            return ConditionSql(empty if operator == "isNull" else self._not(empty), unreadable)
        test = getattr(self, f"_test_{kind}")(value, operator, operand)
        if operator in ("neq", "notIn"):
            return ConditionSql(compose("({} OR NOT {})", empty, test), unreadable)
        return ConditionSql(compose("(NOT {} AND {})", empty, test), unreadable)

    @staticmethod
    def _not(test: Sql) -> Sql:
        return compose("(NOT {})", test)

    @staticmethod
    def _text(value: str) -> Sql:
        return Sql("%s::text", (value,))

    def _read(self, field: FieldDefinition, kind: str, column: Sql) -> tuple[Sql, Sql, Sql | None]:
        """The value to compare, whether it is empty, and whether it can't be read."""
        missing = compose("({} IS NULL)", column)
        if kind == "number":
            odd = "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)"
            return column, missing, compose(f"COALESCE({{}} IN {odd}, FALSE)", column)
        if kind == "boolean":
            return column, missing, compose("COALESCE({} NOT IN (0, 1), FALSE)", column)
        if kind == "other" and get_storage_type(field.type) != "TEXT":
            return column, missing, None

        trimmed = compose("btrim({}, {})", column, self._text(_WHITESPACE))
        blank = compose("COALESCE({} = '', TRUE)", trimmed)
        value = compose('({} COLLATE "C")', column)
        if kind == "date":
            value = compose('({} COLLATE "C")', trimmed)
            readable = compose("{} ~ {}", value, self._text(f"^{_REAL_DATE}$"))
        elif kind == "datetime":
            value = compose(_MOMENT, trimmed, self._text(_REAL_DATETIME))
            readable = compose("{} IS NOT NULL", value)
        elif kind == "options":
            readable = compose("{} ~ {}", value, self._text(_JSON_LIST))
            no_options = compose("{} ~ {}", value, self._text(_JSON_EMPTY_LIST))
            empty = compose("({} OR {})", blank, no_options)
            return value, empty, compose("(NOT {} AND NOT {})", blank, readable)
        else:
            return value, blank, None
        return value, blank, compose("(NOT {} AND NOT ({}))", blank, readable)

    def _test_text(self, value: Sql, operator: str, operand: Any) -> Sql:
        if operator in ("in", "notIn"):
            texts = sorted(text for text in operand if _storable(text))
            return compose("({} = ANY({}))", value, Sql("%s::text[]", (texts,)))
        if not _storable(operand):
            return Sql("FALSE")
        if operator == "contains":
            return compose("(strpos({}, {}) > 0)", value, self._text(operand))
        if operator == "startsWith":
            return compose("starts_with({}, {})", value, self._text(operand))
        return compose("({} = {})", value, self._text(operand))

    def _test_number(self, value: Sql, operator: str, operand: Any) -> Sql:
        def compare(sign: str, number: float) -> Sql:
            return compose(f"({{}} {sign} {{}})", value, Sql("%s::float8", (number,)))

        if operator == "between":
            low, high = _float_bounds(operand[0])[1], _float_bounds(operand[1])[0]
            return compose("({} AND {})", compare(">=", low), compare("<=", high))
        if operator in ("gt", "lte"):
            return compare(self._COMPARISONS[operator], _float_bounds(operand)[0])
        if operator in ("gte", "lt"):
            return compare(self._COMPARISONS[operator], _float_bounds(operand)[1])
        bounds = [_float_bounds(n) for n in (operand if operator in ("in", "notIn") else [operand])]
        exact = [below for below, above in bounds if below == above]
        return compose("({} = ANY({}))", value, Sql("%s::float8[]", (exact,)))

    def _test_boolean(self, value: Sql, operator: str, operand: Any) -> Sql:
        return compose("({} = {})", value, Sql("%s::int", (int(operand),)))

    def _test_date(self, value: Sql, operator: str, operand: Any) -> Sql:
        return self._test_ordered(value, operator, operand, "text", date.isoformat)

    def _test_datetime(self, value: Sql, operator: str, operand: Any) -> Sql:
        def naive(moment: datetime) -> datetime:  # as _MOMENT gives it, whatever the session's
            return moment.astimezone(UTC).replace(tzinfo=None)

        return self._test_ordered(value, operator, operand, "timestamp", naive)

    def _test_ordered(
        self, value: Sql, operator: str, operand: Any, sql_type: str, bind: Any
    ) -> Sql:
        one = f"%s::{sql_type}"
        if operator in ("in", "notIn"):
            items = sorted(bind(item) for item in operand)
            return compose("({} = ANY({}))", value, Sql(f"{one}[]", (items,)))
        if operator == "between":
            ends = Sql(f"{one} AND {one}", tuple(bind(item) for item in operand))
            return compose("({} BETWEEN {})", value, ends)
        sign = self._COMPARISONS.get(operator, "=")
        return compose(f"({{}} {sign} {{}})", value, Sql(one, (bind(operand),)))

    def _test_options(self, value: Sql, operator: str, operand: Any) -> Sql:
        return compose("({} ~ {})", value, self._text(_json_list_holding(operand)))

    def order(self, field: FieldDefinition, column: Sql) -> Sql:
        """By character, as SQLite orders text, so both give the same pages."""
        is_text = get_storage_type(field.type) == "TEXT"
        return compose('{} COLLATE "C"', column) if is_text else column

    def page(self, limit: int | None, offset: int) -> Sql:
        rows = None if limit is None else min(limit, _MAX_INTEGER)
        return Sql(" LIMIT %s::bigint OFFSET %s::bigint", (rows, min(offset, _MAX_INTEGER)))

    def execute(self, query: Sql) -> list[Mapping[str, Any]]:
        try:
            return self.adapter.conn.execute(query.text, query.values).fetchall()
        except Exception as exc:
            if getattr(exc, "sqlstate", None) in self._OUT_OF_STEP:
                raise _out_of_step() from exc
            raise

    def transaction(self) -> AbstractContextManager[Any]:
        # A savepoint inside a transaction that is open, or one of its own: a
        # failed run leaves the connection usable and the caller's work pending.
        return self.adapter.conn.transaction()

    def close(self) -> None:
        pass
