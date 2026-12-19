"""Borrow depot decryption keys from the private SabbyCore cog.

DenuvoWatch lives in a public repository, so it does not carry Sigma/Hubcap
credentials (or the private backend protocol). When SabbyCore is loaded next
to it, we ask SabbyCore for an app's depot keys, then let the sidecar persist
them to ``depotkeys.local.json`` and apply them live.

Everything degrades quietly when SabbyCore is absent, unloaded, or has no
Sigma/Hubcap credentials configured.
"""

from __future__ import annotations

import importlib
import inspect
import re
import sys
from typing import Any, Iterable, Optional

_SABBY_COG_NAMES = ("SabbyCore", "sabbycore")
_DEPOT_ID_RE = re.compile(r"^\d{1,20}$")
_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


def redact_secrets(value: Any) -> str:
    """Make an error short and safe to show/log (no hosts, keys, or tokens)."""
    text = str(value or "").strip() or "unknown error"
    text = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[host]", text)
    text = re.sub(r"[0-9a-fA-F]{32,}", "[redacted]", text)
    return text[:160]


def key_source_label(source: Any) -> str:
    """Clean a per-key origin label for display in Discord."""
    text = re.sub(r"[\r\n\t]+", " ", str(source or "")).strip()
    return text[:80] if text else "unknown"


def key_source_group(source: Any) -> str:
    """Bucket an origin label for the watchlist overview summary."""
    text = key_source_label(source)
    low = text.lower()
    if low == "unknown":
        return "unknown"
    if "sabbycore" in low:
        return "SabbyCore"
    if "manual" in low:
        return "manual"
    if "public list" in low or "depotkeys.json" in low:
        return "public list"
    if low.startswith("env") or "steam_depot_keys" in low:
        return "env"
    if "local" in low or "depotkeys.local" in low:
        return "local file"
    cleaned = re.sub(r"[^A-Za-z0-9 _().-]", "", text).strip()
    return cleaned[:32] or "other"


def normalize_depot_keys(entries: Any) -> dict[str, str]:
    """Keep only numeric depot ids mapped to 64-hex keys (lowercased)."""
    if not isinstance(entries, dict):
        return {}
    keys: dict[str, str] = {}
    for depot_id, key in entries.items():
        depot = str(depot_id).strip()
        value = str(key or "").strip().lower()
        if _DEPOT_ID_RE.match(depot) and _KEY_RE.match(value):
            keys[depot] = value
    return keys


def _load_manifest_fetcher(cog: Any):
    """Return SabbyCore's private fetch_depot_keys helper if importable."""
    module_names = ["sabbycore.tools.manifest_gen"]
    module = getattr(cog.__class__, "__module__", "")
    if "." in module:
        module_names.append(f"{module.rsplit('.', 1)[0]}.tools.manifest_gen")
    for name in dict.fromkeys(module_names):
        mod = sys.modules.get(name)
        if mod is None:
            try:
                mod = importlib.import_module(name)
            except Exception:
                continue
        func = getattr(mod, "fetch_depot_keys", None)
        if callable(func):
            return func
    return None


