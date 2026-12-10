import os
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("NL2SQL_SKIP_DOTENV", "1")    # tests never read a developer's backend/.env
os.environ.setdefault("NL2SQL_OBSERVABILITY__LOG_DIR", tempfile.mkdtemp(prefix="nl2sql-test-logs-"))

from nl2sql.catalog.store import build_catalog, load_catalog, save_catalog
from nl2sql.config import load_settings
from nl2sql.factory import build_retriever
from nl2sql.safety.validator import SQLValidator

ROOT = Path(__file__).resolve().parent.parent
ERD = os.environ.get("NL2SQL_TEST_ERD", str(Path.home() / "Downloads" / "RasayuERD.pgerd"))


@pytest.fixture(scope="session")
def settings():
    s = load_settings(ROOT / "config" / "settings.yaml")
    s.understand.enabled = False      # fake LLMs answer only the stages a test sets up (see test_phases)
    s.retrieval.semantic_values = False   # no embedding API in tests; tests pass a fake index
    return s


@pytest.fixture(scope="session")
def catalog(settings):
    snap = settings.path(settings.metadata.catalog_path)
    if not snap.exists():
        if not Path(ERD).exists():
            pytest.skip("no catalog snapshot and no ERD file")
        save_catalog(build_catalog(settings, pgerd=ERD), snap)
    return load_catalog(settings)


@pytest.fixture(scope="session")
def retriever(settings, catalog):
    return build_retriever(settings, catalog)


@pytest.fixture(scope="session")
def validator(settings, catalog):
    return SQLValidator(catalog, settings.security, settings.database.schemas,
                        settings.database.default_search_path)


@pytest.fixture(autouse=True)
def _every_role_may_use_the_chatbot(monkeypatch):
    """Tests check clinic scope and personal data for any role; the role gate (auth.allowed_roles)
    has its own test."""
    from nl2sql.api.app import get_settings
    monkeypatch.setattr(get_settings().auth, "allowed_roles", [])
