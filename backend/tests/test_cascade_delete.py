"""MF-028: cascade deletes go all the way down; required self-relations are rejected.

Engram ADR-0018 §4.1 and §4.2.
"""

import os
import uuid

import pytest

from metaforge.intake import map_ddl
from metaforge.metadata.loader import MetadataLoader
from metaforge.persistence.cascade import plan_delete
from metaforge.persistence.postgresql import PostgreSQLAdapter
from metaforge.persistence.sqlite import SQLiteAdapter

_PG_URL = os.environ.get("DATABASE_URL", "")


def _id():
    return {"name": "id", "type": "id", "primaryKey": True}


def _rel(name, entity, on_delete="restrict", required=False):
    relation = {"entity": entity, "onDelete": on_delete}
    field = {"name": name, "type": "relation", "relation": relation}
    if required:
        field["validation"] = {"required": True}
    return field


def _entity(name, abbrev, *fields, plural=None):
    doc = {
        "entity": name,
        "abbreviation": abbrev,
        "displayName": name,
        "fields": [_id(), {"name": "name", "type": "name"}, *fields],
    }
    if plural:
        doc["pluralName"] = plural
    return doc


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgresql",
            marks=pytest.mark.skipif(
                not _PG_URL.startswith("postgresql"), reason="No PostgreSQL DATABASE_URL"
            ),
        ),
    ]
)
def make_db(request):
    """Build an adapter with a table per entity; Postgres gets a fresh schema."""
    opened = []

    def build(loader):
        if request.param == "sqlite":
            db = SQLiteAdapter(":memory:")
            db.connect()
        else:
            db = PostgreSQLAdapter(_PG_URL)
            db.connect()
            schema = f"mf028_{uuid.uuid4().hex[:8]}"
            db.conn.execute(f"CREATE SCHEMA {schema}")
            db.conn.execute(f"SET search_path TO {schema}")
            db.conn.commit()
            opened.append((db, schema))
        for name in loader.list_entities():
            db.initialize_entity(loader.get_entity(name))
        return db

    yield build
    for db, schema in opened:
        db.rollback()
        db.conn.execute(f"DROP SCHEMA {schema} CASCADE")
        db.conn.commit()
        db.close()


def _delete(db, loader, entity, id):
    """What the API does: handle relations, then delete the record and commit."""
    model = loader.get_entity(entity)
    errors = db.handle_delete_relations(model, id, loader)
    if errors:
        db.rollback()
        return errors
    db.delete(model, id)
    return []


def _ids(db, loader, entity):
    return {r["id"] for r in db.query(loader.get_entity(entity))["data"]}


# --- Plan -> Plan Year -> Enrollment: three levels of cascade --------------


@pytest.fixture
def plans(make_db):
    loader = MetadataLoader.from_documents(
        [
            _entity("Plan", "PLN"),
            _entity("PlanYear", "PY", _rel("planId", "Plan", "cascade")),
            _entity("Enrollment", "ENR", _rel("planYearId", "PlanYear", "cascade")),
        ]
    )
    db = make_db(loader)
    plan, year, enr = (loader.get_entity(n) for n in ("Plan", "PlanYear", "Enrollment"))
    db.create(plan, {"id": "P1", "name": "Dental"})
    db.create(plan, {"id": "P2", "name": "Vision"})
    db.create(year, {"id": "Y1", "name": "2026", "planId": "P1"})
    db.create(year, {"id": "Y2", "name": "2027", "planId": "P1"})
    db.create(year, {"id": "Y3", "name": "2026", "planId": "P2"})
    for i, y in enumerate(["Y1", "Y1", "Y2", "Y3"]):
        db.create(enr, {"id": f"E{i}", "name": f"e{i}", "planYearId": y})
    return loader, db


def test_cascade_reaches_grandchildren(plans):
    loader, db = plans
    assert _delete(db, loader, "Plan", "P1") == []
    assert _ids(db, loader, "Plan") == {"P2"}
    assert _ids(db, loader, "PlanYear") == {"Y3"}
    assert _ids(db, loader, "Enrollment") == {"E3"}


