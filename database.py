import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from config import DATA_DIR, logger

# ============================================================
# SQLITE: ИСТОРИЯ (фишка 5) + ПЛЕЙЛИСТЫ (фишки 15/17)
# ============================================================
class Database:
    def __init__(self, db_path=None):
        # db_path позволяет переопределить местонахождение БД:
        # на Android — приватная директория приложения, в тестах — временный файл.
        self.db_path = Path(db_path) if db_path else DATA_DIR / "shiptones.db"
        self._init_db()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
        try:
            yield conn
            conn.commit()
        except sqlite3.Error as e:
            conn.rollback()
            logger.error(f"DB Error: {e}")
            raise
        finally:
            conn.close()

    def _init_db(self):
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT UNIQUE, title TEXT, artist TEXT, source TEXT,
                    file_path TEXT, file_hash TEXT,
                    downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS playlists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT, url TEXT UNIQUE, source TEXT,
                    target_path TEXT, last_synced TIMESTAMP
                )
            """)

    # ---------- ИСТОРИЯ ----------
    def add_track(self, title, artist, source, url, file_path):
        if not url:
            return
        from utils import hash_file_fast
        file_hash = hash_file_fast(file_path) or ""
        with self._conn() as conn:
            conn.execute("""
                INSERT INTO history (title, artist, source, url, file_path, file_hash)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    title = excluded.title,
                    artist = excluded.artist,
                    source = excluded.source,
                    file_path = excluded.file_path,
                    file_hash = excluded.file_hash,
                    downloaded_at = CURRENT_TIMESTAMP
            """, (title, artist, source, url, file_path, file_hash))

    @staticmethod
    def _escape_like(value):
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def get_history(self, search=""):
        """История: колонки id и file_path добавлены В КОНЕЦ — существующие
        потребители (мобильный app.js, десктопный GUI) берут столбцы по индексам
        0..3, поэтому расширение совместимо (фишка «Поделиться» на Android)."""
        with self._conn() as conn:
            if search:
                like = f"%{self._escape_like(search)}%"
                return conn.execute("""
                    SELECT title, artist, source, downloaded_at, id, file_path FROM history
                    WHERE title LIKE ? ESCAPE '\\' OR artist LIKE ? ESCAPE '\\'
                    ORDER BY downloaded_at DESC LIMIT 200
                """, (like, like)).fetchall()
            return conn.execute("""
                SELECT title, artist, source, downloaded_at, id, file_path FROM history
                ORDER BY downloaded_at DESC LIMIT 200
            """).fetchall()

    def find_hash_siblings(self, video_id):
        """Другие записи истории с тем же file_hash, что у трека video_id.

        file_hash — хэш содержимого скачанного файла. Совпадение хэша у двух
        разных видео означает, что для них был скачан один и тот же файл;
        это позволяет восстановить оригинальные метаданные удалённого видео,
        если для парного видео сохранился архивный снимок.
        """
        video_id = str(video_id or "").strip()
        if not video_id:
            return []
        with self._conn() as conn:
            own = conn.execute(
                "SELECT url, file_hash FROM history "
                "WHERE (url LIKE ? OR url LIKE ?) AND file_hash != ''",
                (f"%v={video_id}%", f"%youtu.be/{video_id}%"),
            ).fetchall()
            hashes = {row[1] for row in own if row[1]}
            if not hashes:
                return []
            own_urls = {row[0] for row in own}
            siblings = []
            for file_hash in hashes:
                rows = conn.execute(
                    "SELECT url, title, artist, file_hash, file_path "
                    "FROM history WHERE file_hash = ?",
                    (file_hash,),
                ).fetchall()
                for url, title, artist, row_hash, file_path in rows:
                    if url in own_urls:
                        continue
                    siblings.append({
                        "url": url,
                        "title": title,
                        "artist": artist,
                        "file_hash": row_hash,
                        "file_path": file_path,
                    })
            return siblings

    def get_track_file(self, track_id):
        """(file_path, title) трека по id — для экспорта/шаринга на Android."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT file_path, title FROM history WHERE id = ?", (track_id,)
            ).fetchone()
        if row and row[0]:
            return row[0], row[1] or ""
        return None, None

    def is_track_downloaded(self, url):
        """ФИКС: дубликат только если файл РЕАЛЬНО лежит на диске (как в v1.0)"""
        if not url:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT file_path FROM history WHERE url = ?", (url,)).fetchone()

        if row and row[0] and os.path.exists(row[0]):
            return row[0]
        return None

    # ---------- ПЛЕЙЛИСТЫ ----------
    def save_playlist(self, name, url, source, target_path):
        with self._conn() as conn:
            conn.execute("""
                INSERT INTO playlists (name, url, source, target_path)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    name = excluded.name,
                    source = excluded.source,
                    target_path = excluded.target_path
            """, (name, url, source, target_path))

    def get_playlists(self):
        with self._conn() as conn:
            return conn.execute("""
                SELECT id, name, url, source, target_path, last_synced
                FROM playlists ORDER BY name
            """).fetchall()

    def delete_playlist(self, playlist_id):
        with self._conn() as conn:
            conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))

    def touch_playlist(self, url):
        with self._conn() as conn:
            conn.execute("UPDATE playlists SET last_synced = CURRENT_TIMESTAMP WHERE url = ?", (url,))

DB = Database()