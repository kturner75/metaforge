"""Tests for the streaming layout writer and LayoutLoader.from_documents (MF-024)."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
import yaml

from metaforge.layouts import (
    LayoutConfigError,
    LayoutLoader,
    LayoutRecord,
    WrittenLine,
    parse_layout,
    read,
    write,
    write_iter,
    write_lines,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_LAYOUTS = REPO_ROOT / "metadata" / "layouts"


# ---------------------------------------------------------------------------
# Layouts under test
# ---------------------------------------------------------------------------


def _csv_header():
    return parse_layout(
        {
            "layout": "Csv",
            "format": {"kind": "delimited", "hasHeader": True},
            "mapping": [
                {"field": "name", "column": "name"},
                {"field": "note", "column": "note"},
            ],
        }
    )


def _csv_escape():
    return parse_layout(
        {
            "layout": "Pipe",
            "format": {"kind": "delimited", "delimiter": "|", "escape": "\\"},
            "mapping": [{"field": "a", "column": 0}, {"field": "b", "column": 1}],
        }
    )


def _csv_utf16():
    return parse_layout(
        {
            "layout": "Wide",
            "format": {"kind": "delimited", "hasHeader": True, "encoding": "utf-16"},
            "mapping": [{"field": "name", "column": "name"}],
        }
    )


def _fixed():
    return parse_layout(
        {
            "layout": "Fixed",
            "format": {"kind": "fixed", "recordLength": 15, "lineTerminator": "\r\n"},
            "mapping": [
                {"field": "name", "at": {"offset": 0, "width": 10}, "transform": [{"trim": {}}]},
                {"field": "note", "at": {"offset": 10, "width": 5}, "transform": [{"trim": {}}]},
            ],
        }
    )


def _fixed_utf16():
    return parse_layout(
        {
            "layout": "FixedWide",
            "format": {"kind": "fixed", "recordLength": 8, "encoding": "utf-16-le"},
            "mapping": [
                {"field": "name", "at": {"offset": 0, "width": 4}, "transform": [{"trim": {}}]},
                {"field": "note", "at": {"offset": 4, "width": 4}, "transform": [{"trim": {}}]},
            ],
        }
    )


def _multi():
    """Header, an Order parent and its Line children, trailer with a count."""
    return parse_layout(
        {
            "layout": "Orders",
            "format": {"kind": "delimited"},
            "recordType": {"column": 0},
            "records": [
                {
                    "type": "H",
                    "kind": "header",
                    "mapping": [{"field": "rt", "const": "H", "column": 0}],
                },
                {
                    "type": "O",
                    "kind": "data",
                    "entity": "Order",
                    "mapping": [
                        {"field": "rt", "const": "O", "column": 0},
                        {"field": "orderNo", "column": 1},
                    ],
                },
                {
                    "type": "L",
                    "kind": "data",
                    "entity": "OrderLine",
                    "mapping": [
                        {"field": "rt", "const": "L", "column": 0},
                        {"field": "sku", "column": 1},
                    ],
                },
                {
                    "type": "T",
                    "kind": "trailer",
                    "recordCountField": "count",
                    "mapping": [
                        {"field": "rt", "const": "T", "column": 0},
                        {"field": "count", "column": 1},
                    ],
                },
            ],
        }
    )


ROWS = [
    {"name": "Ada", "note": "x"},
    {"name": "Grace, H", "note": 'say "hi"'},
    {"name": "Multi\nline", "note": "é"},
]

ORDER_ROWS = [
    LayoutRecord({"orderNo": "1001"}, "O"),
    LayoutRecord({"sku": "A-1"}, "L"),
    LayoutRecord({"sku": "B-2"}, "OrderLine"),  # by entity name
    LayoutRecord({"orderNo": "1002"}, "Order"),
    LayoutRecord({"sku": "C-3"}, "L"),
]

CASES = {
    "csv-header": (_csv_header, ROWS),
    "csv-escape": (_csv_escape, [{"a": "p|q", "b": "r"}, {"a": "s", "b": "t"}]),
    "csv-utf16": (_csv_utf16, [{"name": "Ada"}, {"name": "Zoë"}]),
    "fixed": (_fixed, [{"name": "Ada", "note": "x"}, {"name": "Grace", "note": "é"}]),
    "fixed-utf16": (_fixed_utf16, [{"name": "AB", "note": "CD"}, {"name": "E", "note": ""}]),
    "multi": (_multi, ORDER_ROWS),
}


# ---------------------------------------------------------------------------
# write_iter joins to exactly write()
# ---------------------------------------------------------------------------


class TestJoinsToWrite:
    @pytest.mark.parametrize("encode", [True, False])
    @pytest.mark.parametrize("case", sorted(CASES))
    def test_join_equals_write(self, case, encode):
        make, rows = CASES[case]
        layout = make()
        lines = list(write_iter(layout, rows, encode=encode))
        whole = write(layout, rows, encode=encode)
        joined = (b"" if encode else "").join(lines)
        assert joined == whole
        assert all(isinstance(line, bytes if encode else str) for line in lines)

    @pytest.mark.parametrize("encode", [True, False])
    @pytest.mark.parametrize("case", sorted(CASES))
    def test_one_line_per_record(self, case, encode):
        make, rows = CASES[case]
        layout = make()
        lines = list(write_lines(layout, rows, encode=encode))
        assert [w.index for w in lines if w.kind == "data"] == list(range(len(rows)))

    def test_utf16_bom_written_once(self):
        lines = list(write_iter(_csv_utf16(), [{"name": "Ada"}, {"name": "Zoë"}]))
        bom = b"\xff\xfe"
        assert lines[0].startswith(bom)
        assert not any(line.startswith(bom) for line in lines[1:])

    @pytest.mark.skipif(not REPO_LAYOUTS.exists(), reason="repo metadata/layouts not present")
    @pytest.mark.parametrize("name", ["ContactCsv", "ContactFixed"])
    def test_repo_layouts(self, name):
        loader = LayoutLoader(REPO_LAYOUTS)
        loader.load_all()
        layout = loader.get_layout(name)
        rows = [
            {"firstName": "Ada", "lastName": "Lovelace", "email": "ada@x.io", "status": "active"},
            {"firstName": "Grace", "lastName": "Hopper", "email": "gh@x.io", "status": "lead"},
        ]
        assert b"".join(write_iter(layout, rows)) == write(layout, rows)

    def test_empty_file(self):
        # No lines at all; write() keeps its old behavior (a lone BOM for utf-16).
        layout = _csv_escape()
        assert list(write_iter(layout, [])) == []
        assert write(layout, []) == b""
        wide = parse_layout(
            {
                "layout": "W",
                "format": {"kind": "delimited", "encoding": "utf-16"},
                "mapping": [{"field": "a", "column": 0}],
            }
        )
        assert write(wide, []) == "".encode("utf-16")


# ---------------------------------------------------------------------------
# Streaming behavior
# ---------------------------------------------------------------------------


class TestStreaming:
    def test_consumes_records_lazily(self):
        pulled = []

        def endless():
            for i in itertools.count():
                pulled.append(i)
                yield {"name": f"n{i}", "note": ""}

        first = list(itertools.islice(write_iter(_fixed(), endless()), 3))
        assert len(first) == 3
        assert len(pulled) == 3  # never ran ahead of what was asked for

    def test_accepts_any_iterable(self):
        rows = ({"name": f"n{i}", "note": "x"} for i in range(5))
        out = b"".join(write_iter(_fixed(), rows))
        assert read(_fixed(), out).data == [{"name": f"n{i}", "note": "x"} for i in range(5)]

    def test_trailer_counts_streamed_records(self):
        rows = (LayoutRecord({"orderNo": str(i)}, "O") for i in range(250))
        lines = list(write_iter(_multi(), rows, encode=False))
        assert lines[0] == "H\n"
        assert lines[-1] == "T,250\n"

    def test_missing_data_type_raises_before_iteration(self):
        layout = parse_layout(
            {
                "layout": "NoData",
                "format": {"kind": "delimited"},
                "recordType": {"column": 0},
                "records": [{"type": "H", "kind": "header", "mapping": []}],
            }
        )
        with pytest.raises(LayoutConfigError):
            write_lines(layout, [])
        with pytest.raises(LayoutConfigError):
            write(layout, [])


# ---------------------------------------------------------------------------
# Line provenance
# ---------------------------------------------------------------------------


class TestWriteLines:
    def test_single_record_provenance(self):
        layout = _csv_header()
        lines = list(write_lines(layout, ROWS[:2], encode=False))
        assert lines[0] == WrittenLine(line="name,note\n", kind="columns")
        assert [(w.kind, w.index) for w in lines[1:]] == [("data", 0), ("data", 1)]

    def test_multi_record_provenance(self):
        lines = list(write_lines(_multi(), ORDER_ROWS, encode=False))
        assert [(w.kind, w.record_type, w.entity, w.index) for w in lines] == [
            ("header", "H", None, None),
            ("data", "O", "Order", 0),
            ("data", "L", "OrderLine", 1),
            ("data", "L", "OrderLine", 2),
            ("data", "O", "Order", 3),
            ("data", "L", "OrderLine", 4),
            ("trailer", "T", None, None),
        ]
        assert lines[-1].line == "T,5\n"


# ---------------------------------------------------------------------------
# Several data record types (parent followed by children)
# ---------------------------------------------------------------------------


class TestTaggedRecords:
    def test_parent_children_round_trip(self):
        layout = _multi()
        out = write(layout, ORDER_ROWS, encode=False)
        assert out == "H\nO,1001\nL,A-1\nL,B-2\nO,1002\nL,C-3\nT,5\n"
        result = read(layout, out)
        assert [(r.entity, r.values) for r in result.data_records] == [
            ("Order", {"rt": "O", "orderNo": "1001"}),
            ("OrderLine", {"rt": "L", "sku": "A-1"}),
            ("OrderLine", {"rt": "L", "sku": "B-2"}),
            ("Order", {"rt": "O", "orderNo": "1002"}),
            ("OrderLine", {"rt": "L", "sku": "C-3"}),
        ]

    def test_untagged_dict_uses_first_data_type(self):
        out = write(_multi(), [{"orderNo": "9"}, LayoutRecord({"orderNo": "8"})], encode=False)
        assert out == "H\nO,9\nO,8\nT,2\n"

    def test_unknown_tag_is_loud(self):
        with pytest.raises(LayoutConfigError, match="no data record type 'X'"):
            write(_multi(), [LayoutRecord({}, "X")])

    def test_ambiguous_entity_is_loud(self):
        layout = _multi()
        for rt in layout.records:
            if rt.kind == "data":
                rt.entity = "Same"
        with pytest.raises(LayoutConfigError, match="several data record types"):
            write(layout, [LayoutRecord({}, "Same")])
        # The type code still works.
        assert write(layout, [LayoutRecord({"sku": "Z"}, "L")], encode=False) == "H\nL,Z\nT,1\n"

    def test_single_layout_accepts_untagged_or_own_entity(self):
        layout = parse_layout(
            {
                "layout": "S",
                "entity": "Contact",
                "format": {"kind": "delimited"},
                "mapping": [{"field": "a", "column": 0}],
            }
        )
        rows = [LayoutRecord({"a": "1"}), LayoutRecord({"a": "2"}, "Contact"), {"a": "3"}]
        assert write(layout, rows, encode=False) == "1\n2\n3\n"
        with pytest.raises(LayoutConfigError):
            write(layout, [LayoutRecord({"a": "1"}, "Other")])


# ---------------------------------------------------------------------------
# LayoutLoader.from_documents
# ---------------------------------------------------------------------------


def _doc(name="Doc", width=3):
    return {
        "layout": name,
        "format": {"kind": "fixed", "recordLength": width},
        "mapping": [{"field": "a", "at": {"offset": 0, "width": width}}],
    }


class TestFromDocuments:
    def test_loads_documents(self):
        loader = LayoutLoader.from_documents([_doc("A"), _doc("B")])
        assert [lay.name for lay in loader.list_layouts()] == ["A", "B"]
        assert loader.layouts_path is None

    def test_documents_are_a_snapshot(self):
        doc = _doc("A", 3)
        loader = LayoutLoader.from_documents([doc])
        doc["format"]["recordLength"] = 99
        assert loader.get_layout("A").format.record_length == 3
        loader.reload()
        assert loader.get_layout("A").format.record_length == 3

    def test_later_document_with_same_name_wins(self):
        loader = LayoutLoader.from_documents([_doc("A", 3), _doc("A", 5)])
        assert loader.get_layout("A").format.record_length == 5

    def test_skips_non_layout_documents(self):
        loader = LayoutLoader.from_documents([{}, {"entity": "Contact"}, _doc("A")])
        assert [lay.name for lay in loader.list_layouts()] == ["A"]

    def test_bad_document_is_loud(self):
        with pytest.raises(LayoutConfigError):
            LayoutLoader.from_documents([{"layout": "X", "format": {"kind": "nope"}}])

    def test_needs_a_source(self):
        with pytest.raises(ValueError):
            LayoutLoader()

    @pytest.mark.skipif(not REPO_LAYOUTS.exists(), reason="repo metadata/layouts not present")
    def test_matches_directory_loader(self):
        from_dir = LayoutLoader(REPO_LAYOUTS)
        from_dir.load_all()
        docs = [yaml.safe_load(p.read_text()) for p in sorted(REPO_LAYOUTS.glob("*.yaml"))]
        from_docs = LayoutLoader.from_documents(docs)
        assert from_docs.layouts == from_dir.layouts

    def test_written_through_document_layout(self):
        layout = LayoutLoader.from_documents([_doc("A", 4)]).get_layout("A")
        assert b"".join(write_iter(layout, [{"a": "xy"}])) == b"xy  \n"
