"""Control the DenuvoWatch Node sidecar from inside the bot.

Two deployment modes are detected automatically:

* external — the sidecar runs as a service (for example the systemd unit in
  ``denuvowatch-sidecar.service``).  The cog asks it to exit through
  ``POST /admin/restart`` and the service manager starts it again.
* managed — nothing is listening and a sidecar checkout is available.  The
  cog spawns ``node server.js`` as a child process itself and restarts it
  when needed.  No sudo, no systemctl.

``[p]denuvowatch sidecar update`` refreshes the sidecar files from the GitHub
repo and restarts it, so the whole update loop stays in Discord.
"""

from __future__ import annotations

import asyncio
import io
import os
import tarfile
import urllib.parse
from pathlib import Path
from typing import Optional

DEFAULT_SIDECAR_DIRS = ("/opt/denuvowatch-sidecar",)
DEFAULT_PROVIDER_URL = "https://gmrc.wudrm.com"
SIDECAR_REPO = "Sablinova/Sablinova-Cogs"
SIDECAR_REF = "main"
SKIP_DIRS = {"node_modules", "data"}
SKIP_FILES = {".gitignore"}


def find_sidecar_dir(explicit: str = "", extra_candidates=()) -> Optional[Path]:
    """First directory that looks like a sidecar checkout (has server.js)."""
    candidates = []
    if explicit:
        candidates.append(explicit)
    env_dir = os.environ.get("DENUVOWATCH_SIDECAR_DIR", "")
    if env_dir:
        candidates.append(env_dir)
    candidates.extend(str(p) for p in extra_candidates)
    candidates.extend(DEFAULT_SIDECAR_DIRS)
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if (path / "server.js").is_file() and (path / "package.json").is_file():
            return path
    return None


def sidecar_env(base_url: str, data_dir: Path, token: str = "", provider_url: str = "") -> dict:
    """Environment for a cog-spawned sidecar, derived from the bridge settings."""
    parsed = urllib.parse.urlparse(base_url or "http://127.0.0.1:8731")
    env = dict(os.environ)
    env.setdefault("SIDECAR_HOST", parsed.hostname or "127.0.0.1")
    env.setdefault("SIDECAR_PORT", str(parsed.port or 8731))
    env.setdefault("SIDECAR_DATA", str(data_dir))
    env.setdefault("MANIFEST_PROVIDER_URL", provider_url or DEFAULT_PROVIDER_URL)
    if token:
        env["SIDECAR_TOKEN"] = token
    return env


def extract_sidecar_tarball(tar_bytes: bytes, target_dir: Path) -> int:
    """Write the ``sidecar/`` tree from a GitHub repo tarball into ``target_dir``.

    Only regular files under the top-level ``<repo>/sidecar/`` prefix are
    written.  ``data/``, ``node_modules/`` and git metadata are left alone,
    and unsafe member names are ignored.  Returns the number of files written.
    """
    target = target_dir.resolve()
    written = 0
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            parts = Path(member.name).parts
            if len(parts) < 3 or parts[1] != "sidecar":
                continue
            rel = Path(*parts[2:])
            if any(part in SKIP_DIRS or part.startswith(".git") for part in rel.parts):
                continue
            if rel.name in SKIP_FILES:
                continue
            dest = (target / rel).resolve()
            try:
                dest.relative_to(target)
            except ValueError:
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Atomic per-file replace so a crash mid-update never truncates a source file.
            tmp = dest.with_name(f".{dest.name}.tmp-{os.getpid()}")
            tmp.write_bytes(src.read())
            os.replace(tmp, dest)
            written += 1
    return written


