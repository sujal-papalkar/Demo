"""Person names in questions, label choice, empty-table leads, per-group count and id-only checks."""
from __future__ import annotations

from nl2sql.catalog.models import Catalog, Column, ForeignKey, Sensitivity, Table, TableRole
from nl2sql.config import VerifyCfg
from nl2sql.execution.executor import QueryResult
from nl2sql.pipeline.verify import ResultVerifier
from nl2sql.retrieval.index import NameIndex
from nl2sql.safety.policy import UserContext

ADMIN = UserContext("a", roles=frozenset({"admin"}))
PEOPLE = [("Kavita", "Ramesh", "More"), ("Pooja", None, "Shinde"), ("Anil", None, "Joshi")]
STAFF = [("Dr. Arvind", "Sharma"), ("Pooja", "Deshmukh")]


def names():
    def fetch(sql):
        return [list(r) for r in (PEOPLE if "patient" in sql else STAFF)]
    return NameIndex([("public.patient_master", ["first_name", "middle_name", "last_name"]),
                      ("public.user_master", ["first_name", "last_name"])], fetch)


def test_full_names_possessives_and_titles_are_found_with_stored_spelling():
    n = names()
    hits = n.search("What is kavita more's agni vikriti?")
    assert {(h.table, h.column, h.value) for h in hits} == {
        ("public.patient_master", "first_name", "Kavita"), ("public.patient_master", "last_name", "More")}
    staff = n.search("Which patients are assigned to Dr. Arvind Sharma?")
    assert {h.table for h in staff} == {"public.user_master"} and all(h.score == 1.0 for h in staff)


def test_common_words_and_covered_first_names_do_not_match():
    n = names()
    assert n.search("how many more patients live in Pune") == []      # lower-case 'more' alone
    hits = n.search("Pooja Shinde medicines")                          # not the staff member Pooja
    assert {h.table for h in hits} == {"public.patient_master"}
    one = n.search("Show Anil's visits")                               # capitalised first name alone
    assert [(h.column, h.score) for h in one] == [("first_name", 0.9)]
    assert n.search("show anil's visits") == []


def _t(schema, name, cols, role=TableRole.FACT, label=None, fks=(), rows=None):
    t = Table(schema, name, [Column(c, "text" if c not in ("id", "patient_id", "clinic_id") else "integer",
                                    sensitivity=Sensitivity.NONE) for c in cols],
              foreign_keys=list(fks), role=role, label_column=label, row_estimate=rows,
              rows_counted=rows is not None)
    return t


def test_id_check_suggests_a_short_name_column_over_a_description_label():
    role = _t("public", "role_master", ["id", "role_name", "description"], TableRole.LOOKUP, label="description")
    m = _t("public", "user_role_mapping", ["id", "role_id"],
           fks=[ForeignKey(["role_id"], "public", "role_master", ["id"], "fk")])
    v = ResultVerifier(Catalog({t.fqn: t for t in (role, m)}), None, VerifyCfg())
    issue = v.id_without_label("SELECT m.role_id, COUNT(*) FROM public.user_role_mapping m GROUP BY m.role_id")
    assert issue and "public.role_master.role_name" in issue.message


class Counts:
    def __init__(self, n): self.n, self.sql = n, []
    def run(self, sql, max_rows):
        self.sql.append(sql)
        return QueryResult(["n"], [[self.n if "ILIKE" in sql else 0]], False, 1.0)
    def explain_cost(self, sql): return 1.0


class PassValidator:
    def validate(self, sql, user, max_rows=None):
        return type("V", (), {"sql": sql})()


def _leads_catalog():
    tabs = [
        _t("dwc", "dwc_baseline_panchakarma_history", ["id", "patient_id", "procedure_id", "is_active"], rows=0),
        _t("public", "patient_panchakarma_referral_master", ["id", "patient_id", "remarks", "is_active"], rows=20),
        _t("public", "patient_conversion_probability_master", ["id", "patient_id", "reason", "is_active"], rows=20),
    ]
    return Catalog({t.fqn: t for t in tabs})


