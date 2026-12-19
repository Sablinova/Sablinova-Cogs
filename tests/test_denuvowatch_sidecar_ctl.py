import io
import json
import tarfile

import pytest

from denuvowatch import sidecar_ctl


def _make_tarball(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_find_sidecar_dir_prefers_explicit_then_extra(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar_ctl, "DEFAULT_SIDECAR_DIRS", ())
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    (explicit / "server.js").write_text("// explicit")
    (explicit / "package.json").write_text("{}")

    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "server.js").write_text("// extra")
    (extra / "package.json").write_text("{}")

    monkeypatch.delenv("DENUVOWATCH_SIDECAR_DIR", raising=False)
    assert sidecar_ctl.find_sidecar_dir(str(explicit), extra_candidates=(extra,)) == explicit
    assert sidecar_ctl.find_sidecar_dir("", extra_candidates=(extra,)) == extra
    assert sidecar_ctl.find_sidecar_dir(str(tmp_path / "missing"), extra_candidates=(extra,)) == extra


def test_find_sidecar_dir_uses_env_and_validates_files(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar_ctl, "DEFAULT_SIDECAR_DIRS", ())
    env_dir = tmp_path / "envsidecar"
    env_dir.mkdir()
    (env_dir / "server.js").write_text("// env")
    # package.json missing: not a valid sidecar dir
    monkeypatch.setenv("DENUVOWATCH_SIDECAR_DIR", str(env_dir))
    assert sidecar_ctl.find_sidecar_dir("", extra_candidates=()) is None

    (env_dir / "package.json").write_text("{}")
    assert sidecar_ctl.find_sidecar_dir("", extra_candidates=()) == env_dir


def test_extract_sidecar_tarball_writes_only_sidecar_files(tmp_path):
    target = tmp_path / "sidecar"
    data_dir = target / "data"
    data_dir.mkdir(parents=True)
    keep = data_dir / "depotkeys.local.json"
    keep.write_text('{"keep": true}')
    existing = target / "old.txt"
    existing.write_text("still here")

    tar_bytes = _make_tarball(
        {
            "Sablinova-Cogs-main/sidecar/server.js": b"new server",
            "Sablinova-Cogs-main/sidecar/src/steam/provider.js": b"new provider",
            "Sablinova-Cogs-main/sidecar/test/provider.test.mjs": b"new test",
            "Sablinova-Cogs-main/sidecar/data/depotkeys.local.json": b"overwrite attempt",
            "Sablinova-Cogs-main/sidecar/node_modules/pkg/index.js": b"skip me",
            "Sablinova-Cogs-main/sidecar/.gitignore": b"skip me",
            "Sablinova-Cogs-main/sidecar/../../evil.txt": b"escape attempt",
            "Sablinova-Cogs-main/README.md": b"not sidecar",
        }
    )

    written = sidecar_ctl.extract_sidecar_tarball(tar_bytes, target)
    assert written == 3
    assert (target / "server.js").read_text() == "new server"
    assert (target / "src" / "steam" / "provider.js").read_text() == "new provider"
    assert (target / "test" / "provider.test.mjs").read_text() == "new test"
    assert not (target / "node_modules").exists()
    assert not (target / ".gitignore").exists()
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "sidecar" / "evil.txt").exists()
    assert json.loads(keep.read_text()) == {"keep": True}
    assert existing.read_text() == "still here"


def test_sidecar_env_derives_host_port_data_and_token(monkeypatch, tmp_path):
    for key in (
        "SIDECAR_HOST",
        "SIDECAR_PORT",
        "SIDECAR_DATA",
        "MANIFEST_PROVIDER_URL",
        "SIDECAR_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)

    env = sidecar_ctl.sidecar_env(
        "http://127.0.0.1:9999",
        tmp_path / "data",
        token="secret-token",
    )
    assert env["SIDECAR_HOST"] == "127.0.0.1"
    assert env["SIDECAR_PORT"] == "9999"
    assert env["SIDECAR_DATA"] == str(tmp_path / "data")
    assert env["MANIFEST_PROVIDER_URL"] == sidecar_ctl.DEFAULT_PROVIDER_URL
    assert env["SIDECAR_TOKEN"] == "secret-token"

    env_no_token = sidecar_ctl.sidecar_env("http://0.0.0.0:8731", tmp_path / "data")
    assert "SIDECAR_TOKEN" not in env_no_token
    assert env_no_token["SIDECAR_HOST"] == "0.0.0.0"
    assert env_no_token["SIDECAR_PORT"] == "8731"


class _FakeBridge:
    def __init__(self):
        self.restart_calls = 0

    async def restart_sidecar(self):
        self.restart_calls += 1
        return {"ok": True}


@pytest.mark.asyncio
async def test_supervisor_restart_asks_external_service(tmp_path):
    bridge = _FakeBridge()
    sup = sidecar_ctl.SidecarSupervisor(bridge, None, log=lambda *_: None)
    sup.dir = None
    calls = []

    async def fake_health():
        return {"ok": True, "pid": 10}

    async def fake_wait_replaced(old_pid, timeout=15.0):
        calls.append((old_pid, timeout))
        return True

    bridge.health = fake_health
    sup._wait_replaced = fake_wait_replaced

    ok, message = await sup.restart()
    assert ok is True
    assert "external service" in message
    assert bridge.restart_calls == 1
    assert calls == [(10, 15.0)]

