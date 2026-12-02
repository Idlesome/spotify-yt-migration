import pytest

from app import config
from app.adapters import ytmusic as ym
from app.routers import auth, correct, imports, playlists, verify


def test_routers_share_one_adapter():
    objs = {m._get_ytmusic() for m in (auth, correct, imports, playlists, verify)}
    assert len(objs) == 1
    assert objs.pop() is ym.get_adapter()


def test_reconnect_seen_by_other_router(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "YTMUSIC_AUTH_PATH", tmp_path / "a.json")
    monkeypatch.setattr(ym, "ytmusicapi_setup", lambda filepath, headers_raw: open(filepath, "w").write(headers_raw))
    monkeypatch.setattr(ym, "YTMusic", lambda **kw: object())
    monkeypatch.setattr(ym, "_TimeoutSession", lambda *a, **k: None)
    monkeypatch.setattr(ym, "current_block", lambda: None)
    auth._get_ytmusic().setup_with_headers("one")
    c1 = imports._get_ytmusic()._get_client()
    auth._get_ytmusic().setup_with_headers("two-longer")
    c2 = imports._get_ytmusic()._get_client()
    assert c1 is not c2


def test_auth_file_change_rebuilds_client(monkeypatch, tmp_path):
    p = tmp_path / "a.json"
    p.write_text("x")
    monkeypatch.setattr(config, "YTMUSIC_AUTH_PATH", p)
    monkeypatch.setattr(ym, "YTMusic", lambda **kw: object())
    monkeypatch.setattr(ym, "_TimeoutSession", lambda *a, **k: None)
    monkeypatch.setattr(ym, "current_block", lambda: None)
    a = ym.YTMusicAdapter()
    c1 = a._get_client()
    assert a._get_client() is c1
    p.write_text("changed!")
    c2 = a._get_client()
    assert c2 is not c1
    p.unlink()
    with pytest.raises(RuntimeError, match="not connected"):
        a._get_client()


class _Ytm:
    def __init__(self, signed_in):
        self.signed_in = signed_in

    def get_playlist(self, *a, **k):
        raise KeyError("x")

    def get_account_info(self):
        if not self.signed_in:
            raise KeyError("activeAccountHeaderRenderer")
        return {"accountName": "Me"}


def _adapter(ytm):
    a = ym.YTMusicAdapter()
    a._client = ytm
    return a


def test_keyerror_signed_out_is_auth_error():
    with pytest.raises(ym.YTMusicAuthError):
        _adapter(_Ytm(False)).playlist_items("PL1")


def test_keyerror_signed_in_keeps_original_error():
    with pytest.raises(RuntimeError, match="KeyError") as ei:
        _adapter(_Ytm(True)).playlist_items("PL1")
    assert not isinstance(ei.value, ym.YTMusicAuthError)
