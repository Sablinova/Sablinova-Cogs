"""
aiohttp HTTP & SSE application for the Project Sablinova web portal (SabbyWeb).
Runs inside the Red-DiscordBot process on 127.0.0.1:8765 behind Cloudflare Tunnel.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import secrets
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from .security import (
    CSRF_HEADER_NAME,
    OAUTH_STATE_COOKIE_NAME,
    OAUTH_STATE_TTL_SECONDS,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    TokenBucketLimiter,
    create_session_token,
    derive_csrf_token,
    parse_session_token,
    redact_log_line,
    sign_payload,
    verify_csrf_token,
    verify_payload,
)
from .settings_schema import (
    EDITABLE_GUILD_KEYS,
    ValidationError,
    serialize_schema,
    serialize_settings_values,
    validate_guild_settings_patch,
)
from .guild_modules import (
    ChannelPermissionError,
    build_guild_overview,
    get_guild_community_state,
    get_guild_logging_state,
    get_guild_moderation_state,
    patch_guild_community_state,
    patch_guild_logging_state,
    patch_guild_moderation_state,
    send_guild_embed_message,
    serialize_guild_directory,
)
from .owner_controls import (
    OwnerValidationError,
    get_owner_bot_state,
    manage_owner_cog,
    patch_owner_bot_profile,
    patch_owner_bot_settings,
)
from .voice_panel import (
    VoiceForbiddenError,
    VoiceValidationError,
    build_voice_overview,
    list_edge_tts_voices,
    patch_voice_settings,
    run_voice_channel_action,
    search_fish_audio_models,
    synthesize_voice_preview,
    update_voice_favorite,
    user_has_any_voice_access,
)

log = logging.getLogger("red.sablinova.sabbyweb.api")

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_OAUTH_AUTHORIZE = "https://discord.com/oauth2/authorize"
HIDDEN_PUBLIC_COGS: Set[str] = {"Dev", "SabbyWeb", "Shell", "ConsoleLogs", "Downloader", "Dashboard"}

AI_SEARCH_COGS: Set[str] = {
    "SabbyCore", "SabbyAiControll", "AIArt", "StableDiffusion", "DiscordSearch",
    "Google", "GoogleIt", "Wikipedia", "Dictionary", "EasyTranslate",
    "SabbyTranslate", "Cloudflare", "URLScan", "YouTube", "TheMovieDB",
    "Coffeeani", "HoloWiki", "TeachMe",
}

MEDIA_MUSIC_COGS: Set[str] = {
    "SabDownloader", "Spotify", "LastFM", "SmartLyrics", "Shazam", "AudioPlayer",
    "PfpImgen", "ImageMaker", "Image", "PetPet", "CrabRave", "EmojiTools",
    "EmojiSteal", "EmojiGrabber", "EmojiMixup", "EmojiEverywhere", "Emotes",
    "YTD", "GameDL", "RYDCog", "LinkFixer", "Streams", "RSSNotifier",
}

GAMES_FUN_COGS: Set[str] = {
    "Adventure", "AudioTrivia", "BattleRoyale", "CardsAgainstHumanity", "Casino",
    "CatFact", "Compliment", "Connect4", "ConversationGames", "DankUtils",
    "Economy", "EconomyTrack", "ExtendedEconomy", "Events", "FastClickGame",
    "Flags", "Fun", "Hangman", "HitOrMiss", "Insult", "Kill", "Lenny", "LoveCalc",
    "Meme", "MineSweeper", "RPS", "Randomness", "Riddles", "RolloutGame",
    "Snake", "TTT", "TypeRacer", "UTTT", "Unbelievaboat", "WordleGame", "WorldCup",
}

STAFF_SETUP_COGS: Set[str] = {
    "Defender", "Mod", "Warnings", "Mutes", "Purge", "Lock", "Lockdown",
    "Restrict", "InviteBlocklist", "InviteRole", "ExtendedModLog", "ModLog",
    "ImageLog", "AltDentifier", "BanCheck", "BanMessage", "Filter", "AutoDelete",
    "Permissions", "Security", "RoleTools", "RoleAll", "Admin", "ReTrigger",
    "Tickets", "SabHoneypot", "SabMuteMessage", "NitroRole", "ClaimRole",
    "TempRoles", "Sticky", "StickyMember", "StatusRole", "Webhook", "EmbedUtils",
    "Tags", "SlashTags", "SabbySlashTags", "AddImage", "ClearChannel",
    "Cartographer", "ForceMention", "HidePing", "NameChanger", "Say", "Speak",
    "Bridge", "Rift", "ExportChannel", "Index", "InfoChannel", "LinkQuoter",
    "MessagePinner", "Reports", "ServerSupporters", "StatTrack", "StripeIdentity",
    "TipModal", "LXTickety", "CodeSnippets", "PStreamStatus", "PubProxy",
    "FluxerBridge", "Forward", "Freshmeat", "FilterCheck", "EventConfig",
    "System", "CategoryHelp",
}

CORE_STAFF_ROOTS: Set[str] = {"autoimmune", "command", "embedset", "ignore"}

FEATURED_ROOTS: Dict[str, int] = {
    name: idx
    for idx, name in enumerate([
        "dl", "dlaudio", "dlhd", "spotify", "lyrics", "shazam", "fm",
        "browse", "memory", "extracttext", "translate", "fulltranslate",
        "dcheck", "dupcoming", "dadd", "guide", "manifest",
        "snipe", "esnipe", "remindme", "remind", "wordle", "connect4",
        "ttt", "trivia", "adventure", "blackjack", "autoroom",
        "avatar", "serverinfo", "weather", "wikipedia", "policy",
    ])
}

CATEGORY_ORDER: Tuple[str, ...] = (
    "AI & Search",
    "Media & Music",
    "Games & Fun",
    "Utilities",
    "Staff & Setup",
)


def _client_ip(request: web.Request) -> str:
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip:
        return cf_ip.strip()
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote or "unknown"


def _is_bot_owner_privilege(priv: Any) -> bool:
    if priv is None:
        return False
    pname = str(getattr(priv, "name", priv)).upper()
    if "BOT_OWNER" in pname or (pname == "OWNER"):
        return True
    try:
        # Redbot PrivilegeLevel.BOT_OWNER == 6 (NONE=0, MOD=1, ADMIN=2, GUILD_OWNER=3)
        if isinstance(priv, int) and not isinstance(priv, bool) and int(priv) >= 5:
            return True
    except Exception:
        pass
    return False


def _is_owner_check(check: Any) -> bool:
    name = f"{getattr(check, '__qualname__', '')} {getattr(check, '__name__', '')}".lower()
    if "is_owner" in name or "bot_owner" in name:
        return True
    req = getattr(check, "requires", None)
    if req is not None and _is_bot_owner_privilege(getattr(req, "privilege_level", None)):
        return True
    return False


def _command_is_public(cmd: Any) -> bool:
    if getattr(cmd, "hidden", False):
        return False
    if not getattr(cmd, "enabled", True):
        return False
    cog_name = getattr(cmd, "cog_name", None) or ""
    if cog_name in HIDDEN_PUBLIC_COGS:
        return False
    cur = cmd
    while cur is not None:
        if getattr(cur, "hidden", False):
            return False
        requires = getattr(cur, "requires", None)
        if requires is not None and _is_bot_owner_privilege(getattr(requires, "privilege_level", None)):
            return False
        for chk in getattr(cur, "checks", []) or []:
            if _is_owner_check(chk):
                return False
        cur = getattr(cur, "parent", None)
    return True


def _is_staff_command(cmd: Any, cog_name: str, qname: str) -> bool:
    root = qname.split()[0].lower() if qname else ""
    if cog_name == "Core" and root in CORE_STAFF_ROOTS:
        return True
    if cog_name in STAFF_SETUP_COGS:
        return True
    if (
        (root.endswith("set") and root not in ("setmylanguage", "settime", "sunset"))
        or (root.startswith("set") and len(root) > 6 and root not in ("setmylanguage", "settime"))
        or root in ("anticheat", "eventlink", "inviteprune", "sabdownloader")
    ):
        return True

    cur = cmd
    while cur is not None:
        req = getattr(cur, "requires", None)
        priv = getattr(req, "privilege_level", None) if req is not None else None
        if priv is not None:
            pname = str(getattr(priv, "name", priv)).upper()
            if pname in ("MOD", "ADMIN", "GUILD_OWNER"):
                return True
            try:
                if isinstance(priv, int) and not isinstance(priv, bool) and 2 <= int(priv) <= 4:
                    return True
            except Exception:
                pass
        for chk in getattr(cur, "checks", []) or []:
            cname = f"{getattr(chk, '__qualname__', '')} {getattr(chk, '__name__', '')}".lower()
            if any(tok in cname for tok in ("mod_or_permissions", "admin_or_permissions", "guildowner", "has_permissions")):
                return True
        cur = getattr(cur, "parent", None)
    return False


def _classify_category(cog_name: str, root: str, staff_only: bool) -> str:
    if staff_only:
        return "Staff & Setup"
    if cog_name in AI_SEARCH_COGS or root in ("browse", "memory", "remember", "extracttext", "translate", "fulltranslate", "livetranslate", "google", "wikipedia", "dictionary", "anilist", "anime"):
        return "AI & Search"
    if cog_name in MEDIA_MUSIC_COGS or root in ("dl", "dlaudio", "dlhd", "download", "spotify", "lyrics", "shazam", "fm", "scrobble"):
        return "Media & Music"
    if cog_name in GAMES_FUN_COGS or root in ("wordle", "connect4", "ttt", "trivia", "adventure", "blackjack", "rps", "hangman", "snake"):
        return "Games & Fun"
    return "Utilities"


def _clean_description(raw_desc: Any) -> str:
    txt = str(raw_desc or "").strip()
    if not txt:
        return ""
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    if first.startswith("[Admin] "):
        first = first[8:]
    return first[:240]


def _collect_public_commands(bot: Any, prefix: str) -> Dict[str, Any]:
    commands_out: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    cog_counts: Dict[str, int] = {}
    cat_counts: Dict[str, int] = {c: 0 for c in CATEGORY_ORDER}

    def _append_entry(
        *,
        kind: str,
        qname: str,
        cog_name: str,
        sig: str,
        desc: Any,
        aliases: List[str],
        staff_only: bool,
        has_parent: bool,
    ) -> None:
        parts = qname.split()
        root = parts[0].lower() if parts else qname.lower()
        is_sub = bool(has_parent or len(parts) > 1)
        lead = "/" if kind == "slash" else prefix
        copy_text = f"{lead}{qname}"
        usage = f"{copy_text} {sig}".strip()
        category = _classify_category(cog_name, root, staff_only)
        commands_out.append({
            "name": qname,
            "root": root,
            "is_subcommand": is_sub,
            "kind": kind,
            "cog": cog_name,
            "category": category,
            "staff_only": staff_only,
            "signature": sig,
            "copy_text": copy_text,
            "description": _clean_description(desc),
            "usage": usage,
            "aliases": aliases,
        })
        cog_counts[cog_name] = cog_counts.get(cog_name, 0) + 1
        cat_counts[category] = cat_counts.get(category, 0) + 1

    walk_fn = getattr(bot, "walk_commands", None)
    if callable(walk_fn):
        for cmd in walk_fn():
            if not _command_is_public(cmd):
                continue
            qname = str(getattr(cmd, "qualified_name", getattr(cmd, "name", ""))).strip()
            if not qname or ("prefix", qname) in seen:
                continue
            seen.add(("prefix", qname))
            cog_name = str(getattr(cmd, "cog_name", None) or "Core")
            sig = str(getattr(cmd, "signature", "") or "").strip()
            desc = (
                getattr(cmd, "short_doc", None)
                or getattr(cmd, "help", None)
                or getattr(cmd, "description", None)
                or ""
            )
            aliases = [str(a) for a in (getattr(cmd, "aliases", None) or []) if a]
            staff_only = _is_staff_command(cmd, cog_name, qname)
            _append_entry(
                kind="prefix",
                qname=qname,
                cog_name=cog_name,
                sig=sig,
                desc=desc,
                aliases=aliases,
                staff_only=staff_only,
                has_parent=getattr(cmd, "parent", None) is not None,
            )

    # Also collect app / slash commands from bot.tree if available
    tree = getattr(bot, "tree", None)
    get_tree_cmds = getattr(tree, "get_commands", None)
    if callable(get_tree_cmds):
        try:
            for sc in get_tree_cmds():
                # Skip right-click User/Message context menu commands (not runnable via /slash in chat)
                cmd_type = getattr(sc, "type", None)
                type_val = getattr(cmd_type, "value", cmd_type)
                if type_val is not None and str(type_val) not in ("1", "AppCommandType.chat_input", "chat_input"):
                    continue
                sname = str(getattr(sc, "qualified_name", getattr(sc, "name", ""))).strip()
                if not sname or ("slash", sname) in seen:
                    continue
                binding = getattr(sc, "binding", None)
                cog_name = type(binding).__name__ if binding is not None else "Slash"
                if cog_name in HIDDEN_PUBLIC_COGS:
                    continue
                seen.add(("slash", sname))
                params = getattr(sc, "parameters", None) or []
                param_sig = " ".join(
                    f"<{p.name}>" if getattr(p, "required", True) else f"[{p.name}]"
                    for p in params
                    if hasattr(p, "name")
                )
                desc = str(getattr(sc, "description", "") or "").strip()
                staff_only = _is_staff_command(sc, cog_name, sname)
                _append_entry(
                    kind="slash",
                    qname=sname,
                    cog_name=cog_name,
                    sig=param_sig,
                    desc=desc,
                    aliases=[],
                    staff_only=staff_only,
                    has_parent=" " in sname,
                )
        except Exception as exc:
            log.debug("Could not enumerate app tree commands: %s", exc)

    def _sort_key(c: Dict[str, Any]) -> Tuple[int, int, int, str, str]:
        feat_rank = FEATURED_ROOTS.get(c["root"], 999)
        tier = 2 if c["staff_only"] else (0 if feat_rank < 999 else 1)
        sub_rank = 1 if c["is_subcommand"] else 0
        return (tier, feat_rank, sub_rank, c["root"], c["name"].lower())

    commands_out.sort(key=_sort_key)
    cogs_list = [
        {"name": k, "count": v}
        for k, v in sorted(cog_counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    ]
    categories_list = [
        {"name": cat, "count": cat_counts.get(cat, 0)}
        for cat in CATEGORY_ORDER
        if cat_counts.get(cat, 0) > 0
    ]
    return {
        "prefix": prefix,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "total": len(commands_out),
        "root_total": sum(1 for c in commands_out if not c["is_subcommand"]),
        "categories": categories_list,
        "cogs": cogs_list,
        "commands": commands_out,
    }


def _discord_avatar_url(user_id: int, avatar_hash: Optional[str]) -> str:
    if avatar_hash:
        ext = "gif" if str(avatar_hash).startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=128"
    idx = (int(user_id) >> 22) % 6
    return f"https://cdn.discordapp.com/embed/avatars/{idx}.png"


def _guild_icon_url(guild: Any) -> Optional[str]:
    icon = getattr(guild, "icon", None)
    if icon is None:
        return None
    url = getattr(icon, "url", None)
    if url:
        return str(url)
    if isinstance(icon, str) and icon:
        return f"https://cdn.discordapp.com/icons/{guild.id}/{icon}.png?size=128"
    return None


def _bot_avatar_url(bot: Any) -> Optional[str]:
    user = getattr(bot, "user", None)
    if not user:
        return None
    da = getattr(user, "display_avatar", None)
    if da is not None and getattr(da, "url", None):
        return str(da.url)
    return _discord_avatar_url(int(user.id), getattr(user, "avatar", None))


async def _is_bot_owner(bot: Any, user_id: int) -> bool:
    is_owner_fn = getattr(bot, "is_owner", None)
    if not callable(is_owner_fn):
        return False

    class _IdStub:
        def __init__(self, uid: int) -> None:
            self.id = uid

    try:
        res = is_owner_fn(_IdStub(int(user_id)))
        if asyncio.iscoroutine(res):
            res = await res
        return bool(res)
    except Exception:
        return False


async def _get_managed_guild(bot: Any, user_id: int, guild_id: int) -> Optional[Any]:
    get_guild = getattr(bot, "get_guild", None)
    if not callable(get_guild):
        return None
    guild = get_guild(int(guild_id))
    if guild is None:
        return None
    if getattr(guild, "owner_id", None) == int(user_id):
        return guild

    member = guild.get_member(int(user_id)) if hasattr(guild, "get_member") else None
    if member is None and hasattr(guild, "fetch_member"):
        try:
            member = await guild.fetch_member(int(user_id))
        except Exception:
            member = None
    if member is None:
        return None

    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return None
    if getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False):
        return guild
    return None


def _inspect_sabbycore_runtime_caches() -> Dict[str, Any]:
    """Safely inspects SabbyCore's live llm.client cooldown & model discovery caches without leaking secrets."""
    mod = sys.modules.get("sabbycore.llm.client")
    if mod is None:
        # Try locating loaded module by suffix in case of Redbot cog import prefix
        for mname, mobj in list(sys.modules.items()):
            if mname.endswith("sabbycore.llm.client"):
                mod = mobj
                break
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
            endpoint_url = parts[0] if parts else "unknown"
            model_id = parts[-1] if len(parts) >= 3 else str(k)
            cooldowns.append({
                "endpoint": endpoint_url,
                "model": model_id,
                "remaining_seconds": int(rem),
            })

    active_fallback: Optional[Dict[str, Any]] = None
    raw_last_good = getattr(mod, "_LAST_WORKING_AUTO_MODEL", {}) or {}
    ttl = float(getattr(mod, "DEFAULT_AUTO_BACKUP_TTL", 86400.0))
    for k, val in list(raw_last_good.items()):
        if isinstance(val, tuple) and len(val) == 2:
            ts, model_id = val
            age = now - ts
            if age <= ttl:
                endpoint_url = str(k).split("|")[0]
                active_fallback = {
                    "endpoint": endpoint_url,
                    "model": str(model_id),
                    "active_for_seconds": int(max(0, age)),
                    "remaining_seconds": int(max(0, ttl - age)),
                }
                break

    discovered: List[str] = []
    cache_expires_in: Optional[int] = None
    raw_cache = getattr(mod, "_MODELS_CACHE", {}) or {}
    for _k, val in list(raw_cache.items()):
        if isinstance(val, tuple) and len(val) == 2:
            exp, ids = val
            if exp > now and ids:
                discovered = [str(i) for i in ids]
                cache_expires_in = int(exp - now)
                break

    return {
        "active_fallback": active_fallback,
        "cooldowns": sorted(cooldowns, key=lambda c: c["model"]),
        "discovered_models": discovered,
        "models_cache_expires_in": cache_expires_in,
    }


