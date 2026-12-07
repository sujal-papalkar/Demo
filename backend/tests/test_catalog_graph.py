from nl2sql.catalog.models import Catalog, EdgeRole, Sensitivity, TableRole
from nl2sql.retrieval.graph import JoinGraph


def test_roles_are_derived_structurally(catalog):
    hubs = {t.fqn for t in catalog if t.role == TableRole.HUB}
    assert hubs == {"public.clinic_master", "public.hospital_master", "public.user_master"}
    assert catalog.get("public.disease_type_master").role == TableRole.LOOKUP
    assert catalog.get("public.severity_master").label_column == "severity_name"
    assert catalog.get("public.patient_master").role == TableRole.FACT
    assert catalog.get("public.alembic_version").role == TableRole.SYSTEM
    assert not any(t.schema == "chatbot" for t in catalog)


def test_edge_roles(catalog):
    t = catalog.get("dwc.dwc_visit_medicine")
    roles = {fk.columns[0]: fk.role for fk in t.foreign_keys}
    assert roles["clinic_id"] == EdgeRole.TENANT
    assert roles["created_by"] == EdgeRole.AUDIT
    assert roles["brand_id"] == EdgeRole.LOOKUP
    assert roles["visit_id"] == EdgeRole.ENTITY


def test_implicit_array_references_inferred(catalog):
    fks = {fk.columns[0]: fk for fk in catalog.get("rac.rac_visit_ayurvedic_diagnosis").foreign_keys}
    assert fks["avastha_id"].inferred and fks["avastha_id"].is_array
    assert fks["avastha_id"].ref_fqn == "public.avastha_master"
    pm = {fk.columns[0]: fk.ref_fqn for fk in catalog.get("public.patient_master").foreign_keys}
    assert pm["patient_status_id"] == "public.patient_status_master"
    assert pm["marital_status_id"] == "public.marital_status_master"


def test_sensitive_columns(catalog):
    assert catalog.get("public.user_master").column("password").sensitivity == Sensitivity.SECRET
    assert catalog.get("public.physician_profile").column("account_number").sensitivity == Sensitivity.SECRET
    assert catalog.get("public.patient_master").column("phone_number").sensitivity == Sensitivity.PII


def test_catalog_json_roundtrip(catalog):
    again = Catalog.from_json(catalog.to_json())
    assert again.fingerprint() == catalog.fingerprint()
    assert len(again) == len(catalog)


def test_join_paths_avoid_hubs(catalog):
    g = JoinGraph(catalog)
    path = g.shortest_path("dwc.dwc_visit_medicine", "public.medicine_brand_master")
    assert [e.condition() for e in path] == [
        "dwc.dwc_visit_medicine.brand_id = public.medicine_brand_master.id"]
    # two clinical facts connect via the visit spine, never via hospital/clinic/user hubs
    nodes, edges, skipped = g.connect(["dwc.dwc_exam_bp_pr", "rac.rac_visit_allopathy_diagnosis"])
    assert not skipped
    assert not nodes & {"public.clinic_master", "public.hospital_master", "public.user_master"}


def test_scope_hub_joins_directly(catalog):
    g = JoinGraph(catalog)
    nodes, edges, _ = g.connect(["dwc.dwc_visit_medicine", "public.clinic_master"])
    assert nodes == {"dwc.dwc_visit_medicine", "public.clinic_master"}
    assert edges[0].src_cols == ("clinic_id",)


def test_node_budget(catalog):
    g = JoinGraph(catalog)
    nodes, _, skipped = g.connect(["dwc.dwc_visit_medicine", "public.medicine_brand_master",
                                   "rac.rac_onexam_bp_pr", "public.disease_type_master"], max_nodes=2)
    assert len(nodes) <= 2 and skipped
