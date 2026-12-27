"""Talks to the DenuvoWatch Steam sidecar.

Everything that has to reach Steam lives in a small Node service next to the
bot (see the `sidecar/` folder), because Steam's connection managers now expect
WebSocket and the Node `steam-user` library speaks it. This module is the thin
HTTP client the cog uses instead.

The sidecar already answers in the shape the rest of the cog expects
(snake_case, byte counts as ints), so nothing downstream needs translating.

Endpoints used:
    GET  /health                    is Steam connected?
    GET  /appinfo?appids=730,570    raw PICS appinfo per app
    GET  /changes                   app ids Steam reported as changed
    GET  /keys?depots=731,732       key status per depot, with source labels
    POST /keys                      save depot decryption key(s) live
    DELETE /keys                    remove a locally saved depot key
    POST /diff                      download manifests and diff them
"""

from __future__ import annotations

from typing import Iterable, Optional

DEFAULT_URL = "http://127.0.0.1:8731"


class SidecarUnavailable(RuntimeError):
    """The sidecar is not reachable, or Steam is not connected through it."""


class SteamBridge:
    """HTTP client for the sidecar. One instance per cog."""

    def __init__(self, session, base_url: str = DEFAULT_URL, token: str = "", log=print):
        self.session = session
        self.base_url = (base_url or DEFAULT_URL).rstrip("/")
        self.token = token or ""
        self.log = log
        # Cached so callers can branch without awaiting; refreshed by health().
        self._connected = False
        self._last_error = ""
        self.key_sources: list[str] = []
        self.provider_url: Optional[str] = None

    # ── plumbing ─────────────────────────────────────────────────────────
    @property
    def connected(self) -> bool:
        """Whether Steam was reachable as of the last health check."""
        return self._connected

    @property
    def last_error(self) -> str:
        return self._last_error

    def _headers(self) -> dict:
        return {"x-sidecar-token": self.token} if self.token else {}

    async def _request(self, method: str, path: str, *, params=None, json=None, timeout=30):
        import aiohttp

        url = f"{self.base_url}{path}"
        try:
            async with self.session.request(
                method,
                url,
                params=params,
                json=json,
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 503:
                    self._connected = False
                    raise SidecarUnavailable(
                        (body or {}).get("error", "Steam not connected")
                    )
                if resp.status == 401:
                    raise SidecarUnavailable(
                        "sidecar rejected the token (check SIDECAR_TOKEN)"
                    )
                if resp.status >= 400:
                    raise SidecarUnavailable(
                        f"sidecar returned {resp.status}: {(body or {}).get('error', '')}"
                    )
                return body or {}
        except SidecarUnavailable as exc:
            self._last_error = str(exc)
            raise
        except Exception as exc:
            self._connected = False
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise SidecarUnavailable(
                f"could not reach the sidecar at {self.base_url} ({exc})"
            ) from exc

    # ── endpoints ────────────────────────────────────────────────────────
    async def health(self) -> dict:
        """Refresh and return the sidecar's status. Never raises."""
        try:
            body = await self._request("GET", "/health", timeout=10)
        except SidecarUnavailable:
            self._connected = False
            return {"ok": False, "connected": False, "error": self._last_error}
        self._connected = bool(body.get("connected"))
        self.key_sources = list(body.get("key_sources") or [])
        self.provider_url = body.get("provider")
        self._last_error = "" if self._connected else "sidecar up, Steam not connected yet"
        return body

    async def app_info_many(self, appids: Iterable[int]) -> dict:
        """``{appid: raw PICS appinfo}``. Apps Steam has nothing for are absent."""
        ids = sorted({int(a) for a in appids})
        if not ids:
            return {}
        out: dict[int, dict] = {}
        # The sidecar caps a request at 200 apps.
        for start in range(0, len(ids), 200):
            batch = ids[start : start + 200]
            body = await self._request(
                "GET",
                "/appinfo",
                params={"appids": ",".join(str(a) for a in batch)},
                timeout=60,
            )
            for key, info in (body.get("apps") or {}).items():
                out[int(key)] = info
        self._connected = True
        return out

    async def app_info(self, appid: int) -> dict:
        return (await self.app_info_many([appid])).get(int(appid), {})

    async def changes_since(self) -> set[str]:
        """App ids Steam has reported as changed since the last call.

        The sidecar subscribes to Steam's changelist feed and holds the ids
        until they are collected here, so nothing is missed between polls.
        """
        body = await self._request("GET", "/changes", timeout=20)
        self._connected = bool(body.get("connected", True))
        return {str(a) for a in (body.get("apps") or [])}

    async def diff_depots(
        self,
        appid: int,
        old_manifests: dict,
        new_manifests: dict,
        depot_sizes: Optional[dict] = None,
        limit: int = 6,
        timeout: int = 600,
    ) -> list[dict]:
        """Diff every depot whose manifest id moved, biggest depots first.

        The sidecar downloads both manifests, decrypts the filenames where it
        has the depot key, and compares chunk hashes for real download sizes.
        """
        depot_sizes = depot_sizes or {}
        depots = [
            {
                "depot_id": str(depot_id),
                "old": str(old_manifests.get(depot_id) or ""),
                "new": str(new_manifest),
                "size": int(depot_sizes.get(depot_id, 0) or 0),
            }
            for depot_id, new_manifest in (new_manifests or {}).items()
            if new_manifest and old_manifests.get(depot_id) != new_manifest
        ]
        if not depots:
            return []
        body = await self._request(
            "POST",
            "/diff",
            json={"appid": int(appid), "depots": depots, "limit": limit},
            timeout=timeout,
        )
        return list(body.get("diffs") or [])

    async def file_counts(self, manifests: dict, timeout: int = 120) -> dict[str, int]:
        """Return ``{depot_id: file_count}`` for each depot manifest."""
        depots = [
            {"depot_id": str(depot_id), "manifest_id": str(manifest_id)}
            for depot_id, manifest_id in (manifests or {}).items()
            if str(depot_id).isdigit() and str(manifest_id).isdigit()
        ]
        if not depots:
            return {}
        body = await self._request(
            "POST",
            "/filecounts",
            json={"depots": depots},
            timeout=timeout,
        )
        return {
            str(k): int(v)
            for k, v in (body.get("counts") or {}).items()
            if isinstance(v, (int, float))
        }

    async def restart_sidecar(self) -> dict:
        """Ask the sidecar to exit so its service manager (or the cog) restarts it."""
        return await self._request("POST", "/admin/restart", timeout=10)

    async def _keys_info_batch(self, ids: list[str]) -> dict:
        body = await self._request(
            "GET", "/keys", params={"depots": ",".join(ids)}, timeout=30
        )
        self.key_sources = list(body.get("sources") or [])
        keys = body.get("keys") or {}
        details = body.get("details") or {}
        out: dict[str, dict] = {}
        for depot in ids:
            entry = details.get(depot) if isinstance(details, dict) else None
            if isinstance(entry, dict):
                has_key = bool(entry.get("has_key", keys.get(depot, False)))
                source = entry.get("source")
                source_text = str(source).strip() if source else None
            else:
                has_key = bool(keys.get(depot, False))
                source_text = None
            out[depot] = {"has_key": has_key, "source": source_text or None}
        return out

    async def keys_info(self, depot_ids: Iterable) -> dict:
        """``{depot_id: {"has_key": bool, "source": str|None}}`` for each depot."""
        ids = list(dict.fromkeys(str(d) for d in depot_ids if str(d).isdigit()))
        if not ids:
            return {}
        out: dict[str, dict] = {}
        # Keep URLs comfortably short for large watchlists.
        for start in range(0, len(ids), 200):
            out.update(await self._keys_info_batch(ids[start : start + 200]))
        return out

    async def keys_status(self, depot_ids: Iterable) -> dict:
        """``{depot_id: bool}`` - whether a decryption key is known."""
        info = await self.keys_info(depot_ids)
        return {depot: bool(entry.get("has_key")) for depot, entry in info.items()}

    async def set_depot_key(
        self, depot_id: str, key: str, source: str = "manual (owner)"
    ) -> dict:
        """Save a 64-hex depot decryption key on the sidecar (applies live)."""
        body = await self._request(
            "POST",
            "/keys",
            json={"depot_id": str(depot_id), "key": key, "source": source},
            timeout=15,
        )
        self.key_sources = list(body.get("sources") or self.key_sources)
        return body

    async def set_depot_keys(
        self, keys: dict, source: str = "SabbyCore (Sigma/Hubcap)"
    ) -> dict:
        """Save several 64-hex depot keys in one atomic sidecar write."""
        payload = {
            str(depot_id).strip(): str(key).strip().lower()
            for depot_id, key in (keys or {}).items()
        }
        if not payload:
            raise SidecarUnavailable("No depot keys to save")
        body = await self._request(
            "POST",
            "/keys",
            json={"keys": payload, "source": source},
            timeout=20,
        )
        self.key_sources = list(body.get("sources") or self.key_sources)
        return body

    async def remove_depot_key(self, depot_id: str) -> dict:
        """Remove a locally saved depot decryption key from the sidecar."""
        body = await self._request(
            "DELETE",
            "/keys",
            params={"depot_id": str(depot_id)},
            timeout=15,
        )
        self.key_sources = list(body.get("sources") or self.key_sources)
        return body


# ─── appinfo helpers ───────────────────────────────────────────────────────
# Small readers for Steam's raw appinfo structure, used by the cog's depot
# filtering. Pure parsing - no network.
def depots_of(appinfo: dict) -> dict:
    """The ``depots`` block of a PICS appinfo (``{}`` when absent)."""
    return (appinfo or {}).get("depots", {}) or {}


def public_branch(appinfo: dict) -> dict:
    return depots_of(appinfo).get("branches", {}).get("public", {}) or {}


def build_of(appinfo: dict) -> tuple:
    """``(build_id, timeupdated)`` for the public branch."""
    branch = public_branch(appinfo)
    build_id = branch.get("buildid")
    updated = branch.get("timeupdated")
    try:
        updated = int(updated) if updated else None
    except (TypeError, ValueError):
        updated = None
    return (str(build_id) if build_id else None), updated


def dlc_ids(appinfo: dict) -> list:
    raw = str(((appinfo or {}).get("extended", {}) or {}).get("listofdlc", "") or "")
    return [int(x) for x in raw.split(",") if x.strip().isdigit()]
