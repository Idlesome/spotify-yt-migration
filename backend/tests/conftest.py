import pytest


@pytest.fixture(autouse=True)
def _no_import_all_pacing(monkeypatch):
    from app.adapters import ytmusic
    from app.services import overview
    monkeypatch.setattr(overview, "_PACE_S", 0)
    monkeypatch.setattr(ytmusic, "_WRITE_PACE_S", 0)


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Never let a test touch the real data/ database (the Spotify adapter and
    status route persist rate-limit state in kv)."""
    from app import config
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "isolated_app.sqlite3")
