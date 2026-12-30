#!/usr/bin/env python3
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import time
import threading
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, flash, g, redirect, render_template, request, session, url_for
from qbittorrentapi import Client, NotFound404Error
from packaging.version import Version
from werkzeug.serving import WSGIRequestHandler

from telegram_bot import TelegramNotifier
from rutracker_feed import FEED_URL, get_atom_feed, magnet_info_hash, topic_id_from_url


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "app.db"
REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "60"))
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
SECRET_KEY = os.getenv("SECRET_KEY", "change-me-please")
APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Europe/Moscow")
APP_TZ = ZoneInfo(APP_TIMEZONE)

RUTRACKER_LOGIN_URL = "https://rutracker.org/forum/login.php"
RUTRACKER_BASE_URL = "https://rutracker.org"
RUTRACKER_SOURCE = os.getenv("RUTRACKER_SOURCE", "atom").strip().lower()
if RUTRACKER_SOURCE not in {"atom", "web"}:
    raise ValueError("RUTRACKER_SOURCE должен быть atom или web")
FLARESOLVERR_URL = os.getenv("FLARESOLVERR_URL", "http://flaresolverr:8191")
FLARESOLVERR_TIMEOUT = int(os.getenv("FLARESOLVERR_TIMEOUT", "150"))
FLARESOLVERR_RETRIES = int(os.getenv("FLARESOLVERR_RETRIES", "2"))
FLARESOLVERR_STARTUP_TIMEOUT = int(os.getenv("FLARESOLVERR_STARTUP_TIMEOUT", "180"))
FLARESOLVERR_FAILURE_COOLDOWN = int(os.getenv("FLARESOLVERR_FAILURE_COOLDOWN", "300"))
RUTRACKER_STATE_FILE = DATA_DIR / "cookies" / "rutracker_session.json"

_flare_lock = threading.Lock()
_flare_retry_not_before = 0.0
_job_lock = threading.Lock()
telegram_notifier = TelegramNotifier(DB_PATH, APP_TIMEZONE)

app = Flask(__name__)
app.secret_key = SECRET_KEY
scheduler = BackgroundScheduler(timezone="UTC")


class LocalTimeRequestHandler(WSGIRequestHandler):
    def log_date_time_string(self) -> str:
        return datetime.now(APP_TZ).strftime("%d/%b/%Y %H:%M:%S")


class LocalTimeFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=APP_TZ)
        return dt.strftime(datefmt or "%d.%m.%Y %H:%M:%S")


def setup_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(LocalTimeFormatter("%(asctime)s %(levelname)s: %(message)s"))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def now_iso() -> str:
    return datetime.now(APP_TZ).isoformat(timespec="seconds")


def format_local_time(value: str | None) -> str:
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=APP_TZ)
        return dt.astimezone(APP_TZ).strftime("%d.%m.%Y %H:%M:%S")
    except ValueError:
        return value


