from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import main as app_main
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.services import stream_state
from app.services.stream_notify import stream_change_notifier


@pytest.fixture()
def testing_session_local(tmp_path):
    db_file = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    yield TestingSessionLocal

    Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def db_session(testing_session_local) -> Generator[Session, None, None]:
    db = testing_session_local()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def stream_state_db(monkeypatch, testing_session_local):
    """Route stream_state's default session factory at the per-test SQLite DB."""
    monkeypatch.setattr(stream_state, "SessionLocal", testing_session_local)
    return testing_session_local


@pytest.fixture()
def client(monkeypatch, testing_session_local, stream_state_db) -> Generator[TestClient, None, None]:

    def override_get_db() -> Generator[Session, None, None]:
        db = testing_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    # main.py captures SessionLocal at import time; the lifespan's superuser
    # bootstrap must run against the per-test SQLite DB, not real Postgres.
    monkeypatch.setattr(app_main, "SessionLocal", testing_session_local)
    # The lifespan bootstrap creates a "public" repository; tests seed their
    # own fixtures, so skip the bootstrap instead of colliding with it.
    monkeypatch.setattr(app_main, "ensure_superuser_exists", lambda db: None)
    # Never open a LISTEN connection to the real Postgres from tests.
    monkeypatch.setattr(stream_change_notifier, "start", lambda: None)

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides.clear()
