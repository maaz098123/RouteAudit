"""
Shared test setup. pytest loads this before any test file, so it runs before proxy.main is imported.
"""

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))  # report.py imports pricing

from proxy import db  # noqa: E402

# main.py refuses to start without a key. Offline tests never send it anywhere (live tests patch in the real one).
os.environ.setdefault("ROUTER_API_KEY", "test-key")
# main.py runs init_db() on import: point it at a throwaway file, never the real routeaudit.db.
db.DB_PATH = os.path.join(tempfile.mkdtemp(), "import.db")


@pytest.fixture
def client(tmp_path, monkeypatch):
    """The real proxy app (startup/shutdown included), logging to a fresh temp database."""
    from fastapi.testclient import TestClient

    from proxy import main

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    db.init_db()
    with TestClient(main.app) as test_client:
        yield test_client
