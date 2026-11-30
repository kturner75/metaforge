"""Write entity values back out in a file layout (MF-020, MF-024).

The inverse of :mod:`metaforge.layouts.reader`. For a layout using only
invertible transforms, ``read(write(records)) == records``.

Single-record layouts emit one line per data record (plus an optional header row
for delimited files with ``hasHeader``). Multi-record layouts emit the layout's
header record(s), then one line per data record, then the trailer record(s) —
with any ``recordCountField`` filled in with the number of data records.

Three entry points share one engine:

* :func:`write_lines` streams :class:`WrittenLine` objects: each rendered line
  with its kind, record type, entity and input position (for line provenance).
* :func:`write_iter` streams just the lines (``bytes``, or ``str`` with
  ``encode=False``). Records may be any iterable, so a large export never has to
  sit in memory.
* :func:`write` joins :func:`write_iter` into one ``bytes``/``str`` value.

``b"".join(write_iter(...)) == write(...)`` (``"".join`` with ``encode=False``).

In a multi-record layout with more than one ``data`` record type (a parent
record followed by its children, say), wrap each record in a
:class:`LayoutRecord` naming its record type. A plain dict goes to the first
``data`` record type, as before.
"""

from __future__ import annotations

import codecs
import csv
import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from metaforge.layouts import coercion
from metaforge.layouts.transforms import ensure_expression_functions, invert_transforms
from metaforge.layouts.types import (
    FieldMapping,
    LayoutConfigError,
    LayoutDefinition,
    RecordType,
)
from metaforge.validation.expressions import evaluate

if TYPE_CHECKING:
    from metaforge.metadata.loader import EntityModel


@dataclass(frozen=True)
class LayoutRecord:
    """A data record tagged with the record type it should be written as.

    ``record_type`` is a ``data`` record type's ``type`` code, or its
    ``entity`` name when exactly one data record type uses that entity. Only
    needed for multi-record layouts with more than one data record type.
    """

    values: dict[str, Any]
    record_type: str | None = None


@dataclass(frozen=True)
class WrittenLine:
    """One rendered line and where it came from.

    ``kind`` is ``"columns"`` (a delimited header row), ``"header"``,
    ``"data"`` or ``"trailer"``. ``index`` is the 0-based position of the data
    record in the input (``None`` for other kinds). ``line`` includes the line
    terminator. A delimited value containing a newline is quoted, so one
    ``WrittenLine`` is one logical row even if it spans physical lines.
    """

    line: bytes | str
    kind: str
    record_type: str | None = None
    entity: str | None = None
    index: int | None = None


Record = dict[str, Any] | LayoutRecord


def write(
    layout: LayoutDefinition,
    records: Iterable[Record],
    *,
    entity: EntityModel | None = None,
    entities: dict[str, EntityModel] | None = None,
    encode: bool = True,
) -> bytes | str:
    """Write ``records`` (data value dicts) into ``layout``'s file format.

    Returns ``bytes`` encoded with the layout's encoding, or ``str`` when
    ``encode=False``. Builds the whole file in memory; use :func:`write_iter`
    or :func:`write_lines` to stream a large one.
    """
    parts = list(write_iter(layout, records, entity=entity, entities=entities, encode=encode))
    if encode:
        if not parts:
            # An empty file still carries a BOM in encodings that write one.
            return "".encode(layout.format.encoding)
        return b"".join(parts)  # type: ignore[arg-type]
    return "".join(parts)  # type: ignore[arg-type]


def write_iter(
    layout: LayoutDefinition,
    records: Iterable[Record],
    *,
    entity: EntityModel | None = None,
    entities: dict[str, EntityModel] | None = None,
    encode: bool = True,
) -> Iterator[bytes | str]:
    """Stream ``records`` into ``layout``'s file format, one line at a time.

    Yields each line with its terminator: ``bytes`` in the layout's encoding,
    or ``str`` when ``encode=False``. Records are consumed lazily, one at a
    time. Joined, the lines are exactly what :func:`write` returns (an empty
    file yields nothing, where :func:`write` may return a lone BOM).
    """
    for written in write_lines(layout, records, entity=entity, entities=entities, encode=encode):
        yield written.line