def test_restrict_on_a_grandchild_blocks_and_changes_nothing(make_db):
    docs = [
        _entity("Plan", "PLN"),
        _entity("PlanYear", "PY", _rel("planId", "Plan", "cascade")),
        _entity("Enrollment", "ENR", _rel("planYearId", "PlanYear", "cascade")),
        _entity("Claim", "CLM", _rel("enrollmentId", "Enrollment", "restrict")),
    ]
    loader = MetadataLoader.from_documents(docs)
    db = make_db(loader)
    db.create(loader.get_entity("Plan"), {"id": "P1", "name": "Dental"})
    db.create(loader.get_entity("PlanYear"), {"id": "Y1", "name": "2026", "planId": "P1"})
    db.create(loader.get_entity("Enrollment"), {"id": "E1", "name": "e", "planYearId": "Y1"})
    db.create(loader.get_entity("Claim"), {"id": "C1", "name": "c", "enrollmentId": "E1"})

    errors = _delete(db, loader, "Plan", "P1")

    assert errors == [
        "Cannot delete: 1 Claims reference Enrollments that would be deleted "
        "along with this Plan"
    ]
    # Nothing moved: the old code had already deleted the plan years by now.
    assert _ids(db, loader, "PlanYear") == {"Y1"}
    assert _ids(db, loader, "Enrollment") == {"E1"}


def test_set_null_on_a_grandchild_clears_only_survivors(make_db):
    docs = [
        _entity("Plan", "PLN"),
        _entity("PlanYear", "PY", _rel("planId", "Plan", "cascade")),
        _entity("Note", "NT", _rel("planYearId", "PlanYear", "setNull")),
    ]
    loader = MetadataLoader.from_documents(docs)
    db = make_db(loader)
    db.create(loader.get_entity("Plan"), {"id": "P1", "name": "Dental"})
    db.create(loader.get_entity("PlanYear"), {"id": "Y1", "name": "2026", "planId": "P1"})
    db.create(loader.get_entity("Note"), {"id": "N1", "name": "n", "planYearId": "Y1"})

    assert _delete(db, loader, "Plan", "P1") == []
    assert db.get(loader.get_entity("Note"), "N1")["planYearId"] is None


def test_direct_restrict_message_is_unchanged(make_db):
    loader = MetadataLoader.from_documents(
        [
            _entity("Company", "CO", plural="Companies"),
            _entity("Contact", "CT", _rel("companyId", "Company", "restrict")),
        ]
    )
    db = make_db(loader)
    db.create(loader.get_entity("Company"), {"id": "CO1", "name": "Acme"})
    db.create(loader.get_entity("Contact"), {"id": "CT1", "name": "Ann", "companyId": "CO1"})
    assert _delete(db, loader, "Company", "CO1") == [
        "Cannot delete: 1 Contacts reference this Company"
    ]


# --- InvoiceLine: a hierarchy and a reference to its own type -------------


@pytest.fixture
def invoices(make_db):
    loader = MetadataLoader.from_documents(
        [
            _entity("Invoice", "INV"),
            _entity(
                "InvoiceLine",
                "IL",
                _rel("invoiceId", "Invoice", "cascade", required=True),
                _rel("parentLineId", "InvoiceLine", "cascade"),
                _rel("creditForLineId", "InvoiceLine", "restrict"),
            ),
        ]
    )
    db = make_db(loader)
    inv, line = loader.get_entity("Invoice"), loader.get_entity("InvoiceLine")
    db.create(inv, {"id": "I1", "name": "INV-1"})
    db.create(inv, {"id": "I2", "name": "INV-2"})
    # Starter kit > Router > Antenna, Starter kit > Cable, and a loose line.
    db.create(line, {"id": "L1", "name": "Starter kit", "invoiceId": "I1"})
    db.create(line, {"id": "L2", "name": "Router", "invoiceId": "I1", "parentLineId": "L1"})
    db.create(line, {"id": "L3", "name": "Antenna", "invoiceId": "I1", "parentLineId": "L2"})
    db.create(line, {"id": "L4", "name": "Cable", "invoiceId": "I1", "parentLineId": "L1"})
    db.create(line, {"id": "L5", "name": "Shipping", "invoiceId": "I1"})
    return loader, db


def test_deleting_a_bundle_takes_every_level_below_it(invoices):
    loader, db = invoices
    assert _delete(db, loader, "InvoiceLine", "L1") == []
    assert _ids(db, loader, "InvoiceLine") == {"L5"}


def test_deleting_the_invoice_removes_the_whole_tree(invoices):
    loader, db = invoices
    assert _delete(db, loader, "Invoice", "I1") == []
    assert _ids(db, loader, "InvoiceLine") == set()
    assert _ids(db, loader, "Invoice") == {"I2"}


def test_a_reference_from_a_line_being_deleted_does_not_block(invoices):
    loader, db = invoices
    line = loader.get_entity("InvoiceLine")
    # A credit on the same invoice reverses the antenna; both go with the invoice.
    db.create(line, {"id": "L6", "name": "Credit", "invoiceId": "I1", "creditForLineId": "L3"})
    assert _delete(db, loader, "Invoice", "I1") == []
    assert _ids(db, loader, "InvoiceLine") == set()


