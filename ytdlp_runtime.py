"""Обновление yt-dlp внутри собранного ShipTones.exe.

В .exe Python-пакет yt-dlp зашит внутрь PyInstaller-архива, поэтому pip его
обновить не может. Скачиваем официальный pure-python wheel с PyPI,
распаковываем в %APPDATA%\\ShipTones\\yt_dlp_runtime\\versions\\<версия>\\
и подключаем meta-path finder ДО первого импорта yt_dlp. Старые версии
хранятся до следующего запуска и чистятся при активации новой.
"""
import hashlib
import importlib.abc
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PYPI_JSON_URL = "https://pypi.org/pypi/yt-dlp/json"
RUNTIME_DIRNAME = "yt_dlp_runtime"
_ACTIVE_FINDER = None


def parse_version(v):
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:3])


def _runtime_root(data_dir):
    return Path(data_dir) / RUNTIME_DIRNAME


def _versions_dir(data_dir):
    return _runtime_root(data_dir) / "versions"


def _pointer_path(data_dir):
    return _runtime_root(data_dir) / "active.txt"


def read_version_from_package(pkg_dir):
    vf = Path(pkg_dir) / "yt_dlp" / "version.py"
    try:
        text = vf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", text)
    return m.group(1) if m else None


def get_active_override_version(data_dir):
    """Версия активного распакованного yt-dlp или None."""
    try:
        ver = _pointer_path(data_dir).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not ver or not re.fullmatch(r"[0-9A-Za-z._-]+", ver):
        return None
    pkg = _versions_dir(data_dir) / ver
    if (pkg / "yt_dlp" / "__init__.py").is_file() and (pkg / "yt_dlp" / "version.py").is_file():
        return ver
    return None


class _OverrideFinder(importlib.abc.MetaPathFinder):
    def __init__(self, root):
        self.root = Path(root)

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "yt_dlp" and not fullname.startswith("yt_dlp."):
            return None
        parts = fullname.split(".")
        base = self.root.joinpath(*parts)
        init = base / "__init__.py"
        if init.is_file():
            return importlib.util.spec_from_file_location(
                fullname, str(init), submodule_search_locations=[str(base)])
        py = base.parent / (base.name + ".py")
        if py.is_file():
            return importlib.util.spec_from_file_location(fullname, str(py))
        return None


def activate_runtime_override(data_dir, logger=None):
    """Регистрирует override ДО импорта yt_dlp. Возвращает версию или None."""
    global _ACTIVE_FINDER
    if "yt_dlp" in sys.modules:
        if logger:
            logger.info("yt_dlp_runtime: yt_dlp уже импортирован, override не применяется")
        return None
    ver = get_active_override_version(data_dir)
    if not ver:
        return None
    root = _versions_dir(data_dir) / ver
    if _ACTIVE_FINDER is not None:
        try:
            sys.meta_path.remove(_ACTIVE_FINDER)
        except ValueError:
            pass
    _ACTIVE_FINDER = _OverrideFinder(root)
    sys.meta_path.insert(0, _ACTIVE_FINDER)
    # Чистим старые версии и недокачанные .tmp (текущая уже выбрана).
    try:
        for child in _versions_dir(data_dir).iterdir():
            if child.name == ver:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
    except OSError:
        pass
    if logger:
        logger.info(f"yt_dlp_runtime: подключён обновлённый yt-dlp {ver} ({root / 'yt_dlp'})")
    return ver


