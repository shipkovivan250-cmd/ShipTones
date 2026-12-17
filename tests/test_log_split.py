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
