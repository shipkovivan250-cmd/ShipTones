import glob
import hashlib
import json
import os
import shutil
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


def _wait_process_exit(pid, timeout=90):
    """Ждёт завершения процесса по PID (Windows, без сторонних библиотек)."""
    if not pid or pid <= 0:
        return True
    if sys.platform != "win32":
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
            time.sleep(0.25)
        return False
    try:
        import ctypes
        SYNCHRONIZE = 0x00100000
        WAIT_OBJECT_0 = 0x00000000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
        if not handle:
            return True  # процесс уже завершён
        try:
            res = kernel32.WaitForSingleObject(handle, int(timeout * 1000))
            return res == WAIT_OBJECT_0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return True


def _launch_restarted_app(exe_path):
    """Запускает обновлённый ShipTones отдельным процессом без консоли."""
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    return subprocess.Popen(
        [exe_path],
        cwd=os.path.dirname(exe_path) or None,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
    )


def run_apply_update_helper(new_exe_path, old_exe_path, old_pid):
    """Служебный режим --apply-update (запускается как копия/экземпляр exe
    без окна): дожидается выхода старого процесса, атомарно подменяет exe
    (старый -> .update-old, новый -> старое имя), перезапускает приложение.
    Старый файл .update-old удалит уже новый процесс при старте."""
    try:
        pid = int(old_pid)
    except (TypeError, ValueError):
        pid = 0
    backup = old_exe_path + ".update-old"
    staging = old_exe_path + ".update-new"
    _log_updater(f"helper start pid={os.getpid()} wait_old={pid} old={old_exe_path} new={new_exe_path}")
    try:
        if pid > 0:
            _wait_process_exit(pid, 90)
        if not os.path.isfile(new_exe_path):
            raise RuntimeError("скачанный файл обновления не найден")
        # Сначала копируем новый exe рядом со старым: если копирование сорвётся,
        # установленный exe останется целым.
        shutil.copyfile(new_exe_path, staging)
        if os.path.getsize(staging) != os.path.getsize(new_exe_path):
            raise RuntimeError("размер скопированного обновления не совпадает")

        last_err = None
        replaced = False
        for _ in range(120):
            try:
                if os.path.exists(backup):
                    os.remove(backup)
                os.replace(old_exe_path, backup)
                try:
                    os.replace(staging, old_exe_path)
                except Exception:
                    try:
                        os.replace(backup, old_exe_path)
                    except OSError:
                        pass
                    raise
                replaced = True
                break
            except OSError as e:
                last_err = e
                time.sleep(0.5)
        if not replaced:
            raise RuntimeError(f"не удалось заменить exe: {last_err}")

        try:
            os.remove(new_exe_path)
        except OSError:
            pass
        _log_updater(f"updated {old_exe_path} -> {os.path.getsize(old_exe_path)} bytes")

        try:
            _launch_restarted_app(old_exe_path)
        except Exception as e:
            _log_updater(f"relaunch failed: {e}; restoring old exe")
            try:
                if os.path.exists(backup):
                    os.replace(backup, old_exe_path)
                _launch_restarted_app(old_exe_path)
            except Exception as e2:
                _log_updater(f"restore/relaunch old failed: {e2}; backup kept: {backup}")
            return 1
        return 0
    except Exception as e:
        _log_updater(f"helper failed: {e}")
        try:
            if os.path.exists(staging):
                os.remove(staging)
        except OSError:
            pass
        return 1


def cleanup_startup_leftovers(retries=80):
    """Вызывается в фоне при старте: убирает .update-old/.update-new после
    самообновления и старые временные файлы обновлений."""
    cleanup_stale_updates()
    if not getattr(sys, "frozen", False):
        return
    exe = sys.executable
    for suffix in (".update-old", ".update-new"):
        path = exe + suffix
        if not os.path.exists(path):
            continue
        for _ in range(retries):
            try:
                os.remove(path)
                break
            except OSError:
                time.sleep(0.25)


def apply_update_and_restart(new_exe_path):
    """Запускает скрытый помощник (этот же exe с флагом --apply-update):
    он дожидается выхода текущего процесса, подменяет установленный exe
    новым и перезапускает приложение. Никаких PowerShell/консольных окон.
    Вызывающий код должен закрыть окно/выйти из приложения."""
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Автообновление доступно только в собранном .exe, не при запуске из исходников")
    if not new_exe_path or not os.path.isfile(new_exe_path):
        raise RuntimeError("Скачанный файл обновления не найден")

    current_exe = sys.executable
    # Проверяем права на запись в папку с exe ДО закрытия приложения,
    # чтобы показать понятную ошибку в UI.
    probe = current_exe + ".write-test"
    try:
        with open(probe, "wb") as f:
            f.write(b"")
        os.remove(probe)
    except OSError:
        raise RuntimeError(
            "Нет прав на запись в папку с ShipTones.exe — перенесите exe в папку "
            "с правами записи (например, Загрузки) или запустите от администратора")

    logger.info(f"update: запуск скрытого помощника замены {current_exe} <- {new_exe_path}")
    _log_updater(f"start helper pid={os.getpid()} old={current_exe} new={new_exe_path}")

    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_NO_WINDOW = 0x08000000
    try:
        subprocess.Popen(
            [current_exe, "--apply-update", new_exe_path, current_exe, str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except Exception as e:
        logger.exception("update: не удалось запустить помощник замены")
        _log_updater(f"failed to start helper: {e}")
        raise RuntimeError(f"Не удалось запустить установку обновления: {e}")