app.jinja_env.filters["localtime"] = format_local_time


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _ensure_column(cursor, table: str, column: str, definition: str):
    cursor.execute(f"PRAGMA table_info({table})")
    columns = {row[1] for row in cursor.fetchall()}
    if column not in columns:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "cookies").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "torrents").mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    cursor = db.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            rutracker_user TEXT NOT NULL DEFAULT '',
            rutracker_pass TEXT NOT NULL DEFAULT '',
            qb_host TEXT NOT NULL DEFAULT '',
            qb_user TEXT NOT NULL DEFAULT '',
            qb_pass TEXT NOT NULL DEFAULT '',
            global_check_interval_min INTEGER NOT NULL DEFAULT 30,
            updated_at TEXT NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS torrent_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            rutracker_url TEXT NOT NULL UNIQUE,
            save_path TEXT NOT NULL,
            category TEXT DEFAULT '',
            torrent_name_keyword TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            check_interval_min INTEGER,
            last_hash TEXT,
            last_checked_at TEXT,
            last_status TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS job_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER,
            level TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (job_id) REFERENCES torrent_jobs(id) ON DELETE CASCADE
        )
        """
    )
    _ensure_column(cursor, "app_settings", "telegram_bot_token", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(cursor, "app_settings", "telegram_enabled", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(cursor, "torrent_jobs", "qb_hash", "TEXT")
    _ensure_column(cursor, "torrent_jobs", "qb_completed_hash", "TEXT")
    _ensure_column(cursor, "torrent_jobs", "feed_forum_id", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(cursor, "torrent_jobs", "atom_magnet", "TEXT")
    _ensure_column(cursor, "torrent_jobs", "atom_updated_at", "TEXT")
    _ensure_column(cursor, "torrent_jobs", "atom_title", "TEXT")
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS telegram_subscribers (
            chat_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL DEFAULT '',
            notify_all INTEGER NOT NULL DEFAULT 1,
            notify_errors INTEGER NOT NULL DEFAULT 1,
            notify_updated INTEGER NOT NULL DEFAULT 1,
            notify_added INTEGER NOT NULL DEFAULT 1,
            notify_completed INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    _ensure_column(cursor, "telegram_subscribers", "notify_completed", "INTEGER NOT NULL DEFAULT 1")
    ts = now_iso()
    cursor.execute("SELECT id FROM app_settings WHERE id = 1")
    if cursor.fetchone() is None:
        cursor.execute(
            """
            INSERT INTO app_settings (
                id, rutracker_user, rutracker_pass, qb_host, qb_user, qb_pass, global_check_interval_min, updated_at
            ) VALUES (1, '', '', 'http://127.0.0.1:8080', 'admin', '', 30, ?)
            """,
            (ts,),
        )
    db.commit()
    db.close()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


def log_event(db, level: str, message: str, job_id=None, event_type=None, telegram_events=None):
    db.execute(
        "INSERT INTO job_logs (job_id, level, message, created_at) VALUES (?, ?, ?, ?)",
        (job_id, level, message, now_iso()),
    )
    db.commit()

    job_name = None
    if job_id is not None:
        row = db.execute("SELECT name FROM torrent_jobs WHERE id = ?", (job_id,)).fetchone()
        if row:
            job_name = row["name"]

    events = list(telegram_events or [])
    if not events:
        if event_type:
            events = [event_type]
        elif level == "ERROR":
            events = ["error"]
        elif "не изменился" in message:
            events = ["unchanged"]
        elif "обновлён" in message.lower():
            events = ["updated"]
        elif "добавлен в qbittorrent" in message.lower():
            events = ["added"]

    for event in events:
        telegram_notifier.notify(message, level, job_name, event)


def get_settings(db):
    return db.execute("SELECT * FROM app_settings WHERE id = 1").fetchone()


def get_qb_client(settings):
    qb = Client(
        host=settings["qb_host"],
        username=settings["qb_user"],
        password=settings["qb_pass"],
    )
    qb.auth_log_in()
    return qb


def _load_rutracker_state() -> dict:
    if RUTRACKER_STATE_FILE.exists():
        try:
            data = json.loads(RUTRACKER_STATE_FILE.read_text())
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    for legacy in (DATA_DIR / "cookies").glob("job_*_state.json"):
        try:
            legacy_data = json.loads(legacy.read_text())
            if legacy_data:
                state = {"cookies": legacy_data if isinstance(legacy_data, list) else legacy_data.get("cookies", [])}
                _save_rutracker_state(state)
                return state
        except json.JSONDecodeError:
            continue
    return {"cookies": [], "user_agent": None}


def _save_rutracker_state(state: dict):
    RUTRACKER_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    cookies = _dedupe_cookies(_normalize_cookies(state.get("cookies")))
    payload = {"cookies": cookies, "user_agent": state.get("user_agent")}
    RUTRACKER_STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2))


def _dedupe_cookies(cookies: list) -> list:
    unique = {}
    for cookie in cookies:
        key = (cookie.get("name"), cookie.get("domain"), cookie.get("path"))
        unique[key] = cookie
    return list(unique.values())


def _normalize_cookies(cookies) -> list:
    if not cookies:
        return []
    if isinstance(cookies, list):
        return cookies
    if isinstance(cookies, dict):
        return [{"name": name, "value": value} for name, value in cookies.items()]
    return []


class FlareSolverrError(RuntimeError):
    pass


def _flare_is_ready() -> bool:
    try:
        resp = requests.get(f"{FLARESOLVERR_URL}/health", timeout=10)
        if resp.status_code != 200:
            return False
        data = resp.json()
        return data.get("status") == "ok"
    except requests.RequestException:
        return False


def _wait_for_flaresolverr(timeout: int | None = None):
    deadline = time.monotonic() + (timeout or FLARESOLVERR_STARTUP_TIMEOUT)
    while time.monotonic() < deadline:
        if _flare_is_ready():
            return
        time.sleep(3)
    raise RuntimeError(
        f"FlareSolverr недоступен по адресу {FLARESOLVERR_URL}. "
        f"Подождите ~2 мин после перезапуска и попробуйте снова."
    )


def _flare_call(payload: dict) -> dict:
    # maxTimeout only covers the challenge. Browser startup and shutdown also take time.
    http_timeout = FLARESOLVERR_TIMEOUT + FLARESOLVERR_STARTUP_TIMEOUT + 30
    resp = requests.post(f"{FLARESOLVERR_URL}/v1", json=payload, timeout=(10, http_timeout))
    if resp.status_code == 500:
        raise FlareSolverrError(resp.json().get("message", resp.text))
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "ok":
        raise FlareSolverrError(data.get("message", "FlareSolverr вернул ошибку"))
    return data["solution"]


def _flare_validate_page(response: str, url: str):
    if not response or len(response) < 200:
        raise RuntimeError("FlareSolverr вернул пустой ответ")
    title_lower = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", response, re.IGNORECASE | re.DOTALL)
    if match:
        title_lower = html.unescape(match.group(1)).strip().lower()
    bad_markers = (
        "new tab",
        "just a moment",
        "attention required",
        "checking your browser",
        "please wait",
        "один момент",
    )
    if any(marker in title_lower for marker in bad_markers):
        raise RuntimeError(f"Cloudflare не пройден для {url} (страница: {title_lower or 'unknown'})")


def _page_title_lower(text: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return html.unescape(match.group(1)).strip().lower()


def _is_cloudflare_page(text: str) -> bool:
    title_lower = _page_title_lower(text)
    bad_markers = (
        "new tab",
        "just a moment",
        "attention required",
        "checking your browser",
        "please wait",
        "один момент",
    )
    return any(marker in title_lower for marker in bad_markers)


def _is_login_page(text: str) -> bool:
    return "login_username" in text and "login_password" in text


def _has_rutracker_session(state: dict) -> bool:
    names = {cookie.get("name") for cookie in _normalize_cookies(state.get("cookies"))}
    return "bb_session" in names and "cf_clearance" in names


def _flare_request(payload: dict, cookies=None) -> dict:
    global _flare_retry_not_before
    # Without a session ID, FlareSolverr manages a temporary browser and quits it
    # even when the request fails. Cookies are carried over by the caller.
    payload["maxTimeout"] = FLARESOLVERR_TIMEOUT * 1000
    normalized = _normalize_cookies(cookies)
    if normalized:
        payload["cookies"] = normalized

    with _flare_lock:
        remaining = _flare_retry_not_before - time.monotonic()
        if remaining > 0:
            raise RuntimeError(f"FlareSolverr: пауза после ошибки. Новый запуск браузера возможен через {int(remaining) + 1} сек.")

        _wait_for_flaresolverr()
        for attempt in range(1, FLARESOLVERR_RETRIES + 1):
            try:
                solution = _flare_call(payload)
                _flare_validate_page(solution.get("response", ""), payload["url"])
                return solution
            except (requests.Timeout, requests.ConnectionError) as err:
                # The server may still be running the previous browser after a
                # transport failure. Do not start another browser immediately.
                _flare_retry_not_before = time.monotonic() + FLARESOLVERR_TIMEOUT + FLARESOLVERR_STARTUP_TIMEOUT
                raise RuntimeError(f"FlareSolverr: соединение прервано, новые запросы временно приостановлены ({err})") from err
            except Exception as err:
                logging.warning("FlareSolverr %s %s attempt %s/%s failed: %s", payload["cmd"], payload["url"], attempt, FLARESOLVERR_RETRIES, err)
                if isinstance(err, FlareSolverrError) and "timeout after" in str(err).lower():
                    _flare_retry_not_before = time.monotonic() + FLARESOLVERR_FAILURE_COOLDOWN
                    path = urlsplit(payload["url"]).path or "/"
                    raise RuntimeError(
                        f"FlareSolverr: браузер не завершил запрос {payload['cmd']} {path} за "
                        f"{FLARESOLVERR_TIMEOUT} сек. Следующий запуск браузера возможен через "
                        f"{FLARESOLVERR_FAILURE_COOLDOWN} сек. Причина: {err}"
                    ) from err
                if attempt == FLARESOLVERR_RETRIES:
                    raise RuntimeError(f"FlareSolverr не смог решить Cloudflare после {attempt} попыток: {err}") from err
                time.sleep(min(5 * attempt, 20))

    raise RuntimeError("FlareSolverr: число попыток должно быть положительным")


def _flare_get(url, cookies=None):
    return _flare_request({"cmd": "request.get", "url": url}, cookies)


def _flare_post(url, post_data, cookies=None):
    return _flare_request({"cmd": "request.post", "url": url, "postData": post_data}, cookies)


def _requests_with_rutracker_state(url: str, state: dict) -> requests.Response:
    session = requests.Session()
    user_agent = state.get("user_agent")
    if user_agent:
        session.headers["User-Agent"] = user_agent
    for cookie in _normalize_cookies(state.get("cookies")):
        session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain") or ".rutracker.org",
            path=cookie.get("path") or "/",
        )
    resp = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    return resp


def _is_torrent_bytes(data: bytes) -> bool:
    return bool(data) and data[:1] == b"d"


def rutracker_login(user: str, password: str):
    solution = _flare_get(RUTRACKER_BASE_URL)
    cookies = solution.get("cookies", [])
    user_agent = solution.get("userAgent")

    if "logout" not in solution.get("response", "").lower():
        post_data = f"login_username={user}&login_password={password}&login=%D0%92%D1%85%D0%BE%D0%B4"
        solution = _flare_post(RUTRACKER_LOGIN_URL, post_data, cookies=cookies)
        cookies = solution.get("cookies", cookies)
        if "logout" not in solution.get("response", "").lower():
            raise RuntimeError("Логин RuTracker не подтверждён")

    _save_rutracker_state({"cookies": cookies, "user_agent": solution.get("userAgent") or user_agent})


def ensure_rutracker_session(settings):
    state = _load_rutracker_state()
    if _has_rutracker_session(state):
        try:
            resp = _requests_with_rutracker_state(f"{RUTRACKER_BASE_URL}/forum/index.php", state)
            if "logout" in resp.text.lower() and not _is_cloudflare_page(resp.text):
                logging.info("RuTracker session is valid")
                return state
        except requests.RequestException as err:
            logging.info("Saved RuTracker session check failed: %s", err)

    logging.info("RuTracker login required")
    rutracker_login(settings["rutracker_user"], settings["rutracker_pass"])
    return _load_rutracker_state()


def get_rutracker_content(url: str, state: dict) -> str:
    try:
        resp = _requests_with_rutracker_state(url, state)
        text = resp.text
        if not _is_cloudflare_page(text) and not _is_login_page(text):
            logging.info("RuTracker page loaded directly: %s", url)
            return text
        logging.info("Direct RuTracker request blocked, using FlareSolverr: %s", url)
    except requests.RequestException as err:
        logging.info("Direct RuTracker request failed, using FlareSolverr for %s: %s", url, err)

    solution = _flare_get(url, cookies=state.get("cookies"))
    cookies = solution.get("cookies") or state.get("cookies")
    _save_rutracker_state({"cookies": cookies, "user_agent": solution.get("userAgent") or state.get("user_agent")})
    return solution.get("response", "")


def download_rutracker_file(url: str, state: dict) -> bytes:
    try:
        resp = _requests_with_rutracker_state(url, state)
        if _is_torrent_bytes(resp.content):
            logging.info("Torrent downloaded directly: %s", url)
            return resp.content
    except requests.RequestException as err:
        logging.info("Direct torrent download failed for %s: %s", url, err)

    solution = _flare_get(url, cookies=state.get("cookies"))
    cookies = solution.get("cookies") or state.get("cookies")
    _save_rutracker_state({"cookies": cookies, "user_agent": solution.get("userAgent") or state.get("user_agent")})

    resp = _requests_with_rutracker_state(url, _load_rutracker_state())
    if _is_torrent_bytes(resp.content):
        return resp.content

    raise RuntimeError("Скачан не .torrent файл (возможно, сессия RuTracker истекла)")


def extract_download_link(page_html: str):
    content = html.unescape(page_html)
    patterns = [
        r'["\'](/forum/dl\.php\?t=\d+)["\']',
        r'["\'](https?://[^"\']+/forum/dl\.php\?t=\d+)["\']',
        r'href=["\']([^"\']*dl\.php\?t=\d+)[^"\']*["\']',
        r'data-href=["\']([^"\']*dl\.php\?t=\d+)[^"\']*["\']',
    ]
    for pattern in patterns:
        m = re.search(pattern, content, flags=re.IGNORECASE)
        if m:
            link = urljoin("https://rutracker.org", m.group(1))
            if "dl.php?t=" in link and "/forum/dl.php?t=" not in link:
                tm = re.search(r"[?&]t=(\d+)", link)
                if tm:
                    return f"https://rutracker.org/forum/dl.php?t={tm.group(1)}"
            return link
    return None


def _html_fragment_to_text(fragment: str) -> str:
    fragment = re.sub(r"(?is)<script[^>]*>.*?</script>", "", fragment)
    fragment = re.sub(r"(?is)<style[^>]*>.*?</style>", "", fragment)
    fragment = re.sub(r'(?is)<blockquote[^>]*>.*?</blockquote>', "", fragment)
    fragment = re.sub(r'(?is)<div class="q[^"]*"[^>]*>.*?</div>', "", fragment)
    fragment = re.sub(r"(?is)<img[^>]*>", "", fragment)
    fragment = re.sub(r"(?is)<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"(?is)</(p|div|tr|li|h[1-6]|pre)>", "\n", fragment)
    fragment = re.sub(r"(?is)<[^>]+>", "", fragment)
    fragment = html.unescape(fragment)
    fragment = fragment.replace("\xa0", " ")
    fragment = re.sub(r"[ \t]+\n", "\n", fragment)
    fragment = re.sub(r"\n{3,}", "\n\n", fragment)
    fragment = re.sub(r"[ \t]{2,}", " ", fragment)
    return fragment.strip()


def _clean_nick(nick: str) -> str:
    nick = html.unescape(nick or "")
    nick = re.sub(r"<wbr\s*/?>", "", nick, flags=re.I)
    nick = re.sub(r"<[^>]+>", "", nick)
    nick = re.sub(r"\s+", " ", nick).strip()
    return nick


def _extract_nick(window: str) -> str:
    poster = re.search(r"bbcode\.onclickPoster\(\s*'((?:\\'|[^'])+)'", window, flags=re.I)
    if poster:
        return _clean_nick(poster.group(1).replace("\\'", "'"))
    patterns = [
        r'data-name="([^"]+)"',
        r'<p[^>]*class="[^"]*\bnick\b[^"]*"[^>]*>[\s\S]{0,1500}?<b>([^<]+)</b>',
        r'<p[^>]*class="[^"]*\bnick\b[^"]*"[^>]*>[\s\S]{0,1500}?<a[^>]*>([\s\S]{2,80}?)</a>',
        r'class="[^"]*last-editor[^"]*"[^>]*>([^<]+)<',
        r'class="p-author"[^>]*>([^<]+)<',
    ]
    found = []
    for pattern in patterns:
        found.extend(re.finditer(pattern, window, flags=re.IGNORECASE))
    if not found:
        return ""
    return _clean_nick(found[-1].group(1))


def _extract_post_time(window: str) -> str:
    date = re.search(r"(\d{1,2}-[А-Яа-яA-Za-z]{3}-\d{2}\s+\d{1,2}:\d{2})", window)
    if date:
        return date.group(1)
    patterns = [
        r'class="p-link[^"]*"[^>]*>([^<]{6,80})</',
        r'class="post-time"[^>]*>[\s\S]{0,400}?>([^<]{6,80})</',
    ]
    for pattern in patterns:
        matches = list(re.finditer(pattern, window, flags=re.IGNORECASE))
        if matches:
            time_s = html.unescape(matches[-1].group(1)).strip()
            time_s = re.sub(r"\[Цитировать\]", "", time_s, flags=re.IGNORECASE).strip()
            if re.search(r"\d{1,2}:\d{2}", time_s):
                return time_s
    return ""


def _extract_divs_by_class(page_html: str, class_name: str) -> list[tuple[int, str]]:
    matches = []
    lower = page_html.lower()
    start = 0
    class_token = class_name.lower()
    while True:
        idx = lower.find("<div", start)
        if idx < 0:
            break
        tag_end = page_html.find(">", idx)
        if tag_end < 0:
            break
        open_tag = page_html[idx : tag_end + 1]
        if class_token not in open_tag.lower() or "class=" not in open_tag.lower():
            start = idx + 4
            continue
        if not re.search(rf"""class=["'][^"']*\b{re.escape(class_name)}\b[^"']*["']""", open_tag, re.I):
            start = idx + 4
            continue
        pos = tag_end + 1
        depth = 1
        cursor = pos
        while cursor < len(page_html) and depth:
            next_open = lower.find("<div", cursor)
            next_close = lower.find("</div", cursor)
            if next_close < 0:
                break
            if next_open >= 0 and next_open < next_close:
                depth += 1
                cursor = next_open + 4
            else:
                depth -= 1
                if depth == 0:
                    matches.append((idx, page_html[pos:next_close]))
                    start = next_close + 5
                    break
                cursor = next_close + 5
        else:
            start = idx + 4
    return matches


