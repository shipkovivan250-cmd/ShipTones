import json
import logging

import pytest

from database import Database
import sources.youtube_archive as archive
from sources.youtube_source import YouTubeDownloader


@pytest.fixture(autouse=True)
def _clear_archive_cache():
    archive.clear_cache()
    yield
    archive.clear_cache()


def _player_html(video_id, title, author, channel_id, length,
                 playability="OK", description=""):
    player = {
        "playabilityStatus": {"status": playability},
        "videoDetails": {
            "videoId": video_id,
            "title": title,
            "author": author,
            "channelId": channel_id,
            "lengthSeconds": str(length),
            "shortDescription": description,
        },
        "microformat": {
            "playerMicroformatRenderer": {
                "lengthSeconds": str(length),
                "publishDate": "2022-03-03",
                "ownerChannelName": author,
            }
        },
    }
    return (
        "<html><script>var ytInitialPlayerResponse = "
        + json.dumps(player, ensure_ascii=False)
        + ";</script></html>"
    )


def _initial_data_html(title, owner, channel_id, description="", date_text="Mar 3, 2022"):
    data = {
        "contents": {
            "twoColumnWatchNextResults": {
                "results": {
                    "results": {
                        "contents": [
                            {
                                "videoPrimaryInfoRenderer": {
                                    "title": {"runs": [{"text": title}]},
                                    "dateText": {"simpleText": date_text},
                                }
                            },
                            {
                                "videoSecondaryInfoRenderer": {
                                    "owner": {
                                        "videoOwnerRenderer": {
                                            "title": {"runs": [{"text": owner}]},
                                            "navigationEndpoint": {
                                                "browseEndpoint": {"browseId": channel_id}
                                            },
                                        }
                                    },
                                    "attributedDescription": {"content": description},
                                }
                            },
                        ]
                    }
                }
            }
        }
    }
    return (
        "<html><script>var ytInitialData = "
        + json.dumps(data, ensure_ascii=False)
        + ";</script></html>"
    )


def test_parse_archive_player_response():
    html = _player_html(
        "pWBylkf4bmE", "Te Quiero (Vocal Version)",
        "Bel Suono & DJ Magic Finger - Topic", "UCU-md8keZCIut5jJW2sD_AQ", 185,
        description="Provided to YouTube by Kontor Records",
    )
    meta = archive.parse_archive_html(html)
    assert meta["title"] == "Te Quiero (Vocal Version)"
    assert meta["author"] == "Bel Suono & DJ Magic Finger - Topic"
    assert meta["channel_id"] == "UCU-md8keZCIut5jJW2sD_AQ"
    assert meta["duration"] == 185
    assert meta["publish_date"] == "2022-03-03"
    assert meta["playability"] == "OK"


def test_parse_archive_initial_data_fallback_when_login_required():
    login_player = _player_html(
        "MxnD6VNrvoQ", "", "", "", 0, playability="LOGIN_REQUIRED"
    )
    initial = _initial_data_html(
        "Most Wanted", "Towa", "UC0EGNz3AbJMEdbiJdZXhbqQ",
        "Provided to YouTube by Kontor New Media GmbH", "Sep 11, 2024",
    )
    meta = archive.parse_archive_html(
        login_player.replace("</script>", "</script>" + initial), "MxnD6VNrvoQ"
    )
    assert meta["title"] == "Most Wanted"
    assert meta["author"] == "Towa"
    assert meta["channel_id"] == "UC0EGNz3AbJMEdbiJdZXhbqQ"
    assert meta["description"].startswith("Provided to YouTube")
    assert "duration" not in meta
    assert meta["playability"] == "LOGIN_REQUIRED"


def _snapshot(ts, url):
    return {
        "timestamp": ts,
        "original": url,
        "archive_url": f"https://web.archive.org/web/{ts}/{url}",
    }


