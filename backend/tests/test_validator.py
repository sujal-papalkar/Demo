import pytest

from nl2sql.safety.policy import UserContext
from nl2sql.safety.validator import ValidationError

SCOPED = UserContext("u", clinic_ids=(3, 7))
ADMIN = UserContext("a", roles=frozenset({"admin"}))
PII = UserContext("p", roles=frozenset({"pii_viewer"}), clinic_ids=(3,))


@pytest.mark.parametrize("sql,kind", [
    ("DELETE FROM patient_master", "not_read_only"),
    ("UPDATE patient_master SET gender = 'x'", "not_read_only"),
    ("DROP TABLE patient_master", "not_read_only"),
    ("SELECT 1; DROP TABLE x", "multiple_statements"),
    ("WITH x AS (DELETE FROM patient_master RETURNING *) SELECT * FROM x", "not_read_only"),
    ("SELECT id INTO t2 FROM patient_master", "not_read_only"),
    ("SELECT id FROM patient_master FOR UPDATE", "not_read_only"),
    ("SELECT pg_sleep(5)", "forbidden_function"),
    ("SELECT pg_read_file('/etc/passwd')", "forbidden_function"),
    ("SELECT * FROM pg_catalog.pg_user", "forbidden_table"),
    ("SELECT * FROM information_schema.tables", "forbidden_table"),
    ("SELECT * FROM alembic_version", "forbidden_table"),
    ("SELECT password FROM user_master", "sensitive_column"),
    ("SELECT * FROM user_master", "sensitive_column"),
    ("SELECT first_name FROM patient_master", "pii_column"),
    ("SELECT nonexistent FROM patient_master", "unknown_column"),
    ("SELECT * FROM patient_mastr", "unknown_table"),
    ("SELEC id FROM patient_master", "syntax"),
])
def test_rejections(validator, sql, kind):
    with pytest.raises(ValidationError) as e:
        validator.validate(sql, SCOPED)
    assert e.value.kind == kind


def test_hints_for_hallucinated_column(validator):
    with pytest.raises(ValidationError) as e:
        validator.validate("SELECT s.name FROM public.sleep_type_master s", SCOPED)
    assert "sleep_type_name" in e.value.for_llm()


def test_pii_allowed_in_filters_and_for_privileged_roles(validator):
    validator.validate("SELECT COUNT(*) FROM patient_master p WHERE p.phone_number IS NULL", SCOPED)
    validator.validate("SELECT COUNT(phone_number) FROM patient_master", SCOPED)
    validator.validate("SELECT p.first_name FROM patient_master p", PII)


def test_tenant_filter_injection(validator):
    vq = validator.validate(
        "SELECT c.clinic_name, COUNT(*) FROM patient_master p JOIN clinic_master c ON c.id = p.clinic_id "
        "GROUP BY c.clinic_name", SCOPED)
    sql = " ".join(vq.sql.split())
    assert "p.clinic_id IN (3, 7)" in sql            # FROM table -> WHERE
    assert "c.id IN (3, 7)" in sql                   # joined hub -> ON (keeps LEFT JOIN semantics)
    assert set(vq.tenant_filtered) == {"public.patient_master", "public.clinic_master"}


def test_tenant_filter_in_subqueries_and_ctes(validator):
    vq = validator.validate(
        "WITH v AS (SELECT patient_id, COUNT(*) c FROM rac.rac_visit_master GROUP BY patient_id) "
        "SELECT AVG(c) FROM v WHERE patient_id IN (SELECT id FROM patient_master)", SCOPED)
    sql = " ".join(vq.sql.split())
    assert sql.count("IN (3, 7)") == 2


def test_lookups_not_tenant_filtered_and_admin_unscoped(validator):
    vq = validator.validate("SELECT name FROM public.disease_type_master", SCOPED)
    assert vq.tenant_filtered == []
    vq = validator.validate("SELECT COUNT(*) FROM patient_master", ADMIN)
    assert vq.tenant_filtered == []


def test_empty_scope_fails_closed(validator):
    vq = validator.validate("SELECT COUNT(*) FROM patient_master",
                            UserContext("x", clinic_ids=(), hospital_ids=()))
    assert "FALSE" in vq.sql.upper()


def test_limit_enforced(validator):
    assert validator.validate("SELECT id FROM patient_master", ADMIN).limit_applied == 1000
    assert validator.validate("SELECT id FROM patient_master LIMIT 50000", ADMIN).limit_applied == 1000
    assert validator.validate("SELECT id FROM patient_master LIMIT 10", ADMIN).limit_applied is None


def test_array_membership_and_unqualified_names(validator):
    vq = validator.validate(
        "SELECT a.name, COUNT(*) FROM rac_visit_ayurvedic_diagnosis d "
        "JOIN avastha_master a ON a.id = ANY(d.avastha_id) GROUP BY a.name", ADMIN)
    assert "rac.rac_visit_ayurvedic_diagnosis" in vq.tables
    assert "ANY(" in vq.sql.replace(" ", "").replace("\n", "") or "ANY (" in vq.sql


def test_output_names_are_readable(validator):
    vq = validator.validate("SELECT COUNT(*) FROM patient_master", ADMIN)
    assert "_col_" not in vq.sql


def test_value_warning(settings, catalog):
    from nl2sql.safety.validator import SQLValidator
    v = SQLValidator(catalog, settings.security, settings.database.schemas,
                     value_lookup=lambda f, c: ["Diabetes Mellitus"] if c == "name" else None)
    vq = v.validate("SELECT COUNT(*) FROM disease_type_master d WHERE d.name = 'diabetis'", ADMIN)
    assert vq.warnings and "Diabetes Mellitus" in vq.warnings[0]


@pytest.mark.parametrize("order", ["2 DESC", "COUNT(*) DESC"])
def test_order_by_unnamed_output_column_survives_rewrite(validator, catalog, order):
    """qualify() names unnamed outputs _col_N; the ORDER BY must not keep pointing at that name."""
    from nl2sql.catalog.models import TableRole
    t = next(t for t in catalog if t.role == TableRole.LOOKUP and t.label_column)
    sql = validator.validate(f"SELECT x.{t.label_column}, COUNT(*) FROM {t.fqn} x GROUP BY 1 ORDER BY {order}", ADMIN).sql
    assert "_col_" not in sql
    assert "ORDER BY\n  COUNT(*) DESC" in sql or "ORDER BY COUNT(*) DESC" in sql