class SidecarSupervisor:
    """Keeps the sidecar alive and restarts it on request."""

    def __init__(
        self,
        bridge,
        session,
        log=print,
        sidecar_dir: str = "",
        extra_candidates=(),
        repo: str = SIDECAR_REPO,
        ref: str = SIDECAR_REF,
    ):
        self.bridge = bridge
        self.session = session
        self.log = log
        here = Path(__file__).resolve().parent
        self.dir = find_sidecar_dir(
            sidecar_dir,
            extra_candidates=(*extra_candidates, here / "sidecar", here.parent / "sidecar"),
        )
        self.repo = repo
        self.ref = ref
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._watch_task: Optional[asyncio.Task] = None
        self._respawn_task: Optional[asyncio.Task] = None
        self._stopping = False
        self.managed = False

    # ── state ─────────────────────────────────────────────────────────────
    @property
    def pid(self) -> Optional[int]:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            return proc.pid
        return None

    @property
    def mode(self) -> str:
        """Whether the bot owns the running sidecar or relies on an external service."""
        return "managed" if self.pid else "external"

    # ── spawning ──────────────────────────────────────────────────────────
    async def ensure_running(self) -> str:
        """Make sure something answers /health; spawn node if nothing does."""
        health = await self.bridge.health()
        if health.get("ok"):
            return "external"
        if self.dir is None:
            return "unavailable"
        return await self._spawn()

    async def _spawn(self) -> str:
        if self.dir is None:
            return "unavailable"
        if self.pid:
            return "managed"
        env = sidecar_env(
            self.bridge.base_url,
            self.dir / "data",
            token=self.bridge.token,
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                "node",
                str(self.dir / "server.js"),
                cwd=str(self.dir),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except Exception as err:
            self.log(f"[DenuvoWatch] Could not spawn sidecar: {err}")
            return "failed"
        self._proc = proc
        self.managed = True
        self._stopping = False
        self._watch_task = asyncio.create_task(self._watch(proc))
        self.log(f"[DenuvoWatch] Spawned sidecar pid {proc.pid} from {self.dir}")
        if await self._wait_up(20.0):
            return "managed"
        return "spawned-not-ready"

    async def _watch(self, proc: asyncio.subprocess.Process) -> None:
        """Log child output and respawn it if it dies unexpectedly."""
        try:
            if proc.stdout is not None:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    self.log(f"[sidecar] {line.decode('utf-8', 'replace').rstrip()}")
        except asyncio.CancelledError:
            return
        await proc.wait()
        if self._proc is not proc:
            return
        self._proc = None
        if self._stopping or not self.managed:
            return
        self.log(f"[DenuvoWatch] Sidecar exited with code {proc.returncode}; respawning")
        self._respawn_task = asyncio.create_task(self._respawn())

    async def _respawn(self, delay: float = 2.0) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if not self._stopping and self.dir is not None and not self.pid:
            await self._spawn()

    async def _terminate_child(self, timeout: float = 5.0) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            self._proc = None
            return
        self._stopping = True
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        except ProcessLookupError:
            pass
        finally:
            self._stopping = False
            if self._proc is proc:
                self._proc = None

    async def stop(self) -> None:
        """Stop a cog-spawned sidecar (cog unload/reload). External ones stay up."""
        for task in (self._respawn_task, self._watch_task):
            if task is not None and not task.done():
                task.cancel()
        if self.managed:
            await self._terminate_child()

    # ── health polling ────────────────────────────────────────────────────
    async def _wait_up(self, timeout: float = 30.0, interval: float = 0.5) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            health = await self.bridge.health()
            if health.get("ok"):
                return True
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(interval)

    async def _wait_replaced(self, old_pid, timeout: float = 15.0, interval: float = 0.3) -> bool:
        """Wait until /health belongs to a restarted process (saw it down or new pid)."""
        deadline = asyncio.get_running_loop().time() + timeout
        saw_down = False
        while True:
            health = await self.bridge.health()
            new_pid = health.get("pid")
            if not health.get("ok"):
                saw_down = True
            elif saw_down or (new_pid is not None and new_pid != old_pid):
                return True
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(interval)

    # ── restart ───────────────────────────────────────────────────────────
    async def restart(self, timeout: float = 60.0) -> tuple[bool, str]:
        """Restart the sidecar whether it is cog-managed or service-managed."""
        # Managed child: terminate and spawn a fresh process.
        if self.pid:
            await self._terminate_child()
            status = await self._spawn()
            if status in ("managed",):
                return True, "Sidecar restarted (managed process)."
            if status == "spawned-not-ready":
                return False, "Sidecar spawned but /health did not come up within 20s."
            return False, f"Sidecar restart failed ({status})."

        health = await self.bridge.health()
        if health.get("ok"):
            # External service: ask it to exit; systemd/cog brings it back.
            old_pid = health.get("pid")
            try:
                await self.bridge.restart_sidecar()
            except Exception as err:
                return False, f"Sidecar refused restart request: {err}"
            if await self._wait_replaced(old_pid, timeout=min(timeout, 15.0)):
                return True, "Sidecar restarted (external service)."
            # Timed out waiting for a replacement. If something answers now it
            # was a very fast restart that we could not attribute to a new pid.
            health = await self.bridge.health()
            if health.get("ok"):
                return True, "Sidecar restarted (external service)."
            # No service manager restarted it; adopt it as a managed child.
            if self.dir is not None:
                status = await self._spawn()
                if status == "managed":
                    return True, "Sidecar restarted (now managed by the cog)."
                if status == "spawned-not-ready":
                    return False, "Sidecar spawned but /health did not come up within 20s."
                return False, f"Sidecar exited but did not come back ({status})."
            return False, (
                "Sidecar exited but did not come back. It is not under a service "
                "manager and no sidecar directory was found to spawn it."
            )

        # Not running at all.
        if self.dir is not None:
            status = await self._spawn()
            if status == "managed":
                return True, "Sidecar started (managed process)."
            if status == "spawned-not-ready":
                return False, "Sidecar spawned but /health did not come up within 20s."
            return False, f"Could not start sidecar ({status})."
        return False, (
            "Sidecar is not running and no sidecar checkout was found "
            "(set DENUVOWATCH_SIDECAR_DIR or install it in /opt/denuvowatch-sidecar)."
        )

    # ── update from GitHub ────────────────────────────────────────────────
    async def update_from_repo(self, timeout: float = 60.0) -> tuple[bool, str]:
        """Pull the latest sidecar/ files from GitHub, then restart the sidecar."""
        target = self.dir or find_sidecar_dir(
            "",
            extra_candidates=(
                Path(__file__).resolve().parent / "sidecar",
                Path(__file__).resolve().parent.parent / "sidecar",
            ),
        )
        if target is None:
            return False, "No sidecar directory found to update."
        self.dir = target

        url = f"https://codeload.github.com/{self.repo}/tar.gz/refs/heads/{self.ref}"
        try:
            async with self.session.get(url, timeout=60) as resp:
                if resp.status != 200:
                    return False, f"GitHub responded HTTP {resp.status} for {self.repo}@{self.ref}."
                tar_bytes = await resp.read()
        except Exception as err:
            return False, f"Could not download sidecar from GitHub: {err}"

        try:
            written = extract_sidecar_tarball(tar_bytes, target)
        except Exception as err:
            return False, f"Could not extract sidecar files: {err}"
        if not written:
            return False, "Downloaded archive contained no sidecar files."

        # Dependencies are required to run; install them once if missing.
        if not (target / "node_modules").is_dir():
            try:
                proc = await asyncio.create_subprocess_exec(
                    "npm", "install", "--omit=dev",
                    cwd=str(target),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                await asyncio.wait_for(proc.communicate(), timeout=300)
                if proc.returncode != 0:
                    return False, f"Updated {written} files but `npm install` failed (exit {proc.returncode})."
            except Exception as err:
                return False, f"Updated {written} files but could not run `npm install`: {err}"

        ok, message = await self.restart(timeout=timeout)
        if ok:
            return True, f"Updated {written} sidecar file(s) from {self.repo}@{self.ref}. {message}"
        hint = ""
        if "404" in message:
            hint = (
                " The running sidecar predates /admin/restart; restart it manually "
                "once, then future updates work from Discord."
            )
        return False, f"Updated {written} sidecar file(s), but restart failed: {message}{hint}"
