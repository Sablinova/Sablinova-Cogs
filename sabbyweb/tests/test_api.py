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
    role_mod = SimpleNamespace(
        id=1294601384028672501,
        name="Mods",
        position=5,
        color=SimpleNamespace(value=0x66B8FF),
        managed=False,
        mentionable=False,
        is_default=lambda: False,
    )
    role_ev = SimpleNamespace(id=1294601384028672500, name="@everyone", position=0, is_default=lambda: True)
    ch_gen = SimpleNamespace(
        id=1294601384028672601,
        name="general",
        position=0,
        category=SimpleNamespace(name="Lobby"),
        permissions_for=lambda _m: SimpleNamespace(view_channel=True, send_messages=True, embed_links=True),
        send=AsyncMock(return_value=SimpleNamespace(id=158888888888888888, jump_url="https://discord.com/channels/1/2/3")),
    )
    ch_dbg = SimpleNamespace(
        id=1483085095995965483,
        name="bot-debug",
        position=1,
        category=SimpleNamespace(name="Staff"),
        permissions_for=lambda m: SimpleNamespace(
            view_channel=int(getattr(m, "id", 0)) != admin_uid,
            send_messages=int(getattr(m, "id", 0)) != admin_uid,
            embed_links=int(getattr(m, "id", 0)) != admin_uid,
        ),
        send=AsyncMock(return_value=SimpleNamespace(id=158888888888888889, jump_url="https://discord.com/channels/1/2/4")),
    )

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

    role_map = {1294601384028672501: role_mod, 1294601384028672500: role_ev}
    guild = SimpleNamespace(
        id=gid,
        name=name,
        owner_id=999999,
        icon=None,
        banner=None,
        member_count=128,
        premium_tier=2,
        premium_subscription_count=7,
        roles=[role_ev, role_mod],
        text_channels=[ch_gen, ch_dbg],
        voice_channels=[],
        categories=[],
        members=list(members.values()),
        get_member=lambda uid: members.get(int(uid)),
        get_role=lambda rid: role_map.get(int(rid)),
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

        # Admin cannot see or edit owner-only access/whitelist settings
        assert "whitelist_users" not in set_json["values"]
        assert "whitelist_users" not in set_json["effective_values"]
        r_adm_owner_key = await client.patch(
            f"/guilds/{guild.id}/settings",
            cookies=adm_cookies,
            headers=adm_headers,
            json={"whitelist_roles": ["1294601384028672501"]},
        )
        assert r_adm_owner_key.status == 400

        # Valid partial update persists directly into SabbyCore config and preserves 64-bit snowflakes
        r_ok = await client.patch(
            f"/guilds/{guild.id}/settings",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "websearch_enabled": False,
                "trigger_mode": "active_chat",
                "conversation_linger_timeout": 90,
                "debug_channel_id": "1483085095995965483",
            },
        )
        assert r_ok.status == 200
        ok_json = await r_ok.json()
        assert stores[guild.id]["override_global"] is True
        assert stores[guild.id]["websearch_enabled"] is False
        assert stores[guild.id]["trigger_mode"] == "active_chat"
        assert stores[guild.id]["conversation_linger_timeout"] == 90
        assert stores[guild.id]["debug_channel_id"] == 1483085095995965483
        assert ok_json["values"]["debug_channel_id"] == "1483085095995965483"
        assert ok_json["effective_values"]["debug_channel_id"] == "1483085095995965483"

        # Bot owner CAN update owner-only whitelist_roles
        cog.bot.is_owner = AsyncMock(return_value=True)
        r_own_ok = await client.patch(
            f"/guilds/{guild.id}/settings",
            cookies=adm_cookies,
            headers=adm_headers,
            json={"whitelist_roles": ["1294601384028672501"]},
        )
        assert r_own_ok.status == 200
        own_json = await r_own_ok.json()
        assert stores[guild.id]["whitelist_roles"] == [1294601384028672501]
        assert own_json["effective_values"]["whitelist_roles"] == ["1294601384028672501"]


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