def test_fetch_archived_metadata_prefers_complete_ok_snapshot(monkeypatch, caplog):
    vid = "fjsmq5SbWcc"
    www = f"www.youtube.com/watch?v={vid}"
    music = f"music.youtube.com/watch?v={vid}"
    login = _snapshot("20250921213231", www)
    older = _snapshot("20231224100729", www)

    calls = []

    def fake_available(original_url, timestamp=None):
        calls.append((original_url, timestamp))
        if timestamp is None and original_url == www:
            return login
        if timestamp is None and original_url == music:
            return None
        if timestamp == "20240101" and original_url == www:
            return older
        return None

    def fake_fetch(snapshot):
        if snapshot["timestamp"] == login["timestamp"]:
            return {
                "title": "Tu me manques",
                "author": "Mia Martina",
                "channel_id": "UCn7K5IDg4vELUTQ_ZV-8O4w",
                "playability": "LOGIN_REQUIRED",
            }
        return {
            "title": "Tu me manques",
            "author": "Mia Martina - Topic",
            "channel_id": "UC6a7sD4rFwDVgtJDhxcx5Nw",
            "duration": 228,
            "playability": "OK",
        }

    monkeypatch.setattr(archive, "_wayback_available", fake_available)
    monkeypatch.setattr(archive, "_fetch_snapshot_metadata", fake_fetch)

    with caplog.at_level(logging.INFO, logger="ShipTones"):
        meta = archive.fetch_archived_metadata(vid)

    assert meta["title"] == "Tu me manques"
    assert meta["author"] == "Mia Martina - Topic"
    assert meta["channel_id"] == "UC6a7sD4rFwDVgtJDhxcx5Nw"
    assert meta["duration"] == 228
    assert meta["archive_url"] == older["archive_url"]
    assert meta["archive_snapshots_checked"] == 2
    assert "20231224100729" in caplog.text

    # Повторный вызов берётся из кэша и не ходит в сеть.
    calls_before = len(calls)
    assert archive.fetch_archived_metadata(vid) == meta
    assert len(calls) == calls_before


def test_fetch_archived_metadata_returns_none_without_snapshots(monkeypatch):
    monkeypatch.setattr(archive, "_wayback_available", lambda *a, **k: None)
    assert archive.fetch_archived_metadata("Y8WajG8Ds30") is None


def test_db_find_hash_siblings(tmp_path):
    first = tmp_path / "a.mp3"
    second = tmp_path / "b.mp3"
    other = tmp_path / "c.mp3"
    first.write_bytes(b"same-content" * 300)
    second.write_bytes(b"same-content" * 300)
    other.write_bytes(b"other-content" * 300)

    db = Database(tmp_path / "history.db")
    db.add_track("Без названия", "Unknown Artist", "ytmusic",
                 "https://www.youtube.com/watch?v=Y8WajG8Ds30", str(first))
    db.add_track("Te Quiero (Vocal Version)", "Bel Suono & DJ Magic Finger - Topic",
                 "ytmusic", "https://www.youtube.com/watch?v=pWBylkf4bmE", str(second))
    db.add_track("Other", "Artist", "youtube",
                 "https://www.youtube.com/watch?v=other123456", str(other))

    siblings = db.find_hash_siblings("Y8WajG8Ds30")
    assert len(siblings) == 1
    assert siblings[0]["url"] == "https://www.youtube.com/watch?v=pWBylkf4bmE"
    assert len(siblings[0]["file_hash"]) == 32
    assert db.find_hash_siblings("pWBylkf4bmE")[0]["url"].endswith("Y8WajG8Ds30")


def _downloader():
    parent = type("Parent", (), {"settings": {}, "ffmpeg_path": None})()
    return YouTubeDownloader(parent)


def _archive_meta(title, author, channel_id, duration, url, ts):
    return {
        "title": title,
        "author": author,
        "channel_id": channel_id,
        "duration": duration,
        "archive_url": url,
        "archive_timestamp": ts,
    }


