import asyncio
from concurrent.futures import ThreadPoolExecutor
import re
from datetime import datetime, timezone
from typing import Optional, Literal

import io
import discord
import requests
import json
import aiohttp
import time
from discord.ext import tasks
from redbot.core import Config, commands
from redbot.core.bot import Red
import os
import threading

from .steam_bridge import SteamBridge, SidecarUnavailable, build_of, depots_of, dlc_ids
from .sidecar_ctl import SidecarSupervisor
from .sabby_keys import (
    SabbyCoreKeySource,
    key_source_group,
    key_source_label,
    redact_secrets,
    sync_app_depot_keys,
)
from . import steam_files as sf


# ─── Static config ─────────────────────────────────────────────────────────
MAX_GAMES = 100

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

# Default depot filter rules (live rules are managed via `[p]denuvowatch depots` in Config)
GLOBAL_DEPOTS: set[str] = set()

DEPOT_ALLOWLIST: dict[str, list[str]] = {}

DEPOT_BLACKLIST: dict[str, list[str]] = {}

SUBDLC_APPIDS: dict[str, list[str]] = {}

OSLIST_FILTER = ["windows"]

_tls = threading.local()


# ─── Steam helpers ─────────────────────────────────────────────────────────
def format_size(size_bytes: int) -> str:
    """Shared with the manifest diffs, so units match everywhere (KB/MB/GB)."""
    return sf.format_size(size_bytes)


EXACT_RELEASE_PRECISIONS = {"date_full"}
REMINDER_WINDOW = 24 * 60 * 60  # seconds before release_ts to send the reminder


def exact_release_ts(info: dict) -> Optional[int]:
    """Steam's release timestamp, only when it's a full (exact) date."""
    ts = info.get("release_ts")
    if ts and info.get("release_precision") in EXACT_RELEASE_PRECISIONS:
        return int(ts)
    return None

def _http():
    s = getattr(_tls, "s", None)
    if s is None:
        s = _tls.s = requests.Session()
        s.headers.update(HEADERS)
    return s


# Steam's placeholder texts when no real date is known; not worth storing.
_NO_DATE_LABELS = {"coming soon", "to be announced", "tba", "tbd"}
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def label_sort_ts(label: Optional[str]) -> Optional[float]:
    """Rough sort key for a label like "2027", "Q4 2026" or "March 2027"
    (start of that period, UTC). None if no year can be found."""
    if not label:
        return None
    y = re.search(r"\b(19|20)\d{2}\b", label)
    if not y:
        return None
    month = 1
    q = re.search(r"\bq([1-4])\b", label, re.I)
    if q:
        month = (int(q.group(1)) - 1) * 3 + 1
    else:
        m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", label, re.I)
        if m:
            month = _MONTHS[m.group(1).lower()]
    return datetime(int(y.group(0)), month, 1, tzinfo=timezone.utc).timestamp()


def release_display(snapshot: dict) -> Optional[str]:
    """Exact date from release_ts when known; otherwise the rough label
    (e.g. "2027", "Q4 2026"); None if neither is available."""
    ts = exact_release_ts(snapshot)
    if ts:
        return f"<t:{ts}:F> (<t:{ts}:R>)"
    return snapshot.get("release_label") or None


def fetch_app_details(appid: int) -> dict:
    try:
        r = _http().get(
            "https://store.steampowered.com/api/appdetails",
            params={"appids": appid, "cc": "us", "l": "en"},
            headers=HEADERS, timeout=10
        )
        r.raise_for_status()
        resp_json = r.json()
        if not resp_json:
            return {}
        result = resp_json.get(str(appid))
        if not result:
            for item in resp_json.values():
                if isinstance(item, dict) and str(item.get("data", {}).get("steam_appid")) == str(appid):
                    result = item
                    break
            if not result and len(resp_json) == 1:
                result = next(iter(resp_json.values()))
        return result.get("data", {}) if (result and result.get("success")) else {}
    except Exception:
        return {}


def fetch_release_info(appid: int) -> dict:
    """Fetch a precise release timestamp from Steam's IStoreBrowseService.

    Returns ``{"release_ts": int|None, "precision": str|None,
    "coming_soon": bool|None}``; empty dict on failure.
    """
    try:
        input_json = json.dumps({
            "ids": [{"appid": appid}],
            "context": {"language": "english", "country_code": "US"},
            "data_request": {"include_release": True},
        })
        r = _http().get(
            "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
            params={"input_json": input_json},
            headers=HEADERS, timeout=10,
        )
        r.raise_for_status()
        items = r.json().get("response", {}).get("store_items", [])
        item = next(
            (i for i in items if str(i.get("appid")) == str(appid)),
            items[0] if items else None,
        )
        release = (item or {}).get("release", {})
        ts = release.get("steam_release_date")
        return {
            "release_ts": int(ts) if ts else None,
            "precision": release.get("coming_soon_display"),
            "coming_soon": release.get("is_coming_soon"),
        }
    except Exception:
        return {}

def fetch_advance_access(appid: int) -> Optional[int]:
    """Return the earliest *upcoming* advanced-access start (unix ts) across
    every edition/package of `appid`, or None if there isn't one."""
    def _get_items(ids):
        input_json = json.dumps({
            "ids": ids,
            "context": {"language": "english", "country_code": "US"},
            "data_request": {"include_release": True, "include_all_purchase_options": True},
        })
        r = _http().get(
            "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
            params={"input_json": input_json},
            headers=HEADERS, timeout=10,
        )
        r.raise_for_status()
        return r.json().get("response", {}).get("store_items", [])

    try:
        candidates: list[int] = []
        package_ids: set[int] = set()

        def scan(item: dict):
            aa = (item.get("release") or {}).get("advance_access_date")
            if aa:
                candidates.append(int(aa))
            options = list(item.get("purchase_options") or [])
            options.append(item.get("best_purchase_option") or {})
            for opt in options:
                if opt.get("packageid"):
                    package_ids.add(int(opt["packageid"]))

        for item in _get_items([{"appid": appid}]):
            scan(item)

        details = fetch_app_details(appid)
        for group in details.get("package_groups", []) or []:
            for sub in group.get("subs", []) or []:
                if sub.get("packageid"):
                    package_ids.add(int(sub["packageid"]))

        if package_ids:
            for item in _get_items([{"packageid": p} for p in sorted(package_ids)]):
                scan(item)

        now = time.time()
        upcoming = [t for t in candidates if t > now]
        return min(upcoming) if upcoming else None
    except Exception:
        return None


def parse_build(appinfo: dict) -> tuple:
    """Build ID and push timestamp from a PICS appinfo (regular check cycles)."""
    return build_of(appinfo)


def parse_depots(
    appid: int,
    appinfo: dict,
    dlc_appinfos: dict | None = None,
    rules: dict | None = None,
) -> tuple:
    """Build ID, push time, tracked depot manifests and depot sizes.

    Same filtering rules as before (global/allowlist/blacklist, language, OS,
    sub-DLC merging) - only the data source changed from api.steamcmd.net to
    PICS, which is where steamcmd.net got it from in the first place.
    """
    dlc_appinfos = dlc_appinfos or {}
    rules = rules or {}
    global_depots = set(rules.get("global_depots", GLOBAL_DEPOTS))
    allowlist_map = rules.get("depot_allowlist", DEPOT_ALLOWLIST)
    blacklist_map = rules.get("depot_blacklist", DEPOT_BLACKLIST)
    subdlc_map = rules.get("subdlc_appids", SUBDLC_APPIDS)
    try:
        depots = depots_of(appinfo)
        public_branch = depots.get("branches", {}).get("public", {})
        build_id = public_branch.get("buildid")
        timeupdated = public_branch.get("timeupdated")

        allowlist = allowlist_map.get(str(appid))
        blacklist = blacklist_map.get(str(appid), [])
        manifests = {}
        depot_sizes = {}

        has_english_depot = any(
            d.get("config", {}).get("language") == "english"
            for did, d in depots.items()
            if did.isdigit()
        )

        for depot_id, depot_info in depots.items():
            if not depot_id.isdigit():
                continue
            if depot_id in global_depots:
                continue
            if allowlist and depot_id not in allowlist:
                continue
            if not allowlist and depot_id in blacklist:
                continue

            depot_language = depot_info.get("config", {}).get("language")
            if not allowlist and depot_language:
                if not (has_english_depot and depot_language == "english"):
                    continue

            depot_oslist = depot_info.get("config", {}).get("oslist")
            if depot_oslist and not any(os_ in depot_oslist for os_ in OSLIST_FILTER):
                continue

            manifest = depot_info.get("manifests", {}).get("public")
            if isinstance(manifest, dict):
                manifest_id = manifest.get("gid")
                size = int(manifest.get("size", 0))
            else:
                manifest_id = manifest
                size = 0

            if manifest_id and size > 0:
                manifests[depot_id] = str(manifest_id)
                depot_sizes[depot_id] = size

        # Merge sub-DLC depots (their appinfo is fetched in the same PICS call)
        for dlc_appid in subdlc_map.get(str(appid), []):
            try:
                dlc_depots = depots_of(dlc_appinfos.get(int(dlc_appid), {}))
                for depot_id, depot_info in dlc_depots.items():
                    if not depot_id.isdigit():
                        continue
                    if depot_id in global_depots:
                        continue

                    depot_oslist = depot_info.get("config", {}).get("oslist")
                    if depot_oslist and not any(os_ in depot_oslist for os_ in OSLIST_FILTER):
                        continue

                    manifest = depot_info.get("manifests", {}).get("public")
                    if isinstance(manifest, dict):
                        manifest_id = manifest.get("gid")
                        size = int(manifest.get("size", 0))
                    else:
                        manifest_id = manifest
                        size = 0

                    if manifest_id:
                        manifests[depot_id] = str(manifest_id)
                    if size > 0:
                        depot_sizes[depot_id] = size
            except Exception:
                pass

        return str(build_id) if build_id else None, int(timeupdated) if timeupdated else None, manifests, depot_sizes
    except Exception:
        return None, None, {}, {}


def parse_depot_download_sizes(
    appid: int,
    appinfo: dict,
    tracked_depots,
    dlc_appinfos: dict | None = None,
    rules: dict | None = None,
) -> dict[str, int]:
    """Return ``{depot_id: download_bytes}`` from PICS for the given tracked depots."""
    wanted = {str(d) for d in (tracked_depots or ())}
    if not wanted:
        return {}
    dlc_appinfos = dlc_appinfos or {}
    rules = rules or {}
    subdlc_map = rules.get("subdlc_appids", SUBDLC_APPIDS)
    out: dict[str, int] = {}

    sources = [depots_of(appinfo)]
    for dlc_appid in subdlc_map.get(str(appid), []):
        try:
            sources.append(depots_of(dlc_appinfos.get(int(dlc_appid), {})))
        except Exception:
            pass

    for depots in sources:
        for depot_id in wanted:
            if depot_id in out:
                continue
            depot_info = depots.get(depot_id)
            if not isinstance(depot_info, dict):
                continue
            manifest = depot_info.get("manifests", {}).get("public")
            if isinstance(manifest, dict):
                try:
                    dl = int(manifest.get("download", 0) or 0)
                except (TypeError, ValueError):
                    dl = 0
                if dl > 0:
                    out[depot_id] = dl
    return out

def dlc_appids_from_pics(appinfo: dict) -> list:
    """DLC app ids listed in a PICS appinfo's `extended.listofdlc`."""
    try:
        return dlc_ids(appinfo)
    except Exception:
        return []

def check_denuvo_api(data: dict) -> bool:
    return "denuvo" in data.get("drm_notice", "").lower()


_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)


def check_denuvo_scrape(appid: int) -> Optional[bool]:
    """Returns True/False if the scrape succeeded, None if the page load failed
    or looked like a maintenance/interstitial page rather than a real app page."""
    try:
        r = _http().get(
            f"https://store.steampowered.com/app/{appid}/",
            headers=HEADERS,
            cookies={"birthtime": "0", "mature_content": "1"},
            timeout=(3, 8),
        )
        r.raise_for_status()
        text = r.text
        # Same validity check as before: right page, and it's a real app page.
        if f"/app/{appid}" not in str(r.url) or "apphub_AppName" not in text:
            return None
        text = _SCRIPT_STYLE_RE.sub("", text)
        return "denuvo" in text.lower()
    except Exception:
        return None

def has_denuvo(appid: int, data: dict) -> bool:
    scrape_result = check_denuvo_scrape(appid)
    if scrape_result is not None:
        return scrape_result
    return check_denuvo_api(data)


def search_steam(query: str) -> list:
    try:
        r = _http().get(
            "https://store.steampowered.com/api/storesearch/",
            params={"term": query, "cc": "us", "l": "en"},
            headers=HEADERS, timeout=10
        )
        items = r.json().get("items", [])
        return [{"appid": i["id"], "name": i["name"]} for i in items]
    except Exception:
        return []


def build_snapshot(appid: int, appinfo: dict) -> Optional[dict]:
    """Store-page data (name, Denuvo, header, release) plus the PICS build id.

    Runs in the thread pool: the store API and the Denuvo scrape are blocking.
    `appinfo` comes from PICS and is fetched by the caller.
    """
    data = fetch_app_details(appid)
    if not data:
        return None
    build_id, build_time = parse_build(appinfo)
    release = data.get("release_date", {})
    coming_soon = release.get("coming_soon", False)
    coming_soon = bool(coming_soon) if isinstance(coming_soon, bool) else coming_soon == "true"
    release_label = release.get("date", "").strip() if coming_soon else ""
    if release_label.lower() in _NO_DATE_LABELS:
        release_label = ""
    rel = fetch_release_info(appid) if coming_soon else {}
    return {
        "name": data.get("name", f"AppID {appid}"),
        "denuvo": has_denuvo(appid, data),
        "header": data.get("header_image", ""),
        "build_id": build_id,
        "build_time": build_time,
        "coming_soon": coming_soon,
        "release_label": release_label or None,
        "release_ts": rel.get("release_ts"),
        "release_precision": rel.get("precision"),
    }

_TRADEMARK_CHARS = "™®©"
_PUNCT_RE = re.compile(r"[:\-\u2013\u2014_'’,.!?\"“”«»]")
_WS_RE = re.compile(r"\s+")

_ROMAN_NUMERAL_RE = re.compile(
    r'^(?=[MDCLXVI])M{0,4}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$'
)
_ROMAN_VALUES = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100, 'D': 500, 'M': 1000}