def _attach_cockpit_cogs(cog, guild):
    """Attach realistic mock cogs matching Redbot cog config + RAM cache schemas."""
    gid = guild.id

    class AsyncValue:
        def __init__(self, getter, setter):
            self._get = getter
            self._set = setter

        async def __call__(self):
            return self._get()

        async def set(self, val):
            self._set(val)

    class ListContext:
        def __init__(self, holder_getter):
            self._get = holder_getter

        async def __aenter__(self):
            return self._get()

        async def __aexit__(self, *args):
            return False

    def make_dict_config(initial: dict):
        store = dict(initial)

        class Cfg:
            def guild(self, _g):
                class G:
                    async def all(self):
                        return dict(store)

                    async def set_raw(self, key, value=None):
                        store[key] = value

                    @property
                    def auto_roles(self):
                        return AsyncValue(
                            lambda: store.setdefault("auto_roles", []),
                            lambda v: store.__setitem__("auto_roles", v),
                        )

                    @property
                    def selfroles(self):
                        return AsyncValue(
                            lambda: store.setdefault("selfroles", []),
                            lambda v: store.__setitem__("selfroles", v),
                        )

                    def starboards(self):
                        return ListContext(lambda: store.setdefault("starboards", {}))

                    def trigger_list(self):
                        return ListContext(lambda: store.setdefault("trigger_list", {}))

                return G()

            def role(self, r):
                rstore = initial.setdefault("_role_flags", {}).setdefault(int(r.id), {"auto": False})

                class R:
                    @property
                    def auto(self):
                        return AsyncValue(
                            lambda: rstore.get("auto", False),
                            lambda v: rstore.__setitem__("auto", bool(v)),
                        )

                return R()

        return Cfg(), store

    eml_init = {
        "message_edit": {"enabled": True, "channel": 1294601384028672601, "bots": False, "embed": True},
        "message_delete": {"enabled": False, "channel": None, "bots": True, "embed": True},
        "ignored_channels": [],
        "ignored_users": [],
        "ignored_mods": [],
        "invite_links": False,
    }
    eml_cfg, eml_store = make_dict_config(eml_init)
    eml = SimpleNamespace(config=eml_cfg, settings={gid: dict(eml_init)})

    ilog_cfg, _ = make_dict_config({"channel": 0, "log_moderator_self_deletes": True})
    ilog = SimpleNamespace(config=ilog_cfg, logchannels={gid: 0})

    df_cfg, df_store = make_dict_config({"enabled": False, "notify_channel": 0, "invite_filter_action": "none"})
    df = SimpleNamespace(config=df_cfg)

    hp_cfg, hp_store = make_dict_config({"enabled": False, "action": None, "honeypot_channel": None, "logs_channel": None})
    hp = SimpleNamespace(config=hp_cfg)

    us_cfg, _ = make_dict_config({"autoscan_enabled": False, "log_channel": None, "punishment": "delete", "punishment_duration": 60})
    us = SimpleNamespace(config=us_cfg)

    lf_cfg, lf_store = make_dict_config({"enabled": False, "enabled_channels": [], "disabled_channels": [], "disabled_links": ["vxtwitter"]})
    lf = SimpleNamespace(config=lf_cfg, enabled_guilds=[], enabled_channels={gid: set()}, disabled_channels={gid: set()}, disabled_links={gid: ["vxtwitter"]})

    sn_cfg, _ = make_dict_config({"enabled": True, "ignored_channels": [], "ignored_roles": []})
    sn = SimpleNamespace(config=sn_cfg, _disabled_guilds=set(), _ignored_channels=set(), _ignored_roles=set())

    dl_cfg, _ = make_dict_config({"enabled": True, "max_duration": 600, "cooldown": 30, "delete_command": True, "anondrop_enabled": True, "allowed_channels": []})
    dl = SimpleNamespace(config=dl_cfg)

    sb_entry = SimpleNamespace(
        name="starboard",
        enabled=True,
        channel=1294601384028672601,
        emoji="⭐",
        threshold=3,
        selfstar=False,
        autostar=False,
        starred_messages=12,
        stars_added=40,
    )

    async def _sb_to_json():
        return {"name": sb_entry.name, "enabled": sb_entry.enabled, "channel": sb_entry.channel, "threshold": sb_entry.threshold}

    sb_entry.to_json = _sb_to_json
    sb_cfg, sb_store = make_dict_config({"starboards": {"starboard": {"name": "starboard"}}})
    sb = SimpleNamespace(config=sb_cfg, starboards={gid: {"starboard": sb_entry}})

    rt_cfg, rt_store = make_dict_config({"auto_roles": []})
    rt = SimpleNamespace(config=rt_cfg, settings={gid: {"auto_roles": []}})

    adm_cfg, adm_store = make_dict_config({"selfroles": []})
    adm = SimpleNamespace(config=adm_cfg)

    tag_cache = {gid: {}}

    class FakeTag:
        def __init__(self, tcog, name, tagscript, *, guild_id, author_id):
            self.cog = tcog
            self.name = name
            self.tagscript = tagscript
            self.guild_id = guild_id
            self.author_id = author_id
            self.aliases = []
            self.uses = 0

        async def initialize(self):
            tag_cache[self.guild_id][self.name] = self

        async def delete(self):
            tag_cache[self.guild_id].pop(self.name, None)

    tags = SimpleNamespace(guild_tag_cache=tag_cache, tag_class=FakeTag)

    trig = SimpleNamespace(
        name="hello",
        enabled=True,
        _raw_regex=r"^hi$",
        response_type=["text"],
        count=4,
        check_edits=False,
        ignore_commands=True,
    )
    trig.enable = lambda: setattr(trig, "enabled", True)
    trig.disable = lambda: setattr(trig, "enabled", False)

    async def _trig_json():
        return {"name": trig.name, "enabled": trig.enabled}

    trig.to_json = _trig_json
    retrig_cfg, retrig_store = make_dict_config({"trigger_list": {"hello": {"name": "hello", "enabled": True}}})
    retrig = SimpleNamespace(config=retrig_cfg, triggers={gid: {"hello": trig}})

    cog.bot.cogs.update({
        "ExtendedModLog": eml,
        "ImageLog": ilog,
        "Defender": df,
        "SabHoneypot": hp,
        "URLScan": us,
        "LinkFixer": lf,
        "SabbySnipe": sn,
        "SabDownloader": dl,
        "Starboard": sb,
        "RoleTools": rt,
        "Admin": adm,
        "Tags": tags,
        "ReTrigger": retrig,
    })
    return {
        "eml": eml, "eml_store": eml_store,
        "ilog": ilog, "df_store": df_store, "hp_store": hp_store,
        "lf": lf, "sn": sn, "sb": sb, "sb_store": sb_store,
        "rt": rt, "rt_store": rt_store, "adm_store": adm_store,
        "tags": tags, "retrig": retrig, "retrig_store": retrig_store,
    }


@pytest.mark.asyncio
async def test_cockpit_overview_logging_moderation_community_and_embeds(tmp_path):
    cog, _own, admin_uid, regular_uid, guild, _stores = _make_mock_cog(tmp_path)
    refs = _attach_cockpit_cogs(cog, guild)
    app = build_app(cog)
    async with TestClient(TestServer(app)) as client:
        adm_cookies, adm_headers = _auth_headers_and_cookies(admin_uid)
        reg_cookies, reg_headers = _auth_headers_and_cookies(regular_uid)

        # Unprivileged user blocked from all new endpoints
        assert (await client.get(f"/guilds/{guild.id}/overview", cookies=reg_cookies)).status == 403
        assert (await client.patch(f"/guilds/{guild.id}/logging", cookies=reg_cookies, headers=reg_headers, json={})).status == 403
        assert (await client.post(f"/guilds/{guild.id}/embeds/send", cookies=reg_cookies, headers=reg_headers, json={"channel_id": "1294601384028672601", "content": "hi"})).status == 403

        # Overview returns colored roles, categories, and live module counts
        r_ov = await client.get(f"/guilds/{guild.id}/overview", cookies=adm_cookies)
        assert r_ov.status == 200
        ov = await r_ov.json()
        assert ov["roles"][0]["color"] == "#66b8ff"
        assert ov["channels"][0]["category"] == "Lobby"
        assert ov["modules"]["logging"]["enabled_events"] == 1
        assert ov["modules"]["starboard"]["count"] == 1

        # Logging PATCH updates ExtendedModLog Config + RAM cache + ImageLog RAM cache
        r_log = await client.patch(
            f"/guilds/{guild.id}/logging",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "imagelog": {"channel": "1294601384028672601", "log_moderator_self_deletes": False},
                "extendedmodlog": {
                    "events": {"message_delete": {"enabled": True, "channel": "1294601384028672601", "bots": False}},
                    "ignored_channels": ["1483085095995965483"],
                },
            },
        )
        assert r_log.status == 200
        assert refs["ilog"].logchannels[guild.id] == 1294601384028672601
        assert refs["eml"].settings[guild.id]["message_delete"]["enabled"] is True
        assert refs["eml_store"]["ignored_channels"] == [1483085095995965483]

        # Moderation PATCH updates Defender & SabHoneypot and validates bad enums
        r_bad_mod = await client.patch(
            f"/guilds/{guild.id}/moderation",
            cookies=adm_cookies,
            headers=adm_headers,
            json={"defender": {"invite_filter_action": "nuke_server"}},
        )
        assert r_bad_mod.status == 400
        r_mod = await client.patch(
            f"/guilds/{guild.id}/moderation",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "defender": {"enabled": True, "invite_filter_action": "timeout"},
                "sabhoneypot": {"enabled": True, "action": "ban", "honeypot_channel": "1294601384028672601"},
            },
        )
        assert r_mod.status == 200
        assert refs["df_store"]["enabled"] is True
        assert refs["hp_store"]["action"] == "ban"

        # Community PATCH updates LinkFixer, SabbySnipe, Starboard, AutoRoles, Tags & ReTrigger RAM caches
        r_com = await client.patch(
            f"/guilds/{guild.id}/community",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "linkfixer": {"enabled": True, "enabled_channels": ["1294601384028672601"]},
                "sabbysnipe": {"enabled": False, "ignored_channels": ["1483085095995965483"]},
                "starboard_updates": [{"name": "starboard", "threshold": 5, "selfstar": True}],
                "roles_config": {"auto_roles": ["1294601384028672501"], "selfroles": ["1294601384028672501"]},
                "tag_create": {"name": "rules", "tagscript": "Be respectful."},
                "trigger_toggles": {"hello": False},
            },
        )
        assert r_com.status == 200
        com_json = await r_com.json()
        assert guild.id in refs["lf"].enabled_guilds
        assert 1294601384028672601 in refs["lf"].enabled_channels[guild.id]
        assert guild.id in refs["sn"]._disabled_guilds
        assert 1483085095995965483 in refs["sn"]._ignored_channels
        assert refs["sb"].starboards[guild.id]["starboard"].threshold == 5
        assert refs["rt"].settings[guild.id]["auto_roles"] == [1294601384028672501]
        assert refs["adm_store"]["selfroles"] == [1294601384028672501]
        assert "rules" in refs["tags"].guild_tag_cache[guild.id]
        assert refs["retrig"].triggers[guild.id]["hello"].enabled is False
        assert any(t["name"] == "rules" for t in com_json["tags"]["items"])

        # Embed Sender enforces channel permissions AND https:// URLs
        r_perm_denied = await client.post(
            f"/guilds/{guild.id}/embeds/send",
            cookies=adm_cookies,
            headers=adm_headers,
            json={"channel_id": "1483085095995965483", "content": "Secret post"},
        )
        assert r_perm_denied.status == 403

        r_bad_url = await client.post(
            f"/guilds/{guild.id}/embeds/send",
            cookies=adm_cookies,
            headers=adm_headers,
            json={"channel_id": "1294601384028672601", "embed": {"title": "Hi", "image_url": "http://insecure.example/x.png"}},
        )
        assert r_bad_url.status == 400

        r_send = await client.post(
            f"/guilds/{guild.id}/embeds/send",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "channel_id": "1294601384028672601",
                "content": "Update live",
                "embed": {
                    "title": "Maintenance Notice",
                    "description": "Everything is synced.",
                    "color": "#66b8ff",
                    "image_url": "https://project.sablinova.com/banner.png",
                    "fields": [{"name": "Status", "value": "Online", "inline": True}],
                },
            },
        )
        assert r_send.status == 200
        send_json = await r_send.json()
        assert send_json["ok"] is True
        guild.get_channel(1294601384028672601).send.assert_awaited_once()


