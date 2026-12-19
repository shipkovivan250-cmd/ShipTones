import io
import os
import re
import string
import subprocess
import sys
import urllib.request

from config import BASE_DIR, logger

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None

# ============================================================
# СИСТЕМНЫЕ УТИЛИТЫ
# ============================================================
def find_removable_drives():
    """ФИКС: os.path.exists() на сетевом диске может зависнуть на много секунд,
    если сеть недоступна. GetLogicalDrives() читает битовую маску из ОС
    напрямую, не трогая файловую систему — не может зависнуть."""
    if sys.platform == "win32":
        try:
            import ctypes
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            drives = [f"{chr(65 + i)}:" for i in range(26) if bitmask & (1 << i)]
            return drives or ["❌ Флешка не найдена"]
        except Exception:
            pass

    drives = []
    for letter in string.ascii_uppercase:
        if os.path.exists(f"{letter}:\\"):
            drives.append(f"{letter}:")
    return drives or ["❌ Флешка не найдена"]

def check_internet(timeout=5):
    try:
        urllib.request.urlopen("https://www.youtube.com", timeout=timeout)
        return True
    except Exception:
        return False

def find_ffmpeg():
    """ФИКС: yt-dlp требует ПАПКУ с ffmpeg, а не путь к exe.
    shutil.which возвращает exe → берём os.path.dirname."""
    import glob as _glob
    candidates = [
        getattr(sys, "_MEIPASS", ""),  # папка, куда PyInstaller распаковывает вшитые файлы (onefile)
        str(BASE_DIR),
        r"C:\ffmpeg\bin",
        r"C:\Program Files\ffmpeg\bin",
        r"G:\ffmpeg-8.1.2-essentials_build\bin",
        r"D:\ffmpeg\bin",
    ]
    # динамически ищем папки ffmpeg-* рядом с программой
    candidates += _glob.glob(str(BASE_DIR / "ffmpeg-*"))

    for path in candidates:
        ff = os.path.join(path, "ffmpeg.exe")
        if os.path.isfile(ff):
            return path  # возвращаем ПАПКУ

    import shutil
    exe_path = shutil.which("ffmpeg")
    if exe_path:
        return os.path.dirname(exe_path)  # ФИКС: только папка!
    return None

def update_ytdlp():
    """Фишка 14: авто-обновление yt-dlp. Возвращает (ok, сообщение)."""
    if getattr(sys, "frozen", False):
        try:
            from config import DATA_DIR
            from ytdlp_runtime import update_ytdlp_runtime
            return update_ytdlp_runtime(DATA_DIR, logger)
        except Exception as e:
            logger.exception("update_ytdlp failed")
            return False, f"Не удалось обновить yt-dlp: {e}"
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"],
                           capture_output=True, text=True, timeout=180)
        last = (r.stdout or r.stderr or "").strip().splitlines()
        ok = r.returncode == 0
        msg = last[-1] if last else ("готово" if ok else f"pip завершился с кодом {r.returncode}")
        if not ok:
            logger.error(f"update_ytdlp: pip rc={r.returncode}: {r.stderr[-1000:] if r.stderr else ''}")
        return ok, msg
    except Exception as e:
        logger.error(f"update_ytdlp: {e}")
        return False, str(e)

def open_folder(path):
    """Открыть папку в системном файловом менеджере (Проводнике)."""
    if not path:
        return
    try:
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as e:
        logger.error(f"Не удалось открыть папку {path}: {e}")

# ============================================================
# СТРОКИ И ХЭШИ
# ============================================================
def clean_filename(name: str, fallback: str = "Unknown Track") -> str:
    if not name:
        return fallback
    cleaned = "".join(c for c in name if c.isalnum() or c in ' _-()[]\'').strip()
    cleaned = cleaned[:100].rstrip(" ")
    return cleaned if cleaned else fallback

def normalize_url(url: str) -> str:
    """Переписывает ТОЛЬКО youtube-домены, не ломает ytsearch1:-запросы"""
    url = url.strip()
    url = re.sub(r'://www\.youtube\.com', '://youtube.com', url)
    url = re.sub(r'://music\.youtube\.com', '://youtube.com', url)
    return url


