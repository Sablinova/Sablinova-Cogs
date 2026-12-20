"""GmailRoute — route incoming Gmail messages to a Discord channel over IMAP."""

from __future__ import annotations

import asyncio
import datetime
import email
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
import html as _html
import imaplib
import io
import logging
import re
from typing import Any, Dict, List, Optional, Tuple, Union

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

log = logging.getLogger("red.sablinova.gmailroute")

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
MAX_ATTACHMENT_BYTES = 7 * 1024 * 1024  # 7 MB safety cap per file
MAX_ATTACHMENTS_PER_MSG = 3


def _decode_mime_words(raw: Optional[str]) -> str:
    if not raw:
        return ""
    parts: List[str] = []
    for chunk, charset in decode_header(raw):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _html_to_text(raw_html: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", raw_html)
    cleaned = re.sub(r"(?i)<br\s*/?>", "\n", cleaned)
    cleaned = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", cleaned)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = _html.unescape(cleaned)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in cleaned.splitlines()]
    out: List[str] = []
    prev_blank = False
    for ln in lines:
        if not ln:
            if not prev_blank and out:
                out.append("")
            prev_blank = True
        else:
            out.append(ln)
            prev_blank = False
    return "\n".join(out).strip()


def _extract_email_parts(raw_bytes: bytes) -> Dict[str, Any]:
    msg: Message = email.message_from_bytes(raw_bytes)
    subject = _decode_mime_words(msg.get("Subject")) or "(No Subject)"
    sender = _decode_mime_words(msg.get("From")) or "Unknown Sender"
    to_addr = _decode_mime_words(msg.get("To")) or ""
    date_raw = msg.get("Date") or ""
    parsed_dt: Optional[datetime.datetime] = None
    if date_raw:
        try:
            parsed_dt = parsedate_to_datetime(date_raw)
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            parsed_dt = None

    plain_parts: List[str] = []
    html_parts: List[str] = []
    attachments: List[Tuple[str, bytes]] = []
    skipped_attachments: List[str] = []
    inline_counter = 0

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = (part.get_content_type() or "").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            fname = _decode_mime_words(part.get_filename())

            is_non_text = not ctype.startswith("text/")
            if "attachment" in disp or fname or is_non_text:
                payload = part.get_payload(decode=True) or b""
                if not payload:
                    continue
                if not fname:
                    inline_counter += 1
                    ext = ctype.split("/")[-1].split(";")[0].strip() or "bin"
                    if ext == "jpeg":
                        ext = "jpg"
                    fname = f"inline-{inline_counter}.{ext}"
                if len(payload) <= MAX_ATTACHMENT_BYTES and len(attachments) < MAX_ATTACHMENTS_PER_MSG:
                    attachments.append((fname, payload))
                else:
                    skipped_attachments.append(f"{fname} ({len(payload) // 1024} KB)")
                continue

            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")

            if ctype == "text/plain":
                plain_parts.append(text.strip())
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        if (msg.get_content_type() or "").lower() == "text/html":
            html_parts.append(text)
        else:
            plain_parts.append(text.strip())

    body = "\n\n".join(p for p in plain_parts if p).strip()
    if not body and html_parts:
        body = _html_to_text("\n\n".join(html_parts))

    if attachments and body:
        body = re.sub(r"(?im)^\[image:\s*[^\]]+\]\s*$", "", body).strip()

    if not body:
        body = "(Image attached)" if attachments else "(Empty message body)"

    return {
        "subject": subject,
        "from": sender,
        "to": to_addr,
        "date_raw": date_raw,
        "dt": parsed_dt,
        "body": body,
        "attachments": attachments,
        "skipped_attachments": skipped_attachments,
    }


def _mask_email(addr: str) -> str:
    if "@" not in addr:
        return addr or "Not set"
    local, domain = addr.split("@", 1)
    if len(local) <= 2:
        return f"{local[0]}*@{domain}"
    return f"{local[:2]}***@{domain}"


def _imap_connect_and_select(user: str, password: str, folder: str) -> Tuple[imaplib.IMAP4_SSL, int]:
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=20)
    conn.login(user, password)
    typ, _data = conn.select(f'"{folder}"' if " " in folder or "[" in folder else folder, readonly=True)
    if typ != "OK":
        conn.logout()
        raise RuntimeError(f"Could not open mailbox folder `{folder}`.")
    uid_validity = 0
    resp_code = conn.response("UIDVALIDITY")
    if resp_code and resp_code[1] and resp_code[1][0]:
        try:
            uid_validity = int(resp_code[1][0].decode() if isinstance(resp_code[1][0], bytes) else resp_code[1][0])
        except ValueError:
            uid_validity = 0
    return conn, uid_validity