def test_empty_tables_lead_to_notes_of_the_same_subject_only():
    cat = _leads_catalog()
    ex = Counts(4)
    v = ResultVerifier(cat, None, VerifyCfg(), PassValidator(), ex)
    sql = ("SELECT h.patient_id FROM dwc.dwc_baseline_panchakarma_history h "
           "WHERE h.procedure_id IN (SELECT 1 WHERE 'Shirodhara (oil therapy)' <> '')")
    msg, tables = v.text_leads(sql, ADMIN)
    assert tables == ["public.patient_panchakarma_referral_master"] and "'shirodhara'" in msg[0]
    assert not any("conversion" in s for s in ex.sql)                 # other subject: never probed
    cat.tables["dwc.dwc_baseline_panchakarma_history"].row_estimate = 5  # has data: no lead at all
    assert v.text_leads(sql, ADMIN) == ([], [])


def test_grouped_count_and_id_without_label_checks():
    clinic = _t("public", "clinic_master", ["id", "clinic_name"], TableRole.HUB, label="clinic_name")
    q = _t("public", "questionnaire_master", ["id", "clinic_id", "status"],
           fks=[ForeignKey(["clinic_id"], "public", "clinic_master", ["id"], "fk")])
    cat = Catalog({t.fqn: t for t in (clinic, q)})
    v = ResultVerifier(cat, None, VerifyCfg())
    assert v.grouped_count("SELECT COUNT(*) FROM public.questionnaire_master x GROUP BY x.clinic_id HAVING COUNT(*) > 1")
    assert v.grouped_count("SELECT x.clinic_id, COUNT(*) FROM public.questionnaire_master x GROUP BY x.clinic_id") is None
    assert v.grouped_count("SELECT COUNT(*) FROM public.questionnaire_master x") is None
    issue = v.id_without_label("SELECT q.clinic_id, COUNT(*) FROM public.questionnaire_master q GROUP BY q.clinic_id")
    assert issue and "public.clinic_master.clinic_name" in issue.message
    assert v.id_without_label("SELECT c.clinic_name, COUNT(*) FROM public.questionnaire_master q "
                              "JOIN public.clinic_master c ON c.id = q.clinic_id GROUP BY c.clinic_name") is None


def test_other_sources_ignores_tables_that_hold_no_rows():
    from nl2sql.retrieval.index import ValueHit
    lk = _t("public", "comorbidity_master", ["id", "name"], TableRole.LOOKUP, label="name")
    base = _t("dwc", "dwc_baseline_comorbidities", ["id", "patient_id", "comorbidity_id"], rows=5,
              fks=[ForeignKey(["comorbidity_id"], "public", "comorbidity_master", ["id"], "fk1")])
    visit = _t("dwc", "dwc_visit_comorbidity", ["id", "patient_id", "comorbidity_id"], rows=0,
               fks=[ForeignKey(["comorbidity_id"], "public", "comorbidity_master", ["id"], "fk2")])
    cat = Catalog({t.fqn: t for t in (lk, base, visit)})
    values = type("V", (), {"is_schema_word": staticmethod(lambda w: False)})()
    v = ResultVerifier(cat, type("R", (), {"values": values})(), VerifyCfg())
    users = {"public.comorbidity_master": ["dwc.dwc_baseline_comorbidities", "dwc.dwc_visit_comorbidity"]}
    v._users = lambda table, question="": users.get(table, [])
    v._siblings = lambda t, read: True
    hit = ValueHit("public.comorbidity_master", "name", "Essential Hypertension", 1.0, ["hypertension"], "lexical")
    sql = ("SELECT b.patient_id FROM dwc.dwc_baseline_comorbidities b JOIN public.comorbidity_master c "
           "ON c.id = b.comorbidity_id WHERE c.name = 'Essential Hypertension'")
    assert v.other_sources(sql, [hit], "patients with hypertension") is None    # visit table is empty
    visit.row_estimate = 3
    issue = v.other_sources(sql, [hit], "patients with hypertension")
    assert issue and "dwc.dwc_visit_comorbidity" in issue.message
