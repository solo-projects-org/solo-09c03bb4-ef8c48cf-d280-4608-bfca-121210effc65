"""Tests run against an in-process FastAPI app backed by a temporary SQLite file."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.db import Store
from app.main import create_app


@pytest.fixture()
def store(tmp_path):
    store = Store(str(tmp_path / "trial.db"))
    yield store
    store.close()


@pytest.fixture()
def client(store):
    with TestClient(create_app(store)) as client:
        yield client


@pytest.fixture()
def store_app(store):
    """A separate app over the same store, for tests that need one client
    that raises and one that turns exceptions into 500 responses."""
    with TestClient(create_app(store), raise_server_exceptions=False) as client:
        yield client