def write_lines(
    layout: LayoutDefinition,
    records: Iterable[Record],
    *,
    entity: EntityModel | None = None,
    entities: dict[str, EntityModel] | None = None,
    encode: bool = True,
) -> Iterator[WrittenLine]:
    """Like :func:`write_iter`, but yields :class:`WrittenLine` with provenance.

    Layout problems that need no records (a multi-record layout without a
    ``data`` record type) raise here; problems with a record raise when the
    iterator reaches it.
    """
    writer = _Writer(layout, entity=entity, entities=entities)
    return writer.iter_lines(records, encode=encode)


def _type_map(entity: EntityModel | None) -> dict[str, str]:
    if entity is None:
        return {}
    return {f.name: f.type for f in entity.fields}


class _Writer:
    def __init__(
        self,
        layout: LayoutDefinition,
        *,
        entity: EntityModel | None,
        entities: dict[str, EntityModel] | None,
    ):
        self.layout = layout
        self.fmt = layout.format
        self._entity_models: dict[str, Any] = dict(entities or {})
        if entity is not None:
            self._entity_models.setdefault(entity.name, entity)
        self._default_types = _type_map(entity)
        self._data_types: list[RecordType] = []

    def _types_for(self, entity_name: str | None) -> dict[str, str]:
        if entity_name and entity_name in self._entity_models:
            return _type_map(self._entity_models[entity_name])
        return self._default_types

    # -- streaming engine ------------------------------------------------

    def iter_lines(self, records: Iterable[Record], *, encode: bool) -> Iterator[WrittenLine]:
        """Validate the layout, then return a lazy line generator."""
        if self.layout.is_multi_record:
            data_types = [rt for rt in self.layout.records if rt.kind == "data"]
            if not data_types:
                raise LayoutConfigError("multi-record layout has no 'data' record type")
            self._data_types = data_types
        return self._generate(records, encode)

    def _generate(self, records: Iterable[Record], encode: bool) -> Iterator[WrittenLine]:
        render = _LineRenderer(self.fmt, encode)
        if self.layout.is_multi_record:
            raw = self._iter_multi(records)
        else:
            raw = self._iter_single(records)
        for kind, rt_code, entity_name, index, cells_or_line in raw:
            yield WrittenLine(
                line=render(cells_or_line),
                kind=kind,
                record_type=rt_code,
                entity=entity_name,
                index=index,
            )

    def _render(
        self, mapping: list[FieldMapping], values: dict[str, Any], types: dict[str, str]
    ) -> list[str] | bytes:
        if self.fmt.is_delimited:
            return self._delimited_cells(mapping, values, types)
        return self._fixed_line(mapping, values, types)

    # -- single record type ---------------------------------------------

    def _iter_single(self, records: Iterable[Record]):
        mapping = self.layout.mapping
        types = self._default_types
        entity_name = self.layout.entity
        if self.fmt.is_delimited and self.fmt.has_header:
            yield "columns", None, entity_name, None, self._header_row(mapping)
        for index, rec in enumerate(records):
            values = self._single_values(rec)
            yield "data", None, entity_name, index, self._render(mapping, values, types)

    def _single_values(self, rec: Record) -> dict[str, Any]:
        if not isinstance(rec, LayoutRecord):
            return rec
        if rec.record_type not in (None, self.layout.entity):
            raise LayoutConfigError(
                f"layout '{self.layout.name}' has one record type; cannot write a record "
                f"tagged {rec.record_type!r}"
            )
        return rec.values

    # -- multi record type ----------------------------------------------

    def _iter_multi(self, records: Iterable[Record]):
        def line(rt: RecordType, values: dict[str, Any], index: int | None):
            return (
                rt.kind,
                rt.type_code,
                rt.entity or self.layout.entity,
                index,
                self._render(rt.mapping, values, self._types_for(rt.entity)),
            )

        for rt in self.layout.records:
            if rt.kind == "header":
                yield line(rt, {}, None)

        count = 0
        for index, rec in enumerate(records):
            rt, values = self._data_type_for(rec)
            yield line(rt, values, index)
            count += 1

        for rt in self.layout.records:
            if rt.kind == "trailer":
                values: dict[str, Any] = {}
                if rt.record_count_field:
                    values[rt.record_count_field] = count
                yield line(rt, values, None)

    def _data_type_for(self, rec: Record) -> tuple[RecordType, dict[str, Any]]:
        if not isinstance(rec, LayoutRecord):
            return self._data_types[0], rec
        if rec.record_type is None:
            return self._data_types[0], rec.values
        by_code = [rt for rt in self._data_types if rt.type_code == rec.record_type]
        if by_code:
            return by_code[0], rec.values
        by_entity = [rt for rt in self._data_types if rt.entity == rec.record_type]
        if len(by_entity) == 1:
            return by_entity[0], rec.values
        if len(by_entity) > 1:
            raise LayoutConfigError(
                f"layout '{self.layout.name}': entity {rec.record_type!r} has several data "
                "record types; tag the record with its type code"
            )
        raise LayoutConfigError(
            f"layout '{self.layout.name}' has no data record type {rec.record_type!r}"
        )

    # -- cell rendering --------------------------------------------------

    def _cell_value(self, m: FieldMapping, values: dict[str, Any], types: dict[str, str]) -> str:
        if m.const is not None:
            return str(m.const)

        raw_value = values.get(m.field, m.default)

        # Expression escape hatch: must be reversible to write.
        if m.expression is not None and m.write_expression is None and not m.transforms:
            raise LayoutConfigError(
                f"field '{m.field}' uses a read-only 'expression'; add "
                "'writeExpression' to write this layout"
            )
        if m.write_expression is not None:
            ensure_expression_functions()
            rendered = evaluate(m.write_expression, values, variables={"value": raw_value})
            return "" if rendered is None else str(rendered)

        field_type = types.get(m.field, "string")
        rendered = coercion.render(raw_value, field_type, m.field)
        return str(invert_transforms(m.transforms, rendered))

    def _header_row(self, mapping: list[FieldMapping]) -> list[str]:
        # When any column is an explicit integer position, place headers at
        # those positions (filling gaps) so the header row's width matches the
        # data rows `_delimited_cells` produces.
        int_positions = [
            m.source.column for m in mapping if m.source and isinstance(m.source.column, int)
        ]
        if int_positions:
            header = [""] * (max(int_positions) + 1)
            for m in mapping:
                if m.source and isinstance(m.source.column, int):
                    header[m.source.column] = m.field
            return header
        header = []
        for m in mapping:
            col = m.source.column if m.source else None
            header.append(col if isinstance(col, str) else m.field)
        return header

    def _delimited_cells(
        self, mapping: list[FieldMapping], values: dict[str, Any], types: dict[str, str]
    ) -> list[str]:
        # Integer columns define explicit positions; otherwise use mapping order.
        int_positions = [
            m.source.column for m in mapping if m.source and isinstance(m.source.column, int)
        ]
        if int_positions:
            row = [""] * (max(int_positions) + 1)
            for m in mapping:
                if m.source and isinstance(m.source.column, int):
                    row[m.source.column] = self._cell_value(m, values, types)
            return row
        return [self._cell_value(m, values, types) for m in mapping]

    def _fixed_line(
        self, mapping: list[FieldMapping], values: dict[str, Any], types: dict[str, str]
    ) -> bytes:
        # Offsets and widths are byte positions, so the line is assembled in
        # bytes: a multibyte field stays aligned and the record length is exact.
        enc = self.fmt.encoding
        space = self._space()
        width = self.fmt.record_length or self._implied_width(mapping)
        buffer = bytearray(self._pad_bytes(b"", width, space))
        for m in mapping:
            if not m.source or not m.source.is_fixed:
                continue
            cell = self._cell_value(m, values, types)
            offset = m.source.offset or 0
            field_bytes = cell.encode(enc)
            if m.source.width is not None:
                field_bytes = self._fit_bytes(field_bytes, m.source.width, cell, enc, space)
            for i, byte in enumerate(field_bytes):
                if offset + i < width:
                    buffer[offset + i] = byte
        return bytes(buffer)

    def _space(self) -> bytes:
        """The encoded space unit (``b' '`` for UTF-8, ``b' \\x00'`` for UTF-16)."""
        return " ".encode(self.fmt.encoding)

    @staticmethod
    def _pad_bytes(data: bytes, target: int, space: bytes) -> bytes:
        """Right-pad ``data`` to ``target`` bytes using the encoded space unit."""
        if len(data) >= target:
            return data[:target]
        needed = target - len(data)
        fill = (space * (needed // len(space) + 1))[:needed]
        return data + fill

    @classmethod
    def _fit_bytes(
        cls, field_bytes: bytes, field_width: int, cell: str, enc: str, space: bytes
    ) -> bytes:
        """Fit an encoded cell into ``field_width`` bytes: right-pad or truncate.

        Padding uses the encoding's space unit; truncation stops on a character
        boundary so a multibyte character is never split into invalid bytes.
        """
        if len(field_bytes) == field_width:
            return field_bytes
        if len(field_bytes) < field_width:
            return cls._pad_bytes(field_bytes, field_width, space)
        kept = bytearray()
        for ch in cell:
            encoded = ch.encode(enc)
            if len(kept) + len(encoded) > field_width:
                break
            kept.extend(encoded)
        return cls._pad_bytes(bytes(kept), field_width, space)

    @staticmethod
    def _implied_width(mapping: list[FieldMapping]) -> int:
        end = 0
        for m in mapping:
            if m.source and m.source.is_fixed:
                end = max(end, (m.source.offset or 0) + (m.source.width or 0))
        return end


class _LineRenderer:
    """Turns one rendered row into one output line, keeping codec state.

    Delimited rows go through one ``csv.writer`` (same dialect as a whole-file
    write) and, when encoding, one incremental encoder, so a BOM is written once
    and the joined lines equal a single whole-file encode. Fixed-width lines are
    already bytes; with ``encode=False`` they go through one incremental decoder.
    """

    def __init__(self, fmt, encode: bool):
        self.fmt = fmt
        self.encode = encode
        self._term = fmt.line_terminator.encode(fmt.encoding)
        if fmt.is_delimited:
            self._buf = io.StringIO()
            kwargs: dict[str, Any] = {
                "delimiter": fmt.delimiter,
                "quotechar": fmt.quote,
                "lineterminator": fmt.line_terminator,
            }
            if fmt.escape:
                kwargs["escapechar"] = fmt.escape
                kwargs["doublequote"] = False
            self._csv = csv.writer(self._buf, **kwargs)
            self._encoder = codecs.getincrementalencoder(fmt.encoding)() if encode else None
        else:
            self._decoder = None if encode else codecs.getincrementaldecoder(fmt.encoding)()

    def __call__(self, row: list[str] | bytes) -> bytes | str:
        if self.fmt.is_delimited:
            self._buf.seek(0)
            self._buf.truncate(0)
            self._csv.writerow(row)
            text = self._buf.getvalue()
            return self._encoder.encode(text) if self._encoder else text
        line = row + self._term  # type: ignore[operator]
        return self._decoder.decode(line) if self._decoder else line
