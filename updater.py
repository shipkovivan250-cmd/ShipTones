import base64
import glob
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from config import APP_VERSION, DATA_DIR, GITHUB_REPO, logger

API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
UPDATER_LOG = DATA_DIR / "updater.log"


def _parse_version(v):
    v = (v or "").strip().lstrip("vV")
    parts = []
    for p in v.split("."):
        digits = "".join(c for c in p if c.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def _log_updater(message):
    """Пишет диагностику самообновления в updater.log (переживает перезапуск)."""
    try:
        with open(UPDATER_LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def check_for_update(timeout=8):
    """Возвращает:
      - {"version", "notes", "url", "size", "sha256"} — если на GitHub есть релиз новее;
      - None — если установлена последняя версия (или в релизе нет .exe);
      - {"error": "..."} — если не удалось проверить (сеть/API), чтобы UI не врал
        «установлена последняя версия» при обрыве связи."""
    try:
        req = urllib.request.Request(
            API_URL,
            headers={"User-Agent": "ShipTones-Updater", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)

        tag = data.get("tag_name", "")
        if _parse_version(tag) <= _parse_version(APP_VERSION):
            return None

        asset = next((a for a in data.get("assets", []) if a.get("name", "").lower().endswith(".exe")), None)
        if not asset:
            logger.info(f"check_for_update: в релизе {tag} нет .exe")
            return None

        digest = asset.get("digest") or ""
        if digest.lower().startswith("sha256:"):
            digest = digest.split(":", 1)[1]
        logger.info(
            f"check_for_update: доступна v{tag.lstrip('vV')} (текущая {APP_VERSION}), "
            f"размер {asset.get('size', 0)}")
        return {
            "version": tag,
            "notes": (data.get("body") or "")[:500],
            "url": asset["browser_download_url"],
            "size": asset.get("size", 0),
            "sha256": digest,
        }
    except Exception as e:
        logger.info(f"check_for_update: обновление недоступно ({e})")
        return {"error": _friendly_net_error(e)}


def _friendly_net_error(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (403, 429):
            return f"GitHub ограничил запросы (HTTP {e.code})"
        return f"GitHub ответил HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"нет связи с GitHub ({e.reason})"
    return str(e) or type(e).__name__


def cleanup_stale_updates(max_age_seconds=6 * 3600):
    """Удаляет старые временные файлы обновления, оставшиеся после сбоя."""
    try:
        folder = tempfile.gettempdir()
        now = time.time()
        for pattern in ("ShipTones_update_*.exe", "ShipTones_update_*.bat"):
            for path in glob.glob(os.path.join(folder, pattern)):
                try:
                    if now - os.path.getmtime(path) >= max_age_seconds:
                        os.remove(path)
                except OSError:
                    pass
    except Exception:
        pass


def download_update(url, on_progress=None, timeout=300, expected_size=0, expected_sha256=""):
    """Скачивает exe новой версии во временный файл и возвращает путь к нему.
    Если известны размер/sha256 из GitHub API — проверяет их до возврата."""
    fd, dest = tempfile.mkstemp(prefix="ShipTones_update_", suffix=".exe")
    os.close(fd)
    req = urllib.request.Request(url, headers={"User-Agent": "ShipTones-Updater"})
    digest = hashlib.sha256()
    read = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as f:
            headers = getattr(resp, "headers", None)
            total = int((headers.get("Content-Length") if headers else 0) or 0) or int(expected_size or 0)
            chunk_size = 256 * 1024
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                digest.update(chunk)
                read += len(chunk)
                if on_progress and total:
                    on_progress(min(100, read * 100 // total))
        if expected_size and read != int(expected_size):
            raise RuntimeError(f"размер скачанного файла {read} не совпадает с ожидаемым {expected_size}")
        if expected_sha256 and digest.hexdigest().lower() != expected_sha256.strip().lower():
            raise RuntimeError("контрольная сумма скачанного обновления не совпадает")
        return dest
    except Exception:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise


def _ps_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


def _build_apply_script(new_exe_path, old_exe_path, pid, log_path, restart=True):
    """Скрипт PowerShell для замены exe после выхода процесса.
    Пути передаются внутри -EncodedCommand (UTF-16LE), поэтому кириллица и
    пробелы в путях (например, E:\\Загрузки\\ShipTones.exe) не ломаются."""
    restart_line = (
        f"Start-Process -FilePath {_ps_quote(old_exe_path)} "
        f"-WorkingDirectory {_ps_quote(os.path.dirname(old_exe_path))}\n"
        if restart else ""
    )
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"$new = {_ps_quote(new_exe_path)}\n"
        f"$old = {_ps_quote(old_exe_path)}\n"
        f"$log = {_ps_quote(log_path)}\n"
        f"$pidOld = {int(pid)}\n"
        "function Write-UpdaterLog([string]$m) {\n"
        "  try { Add-Content -LiteralPath $log -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m) -Encoding UTF8 } catch {}\n"
        "}\n"
        "# Ждём завершения старого процесса (до 90 с).\n"
        "$deadline = (Get-Date).AddSeconds(90)\n"
        "while ((Get-Process -Id $pidOld -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) {\n"
        "  Start-Sleep -Milliseconds 250\n"
        "}\n"
        "$staging = $old + '.update'\n"
        "$ok = $false\n"
        "for ($i = 1; $i -le 120; $i++) {\n"
        "  try {\n"
        "    Copy-Item -LiteralPath $new -Destination $staging -Force\n"
        "    if ((Get-Item -LiteralPath $staging).Length -ne (Get-Item -LiteralPath $new).Length) { throw 'size mismatch' }\n"
        "    Move-Item -LiteralPath $staging -Destination $old -Force\n"
        "    $ok = $true\n"
        "    break\n"
        "  } catch {\n"
        "    if ($i -eq 120) { Write-UpdaterLog ('replace failed: ' + $_.Exception.Message) }\n"
        "    Start-Sleep -Milliseconds 500\n"
        "  }\n"
        "}\n"
        "if ($ok) {\n"
        "  Write-UpdaterLog ('updated ' + $old + ' -> ' + (Get-Item -LiteralPath $old).Length + ' bytes')\n"
        "  Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue\n"
        f"  {restart_line}"
        "} else {\n"
        "  Write-UpdaterLog 'update apply failed after retries'\n"
        "  Remove-Item -LiteralPath $staging -Force -ErrorAction SilentlyContinue\n"
        "  exit 1\n"
        "}\n"
    )


def apply_update_and_restart(new_exe_path):
    """Запускает отдельный PowerShell-помощник: он дожидается выхода текущего
    процесса, подменяет установленный exe новым и перезапускает приложение.
    Вызывающий код должен закрыть окно/выйти из приложения."""
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Автообновление доступно только в собранном .exe, не при запуске из исходников")
    if not new_exe_path or not os.path.isfile(new_exe_path):
        raise RuntimeError("Скачанный файл обновления не найден")

    current_exe = sys.executable
    script = _build_apply_script(new_exe_path, current_exe, os.getpid(), str(UPDATER_LOG))
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")

    powershell = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.isfile(powershell):
        powershell = "powershell.exe"

    logger.info(f"update: запуск помощника замены {current_exe} <- {new_exe_path}")
    _log_updater(f"start replace pid={os.getpid()} old={current_exe} new={new_exe_path}")

    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_NO_WINDOW = 0x08000000
    try:
        # DETACHED_PROCESS с Windows PowerShell не работает (молча выходит с кодом 0),
        # поэтому скрываем консоль через CREATE_NO_WINDOW.
        subprocess.Popen(
            [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except Exception as e:
        logger.exception("update: не удалось запустить помощник замены")
        _log_updater(f"failed to start replacer: {e}")
        raise RuntimeError(f"Не удалось запустить установку обновления: {e}")
