"""Secured Owner-Only Control Helpers for SabbyWeb.

Covers:
- Bot identity & profile editing (username, SSRF-safe avatar/banner URL or base64 upload, presence)
- Bot core settings (global prefixes, default embed color)
- SabbyCore global AI settings & model cooldown reset (never returning API keys/secrets)
- Full cog lifecycle control (load, unload, reload) with self-protection on sabbyweb
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import re
import socket
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp

try:
    import discord
except ImportError:  # pragma: no cover
    discord = None  # type: ignore[assignment]

log = logging.getLogger("red.sabbyweb.owner")

MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB Discord avatar/banner limit
MAX_B64_CHARS = 12 * 1024 * 1024
HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
COG_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
DATA_URL_RE = re.compile(r"^data:image/(png|jpeg|jpg|gif|webp);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)

VALID_STATUSES = {"online", "idle", "dnd", "invisible"}
VALID_ACTIVITY_TYPES = {"none", "playing", "watching", "listening", "competing"}


class OwnerValidationError(ValueError):
    """Raised when owner control input fails strict validation or security checks."""


def _is_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    return bool(getattr(addr, "is_global", True))


def validate_image_bytes(raw: bytes, *, allow_gif: bool = True) -> str:
    """Validates image magic bytes and size limit; returns MIME type."""
    if not raw:
        raise OwnerValidationError("Image payload is empty.")
    if len(raw) > MAX_IMAGE_BYTES:
        raise OwnerValidationError("Image exceeds 8 MB maximum size.")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        if not allow_gif:
            raise OwnerValidationError("GIF is not allowed for this asset.")
        return "image/gif"
    raise OwnerValidationError("Unsupported image format. Use PNG, JPEG, GIF, or WEBP.")


def decode_base64_image(data_str: str) -> bytes:
    """Decodes a data:image/...;base64,... string or raw base64 image and validates magic bytes."""
    if not isinstance(data_str, str) or not data_str.strip():
        raise OwnerValidationError("Image data must be a non-empty string.")
    if len(data_str) > MAX_B64_CHARS:
        raise OwnerValidationError("Encoded image payload is too large.")
    s = data_str.strip()
    m = DATA_URL_RE.match(s)
    b64_part = m.group(2) if m else s
    try:
        raw = base64.b64decode(b64_part, validate=True)
    except Exception as exc:
        raise OwnerValidationError("Invalid base64 image encoding.") from exc
    validate_image_bytes(raw)
    return raw


async def fetch_ssrf_safe_image(
    url: str,
    *,
    session: Optional[aiohttp.ClientSession] = None,
) -> bytes:
    """Fetches an HTTPS image URL after DNS resolution confirms only public IPs, with no redirects."""
    if not isinstance(url, str):
        raise OwnerValidationError("Image URL must be a string.")
    clean = url.strip()
    if not clean or len(clean) > 512:
        raise OwnerValidationError("Image URL must be 1 to 512 characters.")
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise OwnerValidationError("Image URL must use https:// with a valid hostname.")
    if parsed.username or parsed.password:
        raise OwnerValidationError("Image URL cannot embed credentials.")

    host = parsed.hostname
    port = parsed.port or 443
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise OwnerValidationError(f"Could not resolve image host '{host}'.") from exc
    if not infos:
        raise OwnerValidationError(f"No IP addresses resolved for '{host}'.")
    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0] if sockaddr else ""
        if not _is_public_ip(ip_str):
            raise OwnerValidationError("Blocked non-public IP address for image URL.")

    owns_session = session is None
    client = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    try:
        async with client.get(clean, allow_redirects=False) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                raise OwnerValidationError("Image URL redirects are blocked for security.")
            if resp.status != 200:
                raise OwnerValidationError(f"Image host returned HTTP {resp.status}.")
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and not ctype.startswith("image/"):
                raise OwnerValidationError(f"Unexpected Content-Type '{ctype}'; expected image/*.")
            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise OwnerValidationError("Remote image exceeds 8 MB limit.")
                chunks.append(chunk)
            raw = b"".join(chunks)
    except OwnerValidationError:
        raise
    except Exception as exc:
        raise OwnerValidationError(f"Failed fetching remote image: {exc}") from exc
    finally:
        if owns_session:
            await client.close()

    validate_image_bytes(raw)
    return raw


def _find_sabbycore_llm_client() -> Any:
    mod = sys.modules.get("sabbycore.llm.client")
    if mod is None:
        for mname, mobj in list(sys.modules.items()):
            if mname.endswith("sabbycore.llm.client"):
                return mobj
    return mod


def _safe_endpoint_host(raw_endpoint: Optional[str]) -> Optional[str]:
    if not raw_endpoint:
        return None
    try:
        parsed = urlparse(str(raw_endpoint))
        return parsed.hostname or str(raw_endpoint)
    except Exception:
        return None


def inspect_sabbycore_runtime() -> Dict[str, Any]:
    mod = _find_sabbycore_llm_client()
    if mod is None:
        return {
            "active_fallback": None,
            "cooldowns": [],
            "discovered_models": [],
            "models_cache_expires_in": None,
        }
    now = time.monotonic()
    cooldowns: List[Dict[str, Any]] = []
    raw_unavail = getattr(mod, "_UNAVAILABLE_MODELS", {}) or {}
    for k, exp in list(raw_unavail.items()):
        rem = exp - now
        if rem > 0:
            parts = str(k).split("|")
            cooldowns.append({
                "endpoint": parts[0] if parts else "unknown",
                "model": parts[-1] if len(parts) >= 3 else str(k),
                "remaining_seconds": int(rem),
            })

    active_fallback = None
    raw_last_good = getattr(mod, "_LAST_WORKING_AUTO_MODEL", {}) or {}
    for k, entry in list(raw_last_good.items()):
        if isinstance(entry, tuple) and len(entry) == 2:
            model_id, ts = entry
            age = max(0, int(now - float(ts)))
            active_fallback = {
                "endpoint": str(k).split("|")[0],
                "model": str(model_id),
                "age_seconds": age,
            }
            break

    discovered_models: List[str] = []
    expires_in: Optional[int] = None
    raw_disc = getattr(mod, "_DISCOVERED_MODELS_CACHE", {}) or {}
    for _k, entry in list(raw_disc.items()):
        if isinstance(entry, tuple) and len(entry) == 2:
            models_list, exp = entry
            if exp > now and isinstance(models_list, list):
                discovered_models = [str(m) for m in models_list[:50]]
                expires_in = int(exp - now)
                break

    return {
        "active_fallback": active_fallback,
        "cooldowns": cooldowns,
        "discovered_models": discovered_models,
        "models_cache_expires_in": expires_in,
    }


def _extract_presence(bot: Any) -> Dict[str, str]:
    status_str = "online"
    activity_type = "none"
    activity_name = ""

    # Prefer a guild.me snapshot when available since Client.status isn't always populated
    sample_guild = next(iter(getattr(bot, "guilds", []) or []), None)
    me = getattr(sample_guild, "me", None) if sample_guild is not None else None
    raw_status = getattr(me, "status", None) or getattr(bot, "status", None)
    if raw_status is not None:
        s_val = str(getattr(raw_status, "value", raw_status)).lower()
        if s_val in VALID_STATUSES:
            status_str = s_val

    raw_act = getattr(me, "activity", None) or getattr(bot, "activity", None)
    if raw_act is not None:
        atype = getattr(raw_act, "type", None)
        tname = str(getattr(atype, "name", atype or "")).lower()
        if tname in VALID_ACTIVITY_TYPES and tname != "none":
            activity_type = tname
            activity_name = str(getattr(raw_act, "name", "") or "")
    return {
        "status": status_str,
        "activity_type": activity_type,
        "activity_name": activity_name,
    }


async def _get_global_prefixes(bot: Any) -> List[str]:
    fn = getattr(bot, "get_valid_prefixes", None)
    if callable(fn):
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                res = await res
            if isinstance(res, (list, tuple)):
                return [str(p) for p in res if p]
        except Exception:
            pass
    pc = getattr(bot, "_prefix_cache", None)
    if pc is not None and hasattr(pc, "get_prefixes"):
        try:
            res = await pc.get_prefixes(guild=None)
            return [str(p) for p in (res or []) if p]
        except Exception:
            pass
    return [str(p) for p in (getattr(bot, "command_prefix", ["-"]) if isinstance(getattr(bot, "command_prefix", None), (list, tuple)) else ["-"])]


async def _get_embed_color_hex(bot: Any) -> str:
    col = getattr(bot, "_color", None)
    if col is not None and hasattr(col, "value"):
        return f"#{int(col.value) & 0xFFFFFF:06x}"
    cfg = getattr(bot, "_config", None)
    if cfg is not None and hasattr(cfg, "color"):
        try:
            val = await cfg.color()
            if isinstance(val, int):
                return f"#{val & 0xFFFFFF:06x}"
        except Exception:
            pass
    return "#388bff"


async def get_owner_bot_state(bot: Any) -> Dict[str, Any]:
    """Builds the owner bot identity, core settings, and SabbyCore AI configuration snapshot."""
    user = getattr(bot, "user", None)
    avatar_obj = getattr(user, "display_avatar", None) or getattr(user, "avatar", None)
    banner_obj = getattr(user, "banner", None)
    guilds = list(getattr(bot, "guilds", []) or [])
    user_count = sum(int(getattr(g, "member_count", 0) or 0) for g in guilds)

    ai_state: Dict[str, Any] = {"loaded": False}
    sc = bot.get_cog("SabbyCore") if hasattr(bot, "get_cog") else None
    if sc is not None and hasattr(sc, "config_manager"):
        cm = sc.config_manager
        api_cfg = await cm.get_api_settings()
        mod_cfg = await cm.get_model_settings()
        backups = await cm.get_backup_models()
        eff = await cm.get_effective_config() if hasattr(cm, "get_effective_config") else {}
        ws_cfg = await cm.get_websearch_settings() if hasattr(cm, "get_websearch_settings") else {}
        rt = inspect_sabbycore_runtime()
        ai_state = {
            "loaded": True,
            "endpoint_host": _safe_endpoint_host(api_cfg.get("endpoint")),
            "primary_model": mod_cfg.get("model"),
            "backup_models": list(backups or []),
            "streaming": bool(mod_cfg.get("streaming", False)),
            "thinking_mode": str(eff.get("thinking_mode", mod_cfg.get("thinking_mode", "strip")) or "strip"),
            "temperature": float(mod_cfg.get("temperature", eff.get("temperature", 0.7)) or 0.7),
            "max_tokens": int(mod_cfg.get("max_tokens", eff.get("max_tokens", 2048)) or 2048),
            "trigger_mode": str(eff.get("trigger_mode", "mention_reply") or "mention_reply"),
            "restricted_mode": bool(eff.get("restricted_mode", False)),
            "free_only": bool(eff.get("free_only", False)),
            "websearch_enabled": bool(ws_cfg.get("enabled", False)),
            "active_fallback": rt["active_fallback"],
            "cooldowns": rt["cooldowns"],
            "discovered_models": rt["discovered_models"],
            "models_cache_expires_in": rt["models_cache_expires_in"],
        }

    return {
        "bot": {
            "id": str(getattr(user, "id", "") or ""),
            "username": str(getattr(user, "name", "") or "Project Sablinova"),
            "display_name": str(getattr(user, "display_name", "") or getattr(user, "name", "") or "Project Sablinova"),
            "avatar_url": str(avatar_obj.url) if avatar_obj and getattr(avatar_obj, "url", None) else None,
            "banner_url": str(banner_obj.url) if banner_obj and getattr(banner_obj, "url", None) else None,
            "guild_count": len(guilds),
            "user_count": user_count,
        },
        "presence": _extract_presence(bot),
        "settings": {
            "prefixes": await _get_global_prefixes(bot),
            "embed_color": await _get_embed_color_hex(bot),
        },
        "sabbycore": ai_state,
    }


async def patch_owner_bot_profile(
    bot: Any,
    payload: Dict[str, Any],
    *,
    owner_uid: int,
    session: Optional[aiohttp.ClientSession] = None,
) -> Dict[str, Any]:
    """Updates bot username, avatar, banner, and/or presence with strict validation."""
    if not isinstance(payload, dict):
        raise OwnerValidationError("JSON body must be an object.")

    edit_kwargs: Dict[str, Any] = {}
    if "username" in payload and payload["username"] is not None:
        uname = str(payload["username"]).strip()
        if not (2 <= len(uname) <= 32):
            raise OwnerValidationError("Bot username must be between 2 and 32 characters.")
        edit_kwargs["username"] = uname

    if payload.get("avatar_clear"):
        edit_kwargs["avatar"] = None
    elif payload.get("avatar_data"):
        edit_kwargs["avatar"] = decode_base64_image(str(payload["avatar_data"]))
    elif payload.get("avatar_url"):
        edit_kwargs["avatar"] = await fetch_ssrf_safe_image(str(payload["avatar_url"]), session=session)

    if payload.get("banner_clear"):
        edit_kwargs["banner"] = None
    elif payload.get("banner_data"):
        edit_kwargs["banner"] = decode_base64_image(str(payload["banner_data"]))
    elif payload.get("banner_url"):
        edit_kwargs["banner"] = await fetch_ssrf_safe_image(str(payload["banner_url"]), session=session)

    if edit_kwargs:
        user = getattr(bot, "user", None)
        if user is None or not hasattr(user, "edit"):
            raise OwnerValidationError("Bot user profile editor unavailable.")
        await user.edit(**edit_kwargs)
        log.info("[SabbyWeb AUDIT] owner=%s edited bot profile fields=%s", owner_uid, sorted(edit_kwargs.keys()))

    pres = payload.get("presence")
    if isinstance(pres, dict):
        status_str = str(pres.get("status", "online")).strip().lower()
        if status_str not in VALID_STATUSES:
            raise OwnerValidationError(f"Invalid status '{status_str}'.")
        atype = str(pres.get("activity_type", "none")).strip().lower()
        if atype not in VALID_ACTIVITY_TYPES:
            raise OwnerValidationError(f"Invalid activity_type '{atype}'.")
        aname = str(pres.get("activity_name", "") or "").strip()
        if len(aname) > 128:
            raise OwnerValidationError("Activity text must be at most 128 characters.")

        status_obj = getattr(discord.Status, status_str) if discord is not None else status_str
        activity_obj = None
        if atype != "none" and aname:
            if discord is not None:
                act_map = {
                    "playing": discord.ActivityType.playing,
                    "watching": discord.ActivityType.watching,
                    "listening": discord.ActivityType.listening,
                    "competing": discord.ActivityType.competing,
                }
                activity_obj = discord.Activity(type=act_map[atype], name=aname)
            else:
                activity_obj = {"type": atype, "name": aname}
        if hasattr(bot, "change_presence"):
            await bot.change_presence(status=status_obj, activity=activity_obj)
            log.info(
                "[SabbyWeb AUDIT] owner=%s updated presence status=%s activity_type=%s",
                owner_uid,
                status_str,
                atype,
            )

    return await get_owner_bot_state(bot)


async def patch_owner_bot_settings(
    bot: Any,
    payload: Dict[str, Any],
    *,
    owner_uid: int,
) -> Dict[str, Any]:
    """Updates global bot prefixes, default embed color, and SabbyCore global AI config."""
    if not isinstance(payload, dict):
        raise OwnerValidationError("JSON body must be an object.")

    if "prefixes" in payload:
        raw_prefixes = payload["prefixes"]
        if not isinstance(raw_prefixes, list):
            raise OwnerValidationError("prefixes must be a list of strings.")
        clean_prefixes: List[str] = []
        for p in raw_prefixes:
            s = str(p).strip()
            if not s or len(s) > 20:
                raise OwnerValidationError("Each prefix must be 1 to 20 non-whitespace characters.")
            if s not in clean_prefixes:
                clean_prefixes.append(s)
        if not (1 <= len(clean_prefixes) <= 5):
            raise OwnerValidationError("Provide between 1 and 5 global prefixes.")
        if hasattr(bot, "set_prefixes"):
            await bot.set_prefixes(clean_prefixes)
            log.info("[SabbyWeb AUDIT] owner=%s set global prefixes=%s", owner_uid, clean_prefixes)

    if "embed_color" in payload and payload["embed_color"] is not None:
        m = HEX_COLOR_RE.match(str(payload["embed_color"]).strip())
        if not m:
            raise OwnerValidationError("embed_color must be a #RRGGBB hex color.")
        val = int(m.group(1), 16)
        if discord is not None:
            bot._color = discord.Color(val)
        else:
            bot._color = val
        cfg = getattr(bot, "_config", None)
        if cfg is not None and hasattr(cfg, "color"):
            await cfg.color.set(val)
        log.info("[SabbyWeb AUDIT] owner=%s set embed_color=#%06x", owner_uid, val)

    sc_patch = payload.get("sabbycore")
    if isinstance(sc_patch, dict):
        sc = bot.get_cog("SabbyCore") if hasattr(bot, "get_cog") else None
        if sc is None or not hasattr(sc, "config_manager"):
            raise OwnerValidationError("SabbyCore cog is not loaded.")
        cm = sc.config_manager

        if "primary_model" in sc_patch and sc_patch["primary_model"] is not None:
            model_name = str(sc_patch["primary_model"]).strip()
            if not (1 <= len(model_name) <= 128):
                raise OwnerValidationError("primary_model must be 1 to 128 characters.")
            await cm.set_model(model_name)

        if "backup_models" in sc_patch:
            raw_b = sc_patch["backup_models"]
            if not isinstance(raw_b, list) or len(raw_b) > 20:
                raise OwnerValidationError("backup_models must be a list of up to 20 model IDs.")
            clean_b = [str(m).strip() for m in raw_b if str(m).strip()]
            await cm.set_backup_models(clean_b)

        if "streaming" in sc_patch and hasattr(cm, "set_streaming"):
            await cm.set_streaming(bool(sc_patch["streaming"]))
        if "thinking_mode" in sc_patch and hasattr(cm, "set_thinking_mode"):
            raw_tm = sc_patch["thinking_mode"]
            if isinstance(raw_tm, bool):
                clean_think = "keep" if raw_tm else "strip"
            else:
                clean_think = str(raw_tm or "strip").strip().lower()
                if clean_think not in {"strip", "spoiler", "keep", "debug_channel"}:
                    raise OwnerValidationError("Invalid thinking_mode (use strip, spoiler, keep, or debug_channel).")
            await cm.set_thinking_mode(clean_think)
        if "restricted_mode" in sc_patch and hasattr(cm, "set_restricted_mode"):
            await cm.set_restricted_mode(bool(sc_patch["restricted_mode"]))
        if "free_only" in sc_patch and hasattr(cm, "set_free_only"):
            await cm.set_free_only(bool(sc_patch["free_only"]))
        if "websearch_enabled" in sc_patch and hasattr(cm, "set_websearch_enabled"):
            await cm.set_websearch_enabled(bool(sc_patch["websearch_enabled"]))

        if "temperature" in sc_patch and hasattr(cm, "set_temperature"):
            temp = float(sc_patch["temperature"])
            if not (0.0 <= temp <= 2.0):
                raise OwnerValidationError("temperature must be between 0.0 and 2.0.")
            await cm.set_temperature(temp)

        if "max_tokens" in sc_patch and hasattr(cm, "set_max_tokens"):
            mt = int(sc_patch["max_tokens"])
            if not (64 <= mt <= 32768):
                raise OwnerValidationError("max_tokens must be between 64 and 32768.")
            await cm.set_max_tokens(mt)

        if "trigger_mode" in sc_patch and hasattr(cm, "set_trigger_mode"):
            tm = str(sc_patch["trigger_mode"]).strip().lower()
            if tm in {"always", "auto", "active", "active_chat"}:
                tm = "active_chat"
            elif tm in {"mention", "mention_reply"}:
                tm = "mention_reply"
            else:
                raise OwnerValidationError("Invalid trigger_mode (use mention_reply or active_chat).")
            await cm.set_trigger_mode(tm, scope="global")

        if sc_patch.get("clear_cooldowns"):
            mod = _find_sabbycore_llm_client()
            if mod is not None and hasattr(mod, "clear_model_discovery_cache"):
                mod.clear_model_discovery_cache()

        log.info("[SabbyWeb AUDIT] owner=%s updated SabbyCore settings keys=%s", owner_uid, sorted(sc_patch.keys()))

    return await get_owner_bot_state(bot)


async def manage_owner_cog(
    bot: Any,
    action: str,
    raw_name: str,
    *,
    owner_uid: int,
    commands_cache: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Loads, unloads, or reloads a cog safely with protection against self-unloading sabbyweb."""
    if action not in {"load", "unload", "reload"}:
        return 400, {"error": "Invalid cog action."}
    clean_name = raw_name.strip()
    if not COG_NAME_RE.match(clean_name):
        return 400, {"error": "Invalid cog name."}
    pkg_name = clean_name.lower()

    if pkg_name == "sabbyweb" and action in {"unload", "reload"}:
        return 400, {"error": f"Cannot {action} sabbyweb over HTTP; use Discord so the API restarts cleanly."}

    core_cog = bot.get_cog("Core") if hasattr(bot, "get_cog") else None
    method_name = f"_{action}"
    if core_cog is not None and hasattr(core_cog, method_name):
        try:
            result = await getattr(core_cog, method_name)([pkg_name])
            if commands_cache is not None:
                commands_cache["expires"] = 0.0
            log.info("[SabbyWeb AUDIT] owner=%s cog=%s action=%s result=%s", owner_uid, pkg_name, action, result)
            if action == "load":
                ok = len(result.get("loaded_packages", [])) > 0 or len(result.get("alreadyloaded_packages", [])) > 0
                return (200 if ok else 400), {
                    "ok": ok,
                    "action": action,
                    "cog": clean_name,
                    "loaded": list(result.get("loaded_packages", [])),
                    "already_loaded": list(result.get("alreadyloaded_packages", [])),
                    "failed": list(result.get("failed_packages", [])),
                    "not_found": list(result.get("notfound_packages", [])),
                }
            if action == "unload":
                ok = len(result.get("unloaded_packages", [])) > 0
                return (200 if ok else 400), {
                    "ok": ok,
                    "action": action,
                    "cog": clean_name,
                    "unloaded": list(result.get("unloaded_packages", [])),
                    "not_loaded": list(result.get("notloaded_packages", [])),
                }
            ok = len(result.get("loaded_packages", [])) > 0 and not result.get("failed_packages")
            return 200, {
                "ok": ok,
                "action": action,
                "cog": clean_name,
                "loaded": list(result.get("loaded_packages", [])),
                "failed": list(result.get("failed_packages", [])),
                "not_found": list(result.get("notfound_packages", []) or result.get("not_found_packages", [])),
            }
        except Exception as exc:
            log.error("[SabbyWeb] Failed %s on cog %s: %s", action, clean_name, exc, exc_info=True)
            return 500, {"ok": False, "action": action, "cog": clean_name, "error": str(exc)}

    # Fallback for unit tests / non-Red mock bots
    ext_fn = getattr(bot, f"{action}_extension", None)
    if callable(ext_fn):
        try:
            res = ext_fn(pkg_name)
            if asyncio.iscoroutine(res):
                await res
            if commands_cache is not None:
                commands_cache["expires"] = 0.0
            log.info("[SabbyWeb AUDIT] owner=%s cog=%s action=%s (fallback)", owner_uid, pkg_name, action)
            return 200, {"ok": True, "action": action, "cog": clean_name}
        except Exception as exc:
            return 500, {"ok": False, "action": action, "cog": clean_name, "error": str(exc)}

    return 503, {"error": f"Cog {action} handler unavailable."}