def _safe_endpoint_host(raw_endpoint: Optional[str]) -> str:
    if not raw_endpoint:
        return "unconfigured"
    from urllib.parse import urlparse

    parsed = urlparse(str(raw_endpoint).strip())
    return parsed.netloc or str(raw_endpoint).strip()


def build_app(cog: Any) -> web.Application:
    """Builds the aiohttp web.Application wired to the live SabbyWeb cog instance."""
    limiter = TokenBucketLimiter()
    commands_cache: Dict[str, Any] = {"expires": 0.0, "data": None}
    user_profiles: Dict[int, Dict[str, Any]] = {}  # ephemeral in-memory profile cache (no OAuth tokens)

    def _allowed_origins() -> Set[str]:
        origins: Set[str] = set()
        fe = str(getattr(cog, "frontend_origin", "https://project.sablinova.com") or "").rstrip("/")
        if fe:
            origins.add(fe)
        for extra in getattr(cog, "allowed_dev_origins", ()) or ():
            clean = str(extra).rstrip("/")
            if clean:
                origins.add(clean)
        return origins

    def _session_secret() -> str:
        return str(getattr(cog, "session_secret", "") or "")

    def _oauth_redirect_uri() -> str:
        return str(getattr(cog, "oauth_redirect_uri", "https://project.sablinova.com/api/auth/callback"))

    def _is_secure_cookie() -> bool:
        return _oauth_redirect_uri().lower().startswith("https://")

    @web.middleware
    async def cors_and_errors_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        origin = (request.headers.get("Origin") or "").rstrip("/")
        allowed = _allowed_origins()
        origin_allowed = bool(origin and origin in allowed)

        if request.method == "OPTIONS":
            resp = web.Response(status=204)
        else:
            try:
                resp = await handler(request)
            except web.HTTPException as http_exc:
                if origin_allowed:
                    http_exc.headers["Access-Control-Allow-Origin"] = origin
                    http_exc.headers["Access-Control-Allow-Credentials"] = "true"
                    http_exc.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, OPTIONS"
                    http_exc.headers["Access-Control-Allow-Headers"] = f"Content-Type, {CSRF_HEADER_NAME}"
                    http_exc.headers["Vary"] = "Origin"
                http_exc.headers.setdefault("X-Content-Type-Options", "nosniff")
                raise
            except Exception as exc:
                log.error("Unhandled error in SabbyWeb route %s: %s", request.path, exc, exc_info=True)
                resp = web.json_response({"error": "Internal server error."}, status=500)

        if origin_allowed:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = f"Content-Type, {CSRF_HEADER_NAME}"
            resp.headers["Vary"] = "Origin"
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        return resp

    def _require_session(request: web.Request) -> Dict[str, int]:
        secret = _session_secret()
        if not secret:
            raise web.HTTPServiceUnavailable(
                text=json.dumps({"error": "Session signing is not initialized."}),
                content_type="application/json",
            )
        cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
        sess = parse_session_token(cookie_val, secret)
        if not sess:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "Authentication required."}),
                content_type="application/json",
            )
        return sess

    def _require_csrf_and_origin(request: web.Request, sess: Dict[str, int]) -> None:
        origin = (request.headers.get("Origin") or "").rstrip("/")
        if not origin or origin not in _allowed_origins():
            raise web.HTTPForbidden(
                text=json.dumps({"error": "Invalid or missing request Origin."}),
                content_type="application/json",
            )
        provided_csrf = request.headers.get(CSRF_HEADER_NAME)
        if not verify_csrf_token(provided_csrf, sess["uid"], sess["exp"], _session_secret()):
            raise web.HTTPForbidden(
                text=json.dumps({"error": "Invalid or missing CSRF token."}),
                content_type="application/json",
            )

    def _enforce_rate_limit(request: web.Request, bucket: str, capacity: float, refill_per_sec: float) -> None:
        key = f"{bucket}:{_client_ip(request)}"
        if not limiter.allow(key, capacity=capacity, refill_per_sec=refill_per_sec):
            raise web.HTTPTooManyRequests(
                text=json.dumps({"error": "Too many requests. Slow down and try again."}),
                content_type="application/json",
            )

    # ── Public Routes ────────────────────────────────────────────────────────

    async def handle_public_status(request: web.Request) -> web.Response:
        _enforce_rate_limit(request, "pub_status", capacity=60.0, refill_per_sec=2.0)
        bot = cog.bot
        bot_user = getattr(bot, "user", None)
        bot_id = int(bot_user.id) if bot_user else None
        bot_name = getattr(bot_user, "name", "Project Sablinova") if bot_user else "Project Sablinova"

        guilds = list(getattr(bot, "guilds", []) or [])
        user_count = sum(int(getattr(g, "member_count", 0) or 0) for g in guilds)
        cog_count = len(getattr(bot, "cogs", {}) or {})
        raw_lat = getattr(bot, "latency", None)
        latency_ms = round(float(raw_lat) * 1000.0, 1) if isinstance(raw_lat, (int, float)) and raw_lat == raw_lat else None

        started_at = getattr(cog, "started_at", time.time())
        uptime_seconds = int(max(0, time.time() - started_at))
        history = [
            {"ts": int(ts), "ms": round(float(ms), 1)}
            for ts, ms in list(getattr(cog, "latency_history", []))
        ]

        ai_model = None
        ai_active_fallback = None
        sc = bot.get_cog("SabbyCore") if hasattr(bot, "get_cog") else None
        if sc is not None and hasattr(sc, "config_manager"):
            try:
                m_cfg = await sc.config_manager.get_model_settings()
                ai_model = m_cfg.get("model")
            except Exception:
                pass
        rt_cache = _inspect_sabbycore_runtime_caches()
        if rt_cache.get("active_fallback"):
            ai_active_fallback = rt_cache["active_fallback"]["model"]

        invite_url = (
            f"https://discord.com/oauth2/authorize?client_id={bot_id}&permissions=8&scope=bot%20applications.commands"
            if bot_id
            else None
        )

        return web.json_response({
            "online": bool(bot_user),
            "bot_name": bot_name,
            "bot_id": str(bot_id) if bot_id else None,
            "avatar_url": _bot_avatar_url(bot),
            "invite_url": invite_url,
            "prefix": str(getattr(cog, "primary_prefix", "-") or "-"),
            "uptime_seconds": uptime_seconds,
            "started_at": datetime.datetime.fromtimestamp(started_at, tz=datetime.timezone.utc).isoformat(),
            "latency_ms": latency_ms,
            "latency_history": history,
            "guild_count": len(guilds),
            "user_count": user_count,
            "cog_count": cog_count,
            "ai_model": ai_model,
            "ai_active_fallback": ai_active_fallback,
        })

    async def handle_public_commands(request: web.Request) -> web.Response:
        _enforce_rate_limit(request, "pub_cmds", capacity=60.0, refill_per_sec=2.0)
        now = time.monotonic()
        if commands_cache["data"] is not None and now < commands_cache["expires"]:
            return web.json_response(commands_cache["data"])
        prefix = str(getattr(cog, "primary_prefix", "-") or "-")
        data = _collect_public_commands(cog.bot, prefix)
        commands_cache["data"] = data
        commands_cache["expires"] = now + 600.0  # 10 minutes
        return web.json_response(data)

    # ── Discord OAuth2 Routes ────────────────────────────────────────────────

    async def handle_auth_login(request: web.Request) -> web.Response:
        _enforce_rate_limit(request, "auth", capacity=10.0, refill_per_sec=10.0 / 60.0)
        bot_user = getattr(cog.bot, "user", None)
        client_id = str(getattr(cog, "oauth_client_id", "") or (bot_user.id if bot_user else ""))
        client_secret = str(getattr(cog, "oauth_client_secret", "") or "")
        if not client_id or not client_secret:
            return web.json_response(
                {"error": "Discord OAuth is not configured yet. Ask the bot owner to set it up."},
                status=503,
            )

        nonce = secrets.token_urlsafe(24)
        state_token = sign_payload(
            {"nonce": nonce, "exp": int(time.time() + OAUTH_STATE_TTL_SECONDS)},
            _session_secret(),
        )
        qs = urlencode({
            "client_id": client_id,
            "redirect_uri": _oauth_redirect_uri(),
            "response_type": "code",
            "scope": "identify guilds",
            "state": state_token,
            "prompt": "none",
        })
        resp = web.Response(status=302, headers={"Location": f"{DISCORD_OAUTH_AUTHORIZE}?{qs}"})
        resp.set_cookie(
            OAUTH_STATE_COOKIE_NAME,
            state_token,
            max_age=OAUTH_STATE_TTL_SECONDS,
            httponly=True,
            secure=_is_secure_cookie(),
            samesite="Lax",
            path="/",
        )
        return resp

    async def handle_auth_callback(request: web.Request) -> web.Response:
        _enforce_rate_limit(request, "auth", capacity=10.0, refill_per_sec=10.0 / 60.0)
        fe = str(getattr(cog, "frontend_origin", "https://project.sablinova.com")).rstrip("/")

        err = request.query.get("error")
        if err:
            return web.Response(status=302, headers={"Location": f"{fe}/dashboard?auth_error={err}"})

        code = request.query.get("code")
        state_param = request.query.get("state")
        state_cookie = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
        secret = _session_secret()

        if (
            not code
            or not state_param
            or not state_cookie
            or not secrets.compare_digest(state_param, state_cookie)
            or not verify_payload(state_param, secret)
        ):
            return web.Response(status=302, headers={"Location": f"{fe}/dashboard?auth_error=invalid_state"})

        bot_user = getattr(cog.bot, "user", None)
        client_id = str(getattr(cog, "oauth_client_id", "") or (bot_user.id if bot_user else ""))
        client_secret = str(getattr(cog, "oauth_client_secret", "") or "")
        if not client_id or not client_secret:
            return web.Response(status=302, headers={"Location": f"{fe}/dashboard?auth_error=oauth_unconfigured"})

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
                token_resp = await session.post(
                    f"{DISCORD_API_BASE}/oauth2/token",
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": _oauth_redirect_uri(),
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                if token_resp.status != 200:
                    log.warning("Discord OAuth token exchange returned HTTP %s", token_resp.status)
                    return web.Response(status=302, headers={"Location": f"{fe}/dashboard?auth_error=token_exchange_failed"})
                token_json = await token_resp.json()
                access_token = token_json.get("access_token")
                if not access_token:
                    return web.Response(status=302, headers={"Location": f"{fe}/dashboard?auth_error=missing_token"})

                me_resp = await session.get(
                    f"{DISCORD_API_BASE}/users/@me",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                # Access token is never stored beyond this request scope
                if me_resp.status != 200:
                    return web.Response(status=302, headers={"Location": f"{fe}/dashboard?auth_error=profile_fetch_failed"})
                me_json = await me_resp.json()
        except Exception as exc:
            log.warning("Discord OAuth callback error: %s", exc)
            return web.Response(status=302, headers={"Location": f"{fe}/dashboard?auth_error=network_error"})

        uid = int(me_json["id"])
        user_profiles[uid] = {
            "username": str(me_json.get("username") or ""),
            "display_name": str(me_json.get("global_name") or me_json.get("username") or ""),
            "avatar_url": _discord_avatar_url(uid, me_json.get("avatar")),
            "cached_at": time.monotonic(),
        }
        sess_token, _exp = create_session_token(uid, secret)

        resp = web.Response(status=302, headers={"Location": f"{fe}/dashboard"})
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            sess_token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            secure=_is_secure_cookie(),
            samesite="Lax",
            path="/",
        )
        resp.del_cookie(OAUTH_STATE_COOKIE_NAME, path="/")
        return resp

    async def handle_auth_logout(request: web.Request) -> web.Response:
        sess = _require_session(request)
        _require_csrf_and_origin(request, sess)
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    # ── Authenticated User & Guild Routes ────────────────────────────────────

    async def handle_me(request: web.Request) -> web.Response:
        sess = _require_session(request)
        uid = sess["uid"]
        exp = sess["exp"]
        bot = cog.bot

        profile = user_profiles.get(uid)
        bot_cached_user = bot.get_user(uid) if hasattr(bot, "get_user") else None
        if bot_cached_user is not None:
            username = str(getattr(bot_cached_user, "name", "") or "")
            display_name = str(getattr(bot_cached_user, "display_name", username) or username)
            da = getattr(bot_cached_user, "display_avatar", None)
            avatar_url = str(da.url) if da and getattr(da, "url", None) else _discord_avatar_url(uid, None)
        elif profile:
            username = profile["username"]
            display_name = profile["display_name"]
            avatar_url = profile["avatar_url"]
        else:
            username = f"user-{uid}"
            display_name = username
            avatar_url = _discord_avatar_url(uid, None)

        is_owner = await _is_bot_owner(bot, uid)
        return web.json_response({
            "id": str(uid),
            "username": username,
            "display_name": display_name,
            "avatar_url": avatar_url,
            "is_owner": is_owner,
            "csrf_token": derive_csrf_token(uid, exp, _session_secret()),
        })

    async def handle_guilds(request: web.Request) -> web.Response:
        sess = _require_session(request)
        uid = sess["uid"]
        bot = cog.bot

        managed: List[Dict[str, Any]] = []
        for g in list(getattr(bot, "guilds", []) or []):
            if await _get_managed_guild(bot, uid, int(g.id)) is not None:
                managed.append({
                    "id": str(g.id),
                    "name": str(g.name),
                    "icon_url": _guild_icon_url(g),
                    "member_count": int(getattr(g, "member_count", 0) or 0),
                })

        managed.sort(key=lambda item: item["name"].lower())
        return web.json_response({"guilds": managed})

    async def _require_guild_access(request: web.Request, *, write: bool = False) -> Tuple[Dict[str, int], Any]:
        sess = _require_session(request)
        if write:
            _require_csrf_and_origin(request, sess)
            _enforce_rate_limit(request, f"write:{sess['uid']}", capacity=30.0, refill_per_sec=0.5)
        try:
            guild_id = int(request.match_info["guild_id"])
        except ValueError as exc:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "Invalid guild ID."}),
                content_type="application/json",
            ) from exc

        guild = await _get_managed_guild(cog.bot, sess["uid"], guild_id)
        if guild is None:
            raise web.HTTPForbidden(
                text=json.dumps({"error": "You need the Manage Server permission in this server."}),
                content_type="application/json",
            )
        return sess, guild

    async def _read_json_body(request: web.Request) -> Any:
        try:
            return await request.json()
        except Exception as exc:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "Request body must be valid JSON."}),
                content_type="application/json",
            ) from exc

    async def handle_get_guild_settings(request: web.Request) -> web.Response:
        sess, guild = await _require_guild_access(request, write=False)
        guild_id = int(guild.id)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])

        sc = cog.bot.get_cog("SabbyCore") if hasattr(cog.bot, "get_cog") else None
        if sc is None or not hasattr(sc, "config_manager"):
            return web.json_response({"error": "SabbyCore cog is not currently loaded."}, status=503)

        cm = sc.config_manager
        raw_guild_cfg = await cm.config.guild(guild).all()
        effective_cfg = await cm.get_effective_config(guild_id=guild_id)

        values = serialize_settings_values(raw_guild_cfg, include_owner=is_owner)
        effective = serialize_settings_values(effective_cfg, include_owner=is_owner)
        directory = serialize_guild_directory(guild)

        return web.json_response({
            "guild": {
                "id": str(guild.id),
                "name": str(guild.name),
                "icon_url": _guild_icon_url(guild),
                "member_count": int(getattr(guild, "member_count", 0) or 0),
            },
            "editable_keys": [k for k, s in EDITABLE_GUILD_KEYS.items() if is_owner or not s.owner_only],
            "values": values,
            "effective_values": effective,
            "schema": serialize_schema(include_owner=is_owner),
            "channels": directory["channels"],
            "roles": directory["roles"],
        })

    async def handle_patch_guild_settings(request: web.Request) -> web.Response:
        sess, guild = await _require_guild_access(request, write=True)
        guild_id = int(guild.id)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])

        sc = cog.bot.get_cog("SabbyCore") if hasattr(cog.bot, "get_cog") else None
        if sc is None or not hasattr(sc, "config_manager"):
            return web.json_response({"error": "SabbyCore cog is not currently loaded."}, status=503)

        body = await _read_json_body(request)

        try:
            validated = validate_guild_settings_patch(body, guild, is_owner=is_owner)
        except ValidationError as verr:
            return web.json_response({"error": str(verr)}, status=400)

        guild_group = sc.config_manager.config.guild(guild)
        for key, val in validated.items():
            await guild_group.set_raw(key, value=val)

        updated_raw = await guild_group.all()
        has_override = any(
            updated_raw.get(k) is not None
            for k in updated_raw.keys()
            if k not in ("override_global", "memories", "channel_shortcuts")
        )
        if bool(updated_raw.get("override_global", False)) != has_override:
            await guild_group.set_raw("override_global", value=has_override)

        effective_cfg = await sc.config_manager.get_effective_config(guild_id=guild_id)
        log.info("[SabbyWeb] User %s updated guild %s settings: %s", sess["uid"], guild_id, sorted(validated.keys()))

        return web.json_response({
            "ok": True,
            "updated": sorted(validated.keys()),
            "values": serialize_settings_values(updated_raw, include_owner=is_owner),
            "effective_values": serialize_settings_values(effective_cfg, include_owner=is_owner),
        })

    async def handle_get_guild_overview(request: web.Request) -> web.Response:
        _sess, guild = await _require_guild_access(request, write=False)
        return web.json_response(await build_guild_overview(cog.bot, guild))

    async def handle_guild_logging(request: web.Request) -> web.Response:
        _sess, guild = await _require_guild_access(request, write=False)
        return web.json_response(await get_guild_logging_state(cog.bot, guild))

    async def handle_patch_guild_logging(request: web.Request) -> web.Response:
        sess, guild = await _require_guild_access(request, write=True)
        body = await _read_json_body(request)
        try:
            updated = await patch_guild_logging_state(cog.bot, guild, body)
        except ValidationError as verr:
            return web.json_response({"error": str(verr)}, status=400)
        log.info("[SabbyWeb] User %s updated guild %s logging: %s", sess["uid"], guild.id, updated)
        state = await get_guild_logging_state(cog.bot, guild)
        state["ok"] = True
        state["updated"] = updated
        return web.json_response(state)

    async def handle_get_guild_moderation(request: web.Request) -> web.Response:
        _sess, guild = await _require_guild_access(request, write=False)
        return web.json_response(await get_guild_moderation_state(cog.bot, guild))

    async def handle_patch_guild_moderation(request: web.Request) -> web.Response:
        sess, guild = await _require_guild_access(request, write=True)
        body = await _read_json_body(request)
        try:
            updated = await patch_guild_moderation_state(cog.bot, guild, body)
        except ValidationError as verr:
            return web.json_response({"error": str(verr)}, status=400)
        log.info("[SabbyWeb] User %s updated guild %s moderation: %s", sess["uid"], guild.id, updated)
        state = await get_guild_moderation_state(cog.bot, guild)
        state["ok"] = True
        state["updated"] = updated
        return web.json_response(state)

    async def handle_get_guild_community(request: web.Request) -> web.Response:
        _sess, guild = await _require_guild_access(request, write=False)
        return web.json_response(await get_guild_community_state(cog.bot, guild))

    async def handle_patch_guild_community(request: web.Request) -> web.Response:
        sess, guild = await _require_guild_access(request, write=True)
        body = await _read_json_body(request)
        try:
            updated = await patch_guild_community_state(cog.bot, guild, body, actor_id=int(sess["uid"]))
        except ValidationError as verr:
            return web.json_response({"error": str(verr)}, status=400)
        log.info("[SabbyWeb] User %s updated guild %s community: %s", sess["uid"], guild.id, updated)
        state = await get_guild_community_state(cog.bot, guild)
        state["ok"] = True
        state["updated"] = updated
        return web.json_response(state)

    async def handle_post_guild_embed_send(request: web.Request) -> web.Response:
        sess, guild = await _require_guild_access(request, write=True)
        body = await _read_json_body(request)
        try:
            res = await send_guild_embed_message(cog.bot, guild, int(sess["uid"]), body)
        except ChannelPermissionError as perr:
            return web.json_response({"error": str(perr)}, status=403)
        except ValidationError as verr:
            return web.json_response({"error": str(verr)}, status=400)
        log.info("[SabbyWeb] User %s sent embed in guild %s channel %s", sess["uid"], guild.id, res.get("channel_id"))
        return web.json_response(res)

    # ── Voice Panel Routes ──────────────────────────────────────────────────

    async def handle_voice_state(request: web.Request) -> web.Response:
        sess = _require_session(request)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])
        data = await build_voice_overview(cog.bot, sess["uid"], is_owner=is_owner)
        return web.json_response(data)

    async def handle_voice_patch_settings(request: web.Request) -> web.Response:
        sess = _require_session(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"voice_write:{sess['uid']}", capacity=20.0, refill_per_sec=0.4)
        try:
            guild_id = int(request.match_info["guild_id"])
        except ValueError:
            return web.json_response({"error": "Invalid guild ID."}, status=400)
        body = await _read_json_body(request)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])
        try:
            updated = await patch_voice_settings(cog.bot, sess["uid"], guild_id, body, is_owner=is_owner)
            return web.json_response(updated)
        except VoiceForbiddenError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except VoiceValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.error("[SabbyWeb] Voice settings patch failed: %s", exc, exc_info=True)
            return web.json_response({"error": f"Failed updating voice settings: {exc}"}, status=500)

    async def handle_voice_favorites(request: web.Request) -> web.Response:
        sess = _require_session(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"voice_fav:{sess['uid']}", capacity=25.0, refill_per_sec=0.5)
        body = await _read_json_body(request)
        if not isinstance(body, dict):
            return web.json_response({"error": "Request body must be a JSON object."}, status=400)
        scope = str(body.get("scope") or "guild").strip().lower()
        raw_gid = body.get("guild_id")
        guild_id = 0
        if raw_gid is not None and str(raw_gid).strip() != "":
            try:
                guild_id = int(str(raw_gid).strip())
            except ValueError:
                return web.json_response({"error": "Invalid guild ID."}, status=400)
        elif scope == "guild":
            return web.json_response({"error": "Invalid guild ID."}, status=400)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])
        try:
            updated = await update_voice_favorite(cog.bot, sess["uid"], guild_id, body, is_owner=is_owner)
            return web.json_response(updated)
        except VoiceForbiddenError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except VoiceValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.error("[SabbyWeb] Voice favorites update failed: %s", exc, exc_info=True)
            return web.json_response({"error": "Failed updating voice favorites."}, status=500)

    async def handle_voice_action(request: web.Request) -> web.Response:
        sess = _require_session(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"voice_action:{sess['uid']}", capacity=10.0, refill_per_sec=0.2)
        try:
            guild_id = int(request.match_info["guild_id"])
        except ValueError:
            return web.json_response({"error": "Invalid guild ID."}, status=400)
        body = await _read_json_body(request)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])
        try:
            res = await run_voice_channel_action(cog.bot, sess["uid"], guild_id, body, is_owner=is_owner)
            return web.json_response(res)
        except VoiceForbiddenError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except VoiceValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.error("[SabbyWeb] Voice action failed: %s", exc, exc_info=True)
            return web.json_response({"error": f"Voice action failed: {exc}"}, status=500)

    async def handle_voice_fish_search(request: web.Request) -> web.Response:
        sess = _require_session(request)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])
        if not await user_has_any_voice_access(cog.bot, sess["uid"], is_owner=is_owner):
            return web.json_response({"error": "Admin or whitelist access required for voice search."}, status=403)
        _enforce_rate_limit(request, f"voice_search:{sess['uid']}", capacity=25.0, refill_per_sec=0.5)
        try:
            page = int(request.query.get("page", "1") or "1")
            page_size = int(request.query.get("page_size", "12") or "12")
        except ValueError:
            page, page_size = 1, 12
        self_only = request.query.get("self", "").lower() in ("1", "true", "yes")
        try:
            res = await search_fish_audio_models(
                cog.bot,
                query=request.query.get("q", ""),
                language=request.query.get("language", ""),
                gender=request.query.get("gender", ""),
                sort_by=request.query.get("sort_by", "score"),
                page=page,
                page_size=page_size,
                self_only=self_only,
                is_owner=is_owner,
            )
            return web.json_response(res)
        except VoiceValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.error("[SabbyWeb] Voice database search failed: %s", exc, exc_info=True)
            return web.json_response({"error": "Voice database search temporarily unavailable."}, status=502)

    async def handle_voice_edge_voices(request: web.Request) -> web.Response:
        sess = _require_session(request)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])
        if not await user_has_any_voice_access(cog.bot, sess["uid"], is_owner=is_owner):
            return web.json_response({"error": "Admin or whitelist access required for voice catalog."}, status=403)
        try:
            res = await list_edge_tts_voices(
                query=request.query.get("q", ""),
                language=request.query.get("language", ""),
                gender=request.query.get("gender", ""),
            )
            return web.json_response(res)
        except VoiceValidationError as exc:
            return web.json_response({"error": str(exc)}, status=502)

    async def handle_voice_preview(request: web.Request) -> web.Response:
        sess = _require_session(request)
        _require_csrf_and_origin(request, sess)
        is_owner = await _is_bot_owner(cog.bot, sess["uid"])
        if not await user_has_any_voice_access(cog.bot, sess["uid"], is_owner=is_owner):
            return web.json_response({"error": "Admin or whitelist access required for audio preview."}, status=403)
        _enforce_rate_limit(request, f"voice_preview:{sess['uid']}", capacity=8.0, refill_per_sec=0.15)
        body = await _read_json_body(request)
        try:
            audio_bytes = await synthesize_voice_preview(cog.bot, body, is_owner=is_owner)
            return web.Response(
                body=audio_bytes,
                content_type="audio/mpeg",
                headers={"Cache-Control": "no-store"},
            )
        except VoiceValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.error("[SabbyWeb] Voice preview failed: %s", exc, exc_info=True)
            return web.json_response({"error": "Audio preview failed."}, status=502)

    # ── Owner-Only Routes ────────────────────────────────────────────────────

    async def _require_owner(request: web.Request) -> Dict[str, int]:
        sess = _require_session(request)
        if not await _is_bot_owner(cog.bot, sess["uid"]):
            raise web.HTTPForbidden(
                text=json.dumps({"error": "Owner permissions required."}),
                content_type="application/json",
            )
        return sess

    async def handle_owner_ai(request: web.Request) -> web.Response:
        await _require_owner(request)
        sc = cog.bot.get_cog("SabbyCore") if hasattr(cog.bot, "get_cog") else None
        if sc is None or not hasattr(sc, "config_manager"):
            return web.json_response({"loaded": False, "error": "SabbyCore cog is not loaded."})

        cm = sc.config_manager
        api_cfg = await cm.get_api_settings()
        mod_cfg = await cm.get_model_settings()
        backups = await cm.get_backup_models()
        rt = _inspect_sabbycore_runtime_caches()

        return web.json_response({
            "loaded": True,
            "endpoint_host": _safe_endpoint_host(api_cfg.get("endpoint")),
            "primary_model": mod_cfg.get("model"),
            "backup_models": list(backups or []),
            "streaming": bool(mod_cfg.get("streaming", False)),
            "active_fallback": rt["active_fallback"],
            "cooldowns": rt["cooldowns"],
            "discovered_models": rt["discovered_models"],
            "models_cache_expires_in": rt["models_cache_expires_in"],
        })

    async def handle_owner_cogs(request: web.Request) -> web.Response:
        await _require_owner(request)
        cogs_map = getattr(cog.bot, "cogs", {}) or {}
        items = []
        for cname, cobj in sorted(cogs_map.items(), key=lambda kv: kv[0].lower()):
            cmd_list = cobj.get_commands() if hasattr(cobj, "get_commands") else []
            items.append({
                "name": str(cname),
                "command_count": len(list(cmd_list or [])),
                "reloadable": str(cname).lower() != "sabbyweb",
            })
        return web.json_response({"total": len(items), "cogs": items})

    async def handle_owner_bot_get(request: web.Request) -> web.Response:
        await _require_owner(request)
        return web.json_response(await get_owner_bot_state(cog.bot))

    async def handle_owner_bot_profile_patch(request: web.Request) -> web.Response:
        sess = await _require_owner(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"owner_profile:{sess['uid']}", capacity=8.0, refill_per_sec=0.15)
        body = await _read_json_body(request)
        try:
            updated = await patch_owner_bot_profile(cog.bot, body, owner_uid=sess["uid"])
            return web.json_response(updated)
        except OwnerValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.error("[SabbyWeb] Failed updating bot profile: %s", exc, exc_info=True)
            return web.json_response({"error": f"Failed updating bot profile: {exc}"}, status=500)

    async def handle_owner_bot_settings_patch(request: web.Request) -> web.Response:
        sess = await _require_owner(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"owner_settings:{sess['uid']}", capacity=15.0, refill_per_sec=0.3)
        body = await _read_json_body(request)
        try:
            updated = await patch_owner_bot_settings(cog.bot, body, owner_uid=sess["uid"])
            return web.json_response(updated)
        except OwnerValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.error("[SabbyWeb] Failed updating bot settings: %s", exc, exc_info=True)
            return web.json_response({"error": f"Failed updating bot settings: {exc}"}, status=500)

    async def handle_owner_cog_load(request: web.Request) -> web.Response:
        sess = await _require_owner(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"cog_lifecycle:{sess['uid']}", capacity=15.0, refill_per_sec=0.25)
        status, res = await manage_owner_cog(
            cog.bot, "load", request.match_info["name"], owner_uid=sess["uid"], commands_cache=commands_cache
        )
        return web.json_response(res, status=status)

    async def handle_owner_cog_unload(request: web.Request) -> web.Response:
        sess = await _require_owner(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"cog_lifecycle:{sess['uid']}", capacity=15.0, refill_per_sec=0.25)
        status, res = await manage_owner_cog(
            cog.bot, "unload", request.match_info["name"], owner_uid=sess["uid"], commands_cache=commands_cache
        )
        return web.json_response(res, status=status)

    async def handle_owner_cog_reload(request: web.Request) -> web.Response:
        sess = await _require_owner(request)
        _require_csrf_and_origin(request, sess)
        _enforce_rate_limit(request, f"reload:{sess['uid']}", capacity=15.0, refill_per_sec=0.25)
        status, res = await manage_owner_cog(
            cog.bot, "reload", request.match_info["name"], owner_uid=sess["uid"], commands_cache=commands_cache
        )
        return web.json_response(res, status=status)

    async def handle_owner_logs_stream(request: web.Request) -> web.StreamResponse:
        await _require_owner(request)
        log_path = str(getattr(cog, "log_path", "/home/sablinova/.local/state/redlogs/Sablinova.log"))
        follow = request.query.get("follow", "1") != "0"

        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await resp.prepare(request)

        async def _send_line(raw: str) -> None:
            safe = redact_log_line(raw.rstrip("\r\n"))
            payload = json.dumps({"line": safe}, ensure_ascii=False)
            await resp.write(f"data: {payload}\n\n".encode("utf-8"))

        if not os.path.exists(log_path):
            await _send_line(f"[sabbyweb] Log file not found at {log_path}")
            await resp.write_eof()
            return resp

        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                # Read up to last 48 KB for initial tail (~80-150 lines)
                start_pos = max(0, size - 49152)
                fh.seek(start_pos)
                chunk = fh.read()
                lines = chunk.splitlines()
                if start_pos > 0 and lines:
                    lines = lines[1:]  # drop partial leading line
                for line in lines[-80:]:
                    await _send_line(line)

                if not follow:
                    await resp.write_eof()
                    return resp

                pos = fh.tell()
                last_ping = time.monotonic()

            while True:
                await asyncio.sleep(0.5)
                if not os.path.exists(log_path):
                    continue
                st_size = os.path.getsize(log_path)
                if st_size < pos:
                    pos = 0  # log rotated
                if st_size > pos:
                    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(pos)
                        new_data = fh.read()
                        pos = fh.tell()
                    for line in new_data.splitlines():
                        await _send_line(line)
                elif (time.monotonic() - last_ping) >= 15.0:
                    await resp.write(b": keepalive\n\n")
                    last_ping = time.monotonic()
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        return resp

    app = web.Application(middlewares=[cors_and_errors_middleware], client_max_size=12 * 1024 * 1024)
    app.router.add_get("/public/status", handle_public_status)
    app.router.add_get("/public/commands", handle_public_commands)
    app.router.add_get("/auth/login", handle_auth_login)
    app.router.add_get("/auth/callback", handle_auth_callback)
    app.router.add_post("/auth/logout", handle_auth_logout)
    app.router.add_get("/me", handle_me)
    app.router.add_get("/guilds", handle_guilds)
    app.router.add_get("/guilds/{guild_id}/overview", handle_get_guild_overview)
    app.router.add_get("/guilds/{guild_id}/settings", handle_get_guild_settings)
    app.router.add_patch("/guilds/{guild_id}/settings", handle_patch_guild_settings)
    app.router.add_get("/guilds/{guild_id}/logging", handle_guild_logging)
    app.router.add_patch("/guilds/{guild_id}/logging", handle_patch_guild_logging)
    app.router.add_get("/guilds/{guild_id}/moderation", handle_get_guild_moderation)
    app.router.add_patch("/guilds/{guild_id}/moderation", handle_patch_guild_moderation)
    app.router.add_get("/guilds/{guild_id}/community", handle_get_guild_community)
    app.router.add_patch("/guilds/{guild_id}/community", handle_patch_guild_community)
    app.router.add_post("/guilds/{guild_id}/embeds/send", handle_post_guild_embed_send)
    app.router.add_get("/voice/state", handle_voice_state)
    app.router.add_patch("/voice/guilds/{guild_id}/settings", handle_voice_patch_settings)
    app.router.add_post("/voice/favorites", handle_voice_favorites)
    app.router.add_post("/voice/guilds/{guild_id}/action", handle_voice_action)
    app.router.add_get("/voice/database", handle_voice_fish_search)
    app.router.add_get("/voice/standard", handle_voice_edge_voices)
    app.router.add_get("/voice/fish/models", handle_voice_fish_search)
    app.router.add_get("/voice/edge/voices", handle_voice_edge_voices)
    app.router.add_post("/voice/preview", handle_voice_preview)
    app.router.add_get("/owner/bot", handle_owner_bot_get)
    app.router.add_patch("/owner/bot/profile", handle_owner_bot_profile_patch)
    app.router.add_patch("/owner/bot/settings", handle_owner_bot_settings_patch)
    app.router.add_get("/owner/ai", handle_owner_ai)
    app.router.add_get("/owner/cogs", handle_owner_cogs)
    app.router.add_post("/owner/cogs/{name}/load", handle_owner_cog_load)
    app.router.add_post("/owner/cogs/{name}/unload", handle_owner_cog_unload)
    app.router.add_post("/owner/cogs/{name}/reload", handle_owner_cog_reload)
    app.router.add_get("/owner/logs/stream", handle_owner_logs_stream)
    return app