@pytest.mark.asyncio
async def test_owner_bot_profile_settings_and_cog_lifecycle(tmp_path):
    """Verifies owner bot identity/settings/AI controls, SSRF/image/CSRF guards, and cog load/unload/reload."""
    import base64

    cog, owner_uid, admin_uid, _regular_uid, _guild, _stores = _make_mock_cog(tmp_path)
    app = build_app(cog)
    bot = cog.bot

    # Enhance mock bot user, prefixes, color, Core cog, and SabbyCore setters
    bot.user.name = "Project Sablinova"
    bot.user.display_name = "Project Sablinova"
    bot.user.avatar = SimpleNamespace(url="https://cdn.discordapp.com/avatars/1/a.png")
    bot.user.banner = None
    bot.user.edit = AsyncMock()
    bot.change_presence = AsyncMock()
    bot._prefixes = ["-"]
    bot.get_valid_prefixes = AsyncMock(side_effect=lambda: list(bot._prefixes))
    bot.set_prefixes = AsyncMock(side_effect=lambda p: bot._prefixes.__setitem__(slice(None), list(p)))
    bot._color = SimpleNamespace(value=0x388BFF)
    bot._config = SimpleNamespace(color=SimpleNamespace(set=AsyncMock(), __call__=AsyncMock(return_value=0x388BFF)))

    core_calls = []

    class FakeCore:
        async def _load(self, pkgs):
            core_calls.append(("load", list(pkgs)))
            return {"loaded_packages": list(pkgs), "alreadyloaded_packages": [], "failed_packages": [], "notfound_packages": []}

        async def _unload(self, pkgs):
            core_calls.append(("unload", list(pkgs)))
            return {"unloaded_packages": list(pkgs), "notloaded_packages": []}

        async def _reload(self, pkgs):
            core_calls.append(("reload", list(pkgs)))
            return {"loaded_packages": list(pkgs), "failed_packages": [], "notfound_packages": []}

    sc_cm = bot.get_cog("SabbyCore").config_manager
    sc_state = {
        "model": "gpt-4o",
        "backup": ["gpt-4o-mini"],
        "streaming": True,
        "thinking_mode": False,
        "temperature": 0.7,
        "max_tokens": 2048,
        "trigger_mode": "mention",
        "restricted_mode": False,
        "free_only": False,
        "websearch": True,
    }
    sc_cm.get_effective_config = AsyncMock(side_effect=lambda: dict(sc_state))
    sc_cm.get_websearch_settings = AsyncMock(side_effect=lambda: {"enabled": sc_state["websearch"], "api_key": "SECRET_WS_KEY"})
    sc_cm.set_model = AsyncMock(side_effect=lambda m: sc_state.__setitem__("model", m))
    sc_cm.set_backup_models = AsyncMock(side_effect=lambda b: sc_state.__setitem__("backup", list(b)))
    sc_cm.set_streaming = AsyncMock(side_effect=lambda v: sc_state.__setitem__("streaming", v))
    sc_cm.set_thinking_mode = AsyncMock(side_effect=lambda v: sc_state.__setitem__("thinking_mode", v))
    sc_cm.set_temperature = AsyncMock(side_effect=lambda v: sc_state.__setitem__("temperature", v))
    sc_cm.set_max_tokens = AsyncMock(side_effect=lambda v: sc_state.__setitem__("max_tokens", v))
    sc_cm.set_trigger_mode = AsyncMock(side_effect=lambda v, scope="global": sc_state.__setitem__("trigger_mode", v))
    sc_cm.set_restricted_mode = AsyncMock(side_effect=lambda v: sc_state.__setitem__("restricted_mode", v))
    sc_cm.set_free_only = AsyncMock(side_effect=lambda v: sc_state.__setitem__("free_only", v))
    sc_cm.set_websearch_enabled = AsyncMock(side_effect=lambda v: sc_state.__setitem__("websearch", v))

    orig_get_cog = bot.get_cog
    fake_core = FakeCore()
    bot.get_cog = lambda name: fake_core if name == "Core" else orig_get_cog(name)

    owner_cookies, owner_headers = _auth_headers_and_cookies(owner_uid)
    adm_cookies, adm_headers = _auth_headers_and_cookies(admin_uid)

    async with TestClient(TestServer(app)) as client:
        # Non-owner blocked with 403
        r_forbid = await client.get("/owner/bot", cookies=adm_cookies)
        assert r_forbid.status == 403

        # Missing CSRF blocked with 403
        r_nocsrf = await client.patch("/owner/bot/settings", cookies=owner_cookies, json={"prefixes": ["!"]})
        assert r_nocsrf.status == 403

        # GET /owner/bot never leaks API keys
        r_get = await client.get("/owner/bot", cookies=owner_cookies)
        assert r_get.status == 200
        text_get = await r_get.text()
        assert "SECRET_WS_KEY" not in text_get
        data_get = await r_get.json()
        assert data_get["bot"]["username"] == "Project Sablinova"
        assert data_get["settings"]["prefixes"] == ["-"]

        # SSRF & bad magic bytes blocked with 400
        for bad_url in ("http://example.com/a.png", "https://127.0.0.1/a.png", "https://169.254.169.254/a.png"):
            r_ssrf = await client.patch(
                "/owner/bot/profile",
                cookies=owner_cookies,
                headers=owner_headers,
                json={"avatar_url": bad_url},
            )
            assert r_ssrf.status == 400

        r_bad_b64 = await client.patch(
            "/owner/bot/profile",
            cookies=owner_cookies,
            headers=owner_headers,
            json={"avatar_data": "data:image/png;base64,aGVsbG8="},
        )
        assert r_bad_b64.status == 400

        # Valid PNG upload + username + presence
        tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR").decode()
        r_prof = await client.patch(
            "/owner/bot/profile",
            cookies=owner_cookies,
            headers=owner_headers,
            json={
                "username": "SablinovaBot",
                "avatar_data": f"data:image/png;base64,{tiny_png}",
                "presence": {"status": "dnd", "activity_type": "watching", "activity_name": "project.sablinova.com"},
            },
        )
        assert r_prof.status == 200
        bot.user.edit.assert_awaited_once()
        bot.change_presence.assert_awaited_once()

        # Global prefixes, embed color, and SabbyCore settings
        r_set = await client.patch(
            "/owner/bot/settings",
            cookies=owner_cookies,
            headers=owner_headers,
            json={
                "prefixes": ["-", "!"],
                "embed_color": "#2563eb",
                "sabbycore": {
                    "primary_model": "claude-sonnet-4",
                    "backup_models": ["gpt-4o-mini"],
                    "streaming": False,
                    "thinking_mode": True,
                    "temperature": 0.4,
                    "max_tokens": 4096,
                    "trigger_mode": "always",
                    "free_only": True,
                },
            },
        )
        assert r_set.status == 200
        assert bot._prefixes == ["-", "!"]
        assert sc_state["model"] == "claude-sonnet-4"
        assert sc_state["thinking_mode"] == "keep"

        # Cog lifecycle: sabbyweb self-unload/reload blocked; valid load/unload/reload works
        r_self_unload = await client.post("/owner/cogs/sabbyweb/unload", cookies=owner_cookies, headers=owner_headers)
        assert r_self_unload.status == 400
        r_load = await client.post("/owner/cogs/Defender/load", cookies=owner_cookies, headers=owner_headers)
        assert r_load.status == 200
        r_unload = await client.post("/owner/cogs/Defender/unload", cookies=owner_cookies, headers=owner_headers)
        assert r_unload.status == 200
        r_reload = await client.post("/owner/cogs/Defender/reload", cookies=owner_cookies, headers=owner_headers)
        assert r_reload.status == 200
        assert core_calls == [("load", ["defender"]), ("unload", ["defender"]), ("reload", ["defender"])]


