"""
SabbyWeb: Red-DiscordBot cog hosting the aiohttp HTTP/SSE API for project.sablinova.com.
Binds strictly to 127.0.0.1:8765 so Cloudflare Tunnel can expose api.project.sablinova.com
with zero open ports on the VPS.
"""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import secrets
import time
from typing import Deque, Optional, Tuple

from aiohttp import web
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

from .api.app import build_app

log = logging.getLogger("red.sablinova.sabbyweb")


class SabbyWeb(commands.Cog):
    """Web portal & dashboard API for project.sablinova.com."""

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x5AB1_4E0A, force_registration=True)
        self.config.register_global(
            host="127.0.0.1",
            port=8765,
            frontend_origin="https://project.sablinova.com",
            oauth_redirect_uri="https://project.sablinova.com/api/auth/callback",
            oauth_client_id=None,
            oauth_client_secret=None,
            session_secret=None,
            allowed_dev_origins=[],
            log_path="/home/sablinova/.local/state/redlogs/Sablinova.log",
        )
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self.latency_task: Optional[asyncio.Task] = None
        self.latency_history: Deque[Tuple[float, float]] = deque(maxlen=1440)  # 24h @ 60s
        self.started_at: float = time.time()

        # In-memory cached runtime settings (synced from Config in cog_load / commands)
        self.frontend_origin: str = "https://project.sablinova.com"
        self.oauth_redirect_uri: str = "https://project.sablinova.com/api/auth/callback"
        self.oauth_client_id: Optional[str] = None
        self.oauth_client_secret: Optional[str] = None
        self.session_secret: str = ""
        self.allowed_dev_origins: Tuple[str, ...] = ()
        self.log_path: str = "/home/sablinova/.local/state/redlogs/Sablinova.log"
        self.primary_prefix: str = "-"

    async def _sync_runtime_config(self) -> None:
        g = await self.config.all()
        if not g.get("session_secret"):
            new_secret = secrets.token_urlsafe(48)
            await self.config.session_secret.set(new_secret)
            g["session_secret"] = new_secret

        self.frontend_origin = str(g.get("frontend_origin") or "https://project.sablinova.com").rstrip("/")
        saved_redirect = str(g.get("oauth_redirect_uri") or "")
        if not saved_redirect or saved_redirect == "https://api.project.sablinova.com/auth/callback":
            saved_redirect = "https://project.sablinova.com/api/auth/callback"
            await self.config.oauth_redirect_uri.set(saved_redirect)
        self.oauth_redirect_uri = saved_redirect
        self.oauth_client_id = g.get("oauth_client_id")
        self.oauth_client_secret = g.get("oauth_client_secret")
        self.session_secret = str(g["session_secret"])
        self.allowed_dev_origins = tuple(g.get("allowed_dev_origins") or ())
        self.log_path = str(g.get("log_path") or "/home/sablinova/.local/state/redlogs/Sablinova.log")

        try:
            prefixes = await self.bot.get_valid_prefixes()
            clean_p = [p for p in prefixes if not str(p).startswith("<@")]
            if clean_p:
                self.primary_prefix = str(clean_p[0])
        except Exception:
            pass

    async def cog_load(self) -> None:
        await self._sync_runtime_config()
        host = str(await self.config.host() or "127.0.0.1")
        port = int(await self.config.port() or 8765)

        app = build_app(self)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host, port)
        await self.site.start()
        self.latency_task = asyncio.create_task(self._sample_latency_loop())
        log.info("[SabbyWeb] API listening on http://%s:%s (origin=%s)", host, port, self.frontend_origin)

    async def cog_unload(self) -> None:
        if self.latency_task is not None:
            self.latency_task.cancel()
            try:
                await self.latency_task
            except asyncio.CancelledError:
                pass
            self.latency_task = None
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
        log.info("[SabbyWeb] API stopped.")

    async def _sample_latency_loop(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            try:
                raw_lat = getattr(self.bot, "latency", None)
                if isinstance(raw_lat, (int, float)) and raw_lat == raw_lat and raw_lat >= 0:
                    self.latency_history.append((time.time(), float(raw_lat) * 1000.0))
            except Exception:
                pass
            await asyncio.sleep(60.0)

    # ── Owner Configuration Commands ─────────────────────────────────────────

    @commands.group(name="sabbyweb", hidden=True)
    @commands.is_owner()
    async def sabbyweb_group(self, ctx: commands.Context) -> None:
        """Manage the Project Sablinova web portal API."""

    @sabbyweb_group.command(name="status")
    async def cmd_status(self, ctx: commands.Context) -> None:
        """Show SabbyWeb binding, OAuth status, and latency samples."""
        host = await self.config.host()
        port = await self.config.port()
        oauth_ready = bool(self.oauth_client_secret)
        embed = discord.Embed(title="SabbyWeb API Status", color=discord.Color.from_rgb(209, 53, 134))
        embed.add_field(name="Bind", value=f"`http://{host}:{port}`", inline=True)
        embed.add_field(name="Frontend Origin", value=f"`{self.frontend_origin}`", inline=True)
        embed.add_field(name="Discord OAuth", value="Configured" if oauth_ready else "Missing client secret", inline=True)
        embed.add_field(name="Redirect URI", value=f"`{self.oauth_redirect_uri}`", inline=False)
        embed.add_field(name="Latency Samples", value=str(len(self.latency_history)), inline=True)
        await ctx.send(embed=embed)

    @sabbyweb_group.group(name="oauth")
    async def oauth_group(self, ctx: commands.Context) -> None:
        """Configure Discord OAuth2 for the web dashboard."""

    @oauth_group.command(name="secret")
    async def cmd_oauth_secret(self, ctx: commands.Context, secret: str) -> None:
        """Set the Discord OAuth2 client secret (DM only)."""
        if ctx.guild is not None:
            try:
                await ctx.message.delete()
            except Exception:
                pass
            await ctx.send("Send your OAuth client secret in a direct message with the bot instead of a server channel.")
            return
        clean = secret.strip()
        if len(clean) < 12:
            await ctx.send("That looks too short to be a Discord OAuth client secret.")
            return
        await self.config.oauth_client_secret.set(clean)
        self.oauth_client_secret = clean
        await ctx.send("Discord OAuth client secret saved. Dashboard login is now enabled.")

    @sabbyweb_group.command(name="rotate")
    async def cmd_rotate(self, ctx: commands.Context) -> None:
        """Rotate the HMAC session secret, logging out all active web sessions."""
        new_secret = secrets.token_urlsafe(48)
        await self.config.session_secret.set(new_secret)
        self.session_secret = new_secret
        await ctx.send("Rotated session signing secret. All active web sessions have been invalidated.")

    @sabbyweb_group.command(name="origin")
    async def cmd_origin(self, ctx: commands.Context, url: str) -> None:
        """Update the allowed frontend origin URL."""
        clean = url.strip().rstrip("/")
        if not clean.startswith(("https://", "http://")):
            await ctx.send("Origin must start with https:// or http://.")
            return
        await self.config.frontend_origin.set(clean)
        self.frontend_origin = clean
        await ctx.send(f"Frontend origin updated to `{clean}`.")