def fetch_latest_info(timeout=20):
    req = urllib.request.Request(
        PYPI_JSON_URL,
        headers={"User-Agent": "ShipTones-Updater", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    version = data.get("info", {}).get("version")
    if not version:
        raise RuntimeError("PyPI не вернул версию yt-dlp")
    wheel = None
    for u in data.get("urls", []):
        name = (u.get("filename") or "").lower()
        if name.endswith(".whl") and (u.get("packagetype") == "bdist_wheel" or "py3-none-any" in name):
            if "py3-none-any" in name:
                wheel = u
                break
            if wheel is None:
                wheel = u
    if not wheel:
        raise RuntimeError("PyPI не вернул wheel-файл yt-dlp")
    return {
        "version": str(version),
        "url": wheel["url"],
        "size": int(wheel.get("size") or 0),
        "sha256": (wheel.get("digests") or {}).get("sha256") or "",
    }


def _extract_ytdlp_wheel(wheel_path, dest_dir, expected_version=None):
    """Распаковывает только пакет yt_dlp/ из wheel, защищаясь от path traversal."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    with zipfile.ZipFile(wheel_path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if info.is_dir() or not name.startswith("yt_dlp/"):
                continue
            if name.startswith("/") or ".." in name.split("/"):
                continue
            target = (dest / name).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    pkg = dest / "yt_dlp"
    if not (pkg / "__init__.py").is_file() or not (pkg / "version.py").is_file():
        raise RuntimeError("в wheel yt-dlp нет пакета yt_dlp")
    actual = read_version_from_package(dest)
    if expected_version and actual and actual != expected_version:
        raise RuntimeError(f"версия в wheel ({actual}) не совпадает с ожидаемой ({expected_version})")
    return actual or expected_version


def install_wheel(data_dir, wheel_url, version, sha256="", expected_size=0,
                  timeout=120, logger=None):
    """Скачивает wheel, безопасно распаковывает и атомарно переключает active.txt."""
    versions = _versions_dir(data_dir)
    versions.mkdir(parents=True, exist_ok=True)
    final = versions / version
    tmp_root = Path(tempfile.mkdtemp(prefix=f".tmp-{version}-", dir=versions))
    wheel_path = tmp_root / "yt_dlp.whl"
    try:
        req = urllib.request.Request(wheel_url, headers={"User-Agent": "ShipTones-Updater"})
        h = hashlib.sha256()
        total_read = 0
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(wheel_path, "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                total_read += len(chunk)
        if expected_size and total_read != int(expected_size):
            raise RuntimeError("размер wheel не совпадает с ожидаемым")
        if sha256 and h.hexdigest().lower() != sha256.lower():
            raise RuntimeError("контрольная сумма wheel не совпадает")
        pkg_dir = tmp_root / "pkg"
        actual = _extract_ytdlp_wheel(wheel_path, pkg_dir, expected_version=version)
        if not actual:
            raise RuntimeError("не удалось определить версию yt-dlp в wheel")
        if final.exists():
            shutil.rmtree(final, ignore_errors=True)
        os.replace(pkg_dir, final)
        # Атомарно переключаем указатель активной версии.
        root = _runtime_root(data_dir)
        ptr = _pointer_path(data_dir)
        tmp_ptr = root / f".active-{os.getpid()}.tmp"
        tmp_ptr.write_text(actual, encoding="utf-8")
        os.replace(tmp_ptr, ptr)
        if logger:
            logger.info(f"yt_dlp_runtime: установлен yt-dlp {actual} в {final}")
        return actual
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def current_ytdlp_version():
    try:
        import yt_dlp.version as v
        return getattr(v, "__version__", "") or ""
    except Exception:
        return ""


def update_ytdlp_runtime(data_dir, logger=None, timeout=120):
    """Обновляет yt-dlp до последней версии с PyPI. Возвращает (ok, сообщение)."""
    try:
        current = current_ytdlp_version()
        info = fetch_latest_info(timeout=min(timeout, 30))
        latest = info["version"]
        if current and parse_version(latest) <= parse_version(current):
            return True, f"yt-dlp уже последней версии ({current})"
        installed = install_wheel(
            data_dir, info["url"], latest,
            sha256=info.get("sha256", ""), expected_size=info.get("size", 0),
            timeout=timeout, logger=logger,
        )
        return True, (
            f"yt-dlp обновлён до {installed} — перезапустите ShipTones, "
            f"чтобы применить (сейчас используется {current or 'встроенная'})"
        )
    except Exception as e:
        if logger:
            logger.error(f"update_ytdlp: не удалось обновить yt-dlp: {e}")
        return False, f"Не удалось обновить yt-dlp: {e}"