def _imap_fetch_new(
    user: str,
    password: str,
    folder: str,
    last_uid: int,
    saved_validity: int,
    max_batch: int = 10,
) -> Tuple[int, int, List[Tuple[int, bytes]]]:
    """Blocking IMAP poll. Returns (new_uid_validity, new_highest_uid, [(uid, raw_bytes), ...])."""
    conn, uid_validity = _imap_connect_and_select(user, password, folder)
    try:
        # Reset cursor if mailbox UIDVALIDITY changed or first run
        if saved_validity and uid_validity and saved_validity != uid_validity:
            last_uid = 0

        typ, data = conn.uid("search", None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return uid_validity, last_uid, []

        all_uids = [int(x) for x in data[0].split() if x.isdigit()]
        if not all_uids:
            return uid_validity, last_uid, []

        tip_uid = all_uids[-1]
        if last_uid <= 0:
            # First run: start from current tip so we don't flood old emails
            return uid_validity, tip_uid, []

        pending = [u for u in all_uids if u > last_uid][:max_batch]
        fetched: List[Tuple[int, bytes]] = []
        for uid in pending:
            ftyp, fdata = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
            if ftyp != "OK" or not fdata:
                continue
            for item in fdata:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                    fetched.append((uid, bytes(item[1])))
                    break
        new_tip = fetched[-1][0] if fetched else last_uid
        return uid_validity, new_tip, fetched
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def _imap_fetch_latest(
    user: str,
    password: str,
    folder: str,
    count: int = 1,
) -> Tuple[int, List[Tuple[int, bytes]]]:
    conn, uid_validity = _imap_connect_and_select(user, password, folder)
    try:
        typ, data = conn.uid("search", None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return uid_validity, []
        all_uids = [int(x) for x in data[0].split() if x.isdigit()]
        target = all_uids[-max(1, min(count, 3)):]
        fetched: List[Tuple[int, bytes]] = []
        for uid in target:
            ftyp, fdata = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
            if ftyp != "OK" or not fdata:
                continue
            for item in fdata:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                    fetched.append((uid, bytes(item[1])))
                    break
        return uid_validity, fetched
    finally:
        try:
            conn.logout()
        except Exception:
            pass


class GmailRoute(commands.Cog):
    """Route incoming Gmail messages into a Discord channel."""

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(self, identifier=7731904421, force_registration=True)
        self.config.register_global(
            enabled=False,
            gmail_address="",
            app_password="",
            channel_id=0,
            folder="INBOX",
            poll_seconds=30,
            last_uid=0,
            uid_validity=0,
            ping_role_id=0,
            ping_user_id=0,
            ignore_senders=["no-reply@accounts.google.com"],
            last_error="",
            last_check_ts=0,
            routed_count=0,
        )
        self._poll_task: Optional[asyncio.Task] = None
        self._poll_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def cog_unload(self) -> None:
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()

    async def _poll_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            interval = 30
            try:
                cfg = await self.config.all()
                interval = max(15, min(3600, int(cfg.get("poll_seconds") or 30)))
                if cfg.get("enabled") and cfg.get("gmail_address") and cfg.get("app_password") and cfg.get("channel_id"):
                    await self._check_once()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                log.exception("GmailRoute poll error: %s", err)
                await self.config.last_error.set(f"{type(err).__name__}: {str(err)[:160]}")
            await asyncio.sleep(interval)

    async def _post_email(self, channel: discord.TextChannel, uid: int, raw_bytes: bytes, ping_text: str = "") -> None:
        parsed = _extract_email_parts(raw_bytes)
        body = parsed["body"]
        files: List[discord.File] = []

        if len(body) > 3600:
            files.append(discord.File(io.BytesIO(body.encode("utf-8")), filename=f"email-{uid}.txt"))
            body_preview = body[:3550].rstrip() + "\n\n*(Full email attached as `email-{}.txt`)*".format(uid)
        else:
            body_preview = body

        first_image_name: Optional[str] = None
        for fname, data in parsed["attachments"]:
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", fname) or "attachment.bin"
            files.append(discord.File(io.BytesIO(data), filename=safe_name))
            if first_image_name is None and safe_name.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                first_image_name = safe_name

        embed = discord.Embed(
            title=parsed["subject"][:256],
            description=body_preview,
            color=0xEA4335,
            timestamp=parsed["dt"] or datetime.datetime.now(datetime.timezone.utc),
        )
        embed.set_author(name=f"Gmail • {parsed['from'][:240]}")
        if parsed["to"]:
            embed.add_field(name="To", value=parsed["to"][:256], inline=True)
        embed.add_field(name="UID", value=f"`{uid}`", inline=True)
        if first_image_name:
            embed.set_image(url=f"attachment://{first_image_name}")
        if parsed["skipped_attachments"]:
            embed.add_field(
                name="Skipped Attachments (>7 MB or >3 files)",
                value=", ".join(parsed["skipped_attachments"])[:1024],
                inline=False,
            )
        embed.set_footer(text="GmailRoute")

        await channel.send(
            content=ping_text or None,
            embed=embed,
            files=files,
            allowed_mentions=discord.AllowedMentions(roles=True, users=True, everyone=False),
        )

    async def _check_once(self) -> int:
        async with self._poll_lock:
            cfg = await self.config.all()
            user = (cfg.get("gmail_address") or "").strip()
            pw = (cfg.get("app_password") or "").strip()
            folder = (cfg.get("folder") or "INBOX").strip()
            ch_id = int(cfg.get("channel_id") or 0)
            last_uid = int(cfg.get("last_uid") or 0)
            saved_validity = int(cfg.get("uid_validity") or 0)

            if not user or not pw or not ch_id:
                return 0

            channel = self.bot.get_channel(ch_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(ch_id)
                except Exception:
                    await self.config.last_error.set(f"Channel {ch_id} not accessible.")
                    return 0

            uid_validity, new_tip, messages = await asyncio.to_thread(
                _imap_fetch_new, user, pw, folder, last_uid, saved_validity
            )

            await self.config.last_check_ts.set(int(datetime.datetime.now(datetime.timezone.utc).timestamp()))
            await self.config.last_error.set("")

            if uid_validity and uid_validity != saved_validity:
                await self.config.uid_validity.set(uid_validity)

            if not messages:
                if new_tip > last_uid:
                    await self.config.last_uid.set(new_tip)
                return 0

            ping_parts: List[str] = []
            if cfg.get("ping_role_id"):
                ping_parts.append(f"<@&{cfg['ping_role_id']}>")
            if cfg.get("ping_user_id"):
                ping_parts.append(f"<@{cfg['ping_user_id']}>")
            ping_text = " ".join(ping_parts)

            ignored = [str(s).strip().lower() for s in (cfg.get("ignore_senders") or []) if str(s).strip()]
            sent = 0
            highest_sent = last_uid
            for uid, raw_bytes in messages:
                parsed_meta = email.message_from_bytes(raw_bytes)
                sender_raw = _decode_mime_words(parsed_meta.get("From")).lower()
                if any(pat in sender_raw for pat in ignored):
                    highest_sent = max(highest_sent, uid)
                    continue
                await self._post_email(channel, uid, raw_bytes, ping_text=ping_text)
                highest_sent = max(highest_sent, uid)
                sent += 1

            await self.config.last_uid.set(highest_sent)
            await self.config.routed_count.set(int(cfg.get("routed_count") or 0) + sent)
            return sent

    @commands.group(name="gmail", aliases=["gmailroute"], invoke_without_command=True)
    @commands.is_owner()
    async def cmd_gmail(self, ctx: commands.Context) -> None:
        """View GmailRoute status and commands (Owner only)."""
        if ctx.invoked_subcommand is not None:
            return
        cfg = await self.config.all()
        ch = f"<#{cfg['channel_id']}>" if cfg.get("channel_id") else "Not set"
        pw_set = "Configured" if cfg.get("app_password") else "Not set"
        ping = []
        if cfg.get("ping_role_id"):
            ping.append(f"<@&{cfg['ping_role_id']}>")
        if cfg.get("ping_user_id"):
            ping.append(f"<@{cfg['ping_user_id']}>")

        embed = discord.Embed(
            title="📧 GmailRoute Status",
            color=0x10B981 if cfg.get("enabled") else 0x64748B,
            timestamp=datetime.datetime.now(datetime.timezone.utc),
        )
        embed.add_field(name="Enabled", value="✅ Yes" if cfg.get("enabled") else "⏸️ No", inline=True)
        embed.add_field(name="Account", value=f"`{_mask_email(cfg.get('gmail_address') or '')}`", inline=True)
        embed.add_field(name="App Password", value=f"`{pw_set}`", inline=True)
        embed.add_field(name="Route Channel", value=ch, inline=True)
        embed.add_field(name="Folder / Poll", value=f"`{cfg.get('folder')}` / `{cfg.get('poll_seconds')}s`", inline=True)
        embed.add_field(name="Routed / Last UID", value=f"`{cfg.get('routed_count', 0)}` / `{cfg.get('last_uid', 0)}`", inline=True)
        if ping:
            embed.add_field(name="Ping", value=" ".join(ping), inline=True)
        if cfg.get("last_error"):
            embed.add_field(name="Last Error", value=f"`{cfg['last_error']}`", inline=False)

        p = ctx.clean_prefix
        embed.add_field(
            name="Commands (Owner Only)",
            value=(
                f"`{p}gmail setup <email> <app_password> [#channel]`\n"
                f"`{p}gmail channel <#channel>` • `{p}gmail folder <INBOX>` • `{p}gmail interval <sec>`\n"
                f"`{p}gmail ping <@role|@user|clear>` • `{p}gmail enable` / `disable`\n"
                f"`{p}gmail check` • `{p}gmail test` • `{p}gmail latest [1-3]`"
            ),
            inline=False,
        )
        await ctx.send(embed=embed)

    @cmd_gmail.command(name="setup")
    @commands.is_owner()
    async def cmd_gmail_setup(
        self,
        ctx: commands.Context,
        gmail_address: str,
        app_password: str,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        """Configure Gmail IMAP (use a 16-char Google App Password) and target channel."""
        if ctx.guild and getattr(ctx, "message", None):
            try:
                if ctx.channel.permissions_for(ctx.guild.me).manage_messages:
                    await ctx.message.delete()
            except Exception:
                pass

        clean_email = gmail_address.strip()
        clean_pw = app_password.replace(" ", "").strip()
        target_ch = channel or (ctx.channel if isinstance(ctx.channel, discord.TextChannel) else None)

        async with ctx.typing():
            folder = await self.config.folder()
            try:
                uid_validity, tip_uid, _ = await asyncio.to_thread(
                    _imap_fetch_new, clean_email, clean_pw, folder, 0, 0
                )
            except Exception as err:
                await ctx.send(
                    f"❌ Gmail IMAP login failed: `{type(err).__name__}: {str(err)[:160]}`\n"
                    "Make sure IMAP is enabled in Gmail and you are using a **Google App Password** (not your main password)."
                )
                return

        await self.config.gmail_address.set(clean_email)
        await self.config.app_password.set(clean_pw)
        if target_ch:
            await self.config.channel_id.set(target_ch.id)
        await self.config.uid_validity.set(uid_validity)
        await self.config.last_uid.set(tip_uid)
        await self.config.last_error.set("")
        await self.config.enabled.set(True)

        ch_label = target_ch.mention if target_ch else "not set (use `gmail channel #channel`)"
        await ctx.send(
            f"✅ GmailRoute connected to `{_mask_email(clean_email)}` and enabled!\n"
            f"• Routing new emails in `{folder}` → {ch_label} (cursor at UID `{tip_uid}`)."
        )

    @cmd_gmail.command(name="channel")
    @commands.is_owner()
    async def cmd_gmail_channel(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        """Set the Discord channel where incoming emails are posted."""
        await self.config.channel_id.set(channel.id)
        await ctx.send(f"✅ GmailRoute will post new emails to {channel.mention}.")

    @cmd_gmail.command(name="folder")
    @commands.is_owner()
    async def cmd_gmail_folder(self, ctx: commands.Context, *, folder: str = "INBOX") -> None:
        """Set the Gmail IMAP folder to watch (default: INBOX)."""
        clean = folder.strip()
        await self.config.folder.set(clean)
        await self.config.last_uid.set(0)
        await ctx.send(f"✅ GmailRoute folder set to `{clean}` (cursor reset to latest).")

    @cmd_gmail.command(name="interval")
    @commands.is_owner()
    async def cmd_gmail_interval(self, ctx: commands.Context, seconds: int) -> None:
        """Set poll interval in seconds (15-3600)."""
        clamped = max(15, min(3600, int(seconds)))
        await self.config.poll_seconds.set(clamped)
        await ctx.send(f"✅ GmailRoute poll interval set to `{clamped}s`.")

    @cmd_gmail.command(name="ping")
    @commands.is_owner()
    async def cmd_gmail_ping(
        self,
        ctx: commands.Context,
        target: Union[discord.Role, discord.Member, discord.User, str],
    ) -> None:
        """Set a role or user to ping on new emails, or 'clear'."""
        if isinstance(target, str) and target.strip().lower() in ("clear", "none", "off"):
            await self.config.ping_role_id.set(0)
            await self.config.ping_user_id.set(0)
            await ctx.send("🧹 Cleared GmailRoute ping target.")
            return
        if isinstance(target, discord.Role):
            await self.config.ping_role_id.set(target.id)
            await ctx.send(f"✅ GmailRoute will ping role **{target.name}**.")
        elif isinstance(target, (discord.Member, discord.User)):
            await self.config.ping_user_id.set(target.id)
            await ctx.send(f"✅ GmailRoute will ping user **{target}**.")
        else:
            await ctx.send("Pass a `@role`, `@user`, or `clear`.")

    @cmd_gmail.command(name="enable", aliases=["on", "start"])
    @commands.is_owner()
    async def cmd_gmail_enable(self, ctx: commands.Context) -> None:
        """Enable GmailRoute background polling."""
        await self.config.enabled.set(True)
        await ctx.send("✅ GmailRoute polling enabled.")

    @cmd_gmail.command(name="disable", aliases=["off", "stop"])
    @commands.is_owner()
    async def cmd_gmail_disable(self, ctx: commands.Context) -> None:
        """Pause GmailRoute background polling."""
        await self.config.enabled.set(False)
        await ctx.send("⏸️ GmailRoute polling paused.")

    @cmd_gmail.command(name="check")
    @commands.is_owner()
    async def cmd_gmail_check(self, ctx: commands.Context) -> None:
        """Check Gmail right now and route any new emails."""
        async with ctx.typing():
            try:
                sent = await self._check_once()
                await ctx.send(f"✅ Checked Gmail — routed `{sent}` new email(s).")
            except Exception as err:
                await ctx.send(f"❌ Check failed: `{type(err).__name__}: {str(err)[:160]}`")

    @cmd_gmail.command(name="test")
    @commands.is_owner()
    async def cmd_gmail_test(self, ctx: commands.Context) -> None:
        """Test Gmail IMAP login and channel access."""
        cfg = await self.config.all()
        if not cfg.get("gmail_address") or not cfg.get("app_password"):
            await ctx.send("⚠️ Set Gmail credentials first with `gmail setup <email> <app_password> #channel`.")
            return
        async with ctx.typing():
            try:
                uid_validity, tip_uid, _ = await asyncio.to_thread(
                    _imap_fetch_new,
                    cfg["gmail_address"],
                    cfg["app_password"],
                    cfg.get("folder") or "INBOX",
                    0,
                    0,
                )
                ch_id = int(cfg.get("channel_id") or 0)
                ch_ok = self.bot.get_channel(ch_id) is not None if ch_id else False
                await ctx.send(
                    f"✅ IMAP OK (`{_mask_email(cfg['gmail_address'])}`, UIDVALIDITY `{uid_validity}`, tip UID `{tip_uid}`)\n"
                    f"• Target channel: {'✅ ready' if ch_ok else '⚠️ not set / not cached'}"
                )
            except Exception as err:
                await ctx.send(f"❌ IMAP test failed: `{type(err).__name__}: {str(err)[:160]}`")

    @cmd_gmail.command(name="latest")
    @commands.is_owner()
    async def cmd_gmail_latest(self, ctx: commands.Context, count: int = 1) -> None:
        """Fetch and post the latest 1-3 emails to the configured channel."""
        cfg = await self.config.all()
        if not cfg.get("gmail_address") or not cfg.get("app_password") or not cfg.get("channel_id"):
            await ctx.send("⚠️ Configure Gmail and target channel first (`gmail setup`).")
            return
        ch = self.bot.get_channel(int(cfg["channel_id"])) or await self.bot.fetch_channel(int(cfg["channel_id"]))
        async with ctx.typing():
            _val, msgs = await asyncio.to_thread(
                _imap_fetch_latest, cfg["gmail_address"], cfg["app_password"], cfg.get("folder") or "INBOX", count
            )
            for uid, raw in msgs:
                await self._post_email(ch, uid, raw)
        await ctx.send(f"✅ Posted `{len(msgs)}` latest email(s) to {ch.mention}.")

    @cmd_gmail.group(name="ignore", invoke_without_command=True)
    @commands.is_owner()
    async def cmd_gmail_ignore(self, ctx: commands.Context) -> None:
        """List ignored sender patterns (skipped when routing emails)."""
        if ctx.invoked_subcommand is not None:
            return
        ignored = await self.config.ignore_senders() or []
        if not ignored:
            await ctx.send("No ignored senders configured.")
            return
        await ctx.send("**Ignored Gmail Senders:**\n" + "\n".join(f"• `{s}`" for s in ignored))

    @cmd_gmail_ignore.command(name="add")
    @commands.is_owner()
    async def cmd_gmail_ignore_add(self, ctx: commands.Context, *, pattern: str) -> None:
        """Ignore emails whose From header contains this email/domain."""
        clean = pattern.strip().lower()
        async with self.config.ignore_senders() as lst:
            if clean not in lst:
                lst.append(clean)
        await ctx.send(f"✅ Added `{clean}` to ignored senders.")

    @cmd_gmail_ignore.command(name="remove", aliases=["rm", "del"])
    @commands.is_owner()
    async def cmd_gmail_ignore_remove(self, ctx: commands.Context, *, pattern: str) -> None:
        """Remove a sender pattern from the ignore list."""
        clean = pattern.strip().lower()
        async with self.config.ignore_senders() as lst:
            if clean in lst:
                lst.remove(clean)
                await ctx.send(f"🗑️ Removed `{clean}` from ignored senders.")
                return
        await ctx.send(f"ℹ️ `{clean}` was not in the ignore list.")
