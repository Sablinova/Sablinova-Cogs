"""
Strict allowlist and validator for per-guild SabbyCore settings editable from the web dashboard.
Sensitive keys (model, backup_models, system_prompt, temperature, top_p, max_tokens,
all *_api_key fields, etc.) are intentionally excluded and rejected on write.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


class ValidationError(ValueError):
    """Raised when a settings payload contains disallowed keys or invalid values."""


@dataclass(frozen=True)
class FieldSpec:
    kind: str  # "bool" | "choice" | "int" | "role_list" | "user_list" | "text_channel"
    label: str
    section: str  # "triggers" | "tools" | "access" | "voice" | "logging"
    description: str
    choices: Tuple[str, ...] = ()
    min_val: Optional[int] = None
    max_val: Optional[int] = None
    nullable: bool = True
    owner_only: bool = False


EDITABLE_GUILD_KEYS: Dict[str, FieldSpec] = {
    "trigger_mode": FieldSpec(
        kind="choice",
        label="Reply trigger mode",
        section="triggers",
        description="Whether Sabby replies only when mentioned/replied to, or listens in active chat.",
        choices=("mention_reply", "active_chat"),
    ),
    "name_trigger_enabled": FieldSpec(
        kind="bool",
        label="Wake on name",
        section="triggers",
        description="Respond when someone calls the bot by name without pinging.",
    ),
    "name_trigger_access": FieldSpec(
        kind="choice",
        label="Who can wake by name",
        section="triggers",
        description="Limit name triggers to everyone, whitelisted members/roles, or bot owners.",
        choices=("everyone", "whitelist", "owner"),
    ),
    "conversation_linger_enabled": FieldSpec(
        kind="bool",
        label="Conversation linger",
        section="triggers",
        description="Keep following a conversation briefly without needing another ping.",
    ),
    "conversation_linger_timeout": FieldSpec(
        kind="int",
        label="Linger window (seconds)",
        section="triggers",
        description="How long Sabby stays attentive after replying in a channel.",
        min_val=10,
        max_val=600,
    ),
    "allow_command_execution": FieldSpec(
        kind="bool",
        label="Run bot commands from chat",
        section="tools",
        description="Allow SabbyCore to run Red commands like /dl on a user's behalf.",
    ),
    "websearch_enabled": FieldSpec(
        kind="bool",
        label="Live web search",
        section="tools",
        description="Allow Sabby to search the web for current information.",
    ),
    "webbrowser_enabled": FieldSpec(
        kind="bool",
        label="Webpage reader",
        section="tools",
        description="Allow Sabby to fetch and summarize linked pages and YouTube transcripts.",
    ),
    "imagesearch_enabled": FieldSpec(
        kind="bool",
        label="Image search",
        section="tools",
        description="Allow Sabby to search for photos and wallpapers.",
    ),
    "streaming": FieldSpec(
        kind="bool",
        label="Stream replies live",
        section="tools",
        description="Edit messages as tokens arrive when supported by the active provider.",
    ),
    "restricted_mode": FieldSpec(
        kind="bool",
        label="Restrict to whitelist",
        section="access",
        description="Only allow whitelisted roles and users to talk to Sabby in this server.",
        owner_only=True,
    ),
    "whitelist_roles": FieldSpec(
        kind="role_list",
        label="Allowed roles",
        section="access",
        description="Roles permitted when restricted mode or whitelist name-triggers are active.",
        owner_only=True,
    ),
    "whitelist_users": FieldSpec(
        kind="user_list",
        label="Allowed user IDs",
        section="access",
        description="Individual user IDs permitted under whitelist access.",
        owner_only=True,
    ),
    "voice_enabled": FieldSpec(
        kind="bool",
        label="Voice channel features",
        section="voice",
        description="Allow Sabby to join voice channels and speak in this server.",
    ),
    "debug_channel_id": FieldSpec(
        kind="text_channel",
        label="SabbyCore debug channel",
        section="logging",
        description="Optional text channel for SabbyCore diagnostic output.",
    ),
}


def serialize_schema(*, include_owner: bool = False) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for key, spec in EDITABLE_GUILD_KEYS.items():
        if spec.owner_only and not include_owner:
            continue
        out.append({
            "key": key,
            "kind": spec.kind,
            "label": spec.label,
            "section": spec.section,
            "description": spec.description,
            "choices": list(spec.choices),
            "min": spec.min_val,
            "max": spec.max_val,
            "nullable": spec.nullable,
            "owner_only": spec.owner_only,
        })
    return out


def validate_guild_settings_patch(payload: Any, guild: Any, *, is_owner: bool = False) -> Dict[str, Any]:
    """
    Validates a partial guild settings update strictly against EDITABLE_GUILD_KEYS.
    Returns normalized {key: validated_value} or raises ValidationError.
    """
    if not isinstance(payload, dict) or not payload:
        raise ValidationError("Settings payload must be a non-empty JSON object.")

    disallowed = [k for k in payload.keys() if k not in EDITABLE_GUILD_KEYS]
    if disallowed:
        raise ValidationError(f"Disallowed or unknown setting key(s): {', '.join(sorted(map(str, disallowed)))}")

    owner_blocked = [k for k in payload.keys() if EDITABLE_GUILD_KEYS[k].owner_only and not is_owner]
    if owner_blocked:
        raise ValidationError(f"Owner-only setting key(s): {', '.join(sorted(map(str, owner_blocked)))}")

    guild_role_ids = {int(r.id) for r in getattr(guild, "roles", []) or []}
    guild_channel_ids = {int(c.id) for c in getattr(guild, "text_channels", []) or []}

    validated: Dict[str, Any] = {}
    for key, raw_val in payload.items():
        spec = EDITABLE_GUILD_KEYS[key]
        if raw_val is None:
            if spec.nullable:
                validated[key] = None
                continue
            raise ValidationError(f"Setting '{key}' cannot be null.")

        if spec.kind == "bool":
            if not isinstance(raw_val, bool):
                raise ValidationError(f"Setting '{key}' must be a boolean.")
            validated[key] = raw_val

        elif spec.kind == "choice":
            if not isinstance(raw_val, str) or raw_val not in spec.choices:
                raise ValidationError(
                    f"Setting '{key}' must be one of: {', '.join(spec.choices)}."
                )
            validated[key] = raw_val

        elif spec.kind == "int":
            if isinstance(raw_val, bool) or not isinstance(raw_val, int):
                raise ValidationError(f"Setting '{key}' must be an integer.")
            if spec.min_val is not None and raw_val < spec.min_val:
                raise ValidationError(f"Setting '{key}' must be at least {spec.min_val}.")
            if spec.max_val is not None and raw_val > spec.max_val:
                raise ValidationError(f"Setting '{key}' must be at most {spec.max_val}.")
            validated[key] = raw_val

        elif spec.kind == "role_list":
            if not isinstance(raw_val, list):
                raise ValidationError(f"Setting '{key}' must be a list of role IDs.")
            if len(raw_val) > 50:
                raise ValidationError(f"Setting '{key}' accepts at most 50 roles.")
            cleaned_roles: List[int] = []
            for item in raw_val:
                try:
                    rid = int(item)
                except (TypeError, ValueError):
                    raise ValidationError(f"Invalid role ID in '{key}': {item!r}")
                if guild_role_ids and rid not in guild_role_ids:
                    raise ValidationError(f"Role ID {rid} does not belong to this server.")
                if rid not in cleaned_roles:
                    cleaned_roles.append(rid)
            validated[key] = cleaned_roles

        elif spec.kind == "user_list":
            if not isinstance(raw_val, list):
                raise ValidationError(f"Setting '{key}' must be a list of user IDs.")
            if len(raw_val) > 100:
                raise ValidationError(f"Setting '{key}' accepts at most 100 users.")
            cleaned_users: List[int] = []
            for item in raw_val:
                try:
                    uid = int(item)
                except (TypeError, ValueError):
                    raise ValidationError(f"Invalid user ID in '{key}': {item!r}")
                if uid <= 0:
                    raise ValidationError(f"Invalid user ID in '{key}': {uid}")
                if uid not in cleaned_users:
                    cleaned_users.append(uid)
            validated[key] = cleaned_users

        elif spec.kind == "text_channel":
            try:
                cid = int(raw_val)
            except (TypeError, ValueError):
                raise ValidationError(f"Invalid channel ID for '{key}': {raw_val!r}")
            if guild_channel_ids and cid not in guild_channel_ids:
                raise ValidationError(f"Channel ID {cid} does not belong to this server.")
            validated[key] = cid

        else:
            raise ValidationError(f"Unsupported schema kind for '{key}'.")

    return validated


def serialize_settings_values(raw: Dict[str, Any], *, include_owner: bool = False) -> Dict[str, Any]:
    """
    Serializes EDITABLE_GUILD_KEYS for JSON responses.
    Converts 64-bit Discord snowflakes (channel/role/user IDs) to strings so JavaScript
    does not lose precision on 18-19 digit IDs exceeding Number.MAX_SAFE_INTEGER.
    """
    out: Dict[str, Any] = {}
    for key, spec in EDITABLE_GUILD_KEYS.items():
        if spec.owner_only and not include_owner:
            continue
        val = raw.get(key)
        if val is None:
            out[key] = None
        elif spec.kind == "text_channel":
            out[key] = str(val)
        elif spec.kind in ("role_list", "user_list"):
            out[key] = [str(item) for item in val] if isinstance(val, list) else None
        else:
            out[key] = val
    return out
