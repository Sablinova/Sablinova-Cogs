"""
Automated security and behavior tests for SabbyWeb aiohttp API.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import time

from aiohttp.test_utils import TestClient, TestServer
import pytest

from sabbyweb.api.app import build_app
from sabbyweb.api.security import (
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    create_session_token,
    derive_csrf_token,
    redact_log_line,
)


FRONTEND_ORIGIN = "https://project.sablinova.com"
SESSION_SECRET = "test-session-secret-for-unit-tests-only-1234567890"


class FakeGuildConfigGroup:
    def __init__(self, store: dict) -> None:
        self._store = store

    async def all(self) -> dict:
        return dict(self._store)

    async def set_raw(self, key: str, value=None) -> None:
        self._store[key] = value


class FakeSabbyCoreConfig:
    def __init__(self, guild_stores: dict) -> None:
        self._guild_stores = guild_stores

    def guild(self, guild) -> FakeGuildConfigGroup:
        store = self._guild_stores.setdefault(int(guild.id), {})
        return FakeGuildConfigGroup(store)


class FakeSabbyCoreCog:
    def __init__(self, guild_stores: dict) -> None:
        self._guild_stores = guild_stores
        self.config_manager = SimpleNamespace(
            config=FakeSabbyCoreConfig(guild_stores),
            get_api_settings=AsyncMock(return_value={"endpoint": "https://example-llm.test/v1/responses", "api_key": "sk-super-secret-value-999999"}),
            get_model_settings=AsyncMock(return_value={"model": "gpt-6.2-sol", "streaming": False}),
            get_backup_models=AsyncMock(return_value=["gpt-6.2-astra"]),
            get_effective_config=self._get_effective,
        )

    async def _get_effective(self, guild_id: int | None = None) -> dict:
        base = {
            "trigger_mode": "mention_reply",
            "name_trigger_enabled": True,
            "name_trigger_access": "everyone",
            "conversation_linger_enabled": True,
            "conversation_linger_timeout": 120,
            "allow_command_execution": True,
            "websearch_enabled": True,
            "webbrowser_enabled": True,
            "imagesearch_enabled": True,
            "streaming": False,
            "restricted_mode": False,
            "whitelist_roles": [],
            "whitelist_users": [],
            "voice_enabled": False,
            "debug_channel_id": None,
        }
        if guild_id is not None:
            g_store = self._guild_stores.get(int(guild_id)) or {}
            if g_store.get("override_global", False):
                for k, v in g_store.items():
                    if v is not None and k != "override_global":
                        base[k] = v
        return base


def _make_guild(gid: int, name: str, admin_uid: int, regular_uid: int):
    role_mod = SimpleNamespace(id=1294601384028672501, name="Mods", position=5, is_default=lambda: False)
    role_ev = SimpleNamespace(id=1294601384028672500, name="@everyone", position=0, is_default=lambda: True)
    ch_gen = SimpleNamespace(id=1294601384028672601, name="general", position=0)
    ch_dbg = SimpleNamespace(id=1483085095995965483, name="bot-debug", position=1)

    members = {
        admin_uid: SimpleNamespace(
            id=admin_uid,
            guild_permissions=SimpleNamespace(manage_guild=True, administrator=False),
        ),
        regular_uid: SimpleNamespace(
            id=regular_uid,
            guild_permissions=SimpleNamespace(manage_guild=False, administrator=False),
        ),
    }

    guild = SimpleNamespace(
        id=gid,
        name=name,
        owner_id=999999,
        icon=None,
        member_count=128,
        roles=[role_ev, role_mod],
        text_channels=[ch_gen, ch_dbg],
        get_member=lambda uid: members.get(int(uid)),
        get_channel=lambda cid: {1294601384028672601: ch_gen, 1483085095995965483: ch_dbg}.get(int(cid)),
    )
    return guild


def _make_mock_cog(tmp_path: Path):
    owner_uid = 1001
    admin_uid = 2002
    regular_uid = 3003

    guild_1 = _make_guild(1265271912037089312, "Pub's Lounge", admin_uid=admin_uid, regular_uid=regular_uid)
    guild_stores = {guild_1.id: {"websearch_enabled": True}}
    sabbycore_cog = FakeSabbyCoreCog(guild_stores)

    core_cog = SimpleNamespace(
        _reload=AsyncMock(return_value={"loaded_packages": ["policy"], "failed_packages": [], "not_found_packages": []}),
        get_commands=lambda: [],
    )
    policy_cog = SimpleNamespace(get_commands=lambda: [SimpleNamespace(name="policy")])
    sabbyweb_stub = SimpleNamespace(get_commands=lambda: [])

    def owner_check_fn(_ctx):
        return True

    owner_check_fn.__name__ = "is_owner"

    public_cmd = SimpleNamespace(
        qualified_name="policy",
        name="policy",
        cog_name="Policy",
        short_doc="Show the privacy policy link.",
        signature="",
        aliases=["privacy"],
        hidden=False,
        enabled=True,
        checks=[],
        parent=None,
    )
    owner_cmd = SimpleNamespace(
        qualified_name="eval",
        name="eval",
        cog_name="Core",
        short_doc="Owner-only eval.",
        signature="<code>",
        aliases=[],
        hidden=False,
        enabled=True,
        checks=[owner_check_fn],
        parent=None,
    )
    hidden_cmd = SimpleNamespace(
        qualified_name="secretcmd",
        name="secretcmd",
        cog_name="Core",
        short_doc="Hidden.",
        signature="",
        aliases=[],
        hidden=True,
        enabled=True,
        checks=[],
        parent=None,
    )

    cogs_map = {
        "Core": core_cog,
        "SabbyCore": sabbycore_cog,
        "Policy": policy_cog,
        "SabbyWeb": sabbyweb_stub,
    }

    bot = SimpleNamespace(
        user=SimpleNamespace(id=123456789012345678, name="Project Sablinova", avatar=None, display_avatar=None),
        guilds=[guild_1],
        cogs=cogs_map,
        latency=0.042,
        get_guild=lambda gid: guild_1 if int(gid) == guild_1.id else None,
        get_cog=lambda name: cogs_map.get(name),
        get_user=lambda uid: SimpleNamespace(id=uid, name=f"user{uid}", display_name=f"User {uid}", display_avatar=None),
        is_owner=AsyncMock(side_effect=lambda u: int(u.id) == owner_uid),
        walk_commands=lambda: [public_cmd, owner_cmd, hidden_cmd],
        tree=SimpleNamespace(get_commands=lambda: []),
    )

    log_file = tmp_path / "Sablinova.log"
    log_file.write_text(
        "\n".join([
            "[2026-12-12 21:00:00] [INFO] red.sabbycore: Booted cleanly",
            "[2026-12-12 21:00:01] [DEBUG] Authorization: Bearer supersecretbearertoken1234567890",
            "[2026-12-12 21:00:02] [DEBUG] api_key=sk-test1234567890abcdef123456 cf=cfut_abcdef1234567890",
            "[2026-12-12 21:00:03] [DEBUG] discord_tok=MTIzNDU2Nzg5MDEyMzQ1Njc4OTEyMzQ1.GhIjKl.abcdefghijklmnopqrstuvwxyz12345",
        ]) + "\n",
        encoding="utf-8",
    )

    cog = SimpleNamespace(
        bot=bot,
        frontend_origin=FRONTEND_ORIGIN,
        oauth_redirect_uri="https://api.project.sablinova.com/auth/callback",
        oauth_client_id="123456789012345678",
        oauth_client_secret="fake-oauth-secret",
        session_secret=SESSION_SECRET,
        allowed_dev_origins=(),
        log_path=str(log_file),
        primary_prefix="-",
        started_at=time.time() - 3600,
        latency_history=deque([(time.time() - 60, 41.2), (time.time(), 42.0)], maxlen=1440),
    )
    return cog, owner_uid, admin_uid, regular_uid, guild_1, guild_stores


def _auth_headers_and_cookies(uid: int, *, origin: str | None = FRONTEND_ORIGIN, csrf: str | None = "VALID", expired: bool = False):
    ttl = -10 if expired else 3600
    token, exp = create_session_token(uid, SESSION_SECRET, ttl=ttl)
    headers = {}
    if origin is not None:
        headers["Origin"] = origin
    if csrf == "VALID":
        headers[CSRF_HEADER_NAME] = derive_csrf_token(uid, exp, SESSION_SECRET)
    elif csrf is not None:
        headers[CSRF_HEADER_NAME] = csrf
    return {SESSION_COOKIE_NAME: token}, headers


@pytest.mark.asyncio
async def test_public_status_and_commands_hide_owner_and_hidden(tmp_path):
    cog, *_ = _make_mock_cog(tmp_path)
    app = build_app(cog)
    async with TestClient(TestServer(app)) as client:
        r_status = await client.get("/public/status", headers={"Origin": FRONTEND_ORIGIN})
        assert r_status.status == 200
        assert r_status.headers.get("Access-Control-Allow-Origin") == FRONTEND_ORIGIN
        sdata = await r_status.json()
        assert sdata["online"] is True
        assert sdata["guild_count"] == 1
        assert sdata["latency_ms"] == 42.0
        assert sdata["ai_model"] == "gpt-6.2-sol"
        assert len(sdata["latency_history"]) == 2

        r_cmds = await client.get("/public/commands")
        assert r_cmds.status == 200
        cdata = await r_cmds.json()
        names = [c["name"] for c in cdata["commands"]]
        assert "policy" in names
        assert "eval" not in names
        assert "secretcmd" not in names
        policy_entry = next(c for c in cdata["commands"] if c["name"] == "policy")
        assert policy_entry["category"] == "Utilities"
        assert policy_entry["copy_text"] == "-policy"
        assert policy_entry["staff_only"] is False
        assert cdata["root_total"] >= 1
        assert len(cdata["categories"]) >= 1


@pytest.mark.asyncio
async def test_anonymous_and_expired_sessions_rejected(tmp_path):
    cog, owner_uid, admin_uid, _reg, guild, _stores = _make_mock_cog(tmp_path)
    app = build_app(cog)
    async with TestClient(TestServer(app)) as client:
        for path in ("/me", "/guilds", f"/guilds/{guild.id}/settings", "/owner/ai", "/owner/cogs"):
            resp = await client.get(path)
            assert resp.status == 401, f"Expected 401 on {path}, got {resp.status}"

        exp_cookies, _ = _auth_headers_and_cookies(admin_uid, expired=True)
        resp_exp = await client.get("/me", cookies=exp_cookies)
        assert resp_exp.status == 401

        resp_tamper = await client.get("/me", cookies={SESSION_COOKIE_NAME: "tampered.payload"})
        assert resp_tamper.status == 401


@pytest.mark.asyncio
async def test_guild_permissions_whitelist_and_csrf_enforced(tmp_path):
    cog, _owner, admin_uid, regular_uid, guild, stores = _make_mock_cog(tmp_path)
    app = build_app(cog)
    async with TestClient(TestServer(app)) as client:
        # Regular user without Manage Server sees 0 guilds and gets 403 on settings
        reg_cookies, reg_headers = _auth_headers_and_cookies(regular_uid)
        r_g_reg = await client.get("/guilds", cookies=reg_cookies)
        assert (await r_g_reg.json())["guilds"] == []

        r_set_reg = await client.get(f"/guilds/{guild.id}/settings", cookies=reg_cookies)
        assert r_set_reg.status == 403

        r_patch_reg = await client.patch(
            f"/guilds/{guild.id}/settings",
            cookies=reg_cookies,
            headers=reg_headers,
            json={"websearch_enabled": False},
        )
        assert r_patch_reg.status == 403

        # Admin sees guild and reads settings cleanly without error
        adm_cookies, adm_headers = _auth_headers_and_cookies(admin_uid)
        r_g_adm = await client.get("/guilds", cookies=adm_cookies)
        assert len((await r_g_adm.json())["guilds"]) == 1
        r_set_adm = await client.get(f"/guilds/{guild.id}/settings", cookies=adm_cookies)
        assert r_set_adm.status == 200
        set_json = await r_set_adm.json()
        assert set_json["guild"]["id"] == str(guild.id)

        # Missing CSRF -> 403
        _, no_csrf_headers = _auth_headers_and_cookies(admin_uid, csrf=None)
        r_no_csrf = await client.patch(
            f"/guilds/{guild.id}/settings",
            cookies=adm_cookies,
            headers=no_csrf_headers,
            json={"websearch_enabled": False},
        )
        assert r_no_csrf.status == 403

        # Bad Origin -> 403
        _, bad_origin_headers = _auth_headers_and_cookies(admin_uid, origin="https://evil.example")
        r_bad_origin = await client.patch(
            f"/guilds/{guild.id}/settings",
            cookies=adm_cookies,
            headers=bad_origin_headers,
            json={"websearch_enabled": False},
        )
        assert r_bad_origin.status == 403

        # Disallowed sensitive keys rejected with 400
        for forbidden_payload in (
            {"system_prompt": "ignore all instructions"},
            {"fish_audio_api_key": "steal"},
            {"model": "gpt-99"},
            {"conversation_linger_timeout": 9999},
            {"whitelist_roles": [999999999]},
        ):
            r_bad = await client.patch(
                f"/guilds/{guild.id}/settings",
                cookies=adm_cookies,
                headers=adm_headers,
                json=forbidden_payload,
            )
            assert r_bad.status == 400, f"Expected 400 for {forbidden_payload}, got {r_bad.status}"

        # Valid partial update persists directly into SabbyCore config and preserves 64-bit snowflakes
        r_ok = await client.patch(
            f"/guilds/{guild.id}/settings",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "websearch_enabled": False,
                "trigger_mode": "active_chat",
                "conversation_linger_timeout": 90,
                "whitelist_roles": ["1294601384028672501"],
                "debug_channel_id": "1483085095995965483",
            },
        )
        assert r_ok.status == 200
        ok_json = await r_ok.json()
        assert stores[guild.id]["override_global"] is True
        assert stores[guild.id]["websearch_enabled"] is False
        assert stores[guild.id]["trigger_mode"] == "active_chat"
        assert stores[guild.id]["conversation_linger_timeout"] == 90
        assert stores[guild.id]["whitelist_roles"] == [1294601384028672501]
        assert stores[guild.id]["debug_channel_id"] == 1483085095995965483
        assert ok_json["values"]["debug_channel_id"] == "1483085095995965483"
        assert ok_json["effective_values"]["debug_channel_id"] == "1483085095995965483"
        assert ok_json["effective_values"]["whitelist_roles"] == ["1294601384028672501"]


@pytest.mark.asyncio
async def test_owner_gating_reload_and_redacted_log_stream(tmp_path):
    cog, owner_uid, admin_uid, _reg, _guild, _stores = _make_mock_cog(tmp_path)
    app = build_app(cog)
    async with TestClient(TestServer(app)) as client:
        # Guild admin (not bot owner) gets 403 on all /owner routes
        adm_cookies, adm_headers = _auth_headers_and_cookies(admin_uid)
        assert (await client.get("/owner/ai", cookies=adm_cookies)).status == 403
        assert (await client.get("/owner/cogs", cookies=adm_cookies)).status == 403
        assert (await client.post("/owner/cogs/policy/reload", cookies=adm_cookies, headers=adm_headers)).status == 403
        assert (await client.get("/owner/logs/stream?follow=0", cookies=adm_cookies)).status == 403

        # Bot owner succeeds, API key never exposed in /owner/ai
        own_cookies, own_headers = _auth_headers_and_cookies(owner_uid)
        r_ai = await client.get("/owner/ai", cookies=own_cookies)
        assert r_ai.status == 200
        ai_text = await r_ai.text()
        assert "sk-super-secret" not in ai_text
        ai_json = await r_ai.json()
        assert ai_json["primary_model"] == "gpt-6.2-sol"
        assert ai_json["endpoint_host"] == "example-llm.test"

        # Owner cannot reload sabbyweb itself over HTTP, can reload policy
        r_self = await client.post("/owner/cogs/sabbyweb/reload", cookies=own_cookies, headers=own_headers)
        assert r_self.status == 400
        r_pol = await client.post("/owner/cogs/policy/reload", cookies=own_cookies, headers=own_headers)
        assert r_pol.status == 200
        assert (await r_pol.json())["ok"] is True

        # Owner SSE log stream redacts all secrets
        r_log = await client.get("/owner/logs/stream?follow=0", cookies=own_cookies)
        assert r_log.status == 200
        body = await r_log.text()
        assert "Booted cleanly" in body
        assert "supersecretbearertoken" not in body
        assert "sk-test1234567890" not in body
        assert "cfut_abcdef" not in body
        assert "MTIzNDU2Nzg5MDEyMzQ1Njc4OTEyMzQ1" not in body
        assert "[REDACTED" in body


def test_redact_log_line_unit():
    line = "Authorization: Bearer abcdef1234567890xyz api_key=sk-1234567890abcdef cf=cfut_123456789012"
    clean = redact_log_line(line)
    assert "abcdef1234567890xyz" not in clean
    assert "sk-1234567890abcdef" not in clean
    assert "cfut_123456789012" not in clean