def classify_failure_reason(errors=(), exc_texts=(), rc=None, leftovers=()) -> str:
    """Короткая понятная причина сбоя загрузки для лога в приложении.

    Технические подробности (полный текст ошибок yt-dlp, rc, трассировки)
    остаются в файле shiptones.log; в UI попадает только эта фраза.
    """
    parts = [str(x) for x in errors if x]
    parts += [str(x) for x in exc_texts if x]
    text = " ".join(parts).lower()

    def has(*keys):
        return any(k in text for k in keys)

    if text:
        if has("age-restricted", "age restricted", "confirm your age",
               "inappropriate for some users", "age gate"):
            return "ограничение по возрасту"
        if has("private video", "this video is private", "video is private"):
            return "видео приватное (доступ ограничен)"
        if has("members-only", "members only", "join this channel",
               "channel's members", "membership", "premium members",
               "music premium", "premium exclusive"):
            return "доступно только участникам канала"
        if has("not available in your country", "not available in your region",
               "geo-restrict", "geo restrict", "in your country"):
            return "недоступно в вашем регионе"
        if has("confirm you're not a bot", "confirm you are not a bot",
               "not a bot", "sign in to confirm", "sign in to", "use --cookies",
               "cookies-from-browser", "login required", "please sign in",
               "sign in if you", "registered users", "authentication",
               "requires login"):
            return "YouTube требует вход или проверку (бот-защита)"
        if has("page needs to be reloaded", "some android client", "sabr",
               "signature solving failed", "challenge solving failed",
               "nsig", "unable to solve", "n challenge", "player response"):
            return "YouTube изменил защиту — попробуйте позже или обновите приложение"
        if has("unable to extract", "failed to parse", "unexpected response"):
            return "не удалось разобрать данные YouTube (возможно, нужно обновить приложение)"
        if has("requested format is not available", "format is not available",
               "no video formats found", "no formats found", "no suitable format"):
            return "не найден подходящий аудиоформат"
        if has("live event", "premieres in", "upcoming", "is live",
               "live stream", "will begin", "premiere"):
            return "прямой эфир или премьера (ещё недоступно)"
        if has("copyright", "claimed by", "blocked the video"):
            return "заблокировано правообладателем"
        if has("drm", "digital rights"):
            return "защищено DRM (скачивание запрещено)"
        if has("http error 429", "too many requests", "rate limit",
               "rate-limit"):
            return "слишком много запросов — попробуйте позже"
        if has("http error 403", "403: forbidden", "forbidden"):
            return "YouTube запретил доступ (403)"
        if has("http error 404", "404: not found"):
            return "видео не найдено (404)"
        if has("http error 5", "500: internal", "service unavailable",
               "bad gateway"):
            return "сервер YouTube временно недоступен"
        if has("video unavailable", "this video is unavailable",
               "video has been removed", "has been removed",
               "account associated with this video has been terminated",
               "no longer available", "deleted video",
               "this video does not exist"):
            return "видео недоступно (удалено или скрыто)"
        if has("timed out", "timeout", "read operation timed out"):
            return "превышено время ожидания"
        if has("ssl", "eof occurred", "connection reset", "connection refused",
               "connection aborted", "network is unreachable",
               "name resolution", "getaddrinfo", "unable to download api page",
               "urlopen error", "proxy", "no route to host", "network error"):
            return "ошибка сети или соединения"
        if has("fragment"):
            return "не удалось скачать фрагменты трека"
        if has("postprocessing", "ffmpeg", "conversion failed",
               "error opening output", "invalid data found"):
            return "ошибка конвертации или обработки файла"
        if has("unsupported url", "is not a valid url", "invalid url",
               "incomplete youtube id", "invalid video id"):
            return "некорректная ссылка или ID"
        if has("unable to download video data", "unable to download",
               "download failed", "gave up after", "giving up after"):
            return "ошибка загрузки данных с YouTube"
        if has("no space left", "disk full", "not enough space"):
            return "на диске недостаточно места"
        if has("permission denied", "access is denied", "errno 13"):
            return "нет прав на запись в папку назначения"
        if has("file name too long", "filename too long", "errno 36"):
            return "слишком длинное имя файла или пути"
        if has("no such file or directory", "errno 2"):
            return "папка или файл не найдены"

    names = " ".join(str(x).lower() for x in leftovers if x)
    if ".part" in names or "frag" in names:
        return "загрузка оборвалась — остался недокачанный файл"
    return "не удалось скачать (подробности в shiptones.log)"

def hash_file_fast(path, chunk_size: int = 2 * 1024 * 1024):
    """Хэш начало+конец файла — защита от коллизий одинаковых заголовков"""
    from pathlib import Path
    import hashlib
    p = Path(path)
    if not p.exists():
        return None
    h = hashlib.md5()
    try:
        size = p.stat().st_size
        with open(p, 'rb') as f:
            h.update(f.read(chunk_size))
            if size > chunk_size * 2:
                f.seek(-chunk_size, 2)
                h.update(f.read(chunk_size))
        return h.hexdigest()
    except Exception as e:
        logger.error(f"Ошибка хэширования {p}: {e}")
        return None

