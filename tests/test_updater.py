import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest import mock

import pytest

import updater
import ytdlp_runtime


def test_parse_version_orders_releases():
    assert updater._parse_version("v1.2.25") > updater._parse_version("1.2.24")
    assert updater._parse_version("1.2.24") == updater._parse_version("1.2.24")
    assert updater._parse_version("") == (0, 0, 0)


class _FakeResp(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(body)
        self._headers = headers or {}

    def getheader(self, name, default=None):
        return self._headers.get(name, default)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_check_for_update_returns_error_not_false_latest():
    with mock.patch.object(updater.urllib.request, "urlopen", side_effect=OSError("boom")):
        res = updater.check_for_update()
    assert isinstance(res, dict) and res.get("error")


def test_check_for_update_newer_release_and_same_release():
    payload = {
        "tag_name": "v9.9.9",
        "body": "notes",
        "assets": [{
            "name": "ShipTones.exe",
            "browser_download_url": "https://example.invalid/ShipTones.exe",
            "size": 12345,
            "digest": "sha256:" + "ab" * 32,
        }],
    }
    with mock.patch.object(updater.urllib.request, "urlopen",
                           return_value=_FakeResp(json.dumps(payload).encode())):
        res = updater.check_for_update()
    assert res["version"] == "v9.9.9"
    assert res["size"] == 12345
    assert res["sha256"] == "ab" * 32

    same = dict(payload, tag_name="v" + updater.APP_VERSION)
    with mock.patch.object(updater.urllib.request, "urlopen",
                           return_value=_FakeResp(json.dumps(same).encode())):
        assert updater.check_for_update() is None


def test_download_update_verifies_hash_and_size(tmp_path):
    src = tmp_path / "new.exe"
    payload = b"MZ" + b"x" * 1000
    src.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    progress = []
    dest = updater.download_update(
        src.as_uri(), on_progress=progress.append,
        expected_size=len(payload), expected_sha256=sha,
    )
    try:
        assert Path(dest).read_bytes() == payload
        assert progress and progress[-1] == 100
    finally:
        os.remove(dest)

    with pytest.raises(RuntimeError):
        updater.download_update(src.as_uri(), expected_size=len(payload),
                                expected_sha256="00" * 32)
    with pytest.raises(RuntimeError):
        updater.download_update(src.as_uri(), expected_size=len(payload) + 1)


def test_apply_update_spawns_hidden_self_helper_not_powershell(tmp_path, monkeypatch):
    new_file = tmp_path / "new.exe"
    new_file.write_bytes(b"MZ")
    fake_old = tmp_path / "E" / "Загрузки" / "ShipTones.exe"
    fake_old.parent.mkdir(parents=True)
    monkeypatch.setattr(updater, "UPDATER_LOG", tmp_path / "updater.log")
    monkeypatch.setattr(updater.sys, "frozen", True, raising=False)
    monkeypatch.setattr(updater.sys, "executable", str(fake_old))
    captured = {}
    monkeypatch.setattr(updater.subprocess, "Popen",
                        lambda cmd, **kw: captured.update(cmd=cmd, kw=kw))
    updater.apply_update_and_restart(str(new_file))
    cmd = captured["cmd"]
    assert cmd[0] == str(fake_old)
    assert cmd[1] == "--apply-update"
    assert cmd[2] == str(new_file)
    assert cmd[3] == str(fake_old)
    assert not any("powershell" in str(x).lower() for x in cmd)
    flags = captured["kw"]["creationflags"]
    assert flags & 0x08000000  # CREATE_NO_WINDOW
    assert flags & 0x00000200  # CREATE_NEW_PROCESS_GROUP


def test_apply_update_helper_replaces_exe_unicode_path_and_leaves_backup(tmp_path, monkeypatch):
    old_dir = tmp_path / "Загрузки"
    old_dir.mkdir()
    old = old_dir / "ShipTones.exe"
    old.write_bytes(b"OLD_EXE")
    new = tmp_path / "новый.exe"
    new.write_bytes(b"NEW_EXE_DATA")
    log = tmp_path / "updater.log"
    monkeypatch.setattr(updater, "UPDATER_LOG", log)
    dead = subprocess.Popen(["cmd", "/c", "exit"])
    dead.wait()
    launched = []
    monkeypatch.setattr(updater, "_launch_restarted_app", lambda p: launched.append(p))

    rc = updater.run_apply_update_helper(str(new), str(old), str(dead.pid))
    assert rc == 0
    assert old.read_bytes() == b"NEW_EXE_DATA"
    assert not new.exists()
    assert Path(str(old) + ".update-old").read_bytes() == b"OLD_EXE"
    assert not Path(str(old) + ".update-new").exists()
    assert launched == [str(old)]
    assert "updated" in log.read_text(encoding="utf-8")


def test_apply_update_helper_missing_new_keeps_old(tmp_path, monkeypatch):
    old = tmp_path / "ShipTones.exe"
    old.write_bytes(b"OLD")
    monkeypatch.setattr(updater, "UPDATER_LOG", tmp_path / "updater.log")
    dead = subprocess.Popen(["cmd", "/c", "exit"])
    dead.wait()
    launched = []
    monkeypatch.setattr(updater, "_launch_restarted_app", lambda p: launched.append(p))
    rc = updater.run_apply_update_helper(str(tmp_path / "missing.exe"), str(old), str(dead.pid))
    assert rc == 1
    assert old.read_bytes() == b"OLD"
    assert not launched


def test_cleanup_startup_leftovers_removes_backup_and_staging(tmp_path, monkeypatch):
    old = tmp_path / "ShipTones.exe"
    old.write_bytes(b"x")
    backup = Path(str(old) + ".update-old")
    backup.write_bytes(b"old")
    staging = Path(str(old) + ".update-new")
    staging.write_bytes(b"tmp")
    monkeypatch.setattr(updater.sys, "frozen", True, raising=False)
    monkeypatch.setattr(updater.sys, "executable", str(old))
    monkeypatch.setattr(updater, "cleanup_stale_updates", lambda *a, **k: None)
    updater.cleanup_startup_leftovers(retries=2)
    assert not backup.exists()
    assert not staging.exists()


def test_wait_process_exit_waits_for_real_process():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
    try:
        assert updater._wait_process_exit(p.pid, 5) is True
        assert p.poll() is not None
    finally:
        if p.poll() is None:
            p.kill()
    assert updater._wait_process_exit(999999, 1) is True


def test_main_dispatches_apply_update_helper(monkeypatch):
    import main as main_module
    captured = {}
    monkeypatch.setattr(sys, "argv",
                        ["ShipTones.exe", "--apply-update", "new.exe", "old.exe", "1234"])
    monkeypatch.setattr(updater, "run_apply_update_helper",
                        lambda new, old, pid: captured.update(new=new, old=old, pid=pid) or 0)
    assert main_module.main() == 0
    assert captured == {"new": "new.exe", "old": "old.exe", "pid": "1234"}


def _make_wheel(path, version="2099.1.2", extra_members=None):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("yt_dlp/__init__.py", "MARKER = 'override'\n")
        zf.writestr("yt_dlp/version.py", f'__version__ = "{version}"\n')
        zf.writestr("yt_dlp-2099.1.2.dist-info/METADATA", "Name: yt-dlp\n")
        for name, data in (extra_members or {}).items():
            zf.writestr(name, data)
    return path


def test_extract_wheel_only_package_and_blocks_traversal(tmp_path):
    whl = _make_wheel(tmp_path / "w.whl", extra_members={"../evil.txt": "bad"})
    dest = tmp_path / "out"
    ver = ytdlp_runtime._extract_ytdlp_wheel(whl, dest, expected_version="2099.1.2")
    assert ver == "2099.1.2"
    assert (dest / "yt_dlp" / "__init__.py").is_file()
    assert (dest / "yt_dlp" / "version.py").is_file()
    assert not (dest / "yt_dlp-2099.1.2.dist-info").exists()
    assert not (tmp_path / "evil.txt").exists()
    with pytest.raises(RuntimeError):
        ytdlp_runtime._extract_ytdlp_wheel(whl, tmp_path / "out2", expected_version="1.0.0")


def test_install_wheel_sets_active_pointer_and_update_flow(tmp_path, monkeypatch):
    whl = _make_wheel(tmp_path / "yt_dlp-2099.1.2-py3-none-any.whl")
    data = whl.read_bytes()
    info = {
        "version": "2099.1.2",
        "url": whl.as_uri(),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    monkeypatch.setattr(ytdlp_runtime, "fetch_latest_info", lambda timeout=20: dict(info))
    monkeypatch.setattr(ytdlp_runtime, "current_ytdlp_version", lambda: "2000.1.1")
    ok, msg = ytdlp_runtime.update_ytdlp_runtime(tmp_path)
    assert ok and "2099.1.2" in msg and "перезапустите" in msg.lower()
    assert ytdlp_runtime.get_active_override_version(tmp_path) == "2099.1.2"
    pkg = tmp_path / "yt_dlp_runtime" / "versions" / "2099.1.2" / "yt_dlp"
    assert (pkg / "__init__.py").is_file()

    monkeypatch.setattr(ytdlp_runtime, "current_ytdlp_version", lambda: "2099.1.2")
    ok, msg = ytdlp_runtime.update_ytdlp_runtime(tmp_path)
    assert ok and "последней версии" in msg

    # Ошибка сети/распаковки возвращает (False, сообщение), не бросает.
    monkeypatch.setattr(ytdlp_runtime, "current_ytdlp_version", lambda: "1.0")
    bad = dict(info, sha256="00" * 32)
    monkeypatch.setattr(ytdlp_runtime, "fetch_latest_info", lambda timeout=20: bad)
    ok, msg = ytdlp_runtime.update_ytdlp_runtime(tmp_path)
    assert not ok and "Не удалось обновить yt-dlp" in msg


def test_activate_runtime_override_wins_over_installed_ytdlp(tmp_path):
    ver = "2099.1.2"
    pkg = tmp_path / "yt_dlp_runtime" / "versions" / ver / "yt_dlp"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("MARKER = 42\n", encoding="utf-8")
    (pkg / "version.py").write_text(f'__version__ = "{ver}"\n', encoding="utf-8")
    old = tmp_path / "yt_dlp_runtime" / "versions" / "2000.0.1" / "yt_dlp"
    old.mkdir(parents=True)
    (tmp_path / "yt_dlp_runtime" / "active.txt").write_text(ver, encoding="utf-8")

    repo = str(Path(__file__).resolve().parent.parent)
    code = (
        "import sys\n"
        f"sys.path.insert(0, {repo!r})\n"
        "from ytdlp_runtime import activate_runtime_override\n"
        f"activate_runtime_override(r{str(tmp_path)!r})\n"
        "import yt_dlp, yt_dlp.version\n"
        "print(yt_dlp.version.__version__)\n"
        "print(yt_dlp.__file__)\n"
        "print(getattr(yt_dlp, 'MARKER', None))\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert lines[0] == ver
    assert ver in lines[1] and str(tmp_path) in lines[1]
    assert lines[2] == "42"
    assert not old.exists()
