import asyncio

from denuvowatch import sabby_keys
from denuvowatch.sabby_keys import (
    SabbyCoreKeySource,
    key_source_group,
    key_source_label,
    normalize_depot_keys,
    redact_secrets,
    sync_app_depot_keys,
)
from denuvowatch.steam_bridge import SteamBridge

KEY_A = "a" * 64
KEY_B = "b" * 64


class _FakeCog:
    def __init__(self, keys=None, method=True):
        if method:
            self.fetch_depot_keys = self._fetch
        self._keys = keys if keys is not None else {3717071: KEY_A}

    async def _fetch(self, app_id, session=None):
        return self._keys


class _FakeBot:
    def __init__(self, cog=None):
        self._cog = cog

    def get_cog(self, name):
        return self._cog if name == "SabbyCore" else None


class _FakeSteam:
    def __init__(self, known=None, save_result=None):
        self.known = known or {}
        self.save_result = save_result or {
            "ok": True,
            "saved": 1,
            "added": 1,
            "replaced": 0,
            "unchanged": 0,
        }
        self.status_calls = []
        self.saved = []
        self.saved_sources = []

    async def keys_status(self, depot_ids):
        ids = [str(d) for d in depot_ids]
        self.status_calls.append(ids)
        return {d: bool(self.known.get(d, False)) for d in ids}

    async def set_depot_keys(self, keys, source=None):
        self.saved.append(dict(keys))
        self.saved_sources.append(source)
        for depot in keys:
            self.known[depot] = True
        return dict(self.save_result)


class _FakeSource:
    def __init__(self, keys=None, note="SabbyCore Sigma/Hubcap"):
        self.keys = keys or {}
        self.note = note
        self.calls = []

    async def fetch(self, appid):
        self.calls.append(appid)
        return dict(self.keys), self.note


class _FakeResp:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        return {
            "ok": True,
            "saved": 2,
            "added": 2,
            "replaced": 0,
            "unchanged": 0,
            "sources": ["depotkeys.local.json"],
        }


class _FakeSession:
    def __init__(self):
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return _FakeResp()


def test_normalize_depot_keys_filters_invalid_and_lowercases():
    keys = normalize_depot_keys(
        {
            3717071: KEY_A.upper(),
            "3717072": KEY_B,
            "bad": KEY_A,
            "3717073": "not-a-key",
            "3717074": "a" * 63,
        }
    )
    assert keys == {"3717071": KEY_A, "3717072": KEY_B}
    assert normalize_depot_keys(None) == {}
    assert normalize_depot_keys(["x"]) == {}


def test_redact_secrets_masks_hosts_and_hex_tokens():
    text = redact_secrets(f"connect https://203.0.113.10:5001 failed key={KEY_A}")
    assert "203.0.113.10" not in text
    assert KEY_A not in text
    assert "[host]" in text
    assert "[redacted]" in text


def test_sabby_source_uses_cog_method_and_normalizes():
    cog = _FakeCog(keys={3717071: KEY_A.upper(), "3717072": KEY_B, "x": KEY_A})
    source = SabbyCoreKeySource(_FakeBot(cog))
    keys, note = asyncio.run(source.fetch(3717071))
    assert keys == {"3717071": KEY_A, "3717072": KEY_B}
    assert "2 keys" in note


def test_sabby_source_handles_missing_cog_and_empty_result():
    source = SabbyCoreKeySource(_FakeBot(None))
    keys, note = asyncio.run(source.fetch(3717071))
    assert keys == {}
    assert "not loaded" in note

    empty = SabbyCoreKeySource(_FakeBot(_FakeCog(keys={})))
    keys, note = asyncio.run(empty.fetch(3717071))
    assert keys == {}
    assert "no depot keys" in note


def test_sabby_source_falls_back_to_config_and_manifest_helper():
    calls = []

    class _ConfigManager:
        async def get_manifest_backend_url(self):
            return "https://backend.example"

        async def get_sigma_credentials(self):
            return "hmac", "staff", "3"

        async def get_hubcap_api_key(self):
            return "hub"

    class _OldCog:
        config_manager = _ConfigManager()

    async def fake_fetch(app_id, backend, session, **kwargs):
        calls.append((app_id, backend, kwargs))
        return {3717072: KEY_B}

    original_loader = sabby_keys._load_manifest_fetcher
    sabby_keys._load_manifest_fetcher = lambda cog: fake_fetch
    try:
        source = SabbyCoreKeySource(_FakeBot(_OldCog()))
        keys, note = asyncio.run(source.fetch(3717072))
    finally:
        sabby_keys._load_manifest_fetcher = original_loader

    assert keys == {"3717072": KEY_B}
    assert "1 keys" in note
    assert calls[0][0] == 3717072
    assert calls[0][1] == "https://backend.example"
    assert calls[0][2]["sigma_hmac_key"] == "hmac"
    assert calls[0][2]["sigma_staff_key"] == "staff"
    assert calls[0][2]["hubcap_api_key"] == "hub"