def extract_pinned_author_note(page_html: str) -> dict | None:
    match = re.search(
        r'class="t-note[^"]*t-pinned-post[^"]*"[\s\S]{0,8000}?class="note-html[^"]*post_body[^"]*">([\s\S]*?)</div>',
        page_html,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    window = page_html[max(0, match.start() - 2500) : match.end()]
    nick = _extract_nick(window)
    time_s = _extract_post_time(window)
    if not time_s:
        time_m = re.search(r'href="viewtopic\.php\?p=\d+"[^>]*>([^<]+)<', window, flags=re.I)
        if time_m:
            time_s = html.unescape(time_m.group(1)).strip()
    text = _html_fragment_to_text(match.group(1))
    if not text:
        return None
    return {"nick": nick, "time": time_s, "text": text}


def extract_topic_posts(page_html: str) -> list[dict]:
    posts = []
    parts = re.split(r'<tbody\b', page_html, flags=re.IGNORECASE)
    for part in parts[1:]:
        header_end = part.find(">")
        header = part[: max(header_end, 0) + 1]
        if not re.search(r'\bid=["\']post_\d+', header, flags=re.I):
            continue
        block = part[:80000]
        body_match = re.search(
            r'<div[^>]*\bid="p-\d+"[^>]*>([\s\S]*?)</div>\s*<!--/post_body-->',
            block,
            flags=re.I,
        )
        if not body_match:
            body_match = re.search(
                r'<div[^>]*class="[^"]*\bpost_body\b[^"]*"[^>]*>([\s\S]*?)</div>\s*<!--/post_body-->',
                block,
                flags=re.I,
            )
        if not body_match:
            continue
        nick = _extract_nick(block[: body_match.start() + 400])
        time_s = _extract_post_time(block[: body_match.start() + 800])
        text = _html_fragment_to_text(body_match.group(1))
        is_author = bool(re.search(r'class="[^"]*\bnick-author\b', block[: body_match.start()], flags=re.I))
        if nick and text:
            posts.append({"nick": nick, "time": time_s, "text": text, "is_author": is_author})
    if posts:
        return posts

    bodies = _extract_divs_by_class(page_html, "post_body")
    for start_idx, body_html in bodies:
        if re.search(r'class="note-html', page_html[max(0, start_idx - 80) : start_idx + 40], flags=re.I):
            continue
        window = page_html[max(0, start_idx - 8000) : start_idx + 200]
        nick = _extract_nick(window)
        time_s = _extract_post_time(window + body_html[:1500])
        text = _html_fragment_to_text(body_html)
        if nick and text:
            posts.append({"nick": nick, "time": time_s, "text": text, "is_author": "nick-author" in window})
    return posts


def _topic_id_from_url(url: str) -> str | None:
    match = re.search(r"[?&]t=(\d+)", url)
    return match.group(1) if match else None


def _topic_last_page_url(topic_url: str, page_html: str) -> str | None:
    topic_id = _topic_id_from_url(topic_url)
    if not topic_id:
        return None
    decoded = html.unescape(page_html)
    starts = [int(n) for n in re.findall(rf"viewtopic\.php\?[^\"']*?t={topic_id}[^\"']*?[?&]start=(\d+)", decoded, flags=re.I)]
    starts += [int(n) for n in re.findall(rf"viewtopic\.php\?[^\"']*?start=(\d+)", decoded, flags=re.I)]
    max_start = max(starts) if starts else 0
    # RuTracker/phpBB: большой start открывает последнюю страницу темы
    last_url = f"https://rutracker.org/forum/viewtopic.php?t={topic_id}&start={max(max_start, 9999)}"
    current_start = re.search(r"[?&]start=(\d+)", topic_url)
    if current_start and int(current_start.group(1)) >= max_start and max_start > 0:
        return None
    return last_url


def latest_author_post(first_page_html: str, last_page_html: str | None = None) -> dict | None:
    pinned = extract_pinned_author_note(first_page_html)
    if pinned:
        return pinned
    first_posts = extract_topic_posts(first_page_html)
    last_html = last_page_html or first_page_html
    last_posts = extract_topic_posts(last_html)
    if not first_posts and not last_posts:
        return None
    author_posts = [p for p in first_posts + last_posts if p.get("is_author")]
    if author_posts:
        return author_posts[-1]
    author = (first_posts[0]["nick"] if first_posts else last_posts[0]["nick"]).strip()
    combined = first_posts + last_posts if last_html is not first_page_html else first_posts
    by_author = [p for p in combined if p["nick"].strip().lower() == author.lower()]
    if by_author:
        return by_author[-1]
    if last_posts:
        return last_posts[-1]
    return first_posts[-1]


def format_author_quote(topic_url: str, post: dict | None, limit: int = 1200) -> str:
    if not post:
        return ""
    text = post.get("text") or ""
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    lines = [f"Раздача: {topic_url}", f"Автор: {post.get('nick') or '—'}"]
    if post.get("time"):
        lines.append(post["time"])
    lines.append("")
    lines.append(text)
    return "\n".join(lines)


def collect_author_update_quote(topic_url: str, page_html: str, state: dict) -> str:
    last_html = page_html
    last_url = None
    try:
        last_url = _topic_last_page_url(topic_url, page_html)
        if last_url:
            fetched = get_rutracker_content(last_url, state)
            if fetched and not _is_cloudflare_page(fetched) and not _is_login_page(fetched):
                last_html = fetched
    except Exception as err:
        logging.warning("Could not load last topic page for quote: %s", err)
    try:
        post = latest_author_post(page_html, last_html)
        quote = format_author_quote(topic_url, post)
        if not quote:
            logging.warning(
                "Author quote empty for %s (html=%s post_body=%s onclickPoster=%s pinned=%s first_posts=%s last_posts=%s last_url=%s)",
                topic_url,
                len(page_html or ""),
                (page_html or "").lower().count("post_body"),
                (page_html or "").count("onclickPoster"),
                1 if extract_pinned_author_note(page_html) else 0,
                len(extract_topic_posts(page_html)),
                len(extract_topic_posts(last_html)),
                last_url,
            )
        else:
            logging.info("Author quote parsed for %s: %s", topic_url, (post or {}).get("nick"))
        return quote
    except Exception as err:
        logging.warning("Could not parse author quote: %s", err)
        return ""


def find_torrent_by_keyword(qb, name_part: str):
    key = (name_part or "").lower().strip()
    if not key:
        return None
    for torrent in qb.torrents_info():
        if key in torrent.name.lower():
            return torrent
    return None


def find_existing_torrent_by_name(qb, name_part: str):
    torrent = find_torrent_by_keyword(qb, name_part)
    return torrent.hash if torrent else None


def wait_for_qb_torrent(qb, name_part: str, timeout_sec: int = 20):
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        torrent = find_torrent_by_keyword(qb, name_part)
        if torrent is not None:
            return torrent
        time.sleep(1)
    return None


def _qb_torrent_by_hash(qb, info_hash: str):
    torrents = qb.torrents_info(torrent_hashes=info_hash)
    return next((torrent for torrent in torrents if torrent.hash.lower() == info_hash.lower()), None)


def _wait_for_qb_hash(qb, info_hash: str, timeout_sec: int = 20):
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        torrent = _qb_torrent_by_hash(qb, info_hash)
        if torrent is not None:
            return torrent
        time.sleep(1)
    return None


def _qb_has_metadata(qb, info_hash: str) -> bool:
    try:
        return bool(qb.torrents_files(torrent_hash=info_hash))
    except NotFound404Error:
        return False


def _qb_old_torrent(qb, job, new_hash: str):
    if job["qb_hash"]:
        if job["qb_hash"].lower() == new_hash:
            return None
        return _qb_torrent_by_hash(qb, job["qb_hash"])

    keyword = (job["torrent_name_keyword"] or "").strip().lower()
    matches = [
        torrent for torrent in qb.torrents_info()
        if keyword and keyword in torrent.name.lower() and torrent.hash.lower() != new_hash
    ]
    if len(matches) > 1:
        raise RuntimeError("В qBittorrent найдено несколько подходящих старых торрентов. Уточните ключ поиска задачи.")
    return matches[0] if matches else None


def _qb_wait_for_metadata(qb, info_hash: str, timeout_sec: int = 30) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if _qb_has_metadata(qb, info_hash):
            return True
        time.sleep(1)
    return False


def _qb_replace_magnet(qb, job, magnet: str, info_hash: str):
    old = _qb_old_torrent(qb, job, info_hash)
    new = _qb_torrent_by_hash(qb, info_hash)
    metadata_stop = old is not None and Version(qb.app_web_api_version()) >= Version("2.8.15")

    if new is None:
        qb.torrents_add(
            urls=magnet,
            save_path=job["save_path"],
            category=job["category"] or "",
            is_paused=old is not None and not metadata_stop,
            is_skip_checking=False,
            use_auto_torrent_management=False,
            content_layout="Original",
            stop_condition="MetadataReceived" if metadata_stop else None,
        )
        new = _wait_for_qb_hash(qb, info_hash)
        if new is None:
            raise RuntimeError("qBittorrent не подтвердил добавление нового magnet. Старый торрент сохранён.")

    new_path = getattr(new, "save_path", "")
    if new_path and new_path.rstrip("/\\") != job["save_path"].rstrip("/\\"):
        raise RuntimeError("Новый торрент уже есть в qBittorrent с другой папкой загрузки. Уточните путь задачи.")
    if _qb_state_name(new) in {"error", "missingfiles"}:
        raise RuntimeError("qBittorrent сообщил об ошибке нового торрента. Проверьте его состояние в клиенте.")

    if old is not None:
        metadata_ready = _qb_has_metadata(qb, info_hash)
        if not metadata_ready and metadata_stop and not _qb_state_name(new).startswith(("paused", "stopped")):
            return None, False

        old_was_running = not _qb_state_name(old).startswith(("paused", "stopped"))
        if not metadata_ready:
            # Older clients cannot stop automatically after receiving magnet metadata.
            # Pause the old torrent before starting the new one against the same files.
            if old_was_running:
                qb.torrents_pause(torrent_hashes=old.hash)
            try:
                qb.torrents_resume(torrent_hashes=info_hash)
                metadata_ready = _qb_wait_for_metadata(qb, info_hash)
            finally:
                if not metadata_ready:
                    try:
                        qb.torrents_pause(torrent_hashes=info_hash)
                    finally:
                        if old_was_running:
                            qb.torrents_resume(torrent_hashes=old.hash)
            if not metadata_ready:
                return None, False

        qb.torrents_pause(torrent_hashes=info_hash)
        try:
            qb.torrents_delete(delete_files=False, torrent_hashes=old.hash)
        except Exception:
            if old_was_running:
                qb.torrents_resume(torrent_hashes=old.hash)
            raise

    qb.torrents_resume(torrent_hashes=info_hash)
    return new, old is not None


def format_size(num_bytes) -> str:
    try:
        size = float(num_bytes or 0)
    except (TypeError, ValueError):
        return "—"
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ")
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ТБ"


def _qb_state_name(torrent) -> str:
    state = str(getattr(torrent, "state", "") or "")
    if "." in state:
        state = state.rsplit(".", 1)[-1]
    return state.lower()


def _qb_is_download_complete(torrent) -> bool:
    try:
        progress = float(getattr(torrent, "progress", 0) or 0)
    except (TypeError, ValueError):
        progress = 0
    if progress >= 0.999:
        return True
    return _qb_state_name(torrent) in {
        "uploading",
        "stalledup",
        "pausedup",
        "queuedup",
        "checkingup",
        "forcedup",
        "stoppedup",
    }


def check_qb_completions():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        settings = get_settings(db)
        if not settings or not settings["qb_host"] or not settings["qb_user"] or not settings["qb_pass"]:
            return
        jobs = db.execute(
            """
            SELECT id, name, torrent_name_keyword, qb_hash, qb_completed_hash
            FROM torrent_jobs
            WHERE qb_hash IS NOT NULL AND qb_hash != ''
            """
        ).fetchall()
        if not jobs:
            return
        try:
            qb = get_qb_client(settings)
        except Exception as err:
            logging.warning("qBittorrent completion check skipped: %s", err)
            return

        for job in jobs:
            qb_hash = job["qb_hash"]
            if job["qb_completed_hash"] == qb_hash:
                continue
            torrents = qb.torrents_info(torrent_hashes=qb_hash)
            torrent = torrents[0] if torrents else None
            if torrent is None:
                torrent = find_torrent_by_keyword(qb, job["torrent_name_keyword"])
                if torrent is None:
                    continue
                qb_hash = torrent.hash
                db.execute("UPDATE torrent_jobs SET qb_hash = ? WHERE id = ?", (qb_hash, job["id"]))
                db.commit()
            if not _qb_is_download_complete(torrent):
                continue
            db.execute(
                "UPDATE torrent_jobs SET qb_completed_hash = ?, updated_at = ? WHERE id = ?",
                (qb_hash, now_iso(), job["id"]),
            )
            db.commit()
            size_text = format_size(getattr(torrent, "size", 0))
            torrent_name = getattr(torrent, "name", "") or job["name"]
            log_event(
                db,
                "INFO",
                f"[{job['name']}] Скачивание завершено (100%). Файл готов: {torrent_name} ({size_text})",
                job["id"],
                event_type="completed",
            )
            logging.info("qBittorrent download complete for job %s: %s", job["id"], torrent_name)
    finally:
        db.close()


def run_job(db, job_id: int):
    job = db.execute("SELECT * FROM torrent_jobs WHERE id = ?", (job_id,)).fetchone()
    settings = get_settings(db)
    if job is None:
        raise RuntimeError("Задача не найдена")
    if not settings["qb_host"] or not settings["qb_user"] or not settings["qb_pass"]:
        raise RuntimeError("Заполните настройки qBittorrent")

    if RUTRACKER_SOURCE == "atom":
        return _run_atom_job(db, job, settings)

    if not settings["rutracker_user"] or not settings["rutracker_pass"]:
        raise RuntimeError("Заполните логин/пароль RuTracker в настройках")
    torrent_file = DATA_DIR / "torrents" / f"job_{job_id}.torrent"

    return _run_job_body(db, job, settings, job_id, torrent_file)


def _record_atom_status(db, job, status: str, message: str, event_type: str = "info"):
    db.execute(
        "UPDATE torrent_jobs SET last_checked_at = ?, last_status = ?, last_error = NULL, updated_at = ? WHERE id = ?",
        (now_iso(), status, now_iso(), job["id"]),
    )
    db.commit()
    log_event(db, "INFO", f"[{job['name']}] {message}", job["id"], event_type=event_type)
    return status


def _run_atom_job(db, job, settings):
    topic_id = topic_id_from_url(job["rutracker_url"])
    magnet = job["atom_magnet"]
    title = job["atom_title"] or ""
    cached_date = datetime.fromisoformat(job["atom_updated_at"]) if job["atom_updated_at"] else None
    entry = None
    try:
        snapshot = get_atom_feed(job["feed_forum_id"])
        entry = snapshot.entries.get(topic_id)
    except RuntimeError as err:
        # A previously discovered update can still be applied while the feed is unavailable.
        if not magnet or magnet_info_hash(magnet) == (job["qb_hash"] or "").lower():
            raise
        logging.warning("Atom feed unavailable, continuing pending update for job %s: %s", job["id"], err)

    if entry is not None and (cached_date is None or entry.updated_at >= cached_date):
        magnet = entry.magnet
        title = entry.title
        db.execute(
            "UPDATE torrent_jobs SET atom_magnet = ?, atom_updated_at = ?, atom_title = ? WHERE id = ?",
            (magnet, entry.updated_at.isoformat(), title, job["id"]),
        )
        db.commit()

    if not magnet:
        message = (
            "Тема появилась в Atom-ленте без magnet-ссылки. Ожидается обновление ленты."
            if entry else "Темы пока нет в текущей Atom-ленте. Ожидается следующая публикация."
        )
        return _record_atom_status(db, job, "feed_waiting", message)

    info_hash = magnet_info_hash(magnet)
    if info_hash == (job["qb_hash"] or "").lower():
        if entry is None:
            return _record_atom_status(db, job, "feed_waiting", "Последняя найденная версия уже в qBittorrent. Ожидается обновление в Atom-ленте.")
        return _record_atom_status(db, job, "unchanged", "Торрент не изменился (Atom)", "unchanged")

    qb = get_qb_client(settings)
    added, replaced = _qb_replace_magnet(qb, job, magnet, info_hash)
    if added is None:
        return _record_atom_status(db, job, "feed_pending", "Новый magnet добавлен. Ожидаются метаданные от qBittorrent.")

    db.execute(
        """
        UPDATE torrent_jobs SET last_hash = NULL, last_checked_at = ?, last_status = 'updated',
            last_error = NULL, updated_at = ?, qb_hash = ?, qb_completed_hash = NULL WHERE id = ?
        """,
        (now_iso(), now_iso(), info_hash, job["id"]),
    )
    db.commit()
    suffix = f"\nВерсия в Atom: {title}" if title else ""
    if replaced:
        log_event(db, "INFO", f"[{job['name']}] Старый торрент заменён на новую версию из Atom{suffix}", job["id"], event_type="updated")
    log_event(db, "INFO", f"[{job['name']}] Торрент добавлен в qBittorrent из Atom{suffix}", job["id"], event_type="added")
    return "updated"


def _run_job_body(db, job, settings, job_id: int, torrent_file: Path):
    state = ensure_rutracker_session(settings)
    page_html = get_rutracker_content(job["rutracker_url"], state)
    state = _load_rutracker_state()

    if _is_login_page(page_html):
        logging.info("RuTracker session expired, re-login required")
        rutracker_login(settings["rutracker_user"], settings["rutracker_pass"])
        state = _load_rutracker_state()
        page_html = get_rutracker_content(job["rutracker_url"], state)
        state = _load_rutracker_state()

    if _is_cloudflare_page(page_html):
        raise RuntimeError("Cloudflare не пройден для страницы раздачи")

    dl_link = extract_download_link(page_html or "")
    if not dl_link:
        debug_file = DATA_DIR / "debug" / f"job_{job_id}_last.html"
        debug_file.parent.mkdir(parents=True, exist_ok=True)
        debug_file.write_text(page_html or "", encoding="utf-8")
        raise RuntimeError("Не найдена ссылка на .torrent (HTML страницы изменился или Cloudflare не пройден)")

    data = download_rutracker_file(dl_link, state)
    if not data:
        raise RuntimeError("Скачан пустой торрент-файл")
    torrent_file.write_bytes(data)
    new_hash = hashlib.sha256(data).hexdigest()

    if job["last_hash"] == new_hash:
        db.execute(
            "UPDATE torrent_jobs SET last_checked_at = ?, last_status = ?, last_error = NULL, updated_at = ? WHERE id = ?",
            (now_iso(), "unchanged", now_iso(), job_id),
        )
        db.commit()
        log_event(db, "INFO", f"[{job['name']}] Торрент не изменился", job_id, event_type="unchanged")
        return "unchanged"

    author_quote = collect_author_update_quote(job["rutracker_url"], page_html, _load_rutracker_state())
    quote_suffix = f"\n\n{author_quote}" if author_quote else ""

    qb = get_qb_client(settings)
    old_hash = find_existing_torrent_by_name(qb, job["torrent_name_keyword"])
    if old_hash:
        qb.torrents_delete(delete_files=False, torrent_hashes=old_hash)
        time.sleep(1)
        log_event(
            db,
            "INFO",
            f"[{job['name']}] Старый торрент заменён на новую версию{quote_suffix}",
            job_id,
            event_type="updated",
        )

    with torrent_file.open("rb") as f:
        qb.torrents_add(
            torrent_files=f,
            save_path=job["save_path"],
            category=job["category"] or "",
            is_paused=False,
            skip_checking=False,
            content_layout="Original",
        )

    added = wait_for_qb_torrent(qb, job["torrent_name_keyword"])
    qb_hash = added.hash if added else None
    db.execute(
        """
        UPDATE torrent_jobs
        SET last_hash = ?, last_checked_at = ?, last_status = ?, last_error = NULL, updated_at = ?,
            qb_hash = ?, qb_completed_hash = NULL
        WHERE id = ?
        """,
        (new_hash, now_iso(), "updated", now_iso(), qb_hash, job_id),
    )
    db.commit()
    log_event(
        db,
        "INFO",
        f"[{job['name']}] Торрент добавлен в qBittorrent{quote_suffix}",
        job_id,
        event_type="added",
    )
    return "updated"


def _run_job_thread(job_id, job_name):
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        with _job_lock:
            run_job(db, job_id)
    except Exception as err:
        db.execute(
            "UPDATE torrent_jobs SET last_checked_at = ?, last_status = ?, last_error = ?, updated_at = ? WHERE id = ?",
            (now_iso(), "error", str(err), now_iso(), job_id),
        )
        db.commit()
        log_event(db, "ERROR", f"[{job_name}] {err}", job_id, event_type="error")
    finally:
        db.close()


def scheduler_tick():
    if _job_lock.locked():
        return
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    try:
        settings = db.execute("SELECT * FROM app_settings WHERE id = 1").fetchone()
        jobs = db.execute("SELECT * FROM torrent_jobs WHERE enabled = 1").fetchall()
        now_ts = datetime.now(timezone.utc).timestamp()
        for job in jobs:
            interval = job["check_interval_min"] or settings["global_check_interval_min"] or 30
            last_checked = job["last_checked_at"]
            should_run = True
            if last_checked:
                try:
                    last_ts = datetime.fromisoformat(last_checked).timestamp()
                    should_run = now_ts - last_ts >= interval * 60
                except ValueError:
                    should_run = True
            if not should_run:
                continue
            t = threading.Thread(target=_run_job_thread, args=(job["id"], job["name"]), daemon=True)
            t.start()
            break
    finally:
        db.close()


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if username == ADMIN_USER and password == ADMIN_PASSWORD:
            session["logged_in"] = True
            return redirect(url_for("jobs"))
        flash("Неверный логин или пароль", "error")
    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    return redirect(url_for("jobs"))


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    current_settings = get_settings(db)
    if request.method == "POST":
        db.execute(
            """
            UPDATE app_settings
            SET rutracker_user = ?, rutracker_pass = ?, qb_host = ?, qb_user = ?, qb_pass = ?,
                global_check_interval_min = ?, telegram_bot_token = ?, telegram_enabled = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                request.form.get("rutracker_user", current_settings["rutracker_user"]).strip(),
                request.form.get("rutracker_pass", current_settings["rutracker_pass"]).strip(),
                request.form.get("qb_host", "").strip(),
                request.form.get("qb_user", "").strip(),
                request.form.get("qb_pass", "").strip(),
                int(request.form.get("global_check_interval_min", "30")),
                request.form.get("telegram_bot_token", "").strip(),
                1 if request.form.get("telegram_enabled") == "on" else 0,
                now_iso(),
            ),
        )
        db.commit()
        flash("Настройки сохранены", "success")
        return redirect(url_for("settings"))
    subscribers = db.execute("SELECT COUNT(*) AS cnt FROM telegram_subscribers").fetchone()["cnt"]
    return render_template("settings.html", settings=current_settings, telegram_subscribers=subscribers,
                           rutracker_source=RUTRACKER_SOURCE, atom_feed_url=FEED_URL.format(forum_id=0))


@app.route("/settings/test-rutracker", methods=["POST"])
@login_required
def test_rutracker():
    db = get_db()
    s = get_settings(db)
    if not _job_lock.acquire(blocking=False):
        flash("Уже выполняется другая проверка. Дождитесь завершения.", "error")
        return redirect(url_for("settings"))
    try:
        if RUTRACKER_SOURCE == "atom":
            feed = get_atom_feed(force=True)
            magnet_count = sum(entry.magnet is not None for entry in feed.entries.values())
            flash(f"RuTracker Atom: лента доступна, записей {feed.total_entries}, magnet-ссылок {magnet_count}", "success")
        else:
            rutracker_login(s["rutracker_user"], s["rutracker_pass"])
            flash("RuTracker: вход успешен", "success")
    except Exception as err:
        flash(f"RuTracker: ошибка проверки ({err})", "error")
    finally:
        _job_lock.release()
    return redirect(url_for("settings"))


@app.route("/settings/test-telegram", methods=["POST"])
@login_required
def test_telegram():
    try:
        telegram_notifier.send_test_message()
        flash("Telegram: тестовое сообщение отправлено", "success")
    except Exception as err:
        flash(f"Telegram: ошибка ({err})", "error")
    return redirect(url_for("settings"))


@app.route("/settings/test-qb", methods=["POST"])
@login_required
def test_qb():
    db = get_db()
    s = get_settings(db)
    try:
        qb = get_qb_client(s)
        qb.app_version()
        flash("qBittorrent: подключение успешно", "success")
    except Exception as err:
        flash(f"qBittorrent: ошибка подключения ({err})", "error")
    return redirect(url_for("settings"))


@app.route("/jobs")
@login_required
def jobs():
    db = get_db()
    jobs_data = db.execute("SELECT * FROM torrent_jobs ORDER BY id DESC").fetchall()
    global_interval = get_settings(db)["global_check_interval_min"] or 30
    return render_template("jobs.html", jobs=jobs_data, global_check_interval_min=global_interval,
                           rutracker_source=RUTRACKER_SOURCE)


def _form_feed_forum_id(default=None):
    value = request.form.get("feed_forum_id")
    if value is None:
        return default
    forum_id = int(value.strip() or 0)
    if forum_id < 0:
        raise ValueError("ID раздела Atom должен быть неотрицательным числом")
    return forum_id


@app.route("/jobs", methods=["POST"])
@login_required
def create_job():
    db = get_db()
    try:
        topic_url = request.form.get("rutracker_url", "").strip()
        if RUTRACKER_SOURCE == "atom":
            topic_id_from_url(topic_url)
        db.execute(
            """
            INSERT INTO torrent_jobs (
                name, rutracker_url, save_path, category, torrent_name_keyword, enabled, check_interval_min,
                feed_forum_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request.form.get("name", "").strip(),
                topic_url,
                request.form.get("save_path", "").strip(),
                request.form.get("category", "").strip(),
                request.form.get("torrent_name_keyword", "").strip(),
                1 if request.form.get("enabled") == "on" else 0,
                int(request.form["check_interval_min"]) if request.form.get("check_interval_min") else None,
                _form_feed_forum_id(0),
                now_iso(),
                now_iso(),
            ),
        )
        db.commit()
        flash("Задача добавлена", "success")
    except sqlite3.IntegrityError:
        flash("Такая ссылка уже есть в списке", "error")
    except Exception as err:
        flash(f"Ошибка добавления: {err}", "error")
    return redirect(url_for("jobs"))


@app.route("/jobs/<int:job_id>/update", methods=["POST"])
@login_required
def update_job(job_id):
    db = get_db()
    try:
        topic_url = request.form.get("rutracker_url", "").strip()
        if RUTRACKER_SOURCE == "atom":
            topic_id_from_url(topic_url)
        db.execute(
            """
            UPDATE torrent_jobs
            SET name = ?, rutracker_url = ?, save_path = ?, category = ?, torrent_name_keyword = ?, enabled = ?,
                check_interval_min = ?, feed_forum_id = COALESCE(?, feed_forum_id), updated_at = ?,
                atom_magnet = CASE WHEN rutracker_url = ? THEN atom_magnet ELSE NULL END,
                atom_updated_at = CASE WHEN rutracker_url = ? THEN atom_updated_at ELSE NULL END,
                atom_title = CASE WHEN rutracker_url = ? THEN atom_title ELSE NULL END
            WHERE id = ?
            """,
            (
                request.form.get("name", "").strip(),
                topic_url,
                request.form.get("save_path", "").strip(),
                request.form.get("category", "").strip(),
                request.form.get("torrent_name_keyword", "").strip(),
                1 if request.form.get("enabled") == "on" else 0,
                int(request.form["check_interval_min"]) if request.form.get("check_interval_min") else None,
                _form_feed_forum_id(),
                now_iso(), topic_url, topic_url, topic_url, job_id,
            ),
        )
        db.commit()
        flash("Задача обновлена", "success")
    except sqlite3.IntegrityError:
        flash("Такая ссылка уже есть в списке", "error")
    except ValueError as err:
        flash(f"Ошибка обновления: {err}", "error")
    return redirect(url_for("jobs"))


@app.route("/jobs/<int:job_id>/delete", methods=["POST"])
@login_required
def delete_job(job_id):
    db = get_db()
    db.execute("DELETE FROM torrent_jobs WHERE id = ?", (job_id,))
    db.commit()
    flash("Задача удалена", "success")
    return redirect(url_for("jobs"))


@app.route("/jobs/<int:job_id>/run", methods=["POST"])
@login_required
def run_job_now(job_id):
    db = get_db()
    job = db.execute("SELECT name FROM torrent_jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        flash("Задача не найдена", "error")
        return redirect(url_for("jobs"))
    if _job_lock.locked():
        flash("Уже выполняется другая проверка. Дождитесь завершения и смотрите логи.", "error")
        return redirect(url_for("jobs"))
    threading.Thread(target=_run_job_thread, args=(job_id, job["name"]), daemon=True).start()
    flash(f"Проверка «{job['name']}» запущена в фоне. Результат появится в логах.", "success")
    return redirect(url_for("jobs"))


@app.route("/logs")
@login_required
def logs():
    db = get_db()
    logs_data = db.execute(
        """
        SELECT l.*, j.name AS job_name
        FROM job_logs l
        LEFT JOIN torrent_jobs j ON j.id = l.job_id
        ORDER BY l.id DESC
        LIMIT 300
        """
    ).fetchall()
    return render_template("logs.html", logs=logs_data)


def start_scheduler():
    if not scheduler.running:
        scheduler.add_job(scheduler_tick, "interval", minutes=1, id="jobs_tick", replace_existing=True)
        scheduler.add_job(check_qb_completions, "interval", seconds=30, id="qb_complete_tick", replace_existing=True)
        scheduler.start()
        logging.info("Планировщик запущен: проверка RuTracker каждую минуту, готовность qBittorrent каждые 30 сек")


if __name__ == "__main__":
    setup_logging()
    init_db()
    start_scheduler()
    telegram_notifier.start()
    app.run(host="0.0.0.0", port=5000, request_handler=LocalTimeRequestHandler)
