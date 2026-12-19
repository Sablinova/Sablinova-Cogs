"""Voice Panel API helpers for SabbyWeb.

Features:
- Access evaluation: Owner (server + global), Server Admin (server only),
  or SabbyCore Whitelisted user/role (server only).
- Live same-VC detection across guilds (user VC vs bot VC, participants, listening state).
- Scoped voice/TTS configuration read & write (strictly rejecting global scope for non-owners).
- Live Fish Audio model search (GET https://api.fish.audio/model with 60s RAM cache).
- Edge-TTS neural voice catalog (edge_tts.list_voices() with 6h RAM cache).
- In-browser MP3 audio preview (Fish Audio / Edge-TTS, temp file cleaned immediately).
- Live VC actions (join, leave, say test phrase in VC).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import json
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger("red.sabbyweb.voice")

FISH_MODEL_SEARCH_URL = "https://api.fish.audio/model"
DEFAULT_PREVIEW_TEXT = "Hey! This is how my voice sounds right now in your call."
MAX_PREVIEW_CHARS = 140
MAX_AUDIO_PREVIEW_BYTES = 4 * 1024 * 1024

VOICE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")
MODEL_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{2,64}$")
VOICE_LLM_MODEL_RE = re.compile(r"^[a-zA-Z0-9._:/-]{2,80}$")
EDGE_VOICE_RE = re.compile(r"^[a-zA-Z0-9-]{4,64}$")
LANG_CODE_RE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2})?$")
ALLOWED_SORTS = {"score", "task_count", "created_at"}
ALLOWED_GENDERS = {"male", "female"}
ALLOWED_PROVIDERS = {"fish_audio", "edge_tts"}
ALLOWED_LATENCIES = {"normal", "balanced", "low"}
ALLOWED_STT_MODELS = {"whisper-large-v3-turbo", "whisper-large-v3"}
VOICE_BOOL_FIELDS = (
    "voice_barge_in",
    "voice_thinking_sounds",
    "voice_backchannels",
    "voice_mood_realism",
    "voice_slang_normalization",
)
OWNER_ONLY_VOICE_FIELDS = (
    "fish_audio_model",
    "fish_audio_latency",
    "voice_llm_model",
    "voice_stt_model",
)
ALLOWED_SAMPLE_HOSTS = {"platform.r2.fish.audio", "cdn.fish.audio", "r2.fish.audio"}
_BRAND_RE = re.compile(r"\b(?:fish\s*audio|edge[-_\s]*tts|microsoft)\b", re.IGNORECASE)

# In-process caches so browsing/filtering stays fast without spamming upstream APIs
_fish_search_cache: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}
_FISH_CACHE_TTL = 60.0
_FISH_CACHE_MAX = 64

_edge_voices_cache: Dict[str, Any] = {"expires": 0.0, "voices": []}
_EDGE_CACHE_TTL = 6 * 3600.0


class VoiceValidationError(ValueError):
    """Raised when voice panel input fails validation."""


class VoiceForbiddenError(PermissionError):
    """Raised when caller lacks permission for the requested voice action/scope."""


def _member_has_admin_perm(guild: Any, uid: int, member: Any) -> bool:
    if guild is not None and int(getattr(guild, "owner_id", 0) or 0) == uid:
        return True
    perms = getattr(member, "guild_permissions", None) if member is not None else None
    return bool(
        perms is not None
        and (getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False))
    )


def _avatar_url_of(user_obj: Any) -> Optional[str]:
    da = getattr(user_obj, "display_avatar", None) or getattr(user_obj, "avatar", None)
    url = getattr(da, "url", None) if da is not None else None
    return str(url) if url else None


def _guild_icon_url(guild: Any) -> Optional[str]:
    icon = getattr(guild, "icon", None)
    url = getattr(icon, "url", None) if icon is not None else None
    return str(url) if url else None


def _get_sabbycore(bot: Any) -> Any:
    return bot.get_cog("SabbyCore") if hasattr(bot, "get_cog") else None


def _safe_sample_url(raw_url: Any) -> Optional[str]:
    if not raw_url or not isinstance(raw_url, str):
        return None
    u = raw_url.strip()
    try:
        parsed = urlparse(u)
    except Exception:
        return None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if host in ALLOWED_SAMPLE_HOSTS or host.endswith(".fish.audio"):
        return u
    return None


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f<>]")


def _clean_err(exc: Any) -> str:
    msg = str(exc or "").strip()
    if not msg:
        return "unexpected error"
    return _BRAND_RE.sub("voice service", msg)


def _sanitize_voice_title(raw_title: Any, fallback: str = "") -> str:
    cleaned = _CONTROL_CHARS_RE.sub("", str(raw_title or "")).strip()[:120]
    return cleaned if cleaned else fallback


def _validate_bounded_float(
    raw: Any,
    *,
    min_val: float,
    max_val: float,
    type_err: str,
    range_err: str,
) -> float:
    if isinstance(raw, bool):
        raise VoiceValidationError(type_err)
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise VoiceValidationError(type_err) from exc
    if not math.isfinite(val) or not (min_val <= val <= max_val):
        raise VoiceValidationError(range_err)
    return val


def _find_tts_module() -> Any:
    mod = sys.modules.get("sabbycore.utils.tts")
    if mod is None:
        for mname, mobj in list(sys.modules.items()):
            if mname.endswith("sabbycore.utils.tts"):
                return mobj
    if mod is None:
        try:
            from sabbycore.utils import tts as tts_mod  # type: ignore[import-not-found]
            return tts_mod
        except Exception:
            return None
    return mod


def _find_llm_client_module() -> Any:
    mod = sys.modules.get("sabbycore.llm.client")
    if mod is not None:
        return mod
    for mname, mobj in list(sys.modules.items()):
        if mname.endswith("sabbycore.llm.client"):
            return mobj
    return None


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


async def _collect_available_llm_models(sc: Any, global_raw: Dict[str, Any]) -> List[str]:
    """Collects chat-capable LLM IDs for owners from SabbyCore runtime & config without leaking keys/endpoints."""
    llm_mod = _find_llm_client_module()
    if llm_mod is None:
        return []

    is_chat_fn = getattr(llm_mod, "is_chat_capable_model_id", None)
    candidates: List[str] = []

    def _add(raw_id: Any) -> None:
        s = str(raw_id or "").strip()
        if s and s not in candidates:
            candidates.append(s)

    cm = getattr(sc, "config_manager", None)
    if cm is not None:
        if hasattr(cm, "get_model_settings"):
            try:
                m_cfg = await _maybe_await(cm.get_model_settings())
                if isinstance(m_cfg, dict):
                    _add(m_cfg.get("model"))
                    for bm in m_cfg.get("backup_models") or []:
                        _add(bm)
            except Exception:
                pass
        if hasattr(cm, "get_backup_models"):
            try:
                for bm in (await _maybe_await(cm.get_backup_models())) or []:
                    _add(bm)
            except Exception:
                pass

    _add(global_raw.get("model"))
    for bm in global_raw.get("backup_models") or []:
        _add(bm)
    _add(global_raw.get("voice_llm_model"))

    raw_cache = getattr(llm_mod, "_MODELS_CACHE", {}) or {}
    now = time.monotonic()
    discovered: List[str] = []
    for _k, val in list(raw_cache.items()):
        if isinstance(val, tuple) and len(val) == 2:
            exp, ids = val
            if isinstance(exp, (int, float)) and exp > now and ids:
                for mid in ids:
                    s = str(mid or "").strip()
                    if s and s not in discovered:
                        discovered.append(s)
    for mid in sorted(discovered, key=str.lower):
        _add(mid)

    if callable(is_chat_fn):
        return [m for m in candidates if is_chat_fn(m)]
    return candidates


async def evaluate_voice_access(
    bot: Any,
    uid: int,
    guild: Any,
    *,
    is_owner: bool,
) -> Dict[str, Any]:
    """Determines whether uid can access/edit voice settings in guild and at global scope."""
    if is_owner:
        return {
            "allowed": True,
            "is_owner": True,
            "is_admin": True,
            "is_whitelisted": True,
            "can_edit_global": True,
            "role": "owner",
        }

    member = guild.get_member(uid) if hasattr(guild, "get_member") else None
    if member is None:
        return {
            "allowed": False,
            "is_owner": False,
            "is_admin": False,
            "is_whitelisted": False,
            "can_edit_global": False,
            "role": "none",
        }

    if _member_has_admin_perm(guild, uid, member):
        return {
            "allowed": True,
            "is_owner": False,
            "is_admin": True,
            "is_whitelisted": False,
            "can_edit_global": False,
            "role": "admin",
        }

    is_wl = False
    sc = _get_sabbycore(bot)
    if sc is not None and hasattr(sc, "config_manager"):
        cm = sc.config_manager
        gid = int(guild.id)
        try:
            eff = await cm.get_effective_config(guild_id=gid)
        except Exception:
            eff = {}
        role_ids = {int(r.id) for r in (getattr(member, "roles", None) or []) if getattr(r, "id", None)}

        wl_users = {int(x) for x in (eff.get("whitelist_users") or []) if str(x).isdigit()}
        wl_roles = {int(x) for x in (eff.get("whitelist_roles") or []) if str(x).isdigit()}
        tts_users = {int(x) for x in (eff.get("voice_tts_whitelist_users") or []) if str(x).isdigit()}
        tts_roles = {int(x) for x in (eff.get("voice_tts_whitelist_roles") or []) if str(x).isdigit()}

        if uid in wl_users or uid in tts_users or bool(role_ids & wl_roles) or bool(role_ids & tts_roles):
            is_wl = True

    return {
        "allowed": is_wl,
        "is_owner": False,
        "is_admin": False,
        "is_whitelisted": is_wl,
        "can_edit_global": False,
        "role": "whitelisted" if is_wl else "none",
    }


async def user_has_any_voice_access(bot: Any, uid: int, *, is_owner: bool) -> bool:
    if is_owner:
        return True
    for g in list(getattr(bot, "guilds", []) or []):
        acc = await evaluate_voice_access(bot, uid, g, is_owner=False)
        if acc["allowed"]:
            return True
    return False


def _sanitize_voice_list(raw_list: Any, *, ts_key: str, limit: int) -> List[Dict[str, Any]]:
    if not isinstance(raw_list, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        prov = str(item.get("provider") or "").strip().lower()
        vid = str(item.get("id") or "").strip()
        if prov not in ALLOWED_PROVIDERS or not vid:
            continue
        key = (prov, vid)
        if key in seen:
            continue
        seen.add(key)
        title = _sanitize_voice_title(item.get("title"), vid)
        try:
            ts_val = int(item.get(ts_key) or 0)
        except (TypeError, ValueError):
            ts_val = 0
        out.append({
            "provider": prov,
            "id": vid,
            "title": title,
            ts_key: ts_val,
        })
        if len(out) >= limit:
            break
    return out


async def _resolve_scope_voice_lists(
    cm: Any,
    global_raw: Dict[str, Any],
    guild_raw: Optional[Dict[str, Any]],
    *,
    scope: str,
    target_id: Optional[int],
    global_favs_cache: Optional[List[Dict[str, Any]]] = None,
    global_rec_cache: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    async def _read_favs(sc_name: str, tid: Optional[int], fallback_raw: Dict[str, Any]) -> List[Dict[str, Any]]:
        if cm is not None and hasattr(cm, "get_voice_favorites"):
            try:
                res = await _maybe_await(cm.get_voice_favorites(sc_name, tid))
                return _sanitize_voice_list(res, ts_key="added_at", limit=24)
            except Exception:
                pass
        return _sanitize_voice_list(fallback_raw.get("voice_favorites"), ts_key="added_at", limit=24)

    async def _read_rec(sc_name: str, tid: Optional[int], fallback_raw: Dict[str, Any]) -> List[Dict[str, Any]]:
        if cm is not None and hasattr(cm, "get_voice_recent"):
            try:
                res = await _maybe_await(cm.get_voice_recent(sc_name, tid))
                return _sanitize_voice_list(res, ts_key="used_at", limit=10)
            except Exception:
                pass
        return _sanitize_voice_list(fallback_raw.get("voice_recent"), ts_key="used_at", limit=10)

    if scope == "global":
        favs = global_favs_cache if global_favs_cache is not None else await _read_favs("global", None, global_raw)
        rec = global_rec_cache if global_rec_cache is not None else await _read_rec("global", None, global_raw)
        return favs, rec

    g_raw = guild_raw or {}
    g_favs = await _read_favs("guild", target_id, g_raw)
    if not g_favs:
        g_favs = (
            list(global_favs_cache)
            if global_favs_cache is not None
            else await _read_favs("global", None, global_raw)
        )
    g_rec = await _read_rec("guild", target_id, g_raw)
    if not g_rec:
        g_rec = (
            list(global_rec_cache)
            if global_rec_cache is not None
            else await _read_rec("global", None, global_raw)
        )
    return g_favs, g_rec


def _serialize_voice_values(
    raw: Dict[str, Any],
    *,
    fish_configured: bool,
    favorites: Optional[List[Dict[str, Any]]] = None,
    recent: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    favs_out = (
        favorites
        if favorites is not None
        else _sanitize_voice_list(raw.get("voice_favorites"), ts_key="added_at", limit=24)
    )
    rec_out = (
        recent
        if recent is not None
        else _sanitize_voice_list(raw.get("voice_recent"), ts_key="used_at", limit=10)
    )
    return {
        "voice_tts_provider": str(raw.get("voice_tts_provider") or "fish_audio").lower(),
        "fish_audio_voice_id": str(raw.get("fish_audio_voice_id") or "").strip(),
        "fish_audio_voice_title": str(raw.get("fish_audio_voice_title") or "").strip(),
        "fish_audio_model": str(raw.get("fish_audio_model") or "s2.1-pro-free").strip(),
        "fish_audio_temperature": float(raw.get("fish_audio_temperature") if raw.get("fish_audio_temperature") is not None else 0.7),
        "fish_audio_speed": float(raw.get("fish_audio_speed") if raw.get("fish_audio_speed") is not None else 1.0),
        "fish_audio_volume": float(raw.get("fish_audio_volume") if raw.get("fish_audio_volume") is not None else 0.0),
        "fish_audio_latency": str(raw.get("fish_audio_latency") or "balanced").lower(),
        "edge_tts_voice": str(raw.get("edge_tts_voice") or "en-US-AvaNeural").strip(),
        "voice_enabled": bool(raw.get("voice_enabled", True)),
        "voice_text_mode": bool(raw.get("voice_text_mode", False) or raw.get("voice_only_mode", False)),
        "voice_stt_model": str(raw.get("voice_stt_model") or "whisper-large-v3-turbo").strip(),
        "voice_llm_model": str(raw.get("voice_llm_model") or "").strip(),
        "voice_silence_timeout": float(raw.get("voice_silence_timeout") if raw.get("voice_silence_timeout") is not None else 0.45),
        "voice_vad_sensitivity": float(raw.get("voice_vad_sensitivity") if raw.get("voice_vad_sensitivity") is not None else 0.5),
        "voice_barge_in": bool(raw.get("voice_barge_in") if raw.get("voice_barge_in") is not None else False),
        "voice_thinking_sounds": bool(raw.get("voice_thinking_sounds") if raw.get("voice_thinking_sounds") is not None else True),
        "voice_backchannels": bool(raw.get("voice_backchannels") if raw.get("voice_backchannels") is not None else False),
        "voice_mood_realism": bool(raw.get("voice_mood_realism") if raw.get("voice_mood_realism") is not None else True),
        "voice_slang_normalization": bool(raw.get("voice_slang_normalization") if raw.get("voice_slang_normalization") is not None else True),
        "voice_auto_leave_seconds": int(raw.get("voice_auto_leave_seconds") if raw.get("voice_auto_leave_seconds") is not None else 180),
        "voice_favorites": favs_out,
        "voice_recent": rec_out,
        "fish_configured": fish_configured,
    }


_USER_FAVS_PATH = os.path.join(os.path.dirname(__file__), "user_voice_favorites.json")
_user_favs_cache: Optional[Dict[str, List[Dict[str, Any]]]] = None


def _load_user_favs() -> Dict[str, List[Dict[str, Any]]]:
    global _user_favs_cache
    if _user_favs_cache is not None:
        return _user_favs_cache
    try:
        with open(_USER_FAVS_PATH, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        _user_favs_cache = raw if isinstance(raw, dict) else {}
    except Exception:
        _user_favs_cache = {}
    return _user_favs_cache


def _save_user_favs(store: Dict[str, List[Dict[str, Any]]]) -> None:
    try:
        tmp = _USER_FAVS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(store, fh, indent=2)
        os.replace(tmp, _USER_FAVS_PATH)
    except Exception as exc:
        log.warning("[SabbyWeb] Could not persist user voice favorites: %s", exc)


def _get_user_favs(uid: int) -> List[Dict[str, Any]]:
    store = _load_user_favs()
    return _sanitize_voice_list(store.get(str(uid)), ts_key="added_at", limit=24)


def _is_guild_owner(guild: Any, uid: int) -> bool:
    return guild is not None and int(getattr(guild, "owner_id", 0) or 0) == uid


_OVERRIDE_KEYS = (
    "voice_tts_provider",
    "fish_audio_voice_id",
    "fish_audio_voice_title",
    "fish_audio_model",
    "fish_audio_temperature",
    "fish_audio_speed",
    "fish_audio_volume",
    "fish_audio_latency",
    "edge_tts_voice",
    "voice_text_mode",
    "voice_stt_model",
    "voice_llm_model",
    "voice_silence_timeout",
    "voice_vad_sensitivity",
    "voice_barge_in",
    "voice_thinking_sounds",
    "voice_backchannels",
    "voice_mood_realism",
    "voice_slang_normalization",
    "voice_auto_leave_seconds",
)


def _vc_participants(vc_channel: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in list(getattr(vc_channel, "members", None) or [])[:25]:
        out.append({
            "id": str(getattr(m, "id", "")),
            "name": str(getattr(m, "display_name", None) or getattr(m, "name", "Member")),
            "avatar_url": _avatar_url_of(m),
            "is_bot": bool(getattr(m, "bot", False)),
        })
    return out


def _get_live_vc_snapshot(bot: Any, sc: Any, guild: Any, member: Any) -> Dict[str, Any]:
    gid = int(guild.id)
    user_voice = getattr(member, "voice", None) if member is not None else None
    user_vc_obj = getattr(user_voice, "channel", None) if user_voice is not None else None

    vc = getattr(guild, "voice_client", None)
    is_conn = False
    if vc is not None:
        ic_fn = getattr(vc, "is_connected", None)
        is_conn = bool(ic_fn()) if callable(ic_fn) else True
    bot_vc_obj = getattr(vc, "channel", None) if is_conn else None

    same_vc = bool(
        user_vc_obj is not None
        and bot_vc_obj is not None
        and int(getattr(user_vc_obj, "id", 0)) == int(getattr(bot_vc_obj, "id", -1))
    )

    vm = getattr(sc, "voice_manager", None) if sc is not None else None
    active_sinks = getattr(vm, "active_sinks", {}) or {}
    busy_guilds = getattr(vm, "busy_guilds", set()) or set()
    listening = gid in active_sinks
    busy = gid in busy_guilds

    presence = "speaking" if busy else ("listening" if listening else "idle")
    get_pres = getattr(vm, "get_presence_state", None) if vm is not None else None
    if callable(get_pres):
        try:
            raw_pres = get_pres(gid)
            if isinstance(raw_pres, str) and raw_pres.strip():
                presence = raw_pres.strip().lower()
        except Exception:
            pass

    mood = "chill"
    get_mood = getattr(vm, "get_guild_mood", None) if vm is not None else None
    if callable(get_mood):
        try:
            raw_mood = get_mood(gid)
            if isinstance(raw_mood, str) and raw_mood.strip():
                mood = raw_mood.strip().lower()
        except Exception:
            pass

    telemetry: Optional[Dict[str, Any]] = None
    get_tel = getattr(vm, "get_last_telemetry", None) if vm is not None else None
    if callable(get_tel):
        try:
            raw_tel = get_tel(gid)
            if isinstance(raw_tel, dict):
                telemetry = dict(raw_tel)
            elif raw_tel is not None and hasattr(raw_tel, "__dict__"):
                telemetry = dict(vars(raw_tel))
        except Exception:
            telemetry = None

    focus_vc = bot_vc_obj or user_vc_obj
    voice_channels = [
        {"id": str(c.id), "name": str(getattr(c, "name", "Voice"))}
        for c in list(getattr(guild, "voice_channels", None) or [])
    ]

    return {
        "user_vc": (
            {"id": str(user_vc_obj.id), "name": str(getattr(user_vc_obj, "name", "Voice"))}
            if user_vc_obj is not None
            else None
        ),
        "bot_vc": (
            {"id": str(bot_vc_obj.id), "name": str(getattr(bot_vc_obj, "name", "Voice"))}
            if bot_vc_obj is not None
            else None
        ),
        "same_vc": same_vc,
        "listening": listening,
        "busy": busy,
        "presence": presence,
        "mood": mood,
        "telemetry": telemetry,
        "speak_queue": _get_speak_queue_snapshot(gid),
        "participants": _vc_participants(focus_vc) if focus_vc is not None else [],
        "voice_channels": voice_channels,
    }


async def build_voice_overview(bot: Any, uid: int, *, is_owner: bool) -> Dict[str, Any]:
    """Returns live voice call status and editable server/global voice config for uid."""
    sc = _get_sabbycore(bot)
    cm = getattr(sc, "config_manager", None) if sc is not None else None
    loaded = bool(sc is not None and cm is not None)

    global_raw: Dict[str, Any] = {}
    fish_configured = False
    global_favs: List[Dict[str, Any]] = []
    global_rec: List[Dict[str, Any]] = []
    if loaded:
        try:
            global_raw = await cm.config.all()
            fish_configured = bool(str(global_raw.get("fish_audio_api_key") or "").strip())
        except Exception:
            global_raw = {}
        global_favs, global_rec = await _resolve_scope_voice_lists(
            cm, global_raw, None, scope="global", target_id=None
        )

    guilds_out: List[Dict[str, Any]] = []
    unauth_same_vc: Optional[Dict[str, str]] = None

    for g in list(getattr(bot, "guilds", []) or []):
        member = g.get_member(uid) if hasattr(g, "get_member") else None
        if member is None and not is_owner:
            continue

        acc = await evaluate_voice_access(bot, uid, g, is_owner=is_owner)
        live = _get_live_vc_snapshot(bot, sc, g, member)

        if not acc["allowed"]:
            if live["same_vc"] and unauth_same_vc is None:
                unauth_same_vc = {
                    "guild_name": str(getattr(g, "name", "Server")),
                    "channel_name": live["bot_vc"]["name"] if live["bot_vc"] else "Voice",
                }
            continue

        guild_raw: Dict[str, Any] = {}
        eff_raw: Dict[str, Any] = {}
        g_favs: List[Dict[str, Any]] = []
        g_rec: List[Dict[str, Any]] = []
        if loaded:
            gid = int(g.id)
            try:
                eff_raw = await cm.get_voice_settings(guild_id=gid)
                guild_raw = await cm.config.guild_from_id(gid).all()
            except Exception:
                eff_raw = {}
                guild_raw = {}
            g_favs, g_rec = await _resolve_scope_voice_lists(
                cm,
                global_raw,
                guild_raw,
                scope="guild",
                target_id=gid,
                global_favs_cache=global_favs,
                global_rec_cache=global_rec,
            )

        overrides_active = bool(guild_raw.get("override_global", False))
        has_overrides = {
            k: bool(overrides_active and guild_raw.get(k) is not None)
            for k in _OVERRIDE_KEYS
        }

        guilds_out.append({
            "id": str(g.id),
            "name": str(getattr(g, "name", "Server")),
            "icon_url": _guild_icon_url(g),
            "access_role": acc["role"],
            "can_edit_global": acc["can_edit_global"],
            "can_star_guild": bool(is_owner or _is_guild_owner(g, uid)),
            "live": live,
            "voice_settings": _serialize_voice_values(
                eff_raw,
                fish_configured=fish_configured,
                favorites=g_favs,
                recent=g_rec,
            ),
            "has_overrides": has_overrides,
        })

    # Sort: same_vc first, then bot_vc connected, then user_vc connected, then alphabetical
    guilds_out.sort(
        key=lambda item: (
            0 if item["live"]["same_vc"] else 1,
            0 if item["live"]["bot_vc"] else 1,
            0 if item["live"]["user_vc"] else 1,
            item["name"].lower(),
        )
    )

    resp: Dict[str, Any] = {
        "loaded": loaded,
        "is_owner": is_owner,
        "fish_configured": fish_configured,
        "guilds": guilds_out,
        "user_favorites": _get_user_favs(uid),
        "unauthorized_in_call": unauth_same_vc,
    }
    if is_owner and loaded:
        resp["global_settings"] = _serialize_voice_values(
            global_raw,
            fish_configured=fish_configured,
            favorites=global_favs,
            recent=global_rec,
        )
        resp["available_llm_models"] = await _collect_available_llm_models(sc, global_raw)
    return resp


async def patch_voice_settings(
    bot: Any,
    uid: int,
    guild_id: int,
    body: Any,
    *,
    is_owner: bool,
) -> Dict[str, Any]:
    """Updates server-scoped (default) or global-scoped (owner-only) voice & TTS settings."""
    if not isinstance(body, dict):
        raise VoiceValidationError("Request body must be a JSON object.")

    scope = str(body.get("scope") or "guild").strip().lower()
    if scope not in ("guild", "global"):
        raise VoiceValidationError("Scope must be 'guild' or 'global'.")
    if scope == "global" and not is_owner:
        raise VoiceForbiddenError("Global voice settings are restricted to bot owners.")

    sc = _get_sabbycore(bot)
    if sc is None or not hasattr(sc, "config_manager"):
        raise VoiceValidationError("SabbyCore cog is not currently loaded.")
    cm = sc.config_manager

    guild = bot.get_guild(guild_id) if hasattr(bot, "get_guild") else None
    if scope == "guild":
        if guild is None:
            raise VoiceValidationError("Server not found.")
        acc = await evaluate_voice_access(bot, uid, guild, is_owner=is_owner)
        if not acc["allowed"]:
            raise VoiceForbiddenError("Only admins, whitelisted users, or bot owners can change server voice settings.")

    if body.get("reset_overrides") and scope == "guild":
        if hasattr(cm, "reset_guild_voice_overrides"):
            await cm.reset_guild_voice_overrides(guild_id)
        else:
            grp = cm.config.guild_from_id(guild_id)
            for key in _OVERRIDE_KEYS:
                if key == "voice_text_mode":
                    continue
                await grp.set_raw(key, value=None)
        log.info("[SabbyWeb AUDIT] uid=%s reset voice overrides for guild=%s", uid, guild_id)
        return await build_voice_overview(bot, uid, is_owner=is_owner)

    settings_patch = body.get("settings")
    if not isinstance(settings_patch, dict) or not settings_patch:
        raise VoiceValidationError("Field 'settings' must be a non-empty object.")

    if not is_owner:
        for owner_key in OWNER_ONLY_VOICE_FIELDS:
            if owner_key in settings_patch:
                raise VoiceForbiddenError(f"Setting '{owner_key}' is restricted to bot owners.")

    target_id = guild_id if scope == "guild" else None
    validated: Dict[str, Any] = {}

    if "voice_tts_provider" in settings_patch:
        prov = str(settings_patch["voice_tts_provider"] or "").strip().lower()
        if prov not in ALLOWED_PROVIDERS:
            raise VoiceValidationError("Invalid voice engine mode.")
        validated["voice_tts_provider"] = prov

    if "fish_audio_voice_id" in settings_patch:
        raw_vid = settings_patch["fish_audio_voice_id"]
        if raw_vid is not None and not isinstance(raw_vid, str):
            raise VoiceValidationError("Invalid voice reference ID format.")
        vid = str(raw_vid or "").strip()
        if vid and not VOICE_ID_RE.match(vid):
            raise VoiceValidationError("Invalid voice reference ID format.")
        validated["fish_audio_voice_id"] = vid

    if "fish_audio_voice_title" in settings_patch:
        vtitle = _sanitize_voice_title(settings_patch["fish_audio_voice_title"], "")
        validated["fish_audio_voice_title"] = vtitle

    if "fish_audio_model" in settings_patch:
        mod_name = str(settings_patch["fish_audio_model"] or "").strip()
        if not MODEL_NAME_RE.match(mod_name):
            raise VoiceValidationError("Invalid voice model name.")
        validated["fish_audio_model"] = mod_name

    if "fish_audio_temperature" in settings_patch:
        validated["fish_audio_temperature"] = _validate_bounded_float(
            settings_patch["fish_audio_temperature"],
            min_val=0.1,
            max_val=1.0,
            type_err="temperature must be a number between 0.1 and 1.0.",
            range_err="temperature must be between 0.1 and 1.0.",
        )

    if "fish_audio_speed" in settings_patch:
        validated["fish_audio_speed"] = _validate_bounded_float(
            settings_patch["fish_audio_speed"],
            min_val=0.5,
            max_val=2.0,
            type_err="speed must be a number between 0.5 and 2.0.",
            range_err="speed must be between 0.5 and 2.0.",
        )

    if "fish_audio_volume" in settings_patch:
        validated["fish_audio_volume"] = _validate_bounded_float(
            settings_patch["fish_audio_volume"],
            min_val=-20.0,
            max_val=20.0,
            type_err="volume must be a number between -20 and 20.",
            range_err="volume must be between -20 and 20 dB.",
        )

    if "fish_audio_latency" in settings_patch:
        lat = str(settings_patch["fish_audio_latency"] or "").strip().lower()
        if lat not in ALLOWED_LATENCIES:
            raise VoiceValidationError("Invalid latency (use 'normal', 'balanced', or 'low').")
        validated["fish_audio_latency"] = lat

    if "edge_tts_voice" in settings_patch:
        ev = str(settings_patch["edge_tts_voice"] or "").strip()
        if not EDGE_VOICE_RE.match(ev):
            raise VoiceValidationError("Invalid voice identifier.")
        validated["edge_tts_voice"] = ev

    if "voice_text_mode" in settings_patch:
        raw_vtm = settings_patch["voice_text_mode"]
        if not isinstance(raw_vtm, bool):
            raise VoiceValidationError("Setting 'voice_text_mode' must be a boolean.")
        validated["voice_text_mode"] = raw_vtm

    if "voice_stt_model" in settings_patch:
        raw_stt = settings_patch["voice_stt_model"]
        if not isinstance(raw_stt, str) or raw_stt.strip() not in ALLOWED_STT_MODELS:
            raise VoiceValidationError("Invalid STT model (use 'whisper-large-v3-turbo' or 'whisper-large-v3').")
        validated["voice_stt_model"] = raw_stt.strip()

    if "voice_llm_model" in settings_patch:
        raw_llm = settings_patch["voice_llm_model"]
        if not isinstance(raw_llm, str):
            raise VoiceValidationError("Voice LLM model must be a string.")
        llm_model = raw_llm.strip()
        if llm_model and not VOICE_LLM_MODEL_RE.match(llm_model):
            raise VoiceValidationError("Invalid Voice LLM model identifier.")
        validated["voice_llm_model"] = llm_model

    if "voice_silence_timeout" in settings_patch:
        validated["voice_silence_timeout"] = _validate_bounded_float(
            settings_patch["voice_silence_timeout"],
            min_val=0.35,
            max_val=1.2,
            type_err="Silence timeout must be a number between 0.35 and 1.2.",
            range_err="Silence timeout must be between 0.35 and 1.2 seconds.",
        )

    if "voice_vad_sensitivity" in settings_patch:
        validated["voice_vad_sensitivity"] = _validate_bounded_float(
            settings_patch["voice_vad_sensitivity"],
            min_val=0.0,
            max_val=1.0,
            type_err="VAD sensitivity must be a number between 0.0 and 1.0.",
            range_err="VAD sensitivity must be between 0.0 and 1.0.",
        )

    if "voice_auto_leave_seconds" in settings_patch:
        raw_al = settings_patch["voice_auto_leave_seconds"]
        if isinstance(raw_al, bool):
            raise VoiceValidationError("Auto-leave timeout must be an integer between 0 and 1800.")
        if isinstance(raw_al, int):
            al_val = raw_al
        elif isinstance(raw_al, float):
            if not math.isfinite(raw_al) or not raw_al.is_integer():
                raise VoiceValidationError("Auto-leave timeout must be an integer between 0 and 1800.")
            al_val = int(raw_al)
        elif isinstance(raw_al, str) and raw_al.strip().lstrip("+-").isdigit():
            al_val = int(raw_al.strip())
        else:
            raise VoiceValidationError("Auto-leave timeout must be an integer between 0 and 1800.")
        if not (0 <= al_val <= 1800):
            raise VoiceValidationError("Auto-leave timeout must be between 0 and 1800 seconds.")
        validated["voice_auto_leave_seconds"] = al_val

    for bkey in VOICE_BOOL_FIELDS:
        if bkey in settings_patch:
            raw_b = settings_patch[bkey]
            if not isinstance(raw_b, bool):
                raise VoiceValidationError(f"Setting '{bkey}' must be a boolean.")
            validated[bkey] = raw_b

    if not validated:
        raise VoiceValidationError("No recognized voice settings provided.")

    prev_fish_id = ""
    prev_edge_id = ""
    if hasattr(cm, "record_voice_recent") and (
        "fish_audio_voice_id" in validated or "edge_tts_voice" in validated
    ):
        try:
            prev_cfg = (
                await cm.get_voice_settings(guild_id=guild_id)
                if scope == "guild"
                else await cm.config.all()
            )
            prev_fish_id = str(prev_cfg.get("fish_audio_voice_id") or "").strip()
            prev_edge_id = str(prev_cfg.get("edge_tts_voice") or "").strip()
        except Exception:
            pass

    async def _set_raw_fallback(key: str, val: Any) -> None:
        grp = cm.config.guild_from_id(guild_id) if scope == "guild" else cm.config
        await grp.set_raw(key, value=val)
        if scope == "guild":
            await grp.set_raw("override_global", value=True)

    updated_keys: List[str] = []

    if "voice_tts_provider" in validated:
        await cm.set_voice_tts_provider(validated["voice_tts_provider"], scope=scope, target_id=target_id)
        updated_keys.append("voice_tts_provider")

    if "fish_audio_voice_id" in validated:
        await cm.set_fish_audio_voice_id(validated["fish_audio_voice_id"], scope=scope, target_id=target_id)
        updated_keys.append("fish_audio_voice_id")

    if "fish_audio_voice_title" in validated:
        if hasattr(cm, "set_fish_audio_voice_title"):
            await cm.set_fish_audio_voice_title(validated["fish_audio_voice_title"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("fish_audio_voice_title", validated["fish_audio_voice_title"])
        updated_keys.append("fish_audio_voice_title")

    if "fish_audio_model" in validated:
        await cm.set_fish_audio_model(validated["fish_audio_model"], scope=scope, target_id=target_id)
        updated_keys.append("fish_audio_model")

    if "fish_audio_temperature" in validated:
        await cm.set_fish_audio_temperature(validated["fish_audio_temperature"], scope=scope, target_id=target_id)
        updated_keys.append("fish_audio_temperature")

    if "fish_audio_speed" in validated:
        await cm.set_fish_audio_speed(validated["fish_audio_speed"], scope=scope, target_id=target_id)
        updated_keys.append("fish_audio_speed")

    if "fish_audio_volume" in validated:
        if hasattr(cm, "set_fish_audio_volume"):
            await cm.set_fish_audio_volume(validated["fish_audio_volume"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("fish_audio_volume", validated["fish_audio_volume"])
        updated_keys.append("fish_audio_volume")

    if "fish_audio_latency" in validated:
        await cm.set_fish_audio_latency(validated["fish_audio_latency"], scope=scope, target_id=target_id)
        updated_keys.append("fish_audio_latency")

    if "edge_tts_voice" in validated:
        if hasattr(cm, "set_edge_tts_voice"):
            await cm.set_edge_tts_voice(validated["edge_tts_voice"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("edge_tts_voice", validated["edge_tts_voice"])
        updated_keys.append("edge_tts_voice")

    if "voice_text_mode" in validated:
        await cm.set_voice_text_mode(validated["voice_text_mode"], guild_id=guild_id if scope == "guild" else None)
        updated_keys.append("voice_text_mode")

    if "voice_stt_model" in validated:
        if hasattr(cm, "set_voice_stt_model"):
            await cm.set_voice_stt_model(validated["voice_stt_model"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("voice_stt_model", validated["voice_stt_model"])
        updated_keys.append("voice_stt_model")

    if "voice_llm_model" in validated:
        if hasattr(cm, "set_voice_llm_model"):
            await cm.set_voice_llm_model(validated["voice_llm_model"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("voice_llm_model", validated["voice_llm_model"])
        updated_keys.append("voice_llm_model")

    if "voice_silence_timeout" in validated:
        if hasattr(cm, "set_voice_silence_timeout"):
            await cm.set_voice_silence_timeout(validated["voice_silence_timeout"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("voice_silence_timeout", validated["voice_silence_timeout"])
        updated_keys.append("voice_silence_timeout")

    if "voice_vad_sensitivity" in validated:
        if hasattr(cm, "set_voice_vad_sensitivity"):
            await cm.set_voice_vad_sensitivity(validated["voice_vad_sensitivity"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("voice_vad_sensitivity", validated["voice_vad_sensitivity"])
        updated_keys.append("voice_vad_sensitivity")

    if "voice_auto_leave_seconds" in validated:
        if hasattr(cm, "set_voice_auto_leave_seconds"):
            await cm.set_voice_auto_leave_seconds(validated["voice_auto_leave_seconds"], scope=scope, target_id=target_id)
        else:
            await _set_raw_fallback("voice_auto_leave_seconds", validated["voice_auto_leave_seconds"])
        updated_keys.append("voice_auto_leave_seconds")

    for bkey in VOICE_BOOL_FIELDS:
        if bkey in validated:
            if hasattr(cm, "set_voice_bool_option"):
                await cm.set_voice_bool_option(bkey, validated[bkey], scope=scope, target_id=target_id)
            else:
                await _set_raw_fallback(bkey, validated[bkey])
            updated_keys.append(bkey)

    if hasattr(cm, "record_voice_recent"):
        now_ts = int(time.time())
        if "fish_audio_voice_id" in validated:
            new_fid = validated["fish_audio_voice_id"]
            if new_fid and new_fid != prev_fish_id:
                new_title = validated.get("fish_audio_voice_title") or new_fid
                try:
                    await _maybe_await(
                        cm.record_voice_recent(
                            {
                                "provider": "fish_audio",
                                "id": new_fid,
                                "title": new_title,
                                "used_at": now_ts,
                            },
                            scope=scope,
                            target_id=target_id,
                        )
                    )
                except Exception:
                    pass
        if "edge_tts_voice" in validated:
            new_eid = validated["edge_tts_voice"]
            if new_eid and new_eid != prev_edge_id:
                try:
                    await _maybe_await(
                        cm.record_voice_recent(
                            {
                                "provider": "edge_tts",
                                "id": new_eid,
                                "title": new_eid,
                                "used_at": now_ts,
                            },
                            scope=scope,
                            target_id=target_id,
                        )
                    )
                except Exception:
                    pass

    log.info(
        "[SabbyWeb AUDIT] uid=%s updated voice scope=%s guild=%s keys=%s",
        uid,
        scope,
        guild_id if scope == "guild" else "GLOBAL",
        updated_keys,
    )
    return await build_voice_overview(bot, uid, is_owner=is_owner)


async def update_voice_favorite(
    bot: Any,
    uid: int,
    guild_id: int,
    body: Any,
    *,
    is_owner: bool,
) -> Dict[str, Any]:
    """Adds or removes a starred voice: user (personal), guild (bot/server owner), or global (bot owner)."""
    if not isinstance(body, dict):
        raise VoiceValidationError("Request body must be a JSON object.")

    scope = str(body.get("scope") or "user").strip().lower()
    if scope not in ("user", "guild", "global"):
        raise VoiceValidationError("Scope must be 'user', 'guild', or 'global'.")

    if scope == "global" and not is_owner:
        raise VoiceForbiddenError("Only bot owners can star voices for all servers.")

    sc = _get_sabbycore(bot)
    cm = getattr(sc, "config_manager", None) if sc is not None else None
    if scope in ("guild", "global") and (sc is None or cm is None):
        raise VoiceValidationError("SabbyCore cog is not currently loaded.")

    if scope == "guild":
        guild = bot.get_guild(guild_id) if hasattr(bot, "get_guild") else None
        if guild is None:
            raise VoiceValidationError("Server not found.")
        if not is_owner and not _is_guild_owner(guild, uid):
            raise VoiceForbiddenError("Only the server owner or bot owner can star voices for this server.")
    elif scope == "user":
        if not await user_has_any_voice_access(bot, uid, is_owner=is_owner):
            raise VoiceForbiddenError("Voice Panel access required to star voices.")

    action = str(body.get("action") or "").strip().lower()
    if action not in ("add", "remove"):
        raise VoiceValidationError("Action must be 'add' or 'remove'.")

    voice = body.get("voice")
    if not isinstance(voice, dict):
        raise VoiceValidationError("Field 'voice' must be an object.")

    provider = str(voice.get("provider") or "").strip().lower()
    if provider not in ALLOWED_PROVIDERS:
        raise VoiceValidationError("Invalid voice engine mode.")

    vid = str(voice.get("id") or "").strip()
    if provider == "fish_audio":
        if not VOICE_ID_RE.match(vid):
            raise VoiceValidationError("Invalid voice reference ID format.")
    else:
        if not EDGE_VOICE_RE.match(vid):
            raise VoiceValidationError("Invalid voice identifier.")

    title = _sanitize_voice_title(voice.get("title"), vid)

    if scope == "user":
        store = _load_user_favs()
        current = _sanitize_voice_list(store.get(str(uid)), ts_key="added_at", limit=24)
        current = [item for item in current if not (item["provider"] == provider and item["id"] == vid)]
        if action == "add":
            current.insert(0, {
                "provider": provider,
                "id": vid,
                "title": title,
                "added_at": int(time.time()),
            })
        store[str(uid)] = current[:24]
        _save_user_favs(store)
    else:
        target_id = guild_id if scope == "guild" else None
        if action == "add":
            entry = {
                "provider": provider,
                "id": vid,
                "title": title,
                "added_at": int(time.time()),
            }
            if hasattr(cm, "add_voice_favorite"):
                await _maybe_await(cm.add_voice_favorite(entry, scope=scope, target_id=target_id))
            else:
                grp = cm.config.guild_from_id(guild_id) if scope == "guild" else cm.config
                raw = await grp.all()
                current = _sanitize_voice_list(raw.get("voice_favorites"), ts_key="added_at", limit=24)
                current = [item for item in current if not (item["provider"] == provider and item["id"] == vid)]
                current.insert(0, entry)
                await grp.set_raw("voice_favorites", value=current[:24])
        else:
            if hasattr(cm, "remove_voice_favorite"):
                await _maybe_await(cm.remove_voice_favorite(provider, vid, scope=scope, target_id=target_id))
            else:
                grp = cm.config.guild_from_id(guild_id) if scope == "guild" else cm.config
                raw = await grp.all()
                current = _sanitize_voice_list(raw.get("voice_favorites"), ts_key="added_at", limit=24)
                current = [item for item in current if not (item["provider"] == provider and item["id"] == vid)]
                await grp.set_raw("voice_favorites", value=current)

    log.info(
        "[SabbyWeb AUDIT] uid=%s voice favorite action=%s scope=%s guild=%s provider=%s id=%s",
        uid,
        action,
        scope,
        guild_id if scope == "guild" else "GLOBAL",
        provider,
        vid,
    )
    return await build_voice_overview(bot, uid, is_owner=is_owner)


async def search_fish_audio_models(
    bot: Any,
    *,
    query: str = "",
    language: str = "",
    gender: str = "",
    sort_by: str = "score",
    page: int = 1,
    page_size: int = 12,
    self_only: bool = False,
    is_owner: bool = False,
    session: Optional[aiohttp.ClientSession] = None,
) -> Dict[str, Any]:
    """Searches public (or owner's private) Fish Audio voice models with 60s caching."""
    clean_q = str(query or "").strip()[:80]
    clean_lang = str(language or "").strip().lower()
    if clean_lang and not LANG_CODE_RE.match(clean_lang):
        clean_lang = ""
    clean_gender = str(gender or "").strip().lower()
    if clean_gender not in ALLOWED_GENDERS:
        clean_gender = ""
    clean_sort = str(sort_by or "score").strip().lower()
    if clean_sort not in ALLOWED_SORTS:
        clean_sort = "score"
    clean_page = max(1, min(20, int(page or 1)))
    clean_size = max(1, min(20, int(page_size or 12)))
    use_self = bool(self_only and is_owner)

    cache_key = (clean_q.lower(), clean_lang, clean_gender, clean_sort, clean_page, clean_size, use_self)
    now = time.monotonic()
    cached = _fish_search_cache.get(cache_key)
    if cached and cached[0] > now:
        return cached[1]

    sc = _get_sabbycore(bot)
    api_key = ""
    if sc is not None and hasattr(sc, "config_manager"):
        try:
            api_key = str(await sc.config_manager.get_fish_audio_api_key() or "").strip()
        except Exception:
            api_key = ""

    params: Dict[str, Any] = {
        "page_number": clean_page,
        "page_size": clean_size,
        "sort_by": clean_sort,
    }
    if clean_q:
        params["title"] = clean_q
    if clean_lang:
        params["language"] = clean_lang
    if clean_gender:
        params["tag"] = clean_gender
    if use_self:
        params["self"] = "true"

    headers: Dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    owns_session = session is None
    client = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
    try:
        async with client.get(FISH_MODEL_SEARCH_URL, params=params, headers=headers) as resp:
            if resp.status != 200:
                raise VoiceValidationError(f"Voice database search returned HTTP {resp.status}.")
            raw = await resp.json()
    finally:
        if owns_session:
            await client.close()

    items_out: List[Dict[str, Any]] = []
    for it in raw.get("items") or []:
        if not isinstance(it, dict):
            continue
        mid = str(it.get("_id") or "").strip()
        if not mid:
            continue
        samples = it.get("samples") if isinstance(it.get("samples"), list) else []
        first_sample = samples[0] if samples and isinstance(samples[0], dict) else {}
        sample_url = _safe_sample_url(first_sample.get("audio"))
        items_out.append({
            "id": mid,
            "title": str(it.get("title") or "Untitled Voice").strip()[:120],
            "languages": [str(l) for l in (it.get("languages") or [])[:5]],
            "tags": [str(t) for t in (it.get("tags") or [])[:6]],
            "likes": int(it.get("like_count") or 0),
            "uses": int(it.get("task_count") or 0),
            "sample_text": str(first_sample.get("text") or "").strip()[:240],
            "sample_url": sample_url,
            "has_sample": bool(sample_url),
        })

    result = {
        "items": items_out,
        "total": int(raw.get("total") or len(items_out)),
        "page": clean_page,
        "page_size": clean_size,
        "has_more": bool(raw.get("has_more", False)),
    }

    if len(_fish_search_cache) >= _FISH_CACHE_MAX:
        # Evict oldest entry
        oldest = min(_fish_search_cache.items(), key=lambda kv: kv[1][0])[0]
        _fish_search_cache.pop(oldest, None)
    _fish_search_cache[cache_key] = (now + _FISH_CACHE_TTL, result)
    return result


async def list_edge_tts_voices(
    *,
    query: str = "",
    language: str = "",
    gender: str = "",
) -> Dict[str, Any]:
    """Returns cached Edge-TTS neural voices filtered by query, language prefix, and gender."""
    now = time.monotonic()
    voices_list: List[Dict[str, str]] = _edge_voices_cache["voices"]
    if not voices_list or _edge_voices_cache["expires"] <= now:
        try:
            import edge_tts  # type: ignore[import-not-found]
            raw_voices = await edge_tts.list_voices()
        except Exception as exc:
            raise VoiceValidationError(f"Could not load standard voice library: {_clean_err(exc)}") from exc

        cleaned: List[Dict[str, str]] = []
        for v in raw_voices or []:
            if not isinstance(v, dict):
                continue
            sn = str(v.get("ShortName") or "").strip()
            if not sn:
                continue
            friendly = str(v.get("FriendlyName") or sn).replace("Microsoft ", "").replace(" Online (Natural)", "").strip()
            cleaned.append({
                "short_name": sn,
                "name": friendly,
                "locale": str(v.get("Locale") or ""),
                "gender": str(v.get("Gender") or ""),
            })
        cleaned.sort(key=lambda item: (0 if item["locale"].startswith("en-") else 1, item["locale"], item["name"]))
        voices_list = cleaned
        _edge_voices_cache["voices"] = cleaned
        _edge_voices_cache["expires"] = now + _EDGE_CACHE_TTL

    q = str(query or "").strip().lower()
    lang = str(language or "").strip().lower()
    gen = str(gender or "").strip().lower()

    matches = []
    for v in voices_list:
        if lang and not v["locale"].lower().startswith(lang):
            continue
        if gen and v["gender"].lower() != gen:
            continue
        if q and q not in v["short_name"].lower() and q not in v["name"].lower() and q not in v["locale"].lower():
            continue
        matches.append(v)

    return {
        "total": len(matches),
        "items": matches[:80],
    }


async def synthesize_voice_preview(bot: Any, body: Any, *, is_owner: bool = False) -> bytes:
    """Synthesizes a short MP3 audio preview in memory without exposing upstream API keys."""
    if not isinstance(body, dict):
        raise VoiceValidationError("Request body must be a JSON object.")

    provider = str(body.get("provider") or "edge_tts").strip().lower()
    if provider not in ALLOWED_PROVIDERS:
        raise VoiceValidationError("Invalid preview provider.")

    text = str(body.get("text") or DEFAULT_PREVIEW_TEXT).strip()
    if not text:
        text = DEFAULT_PREVIEW_TEXT
    if len(text) > MAX_PREVIEW_CHARS:
        raise VoiceValidationError(f"Preview text must be at most {MAX_PREVIEW_CHARS} characters.")

    tts_mod = _find_tts_module()
    if tts_mod is None:
        raise VoiceValidationError("Voice synthesis module unavailable.")

    out_path: Optional[str] = None
    try:
        if provider == "fish_audio":
            sc = _get_sabbycore(bot)
            if sc is None or not hasattr(sc, "config_manager"):
                raise VoiceValidationError("SabbyCore is not loaded.")
            api_key = str(await sc.config_manager.get_fish_audio_api_key() or "").strip()
            if not api_key:
                raise VoiceValidationError("Studio voice service is not configured on the bot.")

            voice_id = str(body.get("fish_audio_voice_id") or "").strip()
            if voice_id and not VOICE_ID_RE.match(voice_id):
                raise VoiceValidationError("Invalid voice reference ID.")
            if is_owner:
                model = str(body.get("fish_audio_model") or "s2.1-pro-free").strip()
                if not MODEL_NAME_RE.match(model):
                    raise VoiceValidationError("Invalid voice model.")
                latency = str(body.get("fish_audio_latency") or "balanced").strip().lower()
                if latency not in ALLOWED_LATENCIES:
                    latency = "balanced"
            else:
                model = "s2.1-pro-free"
                latency = "balanced"
                try:
                    global_raw = await sc.config_manager.config.all()
                    cfg_model = str(global_raw.get("fish_audio_model") or "").strip()
                    cfg_lat = str(global_raw.get("fish_audio_latency") or "").strip().lower()
                    if cfg_model and MODEL_NAME_RE.match(cfg_model):
                        model = cfg_model
                    if cfg_lat in ALLOWED_LATENCIES:
                        latency = cfg_lat
                except Exception:
                    pass
            raw_temp = body.get("fish_audio_temperature")
            temperature = (
                0.7
                if raw_temp is None
                else _validate_bounded_float(
                    raw_temp,
                    min_val=0.1,
                    max_val=1.0,
                    type_err="temperature must be a number between 0.1 and 1.0.",
                    range_err="temperature must be between 0.1 and 1.0.",
                )
            )
            raw_spd = body.get("fish_audio_speed")
            speed = (
                1.0
                if raw_spd is None
                else _validate_bounded_float(
                    raw_spd,
                    min_val=0.5,
                    max_val=2.0,
                    type_err="speed must be a number between 0.5 and 2.0.",
                    range_err="speed must be between 0.5 and 2.0.",
                )
            )
            raw_vol = body.get("fish_audio_volume")
            volume = (
                0.0
                if raw_vol is None
                else _validate_bounded_float(
                    raw_vol,
                    min_val=-20.0,
                    max_val=20.0,
                    type_err="volume must be a number between -20 and 20.",
                    range_err="volume must be between -20 and 20 dB.",
                )
            )

            out_path = await tts_mod.synthesize_fish_audio(
                text=text,
                api_key=api_key,
                voice_id=voice_id or None,
                model=model,
                temperature=temperature,
                speed=speed,
                volume=volume,
                latency=latency,
            )
        else:
            edge_voice = str(body.get("edge_tts_voice") or "en-US-AvaNeural").strip()
            if not EDGE_VOICE_RE.match(edge_voice):
                raise VoiceValidationError("Invalid voice name.")
            out_path = await tts_mod.synthesize_edge_tts(text=text, voice=edge_voice)

        with open(out_path, "rb") as fh:
            audio_bytes = fh.read(MAX_AUDIO_PREVIEW_BYTES + 1)
        if not audio_bytes:
            raise VoiceValidationError("Synthesized preview audio was empty.")
        if len(audio_bytes) > MAX_AUDIO_PREVIEW_BYTES:
            raise VoiceValidationError("Synthesized preview exceeded maximum allowed size.")
        return audio_bytes
    except (VoiceValidationError, VoiceForbiddenError):
        raise
    except Exception as exc:
        log.warning("[SabbyWeb] Voice preview synthesis error (provider=%s): %s", provider, exc)
        raise VoiceValidationError(f"Preview synthesis failed: {_clean_err(exc)}") from exc
    finally:
        if out_path and os.path.exists(out_path):
            try:
                os.unlink(out_path)
            except OSError:
                pass


_SPEAK_QUEUE_MAX = 25
_speak_queues: Dict[int, List[Dict[str, Any]]] = {}
_speak_current: Dict[int, Dict[str, Any]] = {}
_speak_workers: Dict[int, asyncio.Task[None]] = {}
_speak_seq = 0


def _get_speak_queue_snapshot(guild_id: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    cur = _speak_current.get(guild_id)
    if cur is not None:
        out.append({
            "id": cur["id"],
            "author_id": cur["author_id"],
            "author_name": cur["author_name"],
            "avatar_url": cur["avatar_url"],
            "text": cur["text"],
            "status": "speaking",
            "queued_at": cur["queued_at"],
        })
    for item in _speak_queues.get(guild_id, []):
        out.append({
            "id": item["id"],
            "author_id": item["author_id"],
            "author_name": item["author_name"],
            "avatar_url": item["avatar_url"],
            "text": item["text"],
            "status": "queued",
            "queued_at": item["queued_at"],
        })
    return out


async def _run_speak_queue_worker(guild_id: int, guild: Any, vm: Any) -> None:
    try:
        while True:
            q = _speak_queues.get(guild_id)
            if not q:
                break
            item = q.pop(0)
            _speak_current[guild_id] = item
            try:
                await vm.speak_text(guild, item["text"], author=item.get("_member"))
            except Exception as exc:
                log.warning("[SabbyWeb] Queued speak_text failed in guild=%s: %s", guild_id, exc)
            finally:
                _speak_current.pop(guild_id, None)
            await asyncio.sleep(0.05)
    finally:
        _speak_current.pop(guild_id, None)
        _speak_workers.pop(guild_id, None)


async def run_voice_channel_action(
    bot: Any,
    uid: int,
    guild_id: int,
    body: Any,
    *,
    is_owner: bool,
) -> Dict[str, Any]:
    """Executes live VC actions (join, leave, say, clear_queue) for authorized users."""
    global _speak_seq
    if not isinstance(body, dict):
        raise VoiceValidationError("Request body must be a JSON object.")
    action = str(body.get("action") or "").strip().lower()
    if action not in ("join", "leave", "say", "clear_queue"):
        raise VoiceValidationError("Invalid action (use 'join', 'leave', 'say', or 'clear_queue').")

    guild = bot.get_guild(guild_id) if hasattr(bot, "get_guild") else None
    if guild is None:
        raise VoiceValidationError("Server not found.")

    acc = await evaluate_voice_access(bot, uid, guild, is_owner=is_owner)
    if not acc["allowed"]:
        raise VoiceForbiddenError("Only admins, whitelisted users, or bot owners can control Sabby's voice call.")

    sc = _get_sabbycore(bot)
    vm = getattr(sc, "voice_manager", None) if sc is not None else None
    if vm is None:
        raise VoiceValidationError("SabbyCore VoiceManager is not available.")

    member = guild.get_member(uid) if hasattr(guild, "get_member") else None
    if action == "join":
        target_ch = None
        req_cid = body.get("channel_id")
        if req_cid:
            try:
                cid = int(str(req_cid).strip())
            except ValueError as exc:
                raise VoiceValidationError("Invalid channel_id.") from exc
            target_ch = next((c for c in (getattr(guild, "voice_channels", None) or []) if int(c.id) == cid), None)
            if target_ch is None:
                raise VoiceValidationError("Selected voice channel does not belong to this server.")
        else:
            uv = getattr(member, "voice", None) if member is not None else None
            target_ch = getattr(uv, "channel", None) if uv is not None else None
        if target_ch is None:
            raise VoiceValidationError("Join a voice channel in Discord first, or pick a channel to summon Sabby.")
        _vc, msg = await vm.join_channel(target_ch)
        log.info("[SabbyWeb AUDIT] uid=%s voice action=join guild=%s ch=%s", uid, guild_id, target_ch.id)
        return {"ok": True, "message": msg, "voice": await build_voice_overview(bot, uid, is_owner=is_owner)}

    if action == "leave":
        _speak_queues.pop(guild_id, None)
        _speak_current.pop(guild_id, None)
        worker = _speak_workers.pop(guild_id, None)
        if worker and not worker.done():
            worker.cancel()
        msg = await vm.leave_channel(guild)
        log.info("[SabbyWeb AUDIT] uid=%s voice action=leave guild=%s", uid, guild_id)
        return {"ok": True, "message": msg, "voice": await build_voice_overview(bot, uid, is_owner=is_owner)}

    if action == "clear_queue":
        cleared = len(_speak_queues.get(guild_id, []))
        _speak_queues[guild_id] = []
        log.info("[SabbyWeb AUDIT] uid=%s voice action=clear_queue guild=%s cleared=%d", uid, guild_id, cleared)
        return {"ok": True, "message": f"Cleared {cleared} queued message(s).", "voice": await build_voice_overview(bot, uid, is_owner=is_owner)}

    text = str(body.get("text") or "").strip()
    if not text or len(text) > MAX_PREVIEW_CHARS:
        raise VoiceValidationError(f"Spoken text must be 1 to {MAX_PREVIEW_CHARS} characters.")

    vc = getattr(guild, "voice_client", None)
    bot_conn = bool(vc and getattr(vc, "is_connected", lambda: False)())
    user_vc = getattr(getattr(member, "voice", None), "channel", None) if member is not None else None
    if not bot_conn and user_vc is None:
        raise VoiceValidationError("Could not speak in voice channel. Make sure you or Sabby are in a call.")

    q = _speak_queues.setdefault(guild_id, [])
    if len(q) >= _SPEAK_QUEUE_MAX:
        raise VoiceValidationError(f"Speak queue is full ({_SPEAK_QUEUE_MAX} messages max). Wait a moment and try again.")

    _speak_seq += 1
    author_name = str(getattr(member, "display_name", None) or getattr(member, "name", None) or f"User {uid}")
    entry: Dict[str, Any] = {
        "id": str(_speak_seq),
        "author_id": str(uid),
        "author_name": author_name[:64],
        "avatar_url": _avatar_url_of(member) if member is not None else None,
        "text": text,
        "queued_at": int(time.time()),
        "_member": member,
    }
    q.append(entry)
    pos = len(q) + (1 if guild_id in _speak_current else 0)

    worker = _speak_workers.get(guild_id)
    if worker is None or worker.done():
        _speak_workers[guild_id] = asyncio.create_task(
            _run_speak_queue_worker(guild_id, guild, vm),
            name=f"sabbyweb-speak-queue-{guild_id}",
        )
        msg = "Speaking now in voice channel."
    else:
        msg = f"Queued #{pos} in voice channel."

    await asyncio.sleep(0)
    log.info("[SabbyWeb AUDIT] uid=%s voice action=say guild=%s len=%d pos=%d", uid, guild_id, len(text), pos)
    return {"ok": True, "message": msg, "voice": await build_voice_overview(bot, uid, is_owner=is_owner)}
