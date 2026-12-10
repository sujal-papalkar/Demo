"""Join routing around lists and empty tables, list-of-ids links, and the checks that look for the real
source of an empty / zero answer, a module name used as a value, and filters on near-empty columns."""
from __future__ import annotations

from nl2sql.catalog.enrich import _infer_implicit_fks
from nl2sql.catalog.models import Catalog, Column, ForeignKey, Sensitivity, Table, TableRole
from nl2sql.config import MetadataCfg, VerifyCfg
from nl2sql.execution.executor import QueryResult
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.pipeline.verify import ResultVerifier
from nl2sql.retrieval.graph import JoinGraph
from nl2sql.safety.policy import UserContext

ADMIN = UserContext("a", roles=frozenset({"admin"}))


def _t(fqn, cols, role=TableRole.FACT, fks=(), rows=10, arrays=()):
    schema, name = fqn.split(".")
    columns = [Column(c, "integer[]" if c in arrays else ("integer" if c == "id" or c.endswith("_id") else "text"),
                      pk=c == "id", is_array=c in arrays, sensitivity=Sensitivity.NONE) for c in cols]
    return Table(schema, name, columns, primary_key=["id"] if "id" in cols else [],
                 foreign_keys=[ForeignKey([c], r.split(".")[0], r.split(".")[1], ["id"], f"fk_{c}") for c, r in fks],
                 role=role, row_estimate=rows, rows_counted=True)


def _cat(*tabs):
    return Catalog({t.fqn: t for t in tabs})


def test_a_list_is_never_a_bridge_between_two_records():
    # vitals and the DWC temperature table share only the 'site' list; vitals reaches the patient
    # through visits (a longer path). The path must not go vitals -> site list -> dwc table -> patient.
    cat = _cat(
        _t("public.site_master", ["id", "name"], TableRole.LOOKUP),
        _t("public.patient_master", ["id"]),
        _t("rac.visit", ["id", "patient_id", "a_id"], fks=[("a_id", "rac.a"), ("patient_id", "rac.b")]),
        _t("rac.a", ["id"]), _t("rac.b", ["id", "c_id"], fks=[("c_id", "rac.c")]),
        _t("rac.c", ["id", "patient_id"], fks=[("patient_id", "public.patient_master")]),
        _t("rac.vitals", ["id", "visit_id", "site_id"], fks=[("visit_id", "rac.visit"), ("site_id", "public.site_master")]),
        _t("dwc.temp", ["id", "patient_id", "site_id"],
           fks=[("patient_id", "public.patient_master"), ("site_id", "public.site_master")]),
    )
    nodes, edges, skipped = JoinGraph(cat).connect(["rac.vitals", "public.site_master", "public.patient_master"])
    assert "dwc.temp" not in nodes and "rac.visit" in nodes and not skipped
    nodes, _, skipped = JoinGraph(cat).connect(["public.site_master", "dwc.temp"])   # a list's own label join
    assert nodes == {"public.site_master", "dwc.temp"} and not skipped


def test_list_of_ids_links_pick_the_exact_name_and_skip_loose_ones():
    cat = _cat(
        _t("public.symptom_master", ["id", "name"], TableRole.LOOKUP),
        _t("public.symptom_type_master", ["id", "name"], TableRole.LOOKUP),
        _t("public.disease_type_master", ["id", "name"], TableRole.LOOKUP),
        _t("public.slr_test_result_master", ["id", "name"], TableRole.LOOKUP),
        _t("public.questionnaire_mapping", ["id", "symptom_ids", "disease_type_ids", "test_master_id"],
           arrays=("symptom_ids", "disease_type_ids")),
    )
    _infer_implicit_fks(cat, MetadataCfg())
    links = {fk.columns[0]: (fk.ref_fqn, fk.is_array) for fk in cat.tables["public.questionnaire_mapping"].foreign_keys}
    assert links["symptom_ids"] == ("public.symptom_master", True)
    assert links["disease_type_ids"] == ("public.disease_type_master", True)
    assert "test_master_id" not in links                  # 'slr test result' is not 'test'


class Probe:
    """Answers every count probe with `n`."""
    def __init__(self, n): self.n, self.sql = n, []
    def run(self, sql, max_rows):
        self.sql.append(sql)
        return QueryResult(["n"], [[self.n]], False, 1.0)
    def explain_cost(self, sql): return 1.0


class PassValidator:
    def validate(self, sql, user, max_rows=None):
        return type("V", (), {"sql": sql})()


def test_empty_table_points_to_tables_with_data_using_the_same_lists():
    cat = _cat(
        _t("public.jivha_master", ["id", "name"], TableRole.LOOKUP),
        _t("public.clinic_master", ["id", "clinic_name"], TableRole.HUB),
        _t("public.patient_master", ["id"], rows=50),
        _t("dwc.dwc_visit", ["id", "patient_id"], rows=0, fks=[("patient_id", "public.patient_master")]),
        _t("rac.rac_visit", ["id", "patient_id"], rows=90, fks=[("patient_id", "public.patient_master")]),
        _t("dwc.dwc_exam_ayurvedic", ["id", "visit_id", "jivha_id", "clinic_id"], rows=0,
           fks=[("visit_id", "dwc.dwc_visit"), ("jivha_id", "public.jivha_master"), ("clinic_id", "public.clinic_master")]),
        _t("rac.rac_onexam_ayurvedic", ["id", "visit_id", "jivha_id"], rows=500,
           fks=[("visit_id", "rac.rac_visit"), ("jivha_id", "public.jivha_master")]),
        _t("rac.rac_onexam_vitals", ["id", "visit_id", "clinic_id"], rows=500,
           fks=[("visit_id", "rac.rac_visit"), ("clinic_id", "public.clinic_master")]),
        _t("public.jivha_report_mapping", ["id", "jivha_id"], rows=40, fks=[("jivha_id", "public.jivha_master")]),
    )
    v = ResultVerifier(cat, type("R", (), {"concepts": None})(), VerifyCfg())
    sql = ("SELECT j.name, COUNT(*) FROM dwc.dwc_exam_ayurvedic e JOIN public.jivha_master j ON j.id = e.jivha_id "
           "GROUP BY j.name")
    lines, tables = v.empty_table_leads(sql)
    # not the table sharing only the clinic, nor set-up data that is about no patient
    assert tables == ["rac.rac_onexam_ayurvedic"] and "holds no rows" in lines[0]
    cat.tables["dwc.dwc_exam_ayurvedic"].row_estimate = 3
    assert v.empty_table_leads(sql) == ([], [])


