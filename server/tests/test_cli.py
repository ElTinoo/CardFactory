import json
from pathlib import Path

import pytest

from app import cli, queue
from app.config import get_settings
from app.db.connection import connect

DEMO = Path(__file__).parents[1] / "examples" / "generate_demo.json"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    monkeypatch.setenv("APP_DB_PATH", str(path))
    get_settings.cache_clear()
    yield path
    get_settings.cache_clear()


def test_enqueue_demo_then_show(db_path, capsys):
    assert cli.main(["enqueue", "--model", "qwen3.8:latest", "--request", str(DEMO)]) == 0
    job_id = int(capsys.readouterr().out)
    conn = connect(db_path)
    queue.lease(conn, kinds=["generate"], models=None, max_jobs=1, now=0, lease_seconds=60, max_attempts=3)
    queue.complete(conn, job_id, {"message": {"content": '{"cards": []}'}, "eval_count": 5}, now=1)

    assert cli.main(["show", str(job_id)]) == 0
    out = capsys.readouterr().out
    assert "status   done (attempts 1)" in out
    assert '{"cards": []}' in out

    assert cli.main(["jobs"]) == 0
    assert "done" in capsys.readouterr().out


def test_enqueue_rejects_invalid_request(db_path, tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"messages": [{"role": "user", "content": "x"}]}))  # no num_ctx
    assert cli.main(["enqueue", "--model", "m", "--request", str(bad)]) == 1
    assert "num_ctx" in capsys.readouterr().err


def test_show_unknown_job(db_path, capsys):
    assert cli.main(["show", "42"]) == 1