def test_sync_app_depot_keys_saves_missing_keys_and_reports_counts():
    steam = _FakeSteam(
        known={"3717071": False, "3717072": False},
        save_result={"saved": 1, "added": 1, "replaced": 0, "unchanged": 1},
    )
    source = _FakeSource({3717071: KEY_A, 3717072: KEY_B})

    summary = asyncio.run(
        sync_app_depot_keys(steam, source, 2161700, ["3717071", "3717072"])
    )
    assert summary["missing"] == ["3717071", "3717072"]
    assert summary["fetched"] == 2
    assert summary["saved"] == 1
    assert summary["added"] == 1
    assert summary["source"] == "SabbyCore Sigma/Hubcap"
    assert summary["still_missing"] == []
    assert source.calls == [2161700]
    assert steam.saved == [{"3717071": KEY_A, "3717072": KEY_B}]
    assert steam.saved_sources == ["SabbyCore (Sigma/Hubcap)"]


def test_key_source_labels_group_origins_for_display():
    assert key_source_group("SabbyCore (Sigma/Hubcap)") == "SabbyCore"
    assert key_source_group("manual (owner)") == "manual"
    assert key_source_group("public list (cached)") == "public list"
    assert key_source_group("env (STEAM_DEPOT_KEYS)") == "env"
    assert key_source_group("local file (origin unknown)") == "local file"
    assert key_source_group(None) == "unknown"
    assert key_source_label("  line\nbreak  ") == "line break"
    assert key_source_label("") == "unknown"


def test_sync_app_depot_keys_preserves_existing_keys_and_skips_fetch_when_all_known():
    steam = _FakeSteam(known={"3717071": True})
    source = _FakeSource({3717071: KEY_A})

    summary = asyncio.run(sync_app_depot_keys(steam, source, 730, ["3717071"]))
    assert summary["missing"] == []
    assert summary["source"] == "already present"
    assert summary["error"] is None
    assert source.calls == []
    assert steam.saved == []

    # Owner-provided key on 3717071 stays untouched while 3717072 is filled.
    steam = _FakeSteam(known={"3717071": True, "3717072": False})
    source = _FakeSource({3717071: KEY_B, 3717072: KEY_A})
    summary = asyncio.run(
        sync_app_depot_keys(steam, source, 730, ["3717071", "3717072"])
    )
    assert summary["missing"] == ["3717072"]
    assert summary["saved"] == 1
    assert steam.saved == [{"3717072": KEY_A}]


def test_sync_app_depot_keys_reports_missing_source_and_partial_coverage():
    steam = _FakeSteam(known={"3717071": False, "3717072": False})
    source = _FakeSource({3717071: KEY_A})
    summary = asyncio.run(
        sync_app_depot_keys(steam, source, 730, ["3717071", "3717072"])
    )
    assert summary["saved"] == 1
    assert summary["still_missing"] == ["3717072"]

    empty_steam = _FakeSteam(known={"3717071": False})
    empty_source = _FakeSource({}, note="Sigma credentials unset")
    failed = asyncio.run(sync_app_depot_keys(empty_steam, empty_source, 730, ["3717071"]))
    assert failed["saved"] == 0
    assert failed["error"] == "Sigma credentials unset"
    assert empty_steam.saved == []


def test_steam_bridge_set_depot_keys_posts_atomic_batch():
    session = _FakeSession()
    bridge = SteamBridge(session, base_url="http://127.0.0.1:8731", token="tok")

    async def run():
        return await bridge.set_depot_keys({3717071: "A" * 64, 3717072: " b" + "c" * 63})

    result = asyncio.run(run())
    assert result["saved"] == 2
    assert bridge.key_sources == ["depotkeys.local.json"]
    assert len(session.calls) == 1
    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert url == "http://127.0.0.1:8731/keys"
    assert kwargs["headers"] == {"x-sidecar-token": "tok"}
    assert kwargs["json"] == {
        "keys": {"3717071": "a" * 64, "3717072": "b" + "c" * 63},
        "source": "SabbyCore (Sigma/Hubcap)",
    }


class _FakeKeyInfoResp(_FakeResp):
    async def json(self, content_type=None):
        return {
            "ok": True,
            "keys": {"3717071": True, "3717072": False},
            "details": {
                "3717071": {"has_key": True, "source": "SabbyCore (Sigma/Hubcap)"},
                "3717072": {"has_key": False, "source": None},
            },
            "sources": ["depotkeys.local.json", "depotkeys.json (cache)"],
        }


class _FakeKeyInfoSession(_FakeSession):
    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return _FakeKeyInfoResp()


def test_steam_bridge_keys_info_returns_sources_and_keys_status_still_works():
    session = _FakeKeyInfoSession()
    bridge = SteamBridge(session, base_url="http://127.0.0.1:8731", token="tok")

    async def run():
        info = await bridge.keys_info(["3717071", "3717072"])
        status = await bridge.keys_status(["3717071", "3717072"])
        return info, status

    info, status = asyncio.run(run())
    assert info == {
        "3717071": {"has_key": True, "source": "SabbyCore (Sigma/Hubcap)"},
        "3717072": {"has_key": False, "source": None},
    }
    assert status == {"3717071": True, "3717072": False}
    assert len(session.calls) == 2
    method, url, kwargs = session.calls[0]
    assert method == "GET"
    assert url == "http://127.0.0.1:8731/keys"
    assert kwargs["params"] == {"depots": "3717071,3717072"}


def test_steam_bridge_set_depot_key_sends_manual_source():
    session = _FakeSession()
    bridge = SteamBridge(session, base_url="http://127.0.0.1:8731", token="tok")
    asyncio.run(bridge.set_depot_key("3717071", KEY_A))
    method, url, kwargs = session.calls[0]
    assert method == "POST"
    assert kwargs["json"] == {
        "depot_id": "3717071",
        "key": KEY_A,
        "source": "manual (owner)",
    }