# ============================================================
# ОБЛОЖКИ (автомобильно-дружелюбные: 500×500 JPEG baseline ≤150 КБ)
# ============================================================

# Кэш «для этого видео нет maxresdefault», чтобы не слать HEAD-запросы
# по одному и тому же video_id при каждом треке плейлиста.
_NO_MAXRES_CACHE: set[str] = set()


def get_youtube_thumbnail_url(video_id: str) -> str:
    """URL обложки YouTube.
    hqdefault.jpg (480×360) существует у любого видео — отдаём его сразу,
    без цикла из 3 HEAD-запросов. maxresdefault пробуем одним коротким
    HEAD-запросом как апгрейд качества; отрицательный результат кэшируем
    по video_id, чтобы не повторять неудачные попытки.
    """
    hq_url = f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"
    if video_id in _NO_MAXRES_CACHE:
        return hq_url
    maxres_url = f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg"
    try:
        req = urllib.request.Request(maxres_url, headers={'User-Agent': 'Mozilla/5.0'}, method='HEAD')
        with urllib.request.urlopen(req, timeout=3) as response:
            length = response.getheader('Content-Length')
            if length is None or int(length) > 10000:
                return maxres_url
    except Exception:
        _NO_MAXRES_CACHE.add(video_id)
    return hq_url


def prepare_cover_jpeg(image_data: bytes, max_kb: int = 45, size=(320, 320)) -> bytes | None:
    """Общий пайплайн обложки для автомобильных ГУ (LADA EnjoY Pro и старые
    магнитолы): обрезка по центру (ImageOps.fit) → маленький квадрат
    320×320 → baseline JPEG (4:2:0) с деградацией качества, а если в лимит
    не уложились — уменьшаем сторону (320 → 256 → 192). Итог ≤ max_kb КБ.
    Возвращает готовые JPEG-байты или None (Pillow не установлен, битая
    картинка или не уложились в лимит размера).
    """
    if Image is None or ImageOps is None:
        return None
    try:
        img = Image.open(io.BytesIO(image_data)).convert('RGB')
        # YouTube-превью не квадратные (обычно 16:9) — ImageOps.fit обрезает
        # по центру, сохраняя пропорции, без искажений.
        # ФИКС: Image.Resampling появился только с Pillow >= 9.1 — на старых
        # версиях (например, старый Pillow в Chaquopy/Android) используем Image.LANCZOS.
        Resampling = getattr(Image, "Resampling", Image)
        base_side = max(size) if size else 320
        sides = [base_side]
        for smaller in (256, 192, 160):
            if smaller < base_side:
                sides.append(smaller)

        jpeg_data = b""
        for side in sides:
            fitted = ImageOps.fit(img, (side, side), Resampling.LANCZOS)
            quality = 80
            while quality >= 20:
                buf = io.BytesIO()
                # subsampling=2 (4:2:0) — максимальная совместимость с
                # декодерами старых ГУ; optimize уменьшает размер без потерь.
                fitted.save(buf, format='JPEG', quality=quality,
                            optimize=True, subsampling=2)
                jpeg_data = buf.getvalue()
                if len(jpeg_data) / 1024 <= max_kb:
                    return jpeg_data
                quality -= 10
        if jpeg_data and len(jpeg_data) / 1024 <= max_kb:
            return jpeg_data
        logger.info(f"Обложка не уложилась в {max_kb} КБ — пропуск")
        return None
    except Exception as e:
        logger.error(f"Ошибка подготовки обложки: {e}")
        return None


# --- низкоуровневое встраивание уже подготовленного JPEG (без сети) -------

def _embed_mp3_cover(audio_path: str, jpeg_data: bytes) -> bool:
    from mutagen.mp3 import MP3
    from mutagen.id3 import APIC
    audio = MP3(audio_path)
    if audio.tags is None:
        audio.add_tags()
    audio.tags.delall('APIC')
    audio.tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=jpeg_data))
    # ID3v2.3 — читается старыми ГУ (LADA EnjoY Pro), v2.4 может игнорироваться.
    audio.save(v2_version=3)
    return True