class SabbyCoreKeySource:
    """Adapter that asks the loaded SabbyCore cog for an app's depot keys."""

    def __init__(self, bot: Any, session: Any = None, log=print):
        self.bot = bot
        self.session = session
        self._log = log

    def _find_cog(self):
        get_cog = getattr(self.bot, "get_cog", None)
        if callable(get_cog):
            for name in _SABBY_COG_NAMES:
                try:
                    cog = get_cog(name)
                except Exception:
                    cog = None
                if cog is not None:
                    return cog
        cogs = getattr(self.bot, "cogs", None)
        if isinstance(cogs, dict):
            for cog in cogs.values():
                if cog.__class__.__name__ == "SabbyCore":
                    return cog
        return None

    @property
    def available(self) -> bool:
        return self._find_cog() is not None

    async def fetch(self, appid: int) -> tuple[dict[str, str], str]:
        """Return ``({depot_id: key}, note)``; ``note`` explains empties/failures."""
        appid = int(appid)
        cog = self._find_cog()
        if cog is None:
            return {}, "SabbyCore cog is not loaded"

        method = getattr(cog, "fetch_depot_keys", None)
        if callable(method):
            try:
                try:
                    result = method(appid, session=self.session)
                except TypeError:
                    result = method(appid)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as err:
                self._log(
                    f"[DenuvoWatch] SabbyCore.fetch_depot_keys failed: {redact_secrets(err)}"
                )
                # Older/mocked SabbyCore: fall through to its config + helper.
            else:
                keys = normalize_depot_keys(result)
                if keys:
                    return keys, f"SabbyCore Sigma/Hubcap ({len(keys)} keys)"
                return {}, "SabbyCore returned no depot keys (check Sigma credentials/appid)"

        return await self._fetch_via_config(cog, appid)

    async def _fetch_via_config(self, cog: Any, appid: int) -> tuple[dict[str, str], str]:
        """Compatibility path for SabbyCore versions without fetch_depot_keys()."""
        config_manager = getattr(cog, "config_manager", None)
        if config_manager is None:
            return {}, "SabbyCore has no config_manager"

        try:
            get_backend = getattr(config_manager, "get_manifest_backend_url", None)
            get_creds = getattr(config_manager, "get_sigma_credentials", None)
            get_hubcap = getattr(config_manager, "get_hubcap_api_key", None)
            backend = await get_backend() if callable(get_backend) else ""
            if callable(get_creds):
                hmac_key, staff_key, kid = await get_creds()
            else:
                hmac_key, staff_key, kid = "", "", "3"
            hubcap_key = await get_hubcap() if callable(get_hubcap) else ""
        except Exception as err:
            return {}, f"SabbyCore settings unavailable: {redact_secrets(err)}"

        if not ((hmac_key and staff_key) or hubcap_key):
            return {}, "Sigma/Hubcap credentials are not configured in SabbyCore"

        fetcher = _load_manifest_fetcher(cog)
        if fetcher is None:
            return {}, "SabbyCore manifest helper is unavailable (update SabbyCore)"

        try:
            raw = await fetcher(
                appid,
                backend,
                self.session,
                hubcap_api_key=hubcap_key,
                sigma_hmac_key=hmac_key,
                sigma_staff_key=staff_key,
                sigma_kid=kid or "3",
            )
        except Exception as err:
            return {}, f"SabbyCore depot key fetch failed: {redact_secrets(err)}"

        keys = normalize_depot_keys(raw)
        if not keys:
            return {}, "no depot keys returned for this app"
        return keys, f"SabbyCore Sigma/Hubcap ({len(keys)} keys)"


async def sync_app_depot_keys(
    steam: Any,
    source: SabbyCoreKeySource,
    appid: int,
    depot_ids: Optional[Iterable[str]] = None,
) -> dict:
    """Fetch missing depot keys for one app via SabbyCore and save them live.

    Returns a summary used by both the automatic diff hook and owner commands.
    Sidecar connection failures from ``keys_status`` are left to the caller.
    """
    wanted = sorted({str(d).strip() for d in (depot_ids or []) if str(d).strip().isdigit()})
    summary: dict[str, Any] = {
        "checked": len(wanted),
        "missing": [],
        "still_missing": [],
        "fetched": 0,
        "saved": 0,
        "added": 0,
        "replaced": 0,
        "unchanged": 0,
        "source": "",
        "error": None,
    }
    if not wanted:
        summary["error"] = "no tracked depots"
        return summary

    known = await steam.keys_status(wanted)
    missing = [depot for depot in wanted if not known.get(depot, False)]
    summary["missing"] = missing
    if not missing:
        summary["source"] = "already present"
        return summary

    try:
        fetched, note = await source.fetch(int(appid))
    except Exception as err:
        summary["error"] = f"SabbyCore key lookup failed: {redact_secrets(err)}"
        return summary

    all_keys = normalize_depot_keys(fetched)
    if not all_keys:
        summary["error"] = note or "no depot keys returned"
        return summary

    # Only fill missing depots so a manual (or already-working) key is never
    # overwritten by an automatic fetch.
    keys = {depot: key for depot, key in all_keys.items() if depot in missing}
    summary["fetched"] = len(all_keys)
    summary["source"] = note
    summary["still_missing"] = [depot for depot in missing if depot not in keys]
    if not keys:
        return summary

    try:
        saved = await steam.set_depot_keys(keys, source="SabbyCore (Sigma/Hubcap)")
    except Exception as err:
        summary["error"] = f"could not save depot keys: {redact_secrets(err)}"
        return summary

    summary.update(
        {
            "saved": int((saved or {}).get("saved", 0) or 0),
            "added": int((saved or {}).get("added", 0) or 0),
            "replaced": int((saved or {}).get("replaced", 0) or 0),
            "unchanged": int((saved or {}).get("unchanged", 0) or 0),
        }
    )
    return summary
