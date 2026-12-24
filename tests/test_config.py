import os

from app.config import load_local_env, load_settings


def test_status_refresh_timeout_defaults_to_100_seconds(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("STATUS_REFRESH_TIMEOUT_SECONDS", raising=False)

    assert load_settings().status_refresh_timeout_seconds == 100


def test_load_local_env_sets_missing_values(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("TEST_POWER_BACKEND_VALUE=hello\n", encoding="utf-8")
    monkeypatch.delenv("TEST_POWER_BACKEND_VALUE", raising=False)

    load_local_env(str(env_file))

    assert os.environ["TEST_POWER_BACKEND_VALUE"] == "hello"


def test_load_local_env_keeps_existing_values(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("TEST_POWER_BACKEND_VALUE=from_file\n", encoding="utf-8")
    monkeypatch.setenv("TEST_POWER_BACKEND_VALUE", "from_system")

    load_local_env(str(env_file))

    assert os.environ["TEST_POWER_BACKEND_VALUE"] == "from_system"