def test_a_reference_from_another_invoice_blocks(invoices):
    loader, db = invoices
    line = loader.get_entity("InvoiceLine")
    db.create(line, {"id": "L7", "name": "Credit", "invoiceId": "I2", "creditForLineId": "L3"})

    errors = _delete(db, loader, "InvoiceLine", "L1")

    assert errors == [
        "Cannot delete: 1 InvoiceLines reference InvoiceLines that would be deleted "
        "along with this InvoiceLine"
    ]
    assert _ids(db, loader, "InvoiceLine") == {"L1", "L2", "L3", "L4", "L5", "L7"}


def test_a_loop_in_the_data_ends(make_db):
    loader = MetadataLoader.from_documents(
        [_entity("Node", "ND", _rel("parentId", "Node", "cascade"))]
    )
    db = make_db(loader)
    node = loader.get_entity("Node")
    # Bad data: A under B, B under A, and C under itself.
    db.create(node, {"id": "A", "name": "a", "parentId": "B"})
    db.create(node, {"id": "B", "name": "b", "parentId": "A"})
    db.create(node, {"id": "C", "name": "c", "parentId": "C"})

    assert _delete(db, loader, "Node", "A") == []
    assert _ids(db, loader, "Node") == {"C"}
    assert _delete(db, loader, "Node", "C") == []
    assert _ids(db, loader, "Node") == set()


def test_a_loop_across_two_types_ends(make_db):
    loader = MetadataLoader.from_documents(
        [
            _entity("Alpha", "AL", _rel("betaId", "Beta", "cascade")),
            _entity("Beta", "BE", _rel("alphaId", "Alpha", "cascade")),
        ]
    )
    db = make_db(loader)
    db.create(loader.get_entity("Alpha"), {"id": "A1", "name": "a", "betaId": "B1"})
    db.create(loader.get_entity("Beta"), {"id": "B1", "name": "b", "alphaId": "A1"})
    assert _delete(db, loader, "Alpha", "A1") == []
    assert _ids(db, loader, "Alpha") == set()
    assert _ids(db, loader, "Beta") == set()


def test_deep_and_wide_trees_are_batched(make_db):
    loader = MetadataLoader.from_documents(
        [_entity("Node", "ND", _rel("parentId", "Node", "cascade"))]
    )
    db = make_db(loader)
    node = loader.get_entity("Node")
    db.create(node, {"id": "root", "name": "root"})
    # 1,200 children (more than one IN batch), each with a grandchild.
    for i in range(1200):
        db.create(node, {"id": f"c{i}", "name": "c", "parentId": "root"})
        db.create(node, {"id": f"g{i}", "name": "g", "parentId": f"c{i}"})

    plan = plan_delete(node, "root", loader, db._select_referencing_ids)
    assert plan.errors == [] and plan.deleted_count == 2400
    assert _delete(db, loader, "Node", "root") == []
    assert _ids(db, loader, "Node") == set()


# --- A required relation to the type itself ---------------------------------


def test_loader_rejects_a_required_relation_to_itself():
    with pytest.raises(ValueError, match=r"Department\.parentId.*can't be required"):
        MetadataLoader.from_documents(
            [_entity("Department", "DEP", _rel("parentId", "Department", required=True))]
        )


def test_loader_allows_an_optional_self_relation_and_a_required_one_elsewhere():
    loader = MetadataLoader.from_documents(
        [
            _entity("Invoice", "INV"),
            _entity(
                "InvoiceLine",
                "IL",
                _rel("invoiceId", "Invoice", "cascade", required=True),
                _rel("parentLineId", "InvoiceLine", "cascade"),
            ),
        ]
    )
    assert loader.get_entity("InvoiceLine") is not None


def test_ddl_intake_keeps_a_not_null_self_key_optional():
    result = map_ddl(
        """CREATE TABLE person (
    id INT PRIMARY KEY,
    name VARCHAR(50) NOT NULL,
    reports_to_id INT NOT NULL REFERENCES person(id),
    team_id INT NOT NULL REFERENCES team(id)
);"""
    )
    fields = {f["name"]: f for f in result.documents[0]["fields"]}
    assert "validation" not in fields["reportsToId"]
    assert fields["teamId"]["validation"] == {"required": True}
    notes = {f.name: f.notes for f in result.fields}
    assert any("kept optional" in n for n in notes["reportsToId"])
    # And the draft loads.
    MetadataLoader.from_documents(result.documents)