@pytest.mark.asyncio
async def test_expanded_cockpit_cogs_sync_and_validation(tmp_path):
    """Verifies GuildLog, InviteBlocklist, AntiPhishing, Filter (+pattern_cache), Mutes, Mod, AutoDelete, Reports, AutoRoom, MessagePinner."""
    cog, _own, admin_uid, _regular_uid, guild, _stores = _make_mock_cog(tmp_path)
    app = build_app(cog)
    bot = cog.bot
    gid = int(guild.id)

    class AsyncVal:
        def __init__(self, d, k):
            self.d, self.k = d, k

        async def __call__(self):
            return self.d.get(self.k)

        async def set(self, val):
            self.d[self.k] = val

    def make_cfg(init):
        store = dict(init)

        class C:
            def guild(self, g):
                class G:
                    async def all(self):
                        return dict(store)

                    async def get_raw(self, key, default=None):
                        return store.get(key, default)

                    async def set_raw(self, key, value):
                        store[key] = value

                    def __getattr__(self, key):
                        return AsyncVal(store, key)

                return G()

        return C(), store

    gl_cfg, gl_store = make_cfg({"channel": None, "embeds": True, "join": {"msg": "hi", "color": 0}, "leave": {"msg": "bye", "color": 0}})
    ib_cfg, ib_store = make_cfg({"all_invites": False, "blacklist": [], "whitelist": [], "immunity_list": []})
    ap_cfg, ap_store = make_cfg({"action": "notify", "log_channel": None, "caught": 3})
    flt_cfg, flt_store = make_cfg({"filter": ["badword"], "filterban_count": 0, "filterban_time": 0, "filter_names": False, "filter_default_name": "John Doe"})
    flt_cog = SimpleNamespace(config=flt_cfg, pattern_cache={(gid, None): "CACHED_REGEX", (gid, 1294601384028672601): "CACHED_CH"})
    mutes_cfg, mutes_store = make_cfg({"mute_role": None, "notification_channel": None, "default_time": 0, "dm": False, "show_mod": False})
    mod_cfg, mod_store = make_cfg({"respect_hierarchy": True, "delete_repeats": -1, "delete_delay": -1, "dm_on_kickban": False, "require_reason": False, "default_tempban_duration": 86400, "track_nicknames": True})
    ad_cfg, ad_store = make_cfg({"log_channel": None, "ignore": [], "channels": {"1294601384028672601": 60}})
    rep_cfg, rep_store = make_cfg({"active": False, "output_channel": None, "next_ticket": 1})
    ar_cfg, ar_store = make_cfg({"admin_access": True, "mod_access": False})
    mp_cfg, mp_store = make_cfg({"cycle_pins": False})

    extra_cogs = {
        "GuildLog": SimpleNamespace(config=gl_cfg),
        "InviteBlocklist": SimpleNamespace(config=ib_cfg),
        "AntiPhishing": SimpleNamespace(config=ap_cfg),
        "Filter": flt_cog,
        "Mutes": SimpleNamespace(config=mutes_cfg),
        "Mod": SimpleNamespace(config=mod_cfg),
        "AutoDelete": SimpleNamespace(config=ad_cfg),
        "Reports": SimpleNamespace(config=rep_cfg),
        "AutoRoom": SimpleNamespace(config=ar_cfg),
        "MessagePinner": SimpleNamespace(settings=mp_cfg),
    }
    orig_get_cog = bot.get_cog
    bot.get_cog = lambda name: extra_cogs[name] if name in extra_cogs else orig_get_cog(name)

    adm_cookies, adm_headers = _auth_headers_and_cookies(admin_uid)
    async with TestClient(TestServer(app)) as client:
        # Logging: GuildLog
        r_log = await client.patch(
            f"/guilds/{gid}/logging",
            cookies=adm_cookies,
            headers=adm_headers,
            json={"guildlog": {"channel": "1294601384028672601", "embeds": False, "join_msg": "Welcome!", "leave_msg": "Goodbye!"}},
        )
        assert r_log.status == 200
        assert gl_store["channel"] == 1294601384028672601
        assert gl_store["embeds"] is False
        assert gl_store["join"]["msg"] == "Welcome!"

        # Moderation: InviteBlocklist, AntiPhishing, Filter (clears pattern_cache), Mutes, Mod, AutoDelete
        r_mod = await client.patch(
            f"/guilds/{gid}/moderation",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "invite_blocklist": {"all_invites": True, "whitelist": ["123456789012345678"]},
                "antiphishing": {"action": "ban", "log_channel": "1294601384028672601"},
                "filter": {"words": ["spam", "scam"], "filterban_count": 3, "filterban_time": 600, "filter_names": True},
                "mutes": {"mute_role": "1294601384028672501", "default_time": 900, "dm": True, "show_mod": True},
                "mod": {"require_reason": True, "delete_repeats": 3},
                "autodelete": {"log_channel": "1294601384028672601"},
            },
        )
        assert r_mod.status == 200
        assert ib_store["all_invites"] is True
        assert ib_store["whitelist"] == [123456789012345678]
        assert ap_store["action"] == "ban"
        assert flt_store["filter"] == ["spam", "scam"]
        assert flt_cog.pattern_cache == {}  # RAM cache cleared!
        assert mutes_store["mute_role"] == 1294601384028672501
        assert mod_store["require_reason"] is True
        assert ad_store["log_channel"] == 1294601384028672601

        # Community: Reports, AutoRoom, MessagePinner
        r_comm = await client.patch(
            f"/guilds/{gid}/community",
            cookies=adm_cookies,
            headers=adm_headers,
            json={
                "reports": {"active": True, "output_channel": "1294601384028672601"},
                "autoroom": {"admin_access": True, "mod_access": True},
                "message_pinner": {"cycle_pins": True},
            },
        )
        assert r_comm.status == 200
        assert rep_store["active"] is True
        assert ar_store["mod_access"] is True
        assert mp_store["cycle_pins"] is True