def _embed_mp4_cover(audio_path: str, jpeg_data: bytes) -> bool:
    from mutagen.mp4 import MP4, MP4Cover
    audio = MP4(audio_path)
    if audio.tags is None:
        audio.add_tags()
    audio.tags['covr'] = [MP4Cover(jpeg_data, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()
    return True


def _embed_opus_cover(audio_path: str, jpeg_data: bytes) -> bool:
    from mutagen.flac import Picture
    from mutagen.oggopus import OggOpus
    import base64
    pic = Picture()
    pic.type = 3
    pic.mime = 'image/jpeg'
    pic.desc = 'Cover'
    pic.data = jpeg_data
    pic.width, pic.height, pic.depth = 500, 500, 24
    audio = OggOpus(audio_path)
    audio.tags['METADATA_BLOCK_PICTURE'] = [base64.b64encode(pic.write()).decode('ascii')]
    audio.save()
    return True


def _embed_flac_cover(audio_path: str, jpeg_data: bytes) -> bool:
    from mutagen.flac import FLAC, Picture
    pic = Picture()
    pic.type = 3
    pic.mime = 'image/jpeg'
    pic.desc = 'Cover'
    pic.data = jpeg_data
    pic.width, pic.height, pic.depth = 500, 500, 24
    audio = FLAC(audio_path)
    audio.clear_pictures()
    audio.add_picture(pic)
    audio.save()
    return True


def embed_cover_jpeg(audio_path: str, jpeg_data: bytes) -> bool:
    """Встроить подготовленные JPEG-байты в файл подходящим для формата способом.
    .webm (формат Original) — обложка невозможна без вложений Matroska,
    явно пропускаем с информацией в лог (без спама ошибок).
    """
    ext = os.path.splitext(audio_path)[1].lower()
    try:
        if ext == '.mp3':
            return _embed_mp3_cover(audio_path, jpeg_data)
        if ext in ('.m4a', '.aac', '.mp4'):
            return _embed_mp4_cover(audio_path, jpeg_data)
        if ext in ('.opus', '.ogg'):
            return _embed_opus_cover(audio_path, jpeg_data)
        if ext == '.flac':
            return _embed_flac_cover(audio_path, jpeg_data)
        if ext in ('.webm', '.mkv'):
            logger.info(
                f"Обложка пропущена для {os.path.basename(audio_path)}: "
                f"формат {ext} не хранит вложенные обложки (Matroska).")
            return False
        logger.warning(
            f"Обложка: неподдерживаемый формат {ext} для {os.path.basename(audio_path)}")
        return False
    except Exception as e:
        logger.error(f"Ошибка обложки {os.path.basename(audio_path)}: {e}")
        return False


def fetch_cover_jpeg(video_id: str) -> bytes | None:
    """Скачать обложку YouTube и подготовить JPEG (параллельно скачиванию).
    Возвращает готовые JPEG-байты или None — обложка пропущена для трека.
    """
    try:
        url = get_youtube_thumbnail_url(video_id)
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as response:
            img_data = response.read()
        return prepare_cover_jpeg(img_data)
    except Exception as e:
        logger.info(f"Обложка не получена для {video_id}: {e}")
        return None


def embed_car_friendly_cover(audio_path: str, image_url: str) -> bool:
    """Обложка для автомобильной магнитолы: скачать → подготовить → встроить.
    Сохранена для обратной совместимости и ручного вызова.
    """
    if Image is None:
        return False
    try:
        if not os.path.exists(audio_path):
            return False
        req = urllib.request.Request(image_url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as response:
            img_data = response.read()
        jpeg_data = prepare_cover_jpeg(img_data)
        if jpeg_data is None:
            logger.warning(
                f"Обложка не уложилась в лимит (≤45 КБ) для {os.path.basename(audio_path)}. Пропуск.")
            return False
        logger.info(f"Обложка: {os.path.basename(audio_path)} — "
                    f"{len(jpeg_data) / 1024:.0f} КБ, 320×320 JPEG")

        # Отдельные картинки (cover.jpg / <Трек>.jpg) рядом с аудиофайлом НЕ
        # пишем. По официальному руководству LADA EnjoY Pro c Яндекс Авто
        # (yandex.ru/support/auto-for-lada) ММС берёт обложку из встроенного
        # тега файла (APIC/covr) и из интернета, отдельные .jpg рядом с треком
        # она не читает — раньше они только захламляли флешку.
        return embed_cover_jpeg(audio_path, jpeg_data)
    except Exception as e:
        logger.error(f"Ошибка обложки {os.path.basename(audio_path)}: {e}")
        return False