def test_filters_on_near_empty_columns_are_flagged():
    cat = _cat(_t("public.patient_master", ["id", "blood_group", "rh_factor"], rows=1000))
    cat.tables["public.patient_master"].column("rh_factor").null_frac = 0.999
    cat.tables["public.patient_master"].column("blood_group").null_frac = 0.0
    v = ResultVerifier(cat, None, VerifyCfg())
    out = v.sparse_filters("SELECT COUNT(*) FROM public.patient_master p WHERE p.blood_group = 'O-' "
                           "AND p.rh_factor = 'Negative'")
    assert len(out) == 1 and "rh_factor" in out[0] and "100%" in out[0]


def _module_setup(n):
    cat = _cat(
        _t("public.clinic_master", ["id", "clinic_name"], TableRole.HUB),
        _t("public.visit_mode_master", ["id", "name", "clinic_id"], TableRole.LOOKUP,
           fks=[("clinic_id", "public.clinic_master")]),
        _t("rac.rac_visit_master", ["id", "clinic_id", "visit_date", "is_active"], rows=100,
           fks=[("clinic_id", "public.clinic_master")]),
    )
    values = type("V", (), {"by_token": {"rac": [0]},
                            "entries": [("public.clinic_master", "clinic_name", "RAC", ("rac",))],
                            "is_schema_word": staticmethod(lambda w: w == "rac")})()
    ex = Probe(n)
    return ResultVerifier(cat, type("R", (), {"values": values})(), VerifyCfg(), PassValidator(), ex), ex


def test_module_name_that_is_a_stored_value_must_filter_when_other_values_exist():
    q = "When was the most recent RAC visit?"
    v, ex = _module_setup(1)
    issue = v.module_values("SELECT MAX(v.visit_date) FROM rac.rac_visit_master v WHERE v.is_active = true", q, ADMIN)
    assert issue and "'RAC'" in issue.message and issue.add_tables == ["public.clinic_master"]
    assert all("visit_mode_master" not in s for s in ex.sql)          # lists are never probed
    joined = ("SELECT MAX(v.visit_date) FROM rac.rac_visit_master v JOIN public.clinic_master c ON c.id = v.clinic_id "
              "WHERE c.clinic_name = 'RAC'")
    assert v.module_values(joined, q, ADMIN) is None                  # already filtered
    assert v.module_values("SELECT MAX(v.visit_date) FROM rac.rac_visit_master v WHERE v.clinic_id = 2", q, ADMIN) is None
    v, _ = _module_setup(0)                                           # the table holds only RAC rows
    assert v.module_values("SELECT MAX(v.visit_date) FROM rac.rac_visit_master v", q, ADMIN) is None


def test_unanswerable_probes_notes_of_related_tables_for_the_question_words():
    from nl2sql.retrieval.index import ValueHit
    cat = _cat(
        _t("public.panchakarma_procedure_master", ["id", "name"], TableRole.LOOKUP),
        _t("public.patient_panchakarma_referral_master", ["id", "patient_id", "remarks", "is_active"], rows=20),
        _t("public.patient_conversion_master", ["id", "patient_id", "remarks", "is_active"], rows=20),
    )
    values = type("V", (), {"is_schema_word": staticmethod(lambda w: False)})()
    ex = Probe(4)
    v = ResultVerifier(cat, type("R", (), {"values": values})(), VerifyCfg(), PassValidator(), ex)
    hit = ValueHit("public.panchakarma_procedure_master", "name", "Shirodhara (oil therapy)", 0.45, ("shirodhara",))
    issue = v.unanswerable_text_leads("Which patients were referred for Shirodhara?", [hit],
                                      ["public.patient_panchakarma_referral_master"], ADMIN)
    assert issue and issue.add_tables == ["public.patient_panchakarma_referral_master"]
    assert not any("conversion" in s for s in ex.sql)                 # other subject: never probed
    assert v.unanswerable_text_leads("q", [], ["public.patient_panchakarma_referral_master"], ADMIN) is None


def test_a_count_of_zero_is_treated_like_an_empty_answer():
    z = NL2SQLPipeline._all_zero
    assert z(QueryResult(["n"], [[0]], False, 1.0)) and z(QueryResult(["a", "b"], [[0, 0.0]], False, 1.0))
    assert not z(QueryResult(["n"], [[3]], False, 1.0))
    assert not z(QueryResult(["name"], [["x"]], False, 1.0))
    assert not z(QueryResult(["n"], [[0], [0]], False, 1.0))
