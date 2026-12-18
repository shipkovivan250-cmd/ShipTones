"""
Модуль загрузки с YouTube/YouTube Music
Использует yt-dlp для извлечения аудио с YouTube и YouTube Music
"""

import os
import re
import time

from concurrent.futures import ThreadPoolExecutor, as_completed

import yt_dlp
from yt_dlp.utils import DownloadCancelled

from config import logger, js_runtime_ydl_opts
from database import DB
from utils import clean_filename, normalize_url, classify_failure_reason
from .youtube_archive import fetch_archived_metadata


class _YtDlpLogAdapter:
    """Мост логов yt-dlp в ФАЙЛОВЫЙ лог приложения (shiptones.log).

    В UI-лог сообщения yt-dlp (warnings/errors, JS-рантайм, EJS, SABR,
    «page needs to be reloaded» и т.п.) НЕ попадают — там только короткие
    понятные строки по трекам. Полный текст ошибок сохраняется в файле,
    а error-сообщения параллельно собираются в ``errors``, чтобы потом
    определить короткую причину сбоя для пользователя.
    """

    def __init__(self, errors=None):
        self._errors = errors if isinstance(errors, list) else []

    def debug(self, msg):
        # quiet=True в yt-dlp шлёт сюда обычные info-сообщения и прогресс —
        # в файл их не тянем, чтобы лог не разрастался до мегабайтов.
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        logger.warning("yt-dlp: %s", str(msg))

    def error(self, msg):
        msg = str(msg)
        logger.error("yt-dlp: %s", msg)
        if isinstance(self._errors, list):
            self._errors.append(msg)



