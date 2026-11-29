from app.db.migrate import available_migrations


def test_health(client, settings):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "db": "ok",
        "schema_version": len(available_migrations()),
    }
    assert settings.app_db_path.exists()


def test_settings_hide_worker_token(settings):
    assert "test-token" not in repr(settings)