def test_recover_reference_uses_archive_directly(monkeypatch, caplog):
    url = "https://web.archive.org/web/20260630152432/www.youtube.com/watch?v=MxnD6VNrvoQ"
    meta = _archive_meta("Most Wanted", "TOWA - Topic", "UClFEmi9FSEjoaf7Ft_tOLeg",
                         92, url, "20260630152432")
    monkeypatch.setattr(
        "sources.youtube_source.fetch_archived_metadata",
        lambda vid: meta if vid == "MxnD6VNrvoQ" else None,
    )
    entry = {"id": "MxnD6VNrvoQ", "title": "Towa - Topic - Most Wanted",
             "artist": "Towa - Topic", "duration": 96}
    with caplog.at_level(logging.INFO, logger="ShipTones"):
        reference, archived = _downloader()._recover_reference_metadata(entry, "Towa - Most Wanted")
    assert archived == meta
    assert reference["title"] == "Most Wanted"
    assert reference["artist"] == "TOWA - Topic"
    assert reference["channel_id"] == "UClFEmi9FSEjoaf7Ft_tOLeg"
    assert reference["duration"] == 92
    assert url in caplog.text and "20260630152432" in caplog.text
    assert YouTubeDownloader._replacement_search_query(reference) == "TOWA Most Wanted"


def test_recover_reference_links_hash_sibling_for_unknown_track(monkeypatch, tmp_path, caplog):
    first = tmp_path / "a.mp3"
    second = tmp_path / "b.mp3"
    first.write_bytes(b"same-content" * 300)
    second.write_bytes(b"same-content" * 300)
    db = Database(tmp_path / "history.db")
    db.add_track("Без названия", "Unknown Artist", "ytmusic",
                 "https://www.youtube.com/watch?v=Y8WajG8Ds30", str(first))
    db.add_track("Te Quiero (Vocal Version)", "Bel Suono & DJ Magic Finger - Topic",
                 "ytmusic", "https://www.youtube.com/watch?v=pWBylkf4bmE", str(second))

    pwb_url = "https://web.archive.org/web/20230419053406/www.youtube.com/watch?v=pWBylkf4bmE"
    pwb_meta = _archive_meta("Te Quiero (Vocal Version)",
                             "Bel Suono & DJ Magic Finger - Topic",
                             "UCU-md8keZCIut5jJW2sD_AQ", 185,
                             pwb_url, "20230419053406")
    monkeypatch.setattr("sources.youtube_source.DB", db)
    monkeypatch.setattr(
        "sources.youtube_source.fetch_archived_metadata",
        lambda vid: pwb_meta if vid == "pWBylkf4bmE" else None,
    )
    entry = {"id": "Y8WajG8Ds30", "title": None, "artist": None}
    with caplog.at_level(logging.INFO, logger="ShipTones"):
        reference, archived = _downloader()._recover_reference_metadata(
            entry, "Unknown Artist - Без названия"
        )
    assert archived == pwb_meta
    assert reference["title"] == "Te Quiero (Vocal Version)"
    assert reference["channel_id"] == "UCU-md8keZCIut5jJW2sD_AQ"
    assert reference["duration"] == 185
    assert reference["_archive_sibling_id"] == "pWBylkf4bmE"
    assert "file_hash=" in caplog.text
    assert pwb_url in caplog.text


