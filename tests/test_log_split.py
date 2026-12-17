import logging

import pytest

from sources.youtube_source import _YtDlpLogAdapter
from utils import classify_failure_reason


@pytest.mark.parametrize("msg,expected", [
    ("ERROR: [youtube] x: Sign in to confirm you're not a bot. Use --cookies-from-browser", "проверку"),
    ("ERROR: [youtube] x: Sign in to confirm your age", "возрасту"),
    ("ERROR: [youtube] x: Private video. Sign in if you've been granted access", "приватное"),
    ("ERROR: [youtube] x: Video unavailable", "недоступно"),
    ("ERROR: [youtube] x: Requested format is not available", "формат"),
    ("ERROR: [youtube] x: The page needs to be reloaded", "защиту"),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "403"),
    ("ERROR: [youtube] x: Unable to download API page: [SSL: UNEXPECTED_EOF_WHILE_READING]", "сети"),
    ("ERROR: Postprocessing: ffmpeg error", "конвертации"),
])
def test_classify_failure_reason_short(msg, expected):
    reason = classify_failure_reason(errors=[msg])
    assert expected in reason
    assert "ERROR" not in reason and "youtube] x" not in reason


def test_ytdlp_adapter_goes_to_file_log_only(caplog):
    errors = []
    adapter = _YtDlpLogAdapter(errors)
    with caplog.at_level(logging.WARNING, logger="ShipTones"):
        adapter.warning("WARNING: [youtube] Some android client https formats have been skipped (SABR)")
        adapter.error("ERROR: [youtube] abc: The page needs to be reloaded")
    assert len(errors) == 1
    assert "page needs to be reloaded" in errors[0]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "SABR" in text and "ERROR: [youtube]" in text
    reason = classify_failure_reason(errors=errors)
    assert "защиту" in reason


def test_ydl_opts_do_not_override_ytdlp_clients():
    from pathlib import Path
    from types import SimpleNamespace
    from sources.youtube_source import YouTubeDownloader

    parent = SimpleNamespace(settings={"format": "mp3", "quality": "192"},
                             ffmpeg_path=None)
    opts = YouTubeDownloader(parent).get_ydl_opts("192", ".", "%(title)s.%(ext)s")
    assert "extractor_args" not in opts

    root = Path(__file__).resolve().parents[1] / "sources"
    for name in ("youtube_source.py", "ytmusic_source.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "'player_client'" not in text


def _towa_entry():
    return {
        "id": "JmwumIG1D4o",
        "title": "Russian Autoprom",
        "uploader": "Towa - Topic",
        "channel": "Towa - Topic",
        "channel_id": "UClFEmi9FSEjoaf7Ft_tOLeg",
        "duration": 116,
    }


def _towa_candidate(**overrides):
    cand = {
        "id": "gljHrxS0z6E",
        "title": "Russian Autoprom",
        "uploader": "Towa - Topic",
        "channel": "Towa - Topic",
        "channel_id": "UClFEmi9FSEjoaf7Ft_tOLeg",
        "duration": 116,
    }
    cand.update(overrides)
    return cand


def test_verified_replacement_accepts_exact_topic_reupload():
    from sources.youtube_source import YouTubeDownloader

    entry = _towa_entry()
    ok, why = YouTubeDownloader._verify_replacement_candidate(entry, _towa_candidate())
    assert ok, why
    assert YouTubeDownloader._replacement_search_query(entry) == "Towa Russian Autoprom"

    # Без channel_id сверяем нормализованное имя (Topic/VEVO не мешают).
    no_cid = {k: v for k, v in entry.items() if k != "channel_id"}
    cand = {k: v for k, v in _towa_candidate().items()
            if k not in ("channel_id", "channel", "uploader")}
    cand.update({"uploader": "Towa", "channel": "Towa"})
    ok, why = YouTubeDownloader._verify_replacement_candidate(no_cid, cand)
    assert ok, why


def test_verified_replacement_rejects_wrong_tracks():
    from sources.youtube_source import YouTubeDownloader

    entry = _towa_entry()
    verify = YouTubeDownloader._verify_replacement_candidate

    ok, _ = verify(entry, _towa_candidate(title="Russian Autoprom (Remix)"))
    assert not ok
    ok, _ = verify(entry, _towa_candidate(channel_id="UCvdS9OhZ1KXWHq-QlI7IsZg",
                                          uploader="xeVer", channel="xeVer"))
    assert not ok
    ok, _ = verify(entry, _towa_candidate(duration=39))
    assert not ok
    ok, _ = verify(entry, _towa_candidate(id="JmwumIG1D4o"))
    assert not ok
    ok, _ = verify(entry, _towa_candidate(live_status="is_live"))
    assert not ok


def test_verified_replacement_only_for_unavailable_reasons():
    from sources.youtube_source import YouTubeDownloader

    should = YouTubeDownloader._should_try_verified_replacement
    assert should("видео недоступно (удалено или скрыто)")
    assert should("защищено DRM (скачивание запрещено)")
    assert should("YouTube изменил защиту — попробуйте позже или обновите приложение")
    assert not should("ошибка сети или соединения")
    assert not should("нет прав на запись в папку назначения")
