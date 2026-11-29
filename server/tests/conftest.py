import pytest
from fastapi.testclient import TestClient

from app.auth.passwords import hash_password
from app.config import Settings
from app.db.connection import connect
from app.db.migrate import migrate
from app.main import create_app

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PASSWORD = "correct horse battery staple"
# Cheap scrypt parameters: tests do not need a slow hash.
PASSWORD_HASH = hash_password(PASSWORD, n=2**10)


class FakeClock:
    def __init__(self, start: int = 1_800_000_000):
        self.t = start

    def __call__(self) -> int:
        return self.t

    def advance(self, seconds: int) -> None:
        self.t += seconds


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        app_db_path=tmp_path / "app" / "app.db",
        app_collection_dir=tmp_path / "app" / "collection",
        files_dir=tmp_path / "files",
        sync_base=tmp_path / "sync",
        worker_token=TOKEN,
        lease_seconds=600,
        max_attempts=3,
        app_password_hash=PASSWORD_HASH,
        session_cookie_secure=False,  # TestClient talks plain http
        extractor_enabled=False,  # tests drive app.state.extractor.process_next() by hand
        maintenance_enabled=False,
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db(settings):
    conn = connect(settings.app_db_path)
    migrate(conn)
    yield conn
    conn.close()


@pytest.fixture
def client(settings, clock):
    app = create_app(settings)
    app.state.clock = clock
    with TestClient(app) as c:
        yield c
