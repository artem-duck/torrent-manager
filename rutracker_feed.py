"""Read RuTracker's public Atom updates without a browser or account."""

import base64
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import requests


ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}
FEED_URL = "https://feed.rutracker.cc/atom/f/{forum_id}.atom"
FEED_CACHE_SECONDS = 60
MAX_FEED_BYTES = 4 * 1024 * 1024
TRACKER_HOSTS = {"rutracker.org", "rutracker.net", "rutracker.nl", "rutracker.cr", "rutr.life"}


@dataclass(frozen=True)
class FeedEntry:
    topic_id: int
    title: str
    updated_at: datetime
    magnet: str | None
    info_hash: str | None


@dataclass(frozen=True)
class FeedSnapshot:
    entries: dict[int, FeedEntry]
    total_entries: int


_cache: dict[int, tuple[float, FeedSnapshot]] = {}
_cache_lock = threading.Lock()


def topic_id_from_url(url: str) -> int:
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").removeprefix("www.")
    values = parse_qs(parsed.query).get("t", [])
    if (
        parsed.scheme not in {"http", "https"}
        or host not in TRACKER_HOSTS
        or parsed.path.lower() != "/forum/viewtopic.php"
        or len(values) != 1
        or not re.fullmatch(r"[0-9]+", values[0])
        or int(values[0]) <= 0
    ):
        raise ValueError("Укажите ссылку на тему RuTracker в формате /forum/viewtopic.php?t=…")
    return int(values[0])


def magnet_info_hash(magnet: str) -> str:
    parsed = urlsplit(magnet)
    hashes = set()
    if parsed.scheme != "magnet" or any(character in magnet for character in "\r\n\0"):
        raise ValueError("Некорректная magnet-ссылка")
    for value in parse_qs(parsed.query).get("xt", []):
        if not value.lower().startswith("urn:btih:"):
            continue
        value = value[9:]
        if re.fullmatch(r"[a-fA-F0-9]{40}", value):
            hashes.add(value.lower())
        elif re.fullmatch(r"[A-Z2-7]{32}", value.upper()):
            hashes.add(base64.b32decode(value.upper()).hex())
    if len(hashes) != 1:
        raise ValueError("Magnet-ссылка не содержит однозначный BitTorrent info hash")
    return hashes.pop()


def parse_atom_feed(data: bytes) -> FeedSnapshot:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise RuntimeError("RuTracker вернул некорректную Atom-ленту") from exc
    if root.tag != f"{{{ATOM_NS['atom']}}}feed":
        raise RuntimeError("RuTracker вернул ответ, который не является Atom-лентой")

    items = root.findall("atom:entry", ATOM_NS)
    entries = {}
    for item in items:
        links = item.findall("atom:link", ATOM_NS)
        topic_id = None
        for link in links:
            try:
                topic_id = topic_id_from_url(link.get("href", ""))
                break
            except ValueError:
                continue
        if topic_id is None:
            continue

        try:
            updated_at = datetime.fromisoformat(item.findtext("atom:updated", "", ATOM_NS))
            if updated_at.tzinfo is None:
                continue
        except ValueError:
            continue

        magnet = None
        info_hash = None
        for link in links:
            if link.get("rel") != "enclosure":
                continue
            href = link.get("href", "")
            try:
                info_hash = magnet_info_hash(href)
                magnet = href
                break
            except ValueError:
                continue

        previous = entries.get(topic_id)
        if previous is None or updated_at > previous.updated_at or (
            updated_at == previous.updated_at and magnet and not previous.magnet
        ):
            entries[topic_id] = FeedEntry(
                topic_id, item.findtext("atom:title", "", ATOM_NS)[:300], updated_at, magnet, info_hash
            )

    if items and not entries:
        raise RuntimeError("В Atom-ленте не удалось распознать ни одной темы RuTracker")
    return FeedSnapshot(entries, len(items))


def get_atom_feed(forum_id: int = 0, *, force: bool = False) -> FeedSnapshot:
    if forum_id < 0:
        raise ValueError("ID раздела Atom должен быть неотрицательным числом")
    with _cache_lock:
        cached = _cache.get(forum_id)
        if cached and not force and time.monotonic() - cached[0] < FEED_CACHE_SECONDS:
            return cached[1]

        try:
            with requests.get(FEED_URL.format(forum_id=forum_id), timeout=(10, 20), stream=True) as response:
                response.raise_for_status()
                data = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    data.extend(chunk)
                    if len(data) > MAX_FEED_BYTES:
                        raise RuntimeError("Atom-лента превысила допустимый размер")
        except requests.RequestException as exc:
            raise RuntimeError(f"Не удалось получить Atom-ленту RuTracker (раздел {forum_id}): {exc}") from exc

        snapshot = parse_atom_feed(bytes(data))
        _cache[forum_id] = (time.monotonic(), snapshot)
        return snapshot