@pytest.mark.asyncio
async def test_voice_panel_access_scope_search_and_preview(tmp_path):
    """Verifies Voice Panel same-VC detection, whitelist/admin/owner gating, global-scope lock, preview, and Fish search."""
    from unittest.mock import patch

    cog, owner_uid, admin_uid, regular_uid, guild, stores = _make_mock_cog(tmp_path)
    app = build_app(cog)
    bot = cog.bot
    gid = int(guild.id)

    wl_uid = 333333333333333333
    vc_ch = SimpleNamespace(
        id=999888777666555444,
        name="Lounge VC",
        members=[
            SimpleNamespace(id=wl_uid, name="whitelisted_pal", display_name="Pal", avatar=None, bot=False),
            SimpleNamespace(id=regular_uid, name="guest", display_name="Guest", avatar=None, bot=False),
            SimpleNamespace(id=882609655329742869, name="Project Sablinova", display_name="Sabby", avatar=None, bot=True),
        ],
    )
    guild.voice_channels = [vc_ch]
    guild.voice_client = SimpleNamespace(channel=vc_ch, is_connected=lambda: True)

    orig_get_member = guild.get_member
    wl_member = SimpleNamespace(
        id=wl_uid,
        name="whitelisted_pal",
        display_name="Pal",
        roles=[],
        voice=SimpleNamespace(channel=vc_ch),
        guild_permissions=SimpleNamespace(manage_guild=False, administrator=False),
    )
    reg_member = orig_get_member(regular_uid)
    reg_member.voice = SimpleNamespace(channel=vc_ch)
    reg_member.roles = []
    guild.get_member = lambda uid: wl_member if uid == wl_uid else orig_get_member(uid)

    # Wire SabbyCore config_manager voice state
    sc = bot.get_cog("SabbyCore")
    cm = sc.config_manager
    global_voice = {
        "fish_audio_api_key": "SUPER_SECRET_FISH_KEY",
        "fish_audio_voice_id": "globalvoice1234",
        "fish_audio_voice_title": "Global Default",
        "fish_audio_model": "s2.1-pro-free",
        "fish_audio_temperature": 0.7,
        "fish_audio_speed": 1.0,
        "fish_audio_volume": 0.0,
        "fish_audio_latency": "normal",
        "edge_tts_voice": "en-US-AvaNeural",
        "voice_tts_provider": "fish_audio",
        "voice_enabled": True,
        "voice_text_mode": False,
        "whitelist_users": [wl_uid],
        "whitelist_roles": [],
        "voice_tts_whitelist_users": [],
        "voice_tts_whitelist_roles": [],
    }
    guild_voice_store = {"override_global": False}

    class _CfgGroup:
        def __init__(self, target):
            self._t = target

        async def all(self):
            return dict(self._t)

        async def set_raw(self, k, value):
            self._t[k] = value

    cm.config.all = AsyncMock(side_effect=lambda: dict(global_voice))
    cm.config.guild_from_id = lambda _gid: _CfgGroup(guild_voice_store)

    async def _eff(guild_id=None, channel_id=None):
        merged = dict(global_voice)
        if guild_id == gid and guild_voice_store.get("override_global"):
            for k, v in guild_voice_store.items():
                if v is not None and k != "override_global":
                    merged[k] = v
        return merged

    async def _get_voice(guild_id=None, channel_id=None):
        return await _eff(guild_id, channel_id)

    def _target(scope, target_id):
        return guild_voice_store if scope == "guild" else global_voice

    def _set_field(key, val, scope="global", target_id=None):
        t = _target(scope, target_id)
        t[key] = val
        if scope == "guild":
            t["override_global"] = True

    cm.get_effective_config = AsyncMock(side_effect=_eff)
    cm.get_voice_settings = AsyncMock(side_effect=_get_voice)
    cm.get_fish_audio_api_key = AsyncMock(side_effect=lambda: global_voice["fish_audio_api_key"])
    cm.set_voice_tts_provider = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("voice_tts_provider", v, scope, target_id))
    cm.set_fish_audio_voice_id = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_voice_id", v, scope, target_id))
    cm.set_fish_audio_voice_title = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_voice_title", v, scope, target_id))
    cm.set_fish_audio_model = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_model", v, scope, target_id))
    cm.set_fish_audio_temperature = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_temperature", v, scope, target_id))
    cm.set_fish_audio_speed = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_speed", v, scope, target_id))
    cm.set_fish_audio_volume = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_volume", v, scope, target_id))
    cm.set_fish_audio_latency = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_latency", v, scope, target_id))
    cm.set_edge_tts_voice = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("edge_tts_voice", v, scope, target_id))
    cm.set_voice_text_mode = AsyncMock(side_effect=lambda v, guild_id=None: _set_field("voice_text_mode", v, "guild" if guild_id else "global", guild_id))
    cm.reset_guild_voice_overrides = AsyncMock(side_effect=lambda _gid: guild_voice_store.clear())

    sc.voice_manager = SimpleNamespace(
        active_sinks={gid: object()},
        busy_guilds=set(),
        join_channel=AsyncMock(return_value=(guild.voice_client, "Joined Lounge VC")),
        leave_channel=AsyncMock(return_value="Left Lounge VC"),
        speak_text=AsyncMock(return_value=True),
    )

    # Mock preview MP3 generator
    preview_file = tmp_path / "preview.mp3"
    fake_tts = SimpleNamespace(
        synthesize_fish_audio=AsyncMock(side_effect=lambda **kw: (preview_file.write_bytes(b"ID3FISHMP3"), str(preview_file))[1]),
        synthesize_edge_tts=AsyncMock(side_effect=lambda **kw: (preview_file.write_bytes(b"ID3EDGEMP3"), str(preview_file))[1]),
    )

    reg_cookies, reg_headers = _auth_headers_and_cookies(regular_uid)
    wl_cookies, wl_headers = _auth_headers_and_cookies(wl_uid)
    own_cookies, own_headers = _auth_headers_and_cookies(owner_uid)

    async with TestClient(TestServer(app)) as client:
        # 1. Non-whitelisted member sees unauthorized_in_call and cannot edit/preview/search
        r_reg = await client.get("/voice/state", cookies=reg_cookies)
        assert r_reg.status == 200
        reg_json = await r_reg.json()
        assert reg_json["guilds"] == []
        assert reg_json["unauthorized_in_call"]["channel_name"] == "Lounge VC"
        assert "global_settings" not in reg_json
        assert (await client.get("/voice/database?q=anime", cookies=reg_cookies)).status == 403
        assert (await client.get("/voice/standard?q=ava", cookies=reg_cookies)).status == 403
        assert (await client.get("/voice/fish/models?q=anime", cookies=reg_cookies)).status == 403
        assert (await client.post("/voice/preview", cookies=reg_cookies, headers=reg_headers, json={"provider": "edge_tts"})).status == 403
        assert (await client.patch(f"/voice/guilds/{gid}/settings", cookies=reg_cookies, headers=reg_headers, json={"scope": "guild", "settings": {"fish_audio_speed": 1.2}})).status == 403

        # 2. Whitelisted user sees live same_vc, NO global_settings, NO secrets, can edit server ONLY
        r_wl = await client.get("/voice/state", cookies=wl_cookies)
        assert r_wl.status == 200
        wl_text = await r_wl.text()
        assert "SUPER_SECRET_FISH_KEY" not in wl_text
        wl_json = await r_wl.json()
        assert "global_settings" not in wl_json
        assert len(wl_json["guilds"]) == 1
        assert wl_json["guilds"][0]["live"]["same_vc"] is True
        assert wl_json["guilds"][0]["live"]["listening"] is True
        assert wl_json["guilds"][0]["access_role"] == "whitelisted"
        assert wl_json["guilds"][0]["can_edit_global"] is False

        r_wl_patch = await client.patch(
            f"/voice/guilds/{gid}/settings",
            cookies=wl_cookies,
            headers=wl_headers,
            json={
                "scope": "guild",
                "settings": {
                    "voice_tts_provider": "fish_audio",
                    "fish_audio_voice_id": "ba0b46292c6243afb5c722b5e81fb752",
                    "fish_audio_voice_title": "Anime Witch",
                    "fish_audio_speed": 1.15,
                    "edge_tts_voice": "en-GB-SoniaNeural",
                },
            },
        )
        assert r_wl_patch.status == 200
        assert guild_voice_store["fish_audio_voice_id"] == "ba0b46292c6243afb5c722b5e81fb752"
        assert global_voice["fish_audio_voice_id"] == "globalvoice1234"  # untouched!

        # Whitelisted user CANNOT touch global scope
        r_wl_global = await client.patch(
            f"/voice/guilds/{gid}/settings",
            cookies=wl_cookies,
            headers=wl_headers,
            json={"scope": "global", "settings": {"fish_audio_speed": 1.5}},
        )
        assert r_wl_global.status == 403

        # Whitelisted user CANNOT change voice model or latency mode (owner-only)
        assert (
            await client.patch(
                f"/voice/guilds/{gid}/settings",
                cookies=wl_cookies,
                headers=wl_headers,
                json={"scope": "guild", "settings": {"fish_audio_model": "s2.1-pro"}},
            )
        ).status == 403
        assert (
            await client.patch(
                f"/voice/guilds/{gid}/settings",
                cookies=wl_cookies,
                headers=wl_headers,
                json={"scope": "guild", "settings": {"fish_audio_latency": "low"}},
            )
        ).status == 403

        # 3. Owner sees global_settings and can update global scope, model, latency, live VC actions + preview
        r_own = await client.get("/voice/state", cookies=own_cookies)
        assert r_own.status == 200
        own_json = await r_own.json()
        assert own_json["global_settings"]["fish_audio_voice_id"] == "globalvoice1234"

        r_own_g = await client.patch(
            f"/voice/guilds/{gid}/settings",
            cookies=own_cookies,
            headers=own_headers,
            json={"scope": "global", "settings": {"fish_audio_voice_id": "newglobal9999", "fish_audio_model": "s2.1-pro-free", "fish_audio_latency": "balanced"}},
        )
        assert r_own_g.status == 200
        assert global_voice["fish_audio_voice_id"] == "newglobal9999"
        assert global_voice["fish_audio_latency"] == "balanced"

        # Preview returns audio/mpeg and removes temp file
        with patch("sabbyweb.api.voice_panel._find_tts_module", return_value=fake_tts):
            r_prev = await client.post(
                "/voice/preview",
                cookies=wl_cookies,
                headers=wl_headers,
                json={"provider": "edge_tts", "edge_tts_voice": "en-US-AvaNeural", "text": "Testing voice preview!"},
            )
            assert r_prev.status == 200
            assert r_prev.content_type == "audio/mpeg"
            assert await r_prev.read() == b"ID3EDGEMP3"
            assert not preview_file.exists()

        # Live VC speak action works for authorized user
        r_say = await client.post(
            f"/voice/guilds/{gid}/action",
            cookies=wl_cookies,
            headers=wl_headers,
            json={"action": "say", "text": "Hello voice chat!"},
        )
        assert r_say.status == 200
        sc.voice_manager.speak_text.assert_awaited_once()

        # Validation errors never expose provider branding
        r_bad = await client.patch(
            f"/voice/guilds/{gid}/settings",
            cookies=wl_cookies,
            headers=wl_headers,
            json={"scope": "guild", "settings": {"fish_audio_voice_id": "!!bad!!"}},
        )
        assert r_bad.status == 400
        assert "fish audio" not in (await r_bad.text()).lower()

        # Live voice database search sanitizes untrusted sample URLs and forwards gender as tag
        from sabbyweb.api import voice_panel as vp
        assert vp._safe_sample_url("https://platform.r2.fish.audio/task/abc.mp3") is not None
        assert vp._safe_sample_url("https://evil.example/payload.mp3") is None
        assert vp._safe_sample_url("http://platform.r2.fish.audio/insecure.mp3") is None

        captured_params = {}
        class _FakeResp:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def json(self): return {"items": [], "total": 0, "has_more": False}
        class _FakeSess:
            def get(self, url, params=None, headers=None):
                captured_params.update(params or {})
                return _FakeResp()
        vp._fish_search_cache.clear()
        await vp.search_fish_audio_models(bot, query="hero", language="en", gender="female", session=_FakeSess())
        assert captured_params.get("tag") == "female"
        captured_params.clear()
        await vp.search_fish_audio_models(bot, query="hero", language="en", gender="invalid", session=_FakeSess())
        assert "tag" not in captured_params


