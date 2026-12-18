"""Метаданные удалённых/скрытых видео YouTube из Wayback Machine.

Используются только как доказательство при поиске проверенного дубля:
если прямой ролик недоступен, достаём его архивный снимок и берём оттуда
оригинальные название, канал, channel_id и длительность. В UI ничего не
пишется — подробности идут в shiptones.log.
"""

import gzip
import html as html_lib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import logger

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
_WAYBACK_API = "https://archive.org/wayback/available"
_HTTP_TIMEOUT = 12
_HTTP_LOCK = threading.Lock()
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_HISTORY_TIMESTAMPS = (
    "20240101", "20230101", "20220101", "20210101",
    "20200101", "20180101", "20160101",
)
_MAX_EXTRA_SNAPSHOTS = 5


def clear_cache():
    """Сбросить кэш (для тестов)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _text(node):
    if isinstance(node, str):
        return node.strip()
    if not isinstance(node, dict):
        return ""
    if isinstance(node.get("simpleText"), str):
        return node["simpleText"].strip()
    if isinstance(node.get("content"), str):
        return node["content"].strip()
    runs = node.get("runs")
    if isinstance(runs, list):
        return "".join(
            str(r.get("text") or "") for r in runs if isinstance(r, dict)
        ).strip()
    return ""


def _parse_duration(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        total = int(float(value))
        return total if total > 0 else None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        total = int(float(text))
        return total if total > 0 else None
    if ":" in text:
        try:
            parts = [int(p) for p in text.split(":")]
        except ValueError:
            return None
        total = 0
        for part in parts:
            total = total * 60 + part
        return total if total > 0 else None
    match = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", text)
    if match:
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or 0)
        seconds = int(match.group(3) or 0)
        total = hours * 3600 + minutes * 60 + seconds
        return total or None
    return None


def _decode_assignment(html_text, var_name):
    """Достать JSON, присвоенный переменной (ytInitialPlayerResponse и т.п.)."""
    pattern = re.compile(
        r"(?:var\s+)?(?:(?:window|document)\s*\[\s*[\"'])?"
        + re.escape(var_name)
        + r"[\"']?\s*\]?\s*=\s*"
    )
    decoder = json.JSONDecoder()
    for match in pattern.finditer(html_text):
        pos = match.end()
        while pos < len(html_text) and html_text[pos].isspace():
            pos += 1
        try:
            obj, _ = decoder.raw_decode(html_text, pos)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _iter_dicts(root):
    stack = [root]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            yield current
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def _parse_player_response(player_response):
    out = {}
    if not isinstance(player_response, dict):
        return out
    status = player_response.get("playabilityStatus")
    if isinstance(status, dict) and status.get("status"):
        out["playability"] = str(status.get("status"))
    video_details = player_response.get("videoDetails")
    if not isinstance(video_details, dict):
        video_details = {}
    micro = player_response.get("microformat")
    microformat = {}
    if isinstance(micro, dict) and isinstance(micro.get("playerMicroformatRenderer"), dict):
        microformat = micro["playerMicroformatRenderer"]

    title = str(video_details.get("title") or "").strip()
    author = str(video_details.get("author") or microformat.get("ownerChannelName") or "").strip()
    channel_id = str(
        video_details.get("channelId") or microformat.get("externalChannelId") or ""
    ).strip()
    duration = (
        _parse_duration(video_details.get("lengthSeconds"))
        or _parse_duration(microformat.get("lengthSeconds"))
    )
    description = str(video_details.get("shortDescription") or "").strip()
    if not description:
        description = _text(microformat.get("description"))
    publish_date = str(
        microformat.get("publishDate") or microformat.get("uploadDate") or ""
    ).strip()

    if title:
        out["title"] = title
    if author:
        out["author"] = author
    if channel_id:
        out["channel_id"] = channel_id
    if duration:
        out["duration"] = duration
    if description:
        out["description"] = description
    if publish_date:
        out["publish_date"] = publish_date
    return out


def _parse_initial_data(initial_data):
    out = {}
    if not isinstance(initial_data, dict):
        return out
    primary = None
    secondary = None
    for node in _iter_dicts(initial_data):
        if primary is None and isinstance(node.get("videoPrimaryInfoRenderer"), dict):
            primary = node["videoPrimaryInfoRenderer"]
        if secondary is None and isinstance(node.get("videoSecondaryInfoRenderer"), dict):
            secondary = node["videoSecondaryInfoRenderer"]
        if primary is not None and secondary is not None:
            break

    if isinstance(primary, dict):
        title = _text(primary.get("title"))
        if title:
            out["title"] = title
        date_text = _text(primary.get("dateText"))
        if date_text:
            out["publish_date_text"] = date_text
        duration = (
            _parse_duration(primary.get("lengthSeconds"))
            or _parse_duration(primary.get("lengthInSeconds"))
            or _parse_duration(primary.get("lengthText"))
        )
        if duration:
            out["duration"] = duration

    if isinstance(secondary, dict):
        owner_block = secondary.get("owner")
        owner = (
            owner_block.get("videoOwnerRenderer")
            if isinstance(owner_block, dict) else None
        )
        if isinstance(owner, dict):
            author = _text(owner.get("title"))
            if author:
                out["author"] = author
            navigation = owner.get("navigationEndpoint")
            if isinstance(navigation, dict):
                browse = navigation.get("browseEndpoint")
                if isinstance(browse, dict) and browse.get("browseId"):
                    out["channel_id"] = str(browse["browseId"])
        description = _text(secondary.get("attributedDescription"))
        if not description:
            description = _text(secondary.get("description"))
        if description:
            out["description"] = description
    return out


def _meta_tag(html_text, name):
    patterns = (
        r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]+content=["\']([^"\']*)["\']'
        % re.escape(name),
        r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+(?:property|name)=["\']%s["\']'
        % re.escape(name),
    )
    for pattern in patterns:
        match = re.search(pattern, html_text, re.I | re.S)
        if match:
            value = html_lib.unescape(match.group(1)).strip()
            if value:
                return value
    return ""


def parse_archive_html(html_text, video_id=None):
    """Разобрать HTML архивного снимка YouTube в единый словарь метаданных."""
    if not html_text:
        return {}
    player = _parse_player_response(
        _decode_assignment(html_text, "ytInitialPlayerResponse")
    )
    initial = _parse_initial_data(
        _decode_assignment(html_text, "ytInitialData")
    )
    meta = {}

    def pick(key):
        for source in (player, initial):
            value = source.get(key)
            if value not in (None, "", 0):
                return value
        return None

    title = pick("title") or _meta_tag(html_text, "og:title")
    if title and title.strip().lower() in ("youtube", "youtube music"):
        title = ""
    author = pick("author")
    channel_id = pick("channel_id")
    duration = _parse_duration(pick("duration"))
    description = pick("description") or _meta_tag(html_text, "og:description")
    publish_date = pick("publish_date") or pick("publish_date_text")

    if title:
        meta["title"] = title
    if author:
        meta["author"] = author
    if channel_id:
        meta["channel_id"] = channel_id
    if duration:
        meta["duration"] = duration
    if description:
        meta["description"] = description
    if publish_date:
        meta["publish_date"] = publish_date
    if player.get("playability"):
        meta["playability"] = player["playability"]
    if video_id:
        meta["video_id"] = video_id
    if not meta.get("title"):
        return {}
    return meta


def _http_get_bytes(url, timeout=_HTTP_TIMEOUT):
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
        },
    )
    with _HTTP_LOCK:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            encoding = (response.headers.get("Content-Encoding") or "").lower()
    if raw[:2] == b"\x1f\x8b" or "gzip" in encoding:
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    return raw


def _http_get_text(url, timeout=_HTTP_TIMEOUT, attempts=3):
    last_error = None
    for attempt in range(attempts):
        try:
            text = _http_get_bytes(url, timeout=timeout).decode("utf-8", "replace")
            time.sleep(0.15)
            return text
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        except Exception as error:  # timeout, DNS, connection reset
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(1.0 * (attempt + 1))
                continue
            break
    raise last_error if last_error is not None else RuntimeError("archive request failed")


def _wayback_available(original_url, timestamp=None):
    params = {"url": original_url}
    if timestamp:
        params["timestamp"] = str(timestamp)
    url = _WAYBACK_API + "?" + urllib.parse.urlencode(params)
    try:
        payload = _http_get_text(url, timeout=10, attempts=2)
        data = json.loads(payload)
    except Exception as error:
        logger.debug("Wayback availability failed for %s: %s", original_url, error)
        return None
    if not isinstance(data, dict):
        return None
    closest = (data.get("archived_snapshots") or {}).get("closest")
    if not isinstance(closest, dict) or not closest.get("available") or not closest.get("url"):
        return None
    snapshot_timestamp = str(closest.get("timestamp") or "").strip()
    if not re.fullmatch(r"\d{14}", snapshot_timestamp):
        match = re.search(r"/web/(\d{14})/", str(closest.get("url") or ""))
        snapshot_timestamp = match.group(1) if match else ""
    if not snapshot_timestamp:
        return None
    return {
        "timestamp": snapshot_timestamp,
        "original": original_url,
        "archive_url": f"https://web.archive.org/web/{snapshot_timestamp}/{original_url}",
    }


def _fetch_snapshot_metadata(snapshot):
    raw_url = (
        f"https://web.archive.org/web/{snapshot['timestamp']}id_/"
        f"{snapshot['original']}"
    )
    html_text = _http_get_text(raw_url, timeout=15, attempts=3)
    return parse_archive_html(html_text)


def _has_identity(meta):
    return bool(meta.get("title") and (meta.get("channel_id") or meta.get("author")))


def _is_complete(meta):
    return bool(_has_identity(meta) and meta.get("duration"))


def _is_player_ok(meta):
    return str(meta.get("playability") or "").upper() in ("", "OK")


def _is_complete_ok(meta):
    return _is_player_ok(meta) and _is_complete(meta)


def fetch_archived_metadata(video_id):
    """Вернуть архивные метаданные видео или None (с кэшированием)."""
    video_id = str(video_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return None
    with _CACHE_LOCK:
        if video_id in _CACHE:
            return _CACHE[video_id]

    forms = (
        f"www.youtube.com/watch?v={video_id}",
        f"music.youtube.com/watch?v={video_id}",
    )
    snapshots = []
    seen_timestamps = set()
    for form in forms:
        snapshot = _wayback_available(form)
        if snapshot and snapshot["timestamp"] not in seen_timestamps:
            seen_timestamps.add(snapshot["timestamp"])
            snapshots.append(snapshot)

    found = []  # [(snapshot, parsed_meta)]
    checked = 0

    def consider(snapshot):
        nonlocal checked
        checked += 1
        try:
            meta = _fetch_snapshot_metadata(snapshot)
        except Exception as error:
            logger.debug("Wayback snapshot %s недоступен: %s", snapshot["archive_url"], error)
            return
        if meta:
            found.append((snapshot, meta))

    def have_complete_ok():
        return any(_is_complete_ok(meta) for _snapshot, meta in found)

    for snapshot in snapshots:
        consider(snapshot)
        if have_complete_ok():
            break

    if snapshots and not have_complete_ok():
        extra = 0
        for timestamp in _HISTORY_TIMESTAMPS:
            if extra >= _MAX_EXTRA_SNAPSHOTS:
                break
            snapshot = _wayback_available(
                f"www.youtube.com/watch?v={video_id}", timestamp=timestamp
            )
            if not snapshot or snapshot["timestamp"] in seen_timestamps:
                continue
            seen_timestamps.add(snapshot["timestamp"])
            extra += 1
            consider(snapshot)
            if have_complete_ok():
                break

    # Приоритет — снимок с полноценным player response (playability OK):
    # у LOGIN_REQUIRED-снимков ytInitialData может отдавать другие каналы/без длительности.
    best = None
    for snapshot, meta in found:
        if _is_complete_ok(meta):
            best = (snapshot, meta)
            break
    if best is not None:
        source, merged = best
        merged = dict(merged)
    else:
        merged = {}
        for want_ok in (True, False):
            for _snapshot, meta in found:
                if _is_player_ok(meta) != want_ok:
                    continue
                for key, value in meta.items():
                    if key == "playability":
                        continue
                    if value not in (None, "", 0) and not merged.get(key):
                        merged[key] = value
        source = None
        for snapshot, meta in found:
            if _is_player_ok(meta) and _has_identity(meta):
                source = snapshot
                break
        if source is None:
            for snapshot, meta in found:
                if _has_identity(meta):
                    source = snapshot
                    break
        if source is None and snapshots:
            source = snapshots[0]

    result = None
    if isinstance(merged, dict) and merged.get("title"):
        if best is not None:
            source = best[0]
        source = source or {}
        result = dict(merged)
        result["video_id"] = video_id
        result["archive_url"] = source.get("archive_url") or ""
        result["archive_timestamp"] = source.get("timestamp") or ""
        result["archive_original_url"] = source.get("original") or ""
        result["archive_snapshots_checked"] = checked
        logger.info(
            "Wayback: для %s найден снимок %s (проверено снимков: %d) — "
            "title=%r, author=%r, channel_id=%r, duration=%s",
            video_id, result["archive_url"], checked, result.get("title"),
            result.get("author"), result.get("channel_id"), result.get("duration"),
        )
    else:
        logger.info(
            "Wayback: для %s архивных метаданных не найдено (проверено снимков: %d)",
            video_id, checked,
        )

    with _CACHE_LOCK:
        _CACHE[video_id] = result
    return result
