"""
Modular guild management handlers for the SabbyWeb Carl-Bot+ dashboard.
Synchronizes writes across Red Config AND each loaded cog's in-memory cache.
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

import discord

from .settings_schema import ValidationError


class ChannelPermissionError(Exception):
    """Raised when the user lacks Discord channel permissions for a requested action."""


EXTENDED_MODLOG_EVENTS: Tuple[Tuple[str, str, str], ...] = (
    # Messages
    ("message_edit", "Message Edits", "messages"),
    ("message_delete", "Message Deletes", "messages"),
    ("commands_used", "Commands Used", "messages"),
    # Members & Voice
    ("user_join", "Member Joins", "members"),
    ("user_left", "Member Leaves", "members"),
    ("user_change", "Member Profile & Roles", "members"),
    ("voice_change", "Voice Channel Activity", "members"),
    # Roles
    ("role_create", "Role Created", "roles"),
    ("role_change", "Role Updated", "roles"),
    ("role_delete", "Role Deleted", "roles"),
    # Channels, Threads & Server
    ("channel_create", "Channel Created", "server"),
    ("channel_change", "Channel Updated", "server"),
    ("channel_delete", "Channel Deleted", "server"),
    ("thread_create", "Thread Created", "server"),
    ("thread_change", "Thread Updated", "server"),
    ("thread_delete", "Thread Deleted", "server"),
    ("guild_change", "Server Settings Updated", "server"),
    ("emoji_change", "Emojis Updated", "server"),
    ("stickers_change", "Stickers Updated", "server"),
    ("invite_created", "Invite Created", "server"),
    ("invite_deleted", "Invite Deleted", "server"),
)

EXTENDED_MODLOG_EVENT_KEYS: Set[str] = {k for k, _label, _cat in EXTENDED_MODLOG_EVENTS}
DEFENDER_ACTIONS: Set[str] = {"none", "ban", "kick", "softban", "punish", "timeout"}
HONEYPOT_ACTIONS: Set[str] = {"none", "mute", "kick", "ban"}
URLSCAN_PUNISHMENTS: Set[str] = {"none", "delete", "timeout", "kick", "ban"}


def parse_snowflake(raw: Any, *, field: str = "id", allow_none: bool = True) -> Optional[int]:
    if raw is None or raw == "" or raw == 0 or raw == "0":
        if allow_none:
            return None
        raise ValidationError(f"Field '{field}' requires a valid Discord ID.")
    if isinstance(raw, bool):
        raise ValidationError(f"Field '{field}' must be a Discord ID, not boolean.")
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Field '{field}' has invalid Discord ID '{raw}'.") from exc
    if val <= 0:
        if allow_none:
            return None
        raise ValidationError(f"Field '{field}' must be a positive Discord ID.")
    return val


def validate_channel_id(guild: Any, raw: Any, *, field: str = "channel", allow_none: bool = True) -> Optional[int]:
    cid = parse_snowflake(raw, field=field, allow_none=allow_none)
    if cid is None:
        return None
    text_ids = {int(c.id) for c in (getattr(guild, "text_channels", None) or [])}
    all_ids = text_ids | {int(c.id) for c in (getattr(guild, "channels", None) or [])}
    if all_ids and cid not in all_ids:
        raise ValidationError(f"Channel ID '{cid}' for '{field}' does not belong to this server.")
    return cid


def validate_role_id(guild: Any, raw: Any, *, field: str = "role", allow_none: bool = True) -> Optional[int]:
    rid = parse_snowflake(raw, field=field, allow_none=allow_none)
    if rid is None:
        return None
    valid_ids = {
        int(r.id)
        for r in (getattr(guild, "roles", None) or [])
        if not getattr(r, "is_default", lambda: False)() and str(getattr(r, "name", "")) != "@everyone"
    }
    if valid_ids and rid not in valid_ids:
        raise ValidationError(f"Role ID '{rid}' for '{field}' does not belong to this server.")
    return rid


def validate_channel_list(guild: Any, raw: Any, *, field: str, max_items: int = 200) -> List[int]:
    if not isinstance(raw, list):
        raise ValidationError(f"Field '{field}' must be a list of channel IDs.")
    if len(raw) > max_items:
        raise ValidationError(f"Field '{field}' exceeds max limit ({max_items}).")
    out: List[int] = []
    seen: Set[int] = set()
    for item in raw:
        cid = validate_channel_id(guild, item, field=field, allow_none=False)
        if cid is not None and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def validate_role_list(guild: Any, raw: Any, *, field: str, max_items: int = 100) -> List[int]:
    if not isinstance(raw, list):
        raise ValidationError(f"Field '{field}' must be a list of role IDs.")
    if len(raw) > max_items:
        raise ValidationError(f"Field '{field}' exceeds max limit ({max_items}).")
    out: List[int] = []
    seen: Set[int] = set()
    for item in raw:
        rid = validate_role_id(guild, item, field=field, allow_none=False)
        if rid is not None and rid not in seen:
            seen.add(rid)
            out.append(rid)
    return out


def validate_user_list(raw: Any, *, field: str, max_items: int = 200) -> List[int]:
    if not isinstance(raw, list):
        raise ValidationError(f"Field '{field}' must be a list of user IDs.")
    if len(raw) > max_items:
        raise ValidationError(f"Field '{field}' exceeds max limit ({max_items}).")
    out: List[int] = []
    seen: Set[int] = set()
    for item in raw:
        uid = parse_snowflake(item, field=field, allow_none=False)
        if uid is not None and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def validate_bool(raw: Any, *, field: str) -> bool:
    if not isinstance(raw, bool):
        raise ValidationError(f"Field '{field}' must be a boolean.")
    return raw


def validate_int_range(raw: Any, *, field: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool):
        raise ValidationError(f"Field '{field}' must be an integer.")
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Field '{field}' must be an integer.") from exc
    if val < lo or val > hi:
        raise ValidationError(f"Field '{field}' must be between {lo} and {hi}.")
    return val


def validate_https_url(raw: Any, *, field: str) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if len(s) > 1000:
        raise ValidationError(f"Field '{field}' URL is too long (max 1000 chars).")
    parsed = urlparse(s)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValidationError(f"Field '{field}' must be a valid https:// URL.")
    return s


def _str_id(val: Any) -> Optional[str]:
    if not val:
        return None
    try:
        i = int(val)
        return str(i) if i > 0 else None
    except (TypeError, ValueError):
        return None


def _role_hex(role: Any) -> Optional[str]:
    col = getattr(role, "color", None) or getattr(role, "colour", None)
    val = int(getattr(col, "value", 0) or 0)
    if val <= 0:
        return None
    return f"#{val:06x}"


def _guild_icon_url(guild: Any) -> Optional[str]:
    icon = getattr(guild, "icon", None)
    return str(icon.url) if icon else None


def _guild_banner_url(guild: Any) -> Optional[str]:
    banner = getattr(guild, "banner", None)
    return str(banner.url) if banner else None


def serialize_guild_directory(guild: Any) -> Dict[str, Any]:
    channels = []
    for c in sorted(getattr(guild, "text_channels", None) or [], key=lambda ch: getattr(ch, "position", 0)):
        cat = getattr(c, "category", None)
        channels.append({
            "id": str(c.id),
            "name": str(c.name),
            "category": str(cat.name) if cat else None,
            "position": int(getattr(c, "position", 0)),
        })

    roles = []
    for r in sorted(getattr(guild, "roles", None) or [], key=lambda rl: -getattr(rl, "position", 0)):
        if getattr(r, "is_default", lambda: False)() or str(getattr(r, "name", "")) == "@everyone":
            continue
        roles.append({
            "id": str(r.id),
            "name": str(r.name),
            "color": _role_hex(r),
            "position": int(getattr(r, "position", 0)),
            "managed": bool(getattr(r, "managed", False)),
            "mentionable": bool(getattr(r, "mentionable", False)),
        })

    return {"channels": channels, "roles": roles}


def _get_cog(bot: Any, name: str) -> Any:
    return bot.get_cog(name) if hasattr(bot, "get_cog") else None


def _fmt_channel_ref(guild: Any, cid: Any) -> Optional[Dict[str, str]]:
    sid = _str_id(cid)
    if not sid:
        return None
    ch = guild.get_channel(int(sid)) if hasattr(guild, "get_channel") else None
    return {"id": sid, "name": str(ch.name) if ch else f"#{sid}"}


async def _safe_get_modlog_channel(guild: Any) -> Any:
    try:
        from redbot.core import modlog as red_modlog
        return await red_modlog.get_modlog_channel(guild)
    except Exception:
        return None


async def _safe_get_cases(bot: Any, guild: Any, limit: int = 40) -> Tuple[List[Dict[str, Any]], int]:
    try:
        from redbot.core import modlog as red_modlog
        all_cases = await red_modlog.get_all_cases(guild, bot)
    except Exception:
        return [], 0

    total = len(all_cases)
    sorted_cases = sorted(all_cases, key=lambda c: int(getattr(c, "case_number", 0) or 0), reverse=True)[:limit]
    items: List[Dict[str, Any]] = []
    for c in sorted_cases:
        user_obj = getattr(c, "user", None)
        mod_obj = getattr(c, "moderator", None)
        user_id = getattr(user_obj, "id", user_obj) if user_obj is not None else None
        mod_id = getattr(mod_obj, "id", mod_obj) if mod_obj is not None else None
        user_name = str(getattr(user_obj, "name", "") or (f"User {user_id}" if user_id else "Unknown"))
        mod_name = str(getattr(mod_obj, "name", "") or (f"Mod {mod_id}" if mod_id else "Auto / Unknown"))
        created_ts = getattr(c, "created_at", None)
        created_iso = None
        if isinstance(created_ts, (int, float)) and created_ts > 0:
            created_iso = datetime.datetime.fromtimestamp(created_ts, tz=datetime.timezone.utc).isoformat()
        elif isinstance(created_ts, datetime.datetime):
            created_iso = created_ts.isoformat()

        items.append({
            "case_number": int(getattr(c, "case_number", 0) or 0),
            "action_type": str(getattr(c, "action_type", "unknown")),
            "reason": str(getattr(c, "reason", None) or "No reason recorded."),
            "created_at": created_iso,
            "user_id": _str_id(user_id),
            "user_name": user_name,
            "moderator_id": _str_id(mod_id),
            "moderator_name": mod_name,
        })
    return items, total


async def build_guild_overview(bot: Any, guild: Any) -> Dict[str, Any]:
    members = list(getattr(guild, "members", None) or [])
    bot_count = sum(1 for m in members if getattr(m, "bot", False))
    member_count = int(getattr(guild, "member_count", 0) or len(members) or 0)
    human_count = max(0, member_count - bot_count) if members else member_count
    online_count = sum(
        1 for m in members
        if str(getattr(m, "status", "offline")) not in ("offline", "invisible")
    ) if members else None

    directory = serialize_guild_directory(guild)
    text_channels = getattr(guild, "text_channels", None) or []
    voice_channels = getattr(guild, "voice_channels", None) or []
    categories = getattr(guild, "categories", None) or []

    created_at = getattr(guild, "created_at", None)
    created_iso = created_at.isoformat() if isinstance(created_at, datetime.datetime) else None

    # Gather live cog status summaries safely
    modules: Dict[str, Any] = {}

    sc = _get_cog(bot, "SabbyCore")
    if sc is not None and hasattr(sc, "config_manager"):
        try:
            raw_sc = await sc.config_manager.config.guild(guild).all()
            eff_sc = await sc.config_manager.get_effective_config(guild_id=int(guild.id))
            modules["sabbycore"] = {
                "loaded": True,
                "override_global": bool(raw_sc.get("override_global", False)),
                "trigger_mode": str(eff_sc.get("trigger_mode", "mention_reply")),
                "websearch_enabled": bool(eff_sc.get("websearch_enabled", True)),
            }
        except Exception:
            modules["sabbycore"] = {"loaded": True}
    else:
        modules["sabbycore"] = {"loaded": False}

    ml_ch = await _safe_get_modlog_channel(guild)
    eml = _get_cog(bot, "ExtendedModLog")
    eml_enabled = 0
    if eml is not None and hasattr(eml, "config"):
        try:
            eml_data = await eml.config.guild(guild).all()
            eml_enabled = sum(
                1 for k in EXTENDED_MODLOG_EVENT_KEYS
                if isinstance(eml_data.get(k), dict) and eml_data[k].get("enabled")
            )
        except Exception:
            pass
    modules["logging"] = {
        "loaded": eml is not None,
        "modlog_channel": _fmt_channel_ref(guild, getattr(ml_ch, "id", None)),
        "enabled_events": eml_enabled,
        "total_events": len(EXTENDED_MODLOG_EVENTS),
    }

    ilog = _get_cog(bot, "ImageLog")
    ilog_ch = None
    if ilog is not None and hasattr(ilog, "config"):
        try:
            ilog_data = await ilog.config.guild(guild).all()
            ilog_ch = _str_id(ilog_data.get("channel"))
        except Exception:
            pass
    modules["imagelog"] = {"loaded": ilog is not None, "channel_id": ilog_ch}

    df = _get_cog(bot, "Defender")
    if df is not None and hasattr(df, "config"):
        try:
            ddata = await df.config.guild(guild).all()
            active_mods = [
                label
                for key, label in (
                    ("invite_filter_enabled", "Invite filter"),
                    ("raider_detection_enabled", "Raider detection"),
                    ("join_monitor_enabled", "Join monitor"),
                    ("warden_enabled", "Warden rules"),
                )
                if ddata.get(key)
            ]
            modules["defender"] = {
                "loaded": True,
                "enabled": bool(ddata.get("enabled", False)),
                "active_modules": active_mods,
                "warden_rules": len(ddata.get("wd_rules") or {}),
            }
        except Exception:
            modules["defender"] = {"loaded": True, "enabled": False, "active_modules": [], "warden_rules": 0}
    else:
        modules["defender"] = {"loaded": False, "enabled": False, "active_modules": [], "warden_rules": 0}

    hp = _get_cog(bot, "SabHoneypot")
    if hp is not None and hasattr(hp, "config"):
        try:
            hpdata = await hp.config.guild(guild).all()
            modules["sabhoneypot"] = {
                "loaded": True,
                "enabled": bool(hpdata.get("enabled", False)),
                "action": str(hpdata.get("action") or "none"),
                "honeypot_channel": _str_id(hpdata.get("honeypot_channel")),
            }
        except Exception:
            modules["sabhoneypot"] = {"loaded": True, "enabled": False}
    else:
        modules["sabhoneypot"] = {"loaded": False, "enabled": False}

    us = _get_cog(bot, "URLScan")
    if us is not None and hasattr(us, "config"):
        try:
            usdata = await us.config.guild(guild).all()
            modules["urlscan"] = {
                "loaded": True,
                "autoscan_enabled": bool(usdata.get("autoscan_enabled", False)),
                "punishment": str(usdata.get("punishment") or "delete"),
            }
        except Exception:
            modules["urlscan"] = {"loaded": True, "autoscan_enabled": False}
    else:
        modules["urlscan"] = {"loaded": False, "autoscan_enabled": False}

    lf = _get_cog(bot, "LinkFixer")
    if lf is not None and hasattr(lf, "config"):
        try:
            lfdata = await lf.config.guild(guild).all()
            modules["linkfixer"] = {"loaded": True, "enabled": bool(lfdata.get("enabled", False))}
        except Exception:
            modules["linkfixer"] = {"loaded": True, "enabled": False}
    else:
        modules["linkfixer"] = {"loaded": False, "enabled": False}

    sn = _get_cog(bot, "SabbySnipe")
    if sn is not None and hasattr(sn, "config"):
        try:
            sndata = await sn.config.guild(guild).all()
            modules["sabbysnipe"] = {"loaded": True, "enabled": bool(sndata.get("enabled", True))}
        except Exception:
            modules["sabbysnipe"] = {"loaded": True, "enabled": True}
    else:
        modules["sabbysnipe"] = {"loaded": False, "enabled": False}

    sd = _get_cog(bot, "SabDownloader")
    if sd is not None and hasattr(sd, "config"):
        try:
            sddata = await sd.config.guild(guild).all()
            modules["sabdownloader"] = {"loaded": True, "enabled": bool(sddata.get("enabled", True))}
        except Exception:
            modules["sabdownloader"] = {"loaded": True, "enabled": True}
    else:
        modules["sabdownloader"] = {"loaded": False, "enabled": False}

    sb = _get_cog(bot, "Starboard")
    sb_list = list((getattr(sb, "starboards", {}) or {}).get(int(guild.id), {}).values()) if sb else []
    modules["starboard"] = {
        "loaded": sb is not None,
        "count": len(sb_list),
        "active": sum(1 for item in sb_list if getattr(item, "enabled", False)),
    }

    rt_cog = _get_cog(bot, "RoleTools")
    auto_roles_count = 0
    if rt_cog is not None and hasattr(rt_cog, "config"):
        try:
            rt_data = await rt_cog.config.guild(guild).all()
            auto_roles_count = len(rt_data.get("auto_roles") or [])
        except Exception:
            pass
    adm_cog = _get_cog(bot, "Admin")
    selfroles_count = 0
    if adm_cog is not None and hasattr(adm_cog, "config"):
        try:
            adm_data = await adm_cog.config.guild(guild).all()
            selfroles_count = len(adm_data.get("selfroles") or [])
        except Exception:
            pass
    modules["roles"] = {
        "roletools_loaded": rt_cog is not None,
        "auto_roles_count": auto_roles_count,
        "selfroles_count": selfroles_count,
    }

    tags_cog = _get_cog(bot, "Tags")
    unique_tags = set()
    if tags_cog is not None:
        gcache = (getattr(tags_cog, "guild_tag_cache", None) or {}).get(int(guild.id), {})
        unique_tags = {getattr(t, "name", k) for k, t in gcache.items()}
    retrig_cog = _get_cog(bot, "ReTrigger")
    retrig_map = (getattr(retrig_cog, "triggers", None) or {}).get(int(guild.id), {}) if retrig_cog else {}
    modules["automation"] = {
        "tags_loaded": tags_cog is not None,
        "tags_count": len(unique_tags),
        "retrigger_loaded": retrig_cog is not None,
        "triggers_count": len(retrig_map),
        "triggers_enabled": sum(1 for t in retrig_map.values() if getattr(t, "enabled", False)),
    }

    _cases, total_cases = await _safe_get_cases(bot, guild, limit=1)
    modules["modlog_cases"] = total_cases

    return {
        "guild": {
            "id": str(guild.id),
            "name": str(guild.name),
            "icon_url": _guild_icon_url(guild),
            "banner_url": _guild_banner_url(guild),
            "owner_id": _str_id(getattr(guild, "owner_id", None)),
            "created_at": created_iso,
            "member_count": member_count,
            "human_count": human_count,
            "bot_count": bot_count,
            "online_count": online_count,
            "channel_count": len(text_channels) + len(voice_channels),
            "text_channel_count": len(text_channels),
            "voice_channel_count": len(voice_channels),
            "category_count": len(categories),
            "role_count": len(directory["roles"]),
            "boost_level": int(getattr(guild, "premium_tier", 0) or 0),
            "boost_count": int(getattr(guild, "premium_subscription_count", 0) or 0),
        },
        "modules": modules,
        "channels": directory["channels"],
        "roles": directory["roles"],
    }


async def get_guild_logging_state(bot: Any, guild: Any) -> Dict[str, Any]:
    sources: List[Dict[str, Any]] = []
    ml_ch = await _safe_get_modlog_channel(guild)
    modlog_channel_id = _str_id(getattr(ml_ch, "id", None))
    sources.append({
        "source": "Red ModLog",
        "channel": {"id": modlog_channel_id, "name": str(ml_ch.name)} if ml_ch and modlog_channel_id else None,
        "events": ["mod cases"],
    })

    ilog = _get_cog(bot, "ImageLog")
    imagelog_state: Dict[str, Any] = {"loaded": ilog is not None, "channel": None, "log_moderator_self_deletes": True}
    if ilog is not None and hasattr(ilog, "config"):
        try:
            idata = await ilog.config.guild(guild).all()
            imagelog_state = {
                "loaded": True,
                "channel": _str_id(idata.get("channel")),
                "log_moderator_self_deletes": bool(idata.get("log_moderator_self_deletes", True)),
            }
            sources.append({
                "source": "ImageLog",
                "channel": _fmt_channel_ref(guild, idata.get("channel")),
                "events": [],
            })
        except Exception:
            pass

    glog = _get_cog(bot, "GuildLog")
    guildlog_state: Dict[str, Any] = {
        "loaded": glog is not None,
        "channel": None,
        "embeds": True,
        "join_msg": "",
        "leave_msg": "",
    }
    if glog is not None and hasattr(glog, "config"):
        try:
            gldata = await glog.config.guild(guild).all()
            guildlog_state["channel"] = _str_id(gldata.get("channel"))
            guildlog_state["embeds"] = bool(gldata.get("embeds", True))
            jdata = gldata.get("join") if isinstance(gldata.get("join"), dict) else {}
            ldata = gldata.get("leave") if isinstance(gldata.get("leave"), dict) else {}
            guildlog_state["join_msg"] = str(jdata.get("msg", "") or "")
            guildlog_state["leave_msg"] = str(ldata.get("msg", "") or "")
            sources.append({
                "source": "GuildLog",
                "channel": _fmt_channel_ref(guild, gldata.get("channel")),
                "events": [],
            })
        except Exception:
            pass

    eml = _get_cog(bot, "ExtendedModLog")
    eml_events: List[Dict[str, Any]] = []
    ignored_channels: List[str] = []
    ignored_users: List[str] = []
    ignored_mods: List[str] = []
    invite_links = False
    if eml is not None and hasattr(eml, "config"):
        try:
            edata = await eml.config.guild(guild).all()
            events_summary = []
            for key, label, cat in EXTENDED_MODLOG_EVENTS:
                raw_ev = edata.get(key) if isinstance(edata.get(key), dict) else {}
                ch_id = _str_id(raw_ev.get("channel"))
                eml_events.append({
                    "key": key,
                    "label": label,
                    "category": cat,
                    "enabled": bool(raw_ev.get("enabled", False)),
                    "channel": ch_id,
                    "bots": bool(raw_ev["bots"]) if "bots" in raw_ev else None,
                    "embed": bool(raw_ev["embed"]) if "embed" in raw_ev else None,
                })
                if raw_ev.get("enabled"):
                    events_summary.append({
                        "event": key,
                        "channel": _fmt_channel_ref(guild, raw_ev.get("channel")),
                    })
            ignored_channels = [str(int(x)) for x in (edata.get("ignored_channels") or []) if x]
            ignored_users = [str(int(x)) for x in (edata.get("ignored_users") or []) if x]
            ignored_mods = [str(int(x)) for x in (edata.get("ignored_mods") or []) if x]
            invite_links = bool(edata.get("invite_links", False))
            sources.append({"source": "ExtendedModLog", "channel": None, "events": events_summary})
        except Exception:
            pass

    return {
        "guild_id": str(guild.id),
        "sources": sources,
        "modlog_channel": modlog_channel_id,
        "imagelog": imagelog_state,
        "guildlog": guildlog_state,
        "extendedmodlog": {
            "loaded": eml is not None,
            "events": eml_events,
            "ignored_channels": ignored_channels,
            "ignored_users": ignored_users,
            "ignored_mods": ignored_mods,
            "invite_links": invite_links,
        },
        **serialize_guild_directory(guild),
    }


async def patch_guild_logging_state(bot: Any, guild: Any, body: Any) -> List[str]:
    if not isinstance(body, dict):
        raise ValidationError("Request body must be a JSON object.")

    updated: List[str] = []

    if "modlog_channel" in body:
        cid = validate_channel_id(guild, body["modlog_channel"], field="modlog_channel", allow_none=True)
        try:
            from redbot.core import modlog as red_modlog
            target_ch = guild.get_channel(cid) if cid else None
            await red_modlog.set_modlog_channel(guild, target_ch)
            updated.append("modlog_channel")
        except Exception as exc:
            raise ValidationError(f"Could not update Red ModLog channel: {exc}") from exc

    if "imagelog" in body:
        ilog = _get_cog(bot, "ImageLog")
        if ilog is None or not hasattr(ilog, "config"):
            raise ValidationError("ImageLog cog is not loaded.")
        ipatch = body["imagelog"]
        if not isinstance(ipatch, dict):
            raise ValidationError("Field 'imagelog' must be an object.")
        gg = ilog.config.guild(guild)
        if "channel" in ipatch:
            cid = validate_channel_id(guild, ipatch["channel"], field="imagelog.channel", allow_none=True)
            val = cid or 0
            await gg.set_raw("channel", value=val)
            if hasattr(ilog, "logchannels") and isinstance(ilog.logchannels, dict):
                ilog.logchannels[int(guild.id)] = val
            updated.append("imagelog.channel")
        if "log_moderator_self_deletes" in ipatch:
            flag = validate_bool(ipatch["log_moderator_self_deletes"], field="imagelog.log_moderator_self_deletes")
            await gg.set_raw("log_moderator_self_deletes", value=flag)
            updated.append("imagelog.log_moderator_self_deletes")

    if "extendedmodlog" in body:
        eml = _get_cog(bot, "ExtendedModLog")
        if eml is None or not hasattr(eml, "config"):
            raise ValidationError("ExtendedModLog cog is not loaded.")
        epatch = body["extendedmodlog"]
        if not isinstance(epatch, dict):
            raise ValidationError("Field 'extendedmodlog' must be an object.")

        gg = eml.config.guild(guild)
        current_all = await gg.all()
        if not hasattr(eml, "settings") or not isinstance(eml.settings, dict):
            eml.settings = {}
        ram_guild = eml.settings.setdefault(int(guild.id), dict(current_all))

        events_patch = epatch.get("events")
        if events_patch is not None:
            if not isinstance(events_patch, dict):
                raise ValidationError("Field 'extendedmodlog.events' must be an object keyed by event name.")
            for ev_key, ev_updates in events_patch.items():
                if ev_key not in EXTENDED_MODLOG_EVENT_KEYS:
                    raise ValidationError(f"Unknown ExtendedModLog event '{ev_key}'.")
                if not isinstance(ev_updates, dict):
                    raise ValidationError(f"Event '{ev_key}' payload must be an object.")
                cur_ev = dict(current_all.get(ev_key) or {"enabled": False, "channel": None})
                if "enabled" in ev_updates:
                    cur_ev["enabled"] = validate_bool(ev_updates["enabled"], field=f"{ev_key}.enabled")
                if "channel" in ev_updates:
                    cur_ev["channel"] = validate_channel_id(
                        guild, ev_updates["channel"], field=f"{ev_key}.channel", allow_none=True
                    )
                if "bots" in ev_updates and "bots" in cur_ev:
                    cur_ev["bots"] = validate_bool(ev_updates["bots"], field=f"{ev_key}.bots")
                if "embed" in ev_updates and "embed" in cur_ev:
                    cur_ev["embed"] = validate_bool(ev_updates["embed"], field=f"{ev_key}.embed")
                await gg.set_raw(ev_key, value=cur_ev)
                current_all[ev_key] = cur_ev
                ram_guild[ev_key] = cur_ev
                updated.append(f"extendedmodlog.{ev_key}")

        if "apply_default_channel_to_enabled" in epatch and epatch["apply_default_channel_to_enabled"]:
            def_cid = validate_channel_id(
                guild, epatch["apply_default_channel_to_enabled"], field="apply_default_channel_to_enabled", allow_none=False
            )
            for ev_key in EXTENDED_MODLOG_EVENT_KEYS:
                cur_ev = dict(current_all.get(ev_key) or {})
                if cur_ev.get("enabled"):
                    cur_ev["channel"] = def_cid
                    await gg.set_raw(ev_key, value=cur_ev)
                    current_all[ev_key] = cur_ev
                    ram_guild[ev_key] = cur_ev
            updated.append("extendedmodlog.bulk_channel")

        for list_field, validator in (
            ("ignored_channels", lambda v, f: validate_channel_list(guild, v, field=f)),
            ("ignored_users", lambda v, f: validate_user_list(v, field=f)),
            ("ignored_mods", lambda v, f: validate_user_list(v, field=f)),
        ):
            if list_field in epatch:
                cleaned = validator(epatch[list_field], f"extendedmodlog.{list_field}")
                await gg.set_raw(list_field, value=cleaned)
                ram_guild[list_field] = cleaned
                updated.append(f"extendedmodlog.{list_field}")

        if "invite_links" in epatch:
            flag = validate_bool(epatch["invite_links"], field="extendedmodlog.invite_links")
            await gg.set_raw("invite_links", value=flag)
            ram_guild["invite_links"] = flag
            updated.append("extendedmodlog.invite_links")

    if "guildlog" in body:
        glog = _get_cog(bot, "GuildLog")
        if glog is None or not hasattr(glog, "config"):
            raise ValidationError("GuildLog cog is not loaded.")
        glpatch = body["guildlog"]
        if not isinstance(glpatch, dict):
            raise ValidationError("Field 'guildlog' must be an object.")
        gg = glog.config.guild(guild)
        if "channel" in glpatch:
            cid = validate_channel_id(guild, glpatch["channel"], field="guildlog.channel", allow_none=True)
            await gg.set_raw("channel", value=cid)
            updated.append("guildlog.channel")
        if "embeds" in glpatch:
            flag = validate_bool(glpatch["embeds"], field="guildlog.embeds")
            await gg.set_raw("embeds", value=flag)
            updated.append("guildlog.embeds")
        if "join_msg" in glpatch:
            msg = str(glpatch["join_msg"] or "").strip()[:500]
            cur_join = await gg.get_raw("join", default={})
            if not isinstance(cur_join, dict):
                cur_join = {}
            cur_join["msg"] = msg
            await gg.set_raw("join", value=cur_join)
            updated.append("guildlog.join_msg")
        if "leave_msg" in glpatch:
            msg = str(glpatch["leave_msg"] or "").strip()[:500]
            cur_leave = await gg.get_raw("leave", default={})
            if not isinstance(cur_leave, dict):
                cur_leave = {}
            cur_leave["msg"] = msg
            await gg.set_raw("leave", value=cur_leave)
            updated.append("guildlog.leave_msg")

    return updated


async def get_guild_moderation_state(bot: Any, guild: Any) -> Dict[str, Any]:
    df = _get_cog(bot, "Defender")
    defender_state: Dict[str, Any] = {"loaded": df is not None}
    if df is not None and hasattr(df, "config"):
        try:
            d = await df.config.guild(guild).all()
            wd_rules = d.get("wd_rules") or {}
            defender_state = {
                "loaded": True,
                "enabled": bool(d.get("enabled", False)),
                "notify_channel": _str_id(d.get("notify_channel")),
                "notify_role": _str_id(d.get("notify_role")),
                "punish_role": _str_id(d.get("punish_role")),
                "punish_message": str(d.get("punish_message") or ""),
                "trusted_roles": [str(int(r)) for r in (d.get("trusted_roles") or []) if r],
                "helper_roles": [str(int(r)) for r in (d.get("helper_roles") or []) if r],
                "rank3_joined_days": int(d.get("rank3_joined_days", 1)),
                "rank3_min_messages": int(d.get("rank3_min_messages", 50)),
                "count_messages": bool(d.get("count_messages", True)),
                "invite_filter_enabled": bool(d.get("invite_filter_enabled", False)),
                "invite_filter_rank": int(d.get("invite_filter_rank", 4)),
                "invite_filter_action": str(d.get("invite_filter_action", "none")),
                "invite_filter_exclude_own_invites": bool(d.get("invite_filter_exclude_own_invites", True)),
                "invite_filter_delete_message": bool(d.get("invite_filter_delete_message", True)),
                "raider_detection_enabled": bool(d.get("raider_detection_enabled", False)),
                "raider_detection_rank": int(d.get("raider_detection_rank", 3)),
                "raider_detection_messages": int(d.get("raider_detection_messages", 15)),
                "raider_detection_minutes": int(d.get("raider_detection_minutes", 1)),
                "raider_detection_action": str(d.get("raider_detection_action", "ban")),
                "raider_detection_wipe": int(d.get("raider_detection_wipe", 1)),
                "join_monitor_enabled": bool(d.get("join_monitor_enabled", False)),
                "join_monitor_n_users": int(d.get("join_monitor_n_users", 10)),
                "join_monitor_minutes": int(d.get("join_monitor_minutes", 5)),
                "join_monitor_v_level": int(d.get("join_monitor_v_level", 0)),
                "join_monitor_susp_hours": int(d.get("join_monitor_susp_hours", 0)),
                "warden_enabled": bool(d.get("warden_enabled", True)),
                "warden_rules": sorted(wd_rules.keys()),
            }
        except Exception:
            pass

    hp = _get_cog(bot, "SabHoneypot")
    honeypot_state: Dict[str, Any] = {"loaded": hp is not None}
    if hp is not None and hasattr(hp, "config"):
        try:
            h = await hp.config.guild(guild).all()
            honeypot_state = {
                "loaded": True,
                "enabled": bool(h.get("enabled", False)),
                "action": str(h.get("action") or "none"),
                "honeypot_channel": _str_id(h.get("honeypot_channel")),
                "logs_channel": _str_id(h.get("logs_channel")),
                "ping_role": _str_id(h.get("ping_role")),
                "mute_role": _str_id(h.get("mute_role")),
                "kick_delete_days": int(h.get("kick_delete_days", 1)),
                "ban_delete_days": int(h.get("ban_delete_days", 3)),
            }
        except Exception:
            pass

    us = _get_cog(bot, "URLScan")
    urlscan_state: Dict[str, Any] = {"loaded": us is not None}
    if us is not None and hasattr(us, "config"):
        try:
            u = await us.config.guild(guild).all()
            urlscan_state = {
                "loaded": True,
                "autoscan_enabled": bool(u.get("autoscan_enabled", False)),
                "log_channel": _str_id(u.get("log_channel")),
                "punishment": str(u.get("punishment") or "delete"),
                "punishment_duration": int(u.get("punishment_duration", 60)),
            }
        except Exception:
            pass

    bm = _get_cog(bot, "BanMessage")
    banmsg_state: Dict[str, Any] = {"loaded": bm is not None}
    if bm is not None and hasattr(bm, "config"):
        try:
            b = await bm.config.guild(guild).all()
            banmsg_state = {
                "loaded": True,
                "channel": _str_id(b.get("channel")),
                "hackban": bool(b.get("hackban", True)),
                "template_count": len(b.get("message_templates") or []),
            }
        except Exception:
            pass

    sm = _get_cog(bot, "SabMuteMessage")
    mutemsg_state: Dict[str, Any] = {"loaded": sm is not None}
    if sm is not None and hasattr(sm, "config"):
        try:
            m = await sm.config.guild(guild).all()
            mutemsg_state = {
                "loaded": True,
                "channel": _str_id(m.get("channel")),
                "mute_role": _str_id(m.get("mute_role")),
                "detect_timeout": bool(m.get("detect_timeout", True)),
                "detect_role": bool(m.get("detect_role", False)),
                "template_count": len(m.get("message_templates") or []),
            }
        except Exception:
            pass

    ibl = _get_cog(bot, "InviteBlocklist")
    invite_blocklist_state: Dict[str, Any] = {"loaded": ibl is not None}
    if ibl is not None and hasattr(ibl, "config"):
        try:
            ib = await ibl.config.guild(guild).all()
            invite_blocklist_state = {
                "loaded": True,
                "all_invites": bool(ib.get("all_invites", False)),
                "blacklist": [str(int(x)) for x in (ib.get("blacklist") or []) if x],
                "whitelist": [str(int(x)) for x in (ib.get("whitelist") or []) if x],
                "immunity_list": [str(int(x)) for x in (ib.get("immunity_list") or []) if x],
            }
        except Exception:
            pass

    ap = _get_cog(bot, "AntiPhishing")
    antiphishing_state: Dict[str, Any] = {"loaded": ap is not None}
    if ap is not None and hasattr(ap, "config"):
        try:
            apd = await ap.config.guild(guild).all()
            antiphishing_state = {
                "loaded": True,
                "action": str(apd.get("action", "notify") or "notify"),
                "log_channel": _str_id(apd.get("log_channel")),
                "caught": int(apd.get("caught", 0) or 0),
            }
        except Exception:
            pass

    flt = _get_cog(bot, "Filter")
    filter_state: Dict[str, Any] = {"loaded": flt is not None}
    if flt is not None and hasattr(flt, "config"):
        try:
            fd = await flt.config.guild(guild).all()
            filter_state = {
                "loaded": True,
                "words": [str(w) for w in (fd.get("filter") or [])],
                "filterban_count": int(fd.get("filterban_count", 0) or 0),
                "filterban_time": int(fd.get("filterban_time", 0) or 0),
                "filter_names": bool(fd.get("filter_names", False)),
                "filter_default_name": str(fd.get("filter_default_name", "John Doe") or "John Doe"),
            }
        except Exception:
            pass

    mutes = _get_cog(bot, "Mutes")
    mutes_state: Dict[str, Any] = {"loaded": mutes is not None}
    if mutes is not None and hasattr(mutes, "config"):
        try:
            md = await mutes.config.guild(guild).all()
            mutes_state = {
                "loaded": True,
                "mute_role": _str_id(md.get("mute_role")),
                "notification_channel": _str_id(md.get("notification_channel")),
                "default_time": int(md.get("default_time", 0) or 0),
                "dm": bool(md.get("dm", False)),
                "show_mod": bool(md.get("show_mod", False)),
            }
        except Exception:
            pass

    mod_cog = _get_cog(bot, "Mod")
    mod_state: Dict[str, Any] = {"loaded": mod_cog is not None}
    if mod_cog is not None and hasattr(mod_cog, "config"):
        try:
            modd = await mod_cog.config.guild(guild).all()
            mod_state = {
                "loaded": True,
                "respect_hierarchy": bool(modd.get("respect_hierarchy", True)),
                "delete_repeats": int(modd.get("delete_repeats", -1)),
                "delete_delay": int(modd.get("delete_delay", -1)),
                "dm_on_kickban": bool(modd.get("dm_on_kickban", False)),
                "require_reason": bool(modd.get("require_reason", False)),
                "default_tempban_duration": int(modd.get("default_tempban_duration", 86400) or 86400),
                "track_nicknames": bool(modd.get("track_nicknames", True)),
            }
        except Exception:
            pass

    ad = _get_cog(bot, "AutoDelete")
    autodelete_state: Dict[str, Any] = {"loaded": ad is not None}
    if ad is not None and hasattr(ad, "config"):
        try:
            add = await ad.config.guild(guild).all()
            raw_chs = add.get("channels") if isinstance(add.get("channels"), dict) else {}
            autodelete_state = {
                "loaded": True,
                "log_channel": _str_id(add.get("log_channel")),
                "ignore": [str(int(x)) for x in (add.get("ignore") or []) if x],
                "channels": {str(k): int(v) for k, v in raw_chs.items()},
            }
        except Exception:
            pass

    cases, total_cases = await _safe_get_cases(bot, guild, limit=40)

    return {
        "guild_id": str(guild.id),
        "defender": defender_state,
        "sabhoneypot": honeypot_state,
        "urlscan": urlscan_state,
        "banmessage": banmsg_state,
        "sabmutemessage": mutemsg_state,
        "invite_blocklist": invite_blocklist_state,
        "antiphishing": antiphishing_state,
        "filter": filter_state,
        "mutes": mutes_state,
        "mod": mod_state,
        "autodelete": autodelete_state,
        "cases": cases,
        "total_cases": total_cases,
        **serialize_guild_directory(guild),
    }


async def patch_guild_moderation_state(bot: Any, guild: Any, body: Any) -> List[str]:
    if not isinstance(body, dict):
        raise ValidationError("Request body must be a JSON object.")

    updated: List[str] = []

    if "defender" in body:
        df = _get_cog(bot, "Defender")
        if df is None or not hasattr(df, "config"):
            raise ValidationError("Defender cog is not loaded.")
        dpatch = body["defender"]
        if not isinstance(dpatch, dict):
            raise ValidationError("Field 'defender' must be an object.")
        gg = df.config.guild(guild)

        bool_keys = {
            "enabled", "count_messages", "invite_filter_enabled",
            "invite_filter_exclude_own_invites", "invite_filter_delete_message",
            "raider_detection_enabled", "join_monitor_enabled", "warden_enabled",
        }
        int_bounds = {
            "rank3_joined_days": (1, 365),
            "rank3_min_messages": (1, 10000),
            "invite_filter_rank": (2, 4),
            "raider_detection_rank": (2, 4),
            "raider_detection_messages": (3, 200),
            "raider_detection_minutes": (1, 60),
            "raider_detection_wipe": (0, 7),
            "join_monitor_n_users": (2, 500),
            "join_monitor_minutes": (1, 60),
            "join_monitor_v_level": (0, 4),
            "join_monitor_susp_hours": (0, 720),
        }

        for k, raw_v in dpatch.items():
            if k in bool_keys:
                await gg.set_raw(k, value=validate_bool(raw_v, field=f"defender.{k}"))
            elif k in int_bounds:
                lo, hi = int_bounds[k]
                await gg.set_raw(k, value=validate_int_range(raw_v, field=f"defender.{k}", lo=lo, hi=hi))
            elif k == "notify_channel":
                cid = validate_channel_id(guild, raw_v, field="defender.notify_channel", allow_none=True)
                await gg.set_raw(k, value=cid or 0)
            elif k in ("notify_role", "punish_role"):
                rid = validate_role_id(guild, raw_v, field=f"defender.{k}", allow_none=True)
                await gg.set_raw(k, value=rid or 0)
            elif k in ("trusted_roles", "helper_roles"):
                rids = validate_role_list(guild, raw_v, field=f"defender.{k}")
                await gg.set_raw(k, value=rids)
            elif k == "punish_message":
                s = str(raw_v or "").strip()
                if len(s) > 500:
                    raise ValidationError("defender.punish_message max length is 500 characters.")
                await gg.set_raw(k, value=s)
            elif k in ("invite_filter_action", "raider_detection_action"):
                act = str(raw_v or "none").lower()
                if act not in DEFENDER_ACTIONS:
                    raise ValidationError(f"Invalid Defender action '{act}'.")
                await gg.set_raw(k, value=act)
            else:
                raise ValidationError(f"Unknown or unsupported Defender field '{k}'.")
            updated.append(f"defender.{k}")

    if "sabhoneypot" in body:
        hp = _get_cog(bot, "SabHoneypot")
        if hp is None or not hasattr(hp, "config"):
            raise ValidationError("SabHoneypot cog is not loaded.")
        hpatch = body["sabhoneypot"]
        if not isinstance(hpatch, dict):
            raise ValidationError("Field 'sabhoneypot' must be an object.")
        gg = hp.config.guild(guild)
        for k, raw_v in hpatch.items():
            if k == "enabled":
                await gg.set_raw(k, value=validate_bool(raw_v, field="sabhoneypot.enabled"))
            elif k == "action":
                act = str(raw_v or "none").lower()
                if act not in HONEYPOT_ACTIONS:
                    raise ValidationError(f"Invalid SabHoneypot action '{act}'.")
                await gg.set_raw(k, value=None if act == "none" else act)
            elif k in ("honeypot_channel", "logs_channel"):
                cid = validate_channel_id(guild, raw_v, field=f"sabhoneypot.{k}", allow_none=True)
                await gg.set_raw(k, value=cid)
            elif k in ("ping_role", "mute_role"):
                rid = validate_role_id(guild, raw_v, field=f"sabhoneypot.{k}", allow_none=True)
                await gg.set_raw(k, value=rid)
            elif k in ("kick_delete_days", "ban_delete_days"):
                await gg.set_raw(k, value=validate_int_range(raw_v, field=f"sabhoneypot.{k}", lo=0, hi=7))
            else:
                raise ValidationError(f"Unknown SabHoneypot field '{k}'.")
            updated.append(f"sabhoneypot.{k}")

    if "urlscan" in body:
        us = _get_cog(bot, "URLScan")
        if us is None or not hasattr(us, "config"):
            raise ValidationError("URLScan cog is not loaded.")
        upatch = body["urlscan"]
        if not isinstance(upatch, dict):
            raise ValidationError("Field 'urlscan' must be an object.")
        gg = us.config.guild(guild)
        for k, raw_v in upatch.items():
            if k == "autoscan_enabled":
                await gg.set_raw(k, value=validate_bool(raw_v, field="urlscan.autoscan_enabled"))
            elif k == "log_channel":
                cid = validate_channel_id(guild, raw_v, field="urlscan.log_channel", allow_none=True)
                await gg.set_raw(k, value=cid)
            elif k == "punishment":
                pun = str(raw_v or "delete").lower()
                if pun not in URLSCAN_PUNISHMENTS:
                    raise ValidationError(f"Invalid URLScan punishment '{pun}'.")
                await gg.set_raw(k, value=pun)
            elif k == "punishment_duration":
                await gg.set_raw(k, value=validate_int_range(raw_v, field="urlscan.punishment_duration", lo=10, hi=86400))
            else:
                raise ValidationError(f"Unknown URLScan field '{k}'.")
            updated.append(f"urlscan.{k}")

    if "banmessage" in body:
        bm = _get_cog(bot, "BanMessage")
        if bm is None or not hasattr(bm, "config"):
            raise ValidationError("BanMessage cog is not loaded.")
        bpatch = body["banmessage"]
        if not isinstance(bpatch, dict):
            raise ValidationError("Field 'banmessage' must be an object.")
        gg = bm.config.guild(guild)
        if "channel" in bpatch:
            cid = validate_channel_id(guild, bpatch["channel"], field="banmessage.channel", allow_none=True)
            await gg.set_raw("channel", value=cid)
            updated.append("banmessage.channel")
        if "hackban" in bpatch:
            await gg.set_raw("hackban", value=validate_bool(bpatch["hackban"], field="banmessage.hackban"))
            updated.append("banmessage.hackban")

    if "sabmutemessage" in body:
        sm = _get_cog(bot, "SabMuteMessage")
        if sm is None or not hasattr(sm, "config"):
            raise ValidationError("SabMuteMessage cog is not loaded.")
        mpatch = body["sabmutemessage"]
        if not isinstance(mpatch, dict):
            raise ValidationError("Field 'sabmutemessage' must be an object.")
        gg = sm.config.guild(guild)
        if "channel" in mpatch:
            await gg.set_raw("channel", value=validate_channel_id(guild, mpatch["channel"], field="sabmutemessage.channel", allow_none=True))
            updated.append("sabmutemessage.channel")
        if "mute_role" in mpatch:
            await gg.set_raw("mute_role", value=validate_role_id(guild, mpatch["mute_role"], field="sabmutemessage.mute_role", allow_none=True))
            updated.append("sabmutemessage.mute_role")
        for bk in ("detect_timeout", "detect_role"):
            if bk in mpatch:
                await gg.set_raw(bk, value=validate_bool(mpatch[bk], field=f"sabmutemessage.{bk}"))
                updated.append(f"sabmutemessage.{bk}")

    if "invite_blocklist" in body:
        ibl = _get_cog(bot, "InviteBlocklist")
        if ibl is None or not hasattr(ibl, "config"):
            raise ValidationError("InviteBlocklist cog is not loaded.")
        ipatch = body["invite_blocklist"]
        if not isinstance(ipatch, dict):
            raise ValidationError("Field 'invite_blocklist' must be an object.")
        gg = ibl.config.guild(guild)
        if "all_invites" in ipatch:
            await gg.set_raw("all_invites", value=validate_bool(ipatch["all_invites"], field="invite_blocklist.all_invites"))
            updated.append("invite_blocklist.all_invites")
        for lf in ("blacklist", "whitelist", "immunity_list"):
            if lf in ipatch:
                raw_l = ipatch[lf]
                if not isinstance(raw_l, list) or len(raw_l) > 200:
                    raise ValidationError(f"invite_blocklist.{lf} must be a list of <= 200 IDs.")
                cleaned = []
                for item in raw_l:
                    try:
                        val = int(str(item).strip())
                        if val > 0 and val not in cleaned:
                            cleaned.append(val)
                    except ValueError as exc:
                        raise ValidationError(f"Invalid ID '{item}' in invite_blocklist.{lf}.") from exc
                await gg.set_raw(lf, value=cleaned)
                updated.append(f"invite_blocklist.{lf}")

    if "antiphishing" in body:
        ap = _get_cog(bot, "AntiPhishing")
        if ap is None or not hasattr(ap, "config"):
            raise ValidationError("AntiPhishing cog is not loaded.")
        apatch = body["antiphishing"]
        if not isinstance(apatch, dict):
            raise ValidationError("Field 'antiphishing' must be an object.")
        gg = ap.config.guild(guild)
        if "action" in apatch:
            act = str(apatch["action"] or "").strip().lower()
            if act not in {"ignore", "notify", "delete", "kick", "ban", "timeout"}:
                raise ValidationError(f"Invalid antiphishing action '{act}'.")
            await gg.set_raw("action", value=act)
            updated.append("antiphishing.action")
        if "log_channel" in apatch:
            cid = validate_channel_id(guild, apatch["log_channel"], field="antiphishing.log_channel", allow_none=True)
            await gg.set_raw("log_channel", value=cid)
            updated.append("antiphishing.log_channel")

    if "filter" in body:
        flt = _get_cog(bot, "Filter")
        if flt is None or not hasattr(flt, "config"):
            raise ValidationError("Filter cog is not loaded.")
        fpatch = body["filter"]
        if not isinstance(fpatch, dict):
            raise ValidationError("Field 'filter' must be an object.")
        gg = flt.config.guild(guild)
        if "words" in fpatch:
            raw_w = fpatch["words"]
            if not isinstance(raw_w, list) or len(raw_w) > 500:
                raise ValidationError("filter.words must be a list of <= 500 words.")
            words: List[str] = []
            for w in raw_w:
                s = str(w).strip().lower()
                if s and len(s) <= 80 and s not in words:
                    words.append(s)
            await gg.set_raw("filter", value=words)
            # Clear Red Filter pattern_cache for this guild
            pc = getattr(flt, "pattern_cache", None)
            if isinstance(pc, dict):
                gid = int(guild.id)
                for keyset in list(pc.keys()):
                    if isinstance(keyset, tuple) and len(keyset) >= 1 and keyset[0] == gid:
                        pc.pop(keyset, None)
            updated.append("filter.words")
        if "filterban_count" in fpatch:
            await gg.set_raw("filterban_count", value=validate_int_range(fpatch["filterban_count"], field="filter.filterban_count", lo=0, hi=50))
            updated.append("filter.filterban_count")
        if "filterban_time" in fpatch:
            await gg.set_raw("filterban_time", value=validate_int_range(fpatch["filterban_time"], field="filter.filterban_time", lo=0, hi=86400))
            updated.append("filter.filterban_time")
        if "filter_names" in fpatch:
            await gg.set_raw("filter_names", value=validate_bool(fpatch["filter_names"], field="filter.filter_names"))
            updated.append("filter.filter_names")
        if "filter_default_name" in fpatch:
            nm = str(fpatch["filter_default_name"] or "John Doe").strip()[:32]
            if not nm:
                raise ValidationError("filter.filter_default_name cannot be empty.")
            await gg.set_raw("filter_default_name", value=nm)
            updated.append("filter.filter_default_name")

    if "mutes" in body:
        mutes = _get_cog(bot, "Mutes")
        if mutes is None or not hasattr(mutes, "config"):
            raise ValidationError("Mutes cog is not loaded.")
        mp = body["mutes"]
        if not isinstance(mp, dict):
            raise ValidationError("Field 'mutes' must be an object.")
        gg = mutes.config.guild(guild)
        if "mute_role" in mp:
            await gg.set_raw("mute_role", value=validate_role_id(guild, mp["mute_role"], field="mutes.mute_role", allow_none=True))
            updated.append("mutes.mute_role")
        if "notification_channel" in mp:
            await gg.set_raw("notification_channel", value=validate_channel_id(guild, mp["notification_channel"], field="mutes.notification_channel", allow_none=True))
            updated.append("mutes.notification_channel")
        if "default_time" in mp:
            await gg.set_raw("default_time", value=validate_int_range(mp["default_time"], field="mutes.default_time", lo=0, hi=2419200))
            updated.append("mutes.default_time")
        for bk in ("dm", "show_mod"):
            if bk in mp:
                await gg.set_raw(bk, value=validate_bool(mp[bk], field=f"mutes.{bk}"))
                updated.append(f"mutes.{bk}")

    if "mod" in body:
        mod_cog = _get_cog(bot, "Mod")
        if mod_cog is None or not hasattr(mod_cog, "config"):
            raise ValidationError("Mod cog is not loaded.")
        mp = body["mod"]
        if not isinstance(mp, dict):
            raise ValidationError("Field 'mod' must be an object.")
        gg = mod_cog.config.guild(guild)
        for bk in ("respect_hierarchy", "dm_on_kickban", "require_reason", "track_nicknames"):
            if bk in mp:
                await gg.set_raw(bk, value=validate_bool(mp[bk], field=f"mod.{bk}"))
                updated.append(f"mod.{bk}")
        if "delete_repeats" in mp:
            await gg.set_raw("delete_repeats", value=validate_int_range(mp["delete_repeats"], field="mod.delete_repeats", lo=-1, hi=20))
            updated.append("mod.delete_repeats")
        if "delete_delay" in mp:
            await gg.set_raw("delete_delay", value=validate_int_range(mp["delete_delay"], field="mod.delete_delay", lo=-1, hi=600))
            updated.append("mod.delete_delay")
        if "default_tempban_duration" in mp:
            await gg.set_raw("default_tempban_duration", value=validate_int_range(mp["default_tempban_duration"], field="mod.default_tempban_duration", lo=60, hi=31536000))
            updated.append("mod.default_tempban_duration")

    if "autodelete" in body:
        ad = _get_cog(bot, "AutoDelete")
        if ad is None or not hasattr(ad, "config"):
            raise ValidationError("AutoDelete cog is not loaded.")
        ap = body["autodelete"]
        if not isinstance(ap, dict):
            raise ValidationError("Field 'autodelete' must be an object.")
        gg = ad.config.guild(guild)
        if "log_channel" in ap:
            await gg.set_raw("log_channel", value=validate_channel_id(guild, ap["log_channel"], field="autodelete.log_channel", allow_none=True))
            updated.append("autodelete.log_channel")
        if "ignore" in ap:
            raw_ig = ap["ignore"]
            if not isinstance(raw_ig, list) or len(raw_ig) > 200:
                raise ValidationError("autodelete.ignore must be a list of <= 200 IDs.")
            cleaned = []
            for item in raw_ig:
                try:
                    val = int(str(item).strip())
                    if val > 0 and val not in cleaned:
                        cleaned.append(val)
                except ValueError as exc:
                    raise ValidationError(f"Invalid ID '{item}' in autodelete.ignore.") from exc
            await gg.set_raw("ignore", value=cleaned)
            updated.append("autodelete.ignore")

    return updated


async def get_guild_community_state(bot: Any, guild: Any) -> Dict[str, Any]:
    gid = int(guild.id)

    lf = _get_cog(bot, "LinkFixer")
    linkfixer_state: Dict[str, Any] = {"loaded": lf is not None}
    if lf is not None and hasattr(lf, "config"):
        try:
            d = await lf.config.guild(guild).all()
            linkfixer_state = {
                "loaded": True,
                "enabled": bool(d.get("enabled", False)),
                "enabled_channels": [str(int(c)) for c in (d.get("enabled_channels") or []) if c],
                "disabled_channels": [str(int(c)) for c in (d.get("disabled_channels") or []) if c],
                "disabled_links": [str(x) for x in (d.get("disabled_links") or [])],
            }
        except Exception:
            pass

    sn = _get_cog(bot, "SabbySnipe")
    snipe_state: Dict[str, Any] = {"loaded": sn is not None}
    if sn is not None and hasattr(sn, "config"):
        try:
            d = await sn.config.guild(guild).all()
            snipe_state = {
                "loaded": True,
                "enabled": bool(d.get("enabled", True)),
                "ignored_channels": [str(int(c)) for c in (d.get("ignored_channels") or []) if c],
                "ignored_roles": [str(int(r)) for r in (d.get("ignored_roles") or []) if r],
            }
        except Exception:
            pass

    sd = _get_cog(bot, "SabDownloader")
    dl_state: Dict[str, Any] = {"loaded": sd is not None}
    if sd is not None and hasattr(sd, "config"):
        try:
            d = await sd.config.guild(guild).all()
            dl_state = {
                "loaded": True,
                "enabled": bool(d.get("enabled", True)),
                "max_duration": int(d.get("max_duration", 600)),
                "cooldown": int(d.get("cooldown", 30)),
                "delete_command": bool(d.get("delete_command", True)),
                "anondrop_enabled": bool(d.get("anondrop_enabled", True)),
                "allowed_channels": [str(int(c)) for c in (d.get("allowed_channels") or []) if c],
            }
        except Exception:
            pass

    sb = _get_cog(bot, "Starboard")
    starboards: List[Dict[str, Any]] = []
    if sb is not None:
        sb_map = (getattr(sb, "starboards", {}) or {}).get(gid, {})
        for name, entry in sorted(sb_map.items(), key=lambda kv: kv[0].lower()):
            starboards.append({
                "name": str(getattr(entry, "name", name)),
                "enabled": bool(getattr(entry, "enabled", True)),
                "channel": _str_id(getattr(entry, "channel", 0)),
                "emoji": str(getattr(entry, "emoji", "⭐")),
                "threshold": int(getattr(entry, "threshold", 1)),
                "selfstar": bool(getattr(entry, "selfstar", False)),
                "autostar": bool(getattr(entry, "autostar", False)),
                "starred_messages": int(getattr(entry, "starred_messages", 0)),
                "stars_added": int(getattr(entry, "stars_added", 0)),
            })

    rt_cog = _get_cog(bot, "RoleTools")
    auto_roles: List[str] = []
    if rt_cog is not None and hasattr(rt_cog, "config"):
        try:
            rt_data = await rt_cog.config.guild(guild).all()
            auto_roles = [str(int(r)) for r in (rt_data.get("auto_roles") or []) if r]
        except Exception:
            pass

    adm_cog = _get_cog(bot, "Admin")
    selfroles: List[str] = []
    if adm_cog is not None and hasattr(adm_cog, "config"):
        try:
            adm_data = await adm_cog.config.guild(guild).all()
            selfroles = [str(int(r)) for r in (adm_data.get("selfroles") or []) if r]
        except Exception:
            pass

    tags_cog = _get_cog(bot, "Tags")
    tags_list: List[Dict[str, Any]] = []
    if tags_cog is not None:
        raw_cache = (getattr(tags_cog, "guild_tag_cache", None) or {}).get(gid, {})
        seen_names: Set[str] = set()
        for t in raw_cache.values():
            tname = str(getattr(t, "name", ""))
            if not tname or tname in seen_names:
                continue
            seen_names.add(tname)
            tags_list.append({
                "name": tname,
                "aliases": [str(a) for a in (getattr(t, "aliases", None) or [])],
                "uses": int(getattr(t, "uses", 0) or 0),
                "author_id": _str_id(getattr(t, "author_id", None)),
                "tagscript": str(getattr(t, "tagscript", "")),
            })
        tags_list.sort(key=lambda item: item["name"].lower())

    retrig_cog = _get_cog(bot, "ReTrigger")
    triggers_list: List[Dict[str, Any]] = []
    if retrig_cog is not None:
        trig_map = (getattr(retrig_cog, "triggers", None) or {}).get(gid, {})
        for tname, trig in sorted(trig_map.items(), key=lambda kv: kv[0].lower()):
            resp_types = [str(getattr(rt, "name", rt)) for rt in (getattr(trig, "response_type", None) or [])]
            triggers_list.append({
                "name": str(getattr(trig, "name", tname)),
                "enabled": bool(getattr(trig, "enabled", True)),
                "regex": str(getattr(trig, "_raw_regex", "")),
                "response_types": resp_types,
                "count": int(getattr(trig, "count", 0) or 0),
                "check_edits": bool(getattr(trig, "check_edits", False)),
                "ignore_commands": bool(getattr(trig, "ignore_commands", False)),
            })

    rep = _get_cog(bot, "Reports")
    reports_state: Dict[str, Any] = {"loaded": rep is not None}
    if rep is not None and hasattr(rep, "config"):
        try:
            rd = await rep.config.guild(guild).all()
            reports_state = {
                "loaded": True,
                "active": bool(rd.get("active", False)),
                "output_channel": _str_id(rd.get("output_channel")),
                "next_ticket": int(rd.get("next_ticket", 1) or 1),
            }
        except Exception:
            pass

    ar = _get_cog(bot, "AutoRoom")
    autoroom_state: Dict[str, Any] = {"loaded": ar is not None}
    if ar is not None and hasattr(ar, "config"):
        try:
            ard = await ar.config.guild(guild).all()
            autoroom_state = {
                "loaded": True,
                "admin_access": bool(ard.get("admin_access", True)),
                "mod_access": bool(ard.get("mod_access", False)),
            }
        except Exception:
            pass

    mp = _get_cog(bot, "MessagePinner")
    pinner_state: Dict[str, Any] = {"loaded": mp is not None}
    if mp is not None and hasattr(mp, "settings"):
        try:
            mpd = await mp.settings.guild(guild).all()
            pinner_state = {
                "loaded": True,
                "cycle_pins": bool(mpd.get("cycle_pins", False)),
            }
        except Exception:
            pass

    return {
        "guild_id": str(guild.id),
        "linkfixer": linkfixer_state,
        "sabbysnipe": snipe_state,
        "sabdownloader": dl_state,
        "starboards": {"loaded": sb is not None, "items": starboards},
        "roles_config": {
            "roletools_loaded": rt_cog is not None,
            "admin_loaded": adm_cog is not None,
            "auto_roles": auto_roles,
            "selfroles": selfroles,
        },
        "tags": {"loaded": tags_cog is not None, "items": tags_list},
        "retrigger": {"loaded": retrig_cog is not None, "items": triggers_list},
        "reports": reports_state,
        "autoroom": autoroom_state,
        "message_pinner": pinner_state,
        **serialize_guild_directory(guild),
    }


async def patch_guild_community_state(bot: Any, guild: Any, body: Any, *, actor_id: int) -> List[str]:
    if not isinstance(body, dict):
        raise ValidationError("Request body must be a JSON object.")

    gid = int(guild.id)
    updated: List[str] = []

    if "linkfixer" in body:
        lf = _get_cog(bot, "LinkFixer")
        if lf is None or not hasattr(lf, "config"):
            raise ValidationError("LinkFixer cog is not loaded.")
        lpatch = body["linkfixer"]
        if not isinstance(lpatch, dict):
            raise ValidationError("Field 'linkfixer' must be an object.")
        gg = lf.config.guild(guild)
        if "enabled" in lpatch:
            flag = validate_bool(lpatch["enabled"], field="linkfixer.enabled")
            await gg.set_raw("enabled", value=flag)
            if hasattr(lf, "enabled_guilds") and isinstance(lf.enabled_guilds, list):
                if flag and gid not in lf.enabled_guilds:
                    lf.enabled_guilds.append(gid)
                elif not flag and gid in lf.enabled_guilds:
                    lf.enabled_guilds.remove(gid)
            updated.append("linkfixer.enabled")
        if "enabled_channels" in lpatch:
            cids = validate_channel_list(guild, lpatch["enabled_channels"], field="linkfixer.enabled_channels")
            await gg.set_raw("enabled_channels", value=cids)
            if hasattr(lf, "enabled_channels"):
                lf.enabled_channels[gid] = set(cids)
            updated.append("linkfixer.enabled_channels")
        if "disabled_channels" in lpatch:
            cids = validate_channel_list(guild, lpatch["disabled_channels"], field="linkfixer.disabled_channels")
            await gg.set_raw("disabled_channels", value=cids)
            if hasattr(lf, "disabled_channels"):
                lf.disabled_channels[gid] = set(cids)
            updated.append("linkfixer.disabled_channels")
        if "disabled_links" in lpatch:
            raw_links = lpatch["disabled_links"]
            if not isinstance(raw_links, list) or len(raw_links) > 40:
                raise ValidationError("linkfixer.disabled_links must be a list of <= 40 domains.")
            links = [str(x).strip().lower()[:64] for x in raw_links if str(x).strip()]
            await gg.set_raw("disabled_links", value=links)
            if hasattr(lf, "disabled_links") and isinstance(lf.disabled_links, dict):
                lf.disabled_links[gid] = links
            updated.append("linkfixer.disabled_links")

    if "sabbysnipe" in body:
        sn = _get_cog(bot, "SabbySnipe")
        if sn is None or not hasattr(sn, "config"):
            raise ValidationError("SabbySnipe cog is not loaded.")
        spatch = body["sabbysnipe"]
        if not isinstance(spatch, dict):
            raise ValidationError("Field 'sabbysnipe' must be an object.")
        gg = sn.config.guild(guild)
        cur = await gg.all()
        if "enabled" in spatch:
            flag = validate_bool(spatch["enabled"], field="sabbysnipe.enabled")
            await gg.set_raw("enabled", value=flag)
            if hasattr(sn, "_disabled_guilds") and isinstance(sn._disabled_guilds, set):
                if flag:
                    sn._disabled_guilds.discard(gid)
                else:
                    sn._disabled_guilds.add(gid)
            updated.append("sabbysnipe.enabled")
        if "ignored_channels" in spatch:
            old_cids = {int(c) for c in (cur.get("ignored_channels") or []) if c}
            new_cids = validate_channel_list(guild, spatch["ignored_channels"], field="sabbysnipe.ignored_channels")
            await gg.set_raw("ignored_channels", value=new_cids)
            if hasattr(sn, "_ignored_channels") and isinstance(sn._ignored_channels, set):
                sn._ignored_channels.difference_update(old_cids)
                sn._ignored_channels.update(new_cids)
            updated.append("sabbysnipe.ignored_channels")
        if "ignored_roles" in spatch:
            old_rids = {int(r) for r in (cur.get("ignored_roles") or []) if r}
            new_rids = validate_role_list(guild, spatch["ignored_roles"], field="sabbysnipe.ignored_roles")
            await gg.set_raw("ignored_roles", value=new_rids)
            if hasattr(sn, "_ignored_roles") and isinstance(sn._ignored_roles, set):
                sn._ignored_roles.difference_update(old_rids)
                sn._ignored_roles.update(new_rids)
            updated.append("sabbysnipe.ignored_roles")

    if "sabdownloader" in body:
        sd = _get_cog(bot, "SabDownloader")
        if sd is None or not hasattr(sd, "config"):
            raise ValidationError("SabDownloader cog is not loaded.")
        dpatch = body["sabdownloader"]
        if not isinstance(dpatch, dict):
            raise ValidationError("Field 'sabdownloader' must be an object.")
        gg = sd.config.guild(guild)
        for bk in ("enabled", "delete_command", "anondrop_enabled"):
            if bk in dpatch:
                await gg.set_raw(bk, value=validate_bool(dpatch[bk], field=f"sabdownloader.{bk}"))
                updated.append(f"sabdownloader.{bk}")
        if "max_duration" in dpatch:
            await gg.set_raw("max_duration", value=validate_int_range(dpatch["max_duration"], field="sabdownloader.max_duration", lo=10, hi=7200))
            updated.append("sabdownloader.max_duration")
        if "cooldown" in dpatch:
            await gg.set_raw("cooldown", value=validate_int_range(dpatch["cooldown"], field="sabdownloader.cooldown", lo=0, hi=600))
            updated.append("sabdownloader.cooldown")
        if "allowed_channels" in dpatch:
            await gg.set_raw("allowed_channels", value=validate_channel_list(guild, dpatch["allowed_channels"], field="sabdownloader.allowed_channels"))
            updated.append("sabdownloader.allowed_channels")

    if "starboard_updates" in body:
        sb = _get_cog(bot, "Starboard")
        if sb is None or not hasattr(sb, "config"):
            raise ValidationError("Starboard cog is not loaded.")
        updates = body["starboard_updates"]
        if not isinstance(updates, list):
            raise ValidationError("Field 'starboard_updates' must be a list.")
        sb_map = (getattr(sb, "starboards", {}) or {}).get(gid, {})
        async with sb.config.guild(guild).starboards() as sb_conf:
            for item in updates:
                if not isinstance(item, dict) or not item.get("name"):
                    raise ValidationError("Each starboard update requires 'name'.")
                name = str(item["name"])
                entry = sb_map.get(name)
                if entry is None:
                    raise ValidationError(f"Starboard '{name}' does not exist in this server.")
                if "enabled" in item:
                    entry.enabled = validate_bool(item["enabled"], field=f"starboard.{name}.enabled")
                if "channel" in item:
                    cid = validate_channel_id(guild, item["channel"], field=f"starboard.{name}.channel", allow_none=False)
                    if cid is not None:
                        entry.channel = cid
                if "threshold" in item:
                    entry.threshold = validate_int_range(item["threshold"], field=f"starboard.{name}.threshold", lo=1, hi=100)
                if "selfstar" in item:
                    entry.selfstar = validate_bool(item["selfstar"], field=f"starboard.{name}.selfstar")
                if "autostar" in item:
                    entry.autostar = validate_bool(item["autostar"], field=f"starboard.{name}.autostar")
                sb_conf[name] = await entry.to_json()
                updated.append(f"starboard.{name}")

    if "roles_config" in body:
        rc = body["roles_config"]
        if not isinstance(rc, dict):
            raise ValidationError("Field 'roles_config' must be an object.")
        if "auto_roles" in rc:
            rt_cog = _get_cog(bot, "RoleTools")
            if rt_cog is None or not hasattr(rt_cog, "config"):
                raise ValidationError("RoleTools cog is not loaded.")
            new_auto = validate_role_list(guild, rc["auto_roles"], field="roles_config.auto_roles")
            old_auto = list(await rt_cog.config.guild(guild).auto_roles())
            await rt_cog.config.guild(guild).auto_roles.set(new_auto)
            if not hasattr(rt_cog, "settings") or not isinstance(rt_cog.settings, dict):
                rt_cog.settings = {}
            if gid not in rt_cog.settings:
                rt_cog.settings[gid] = await rt_cog.config.guild(guild).all()
            rt_cog.settings[gid]["auto_roles"] = list(new_auto)
            for rid in set(old_auto) | set(new_auto):
                r_obj = guild.get_role(rid) if hasattr(guild, "get_role") else None
                if r_obj is not None:
                    await rt_cog.config.role(r_obj).auto.set(rid in new_auto)
            updated.append("roles_config.auto_roles")

        if "selfroles" in rc:
            adm_cog = _get_cog(bot, "Admin")
            if adm_cog is None or not hasattr(adm_cog, "config"):
                raise ValidationError("Admin cog is not loaded.")
            new_self = validate_role_list(guild, rc["selfroles"], field="roles_config.selfroles")
            await adm_cog.config.guild(guild).selfroles.set(new_self)
            updated.append("roles_config.selfroles")

    if "tag_create" in body and body["tag_create"] is not None:
        tags_cog = _get_cog(bot, "Tags")
        if tags_cog is None:
            raise ValidationError("Tags cog is not loaded.")
        tc = body["tag_create"]
        if not isinstance(tc, dict):
            raise ValidationError("Field 'tag_create' must be an object.")
        tname = str(tc.get("name") or "").strip().lower()
        tscript = str(tc.get("tagscript") or "").strip()
        if not tname or len(tname) > 32 or any(ch.isspace() for ch in tname):
            raise ValidationError("Tag name must be 1-32 non-whitespace characters.")
        if not tscript or len(tscript) > 2000:
            raise ValidationError("Tag content must be 1-2000 characters.")
        existing_cache = (getattr(tags_cog, "guild_tag_cache", None) or {}).setdefault(gid, {})
        if tname in existing_cache:
            raise ValidationError(f"Tag '{tname}' already exists.")
        TagCls = getattr(tags_cog, "tag_class", None)
        if TagCls is None:
            # Resolve Tag class from Tags cog module
            try:
                from tags.objects import Tag as _ImportedTag  # type: ignore
                TagCls = _ImportedTag
            except Exception:
                try:
                    import importlib
                    mod_name = type(tags_cog).__module__.rsplit(".", 1)[0] + ".objects"
                    TagCls = getattr(importlib.import_module(mod_name), "Tag")
                except Exception as exc:
                    raise ValidationError(f"Could not resolve Tag class: {exc}") from exc
        tag_obj = TagCls(tags_cog, tname, tscript, guild_id=gid, author_id=actor_id)
        await tag_obj.initialize()
        updated.append(f"tags.create:{tname}")

    if "tag_delete" in body and body["tag_delete"]:
        tags_cog = _get_cog(bot, "Tags")
        if tags_cog is None:
            raise ValidationError("Tags cog is not loaded.")
        tname = str(body["tag_delete"]).strip().lower()
        gcache = (getattr(tags_cog, "guild_tag_cache", None) or {}).get(gid, {})
        tag_obj = gcache.get(tname)
        if tag_obj is None:
            raise ValidationError(f"Tag '{tname}' does not exist.")
        await tag_obj.delete()
        updated.append(f"tags.delete:{tname}")

    if "trigger_toggles" in body:
        retrig = _get_cog(bot, "ReTrigger")
        if retrig is None or not hasattr(retrig, "config"):
            raise ValidationError("ReTrigger cog is not loaded.")
        tmap = body["trigger_toggles"]
        if not isinstance(tmap, dict):
            raise ValidationError("Field 'trigger_toggles' must be an object.")
        guild_trigs = (getattr(retrig, "triggers", None) or {}).get(gid, {})
        async with retrig.config.guild(guild).trigger_list() as trig_list:
            for tname, raw_flag in tmap.items():
                flag = validate_bool(raw_flag, field=f"retrigger.{tname}")
                trig = guild_trigs.get(str(tname))
                if trig is None:
                    raise ValidationError(f"ReTrigger '{tname}' does not exist in this server.")
                if hasattr(trig, "enable") and hasattr(trig, "disable"):
                    trig.enable() if flag else trig.disable()
                else:
                    trig.enabled = flag
                trig_list[trig.name] = await trig.to_json()
                updated.append(f"retrigger.{tname}")

    if "reports" in body:
        rep = _get_cog(bot, "Reports")
        if rep is None or not hasattr(rep, "config"):
            raise ValidationError("Reports cog is not loaded.")
        rpatch = body["reports"]
        if not isinstance(rpatch, dict):
            raise ValidationError("Field 'reports' must be an object.")
        gg = rep.config.guild(guild)
        if "active" in rpatch:
            await gg.set_raw("active", value=validate_bool(rpatch["active"], field="reports.active"))
            updated.append("reports.active")
        if "output_channel" in rpatch:
            cid = validate_channel_id(guild, rpatch["output_channel"], field="reports.output_channel", allow_none=True)
            await gg.set_raw("output_channel", value=cid)
            updated.append("reports.output_channel")

    if "autoroom" in body:
        ar = _get_cog(bot, "AutoRoom")
        if ar is None or not hasattr(ar, "config"):
            raise ValidationError("AutoRoom cog is not loaded.")
        apatch = body["autoroom"]
        if not isinstance(apatch, dict):
            raise ValidationError("Field 'autoroom' must be an object.")
        gg = ar.config.guild(guild)
        for bk in ("admin_access", "mod_access"):
            if bk in apatch:
                await gg.set_raw(bk, value=validate_bool(apatch[bk], field=f"autoroom.{bk}"))
                updated.append(f"autoroom.{bk}")

    if "message_pinner" in body:
        mp = _get_cog(bot, "MessagePinner")
        if mp is None or not hasattr(mp, "settings"):
            raise ValidationError("MessagePinner cog is not loaded.")
        mpatch = body["message_pinner"]
        if not isinstance(mpatch, dict):
            raise ValidationError("Field 'message_pinner' must be an object.")
        if "cycle_pins" in mpatch:
            await mp.settings.guild(guild).set_raw("cycle_pins", value=validate_bool(mpatch["cycle_pins"], field="message_pinner.cycle_pins"))
            updated.append("message_pinner.cycle_pins")

    return updated


def _validate_hex_color(raw: Any) -> Optional[int]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        if 0 <= raw <= 0xFFFFFF:
            return raw
        raise ValidationError("Embed color must be between #000000 and #ffffff.")
    s = str(raw).strip().lstrip("#")
    if len(s) != 6:
        raise ValidationError("Embed color must be a 6-digit hex value like #66b8ff.")
    try:
        return int(s, 16)
    except ValueError as exc:
        raise ValidationError("Embed color must be valid hexadecimal.") from exc


async def send_guild_embed_message(bot: Any, guild: Any, member_id: int, body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise ValidationError("Request body must be a JSON object.")

    cid = validate_channel_id(guild, body.get("channel_id"), field="channel_id", allow_none=False)
    channel = guild.get_channel(cid) if hasattr(guild, "get_channel") else None
    if channel is None:
        raise ValidationError("Target channel was not found in this server.")

    # Verify the acting user has actual channel send/embed permissions too
    member = guild.get_member(member_id) if hasattr(guild, "get_member") else None
    if member is None:
        raise ChannelPermissionError("You must be a member of this server to send channel messages.")

    perms_fn = getattr(channel, "permissions_for", None)
    if callable(perms_fn):
        m_perms = perms_fn(member)
        if not (getattr(m_perms, "view_channel", True) and getattr(m_perms, "send_messages", False)):
            raise ChannelPermissionError("You do not have permission to view or send messages in that channel.")

    content_raw = body.get("content")
    content = str(content_raw).strip() if content_raw is not None else ""
    if len(content) > 2000:
        raise ValidationError("Message content cannot exceed 2000 characters.")

    embed_obj: Optional[discord.Embed] = None
    eb = body.get("embed")
    if eb is not None:
        if not isinstance(eb, dict):
            raise ValidationError("Field 'embed' must be an object.")
        title = str(eb.get("title") or "").strip()
        desc = str(eb.get("description") or "").strip()
        url = validate_https_url(eb.get("url"), field="embed.url")
        color_int = _validate_hex_color(eb.get("color"))
        author_name = str(eb.get("author_name") or "").strip()
        author_url = validate_https_url(eb.get("author_url"), field="embed.author_url")
        author_icon = validate_https_url(eb.get("author_icon"), field="embed.author_icon")
        footer_text = str(eb.get("footer_text") or "").strip()
        footer_icon = validate_https_url(eb.get("footer_icon"), field="embed.footer_icon")
        thumb_url = validate_https_url(eb.get("thumbnail_url"), field="embed.thumbnail_url")
        image_url = validate_https_url(eb.get("image_url"), field="embed.image_url")
        fields_raw = eb.get("fields") or []

        if len(title) > 256:
            raise ValidationError("Embed title max length is 256 characters.")
        if len(desc) > 4096:
            raise ValidationError("Embed description max length is 4096 characters.")
        if len(author_name) > 256:
            raise ValidationError("Embed author name max length is 256 characters.")
        if len(footer_text) > 2048:
            raise ValidationError("Embed footer text max length is 2048 characters.")
        if not isinstance(fields_raw, list) or len(fields_raw) > 25:
            raise ValidationError("Embed fields must be a list of at most 25 items.")

        has_any_embed_content = any([title, desc, author_name, footer_text, thumb_url, image_url, len(fields_raw) > 0])
        if has_any_embed_content:
            if callable(perms_fn) and not getattr(perms_fn(member), "embed_links", True):
                raise ChannelPermissionError("You do not have Embed Links permission in that channel.")
            embed_obj = discord.Embed(
                title=title or None,
                description=desc or None,
                url=url,
                color=color_int if color_int is not None else 0x66B8FF,
                timestamp=discord.utils.utcnow() if eb.get("timestamp") else None,
            )
            if author_name:
                embed_obj.set_author(name=author_name, url=author_url, icon_url=author_icon)
            if footer_text:
                embed_obj.set_footer(text=footer_text, icon_url=footer_icon)
            if thumb_url:
                embed_obj.set_thumbnail(url=thumb_url)
            if image_url:
                embed_obj.set_image(url=image_url)
            for idx, f in enumerate(fields_raw):
                if not isinstance(f, dict):
                    raise ValidationError(f"Embed field #{idx + 1} must be an object.")
                fn = str(f.get("name") or "").strip()
                fv = str(f.get("value") or "").strip()
                if not fn or not fv:
                    raise ValidationError(f"Embed field #{idx + 1} requires both name and value.")
                if len(fn) > 256 or len(fv) > 1024:
                    raise ValidationError(f"Embed field #{idx + 1} exceeds Discord length limits.")
                embed_obj.add_field(name=fn, value=fv, inline=bool(f.get("inline", False)))

    if not content and embed_obj is None:
        raise ValidationError("Provide message content or at least one embed field/section.")

    me = getattr(guild, "me", None)
    if callable(perms_fn) and me is not None:
        b_perms = perms_fn(me)
        if not getattr(b_perms, "send_messages", True):
            raise ValidationError("Sabby does not have Send Messages permission in that channel.")
        if embed_obj is not None and not getattr(b_perms, "embed_links", True):
            raise ValidationError("Sabby does not have Embed Links permission in that channel.")

    send_kwargs: Dict[str, Any] = {
        "allowed_mentions": discord.AllowedMentions(everyone=False, users=False, roles=False),
    }
    if content:
        send_kwargs["content"] = content
    if embed_obj is not None:
        send_kwargs["embed"] = embed_obj

    sent = await channel.send(**send_kwargs)
    return {
        "ok": True,
        "channel_id": str(channel.id),
        "message_id": str(getattr(sent, "id", "")),
        "jump_url": str(getattr(sent, "jump_url", "")),
    }