def roman_to_int(word: str) -> Optional[int]:
    """Returns the integer value if `word` is a valid Roman numeral, else None."""
    w = word.upper()
    if not _ROMAN_NUMERAL_RE.match(w):
        return None
    total, prev = 0, 0
    for ch in reversed(w):
        val = _ROMAN_VALUES[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total

def convert_roman_numerals(text: str) -> str:
    """Replaces standalone Roman-numeral words with their Arabic equivalent."""
    words = text.split()
    return " ".join(
        str(roman_to_int(w)) if roman_to_int(w) is not None else w
        for w in words
    )

def normalize_game_name(name: str) -> str:
    if not name:
        return ""
    name = name.strip("\"' \t\r\n")
    for ch in _TRADEMARK_CHARS:
        name = name.replace(ch, "")
    name = _PUNCT_RE.sub(" ", name)
    name = _WS_RE.sub(" ", name).strip()
    name = convert_roman_numerals(name)
    name = name.lower()
    return name

async def resolve_best_game_match(query: str, app_type: str = "game", runner=None) -> Optional[int]:
    """Search Steam and return the AppID of the best-matching item of the given
    Steam store type ('game', 'dlc', 'demo', 'application', 'video', 'music', 'hardware')."""
    run_blocking = runner or asyncio.to_thread
    raw_candidates = await run_blocking(search_steam, query)
    raw_candidates = raw_candidates[:10]
    if not raw_candidates:
        return None

    matched_candidates = []
    for c in raw_candidates:
        details = await run_blocking(fetch_app_details, c["appid"])
        if details.get("type") == app_type:
            matched_candidates.append(c)
        if len(matched_candidates) >= 5:
            break

    if not matched_candidates:
        return None

    query_norm = normalize_game_name(query)

    exact = [c for c in matched_candidates if normalize_game_name(c["name"]) == query_norm]
    if exact:
        return exact[0]["appid"]

    starts = [c for c in matched_candidates if normalize_game_name(c["name"]).startswith(query_norm)]
    if starts:
        return starts[0]["appid"]

    starts_rev = [c for c in matched_candidates if query_norm.startswith(normalize_game_name(c["name"]))]
    if starts_rev:
        return starts_rev[0]["appid"]

    query_words = query_norm.split()
    word_matches = [
        c for c in matched_candidates
        if all(w in normalize_game_name(c["name"]) for w in query_words)
    ]
    if word_matches:
        return word_matches[0]["appid"]

    return matched_candidates[0]["appid"]

# ─── Embed builders ────────────────────────────────────────────────────────
def build_denuvo_embed(appid: int, change_type: str, old: dict, new: dict) -> discord.Embed:
    name = new.get("name", old.get("name", f"AppID {appid}"))
    url = f"https://store.steampowered.com/app/{appid}/"
    if change_type == "denuvo_removed":
        embed = discord.Embed(
            title="🎉 Denuvo Removed!",
            description=f"**[{name}]({url})** no longer has Denuvo anti-tamper.",
            color=discord.Color.green()
        )
        embed.add_field(name="Before", value="⚠️ Had Denuvo", inline=True)
        embed.add_field(name="After", value="✅ Denuvo-free", inline=True)
    else:
        embed = discord.Embed(
            title="⚠️ Denuvo Added",
            description=f"**[{name}]({url})** now has Denuvo anti-tamper.",
            color=discord.Color.red()
        )
        embed.add_field(name="Before", value="✅ Denuvo-free", inline=True)
        embed.add_field(name="After", value="⚠️ Has Denuvo", inline=True)
    if new.get("header"):
        embed.set_thumbnail(url=new["header"])
    embed.set_footer(text=f"AppID {appid} • DenuvoWatch")
    embed.timestamp = datetime.now(timezone.utc)
    return embed


def _add_file_change_fields(embed: discord.Embed, diffs: list) -> None:
    """Add 'Changed Files' to the embed when everything fits; otherwise point to the txt."""
    if not diffs:
        return

    if sf.files_fit_in_embed(diffs):
        blocks, _ = sf.changed_files_blocks(diffs)
        for i, block in enumerate(blocks):
            embed.add_field(
                name="Changed Files" if i == 0 else "Changed Files (cont.)",
                value=f"```diff\n{block}\n```",
                inline=False,
            )
    else:
        embed.add_field(
            name="Changed Files",
            value="Too many changes to list here. Full list in the attached changelist.",
            inline=False,
        )

    if any(d.get("decrypted") is False and not d.get("error") for d in diffs):
        embed.add_field(
            name="\u200b",
            value="-# Some file names are encrypted (no depot key known for that depot).",
            inline=False,
        )
    skipped = next((d.get("skipped_depots") for d in diffs if d.get("skipped_depots")), 0)
    if skipped:
        embed.add_field(
            name="\u200b",
            value=f"-# {skipped} smaller changed depot(s) not diffed.",
            inline=False,
        )


def build_depot_embed(appid: int, old_build: str, new_build: str, new: dict) -> discord.Embed:
    name = new.get("name", f"AppID {appid}")
    url = f"https://store.steampowered.com/app/{appid}/"
    embed = discord.Embed(
        title="🔧 Build Updated",
        description=f"**[{name}]({url})** received a new build.",
        color=discord.Color.blue()
    )
    embed.add_field(name="Build Change", value=f"`{old_build}` → `{new_build}`", inline=True)
    if new.get("new_build_size_bytes"):
        old_bytes = new.get("old_build_size_bytes", 0)
        new_bytes = new["new_build_size_bytes"]
        if old_bytes and old_bytes != new_bytes:
            diff = new_bytes - old_bytes
            diff_str = f"+{format_size(abs(diff))}" if diff > 0 else f"-{format_size(abs(diff))}"
            size_value = f"`{format_size(old_bytes)}` → `{format_size(new_bytes)}` (`{diff_str}`)"
        else:
            size_value = f"`{format_size(new_bytes)}`"
        embed.add_field(name="Build Size", value=size_value, inline=True)
    if new.get("build_time"):
        embed.add_field(name="\u200b", value="\u200b", inline=False)
        embed.add_field(name="Build Pushed", value=f"<t:{new['build_time']}:T>", inline=True)
        embed.add_field(name="Patch Notes", value=f"[View on SteamDB](https://steamdb.info/patchnotes/{new_build})", inline=True)
    _add_file_change_fields(embed, new.get("file_diffs") or [])
    if new.get("header"):
        embed.set_thumbnail(url=new["header"])
    embed.set_footer(text=f"AppID {appid} • DenuvoWatch")
    embed.timestamp = datetime.now(timezone.utc)
    return embed


def build_release_embed(appid: int, old: dict, new: dict) -> discord.Embed:
    name = new.get("name", old.get("name", f"AppID {appid}"))
    url = f"https://store.steampowered.com/app/{appid}/"
    embed = discord.Embed(
        title="🚀 Game Released!",
        description=f"**[{name}]({url})** is now available.",
        color=discord.Color.gold()
    )
    expected = release_display(old)
    if expected:
        embed.add_field(name="Expected Date", value=expected, inline=True)
    if new.get("build_id"):
        embed.add_field(name="Build ID", value=f"`{new['build_id']}`", inline=True)
    embed.add_field(name="Denuvo", value="⚠️ Yes" if new.get("denuvo") else "✅ No", inline=True)
    if new.get("header"):
        embed.set_thumbnail(url=new["header"])
    embed.set_footer(text=f"AppID {appid} • DenuvoWatch")
    embed.timestamp = datetime.now(timezone.utc)
    return embed

def build_advance_access_embed(appid: int, info: dict) -> discord.Embed:
    name = info.get("name", f"AppID {appid}")
    url = f"https://store.steampowered.com/app/{appid}/"
    embed = discord.Embed(
        title="✈️ Advanced Access Started!",
        description=f"**[{name}]({url})** advanced access is now live for eligible editions.",
        color=discord.Color.orange()
    )
    ts = info.get("advance_access_ts")
    if ts:
        embed.add_field(name="Started", value=f"<t:{ts}:F>", inline=True)
    full_release = release_display(info)
    if full_release:
        embed.add_field(name="Full Release", value=full_release, inline=True)
    embed.add_field(name="Denuvo", value="⚠️ Yes" if info.get("denuvo") else "✅ No", inline=True)
    if info.get("header"):
        embed.set_thumbnail(url=info["header"])
    embed.set_footer(text=f"AppID {appid} • DenuvoWatch")
    embed.timestamp = datetime.now(timezone.utc)
    return embed


def build_release_reminder_embed(appid: int, info: dict) -> discord.Embed:
    name = info.get("name", f"AppID {appid}")
    url = f"https://store.steampowered.com/app/{appid}/"
    ts = info["release_ts"]
    embed = discord.Embed(
        title="⏰ Releasing Soon",
        description=f"**[{name}]({url})** releases <t:{ts}:R>.",
        color=discord.Color.teal()
    )
    embed.add_field(name="Release", value=f"<t:{ts}:F>", inline=True)
    aa = info.get("advance_access_ts")
    if aa:
        embed.add_field(name="Advanced Access", value=f"<t:{aa}:F>", inline=True)
    embed.add_field(name="Denuvo", value="⚠️ Yes" if info.get("denuvo") else "✅ No", inline=True)
    if info.get("header"):
        embed.set_thumbnail(url=info["header"])
    embed.set_footer(text=f"AppID {appid} • DenuvoWatch")
    embed.timestamp = datetime.now(timezone.utc)
    return embed


# ─── UI ────────────────────────────────────────────────────────────────────
class ListView(discord.ui.View):
    def __init__(
        self,
        ctx: commands.Context,
        games: list,
        embed_color: discord.Color,
        max_games: int = 100,
        show_denuvo: bool = True,
        timeout: float = 60.0
    ):
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.games = games
        self.embed_color = embed_color
        self.show_denuvo = show_denuvo
        self.max_games = max_games
        self.page = 0
        self.page_size = 25
        self.total_pages = max(1, (len(games) + self.page_size - 1) // self.page_size)
        self.message: discord.Message | None = None
        self._embed_cache: dict[int, discord.Embed] = {}

        self._warm_neighbors()
        self._sync_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Lock view interaction to the command invoker."""
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "You cannot interact with this menu.",
                ephemeral=True
            )
            return False
        return True

    def _build_embed(self, page: int) -> discord.Embed:
        start = page * self.page_size
        slice_ = self.games[start : start + self.page_size]

        embed = discord.Embed(
            title=f"🎮 Steam Watchlist ({len(self.games)}/{self.max_games})",
            color=self.embed_color,
        )

        if not slice_:
            embed.description = "*No games in watchlist.*"
            embed.set_footer(text="Page 1/1")
            return embed

        lines = []
        for appid_str, info in slice_:
            icon = ("⚠️" if info.get("denuvo") else "✅") if self.show_denuvo else "🎮"
            build = (
                f" • build `{info['build_id']}`"
                if info.get("build_id") and not info.get("coming_soon")
                else ""
            )
            lines.append(f"{icon} **{info.get('name', 'Unknown')}** `{appid_str}`{build}")

        embed.description = "\n".join(lines)
        footer = f"Page {page + 1}/{self.total_pages}"
        if self.show_denuvo:
            footer += " • ⚠️ = has Denuvo   ✅ = no Denuvo"
        embed.set_footer(text=footer)
        return embed

    def _get_or_build(self, page: int) -> discord.Embed:
        if page not in self._embed_cache:
            self._embed_cache[page] = self._build_embed(page)
        return self._embed_cache[page]

    def _warm_neighbors(self):
        keep = {self.page}
        if self.page > 0:
            keep.add(self.page - 1)
        if self.page < self.total_pages - 1:
            keep.add(self.page + 1)

        for p in keep:
            self._get_or_build(p)

        for cached_page in list(self._embed_cache.keys()):
            if cached_page not in keep:
                del self._embed_cache[cached_page]

    def _sync_buttons(self):
        self.prev_button.disabled = self.page == 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def build_embed(self) -> discord.Embed:
        return self._get_or_build(self.page)

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self._warm_neighbors()
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self._warm_neighbors()
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def on_timeout(self):
        self.clear_items()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class ConfirmView(discord.ui.View):
    """Minimal yes/no confirmation, locked to one user."""

    def __init__(self, author_id: int, timeout: float = 30.0):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.value: Optional[bool] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "This confirmation isn't for you.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = True
        self.stop()
        await interaction.response.edit_message(content="🗑️ Clearing…", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = False
        self.stop()
        await interaction.response.edit_message(content="❌ Cancelled.", view=None)


def _default_depot_rules() -> dict:
    return {
        "global_depots": sorted(GLOBAL_DEPOTS),
        "depot_allowlist": {str(k): [str(v) for v in vs] for k, vs in DEPOT_ALLOWLIST.items()},
        "depot_blacklist": {str(k): [str(v) for v in vs] for k, vs in DEPOT_BLACKLIST.items()},
        "subdlc_appids": {str(k): [str(v) for v in vs] for k, vs in SUBDLC_APPIDS.items()},
    }


def _parse_id_list(raw) -> list[str]:
    """Parse a list or comma/whitespace-separated string of numeric IDs."""
    if isinstance(raw, list):
        tokens = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            parsed = json.loads(text)
            if not isinstance(parsed, list):
                raise ValueError("Expected a list of numeric IDs.")
            tokens = [str(x).strip() for x in parsed if str(x).strip()]
        else:
            tokens = [t for t in re.split(r"[\s,;]+", text) if t]
    else:
        raise ValueError("Expected a list or comma-separated IDs.")
    bad = [t for t in tokens if not t.isdigit()]
    if bad:
        raise ValueError(f"Non-numeric ID(s): {', '.join(bad[:5])}")
    return sorted(set(tokens))


def _parse_id_map(raw) -> dict[str, list[str]]:
    """Parse a dict (or JSON object string) mapping numeric AppID -> list of numeric IDs."""
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object mapping AppID to list of IDs.")
    out: dict[str, list[str]] = {}
    for k, v in data.items():
        appid = str(k).strip()
        if not appid.isdigit():
            raise ValueError(f"AppID key `{appid}` must be numeric.")
        if not isinstance(v, list):
            raise ValueError(f"Value for AppID `{appid}` must be a JSON list.")
        ids = []
        for item in v:
            s = str(item).strip()
            if not s.isdigit():
                raise ValueError(f"Entry `{s}` under AppID `{appid}` must be numeric.")
            if s not in ids:
                ids.append(s)
        if ids:
            out[appid] = ids
    return out


def _normalize_depot_rules(raw: dict) -> dict:
    """Validate and normalize a complete depot_rules payload."""
    if not isinstance(raw, dict):
        raise ValueError("Top-level JSON must be an object.")
    defaults = _default_depot_rules()
    return {
        "global_depots": _parse_id_list(raw.get("global_depots", defaults["global_depots"])),
        "depot_allowlist": _parse_id_map(raw.get("depot_allowlist", defaults["depot_allowlist"])),
        "depot_blacklist": _parse_id_map(raw.get("depot_blacklist", defaults["depot_blacklist"])),
        "subdlc_appids": _parse_id_map(raw.get("subdlc_appids", defaults["subdlc_appids"])),
    }


def _modal_json(obj) -> str:
    pretty = json.dumps(obj, indent=2)
    if len(pretty) <= 4000:
        return pretty
    return json.dumps(obj, separators=(",", ":"))


class DepotRulesModal(discord.ui.Modal, title="Edit Depot Rules"):
    def __init__(self, cog: "DenuvoWatch", author_id: int, rules: dict, source_message: Optional[discord.Message] = None):
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id
        self.source_message = source_message

        self.global_depots_input = discord.ui.TextInput(
            label="Global Depots (blocked everywhere)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=4000,
            default=", ".join(rules.get("global_depots", [])),
            placeholder="Comma or newline separated depot IDs, e.g. 3340991, 3340992",
        )
        self.allowlist_input = discord.ui.TextInput(
            label="Depot Allowlist (JSON: appid -> [depots])",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=4000,
            default=_modal_json(rules.get("depot_allowlist", {})),
        )
        self.blacklist_input = discord.ui.TextInput(
            label="Depot Blacklist (JSON: appid -> [depots])",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=4000,
            default=_modal_json(rules.get("depot_blacklist", {})),
        )
        self.subdlc_input = discord.ui.TextInput(
            label="Sub-DLC AppIDs (JSON: appid -> [dlc_appids])",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=4000,
            default=_modal_json(rules.get("subdlc_appids", {})),
        )
        self.add_item(self.global_depots_input)
        self.add_item(self.allowlist_input)
        self.add_item(self.blacklist_input)
        self.add_item(self.subdlc_input)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This form isn't for you.", ephemeral=True)
            return
        try:
            new_rules = _normalize_depot_rules(
                {
                    "global_depots": self.global_depots_input.value,
                    "depot_allowlist": self.allowlist_input.value,
                    "depot_blacklist": self.blacklist_input.value,
                    "subdlc_appids": self.subdlc_input.value,
                }
            )
        except Exception as err:
            await interaction.response.send_message(
                f"❌ Invalid depot rules: `{err}`", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.cog._save_depot_rules(new_rules)
        embed = self.cog._build_depot_rules_embed(new_rules)
        if self.source_message is not None:
            try:
                await self.source_message.edit(embed=embed)
            except discord.HTTPException:
                pass
        await interaction.followup.send(
            "✅ Depot rules updated and applied live.", embed=embed, ephemeral=True
        )


class DepotRulesView(discord.ui.View):
    def __init__(self, cog: "DenuvoWatch", author_id: int, timeout: float = 180.0):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.author_id = author_id
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This menu isn't for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Edit Rules", style=discord.ButtonStyle.primary)
    async def edit_rules(self, interaction: discord.Interaction, button: discord.ui.Button):
        rules = await self.cog._get_depot_rules()
        for key in ("depot_allowlist", "depot_blacklist", "subdlc_appids"):
            if len(_modal_json(rules[key])) > 4000:
                await interaction.response.send_message(
                    f"❌ `{key}` is over 4000 characters and cannot fit in a Discord modal. "
                    "Use **Export JSON** and `denuvowatch depots import` instead.",
                    ephemeral=True,
                )
                return
        await interaction.response.send_modal(
            DepotRulesModal(self.cog, self.author_id, rules, source_message=self.message)
        )

    @discord.ui.button(label="Export JSON", style=discord.ButtonStyle.secondary)
    async def export_json(self, interaction: discord.Interaction, button: discord.ui.Button):
        rules = await self.cog._get_depot_rules()
        data = json.dumps(rules, indent=2).encode("utf-8")
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(data), filename="depot_rules.json"),
            ephemeral=True,
        )

    async def on_timeout(self):
        self.clear_items()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


# ─── Cog ───────────────────────────────────────────────────────────────────
class DenuvoWatch(commands.Cog):
    """Tracks Denuvo status, build updates, and release dates for a Steam watchlist."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=849201337, force_registration=True)
        self.config.register_global(
            games={},      # master store: appid -> snapshot (shared across guilds)
            history={},    # master build history: appid -> {build_id: {...}}
            dcheck_allowed_users=[],   # user IDs allowed to dcheck unwatched games
            depot_rules=None,          # None = defaults; dict overrides hardcoded depot lists
        )
        self.config.register_guild(
            watched_appids=[],      # this guild's watchlist — references into `games`
            notify_channel_id=None,
            notify_user_id=None,
            notify_role_id=None,
            mirror_guild_id=None,   # when set, this guild reads another guild's watchlist (read-only)
            denuvo_mode=True,       # False = plain game tracker, no Denuvo info shown or announced
        )
        self.session = aiohttp.ClientSession() # Added session
        self._startup_task: Optional[asyncio.Task] = None

        # Short-lived cache for dadd Steam-search autocomplete, keyed on the
        # lowercased query. Dampens per-keystroke fetches to the Steam API.
        self._dadd_search_cache: dict[str, tuple[float, list]] = {}
        self._dadd_search_cache_ttl: float = 60.0

        self._pending_denuvo_confirms: dict[str, asyncio.Task] = {}
        self._pending_release_confirms: dict[str, asyncio.Task] = {}

        # Serialises scans (background loop, dforcecheck, startup) and the
        # release-confirm task so overlapping load/modify/save cycles can't
        # overwrite each other or double-notify.
        self._check_lock = asyncio.Lock()

        # Dedicated bounded executor so 67+ Steam checks never saturate Python's
        # default ThreadPoolExecutor (which ReTrigger and other cogs depend on).
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="denuvowatch")
        self._io_sem = asyncio.Semaphore(4)

        # Everything that has to reach Steam goes through the Node sidecar,
        # which connects over WebSocket (see steam_bridge.py and sidecar/).
        self.steam = SteamBridge(
            self.session,
            base_url=os.environ.get("DENUVOWATCH_SIDECAR_URL", "http://127.0.0.1:8731"),
            token=os.environ.get("DENUVOWATCH_SIDECAR_TOKEN", ""),
            log=print,
        )
        # Restart/update the sidecar from Discord: asks an external service to
        # exit (systemd restarts it) or runs node itself when none is present.
        self.sidecar = SidecarSupervisor(self.steam, self.session, log=print)
        # Depot keys come from the private SabbyCore cog when co-installed, so
        # this public cog never needs Sigma/Hubcap credentials in its repo.
        self._sabby_keys = SabbyCoreKeySource(self.bot, self.session, log=print)
        # Coalesce a burst of PICS changelists for the same app into one check.
        self._pending_pics_checks: dict[str, asyncio.Task] = {}
        self._pics_debounce = 5.0

    # ── PICS helpers ─────────────────────────────────────────────────────
    async def _sync_depot_keys(self, appid: int, depot_ids=None) -> dict:
        """Fetch missing depot keys for one app via SabbyCore and save them."""
        return await sync_app_depot_keys(self.steam, self._sabby_keys, appid, depot_ids)

    async def _appinfo_many(self, appids) -> dict:
        """PICS appinfo for several apps in one request ({} on failure)."""
        try:
            return await self.steam.app_info_many(appids)
        except SidecarUnavailable as e:
            print(f"[DenuvoWatch][WARN] {e}")
            return {}
        except Exception as e:
            print(f"[DenuvoWatch][WARN] app info failed: {e}")
            return {}

    async def _snapshot(self, appid: int) -> Optional[dict]:
        """Full game snapshot: PICS build data + store page (name/Denuvo/release)."""
        appinfo = (await self._appinfo_many([appid])).get(int(appid), {})
        return await self._run_in_pool(build_snapshot, appid, appinfo)

    async def _get_depot_rules(self) -> dict:
        stored = await self.config.depot_rules()
        if not isinstance(stored, dict):
            return _default_depot_rules()
        try:
            return _normalize_depot_rules(stored)
        except Exception:
            return _default_depot_rules()

    async def _save_depot_rules(self, rules: dict) -> None:
        normalized = _normalize_depot_rules(rules)
        await self.config.depot_rules.set(normalized)

        # Immediately apply updated rules to cached manifests/depot_sizes so
        # dcheck and ddepots reflect changes without waiting for a new build_id.
        global_depots = set(normalized.get("global_depots", []))
        allowlist_map = normalized.get("depot_allowlist", {})
        blacklist_map = normalized.get("depot_blacklist", {})
        subdlc_map = normalized.get("subdlc_appids", {})

        games = await self._load_games()
        if not games:
            return

        appinfos: dict = {}
        if self.steam.connected:
            try:
                all_ids = [int(a) for a in games if a.isdigit()]
                for a in list(all_ids):
                    for dlc_id in subdlc_map.get(str(a), []):
                        if str(dlc_id).isdigit():
                            all_ids.append(int(dlc_id))
                appinfos = await self._appinfo_many(all_ids)
            except Exception as exc:
                print(f"[DenuvoWatch][WARN] Could not refresh PICS on rule save: {exc}")

        changed = False
        for appid_str, info in games.items():
            if not appid_str.isdigit():
                continue
            appid = int(appid_str)
            if appid in appinfos:
                _, _, new_manifests, new_sizes = parse_depots(
                    appid, appinfos[appid], appinfos, rules=normalized
                )
                if new_manifests != info.get("manifests") or new_sizes != info.get("depot_sizes"):
                    info["manifests"] = new_manifests
                    info["depot_sizes"] = new_sizes
                    changed = True
                continue

            # Fallback when sidecar is offline: prune disallowed depots from cache.
            allowlist = set(allowlist_map.get(appid_str, []))
            blacklist = set(blacklist_map.get(appid_str, []))
            for field in ("manifests", "depot_sizes"):
                data = info.get(field)
                if not isinstance(data, dict):
                    continue
                filtered = {
                    did: val
                    for did, val in data.items()
                    if did not in global_depots
                    and (not allowlist or did in allowlist)
                    and (allowlist or did not in blacklist)
                }
                if filtered != data:
                    info[field] = filtered
                    changed = True

        if changed:
            await self._save_games(games)

    @staticmethod
    def _build_depot_rules_embed(rules: dict) -> discord.Embed:
        embed = discord.Embed(
            title="📦 Depot Filter Rules",
            description=(
                "Click **Edit Rules** to modify these in Discord, or use "
                "`denuvowatch depots import` with a JSON file/block."
            ),
            color=discord.Color.blurple(),
        )
        gd = ", ".join(f"`{d}`" for d in rules.get("global_depots", [])) or "*none*"
        embed.add_field(
            name=f"Global Depots ({len(rules.get('global_depots', []))})",
            value=gd[:1024],
            inline=False,
        )
        for label, key in (
            ("Depot Allowlist", "depot_allowlist"),
            ("Depot Blacklist", "depot_blacklist"),
            ("Sub-DLC AppIDs", "subdlc_appids"),
        ):
            mapping = rules.get(key, {})
            body = json.dumps(mapping, indent=2) if mapping else "{}"
            if len(body) > 990:
                body = json.dumps(mapping, separators=(",", ":"))
            if len(body) > 990:
                body = body[:970] + "\n... (export JSON for full)"
            embed.add_field(
                name=f"{label} ({len(mapping)} app(s))",
                value=f"```json\n{body}\n```",
                inline=False,
            )
        return embed

    async def _depot_snapshot(self, appid: int) -> tuple:
        """(build_id, build_time, manifests, depot_sizes) for an app, via PICS.

        Sub-DLC app info is requested in the same PICS call.
        """
        rules = await self._get_depot_rules()
        wanted = [int(appid)] + [int(x) for x in rules["subdlc_appids"].get(str(appid), [])]
        infos = await self._appinfo_many(wanted)
        return parse_depots(appid, infos.get(int(appid), {}), infos, rules=rules)

    async def _run_in_pool(self, func, *args, **kwargs):
        """Run blocking Steam/HTTP work inside DenuvoWatch's bounded executor."""
        loop = asyncio.get_running_loop()
        async with self._io_sem:
            if kwargs:
                return await loop.run_in_executor(self._executor, lambda: func(*args, **kwargs))
            return await loop.run_in_executor(self._executor, func, *args)

    # ── lifecycle ────────────────────────────────────────────────────────
    async def cog_load(self):
        self._startup_task = asyncio.create_task(self._startup_sequence())

    def cog_unload(self):
        if self._startup_task is not None:
            self._startup_task.cancel()
        if self.check_games_loop.is_running():
            self.check_games_loop.cancel()
        if self.release_clock_loop.is_running():
            self.release_clock_loop.cancel()
        if self.pics_changes_loop.is_running():
            self.pics_changes_loop.cancel()
        for task in (
            *self._pending_denuvo_confirms.values(),
            *self._pending_release_confirms.values(),
            *self._pending_pics_checks.values(),
        ):
            task.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)
        asyncio.create_task(self._close_resources())

    async def _close_resources(self):
        try:
            await self.sidecar.stop()
        finally:
            await self.session.close()

    async def _startup_sequence(self):
        await self.bot.wait_until_red_ready()

        # The sidecar holds the Steam connection; wait briefly for it to come up.
        for attempt in range(6):
            health = await self.steam.health()
            if health.get("connected"):
                keys = ", ".join(self.steam.key_sources) or "none"
                print(f"[DenuvoWatch] Sidecar connected to Steam (depot keys: {keys})")
                break
            if attempt == 0:
                print(f"[DenuvoWatch] Waiting for the sidecar at {self.steam.base_url}…")
            await asyncio.sleep(10)
        else:
            print(
                f"[DenuvoWatch][WARN] Sidecar not ready: {self.steam.last_error}. "
                "Checks will be skipped until it is. Run "
                "`denuvowatch sidecar restart` (or update) to bring it up."
            )
        # Drop whatever changes queued while the bot was down; the periodic
        # scan below picks up anything that actually moved.
        try:
            await self.steam.changes_since()
        except Exception:
            pass

        games = await self.config.games()
        if games:
            print("[DenuvoWatch] Running startup forcecheck…")
            await self.check_games_internal(full_refresh=True)
            print("[DenuvoWatch] Startup forcecheck complete.")
        if not self.check_games_loop.is_running():
            self.check_games_loop.start()
            print("[DenuvoWatch] Background check started (every 10 mins)")
        if not self.release_clock_loop.is_running():
            self.release_clock_loop.start()
            print("[DenuvoWatch] Release clock started (every 1 min)")
        if not self.pics_changes_loop.is_running():
            self.pics_changes_loop.start()
            print("[DenuvoWatch] PICS changelist watch started (every 30 s)")

    # ── PICS changelist watch ─────────────────────────────────────────────
    @tasks.loop(seconds=30)
    async def pics_changes_loop(self):
        """Near-instant updates: ask Steam which apps changed and check those.

        The 10-minute loop stays on as a safety net.
        """
        try:
            if not self.steam.connected:
                health = await self.steam.health()
                if not health.get("connected"):
                    return
            changed = await self.steam.changes_since()
        except SidecarUnavailable:
            return
        except Exception as e:
            print(f"[DenuvoWatch][WARN] changelist failed: {e}")
            return
        if not changed:
            return
        games = await self._load_games()
        for appid_str in changed & set(games.keys()):
            self._queue_pics_check(appid_str)

    def _queue_pics_check(self, appid_str: str):
        """Debounce a burst of changelists for one app into a single check."""
        if appid_str in self._pending_pics_checks:
            return

        async def runner():
            try:
                await asyncio.sleep(self._pics_debounce)
                print(f"[DenuvoWatch] PICS reports a change for {appid_str}, checking…")
                await self.check_games_internal(appids=[appid_str])
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[DenuvoWatch][ERROR] PICS check for {appid_str} failed: {e}")
            finally:
                self._pending_pics_checks.pop(appid_str, None)

        self._pending_pics_checks[appid_str] = asyncio.create_task(runner())

    # ── owner-only check ──────────────────────────────────────────────────
    def owner_only():
        async def predicate(ctx: commands.Context) -> bool:
            return await ctx.bot.is_owner(ctx.author)
        return commands.check(predicate)

    # ── persistence helpers ───────────────────────────────────────────────
    async def _load_games(self) -> dict:
        return await self.config.games()

    async def _save_games(self, games: dict):
        games = dict(sorted(games.items(), key=lambda x: x[1].get("name", "").lower()))
        await self.config.games.set(games)

    async def _load_history(self) -> dict:
        return await self.config.history()

    async def _save_history(self, history: dict):
        await self.config.history.set(history)

    async def _can_check_unlisted(self, user) -> bool:
        """Owners and explicitly allowed user IDs may dcheck unwatched games."""
        if await self.bot.is_owner(user):
            return True
        return user.id in await self.config.dcheck_allowed_users()

    def _mention_from(self, gconf: dict) -> str:
        role_id = gconf.get("notify_role_id")
        if role_id:
            return f"<@&{role_id}>"
        user_id = gconf.get("notify_user_id")
        if user_id:
            return f"<@{user_id}>"
        return ""

    async def _denuvo_enabled(self, guild) -> bool:
        """Denuvo mode for `guild`; a mirroring guild follows its source's setting."""
        if guild is None:
            return True
        source_id = await self.config.guild(guild).mirror_guild_id() or guild.id
        return await self.config.guild_from_id(source_id).denuvo_mode()

    @staticmethod
    def _strip_denuvo(embed: discord.Embed) -> discord.Embed:
        """Copy of an embed without the Denuvo field or DenuvoWatch branding."""
        data = embed.to_dict()
        data["fields"] = [f for f in data.get("fields", []) if f.get("name") != "Denuvo"]
        footer = data.get("footer")
        if footer and footer.get("text"):
            footer["text"] = footer["text"].replace("DenuvoWatch", "GameWatch")
        return discord.Embed.from_dict(data)

    async def _watchers_for(self, appid_str: str) -> dict:
        """Guild configs ({guild_id: conf}) that currently watch this appid."""
        all_guilds = await self.config.all_guilds()
        return {
            gid: gconf
            for gid, gconf in all_guilds.items()
            if appid_str in (gconf.get("watched_appids") or [])
        }

    async def _dispatch_change(self, appid_str: str, embed, *, mention: bool = False, denuvo_only: bool = False, attachments=None):
        """Send an embed to every guild watching `appid_str`, each to its own
        notify channel (pinging that guild's role/user when `mention` is set).
        Guilds with denuvo_mode off skip `denuvo_only` embeds and get a
        Denuvo-free copy of everything else."""
        allowed = discord.AllowedMentions(users=True, roles=True)
        plain_embed = None
        for gid, gconf in (await self._watchers_for(appid_str)).items():
            denuvo_on = gconf.get("denuvo_mode", True)
            if denuvo_only and not denuvo_on:
                continue
            channel_id = gconf.get("notify_channel_id")
            if not channel_id:
                continue
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                print(f"[DenuvoWatch][WARN] notify channel {channel_id} for guild {gid} not found.")
                continue
            out = embed
            if not denuvo_on:
                if plain_embed is None:
                    plain_embed = self._strip_denuvo(embed)
                out = plain_embed
            content = self._mention_from(gconf) if mention else None
            # A discord.File's stream is consumed on send, so build fresh ones
            # per guild from the raw bytes.
            files = [
                discord.File(io.BytesIO(data), filename=name)
                for name, data in (attachments or [])
            ]
            try:
                await channel.send(
                    content=content, embed=out, files=files, allowed_mentions=allowed
                )
            except Exception as e:
                print(f"[DenuvoWatch][WARN] dispatch to guild {gid} failed: {e}")

    async def _guild_games(self, guild) -> dict:
        """Subset of the master `games` store that `guild` watches.

        If `guild` mirrors another server, resolves against that server's
        watchlist instead (read-only view)."""
        source_id = await self.config.guild(guild).mirror_guild_id() or guild.id
        watched = set(await self.config.guild_from_id(source_id).watched_appids())
        games = await self._load_games()
        return {a: info for a, info in games.items() if a in watched}

    async def _require_guild(self, ctx) -> bool:
        if ctx.guild is None:
            await ctx.send("❌ This command can only be used in a server, not in DMs.", ephemeral=True)
            return False
        return True

    async def _block_if_mirrored(self, ctx) -> bool:
        """True (and warns) if this guild mirrors another, so it can't manage
        its own list. Turn the mirror off first."""
        mirror = await self.config.guild(ctx.guild).mirror_guild_id()
        if mirror:
            await ctx.send(
                f"❌ This server is mirroring server `{mirror}` (read-only). "
                f"Run `dmirror off` first to manage its own watchlist."
            )
            return True
        return False

    async def _unwatch(self, guild, appid_str: str) -> bool:
        """Unsubscribe `guild` from `appid_str`. When no guild watches it any
        longer, drop it from the master `games` and `history` stores.
        Returns True if the guild was actually watching it."""
        watched = await self.config.guild(guild).watched_appids()
        if appid_str not in watched:
            return False
        watched.remove(appid_str)
        await self.config.guild(guild).watched_appids.set(watched)

        # Reference counting: only purge master data once nobody watches it.
        if not await self._watchers_for(appid_str):
            games = await self._load_games()
            if appid_str in games:
                del games[appid_str]
                await self._save_games(games)
            history = await self._load_history()
            if appid_str in history:
                del history[appid_str]
                await self._save_history(history)
        return True

    async def _confirm_denuvo_change(self, appid_str: str, expected_new_value: bool):
        try:
            await asyncio.sleep(120)
            appid = int(appid_str)

            recheck = await self._snapshot(appid)
            if recheck is None:
                return

            if recheck["denuvo"] != expected_new_value:
                print(f"[DenuvoWatch] {recheck['name']}: denuvo change did not persist, ignoring.")
                return

            async with self._check_lock:
                games = await self._load_games()
                current = games.get(appid_str)
                if current is None:
                    return

                old_denuvo = current.get("denuvo")
                if old_denuvo == expected_new_value:
                    return

                old_snapshot = dict(current)
                new_snapshot = dict(current)
                new_snapshot["denuvo"] = expected_new_value
                new_snapshot["name"] = recheck["name"]
                new_snapshot["header"] = recheck.get("header")

                change_type = "denuvo_removed" if (old_denuvo and not expected_new_value) else "denuvo_added"
                await self._dispatch_change(
                    appid_str,
                    build_denuvo_embed(appid, change_type, old_snapshot, new_snapshot),
                    denuvo_only=True,
                )

                games[appid_str]["denuvo"] = expected_new_value
                await self._save_games(games)
                print(f"[DenuvoWatch] {recheck['name']}: denuvo change confirmed -> {expected_new_value}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[DenuvoWatch][ERROR] confirm task for {appid_str} crashed: {e}")
        finally:
            self._pending_denuvo_confirms.pop(appid_str, None)

    async def _confirm_release(self, appid_str: str):
        """Re-verify a possible release after 2 minutes before announcing it,
        so a transient coming_soon flip on Steam's side can't cause a
        misfire or duplicate embeds."""
        try:
            await asyncio.sleep(120)
            appid = int(appid_str)

            recheck = await self._snapshot(appid)
            if recheck is None:
                return
            if recheck.get("coming_soon"):
                print(f"[DenuvoWatch] {recheck['name']}: release did not persist, ignoring.")
                return

            async with self._check_lock:
                games = await self._load_games()
                current = games.get(appid_str)
                if not current or not current.get("coming_soon"):
                    return  # removed, or already handled

                exact_ts = exact_release_ts(current)
                if exact_ts and time.time() < exact_ts:
                    print(f"[DenuvoWatch] {recheck['name']}: Steam says released but release_ts "
                          f"is still ahead — not announcing yet.")
                    return

                old_snapshot = dict(current)   # still holds release_ts for "Expected Date"
                new_snapshot = dict(current)
                new_snapshot.update(
                    name=recheck["name"],
                    denuvo=recheck["denuvo"],
                    header=recheck.get("header") or current.get("header"),
                    build_id=recheck.get("build_id") or current.get("build_id"),
                )
                await self._dispatch_change(
                    appid_str, build_release_embed(appid, old_snapshot, new_snapshot)
                )

                for key in ("coming_soon", "release_ts", "release_precision", "release_label",
                            "advance_access_ts", "reminded_for", "release_notify_at"):
                    current.pop(key, None)
                current["released"] = True
                await self._save_games(games)
                print(f"[INFO] {recheck['name']} release confirmed and announced.")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[DenuvoWatch][ERROR] release confirm for {appid_str} crashed: {e}")
        finally:
            self._pending_release_confirms.pop(appid_str, None)

    async def _fire_due_releases(self) -> bool:
        """No-API check: announce games whose armed release time has arrived."""
        async with self._check_lock:
            games = await self._load_games()
            now_ts = int(time.time())
            fired = False
            for appid_str, info in games.items():
                notify_at = info.get("release_notify_at")
                if not notify_at:
                    continue
                rts = exact_release_ts(info)
                if not rts:
                    info.pop("release_notify_at", None)
                    fired = True
                    continue
                if now_ts < notify_at or now_ts < rts:
                    continue
                if appid_str in self._pending_release_confirms:
                    continue

                await self._dispatch_change(
                    appid_str,
                    build_release_embed(int(appid_str), dict(info), dict(info)),
                )
                for key in ("coming_soon", "release_ts", "release_precision", "release_label",
                            "advance_access_ts", "reminded_for", "release_notify_at"):
                    info.pop(key, None)
                info["released"] = True
                fired = True
                print(f"[INFO] {info.get('name', appid_str)}: release announced on schedule.")
            if fired:
                await self._save_games(games)
            return fired

    @tasks.loop(minutes=1)
    async def release_clock_loop(self):
        try:
            await self._fire_due_releases()
        except Exception as e:
            print(f"[DenuvoWatch][ERROR] release clock crashed: {e}")

    # ── background check ─────────────────────────────────────────────────
    async def check_games_internal(self, full_refresh: bool = False, scope=None, appids=None) -> bool:
        """Serialised entry point so overlapping scans can't double-notify
        or overwrite each other's saves."""
        async with self._check_lock:
            return await self._check_games_locked(full_refresh=full_refresh, scope=scope, appids=appids)

    async def _check_games_locked(self, full_refresh: bool = False, scope=None, appids=None) -> bool:
        """Scan watched games and fan out notifications.

        `scope=None` scans every game in the master store (background loop).
        `scope=<guild>` scans only the appids that guild watches (dforcecheck).
        `appids=[...]` scans just those apps (PICS changelist hits).
        Detected changes are always dispatched to *all* guilds watching the
        affected appid, regardless of scope.
        """
        changes = False
        if not self.steam.connected:
            await self.steam.health()
        if not self.steam.connected:
            print(f"[DenuvoWatch] Sidecar unavailable ({self.steam.last_error}) — skipping this check.")
            return False
        try:
            games = await self._load_games()
            if not games:
                return False

            if appids is not None:
                target_ids = [str(a) for a in appids if str(a) in games]
            elif scope is not None:
                watched = set(await self.config.guild(scope).watched_appids())
                target_ids = [a for a in games if a in watched]
            else:
                target_ids = list(games.keys())

            if not target_ids:
                return False

            print(f"[{datetime.now().strftime('%H:%M:%S')}] Checking {len(target_ids)} games…")

            # One PICS request covers every app in scope (plus their sub-DLCs),
            # instead of one HTTP call per game as before.
            rules = await self._get_depot_rules()
            wanted = [int(a) for a in target_ids]
            for a in target_ids:
                wanted += [int(x) for x in rules["subdlc_appids"].get(a, [])]
            appinfos = await self._appinfo_many(wanted)
            if not appinfos:
                print("[DenuvoWatch] PICS returned nothing — skipping this check.")
                return False

            async def check_single(i, appid_str):
                await asyncio.sleep(i * 0.05)
                new = await self._run_in_pool(
                    build_snapshot, int(appid_str), appinfos.get(int(appid_str), {})
                )
                return appid_str, new

            raw = await asyncio.gather(
                *[check_single(i, a) for i, a in enumerate(target_ids)],
                return_exceptions=True,
            )
            results = [r for r in raw if isinstance(r, tuple)]
            changed_appids = set()
            fc_backfill_targets: list[tuple[str, dict]] = []

            for appid_str, new in results:
                if new is None:
                    continue
                old = games[appid_str]
                appid = int(appid_str)

                # Steam's appdetails can briefly flip back to coming_soon=True after
                # launch (stale cache). A released game never un-releases, so ignore it.
                if new.get("coming_soon") and old.get("released"):
                    print(f"[INFO] {new['name']}: ignoring stale coming_soon=True (already released).")
                    new["coming_soon"] = False
                    new["release_ts"] = None
                    new["release_precision"] = None

                # Denuvo change — don't notify immediately, confirm with a
                # targeted re-check in 2 minutes to filter out flakiness/outages
                if appid_str in self._pending_denuvo_confirms:
                    pass
                elif old.get("denuvo") != new["denuvo"]:
                    task = asyncio.create_task(self._confirm_denuvo_change(appid_str, new["denuvo"]))
                    self._pending_denuvo_confirms[appid_str] = task
                    print(f"[DenuvoWatch] {new['name']}: possible denuvo change "
                          f"({old.get('denuvo')} -> {new['denuvo']}), confirming in 2 min…")

                flipped = bool(old.get("coming_soon")) and not new.get("coming_soon")
                rts = exact_release_ts(old) if flipped else None
                awaiting_clock = bool(rts) and time.time() < rts
                armed = bool(old.get("release_notify_at"))  # 24h countdown running

                if flipped and not armed and not awaiting_clock and appid_str not in self._pending_release_confirms:
                    self._pending_release_confirms[appid_str] = asyncio.create_task(
                        self._confirm_release(appid_str)
                    )
                    print(f"[DenuvoWatch] {new['name']}: possible release, confirming in 2 min…")

                # Build ID change
                old_build = old.get("build_id")
                new_build = new.get("build_id")
                build_actually_changed = False 
                if old_build and new_build and old_build != new_build:
                    changed_appids.add(appid_str)
                    _, _, new_manifests, new_depot_sizes = parse_depots(
                        appid, appinfos.get(appid, {}), appinfos, rules=rules
                    )
                    old_manifests = old.get("manifests", {})
                    if new_manifests != old_manifests:
                        build_actually_changed = True
                        old_total_bytes = sum(old.get("depot_sizes", {}).values())
                        new_total_bytes = sum(new_depot_sizes.values()) if new_depot_sizes else 0
                        new["old_build_size_bytes"] = old_total_bytes
                        new["new_build_size_bytes"] = new_total_bytes

                        # Auto-add any missing depot keys from the private
                        # SabbyCore cog before decrypting changed manifests.
                        changed_depots = [
                            depot_id
                            for depot_id, new_manifest_id in new_manifests.items()
                            if new_manifest_id
                            and old_manifests.get(depot_id) != new_manifest_id
                        ]
                        if changed_depots:
                            try:
                                key_sync = await self._sync_depot_keys(appid, changed_depots)
                                if key_sync.get("saved"):
                                    print(
                                        f"[DenuvoWatch] {new['name']}: auto-added "
                                        f"{key_sync['saved']} depot key(s) via "
                                        f"{key_sync.get('source') or 'SabbyCore'}"
                                    )
                                elif key_sync.get("error"):
                                    print(
                                        f"[DenuvoWatch][INFO] {new['name']}: depot key "
                                        f"auto-fetch skipped ({key_sync['error']})"
                                    )
                            except Exception as e:
                                print(
                                    f"[DenuvoWatch][WARN] depot key sync for {appid} "
                                    f"failed: {redact_secrets(e)}"
                                )

                        # Exact file changes: download the old and new manifest
                        # of every changed depot and diff them file by file.
                        try:
                            diffs = await self.steam.diff_depots(
                                appid,
                                old_manifests,
                                new_manifests,
                                depot_sizes=new_depot_sizes,
                            )
                        except Exception as e:
                            print(f"[DenuvoWatch][WARN] file diff for {appid} failed: {e}")
                            diffs = []
                        new["file_diffs"] = diffs

                        await self._dispatch_change(
                            appid_str,
                            build_depot_embed(appid, old_build, new_build, new),
                            mention=True,
                            attachments=(
                                []
                                if sf.files_fit_in_embed(diffs)
                                else sf.changelist_attachments(
                                    appid, new_build, diffs, new.get("name", ""),
                                    previous_build_id=old_build,
                                )
                            ),
                        )
                        changes = True

                        new_file_counts = dict(old.get("depot_file_counts", {}))
                        for d in diffs:
                            if not d.get("error") and isinstance(d.get("file_count"), int):
                                new_file_counts[str(d["depot_id"])] = d["file_count"]
                        missing_fc = {
                            did: mid
                            for did, mid in new_manifests.items()
                            if did not in new_file_counts or old_manifests.get(did) != mid
                        }
                        # Avoid re-fetching depots already counted by diffs
                        for d in diffs:
                            if not d.get("error") and isinstance(d.get("file_count"), int):
                                missing_fc.pop(str(d["depot_id"]), None)
                        if missing_fc:
                            try:
                                new_file_counts.update(await self.steam.file_counts(missing_fc))
                            except Exception as e:
                                print(f"[DenuvoWatch][WARN] file counts for {appid} failed: {e}")
                        new_file_counts = {did: fc for did, fc in new_file_counts.items() if did in new_manifests}

                        history = await self._load_history()
                        game_history = history.setdefault(appid_str, {})
                        if old_build and old.get("manifests"):
                            last_entry = next(iter(reversed(game_history.values())), None)
                            old_manifests_changed = (
                                last_entry is None or
                                last_entry.get("manifests") != old["manifests"]
                            )
                            if old_manifests_changed:
                                game_history[old_build] = {
                                    "manifests": old["manifests"],
                                    "depot_sizes": old.get("depot_sizes", {}),
                                    "depot_file_counts": old.get("depot_file_counts", {}),
                                }
                        if len(game_history) > 3:
                            oldest = list(game_history.keys())[0]
                            del game_history[oldest]
                        await self._save_history(history)
                        games[appid_str]["manifests"] = new_manifests
                        games[appid_str]["depot_sizes"] = new_depot_sizes
                        games[appid_str]["depot_file_counts"] = new_file_counts
                        games[appid_str]["depot_download_sizes"] = parse_depot_download_sizes(
                            appid, appinfos.get(appid, {}), new_manifests.keys(), appinfos, rules=rules
                        )
                    else:
                        print(f"[INFO] {new['name']}: buildid {old_build} → {new_build} but no tracked depot changed (likely non-windows push) — ignoring.")
                elif full_refresh:
                    existing_manifests = old.get("manifests", {})
                    existing_fc = old.get("depot_file_counts", {})
                    missing_fc = {
                        did: mid for did, mid in existing_manifests.items()
                        if did not in existing_fc
                    }
                    if missing_fc:
                        fc_backfill_targets.append((appid_str, missing_fc))

                update_fields = {
                    "name": new["name"],
                }
                if new.get("header"):
                    update_fields["header"] = new["header"]
                if appid_str not in self._pending_denuvo_confirms:
                    update_fields["denuvo"] = new["denuvo"]
                if build_actually_changed or not old_build:
                    update_fields["build_id"] = new["build_id"]
                    update_fields["build_time"] = new.get("build_time")
                elif not old.get("build_time") and new.get("build_time") and new_build == old_build:
                    update_fields["build_time"] = new["build_time"]
                games[appid_str].update(update_fields)

                if new.get("coming_soon"):
                    games[appid_str]["coming_soon"] = True
                    if new.get("release_ts"):
                        games[appid_str]["release_ts"] = new["release_ts"]
                    if new.get("release_precision"):
                        games[appid_str]["release_precision"] = new["release_precision"]
                    # Rough label only while there's no exact date
                    if exact_release_ts(games[appid_str]):
                        games[appid_str].pop("release_label", None)
                    elif new.get("release_label"):
                        games[appid_str]["release_label"] = new["release_label"]
                elif appid_str in self._pending_release_confirms or awaiting_clock or armed:
                    pass  # keep coming_soon/release data until the confirm task / release time decides
                else:
                    games[appid_str]["released"] = True
                    dropped = False
                    for key in ("coming_soon", "release_ts", "release_precision", "release_label", "advance_access_ts", "reminded_for", "release_notify_at"):
                        if key in games[appid_str]:
                            games[appid_str].pop(key)
                            dropped = True
                    if dropped:
                        print(f"[INFO] {new['name']} has released, cleared coming_soon + release data.")

            # Advanced access start: notify once, then drop the value
            now_ts = int(time.time())
            for appid_str in target_ids:
                info = games.get(appid_str)
                aa_ts = info.get("advance_access_ts") if info else None
                if aa_ts and now_ts >= aa_ts and appid_str not in self._pending_release_confirms:
                    await self._dispatch_change(
                        appid_str,
                        build_advance_access_embed(int(appid_str), info),
                        # mention=True,  # uncomment to ping the notify role/user
                    )
                    info.pop("advance_access_ts", None)
                    changes = True
                    print(f"[INFO] {info.get('name', appid_str)} advanced access has started.")

            # Release reminder: once per release_ts, within 24h of an exact release time.
            # (Re-arms automatically if Steam moves the date.)
            for appid_str in target_ids:
                info = games.get(appid_str)
                if (
                    not info
                    or not info.get("coming_soon")
                    or appid_str in self._pending_release_confirms
                ):
                    continue
                rts = exact_release_ts(info)
                if (
                    rts
                    and rts - REMINDER_WINDOW <= now_ts < rts
                    and info.get("reminded_for") != rts
                ):
                    await self._dispatch_change(
                        appid_str,
                        build_release_reminder_embed(int(appid_str), info),
                        mention=False,
                    )
                    info["reminded_for"] = rts
                    info["release_notify_at"] = min(now_ts + REMINDER_WINDOW, rts)
                    changes = True
                    print(f"[INFO] {info.get('name', appid_str)}: sent 24h release reminder.")

            # Full refresh for unchanged games (within scope)
            if full_refresh:
                refresh_targets = [a for a in target_ids if a not in changed_appids]

                # The appinfo for every target is already in hand from the one
                # PICS request above, so this is pure parsing — no extra calls.
                refresh_results = [
                    (a, *parse_depots(int(a), appinfos.get(int(a), {}), appinfos, rules=rules)[2:])
                    for a in refresh_targets
                ]

                for appid_str, manifests, depot_sizes in refresh_results:
                    if manifests:
                        games[appid_str]["manifests"] = manifests
                    if depot_sizes:
                        games[appid_str]["depot_sizes"] = depot_sizes
                    if manifests or depot_sizes:
                        aid = int(appid_str)
                        dl_sizes = parse_depot_download_sizes(
                            aid, appinfos.get(aid, {}), (manifests or depot_sizes).keys(), appinfos, rules=rules
                        )
                        if dl_sizes:
                            games[appid_str]["depot_download_sizes"] = dl_sizes

                aa_targets = [
                    a for a in target_ids
                    if games[a].get("coming_soon") and not games[a].get("advance_access_ts")
                ]

                async def aa_single(appid_str):
                    ts = await self._run_in_pool(fetch_advance_access, int(appid_str))
                    return appid_str, ts

                aa_results = await asyncio.gather(*[aa_single(a) for a in aa_targets])
                for appid_str, ts in aa_results:
                    if ts:
                        games[appid_str]["advance_access_ts"] = ts
                        print(f"[INFO] {games[appid_str].get('name', appid_str)}: advanced access set to {ts}.")

                if fc_backfill_targets:
                    fc_sem = asyncio.Semaphore(6)

                    async def _fc_one(aid: str, missing: dict):
                        async with fc_sem:
                            try:
                                return aid, await self.steam.file_counts(missing)
                            except Exception as e:
                                print(f"[DenuvoWatch][WARN] file counts backfill for {aid} failed: {e}")
                                return aid, {}

                    fc_results = await asyncio.gather(*[_fc_one(aid, missing) for aid, missing in fc_backfill_targets])
                    for aid, fetched_fc in fc_results:
                        if fetched_fc and aid in games:
                            merged_fc = dict(games[aid].get("depot_file_counts", {}))
                            merged_fc.update(fetched_fc)
                            games[aid]["depot_file_counts"] = merged_fc

            await self._save_games(games)
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Check complete.")

        except Exception as e:
            print(f"[DenuvoWatch][ERROR] check_games crashed: {e}")
            import traceback
            traceback.print_exc()

        return changes

    @tasks.loop(minutes=10)
    async def check_games_loop(self):
        await self.check_games_internal()

    # ── shared add logic ──────────────────────────────────────────────────
    async def _add_appid(self, guild, appid: int, send_func):
        appid_str = str(appid)
        watched = await self.config.guild(guild).watched_appids()
        games = await self._load_games()

        if appid_str in watched:
            name = games.get(appid_str, {}).get("name", f"AppID {appid_str}")
            await send_func(f"ℹ️ **{name}** is already on this server's watchlist.")
            return

        if len(watched) >= MAX_GAMES:
            await send_func(f"❌ This server's watchlist is full ({MAX_GAMES} games max).")
            return

        if appid_str in games:
            # Already tracked by another guild — just subscribe, no API call.
            entry = games[appid_str]
        else:
            snapshot = await self._snapshot(appid)
            if snapshot is None:
                await send_func(f"❌ Couldn't fetch data for AppID `{appid}`.")
                return

            _, _, manifests, depot_sizes = await self._depot_snapshot(appid)

            entry = {
                "name": snapshot["name"],
                "denuvo": snapshot["denuvo"],
                "build_id": snapshot["build_id"],
                "build_time": snapshot.get("build_time"),
                "header": snapshot.get("header"),
            }
            if snapshot.get("coming_soon"):
                entry["coming_soon"] = True
                if snapshot.get("release_ts"):
                    entry["release_ts"] = snapshot["release_ts"]
                if snapshot.get("release_precision"):
                    entry["release_precision"] = snapshot["release_precision"]
                if snapshot.get("release_label") and not exact_release_ts(entry):
                    entry["release_label"] = snapshot["release_label"]
                aa_ts = await self._run_in_pool(fetch_advance_access, appid)
                if aa_ts:
                    entry["advance_access_ts"] = aa_ts
            else:
                entry["released"] = True
            entry["manifests"] = manifests
            entry["depot_sizes"] = depot_sizes
            if manifests and self.steam.connected:
                try:
                    entry["depot_file_counts"] = await self.steam.file_counts(manifests)
                except Exception:
                    entry["depot_file_counts"] = {}
            else:
                entry["depot_file_counts"] = {}

            games[appid_str] = entry
            await self._save_games(games)

        watched.append(appid_str)
        await self.config.guild(guild).watched_appids.set(watched)

        embed = discord.Embed(
            title="✅ Added to Watchlist",
            description=f"**[{entry['name']}](https://store.steampowered.com/app/{appid}/)**",
            color=discord.Color.blurple()
        )
        if await self._denuvo_enabled(guild):
            embed.add_field(name="Denuvo", value="⚠️ Yes" if entry.get("denuvo") else "✅ No", inline=True)
        embed.add_field(name="Build ID", value=f"`{entry['build_id']}`" if entry.get("build_id") else "Unknown", inline=True)
        embed.add_field(name="Watchlist", value=f"{len(watched)}/{MAX_GAMES} games", inline=True)
        if entry.get("advance_access_ts"):
            embed.add_field(name="Advanced Access", value=f"<t:{entry['advance_access_ts']}:F>", inline=False)
        if entry.get("header"):
            embed.set_thumbnail(url=entry["header"])
        embed.set_footer(text=f"AppID {appid}")
        await send_func(embed=embed)

    async def _game_name_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list:
        guild = interaction.guild
        if guild is None:
            return []
        try:
            names = [info.get("name", "") for info in (await self._guild_games(guild)).values()]
        except Exception:
            return []  # never let autocomplete hang past Discord's ~3s window

        current_lower = current.lower()
        matches = [name for name in names if current_lower in name.lower()]
        return [
            discord.app_commands.Choice(name=name, value=name)
            for name in matches[:25]
        ]

    @staticmethod
    def dlc_depot_sizes(app_data: dict, global_depots: set[str] | None = None) -> dict[str, int]:
        """Depot sizes of one DLC app, from its PICS appinfo."""
        depot_sizes = {}
        blocked_depots = global_depots if global_depots is not None else GLOBAL_DEPOTS
        try:
            app_type = (app_data.get("common", {}) or {}).get("type", "").lower()
            if app_type != "dlc":
                return depot_sizes  # skip demos, base-game cross-refs, tools, etc.

            dlc_depots = depots_of(app_data)
            if not dlc_depots:
                return depot_sizes

            for depot_id, depot_info in dlc_depots.items():
                if not depot_id.isdigit() or not isinstance(depot_info, dict):
                    continue
                if depot_id in blocked_depots:
                    continue

                depot_oslist = depot_info.get("config", {}).get("oslist")
                if depot_oslist and not any(os_ in depot_oslist for os_ in OSLIST_FILTER):
                    continue

                manifest = depot_info.get("manifests", {}).get("public")
                size = 0
                if isinstance(manifest, dict):
                    size = int(manifest.get("size", 0))
                elif "maxsize" in depot_info:
                    try:
                        size = int(depot_info.get("maxsize", 0))
                    except (ValueError, TypeError):
                        pass

                if size > 0:
                    depot_sizes[depot_id] = size
        except Exception:
            pass

        return depot_sizes

    async def get_total_size_with_dlc(self, appid: int) -> tuple[int, dict[str, int]]:
        """Dynamic DLC size lookup used exclusively for ad-hoc / unwatched checks."""
        # 1. Base game depots (includes SUBDLC_APPIDS)
        _, _, _, base_depots = await self._depot_snapshot(appid)
        depot_sizes = dict(base_depots)

        # 2. Discover all DLC AppIDs (store page + PICS listofdlc)
        details = await self._run_in_pool(fetch_app_details, appid)
        base_info = (await self._appinfo_many([appid])).get(int(appid), {})
        store_dlc_ids = {int(x) for x in (details or {}).get("dlc", []) if str(x).isdigit()}
        all_dlc_ids = store_dlc_ids | set(dlc_appids_from_pics(base_info))

        # 3. One PICS request for every DLC, instead of one HTTP call each
        if all_dlc_ids:
            rules = await self._get_depot_rules()
            blocked_depots = set(rules["global_depots"])
            dlc_infos = await self._appinfo_many(sorted(all_dlc_ids))
            for dlc_info in dlc_infos.values():
                depot_sizes.update(self.dlc_depot_sizes(dlc_info, global_depots=blocked_depots))

        total_bytes = sum(depot_sizes.values())
        return total_bytes, depot_sizes

    # ── command group (denuvowatch) ───────────────────────────────────────

    @commands.hybrid_command(name="dadd")
    @discord.app_commands.describe(query="Game name or Steam AppID")
    @owner_only()
    async def dadd(self, ctx: commands.Context, *, query: str):
        """Add a game to this server's watchlist by name or AppID."""
        if not await self._require_guild(ctx):
            return
        if await self._block_if_mirrored(ctx):
            return
        query = query.strip("\"' \t\r\n")
        async with ctx.typing():
            if query.isdigit():
                appid = int(query)
                snapshot = await self._snapshot(appid)
                if snapshot is None:
                    await ctx.send(f"❌ Couldn't find a game with AppID `{appid}`.")
                    return
                candidates = [{"appid": appid, "name": snapshot["name"]}]
            else:
                raw_candidates = await self._run_in_pool(search_steam, query)
                raw_candidates = raw_candidates[:10]
                if not raw_candidates:
                    await ctx.send("❌ No results found on Steam.")
                    return

                if len(raw_candidates) == 1:
                    candidates = raw_candidates
                else:
                    candidates = []
                    for c in raw_candidates:
                        details = await self._run_in_pool(fetch_app_details, c["appid"])
                        if details.get("type") == "game":
                            candidates.append(c)
                        if len(candidates) >= 5:
                            break
                    if not candidates:
                        await ctx.send("❌ No games found (all results were DLC/other).")
                        return

                    query_norm = normalize_game_name(query)
                    exact = [c for c in candidates if normalize_game_name(c["name"]) == query_norm]
                    if exact:
                        candidates = [exact[0]]
                    else:
                        starts = [c for c in candidates if normalize_game_name(c["name"]).startswith(query_norm)]
                        if starts:
                            candidates = [starts[0]]

        if len(candidates) == 1:
            await self._add_appid(ctx.guild, candidates[0]["appid"], ctx.send)
            return

        options = [
            discord.SelectOption(label=c["name"][:100], value=str(c["appid"]))
            for c in candidates
        ]
        select = discord.ui.Select(placeholder="Choose a game…", options=options)

        async def select_callback(inter: discord.Interaction):
            await inter.response.defer(thinking=True)
            await self._add_appid(inter.guild, int(select.values[0]), inter.followup.send)

        select.callback = select_callback
        view = discord.ui.View(timeout=60)
        view.add_item(select)
        await ctx.send("Multiple results found — pick one:", view=view)

    @dadd.autocomplete("query")
    async def dadd_query_autocomplete(self, interaction: discord.Interaction, current: str):
        current = current.strip()
        # Need at least 3 chars before hitting Steam, so it does not fetch on
        # every keystroke. Digits are treated as a raw AppID — no search.
        if len(current) < 3 or current.isdigit():
            return []

        key = current.lower()
        now = time.monotonic()
        cached = self._dadd_search_cache.get(key)
        if cached and (now - cached[0]) < self._dadd_search_cache_ttl:
            results = cached[1]
        else:
            try:
                results = await asyncio.wait_for(
                    self._run_in_pool(search_steam, current), timeout=2.5
                )
            except Exception:
                return []  # never let autocomplete hang past Discord's ~3s window
            self._dadd_search_cache[key] = (now, results)

        # Value is the AppID string, so picking a choice routes dadd straight
        # into its isdigit() branch and skips a second Steam search.
        return [
            discord.app_commands.Choice(name=r["name"][:100], value=str(r["appid"]))
            for r in results[:25]
        ]

    @commands.hybrid_command(name="dremove")
    @owner_only()
    @discord.app_commands.describe(query="Game name or AppID")
    async def dremove(self, ctx: commands.Context, *, query: str):
        """Remove a game from this server's watchlist."""
        if not await self._require_guild(ctx):
            return
        if await self._block_if_mirrored(ctx):
            return
        games = await self._guild_games(ctx.guild)
        if not games:
            await ctx.send("📭 This server's watchlist is empty.", ephemeral=True)
            return

        query = query.strip("\"' \t\r\n")
        query_norm = normalize_game_name(query)

        # Exact normalized-name match first (covers autocomplete selections,
        # which supply the exact stored name, plus punctuation/trademark/roman
        # numeral differences like "elden ring 3" vs "ELDEN RING™ III")
        exact_matches = [
            (appid_str, info) for appid_str, info in games.items()
            if normalize_game_name(info["name"]) == query_norm
        ]
        if exact_matches:
            matches = exact_matches
        else:
            matches = []
            for appid_str, info in games.items():
                if query.isdigit() and appid_str == query:
                    matches = [(appid_str, info)]
                    break
                elif query_norm in normalize_game_name(info["name"]):
                    matches.append((appid_str, info))

            if not matches:
                await ctx.send(f"❌ No game matching `{query}` on this server's watchlist.", ephemeral=True)
                return

        if len(matches) == 1:
            appid_str, info = matches[0]
            await self._unwatch(ctx.guild, appid_str)
            await ctx.send(f"🗑️ Removed **{info['name']}** from this server's watchlist.", ephemeral=True)
            return

        options = [
            discord.SelectOption(label=info["name"][:100], value=appid_str)
            for appid_str, info in matches[:5]
        ]
        select = discord.ui.Select(placeholder="Which game to remove?", options=options)

        async def cb(inter: discord.Interaction):
            chosen_id = select.values[0]
            guild_games = await self._guild_games(inter.guild)
            name = guild_games.get(chosen_id, {}).get("name", chosen_id)
            await self._unwatch(inter.guild, chosen_id)
            await inter.response.send_message(f"🗑️ Removed **{name}** from this server's watchlist.", ephemeral=True)

        select.callback = cb
        view = discord.ui.View(timeout=60)
        view.add_item(select)
        await ctx.send("Multiple matches — choose one:", view=view, ephemeral=True)

    @dremove.autocomplete("query")
    async def dremove_query_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._game_name_autocomplete(interaction, current)

    @commands.hybrid_command(name="dlist")
    async def dlist(self, ctx: commands.Context):
        """Show all watched games and their status."""
        if not await self._require_guild(ctx):
            return
        games_dict = await self._guild_games(ctx.guild)
        if not games_dict:
            await ctx.send("📭 This server's watchlist is empty. Use `dadd` to add games.")
            return

        games = sorted(games_dict.items(), key=lambda x: x[1].get("name", "").lower())
        show_denuvo = await self._denuvo_enabled(ctx.guild)

        if len(games) <= 25:
            embed = discord.Embed(
                title=f"🎮 Steam Watchlist ({len(games)}/{MAX_GAMES})",
                color=discord.Color.blurple()
            )
            lines = []
            for appid_str, info in games:
                icon = ("⚠️" if info.get("denuvo") else "✅") if show_denuvo else "🎮"
                build = f" • build `{info['build_id']}`" if info.get("build_id") and not info.get("coming_soon") else ""
                lines.append(f"{icon} **{info['name']}** `{appid_str}`{build}")
            embed.description = "\n".join(lines)
            if show_denuvo:
                embed.set_footer(text="⚠️ = has Denuvo    ✅ = no Denuvo")
            await ctx.send(embed=embed)
            return

        view = ListView(ctx, games, discord.Color.blurple(), show_denuvo=show_denuvo)
        msg = await ctx.send(embed=view.build_embed(), view=view)
        view.message = msg

    @commands.hybrid_command(name="dcheck")
    @discord.app_commands.describe(
        query="Game name or AppID",
        item_type="Type of Steam item to search for (default: game)"
    )
    async def dcheck(
        self,
        ctx: commands.Context,
        query: str,
        item_type: Literal["game", "dlc", "demo"] = "game"
    ):
        """Instantly check a game's (or other Steam item type's) current status."""
        query = query.strip("\"' \t\r\n")
        async with ctx.typing():
            games = await self._load_games()

            appid = None
            if query.isdigit():
                appid = int(query)
            else:
                if item_type == "game":
                    query_norm = normalize_game_name(query)
                    for appid_str, info in games.items():
                        if query_norm in normalize_game_name(info["name"]):
                            appid = int(appid_str)
                            break
                if appid is None:
                    appid = await resolve_best_game_match(query, item_type, runner=self._run_in_pool)

            if appid is None:
                await ctx.send(f"❌ Couldn't resolve `{query}` to a Steam {item_type}.")
                return

            in_watchlist = str(appid) in games
            stored = games.get(str(appid), {})

            if not in_watchlist and not await self._can_check_unlisted(ctx.author):
                await ctx.send("❌ You don't have permission to check games that aren't on the watchlist.")
                return

            if in_watchlist:
                snapshot = {
                    "name": stored.get("name", f"AppID {appid}"),
                    "denuvo": stored.get("denuvo", False),
                    "header": stored.get("header", ""),
                    "build_id": stored.get("build_id"),
                    "build_time": stored.get("build_time"),
                    "coming_soon": stored.get("coming_soon", False),
                    "release_ts": stored.get("release_ts"),
                    "release_precision": stored.get("release_precision"),
                    "release_label": stored.get("release_label"),
                    "advance_access_ts": stored.get("advance_access_ts"),
                }
            else:
                snapshot = await self._snapshot(appid)
                if snapshot is None:
                    await ctx.send(f"❌ Couldn't fetch data for AppID `{appid}`.")
                    return
                if snapshot.get("coming_soon"):
                    snapshot["advance_access_ts"] = await self._run_in_pool(fetch_advance_access, appid)

            depot_sizes = stored.get("depot_sizes", {})
            depot_download_sizes = stored.get("depot_download_sizes", {})
            if not depot_sizes:
                _, depot_sizes = await self.get_total_size_with_dlc(appid)
            if depot_sizes and not depot_download_sizes and self.steam.connected:
                try:
                    rules = await self._get_depot_rules()
                    subdlc = [int(d) for d in rules.get("subdlc_appids", {}).get(str(appid), []) if str(d).isdigit()]
                    infos = await self._appinfo_many([appid, *subdlc])
                    depot_download_sizes = parse_depot_download_sizes(
                        appid, infos.get(appid, {}), depot_sizes.keys(), infos, rules=rules
                    )
                    if in_watchlist and depot_download_sizes:
                        games[str(appid)]["depot_download_sizes"] = depot_download_sizes
                        await self._save_games(games)
                except Exception:
                    pass

        embed = discord.Embed(
            title=f"🔍 {snapshot['name']}",
            url=f"https://store.steampowered.com/app/{appid}/",
            color=discord.Color.blurple()
        )

        is_coming_soon = snapshot.get("coming_soon")
        if await self._denuvo_enabled(ctx.guild):
            embed.add_field(name="Denuvo", value="⚠️ Yes" if snapshot["denuvo"] else "✅ No", inline=True)
        if not is_coming_soon:
            embed.add_field(name="Build ID", value=f"`{snapshot['build_id']}`" if snapshot["build_id"] else "Unknown", inline=True)
        embed.add_field(name="Watchlist", value="👁️ Watching" if in_watchlist else "➕ Use `dadd`", inline=True)
        if depot_sizes:
            total = sum(depot_sizes.values())
            dl_total = sum(depot_download_sizes.get(did, 0) for did in depot_sizes)
            size_text = (
                f"{format_size(dl_total)} ({format_size(total)})"
                if dl_total > 0
                else format_size(total)
            )
            embed.add_field(name="Build Size", value=size_text, inline=True)
        if not is_coming_soon and snapshot.get("build_time"):
            embed.add_field(name="Build Pushed", value=f"<t:{snapshot['build_time']}:R>", inline=True)

        if is_coming_soon:
            aa = snapshot.get("advance_access_ts")
            if aa:
                embed.add_field(name="Advanced Access", value=f"<t:{aa}:F>", inline=True)
            release_field = release_display(snapshot) or "Coming soon / TBA"
            embed.add_field(name="Release Date", value=release_field, inline=True)
        if snapshot.get("header"):
            embed.set_thumbnail(url=snapshot["header"])
        embed.set_footer(text=f"AppID {appid}")
        embed.timestamp = datetime.now(timezone.utc)
        await ctx.send(embed=embed)

    async def _steam_game_autocomplete(self, interaction: discord.Interaction, current: str):
        current = current.strip()
        choices = []
        seen = set()

        # 1) Watchlist matches first (value = stored name, as before)
        guild = interaction.guild
        if guild is not None:
            try:
                guild_games = await self._guild_games(guild)
            except Exception:
                guild_games = {}
            cl_norm = normalize_game_name(current)
            for appid_str, info in guild_games.items():
                name = info.get("name", "")
                if not cl_norm or cl_norm in normalize_game_name(name):
                    choices.append(discord.app_commands.Choice(name=name[:100], value=name[:100]))
                    seen.add(appid_str)

        # 2) Steam search for unwatched games, only for permitted users
        if (
            len(choices) < 25
            and len(current) >= 3
            and not current.isdigit()
            and await self._can_check_unlisted(interaction.user)
        ):
            key = current.lower()
            now = time.monotonic()
            cached = self._dadd_search_cache.get(key)
            if cached and (now - cached[0]) < self._dadd_search_cache_ttl:
                results = cached[1]
            else:
                try:
                    results = await asyncio.wait_for(
                        self._run_in_pool(search_steam, current), timeout=2.5
                    )
                    self._dadd_search_cache[key] = (now, results)
                except Exception:
                    results = []
            for r in results:
                if str(r["appid"]) in seen:
                    continue
                choices.append(
                    discord.app_commands.Choice(name=r["name"][:100], value=str(r["appid"]))
                )
                if len(choices) >= 25:
                    break

        return choices[:25]

    @dcheck.autocomplete("query")
    async def dcheck_query_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._steam_game_autocomplete(interaction, current)

    @commands.hybrid_command(name="dforcecheck")
    @owner_only()
    async def dforcecheck(self, ctx: commands.Context):
        """Manually trigger a full scan of this server's watchlist."""
        if not await self._require_guild(ctx):
            return
        if await self._block_if_mirrored(ctx):
            return
        await ctx.send("🔄 Running check for this server's watchlist…", ephemeral=True)
        changes = await self.check_games_internal(full_refresh=True, scope=ctx.guild)
        if not changes:
            await ctx.send("✅ Check complete — no changes detected.", ephemeral=True)

    @commands.hybrid_command(name="dupcoming")
    async def dupcoming(self, ctx: commands.Context):
        """Show all upcoming (unreleased) games in this server's watchlist."""
        if not await self._require_guild(ctx):
            return
        games = await self._guild_games(ctx.guild)

        upcoming = [
            (appid_str, info) for appid_str, info in games.items()
            if info.get("coming_soon")
        ]

        if not upcoming:
            await ctx.send("📭 No upcoming games on this server's watchlist right now.")
            return

        def sort_key(item):
            _, info = item
            ts = exact_release_ts(info)
            base = float(ts) if ts else label_sort_ts(info.get("release_label"))
            aa = info.get("advance_access_ts")
            if aa:
                base = min(base, float(aa)) if base is not None else float(aa)
            return (0, base) if base is not None else (1, float("inf"))

        upcoming.sort(key=sort_key)

        embed = discord.Embed(
            title=f"🚀 Upcoming Games ({len(upcoming)})",
            color=discord.Color.gold()
        )
        lines = []
        for appid_str, info in upcoming:
            ts = exact_release_ts(info)
            date = f"<t:{ts}:f>" if ts else (info.get("release_label") or "Date TBA")
            line = f"**{info['name']}** `{appid_str}` — {date}"
            aa = info.get("advance_access_ts")
            if aa:
                line += f"\n> ✈️ Advanced access: <t:{aa}:f>"
            lines.append(line)
        embed.description = "\n".join(lines)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="ddepots")
    @discord.app_commands.describe(
        query="Game name or AppID",
        index="Which build: 0=current (default), 1=previous, 2=two builds ago, 3=three builds ago",
        show_manifests="Also show manifest IDs (default: False)"
    )
    async def ddepots(self, ctx: commands.Context, query: str, index: int = 0, show_manifests: bool = False):
        """Show depot info for a game (watchlisted or unlisted)."""
        if not await self._require_guild(ctx):
            return
        await ctx.defer()
        query = query.strip("\"' \t\r\n")
        guild_games = await self._guild_games(ctx.guild)
        all_games = await self._load_games()

        appid = None
        if query.isdigit():
            appid = int(query)
        else:
            query_norm = normalize_game_name(query)
            for appid_str, info in guild_games.items():
                if query_norm in normalize_game_name(info["name"]):
                    appid = int(appid_str)
                    break
            if appid is None:
                for appid_str, info in all_games.items():
                    if query_norm in normalize_game_name(info["name"]):
                        appid = int(appid_str)
                        break
            if appid is None:
                appid = await resolve_best_game_match(query, "game", runner=self._run_in_pool)

        if appid is None:
            await ctx.send(f"❌ Couldn't resolve `{query}` to a Steam game.")
            return

        in_watchlist = str(appid) in guild_games or str(appid) in all_games
        if not in_watchlist and not await self._can_check_unlisted(ctx.author):
            await ctx.send("❌ You don't have permission to check games that aren't on the watchlist.")
            return

        if index < 0 or index > 3:
            await ctx.send("❌ Index must be 0 (current), 1, 2, or 3.")
            return

        info = guild_games.get(str(appid)) or all_games.get(str(appid))
        if not info:
            if index > 0:
                await ctx.send("❌ Previous build history is only recorded for watchlisted games (`index=0` works for unlisted games).")
                return
            rules = await self._get_depot_rules()
            subdlc = [int(d) for d in rules.get("subdlc_appids", {}).get(str(appid), []) if str(d).isdigit()]
            appinfos = await self._appinfo_many([appid, *subdlc])
            appinfo = appinfos.get(appid, {})
            if not appinfo:
                await ctx.send(f"❌ Couldn't fetch PICS depot data for AppID `{appid}`.")
                return
            build_id, _, manifests, depot_sizes = parse_depots(appid, appinfo, appinfos, rules=rules)
            if not manifests and not depot_sizes:
                await ctx.send(f"No tracked Windows depots found for AppID `{appid}`.")
                return
            game_name = (appinfo.get("common") or {}).get("name") or f"AppID {appid}"
            info = {"name": game_name}
            depot_file_counts = {}
            if self.steam.connected:
                try:
                    depot_file_counts = await self.steam.file_counts(manifests)
                except Exception:
                    pass
            label = f"Current (build `{build_id or 'unknown'}`)"
        elif index == 0:
            manifests = info.get("manifests", {})
            depot_sizes = info.get("depot_sizes", {})
            depot_file_counts = dict(info.get("depot_file_counts", {}))
            build_id = info.get("build_id", "unknown")
            label = f"Current (build `{build_id}`)"
            if not manifests and not depot_sizes:
                await ctx.send("No depot data recorded yet — run `dforcecheck` to populate.")
                return
            missing_fc = {did: mid for did, mid in manifests.items() if did not in depot_file_counts}
            if missing_fc and self.steam.connected:
                try:
                    fetched_fc = await self.steam.file_counts(missing_fc)
                    if fetched_fc:
                        depot_file_counts.update(fetched_fc)
                        if str(appid) in all_games:
                            all_games[str(appid)]["depot_file_counts"] = depot_file_counts
                            await self._save_games(all_games)
                except Exception:
                    pass
        else:
            history = await self._load_history()
            game_history = history.get(str(appid), {})
            history_entries = list(reversed(list(game_history.items())))
            if index > len(history_entries):
                await ctx.send(f"❌ Only {len(history_entries)} previous build(s) recorded so far.")
                return
            build_id, entry = history_entries[index - 1]
            manifests = entry["manifests"]
            depot_sizes = entry.get("depot_sizes", {})
            depot_file_counts = dict(entry.get("depot_file_counts", {}))
            label = f"Previous {index} (build `{build_id}`)"
            missing_fc = {did: mid for did, mid in manifests.items() if did not in depot_file_counts}
            if missing_fc and self.steam.connected:
                try:
                    fetched_fc = await self.steam.file_counts(missing_fc)
                    if fetched_fc:
                        depot_file_counts.update(fetched_fc)
                        entry["depot_file_counts"] = depot_file_counts
                        await self._save_history(history)
                except Exception:
                    pass

        all_depots = set(list(manifests.keys()) + list(depot_sizes.keys()))
        lines = []
        total = 0
        total_files = 0
        has_any_count = False
        for depot_id in sorted(all_depots):
            size_bytes = depot_sizes.get(depot_id, 0)
            size_str = format_size(size_bytes) if size_bytes > 0 else "unknown"
            manifest_str = f" → `{manifests[depot_id]}`" if show_manifests and depot_id in manifests else ""
            fc = depot_file_counts.get(depot_id)
            if isinstance(fc, int) and fc >= 0:
                count_str = f" ({fc:,} files)"
                total_files += fc
                has_any_count = True
            else:
                count_str = ""
            lines.append(f"Depot `{depot_id}` `{size_str}`{manifest_str}{count_str}")
            total += size_bytes

        total_files_str = f" ({total_files:,} files)" if has_any_count else ""
        lines.append(f"\n**Total: `{format_size(total)}`{total_files_str}**")

        embed = discord.Embed(
            title=f"📦 Depot Info — {info['name']}",
            url=f"https://steamdb.info/app/{appid}/depots/",
            color=discord.Color.blue()
        )
        embed.add_field(name=label, value="\n".join(lines)[:1024], inline=False)
        embed.set_footer(text=f"AppID {appid} • 0=current, 1-3=previous builds")
        embed.timestamp = datetime.now(timezone.utc)
        await ctx.send(embed=embed)

    @ddepots.autocomplete("query")
    async def ddepots_query_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._steam_game_autocomplete(interaction, current)

    @commands.hybrid_command(name="dkeys")
    @discord.app_commands.describe(
        query="Game name or AppID (leave empty to list the whole watchlist)"
    )
    async def dkeys(self, ctx: commands.Context, *, query: Optional[str] = None):
        """Show depot-key coverage and where each key came from."""
        if not await self._require_guild(ctx):
            return
        games = await self._guild_games(ctx.guild)
        if not games:
            await ctx.send("📭 This server's watchlist is empty. Use `dadd` to add games.")
            return
        query = (query or "").strip("\"' \t\r\n")
        if not query:
            await self._dkeys_overview(ctx, games)
            return

        appid = None
        if query.isdigit() and query in games:
            appid = int(query)
        else:
            query_norm = normalize_game_name(query)
            for appid_str, info in games.items():
                if query_norm in normalize_game_name(info["name"]):
                    appid = int(appid_str)
                    break
        if appid is None:
            await ctx.send(f"❌ `{query}` not found in this server's watchlist.")
            return

        info = games[str(appid)]
        manifests = info.get("manifests", {})
        if not manifests:
            await ctx.send("No depot data recorded yet — run `dforcecheck` first.")
            return

        auto_note = ""
        async with ctx.typing():
            try:
                key_info = await self.steam.keys_info(manifests.keys())
            except Exception as e:
                await ctx.send(f"❌ Could not ask the sidecar about depot keys: `{e}`")
                return
            if not all(
                (key_info.get(str(d)) or {}).get("has_key", False) for d in manifests
            ):
                try:
                    sync = await self._sync_depot_keys(appid, manifests.keys())
                except Exception as e:
                    auto_note = f"⚠️ Auto-fetch failed: `{redact_secrets(e)}`"
                else:
                    if sync.get("saved"):
                        auto_note = (
                            f"✅ Auto-added {sync['saved']} key(s) via SabbyCore"
                            + (f" ({sync.get('source')})" if sync.get("source") else "")
                        )
                        try:
                            key_info = await self.steam.keys_info(manifests.keys())
                        except Exception:
                            pass
                    elif sync.get("error"):
                        auto_note = f"ℹ️ Auto-fetch: {sync['error']}"
            lines, have = [], 0
            source_counts: dict[str, int] = {}
            for depot_id in sorted(
                manifests, key=lambda d: -int(info.get("depot_sizes", {}).get(d, 0) or 0)
            ):
                entry = key_info.get(str(depot_id)) or {}
                has_key = bool(entry.get("has_key"))
                size = info.get("depot_sizes", {}).get(depot_id)
                size_str = f" • `{format_size(int(size))}`" if size else ""
                if has_key:
                    have += 1
                    group = key_source_group(entry.get("source"))
                    source_counts[group] = source_counts.get(group, 0) + 1
                    source_str = f" — via {key_source_label(entry.get('source'))}"
                else:
                    source_str = " — no key"
                lines.append(
                    f"{'🔓' if has_key else '🔒'} Depot `{depot_id}`{size_str}{source_str}"
                )

        embed = discord.Embed(
            title=f"🔑 Depot Keys — {info['name']}",
            description="\n".join(lines)[:4096],
            color=discord.Color.green() if have == len(manifests) else discord.Color.orange(),
        )
        embed.add_field(
            name="Keys Available",
            value=f"{have}/{len(manifests)} tracked depots",
            inline=True,
        )
        if source_counts:
            embed.add_field(
                name="Key Sources",
                value="\n".join(
                    f"{group}: `{count}`"
                    for group, count in sorted(
                        source_counts.items(), key=lambda item: (-item[1], item[0])
                    )
                )[:1024],
                inline=True,
            )
        if auto_note:
            embed.add_field(name="Auto-fetch", value=auto_note[:1024], inline=False)
        if have < len(manifests):
            embed.add_field(
                name="\u200b",
                value=(
                    "-# Depots without a key still get correct file counts and sizes, "
                    "but their paths show as `<encrypted:…>`. Keys are auto-fetched "
                    "from SabbyCore when available; the owner can also set one with "
                    "`denuvowatch depotkey add <depot_id> <64-hex key>`."
                ),
                inline=False,
            )
        embed.set_footer(text=f"AppID {appid} • DenuvoWatch")
        await ctx.send(embed=embed)

    async def _dkeys_overview(self, ctx: commands.Context, games: dict) -> None:
        """List depot-key coverage and key origins for every watched game."""
        depot_ids = sorted(
            {
                str(depot)
                for info in games.values()
                for depot in (info.get("manifests") or {})
                if str(depot).isdigit()
            }
        )
        async with ctx.typing():
            try:
                key_info = await self.steam.keys_info(depot_ids) if depot_ids else {}
            except Exception as e:
                await ctx.send(f"❌ Could not ask the sidecar about depot keys: `{e}`")
                return

        lines: list[str] = []
        with_any = 0
        with_data = 0
        complete = 0
        for appid_str, info in sorted(
            games.items(),
            key=lambda item: (str(item[1].get("name") or "").lower(), item[0]),
        ):
            name = info.get("name") or f"App `{appid_str}`"
            manifests = info.get("manifests") or {}
            depots = [str(d) for d in manifests]
            if not depots:
                lines.append(
                    f"⚪ **{name}** (`{appid_str}`) — no depot data (`dforcecheck`)"
                )
                continue
            with_data += 1
            present = 0
            groups: dict[str, int] = {}
            for depot in depots:
                entry = key_info.get(depot) or {}
                if not entry.get("has_key"):
                    continue
                present += 1
                group = key_source_group(entry.get("source"))
                groups[group] = groups.get(group, 0) + 1
            if present == len(depots):
                icon = "✅"
                complete += 1
            elif present:
                icon = "⚠️"
            else:
                icon = "❌"
            if present:
                with_any += 1
                sources = ", ".join(
                    f"{group} ×{count}"
                    for group, count in sorted(
                        groups.items(), key=lambda item: (-item[1], item[0])
                    )
                )
            else:
                sources = "no keys yet"
            lines.append(
                f"{icon} **{name}** (`{appid_str}`) — {present}/{len(depots)} keys — {sources}"
            )

        header = f"{with_any}/{len(games)} watched games have at least one depot key"
        if with_data:
            header += f"; {complete}/{with_data} have every tracked depot covered."
        else:
            header += "."
        chunks: list[list[str]] = []
        current = [header]
        size = len(header)
        for line in lines:
            if len(current) > 1 and size + 1 + len(line) > 3500:
                chunks.append(current)
                current = []
                size = 0
            current.append(line)
            size += 1 + len(line)
        if current:
            chunks.append(current)

        if with_data and complete == with_data:
            color = discord.Color.green()
        elif with_any:
            color = discord.Color.orange()
        else:
            color = discord.Color.red()
        total_chunks = len(chunks)
        for index, chunk in enumerate(chunks, 1):
            embed = discord.Embed(
                title="🔑 Watchlist Depot Keys"
                + (f" ({index}/{total_chunks})" if total_chunks > 1 else ""),
                description="\n".join(chunk)[:4096],
                color=color,
            )
            embed.set_footer(
                text="Use `dkeys <game or AppID>` for per-depot sources and auto-fetch"
            )
            await ctx.send(embed=embed)

    @dkeys.autocomplete("query")
    async def dkeys_query_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._game_name_autocomplete(interaction, current)

    @commands.command(name="dexport")
    async def dexport(self, ctx: commands.Context):
        """Export this server's watchlist as a JSON file (re-importable via dimport)."""
        if not await self._require_guild(ctx):
            return
        games = await self._guild_games(ctx.guild)
        if not games:
            await ctx.send("📭 This server's watchlist is empty — nothing to export.")
            return

        payload = {"games": games}
        buffer = io.BytesIO(json.dumps(payload, indent=2).encode("utf-8"))
        filename = f"steam_data_export_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"

        await ctx.send(
            f"📤 Exported **{len(games)}** game(s).",
            file=discord.File(fp=buffer, filename=filename),
        )

    @commands.command(name="dimport")
    @owner_only()
    async def dimport(self, ctx: commands.Context, url: str = None):
        """Import games into this server's watchlist from a JSON file or URL."""
        if not await self._require_guild(ctx):
            return
        if await self._block_if_mirrored(ctx):
            return
        raw = None

        if url:
            url = url.strip("<>")
            if not url.lower().startswith(("http://", "https://")):
                await ctx.send("❌ That doesn't look like a valid URL.")
                return
            try:
                async with self.session.get(
                    url, timeout=aiohttp.ClientTimeout(total=20)
                ) as r:
                    r.raise_for_status()
                    raw = await r.read()
            except Exception as e:
                await ctx.send(f"❌ Couldn't download the file: `{e}`")
                return
        elif ctx.message.attachments:
            try:
                raw = await ctx.message.attachments[0].read()
            except Exception as e:
                await ctx.send(f"❌ Couldn't read the attached file: `{e}`")
                return
        else:
            await ctx.send(
                "❌ Attach a JSON file or pass a direct JSON URL "
                "(`{\"games\": {...}}` or a bare `{appid: {...}}` mapping)."
            )
            return

        try:
            text = raw.decode("utf-8").lstrip()
            if text[:1] not in ("{", "["):
                await ctx.send("❌ The source didn't return JSON (got HTML/other).")
                return
            payload = json.loads(text)
        except Exception as e:
            await ctx.send(f"❌ Couldn't parse the JSON: `{e}`")
            return

        incoming = payload.get("games", payload) if isinstance(payload, dict) else None
        if not isinstance(incoming, dict) or not incoming:
            await ctx.send("❌ No games found in the file.")
            return

        games = await self._load_games()
        watched = await self.config.guild(ctx.guild).watched_appids()
        added, skipped_existing, skipped_full, invalid = 0, 0, 0, 0
        master_changed = False

        for appid_str, info in incoming.items():
            if not str(appid_str).isdigit() or not isinstance(info, dict):
                invalid += 1
                continue

            appid_str = str(appid_str)
            if appid_str in watched:
                skipped_existing += 1
                continue
            if len(watched) >= MAX_GAMES:
                skipped_full += 1
                continue

            # Ensure the game exists in the master store. If another guild
            # already tracks it, keep the live (fresher) snapshot rather than
            # overwriting it with possibly-stale export data.
            if appid_str not in games:
                games[appid_str] = {
                    "name": info.get("name", f"AppID {appid_str}"),
                    "denuvo": bool(info.get("denuvo", False)),
                    "build_id": info.get("build_id"),
                    "build_time": info.get("build_time"),
                    "header": info.get("header"),
                    "manifests": info.get("manifests", {}),
                    "depot_sizes": info.get("depot_sizes", {}),
                }
                # Only add release data if it exists in the import
                if info.get("coming_soon"):
                    games[appid_str]["coming_soon"] = True
                    if info.get("release_ts"):
                        games[appid_str]["release_ts"] = info["release_ts"]
                    if info.get("release_precision"):
                        games[appid_str]["release_precision"] = info["release_precision"]
                    if info.get("release_label") and not exact_release_ts(games[appid_str]):
                        games[appid_str]["release_label"] = info["release_label"]
                    if info.get("advance_access_ts") and int(info["advance_access_ts"]) > time.time():
                        games[appid_str]["advance_access_ts"] = int(info["advance_access_ts"])
                master_changed = True

            # Subscribe this guild.
            watched.append(appid_str)
            added += 1

        if master_changed:
            await self._save_games(games)
        await self.config.guild(ctx.guild).watched_appids.set(watched)

        lines = [f"✅ Imported **{added}** game(s). This server's watchlist now {len(watched)}/{MAX_GAMES}."]
        if skipped_existing:
            lines.append(f"• Skipped {skipped_existing} already on this server's watchlist.")
        if skipped_full:
            lines.append(f"• Skipped {skipped_full} — watchlist full ({MAX_GAMES} cap).")
        if invalid:
            lines.append(f"• Ignored {invalid} invalid entr(y/ies).")

        await ctx.send("\n".join(lines))

    @commands.command(name="dmirror")
    @owner_only()
    async def dmirror(self, ctx: commands.Context, source: str = None):
        """Mirror another server's watchlist here (owner only).

        `dmirror <guild_id>` — read that server's list live (no duplication,
        always in sync). `dmirror off` — stop. `dmirror` — show status.

        While mirroring, this server is a read-only view: `dlist`, `dcheck`,
        `dupcoming` and `ddepots` read the source list; management commands
        (`dadd`/`dremove`/`dimport`/`dclear`/`dforcecheck`) are disabled until
        you turn the mirror off.
        """
        if not await self._require_guild(ctx):
            return

        current = await self.config.guild(ctx.guild).mirror_guild_id()

        # Status
        if source is None:
            if current:
                n = len(await self.config.guild_from_id(current).watched_appids())
                await ctx.send(
                    f"🔗 This server is mirroring server `{current}` ({n} game(s)). "
                    f"Use `dmirror off` to stop."
                )
            else:
                await ctx.send(
                    "This server is not mirroring any other server. "
                    "Use `dmirror <guild_id>` to start."
                )
            return

        # Turn off
        if source.lower() == "off":
            if not current:
                await ctx.send("This server isn't mirroring anything.")
                return
            await self.config.guild(ctx.guild).mirror_guild_id.set(None)
            await ctx.send("✅ Stopped mirroring. This server uses its own watchlist again.")
            return

        # Set
        if not source.isdigit():
            await ctx.send("❌ Provide a server ID, `off`, or nothing to see status.")
            return
        source_id = int(source)
        if source_id == ctx.guild.id:
            await ctx.send("❌ A server can't mirror itself.")
            return
        if await self.config.guild_from_id(source_id).mirror_guild_id():
            await ctx.send(
                f"❌ Server `{source_id}` is itself a mirror — point at the server that owns the list."
            )
            return

        source_watched = await self.config.guild_from_id(source_id).watched_appids()
        await self.config.guild(ctx.guild).mirror_guild_id.set(source_id)
        note = "" if source_watched else " (its watchlist is currently empty)"
        await ctx.send(
            f"🔗 Now mirroring server `{source_id}` — {len(source_watched)} game(s){note}. "
            f"`dlist`, `dcheck`, `dupcoming`, and `ddepots` here now read that server's list live."
        )

    @commands.command(name="dclear")
    @owner_only()
    async def dclear(self, ctx: commands.Context):
        """Clear this server's entire watchlist (owner only)."""
        if not await self._require_guild(ctx):
            return
        if await self._block_if_mirrored(ctx):
            return
        watched = await self.config.guild(ctx.guild).watched_appids()
        if not watched:
            await ctx.send("📭 This server's watchlist is already empty.")
            return

        view = ConfirmView(ctx.author.id)
        prompt = await ctx.send(
            f"⚠️ This will clear **{len(watched)}** game(s) from this server's watchlist. Continue?",
            view=view,
        )
        await view.wait()
        if view.value is not True:
            if view.value is None:
                await prompt.edit(content="❌ Timed out — watchlist unchanged.", view=None)
            return

        count = len(watched)
        async with ctx.typing():
            for appid_str in list(watched):
                await self._unwatch(ctx.guild, appid_str)
        await ctx.send(f"🗑️ Cleared **{count}** game(s) from this server's watchlist.")

    # ── settings commands (Prefix Only) ───────────────────────────────────
    @commands.group(name="denuvowatch", invoke_without_command=True)
    @owner_only()
    async def denuvowatch(self, ctx: commands.Context):
        """DenuvoWatch — Configuration and settings."""
        await ctx.send_help(ctx.command)
        
    @denuvowatch.command(name="settings", with_app_command=False)
    @owner_only()
    async def denuvowatch_settings(self, ctx: commands.Context):
        """View this server's DenuvoWatch settings."""
        if not await self._require_guild(ctx):
            return
        gconf = self.config.guild(ctx.guild)
        channel_id = await gconf.notify_channel_id()
        user_id = await gconf.notify_user_id()
        role_id = await gconf.notify_role_id()
        watched = await gconf.watched_appids()
        embed = discord.Embed(title="⚙️ DenuvoWatch Settings", color=discord.Color.blurple())
        embed.add_field(name="Notify Channel", value=f"<#{channel_id}>" if channel_id else "Not set", inline=False)
        embed.add_field(name="Notify User", value=f"<@{user_id}>" if user_id else "Not set", inline=True)
        embed.add_field(name="Notify Role", value=f"<@&{role_id}>" if role_id else "Not set", inline=True)
        embed.add_field(name="Watchlist", value=f"{len(watched)}/{MAX_GAMES} games", inline=True)
        embed.add_field(name="Denuvo Mode", value="On" if await self._denuvo_enabled(ctx.guild) else "Off", inline=True)
        await ctx.send(embed=embed)

    @denuvowatch.command(name="channel", with_app_command=False)
    @owner_only()
    async def denuvowatch_channel(self, ctx: commands.Context, channel: discord.TextChannel):
        """Set the channel where this server's update embeds are posted."""
        if not await self._require_guild(ctx):
            return
        await self.config.guild(ctx.guild).notify_channel_id.set(channel.id)
        await ctx.send(f"✅ Notify channel set to {channel.mention}.")

    @denuvowatch.command(name="role", with_app_command=False)
    @owner_only()
    async def denuvowatch_role(self, ctx: commands.Context, role: Optional[discord.Role] = None):
        """Set (or clear, if omitted) the role pinged on build changes in this server."""
        if not await self._require_guild(ctx):
            return
        await self.config.guild(ctx.guild).notify_role_id.set(role.id if role else None)
        await ctx.send(f"✅ Notify role set to {role.mention}." if role else "✅ Notify role cleared.")

    @denuvowatch.command(name="user", with_app_command=False)
    @owner_only()
    async def denuvowatch_user(self, ctx: commands.Context, user: Optional[discord.User] = None):
        """Set (or clear, if omitted) the user pinged on build changes in this server."""
        if not await self._require_guild(ctx):
            return
        await self.config.guild(ctx.guild).notify_user_id.set(user.id if user else None)
        await ctx.send(f"✅ Notify user set to {user.mention}." if user else "✅ Notify user cleared.")

    @denuvowatch.command(name="denuvomode", with_app_command=False)
    @owner_only()
    async def denuvowatch_denuvomode(self, ctx: commands.Context, state: Optional[bool] = None):
        """Turn Denuvo info on/off for this server (off = plain game tracker).

        `denuvowatch denuvomode on` / `off`; no argument shows the current state.
        A mirroring server follows its source server's setting.
        """
        if not await self._require_guild(ctx):
            return
        mirror = await self.config.guild(ctx.guild).mirror_guild_id()
        if mirror:
            current = await self._denuvo_enabled(ctx.guild)
            await ctx.send(
                f"🔗 This server is mirroring `{mirror}` and follows its Denuvo mode "
                f"(currently **{'on' if current else 'off'}**). "
                f"Change it on that server, or run `dmirror off` first."
            )
            return
        if state is None:
            current = await self.config.guild(ctx.guild).denuvo_mode()
            await ctx.send(f"Denuvo mode is currently **{'on' if current else 'off'}** for this server.")
            return
        await self.config.guild(ctx.guild).denuvo_mode.set(state)
        if state:
            await ctx.send("✅ Denuvo mode **on**. Denuvo status is shown and status changes are announced.")
        else:
            await ctx.send("✅ Denuvo mode **off**. This server now acts as a plain game tracker.")

    @denuvowatch.command(name="checkaccess", with_app_command=False)
    @owner_only()
    async def denuvowatch_checkaccess(
        self,
        ctx: commands.Context,
        action: Literal["add", "remove", "list"],
        user: Optional[discord.User] = None,
    ):
        """Manage who can use dcheck on games not on the watchlist.

        `denuvowatch checkaccess add @user`
        `denuvowatch checkaccess remove @user`
        `denuvowatch checkaccess list`

        A mention, user ID or username all work.
        """
        no_pings = discord.AllowedMentions.none()
        async with self.config.dcheck_allowed_users() as allowed:
            if action == "list":
                if not allowed:
                    await ctx.send("📭 No users have extra dcheck access.")
                else:
                    await ctx.send(
                        "👥 Allowed users:\n" + "\n".join(f"<@{u}> (`{u}`)" for u in allowed),
                        allowed_mentions=no_pings,
                    )
                return

            if user is None:
                await ctx.send("❌ Mention a user or provide a user ID.")
                return

            if action == "add":
                if user.id in allowed:
                    await ctx.send(f"ℹ️ {user.mention} already has access.", allowed_mentions=no_pings)
                    return
                allowed.append(user.id)
                await ctx.send(
                    f"✅ Granted dcheck access to {user.mention} (`{user.id}`).",
                    allowed_mentions=no_pings,
                )
            else:
                if user.id not in allowed:
                    await ctx.send(f"ℹ️ {user.mention} doesn't have access.", allowed_mentions=no_pings)
                    return
                allowed.remove(user.id)
                await ctx.send(
                    f"🗑️ Revoked dcheck access for {user.mention} (`{user.id}`).",
                    allowed_mentions=no_pings,
                )

    # ── sidecar control (owner only) ──────────────────────────────────────
    @denuvowatch.group(name="sidecar", invoke_without_command=True, with_app_command=False)
    @owner_only()
    async def denuvowatch_sidecar(self, ctx: commands.Context):
        """Show the DenuvoWatch Steam sidecar status."""
        health = await self.steam.health()
        up = bool(health.get("ok"))
        if self.sidecar.pid:
            mode = f"managed by bot (pid `{self.sidecar.pid}`)"
        elif up:
            mode = "external service"
        else:
            mode = "not running"

        if not up:
            steam_state = "❌ sidecar unreachable"
        elif health.get("connected"):
            steam_state = "✅ connected"
        else:
            steam_state = "⏳ sidecar up, Steam connecting"

        lines = [
            f"**State:** {mode}",
            f"**Steam:** {steam_state}",
            f"**URL:** `{self.steam.base_url}`",
        ]
        if health.get("provider"):
            lines.append(f"**Manifest provider:** `{health['provider']}`")
        if health.get("key_sources"):
            lines.append(f"**Depot keys:** {', '.join(health['key_sources'])}")
        lines.append(
            "**SabbyCore key fetch:** "
            + ("available" if self._sabby_keys.available else "not loaded")
        )
        if self.sidecar.dir:
            lines.append(f"**Sidecar dir:** `{self.sidecar.dir}`")
        if not up and self.steam.last_error:
            lines.append(f"**Error:** `{self.steam.last_error}`")
        lines.append(
            "\n`denuvowatch sidecar restart` — restart or start it\n"
            "`denuvowatch sidecar update` — pull latest sidecar files from GitHub, then restart"
        )
        embed = discord.Embed(
            title="🛠️ DenuvoWatch Sidecar",
            description="\n".join(lines),
            color=discord.Color.green() if up else discord.Color.red(),
        )
        await ctx.send(embed=embed)

    @denuvowatch_sidecar.command(name="restart", with_app_command=False)
    @owner_only()
    async def denuvowatch_sidecar_restart(self, ctx: commands.Context):
        """Restart the Steam sidecar (or start it if it is down)."""
        async with ctx.typing():
            ok, message = await self.sidecar.restart()
        await ctx.send(("✅ " if ok else "❌ ") + message)

    @denuvowatch_sidecar.command(name="update", with_app_command=False)
    @owner_only()
    async def denuvowatch_sidecar_update(self, ctx: commands.Context):
        """Update the Steam sidecar files from GitHub and restart it."""
        async with ctx.typing():
            ok, message = await self.sidecar.update_from_repo()
        await ctx.send(("✅ " if ok else "❌ ") + message)

    # ── depot decryption keys (owner only) ────────────────────────────────
    @denuvowatch.group(name="depotkey", invoke_without_command=True, with_app_command=False)
    @owner_only()
    async def denuvowatch_depotkey(self, ctx: commands.Context):
        """Add a 64-hex decryption key for depots whose filenames are encrypted."""
        prefix = ctx.clean_prefix
        await ctx.send(
            "**Depot decryption keys** (owner only, applied live)\n"
            f"`{prefix}denuvowatch depotkey sync <game or AppID>` — fetch keys via SabbyCore/Sigma\n"
            f"`{prefix}denuvowatch depotkey add <depot_id> <64-hex key>`\n"
            f"`{prefix}denuvowatch depotkey remove <depot_id>`\n"
            "Missing keys are auto-fetched from the co-installed SabbyCore cog when "
            "depot changes are detected. Manual keys override automatic ones.\n"
            f"`{prefix}dkeys` — key coverage + sources for the whole watchlist\n"
            f"`{prefix}dkeys <game or AppID>` — per-depot key status and source"
        )

    @denuvowatch_depotkey.command(name="sync", with_app_command=False)
    @owner_only()
    async def denuvowatch_depotkey_sync(self, ctx: commands.Context, *, query: str):
        """Fetch missing depot keys for a watched game via SabbyCore/Sigma."""
        query = query.strip("\"' \t\r\n")
        games = await self._guild_games(ctx.guild)
        appid = None
        if query.isdigit() and query in games:
            appid = int(query)
        else:
            query_norm = normalize_game_name(query)
            for appid_str, info in games.items():
                if query_norm and query_norm in normalize_game_name(info["name"]):
                    appid = int(appid_str)
                    break
        if appid is None:
            await ctx.send(f"❌ `{query}` not found in this server's watchlist.")
            return

        info = games[str(appid)]
        manifests = info.get("manifests", {})
        if not manifests:
            await ctx.send("No depot data recorded yet — run `dforcecheck` first.")
            return

        async with ctx.typing():
            try:
                sync = await self._sync_depot_keys(appid, manifests.keys())
            except Exception as e:
                await ctx.send(f"❌ Depot key sync failed: `{redact_secrets(e)}`")
                return

        if sync.get("saved"):
            detail = (
                f"{sync['added']} added, {sync['replaced']} replaced, "
                f"{sync['unchanged']} unchanged"
            )
            message = (
                f"✅ Synced depot keys for **{info['name']}** (`{appid}`): "
                f"{sync['saved']} saved ({detail})."
            )
            if sync.get("still_missing"):
                message += f" Still missing keys for `{len(sync['still_missing'])}` depot(s)."
            await ctx.send(message)
        elif not sync.get("missing"):
            await ctx.send(
                f"✅ All {sync['checked']} tracked depots for **{info['name']}** already have keys."
            )
        elif sync.get("fetched"):
            message = (
                f"ℹ️ SabbyCore returned {sync['fetched']} key(s) for **{info['name']}**, "
                "but no missing depots were covered."
            )
            if sync.get("still_missing"):
                message += f" Still missing: `{len(sync['still_missing'])}` depot(s)."
            await ctx.send(message)
        else:
            reason = sync.get("error") or "SabbyCore returned no keys"
            await ctx.send(f"⚠️ Could not auto-add keys for **{info['name']}**: `{reason}`")

    @denuvowatch_depotkey.command(name="add", with_app_command=False)
    @owner_only()
    async def denuvowatch_depotkey_add(self, ctx: commands.Context, depot_id: str, key: str):
        """Save or replace a depot's 64-hex decryption key."""
        depot_id = depot_id.strip()
        key = key.strip().lower()
        if not depot_id.isdigit():
            await ctx.send("❌ Depot ID must be a number (for example `3717071`).")
            return
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            await ctx.send("❌ Depot key must be exactly 64 hex characters.")
            return
        async with ctx.typing():
            try:
                result = await self.steam.set_depot_key(depot_id, key)
            except SidecarUnavailable as e:
                await ctx.send(f"❌ Could not save depot key: `{e}`")
                return
        verb = "Replaced" if result.get("replaced") else "Saved"
        await ctx.send(
            f"✅ {verb} depot key for `{depot_id}`. Future changelists will show "
            "real file names for this depot."
        )

    @denuvowatch_depotkey.command(name="remove", with_app_command=False)
    @owner_only()
    async def denuvowatch_depotkey_remove(self, ctx: commands.Context, depot_id: str):
        """Remove a locally saved depot decryption key."""
        depot_id = depot_id.strip()
        if not depot_id.isdigit():
            await ctx.send("❌ Depot ID must be a number (for example `3717071`).")
            return
        async with ctx.typing():
            try:
                result = await self.steam.remove_depot_key(depot_id)
            except SidecarUnavailable as e:
                await ctx.send(f"❌ Could not remove depot key: `{e}`")
                return
        if result.get("removed"):
            await ctx.send(f"🗑️ Removed local depot key for `{depot_id}`.")
        else:
            await ctx.send(f"ℹ️ No local depot key stored for `{depot_id}`.")

    # ── depot filter rules (owner only) ──────────────────────────────────
    @denuvowatch.group(name="depots", invoke_without_command=True, with_app_command=False)
    @owner_only()
    async def denuvowatch_depots(self, ctx: commands.Context):
        """View and edit global_depots, depot_allowlist, depot_blacklist, and subdlc_appids."""
        rules = await self._get_depot_rules()
        view = DepotRulesView(self, ctx.author.id)
        msg = await ctx.send(embed=self._build_depot_rules_embed(rules), view=view)
        view.message = msg

    @denuvowatch_depots.command(name="import", with_app_command=False)
    @owner_only()
    async def denuvowatch_depots_import(self, ctx: commands.Context, *, raw_json: Optional[str] = None):
        """Replace depot filter rules from an attached JSON file or pasted JSON."""
        if ctx.message.attachments:
            try:
                raw_text = (await ctx.message.attachments[0].read()).decode("utf-8")
            except Exception as err:
                await ctx.send(f"❌ Couldn't read attached file: `{err}`")
                return
        elif raw_json:
            raw_text = raw_json.strip()
            if raw_text.startswith("```"):
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.S).strip()
        else:
            await ctx.send("❌ Attach a `depot_rules.json` file or paste JSON after the command.")
            return

        try:
            payload = json.loads(raw_text)
            new_rules = _normalize_depot_rules(payload)
        except Exception as err:
            await ctx.send(f"❌ Invalid depot rules JSON: `{err}`")
            return

        await self._save_depot_rules(new_rules)
        await ctx.send("✅ Depot rules updated and applied live.", embed=self._build_depot_rules_embed(new_rules))

    @denuvowatch_depots.command(name="reset", with_app_command=False)
    @owner_only()
    async def denuvowatch_depots_reset(self, ctx: commands.Context):
        """Reset depot filter rules back to the built-in defaults."""
        await self.config.depot_rules.set(None)
        rules = await self._get_depot_rules()
        await ctx.send("♻️ Depot rules reset to built-in defaults.", embed=self._build_depot_rules_embed(rules))

    # ── live self-test (owner only) ───────────────────────────────────────
    @commands.command(name="dtest", aliases=["dwtest"])
    @owner_only()
    async def dtest(self, ctx: commands.Context, appid: int = 730):
        """Run a live, non-destructive self-test of DenuvoWatch and its sidecar."""

        async with ctx.typing():
            checks: list[tuple[str, bool, str]] = []

            # 1. Sidecar /health
            t0 = time.monotonic()
            health = await self.steam.health()
            ms = int((time.monotonic() - t0) * 1000)
            up = bool(health.get("ok"))
            connected = bool(health.get("connected"))
            if up and connected:
                checks.append(("Sidecar /health", True, f"connected ({ms} ms)"))
            elif up:
                checks.append(("Sidecar /health", False, f"up, Steam not connected ({ms} ms)"))
            else:
                err = str(health.get("error") or self.steam.last_error or "unreachable")[:80]
                checks.append(("Sidecar /health", False, err))

            # 2. Manifest provider & depot key sources
            provider_ok = bool(health.get("provider"))
            checks.append(
                ("Manifest provider", provider_ok, "configured" if provider_ok else "not set")
            )
            sources = list(health.get("key_sources") or [])
            checks.append(
                (
                    "Depot key sources",
                    bool(sources),
                    ", ".join(str(s) for s in sources) if sources else "none",
                )
            )

            # 3. Live PICS /appinfo
            depots_sample: list[str] = []
            if up and connected:
                t0 = time.monotonic()
                try:
                    info = await self.steam.app_info(int(appid))
                    ms = int((time.monotonic() - t0) * 1000)
                    build_id, _ = build_of(info)
                    raw_depots = depots_of(info)
                    depots_sample = [k for k in raw_depots.keys() if str(k).isdigit()][:10]
                    if build_id:
                        checks.append(
                            (
                                f"PICS /appinfo ({appid})",
                                True,
                                f"build `{build_id}`, {len(depots_sample)}+ depots ({ms} ms)",
                            )
                        )
                    else:
                        checks.append(
                            (f"PICS /appinfo ({appid})", False, f"no public buildid ({ms} ms)")
                        )
                except Exception as exc:
                    checks.append(
                        (f"PICS /appinfo ({appid})", False, f"{type(exc).__name__}: {str(exc)[:60]}")
                    )
            else:
                checks.append((f"PICS /appinfo ({appid})", False, "skipped (sidecar not connected)"))

            # 4. Depot keys endpoint
            if up and connected and depots_sample:
                t0 = time.monotonic()
                try:
                    kstatus = await self.steam.keys_status(depots_sample)
                    ms = int((time.monotonic() - t0) * 1000)
                    unlocked = sum(1 for v in kstatus.values() if v)
                    checks.append(
                        (
                            "Keys /keys",
                            True,
                            f"{unlocked}/{len(kstatus)} unlocked in sample ({ms} ms)",
                        )
                    )
                except Exception as exc:
                    checks.append(
                        ("Keys /keys", False, f"{type(exc).__name__}: {str(exc)[:60]}")
                    )
            else:
                checks.append(("Keys /keys", False, "skipped (no depot sample)"))

            # 5. SabbyCore key fetch bridge
            checks.append(
                (
                    "SabbyCore key fetch",
                    bool(self._sabby_keys.available),
                    "available" if self._sabby_keys.available else "not loaded",
                )
            )

            # 6. Background tasks (non-destructive; does not drain /changes)
            loops_state = []
            loops_ok = True
            for label, attr in (
                ("pics", "pics_changes_loop"),
                ("games", "check_games_loop"),
                ("releases", "release_clock_loop"),
            ):
                task = getattr(self, attr, None)
                running = bool(task and task.is_running())
                if not running:
                    loops_ok = False
                loops_state.append(f"{label}:{'on' if running else 'off'}")
            checks.append(("Background loops", loops_ok, ", ".join(loops_state)))

            # 7. Watchlist & guild notify channel
            try:
                games = await self._load_games()
                g_count = len(games or {})
                ch_info = "DM context"
                if ctx.guild:
                    ch_id = await self.config.guild(ctx.guild).notify_channel_id()
                    ch_info = f"<#{ch_id}>" if ch_id else "not set"
                checks.append(("Config / watchlist", True, f"{g_count} games, channel: {ch_info}"))
            except Exception as exc:
                checks.append(
                    ("Config / watchlist", False, f"{type(exc).__name__}: {str(exc)[:60]}")
                )

            # 8. Changelist storage dir check
            try:
                cl_dir = self.changelists_dir if hasattr(self, "changelists_dir") else None
                if cl_dir is None:
                    from redbot.core.data_manager import cog_data_path
                    cl_dir = cog_data_path(self) / "changelists"
                cl_dir.mkdir(parents=True, exist_ok=True)
                saved = len(list(cl_dir.glob("*.json.gz")))
                checks.append(("Changelist storage", True, f"writable ({saved} saved)"))
            except Exception as exc:
                checks.append(
                    ("Changelist storage", False, f"{type(exc).__name__}: {str(exc)[:60]}")
                )

            passed = sum(1 for _, ok, _ in checks if ok)
            total = len(checks)
            all_ok = passed == total
            lines = [
                f"{'✅' if ok else '❌'} **{name}:** {detail}"
                for name, ok, detail in checks
            ]
            embed = discord.Embed(
                title="🧪 DenuvoWatch Self-Test",
                description="\n".join(lines),
                color=discord.Color.green() if all_ok else discord.Color.orange(),
            )
            embed.set_footer(
                text=f"{passed}/{total} checks passed • non-destructive (does not drain /changes)"
            )
            await ctx.send(embed=embed)