class YouTubeDownloader:
    """Загрузчик треков и плейлистов с YouTube/YouTube Music"""

    def __init__(self, parent_downloader):
        self.parent = parent_downloader
        self.settings = parent_downloader.settings
        self.ffmpeg_path = parent_downloader.ffmpeg_path

    def _log(self, msg):
        self.parent._log(msg)

    def _check_cancel_hook(self, d):
        if self.parent.cancel_event.is_set():
            raise DownloadCancelled("Отменено пользователем")

    # Карта форматов: формат -> (codec, качество по умолчанию, расширение файла)
    CODEC_MAP = {
        "mp3": ("mp3", "320", "mp3"),
        "aac": ("aac", "256", "m4a"),
        "flac": ("flac", "0", "flac"),
        "opus": ("libopus", "160", "opus"),
    }

    @classmethod
    def target_extension(cls, settings):
        """Расширение итогового файла для выбранного формата"""
        fmt = settings.get("format", "aac")
        return cls.CODEC_MAP.get(fmt, cls.CODEC_MAP["aac"])[2]

    def get_ydl_opts(self, quality, playlist_dir, filename_template):
        """Настройки yt-dlp для YouTube/YouTube Music.

        Ключевые принципы качества:
        - скачиваем лучшее аудио (WebM/Opus с YouTube ~128-160 kbps);
        - НЕ применяем никакие audio-фильтры (нормализацию/бас/компрессию)
          без явного запроса пользователя — они ухудшают звук;
        - FLAC не имеет смысла из lossy-источника, поэтому автоматически
          сохраняется оригинальный Opus без перекодирования (lossless).
        """
        selected_format = self.settings.get("format", "aac")
        codec, default_quality, _ext = self.CODEC_MAP.get(
            selected_format, self.CODEC_MAP["aac"])

        if not quality:
            quality = str(self.settings.get("quality", default_quality)) or default_quality

        opts = {
            'ignoreerrors': True,
            'quiet': True,
            'no_warnings': True,
            # Технические сообщения yt-dlp — только в файловый лог shiptones.log.
            'logger': _YtDlpLogAdapter(),
            # Сетевой fallback решателя челленджей (GitHub-релизы yt-dlp-ejs),
            # если локальная версия пакета когда-нибудь разойдётся с yt-dlp.
            'remote_components': ['ejs:github'],
            'ffmpeg_location': self.ffmpeg_path,
            'format': 'bestaudio/best',
            'outtmpl': os.path.join(playlist_dir, filename_template),
            'writethumbnail': False,
            # ФИКС СКОРОСТЫ: манифесты DASH/HLS НЕ пропускаем. Раньше ставили
            # skip: ['dash', 'hls'], из-за чего yt-dlp терял аудио-only потоки
            # (WebM/Opus ~128-160 kbps, itag 251/140) и вынужден был брать «best» —
            # видео+аудио прогрессивный поток. Такой поток больше скачивает и
            # скачивается медленнее, а качество оказывается ниже. bestaudio/best
            # как раз рассчитан на аудио-only DASH-потоки, поэтому манифесты должны
            # быть доступны.
            # Клиенты YouTube: не переопределяем player_client — yt-dlp сам
            # подбирает актуальный набор клиентов. Жёсткий список
            # ['web', 'android', 'tv'] (v1.2.18–1.2.21) к 2026.12 стал
            # попадать на SABR/DRM-эксперименты и падать с «This video is
            # DRM protected» / «The page needs to be reloaded».
            # ФИКС СКОРОСТЫ: socket_timeout=15 был слишком агрессивным для больших
            # плейлистов и медленных сетей — приводил к лишним ретраям/перезапускам.
            'socket_timeout': 30,
            # ФИКС СКОРОСТЫ 2: больше ретраев уменьшает долю «сорванных» треков,
            # которые иначе пришлось бы докачивать заново позже (это дороже, чем
            # пара лишних попыток внутри загрузки).
            'retries': 3,
            'fragment_retries': 5,
            # ФИКС СКОРОСТЫ 2: 8 параллельных фрагментов для фрагментированных
            # форматов (DASH/HLS) — для длинных треков/миксов это кратный прирост;
            # для обычного 3-5-минутного трека безвредно (скачивается 1 чанк).
            'concurrent_fragment_downloads': 8,
            # ФИКС СКОРОСТЫ 2: при параллельных фрагментах недоступный фрагмент
            # НЕЛЬЗЯ тихо пропускать (получился бы «скачок»/дыра в аудио).
            # Правильное поведение — перезапустить попытку, это делает RetryDownload.
            'skip_unavailable_fragments': False,
            # ФИКС СКОРОСТЫ 2: больше буфер чтения (по умолчанию 1024 KiB) —
            # меньше пауз на ожидание сети между чанками.
            'buffersize': 4096,
            'progress_hooks': [self._check_cancel_hook],
        }

        # JS-рантайм для yt-dlp >= 2025.10 (YouTube): на Android — бандловый
        # quickjs (libqjs.so), на десктопе — {} (поведение не меняется).
        opts.update(js_runtime_ydl_opts())

        # FLAC из lossy-источника бессмысленно: сохраняем оригинальный
        # поток (Opus/WebM) БЕЗ перекодирования — максимальное качество.
        if selected_format == "flac":
            return opts

        opts['postprocessors'] = [
            {'key': 'FFmpegExtractAudio', 'preferredcodec': codec,
             'preferredquality': str(quality)},
            {'key': 'FFmpegMetadata'},
        ]

        # Опциональные audio-фильтры применяются ТОЛЬКО если явно включены.
        # По умолчанию выключены, чтобы не портить исходное качество.
        filters = []
        if self.settings.get("normalize_volume"):
            filters.append("loudnorm=I=-14:TP=-1.5:LRA=11")
        if self.settings.get("bass_boost"):
            filters.append("equalizer=f=60:width_type=o:width=2:g=2")
        if self.settings.get("compression"):
            filters.append("acompressor=threshold=-20dB:ratio=2:attack=200:release=1000")
        if self.settings.get("remove_silence"):
            filters.append("silenceremove=start_periods=1:start_duration=0.1:start_threshold=-50dB:detection=peak,"
                           "aformat=dblp,areverse,"
                           "silenceremove=start_periods=1:start_duration=0.1:start_threshold=-50dB:detection=peak,areverse")

        args = ['-vn']  # не переносим видео-поток (обложку) при извлечении
        if filters:
            args += ['-af', ','.join(filters)]
        opts['postprocessor_args'] = {'FFmpegExtractAudio': args}

        return opts

    @staticmethod
    def _track_final_name(entry):
        """Имя файла трека (как в папке) — для логов и ошибок воркеров."""
        entry = entry or {}
        artist = entry.get('artist') or entry.get('uploader') or 'Unknown Artist'
        title = entry.get('track') or entry.get('title') or 'Без названия'
        if " - " in title:
            return clean_filename(title)
        return clean_filename(f"{artist} - {title}")

    @staticmethod
    def _norm_match_text(value):
        """Нормализация названия/имени для строгого сравнения."""
        text = str(value or "").lower().replace("ё", "е")
        text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
        return re.sub(r"\s+", " ", text).strip()

    @classmethod
    def _artist_core(cls, value):
        """Имя исполнителя без служебных суффиксов Topic/VEVO."""
        raw = str(value or "").lower().replace("ё", "е").strip()
        raw = re.sub(r"\s*-\s*topic\s*$", "", raw).strip()
        raw = re.sub(r"\s*[- ]?\s*vevo\s*$", "", raw).strip()
        return cls._norm_match_text(raw)

    @classmethod
    def _verify_replacement_candidate(cls, entry, candidate):
        """Строгая проверка: найденный ролик — тот же самый трек.

        Должны совпасть нормализованное название, канал (по channel_id,
        иначе по нормализованному имени исполнителя/канала) и длительность
        (±2 с). Это отсекает каверы, ремиксы, sped up и чужие загрузки.
        Возвращает (ok, короткая причина для файлового лога).
        """
        if not isinstance(entry, dict) or not isinstance(candidate, dict):
            return False, "некорректные данные"
        cid = str(candidate.get('id') or '')
        old_id = str(entry.get('id') or '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', cid):
            return False, "некорректный ID"
        if cid == old_id:
            return False, "тот же недоступный ID"
        if candidate.get('entries') is not None or candidate.get('_type') == 'playlist':
            return False, "это плейлист, а не трек"
        if candidate.get('live_status') in ('is_live', 'is_upcoming'):
            return False, "прямой эфир или премьера"

        exp_title = entry.get('title') or entry.get('track')
        cand_title = candidate.get('title') or candidate.get('track')
        exp_title_n = cls._norm_match_text(exp_title)
        cand_title_n = cls._norm_match_text(cand_title)
        if not exp_title_n or not cand_title_n or exp_title_n != cand_title_n:
            return False, f"название не совпало ({cand_title!r} != {exp_title!r})"

        exp_channel_id = str(entry.get('channel_id') or '')
        cand_channel_id = str(candidate.get('channel_id') or '')
        if exp_channel_id and cand_channel_id:
            if exp_channel_id != cand_channel_id:
                return False, "другой канал (channel_id не совпал)"
        else:
            exp_names = [entry.get(k) for k in ('artist', 'uploader', 'channel', 'creator')]
            cand_names = [candidate.get(k) for k in ('artist', 'uploader', 'channel', 'creator')]
            exp_full = {cls._norm_match_text(n) for n in exp_names if cls._norm_match_text(n)}
            cand_full = {cls._norm_match_text(n) for n in cand_names if cls._norm_match_text(n)}
            exp_cores = {cls._artist_core(n) for n in exp_names if cls._artist_core(n)}
            cand_cores = {cls._artist_core(n) for n in cand_names if cls._artist_core(n)}
            if not ((exp_full & cand_full) or (exp_cores & cand_cores)):
                return False, "не совпал исполнитель/канал"

        try:
            exp_dur = float(entry.get('duration'))
            cand_dur = float(candidate.get('duration'))
        except (TypeError, ValueError):
            return False, "нет длительности для сверки"
        if exp_dur <= 0 or cand_dur <= 0:
            return False, "нет длительности для сверки"
        if abs(exp_dur - cand_dur) > 2.0:
            return False, f"другая длительность ({cand_dur:g}с != {exp_dur:g}с)"

        return True, "совпали название, канал и длительность"

    @staticmethod
    def _replacement_search_query(entry):
        title = str(entry.get('title') or entry.get('track') or '').strip()
        artist_raw = str(entry.get('artist') or entry.get('uploader')
                         or entry.get('channel') or '').strip()
        artist = re.sub(r"\s*-\s*topic\s*$", "", artist_raw, flags=re.I).strip()
        artist = re.sub(r"\s*[- ]?\s*vevo\s*$", "", artist, flags=re.I).strip()
        return f"{artist} {title}".strip()

    @staticmethod
    def _should_try_verified_replacement(reason):
        """Нужно ли искать дубль: только при недоступности/защите ролика."""
        text = str(reason or "").lower()
        return any(k in text for k in (
            "недоступно", "drm", "защит", "регион", "возраст",
            "участник", "формат", "прямой эфир", "премьер",
            "заблокировано", "не найдено",
        ))

    @staticmethod
    def _extract_youtube_video_id(value):
        text = str(value or "").strip()
        if re.fullmatch(r'[A-Za-z0-9_-]{11}', text):
            return text
        match = re.search(
            r'(?:[?&]v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})', text
        )
        return match.group(1) if match else ""

    @staticmethod
    def _reference_from_archive(entry, archive_meta):
        """Собрать эталон для сверки: оригинальные метаданные из архива."""
        reference = dict(entry or {})
        if not isinstance(archive_meta, dict):
            return reference
        title = str(archive_meta.get("title") or "").strip()
        author = str(archive_meta.get("author") or "").strip()
        channel_id = str(archive_meta.get("channel_id") or "").strip()
        duration = archive_meta.get("duration")
        if title:
            reference["title"] = title
            reference["track"] = title
        if author:
            reference["artist"] = author
            reference["uploader"] = author
            reference["channel"] = author
        if channel_id:
            reference["channel_id"] = channel_id
        if duration:
            reference["duration"] = duration
        if archive_meta.get("description"):
            reference["_archive_description"] = archive_meta["description"]
        reference["_archive_url"] = archive_meta.get("archive_url") or ""
        reference["_archive_timestamp"] = archive_meta.get("archive_timestamp") or ""
        return reference

    def _recover_reference_metadata(self, entry, final_name):
        """Восстановить оригинальные метаданные трека для доказательной сверки.

        Источники по убыванию надёжности:
        1. Архивный снимок самого видео (Wayback Machine).
        2. Другой трек в истории с ТЕМ ЖЕ file_hash (тот же скачанный файл),
           для которого архивный снимок есть.
        Всё пишется только в shiptones.log.
        """
        entry = entry or {}
        video_id = self._extract_youtube_video_id(
            entry.get("id") or entry.get("url") or entry.get("webpage_url")
        )
        if not video_id:
            return dict(entry), None

        archive_meta = fetch_archived_metadata(video_id)
        if archive_meta:
            logger.info(
                f"[{final_name}] оригинал восстановлен из веб-архива: "
                f"{archive_meta.get('archive_url')} "
                f"(снимок {archive_meta.get('archive_timestamp')}) — "
                f"{archive_meta.get('title')!r} / {archive_meta.get('author')!r} / "
                f"канал {archive_meta.get('channel_id')!r} / "
                f"{archive_meta.get('duration')}с"
            )
            return self._reference_from_archive(entry, archive_meta), archive_meta

        logger.info(
            f"[{final_name}] прямых архивных метаданных для {video_id} нет — "
            f"проверяю историю по одинаковому хэшу файла"
        )
        try:
            siblings = DB.find_hash_siblings(video_id)
        except Exception as error:
            logger.warning(f"[{final_name}] поиск двойника в истории не удался: {error}")
            siblings = []
        for sibling in siblings:
            sibling_url = sibling.get("url") or ""
            sibling_id = self._extract_youtube_video_id(sibling_url)
            if not sibling_id or sibling_id == video_id:
                continue
            sibling_archive = fetch_archived_metadata(sibling_id)
            if not sibling_archive:
                continue
            logger.info(
                f"[{final_name}] нет снимка для {video_id}, но в истории найден "
                f"файл-двойник {sibling_id} с тем же file_hash="
                f"{sibling.get('file_hash')} (сверено по БД) — беру его архивные "
                f"метаданные: {sibling_archive.get('archive_url')} "
                f"(снимок {sibling_archive.get('archive_timestamp')}) — "
                f"{sibling_archive.get('title')!r} / "
                f"{sibling_archive.get('author')!r} / "
                f"канал {sibling_archive.get('channel_id')!r} / "
                f"{sibling_archive.get('duration')}с"
            )
            reference = self._reference_from_archive(entry, sibling_archive)
            reference["_archive_sibling_id"] = sibling_id
            return reference, sibling_archive

        logger.info(
            f"[{final_name}] архивные метаданные для {video_id} не найдены "
            f"(ни напрямую, ни через историю)"
        )
        return dict(entry), None

    def _find_verified_replacement(self, entry, final_name):
        """Поиск замены недоступному ролику со строгой проверкой метаданных.

        Эталоном служат оригинальные метаданные из веб-архива (или из
        истории по одинаковому хэшу файла). Технические кандидаты и причины
        отклонения пишутся только в файловый лог; в UI уходит одна короткая
        строка по итогу трека.
        """
        reference, archive_meta = self._recover_reference_metadata(entry, final_name)
        query = self._replacement_search_query(reference)
        if not query:
            logger.warning(f"[{final_name}] поиск дубля пропущен: нет названия/исполнителя")
            return None

        errors = []
        search_opts = {
            'quiet': True,
            'no_warnings': True,
            'ignoreerrors': True,
            'extract_flat': 'in_playlist',
            'playlistend': 20,
            'logger': _YtDlpLogAdapter(errors),
            'socket_timeout': 20,
            **js_runtime_ydl_opts(),
        }
        source_note = (
            f" (эталон из архива: {archive_meta.get('archive_url')})"
            if archive_meta else ""
        )
        logger.info(f"[{final_name}] поиск проверенного дубля: {query!r}{source_note}")
        try:
            with yt_dlp.YoutubeDL(search_opts) as ydl:
                result = ydl.extract_info(f"ytsearch20:{query}", download=False)
        except Exception as e:
            logger.warning(f"[{final_name}] поиск дубля не удался: {e}", exc_info=True)
            return None

        candidates = list((result or {}).get('entries') or [])
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            ok, why = self._verify_replacement_candidate(reference, cand)
            logger.info(
                f"[{final_name}] кандидат {cand.get('id')} {cand.get('title')!r} "
                f"/ {cand.get('channel') or cand.get('uploader')!r} "
                f"/ {cand.get('duration')}с — "
                f"{'ПОДХОДИТ' if ok else 'отклонён'}: {why}"
            )
            if ok:
                return cand
        if errors:
            logger.warning(f"[{final_name}] ошибки поиска дубля: {errors[-2:]}")
        logger.info(f"[{final_name}] проверенных дублей не найдено")
        return None

    def download_track(self, entry, playlist_dir, quality):
        """Скачивание одного трека.

        В UI-лог пишется ровно одна понятная строка по итогу трека:
        скачан / уже есть в папке / не скачан + короткая причина.
        Все технические подробности (yt-dlp, rc, попытки, трассировки)
        уходят только в файловый лог shiptones.log.
        """
        if self.parent.cancel_event.is_set():
            return

        track_id = entry.get('id')
        # None-охрана: entry.get(key) возвращает None, если ключ есть, но пуст
        # (title=None у треков без названия) — иначе ниже падало
        # `if " - " in title` с TypeError: argument of type 'NoneType'.
        artist = entry.get('artist') or entry.get('uploader') or 'Unknown Artist'
        title = entry.get('track') or entry.get('title') or 'Без названия'
        url = entry.get('webpage_url') or entry.get('url') or ''
        final_name = self._track_final_name(entry)

        # Уникальность имени файла
        with self.parent.lock:
            if final_name in self.parent.claimed_names:
                base_name, i = final_name, 2
                while f"{base_name} ({i})" in self.parent.claimed_names:
                    i += 1
                final_name = f"{base_name} ({i})"
            self.parent.claimed_names.add(final_name)

        if not track_id and not url:
            logger.warning(f"[{final_name}] нет ID и ссылки трека — пропуск")
            with self.parent.lock:
                self.parent.stats["failed"] += 1
                self.parent.failed_tracks.append((final_name, "нет ссылки на трек"))
            self._log(f"❌ {final_name} — нет ссылки на трек")
            self.parent.update_progress_bar()
            return

        # КАК В СТАРЫХ ВЕРСИЯХ: дубликат — это файл, УЖЕ ЛЕЖАЩИЙ В ЭТОЙ ЖЕ
        # ПАПКЕ (тогда его не качаем повторно — "пропущено"). Глобальная
        # история (shiptones.db) больше НЕ блокирует скачивание: раньше трек,
        # скачанный когда-то в любую другую папку, навсегда помечался
        # "дубликатом" и не попадал в новую папку (47/86 "дублей" на пустой
        # плейлист). Теперь история используется только для информации в логе.
        # Автокаталогизация
        target_dir = playlist_dir
        if self.settings.get("auto_categorize"):
            album = entry.get('album') or ''
            target_dir = os.path.join(playlist_dir,
                                      clean_filename(artist),
                                      clean_filename(album) if album else "Unknown Album")
            os.makedirs(target_dir, exist_ok=True)

        # Определение расширения итогового файла (для "flac" — оригинальный webm)
        file_ext = self.target_extension(self.settings)
        if self.settings.get("format", "aac") == "flac":
            file_ext = "webm"
        file_path = os.path.join(target_dir, f"{final_name}.{file_ext}")

        if os.path.exists(file_path) and os.path.getsize(file_path) > 1024:
            with self.parent.lock:
                self.parent.stats["skipped"] += 1
            logger.info(f"[{final_name}] уже есть в папке — пропуск: {file_path}")
            self._log(f"⏭ {final_name} — уже есть в папке")
            self.parent.update_progress_bar()
            return

        # Информация из истории: трек уже скачивался ранее в другую папку —
        # НЕ блокируем, просто помечаем в файловом логе.
        if self.settings.get("smart_dedup") and DB.is_track_downloaded(url):
            logger.info(f"[{final_name}] уже есть в истории коллекции — качаю в целевую папку")

        logger.info(f"[{final_name}] старт загрузки: {url or track_id} "
                    f"(формат={self.settings.get('format', 'aac')}, качество={quality})")

        success = False
        fail_reason = None
        downloaded_url = None
        replacement_used = False
        if track_id:
            video_url = f"https://www.youtube.com/watch?v={track_id}"
            downloaded_url = video_url
            success, fail_reason = self._try_download(video_url, quality, target_dir, final_name)
        elif url:
            downloaded_url = url
            success, fail_reason = self._try_download(url, quality, target_dir, final_name)

        # Если прямой ролик недоступен (удалён/скрыт/DRM/регион и т.п.),
        # пробуем найти тот же трек через поиск YouTube. Качаем ТОЛЬКО
        # кандидата после строгой проверки (название + канал + длительность) —
        # каверы, ремиксы и чужие загрузки отбрасываются.
        if (not success and not self.parent.cancel_event.is_set()
                and self._should_try_verified_replacement(fail_reason)):
            candidate = self._find_verified_replacement(entry, final_name)
            if candidate:
                candidate_id = str(candidate.get('id'))
                candidate_url = f"https://www.youtube.com/watch?v={candidate_id}"
                logger.info(f"[{final_name}] прямой трек не скачан ({fail_reason}); "
                            f"пробую проверенный дубль {candidate_id}")
                success, new_reason = self._try_download(
                    candidate_url, quality, target_dir, final_name)
                if success:
                    replacement_used = True
                    downloaded_url = candidate_url
                    # Обновляем запись, чтобы обложка и теги взялись у
                    # реально скачанного проверенного ролика.
                    entry['id'] = candidate_id
                    entry['url'] = candidate_url
                    entry['webpage_url'] = candidate_url
                elif new_reason:
                    fail_reason = new_reason

        if success:
            with self.parent.lock:
                self.parent.stats["downloaded"] += 1
                self.parent.downloaded_files.append(file_path)
            suffix = " (проверенный дубль)" if replacement_used else ""
            logger.info(f"[{final_name}] скачан: {file_path}{suffix}")
            self._log(f"✅ {final_name} — скачан{suffix}")
            # file_done отправляется НЕ здесь, а из Downloader после встраивания
            # обложки и тегов (_process_tags_and_covers): иначе Android-бэкенд
            # копирует в «Загрузки» файл ещё без обложки.
            final_url = downloaded_url or (
                f"https://www.youtube.com/watch?v={track_id}" if track_id else url)
            if final_url:
                DB.add_track(title, artist, "ytmusic", final_url, file_path)
            self.parent.gui_queue.put(("track_card", {"title": title, "artist": artist, "source": "ytmusic"}))
        elif self.parent.cancel_event.is_set():
            logger.info(f"[{final_name}] загрузка отменена пользователем")
        else:
            reason = fail_reason or "не удалось скачать (подробности в shiptones.log)"
            with self.parent.lock:
                self.parent.stats["failed"] += 1
                self.parent.failed_tracks.append((final_name, reason))
            self._log(f"❌ {final_name} — {reason}")

        self.parent.update_progress_bar()

    def _try_download(self, url_or_query, quality, playlist_dir, final_name):
        """Попытка скачать один трек.

        Возвращает ``(success, short_reason)``: при неудаче short_reason —
        короткая понятная причина для UI, а полные подробности (ошибки
        yt-dlp, rc, попытки, трассировки) пишутся в shiptones.log.
        """
        opts = self.get_ydl_opts(quality, playlist_dir, f"{final_name}.%(ext)s")

        # Определение расширения итогового файла (для "flac" — оригинальный webm)
        file_ext = self.target_extension(self.settings)
        if self.settings.get("format", "aac") == "flac":
            file_ext = "webm"
        file_path = os.path.join(playlist_dir, f"{final_name}.{file_ext}")

        url_or_query = normalize_url(url_or_query)

        max_retries = 2
        last_rc = None
        errors = []      # тексты ошибок yt-dlp — только для файла и классификации
        exc_texts = []   # тексты исключений — только для файла и классификации
        for attempt in range(max_retries):
            if self.parent.cancel_event.is_set():
                return False, None

            attempt_opts = dict(opts)
            attempt_opts['logger'] = _YtDlpLogAdapter(errors)

            try:
                with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                    last_rc = ydl.download([url_or_query])
            except DownloadCancelled:
                break
            except Exception as e:
                exc_texts.append(str(e))
                logger.warning(
                    f"[{final_name}] исключение yt-dlp (попытка {attempt + 1}/{max_retries}): {e}",
                    exc_info=True)
                error_msg = str(e).lower()
                if "timed out" in error_msg and attempt < max_retries - 1:
                    time.sleep(1)
                    continue
                else:
                    break

            if os.path.exists(file_path) and os.path.getsize(file_path) > 1024:
                return True, None
            if last_rc not in (0, None):
                logger.warning(f"[{final_name}] yt-dlp rc={last_rc} "
                               f"(попытка {attempt + 1}/{max_retries})")

        if os.path.exists(file_path) and os.path.getsize(file_path) > 1024:
            return True, None

        # Диагностика (только в файловый лог): при ignoreerrors yt-dlp не
        # бросает исключение, поэтому по rc и остаткам в папке видно,
        # оборвалось ли скачивание/конвертация.
        leftovers = []
        try:
            leftovers = sorted(n for n in os.listdir(playlist_dir)
                               if n.startswith(final_name[:60]))
        except Exception:
            pass
        rc_text = last_rc if last_rc is not None else "—"
        if leftovers:
            logger.warning(f"[{final_name}] файл не создан (rc={rc_text}); "
                           f"в папке: {', '.join(leftovers[:5])}")
        else:
            logger.warning(f"[{final_name}] файл не создан (rc={rc_text}), папка пуста")

        for ext in [".webm", ".m4a", ".webp", ".jpg", ".part"]:
            temp = os.path.join(playlist_dir, f"{final_name}{ext}")
            if os.path.exists(temp):
                try:
                    os.remove(temp)
                except Exception:
                    pass

        if self.parent.cancel_event.is_set():
            logger.info(f"[{final_name}] загрузка отменена пользователем")
            return False, None

        reason = classify_failure_reason(
            errors=errors, exc_texts=exc_texts, rc=last_rc, leftovers=leftovers)
        logger.warning(f"[{final_name}] итог: не скачан — {reason} "
                       f"(rc={rc_text}, ошибок yt-dlp: {len(errors)}, "
                       f"исключений: {len(exc_texts)})")
        return False, reason

    def download(self, url, mode, target_folder, quality):
        """Основной метод загрузки с YouTube"""
        if not self.ffmpeg_path:
            logger.error("FFmpeg не найден — загрузка невозможна")
            self._log("❌ FFmpeg не найден — скачивание невозможно")
            self.parent._finish(ok=False, error="FFmpeg не найден")
            return

        os.makedirs(target_folder, exist_ok=True)

        try:
            logger.info("Получение информации о треке/плейлисте (YouTube)...")
            url = normalize_url(url)

            info_errors = []
            info_opts = {
                'ignoreerrors': True,
                'quiet': True,
                'no_warnings': True,
                'extract_flat': 'in_playlist',
                # Ошибки/предупреждения yt-dlp — только в файловый лог,
                # плюс собираем их для короткой причины в UI.
                'logger': _YtDlpLogAdapter(info_errors),
                # ФИКС плейлистов: playlistend=0 yt-dlp трактует как конец
                # выборки на индексе 0 (срез "1:0" → пусто). "Без ограничения"
                # — это None; 1 оставляем только для режима "Один трек".
                'playlistend': 1 if mode == "single" else None,
                # Клиенты YouTube не переопределяем — дефолты yt-dlp
                # (см. get_ydl_opts): жёсткий web/android/tv ловит DRM/SABR.
                # JS-рантайм для yt-dlp >= 2025.10 (на Android — quickjs).
                **js_runtime_ydl_opts(),
            }

            with yt_dlp.YoutubeDL(info_opts) as ydl:
                info = ydl.extract_info(url, download=False)

            if not info:
                reason = (classify_failure_reason(errors=info_errors) if info_errors
                          else "не удалось получить данные (проверьте ссылку и интернет)")
                logger.warning(f"Не удалось получить информацию: {reason}; "
                               f"ошибки yt-dlp: {info_errors}")
                self._log(f"❌ Не удалось получить информацию о треке/плейлисте — {reason}")
                self.parent._finish(ok=False, error="Не удалось получить информацию")
                return

            # ФИКС плейлистов: ie_key у YouTube-плейлистов равен 'YoutubeTab',
            # а не 'YoutubePlaylist' — проверка 'YoutubePlaylist' никогда не
            # срабатывала, плейлист не раскрывался и качался как один
            # псевдотрек. Механика как в работавшей v1.1.0: раскрываем по
            # наличию 'entries', "Один трек" отрезаем в Python.
            entries = list(info.get('entries') or []) if 'entries' in info else [info]

            valid_entries = [e for e in entries
                             if e and isinstance(e, dict) and (e.get('id') or e.get('url'))]

            if mode == "single":
                # Режим "Один трек" качает РОВНО один трек, даже если вставлена
                # ссылка на целый плейлист.
                valid_entries = valid_entries[:1]

            if not valid_entries:
                reason = (classify_failure_reason(errors=info_errors) if info_errors
                          else "плейлист пуст или недоступен")
                logger.warning(f"Нет доступных треков: {reason}; url={url}; "
                               f"ошибки yt-dlp: {info_errors}")
                self._log(f"❌ Нет доступных треков — {reason}")
                self.parent._finish(ok=False, error="Нет доступных треков")
                return

            playlist_title = info.get('title', 'Без названия')
            if mode == "single" and valid_entries:
                first = valid_entries[0]
                playlist_title = f"{first.get('artist', 'Unknown')} - {first.get('title', 'Unknown')}"

            safe_title = clean_filename(playlist_title)[:80]
            playlist_dir = os.path.join(target_folder, safe_title)
            os.makedirs(playlist_dir, exist_ok=True)

            with self.parent.lock:
                self.parent.stats["total"] = len(valid_entries)

            self.parent.update_progress_bar()

            if mode == "playlist":
                self._log(f"📁 Плейлист: {playlist_title}")
                DB.save_playlist(playlist_title, url, "ytmusic", playlist_dir)
                self.parent.gui_queue.put(("refresh_playlists", None))
            self._log(f"🎵 Всего треков: {self.parent.stats['total']}")
            logger.info(f"Запуск загрузки: потоков={self.parent.max_workers}, "
                        f"треков={self.parent.stats['total']}, папка={playlist_dir}")

            with ThreadPoolExecutor(max_workers=self.parent.max_workers) as executor:
                futures = {}
                for entry in valid_entries:
                    if self.parent.cancel_event.is_set():
                        break
                    fut = executor.submit(self.download_track, entry, playlist_dir, quality)
                    futures[fut] = entry

                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception as e:
                        with self.parent.lock:
                            self.parent.stats["failed"] += 1
                        name = self._track_final_name(futures.get(future))
                        logger.exception(f"Download worker failed [{name}]")
                        reason = classify_failure_reason(exc_texts=[str(e)])
                        self._log(f"❌ {name} — {reason}")

            # Обработка тегов и обложек
            self.parent._process_tags_and_covers(playlist_dir, valid_entries)

            if mode == "playlist" and not self.parent.cancel_event.is_set():
                DB.touch_playlist(url)
                self.parent.gui_queue.put(("refresh_playlists", None))

            if not self.parent.cancel_event.is_set():
                elapsed = time.time() - self.parent.start_time
                self._log("\n" + "═" * 40)
                self._log(f"✅ ShipTones: Скачано: {self.parent.stats['downloaded']}")
                self._log(f"🔁 Дубли: {self.parent.stats['duplicates']}")
                self._log(f"⏭ Пропущено: {self.parent.stats['skipped']}")
                self._log(f"❌ Ошибок: {self.parent.stats['failed']}")
                self._log(f"⏱ {int(elapsed//60)}м {int(elapsed%60)}с")
                self._log(f"📁 Папка: {playlist_dir}")
                self._log("═" * 40)
                self.parent._save_report(playlist_title, playlist_dir)
                self.parent._finish(ok=True)
            else:
                self._log("🛑 ShipTones: ЗАГРУЗКА ПРЕРВАНА")
                self.parent._finish(ok=True)

        except Exception as e:
            reason = classify_failure_reason(exc_texts=[str(e)])
            logger.exception("Download failed")
            self._log(f"❌ Не удалось выполнить загрузку — {reason}")
            self.parent._finish(ok=False, error=reason)