@pytest.mark.asyncio
async def test_voice_panel_m5_owner_gating_validation_telemetry_and_favorites(tmp_path):
    """Verifies M5 voice API owner gating, bounds validation, zero branding, telemetry/mood/presence, LLM list, favorites, and reset preservation."""
    import sys
    import types

    cog, owner_uid, admin_uid, regular_uid, guild, _stores = _make_mock_cog(tmp_path)
    app = build_app(cog)
    bot = cog.bot
    gid = int(guild.id)

    sc = bot.get_cog("SabbyCore")
    cm = sc.config_manager

    global_voice = {
        "fish_audio_api_key": "SECRET_STUDIO_KEY_DO_NOT_LEAK",
        "fish_audio_voice_id": "globalv1",
        "fish_audio_voice_title": "Global Voice",
        "fish_audio_model": "s2.1-pro-free",
        "fish_audio_temperature": 0.7,
        "fish_audio_speed": 1.0,
        "fish_audio_volume": 0.0,
        "fish_audio_latency": "balanced",
        "edge_tts_voice": "en-US-AvaNeural",
        "voice_tts_provider": "fish_audio",
        "voice_enabled": True,
        "voice_text_mode": False,
        "voice_stt_model": "whisper-large-v3-turbo",
        "voice_llm_model": "",
        "voice_silence_timeout": 0.45,
        "voice_vad_sensitivity": 0.5,
        "voice_barge_in": False,
        "voice_thinking_sounds": True,
        "voice_backchannels": False,
        "voice_mood_realism": True,
        "voice_slang_normalization": True,
        "voice_auto_leave_seconds": 180,
        "voice_favorites": [],
        "voice_recent": [],
        "model": "gpt-6.2-sol",
        "backup_models": ["gpt-6.2-astra"],
    }
    guild_voice_store: dict = {"override_global": False}
    guild_favs: list = []
    guild_recent: list = []
    global_favs: list = []
    global_recent: list = []

    class _CfgGroup:
        def __init__(self, target):
            self._t = target

        async def all(self):
            return dict(self._t)

        async def set_raw(self, k, value=None):
            if value is None:
                self._t.pop(k, None)
            else:
                self._t[k] = value

    cm.config.all = AsyncMock(side_effect=lambda: dict(global_voice))
    cm.config.guild_from_id = lambda _gid: _CfgGroup(guild_voice_store)

    async def _eff(guild_id=None, channel_id=None):
        merged = dict(global_voice)
        if guild_id == gid and guild_voice_store.get("override_global"):
            for k, v in guild_voice_store.items():
                if v is not None and k != "override_global":
                    merged[k] = v
        return merged

    def _set_field(key, val, scope="global", target_id=None):
        if scope == "guild":
            guild_voice_store[key] = val
            guild_voice_store["override_global"] = True
        else:
            global_voice[key] = val

    cm.get_effective_config = AsyncMock(side_effect=_eff)
    cm.get_voice_settings = AsyncMock(side_effect=_eff)
    cm.get_fish_audio_api_key = AsyncMock(return_value=global_voice["fish_audio_api_key"])
    cm.set_voice_tts_provider = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("voice_tts_provider", v, scope, target_id))
    cm.set_fish_audio_voice_id = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_voice_id", v, scope, target_id))
    cm.set_fish_audio_voice_title = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_voice_title", v, scope, target_id))
    cm.set_fish_audio_model = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_model", v, scope, target_id))
    cm.set_fish_audio_temperature = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_temperature", v, scope, target_id))
    cm.set_fish_audio_speed = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_speed", v, scope, target_id))
    cm.set_fish_audio_volume = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_volume", v, scope, target_id))
    cm.set_fish_audio_latency = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("fish_audio_latency", v, scope, target_id))
    cm.set_edge_tts_voice = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("edge_tts_voice", v, scope, target_id))
    cm.set_voice_stt_model = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("voice_stt_model", v, scope, target_id))
    cm.set_voice_llm_model = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("voice_llm_model", v, scope, target_id))
    cm.set_voice_silence_timeout = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("voice_silence_timeout", v, scope, target_id))
    cm.set_voice_vad_sensitivity = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("voice_vad_sensitivity", v, scope, target_id))
    cm.set_voice_auto_leave_seconds = AsyncMock(side_effect=lambda v, scope="global", target_id=None: _set_field("voice_auto_leave_seconds", v, scope, target_id))
    cm.set_voice_bool_option = AsyncMock(side_effect=lambda k, v, scope="global", target_id=None: _set_field(k, v, scope, target_id))
    cm.set_voice_text_mode = AsyncMock(side_effect=lambda v, guild_id=None: _set_field("voice_text_mode", v, "guild" if guild_id else "global", guild_id))

    async def _get_favs(scope="global", target_id=None):
        return list(guild_favs if scope == "guild" else global_favs)

    async def _add_fav(entry, scope="global", target_id=None):
        lst = guild_favs if scope == "guild" else global_favs
        lst[:] = [entry, *[x for x in lst if not (x["provider"] == entry["provider"] and x["id"] == entry["id"])]]
        return list(lst)

    async def _rem_fav(provider, vid, scope="global", target_id=None):
        lst = guild_favs if scope == "guild" else global_favs
        lst[:] = [x for x in lst if not (x["provider"] == provider and x["id"] == vid)]
        return list(lst)

    async def _get_rec(scope="global", target_id=None):
        return list(guild_recent if scope == "guild" else global_recent)

    async def _rec_recent(entry, scope="global", target_id=None):
        lst = guild_recent if scope == "guild" else global_recent
        lst[:] = [entry, *[x for x in lst if not (x["provider"] == entry["provider"] and x["id"] == entry["id"])]]
        return list(lst)

    async def _reset_overrides(_gid):
        for k in list(guild_voice_store.keys()):
            if k not in ("voice_favorites", "voice_recent"):
                guild_voice_store.pop(k, None)

    cm.get_voice_favorites = AsyncMock(side_effect=_get_favs)
    cm.add_voice_favorite = AsyncMock(side_effect=_add_fav)
    cm.remove_voice_favorite = AsyncMock(side_effect=_rem_fav)
    cm.get_voice_recent = AsyncMock(side_effect=_get_rec)
    cm.record_voice_recent = AsyncMock(side_effect=_rec_recent)
    cm.reset_guild_voice_overrides = AsyncMock(side_effect=_reset_overrides)

    sample_telemetry = {
        "vad_wait_ms": 450.0,
        "wav_ms": 4.2,
        "stt_ms": 185.0,
        "llm_ttft_ms": 210.0,
        "first_clause_ms": 220.0,
        "tts_first_ms": 160.0,
        "total_ttfa_ms": 580.0,
        "stt_model": "whisper-large-v3-turbo",
        "llm_model": "primary",
        "tts_provider": "studio",
        "timestamp": 1766000000.0,
    }
    sc.voice_manager = SimpleNamespace(
        active_sinks={gid: object()},
        busy_guilds=set(),
        get_presence_state=lambda _gid: "listening",
        get_guild_mood=lambda _gid: "playful",
        get_last_telemetry=lambda _gid: dict(sample_telemetry),
    )

    fake_llm_mod = types.ModuleType("sabbycore.llm.client")
    fake_llm_mod._MODELS_CACHE = {
        "ep|key": (time.monotonic() + 300, ["gpt-6.2-sol", "text-embedding-3-small", "claude-sonnet-4"]),
    }
    fake_llm_mod.is_chat_capable_model_id = lambda mid: "embedding" not in mid.lower()
    sys.modules["sabbycore.llm.client"] = fake_llm_mod

    adm_cookies, adm_headers = _auth_headers_and_cookies(admin_uid)
    own_cookies, own_headers = _auth_headers_and_cookies(owner_uid)
    reg_cookies, reg_headers = _auth_headers_and_cookies(regular_uid)

    try:
        async with TestClient(TestServer(app)) as client:
            # 1. Non-owner gets 403 on all 4 owner-only voice fields + scope="global"
            for key, val in (
                ("fish_audio_model", "s2.1-pro"),
                ("fish_audio_latency", "low"),
                ("voice_llm_model", "claude-sonnet-4"),
                ("voice_stt_model", "whisper-large-v3"),
            ):
                r_403 = await client.patch(
                    f"/voice/guilds/{gid}/settings",
                    cookies=adm_cookies,
                    headers=adm_headers,
                    json={"scope": "guild", "settings": {key: val}},
                )
                assert r_403.status == 403

            r_glob_403 = await client.patch(
                f"/voice/guilds/{gid}/settings",
                cookies=adm_cookies,
                headers=adm_headers,
                json={"scope": "global", "settings": {"voice_barge_in": True}},
            )
            assert r_glob_403.status == 403

            # 2. 400 validation bounds & zero provider branding in errors
            bad_owner_cases = (
                {"voice_stt_model": "invalid-whisper"},
                {"voice_llm_model": "bad model with spaces!!"},
                {"voice_silence_timeout": 0.2},
                {"voice_silence_timeout": 1.5},
                {"voice_vad_sensitivity": -0.1},
                {"voice_vad_sensitivity": 1.2},
                {"voice_auto_leave_seconds": -5},
                {"voice_auto_leave_seconds": 2500},
                {"voice_barge_in": "yes"},
                {"voice_thinking_sounds": 1},
            )
            for bad_patch in bad_owner_cases:
                r_bad = await client.patch(
                    f"/voice/guilds/{gid}/settings",
                    cookies=own_cookies,
                    headers=own_headers,
                    json={"scope": "guild", "settings": bad_patch},
                )
                assert r_bad.status == 400, f"Expected 400 for {bad_patch}, got {r_bad.status}"
                err_txt = (await r_bad.text()).lower()
                for brand in ("fish audio", "edge-tts", "microsoft"):
                    assert brand not in err_txt

            # 3. Live presence, mood, telemetry & owner-only filtered available_llm_models (no keys/endpoints)
            r_adm_state = await client.get("/voice/state", cookies=adm_cookies)
            assert r_adm_state.status == 200
            adm_json = await r_adm_state.json()
            assert "available_llm_models" not in adm_json
            live = adm_json["guilds"][0]["live"]
            assert live["presence"] == "listening"
            assert live["mood"] == "playful"
            assert live["telemetry"]["total_ttfa_ms"] == 580.0

            r_own_state = await client.get("/voice/state", cookies=own_cookies)
            assert r_own_state.status == 200
            own_text = await r_own_state.text()
            assert "SECRET_STUDIO_KEY_DO_NOT_LEAK" not in own_text
            assert "example-llm.test" not in own_text
            own_json = await r_own_state.json()
            assert "gpt-6.2-sol" in own_json["available_llm_models"]
            assert "claude-sonnet-4" in own_json["available_llm_models"]
            assert "text-embedding-3-small" not in own_json["available_llm_models"]

            # 4. Updating voice records recent & owner can update owner-only fields
            r_upd = await client.patch(
                f"/voice/guilds/{gid}/settings",
                cookies=own_cookies,
                headers=own_headers,
                json={
                    "scope": "guild",
                    "settings": {
                        "fish_audio_voice_id": "newvoice1234",
                        "fish_audio_voice_title": "New Anime Voice",
                        "fish_audio_latency": "low",
                        "voice_stt_model": "whisper-large-v3",
                        "voice_llm_model": "claude-sonnet-4",
                        "voice_silence_timeout": 0.6,
                        "voice_vad_sensitivity": 0.75,
                        "voice_auto_leave_seconds": 300,
                        "voice_barge_in": True,
                    },
                },
            )
            assert r_upd.status == 200
            upd_json = await r_upd.json()
            vs = upd_json["guilds"][0]["voice_settings"]
            assert vs["fish_audio_latency"] == "low"
            assert vs["voice_stt_model"] == "whisper-large-v3"
            assert vs["voice_llm_model"] == "claude-sonnet-4"
            assert vs["voice_barge_in"] is True
            assert [r["id"] for r in vs["voice_recent"]] == ["newvoice1234"]

            # 5. POST /voice/favorites CSRF/session/permission + add/remove
            assert (await client.post("/voice/favorites", json={"scope": "guild", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "favvoice1234", "title": "Fav"}})).status == 401
            _, no_csrf = _auth_headers_and_cookies(admin_uid, csrf=None)
            assert (await client.post("/voice/favorites", cookies=adm_cookies, headers=no_csrf, json={"scope": "guild", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "favvoice1234", "title": "Fav"}})).status == 403
            assert (await client.post("/voice/favorites", cookies=reg_cookies, headers=reg_headers, json={"scope": "guild", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "favvoice1234", "title": "Fav"}})).status == 403
            assert (await client.post("/voice/favorites", cookies=adm_cookies, headers=adm_headers, json={"scope": "global", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "favvoice1234", "title": "Fav"}})).status == 403
            assert (await client.post("/voice/favorites", cookies=adm_cookies, headers=adm_headers, json={"scope": "guild", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "favvoice1234", "title": "Fav"}})).status == 403
            assert (await client.post("/voice/favorites", cookies=adm_cookies, headers=adm_headers, json={"scope": "user", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "myfav1234", "title": "Personal"}})).status == 200

            r_fav_add = await client.post(
                "/voice/favorites",
                cookies=own_cookies,
                headers=own_headers,
                json={"scope": "guild", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "favvoice1234", "title": "Fav Voice"}},
            )
            assert r_fav_add.status == 200
            fav_json = await r_fav_add.json()
            assert [f["id"] for f in fav_json["guilds"][0]["voice_settings"]["voice_favorites"]] == ["favvoice1234"]

            # 6. reset_overrides resets settings while preserving favorites & recent
            r_reset = await client.patch(
                f"/voice/guilds/{gid}/settings",
                cookies=adm_cookies,
                headers=adm_headers,
                json={"scope": "guild", "reset_overrides": True},
            )
            assert r_reset.status == 200
            reset_json = await r_reset.json()
            reset_vs = reset_json["guilds"][0]["voice_settings"]
            assert reset_vs["voice_barge_in"] is False
            assert [f["id"] for f in reset_vs["voice_favorites"]] == ["favvoice1234"]
            assert [r["id"] for r in reset_vs["voice_recent"]] == ["newvoice1234"]

            r_fav_rem = await client.post(
                "/voice/favorites",
                cookies=own_cookies,
                headers=own_headers,
                json={"scope": "guild", "guild_id": str(gid), "action": "remove", "voice": {"provider": "fish_audio", "id": "favvoice1234", "title": "Fav Voice"}},
            )
            assert r_fav_rem.status == 200
            assert (await r_fav_rem.json())["guilds"][0]["voice_settings"]["voice_favorites"] == []

            # 7. POST /voice/favorites strips '<' and '>' from title
            r_fav_xss = await client.post(
                "/voice/favorites",
                cookies=own_cookies,
                headers=own_headers,
                json={"scope": "guild", "guild_id": str(gid), "action": "add", "voice": {"provider": "fish_audio", "id": "favxss1234", "title": "<script>alert(1)</script>Calm"}},
            )
            assert r_fav_xss.status == 200
            xss_favs = (await r_fav_xss.json())["guilds"][0]["voice_settings"]["voice_favorites"]
            assert xss_favs[0]["id"] == "favxss1234"
            assert "<" not in xss_favs[0]["title"]
            assert ">" not in xss_favs[0]["title"]
            assert "script" in xss_favs[0]["title"]

            # 8. POST /voice/preview returns 400 on NaN temperature, speed, or volume
            for field in ("fish_audio_temperature", "fish_audio_speed", "fish_audio_volume"):
                r_nan = await client.post(
                    "/voice/preview",
                    cookies=own_cookies,
                    headers=own_headers,
                    json={"provider": "fish_audio", "fish_audio_voice_id": "favxss1234", field: "NaN"},
                )
                assert r_nan.status == 400, f"Expected 400 for NaN {field}, got {r_nan.status}"
    finally:
        sys.modules.pop("sabbycore.llm.client", None)
