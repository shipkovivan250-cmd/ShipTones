"""
Модуль загрузки с YouTube Music
Специализированный экстрактор для music.youtube.com
"""

import os
import time

from concurrent.futures import ThreadPoolExecutor, as_completed

import yt_dlp
from yt_dlp.utils import DownloadCancelled

from config import logger, js_runtime_ydl_opts
from database import DB
from utils import clean_filename, normalize_url, classify_failure_reason
from .youtube_source import YouTubeDownloader, _YtDlpLogAdapter


class YouTubeMusicDownloader(YouTubeDownloader):
    """Загрузчик треков и плейлистов с YouTube Music"""
    
    def download(self, url, mode, target_folder, quality):
        """Основной метод загрузки с YouTube Music"""
        if not self.ffmpeg_path:
            logger.error("FFmpeg не найден — загрузка невозможна (YouTube Music)")
            self._log("❌ FFmpeg не найден — скачивание невозможно")
            self.parent._finish(ok=False, error="FFmpeg не найден")
            return

        os.makedirs(target_folder, exist_ok=True)

        try:
            logger.info("Получение информации о треке/плейлисте (YouTube Music)...")
            url = normalize_url(url)
            self.parent.start_time = time.time()

            # Специфичные настройки для YouTube Music
            info_errors = []
            info_opts = {
                'ignoreerrors': True,
                'quiet': True,
                'no_warnings': True,
                'extract_flat': 'in_playlist',
                # Ошибки/предупреждения yt-dlp — только в файловый лог,
                # плюс собираем их для короткой причины в UI.
                'logger': _YtDlpLogAdapter(info_errors),
                # ФИКС плейлистов (регрессия после v1.1.0): playlistend=0 yt-dlp
                # трактует как КОНЕЦ ВЫБОРКИ на индексе 0 (срез "1:0" → пусто),
                # поэтому плейлист всегда давал "Нет доступных треков".
                # "Без ограничения" — это None (или -1); 1 оставляем только
                # для режима "Один трек".
                'playlistend': 1 if mode == "single" else None,
                # КАК В v1.1.0: клиенты web/android/tv (см. youtube_source).
                'extractor_args': {
                    'youtube': {
                        'player_client': ['web', 'android', 'tv'],
                    }
                },
                # JS-рантайм для yt-dlp >= 2025.10 (на Android — quickjs).
                **js_runtime_ydl_opts(),
            }

            with yt_dlp.YoutubeDL(info_opts) as ydl:
                info = ydl.extract_info(url, download=False)

            if not info:
                reason = (classify_failure_reason(errors=info_errors) if info_errors
                          else "не удалось получить данные (проверьте ссылку и интернет)")
                logger.warning(f"Не удалось получить информацию (YouTube Music): {reason}; "
                               f"ошибки yt-dlp: {info_errors}")
                self._log(f"❌ Не удалось получить информацию о треке/плейлисте — {reason}")
                self.parent._finish(ok=False, error="Не удалось получить информацию")
                return

            # ФИКС плейлистов (регрессия после v1.1.0): у YouTube-плейлистов
            # ie_key равен 'YoutubeTab', а не 'YoutubePlaylist' (проверено на
            # yt-dlp: YoutubeTabIE подходит первым) — старая проверка никогда
            # не срабатывала, плейлист не раскрывался и качался как ОДИН
            # псевдотрек (id плейлиста подсовывался в watch?v=...).
            # Возвращаем механику v1.1.0: плейлист раскрываем по наличию
            # 'entries' в результате, а "Один трек" отрезаем уже в Python.
            entries = list(info.get('entries') or []) if 'entries' in info else [info]

            valid_entries = [e for e in entries
                             if e and isinstance(e, dict) and (e.get('id') or e.get('url'))]

            # Режим "Один трек" качает РОВНО один трек, даже если вставлена
            # ссылка на целый плейлист.
            if mode != "playlist":
                valid_entries = valid_entries[:1]

            if not valid_entries:
                reason = (classify_failure_reason(errors=info_errors) if info_errors
                          else "плейлист пуст или недоступен")
                logger.warning(f"Нет доступных треков (YouTube Music): {reason}; url={url}; "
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
                self._log(f"📁 Плейлист YouTube Music: {playlist_title}")
                DB.save_playlist(playlist_title, url, "ytmusic", playlist_dir)
                self.parent.gui_queue.put(("refresh_playlists", None))
            self._log(f"🎵 Всего треков: {self.parent.stats['total']}")
            logger.info(f"Запуск загрузки (YouTube Music): потоков={self.parent.max_workers}, "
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