def test_find_verified_replacement_uses_archive_metadata(monkeypatch, caplog):
    archive_url = "https://web.archive.org/web/20260630152432/www.youtube.com/watch?v=MxnD6VNrvoQ"
    meta = _archive_meta("Most Wanted", "TOWA - Topic", "UClFEmi9FSEjoaf7Ft_tOLeg",
                         92, archive_url, "20260630152432")
    monkeypatch.setattr("sources.youtube_source.fetch_archived_metadata", lambda vid: meta)
    queries = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, query, download=False):
            queries.append(query)
            return {"entries": [
                {"id": "3W4_pIkKJ84", "title": "Most Wanted (feat. Token)",
                 "channel": "Towa - Topic", "channel_id": "UClFEmi9FSEjoaf7Ft_tOLeg",
                 "duration": 96},
                {"id": "EXACT123456", "title": "Most Wanted",
                 "channel": "TOWA - Topic", "channel_id": "UClFEmi9FSEjoaf7Ft_tOLeg",
                 "duration": 92},
            ]}

    monkeypatch.setattr("sources.youtube_source.yt_dlp.YoutubeDL", FakeYDL)
    entry = {"id": "MxnD6VNrvoQ", "title": "Towa - Topic - Most Wanted",
             "artist": "Towa - Topic", "duration": 96}
    with caplog.at_level(logging.INFO, logger="ShipTones"):
        candidate = _downloader()._find_verified_replacement(entry, "Towa - Most Wanted")
    assert candidate and candidate["id"] == "EXACT123456"
    assert queries == ["ytsearch20:TOWA Most Wanted"]
    assert archive_url in caplog.text
    assert "3W4_pIkKJ84" in caplog.text and "отклонён" in caplog.text


def test_archived_metadata_rejects_near_miss_candidates():
    verify = YouTubeDownloader._verify_replacement_candidate
    to_ref = YouTubeDownloader._reference_from_archive

    cases = [
        # (архивные метаданные, кандидат)
        (
            ("Te Quiero (Vocal Version)", "Bel Suono & DJ Magic Finger - Topic",
             "UCU-md8keZCIut5jJW2sD_AQ", 185),
            {"id": "QGDyveXahck", "title": "Te Quiero",
             "channel": "DJ Magic Finger - Topic", "channel_id": "UCTNMPWmGjOUqllAnjI_AaXQ",
             "duration": 187},
        ),
        (
            ("Most Wanted", "TOWA - Topic", "UClFEmi9FSEjoaf7Ft_tOLeg", 92),
            {"id": "3W4_pIkKJ84", "title": "Most Wanted (feat. Token)",
             "channel": "Towa - Topic", "channel_id": "UClFEmi9FSEjoaf7Ft_tOLeg",
             "duration": 96},
        ),
        (
            ("Tu me manques", "Mia Martina - Topic", "UC6a7sD4rFwDVgtJDhxcx5Nw", 228),
            {"id": "LAunhTfOBFw", "title": "Mia Martina - Tu me manques",
             "channel": "BOBURCHIK", "channel_id": "UCrngICR6lJi9Bx5Vy6NkuKg",
             "duration": 228},
        ),
        (
            ("MIDDLE OF THE NIGHT", "Our Last Night - Topic",
             "UCYW1nL0TZhQVLbS6KATqtig", 185),
            {"id": "s_1_PEQ_6qk",
             "title": "Elley Duhé - MIDDLE OF THE NIGHT (Rock Cover by Our Last Night)",
             "channel": "Our Last Night", "channel_id": "UC599MoN2FAQyhHeopdKDHqA",
             "duration": 196},
        ),
    ]
    for (title, author, cid, duration), candidate in cases:
        ref = to_ref({"id": "orig1234567"}, _archive_meta(title, author, cid, duration, "u", "t"))
        ok, why = verify(ref, candidate)
        assert not ok, (candidate["id"], why)

    # Точный дубль (то же название/канал/длительность, другой ID) проходит.
    ref = to_ref({"id": "orig1234567"},
                 _archive_meta("Most Wanted", "TOWA - Topic",
                               "UClFEmi9FSEjoaf7Ft_tOLeg", 92, "u", "t"))
    ok, why = verify(ref, {
        "id": "EXACT123456", "title": "Most Wanted", "channel": "TOWA - Topic",
        "channel_id": "UClFEmi9FSEjoaf7Ft_tOLeg", "duration": 92,
    })
    assert ok, why
