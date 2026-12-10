#!/usr/bin/env -S uv run --quiet --script
# /// script
# dependencies = [
#   "Flask",
#   "requests"
# ]
# ///
"""
Local web interface for fetching and browsing an Xtream M3U playlist.

Usage:
./macstream.py
./macstream.py -v
./macstream.py -vv
./macstream.py --refresh
./macstream.py --reset
"""
import hashlib
import json
import logging
import math
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import webbrowser
from argparse import ArgumentParser, RawDescriptionHelpFormatter
from collections import Counter, deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from flask import Flask, Response, jsonify, request, send_file, send_from_directory, stream_with_context
from werkzeug.serving import make_server

from downloads import DownloadManager, DOWNLOAD_ID_RE
from ondemand import build_index, library_item, matching_episodes, matching_series
from playback import LiveBuffer, LiveBufferExpired, Once, PlaybackCancelled, PlaybackSessionManager, RangeCache, UpstreamRequestQueue

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "macstream.log"
CONFIG_DIR = Path.home() / ".macstream"
CONFIG_FILE = CONFIG_DIR / "config.json"
CACHE_DIR = BASE_DIR / "cache"
CACHE_FILE = CACHE_DIR / "playlist.m3u"
RECORDINGS_DIR = CONFIG_DIR / "recordings"
DOWNLOADS_DIR = CONFIG_DIR / "downloads"
CONFIG_KEYS = ("url", "username", "password")
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
PAGE_SIZE_DEFAULT = 100
PAGE_SIZE_MAX = 200
MAX_RECENTLY_PLAYED = 500
RECORDING_QUEUE_CHUNKS = 128
UPSTREAM_QUEUE_TIMEOUT = 60
MAX_UPSTREAM_CONNECTIONS = 4
VOD_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024
DOWNLOAD_LIMIT_GB_DEFAULT = 20
LIVE_BUFFER_DEFAULT_MB = 256
LIVE_BUFFER_MIN_MB = 64
LIVE_BUFFER_MAX_MB = 1024
SECTION_CATEGORY_RE = re.compile(r"▼{3}\s.+\s▼{3}")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$", re.IGNORECASE)
TITLE_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


class RecordingFeed:
    def __init__(self):
        self.condition = threading.Condition()
        self.chunks = deque()
        self.closed = False
        self.error = ""

    def write(self, chunk):
        with self.condition:
            if self.closed:
                return False
            if len(self.chunks) >= RECORDING_QUEUE_CHUNKS:
                self.closed = True
                self.error = "Recording stopped because its encoder could not keep up with playback."
                self.chunks.clear()
                self.chunks.append(None)
                self.condition.notify_all()
                return False
            self.chunks.append(chunk)
            self.condition.notify()
            return True

    def finish(self, error=""):
        with self.condition:
            if self.closed:
                return
            self.closed = True
            self.error = error
            self.chunks.append(None)
            self.condition.notify_all()

    def read(self):
        with self.condition:
            while not self.chunks:
                self.condition.wait()
            return self.chunks.popleft()

    @property
    def failure(self):
        with self.condition:
            return self.error


class StreamTap:
    def __init__(self, item_id, live_buffer=None):
        self.item_id = item_id
        self.live_buffer = live_buffer
        self.lock = threading.RLock()
        self.active = True
        self.ready = False
        self.recording_feed = None
        self.upstream_lease = None

    def mark_ready(self):
        with self.lock:
            self.ready = True
        with stream_taps_changed:
            stream_taps_changed.notify_all()

    def attach(self, feed):
        with self.lock:
            if not self.active or not self.ready or self.recording_feed is not None:
                return False
            self.recording_feed = feed
            return True

    def detach(self, feed, error=""):
        with self.lock:
            if self.recording_feed is not feed:
                return
            self.recording_feed = None
        feed.finish(error)

    def publish(self, chunk):
        with self.lock:
            feed = self.recording_feed
        if feed and not feed.write(chunk):
            with self.lock:
                if self.recording_feed is feed:
                    self.recording_feed = None
            if feed.failure:
                logging.error("recording detached from stream %d: %s", self.item_id, feed.failure)

    def publish_output(self, chunk):
        if self.live_buffer:
            self.live_buffer.append(chunk)

    def finish(self):
        with self.lock:
            self.active = False
            feed = self.recording_feed
            self.recording_feed = None
        if feed:
            feed.finish()
        if self.live_buffer:
            self.live_buffer.close()

    def dispose(self):
        self.finish()
        if self.live_buffer:
            self.live_buffer.dispose()

    def is_active(self):
        with self.lock:
            return self.active

    def is_ready(self):
        with self.lock:
            return self.active and self.ready


class TransferMeter:
    def __init__(self, stage, item_id):
        self.stage = stage
        self.item_id = item_id
        self.sample_started = time.monotonic()
        self.last_chunk = self.sample_started
        self.sample_bytes = 0
        self.max_gap = 0

    def add(self, size):
        now = time.monotonic()
        self.sample_bytes += size
        self.max_gap = max(self.max_gap, now - self.last_chunk)
        self.last_chunk = now
        elapsed = now - self.sample_started
        if elapsed >= 10:
            self.log(elapsed)

    def log(self, elapsed):
        if self.sample_bytes:
            rate = self.sample_bytes / max(elapsed, 0.001) / 1024
            logging.debug("stream transfer stage=%s id=%d rate_kib_s=%.1f max_gap_s=%.2f bytes=%d", self.stage, self.item_id, rate, self.max_gap, self.sample_bytes)
        self.sample_started = time.monotonic()
        self.sample_bytes = 0
        self.max_gap = 0

    def finish(self):
        elapsed = time.monotonic() - self.sample_started
        self.log(elapsed)


def setup_logging(verbosity):
    logging_level = logging.WARNING
    if verbosity == 1:
        logging_level = logging.INFO
    elif verbosity >= 2:
        logging_level = logging.DEBUG
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        handlers=[logging.StreamHandler(), RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")],
        format="%(asctime)s - %(filename)s:%(lineno)d - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=logging_level,
        force=True,
    )
    logging.captureWarnings(capture=True)
    for noisy in ("urllib3", "requests", "charset_normalizer", "chardet", "werkzeug"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def parse_args():
    parser = ArgumentParser(description=__doc__, formatter_class=RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="count", default=0, dest="verbose")
    parser.add_argument("--port", type=int, default=38471, help="Local web server port")
    parser.add_argument("--refresh", action="store_true", help="Fetch a fresh playlist on startup")
    parser.add_argument("--reset", action="store_true", help="Forget saved credentials")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser at startup")
    return parser.parse_args()


def load_config():
    logging.debug("loading credentials from %s", CONFIG_FILE)
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logging.info("no saved credentials found")
        return {"max_connections": 1, "live_buffer_mb": LIVE_BUFFER_DEFAULT_MB, "download_limit_gb": DOWNLOAD_LIMIT_GB_DEFAULT}
    except (OSError, ValueError) as exc:
        logging.warning("could not read credentials file: %s", exc)
        return {"max_connections": 1, "live_buffer_mb": LIVE_BUFFER_DEFAULT_MB, "download_limit_gb": DOWNLOAD_LIMIT_GB_DEFAULT}
    if not isinstance(data, dict):
        logging.warning("ignoring malformed credentials file")
        return {"max_connections": 1, "live_buffer_mb": LIVE_BUFFER_DEFAULT_MB, "download_limit_gb": DOWNLOAD_LIMIT_GB_DEFAULT}
    config = {key: str(data.get(key) or "") for key in CONFIG_KEYS}
    try:
        max_connections = int(data.get("max_connections", 1))
    except (TypeError, ValueError):
        max_connections = 1
    config["max_connections"] = min(MAX_UPSTREAM_CONNECTIONS, max(1, max_connections))
    try:
        live_buffer_mb = int(data.get("live_buffer_mb", LIVE_BUFFER_DEFAULT_MB))
    except (TypeError, ValueError):
        live_buffer_mb = LIVE_BUFFER_DEFAULT_MB
    config["live_buffer_mb"] = min(LIVE_BUFFER_MAX_MB, max(LIVE_BUFFER_MIN_MB, live_buffer_mb))
    try:
        download_limit_gb = int(data.get("download_limit_gb", DOWNLOAD_LIMIT_GB_DEFAULT))
    except (TypeError, ValueError):
        download_limit_gb = DOWNLOAD_LIMIT_GB_DEFAULT
    config["download_limit_gb"] = min(100, max(1, download_limit_gb))
    favorites = data.get("favorites", [])
    config["favorites"] = list(dict.fromkeys(value for value in favorites if isinstance(value, str))) if isinstance(favorites, list) else []
    recently_played = data.get("recently_played", [])
    config["recently_played"] = list(dict.fromkeys(value for value in recently_played if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)))[:MAX_RECENTLY_PLAYED] if isinstance(recently_played, list) else []
    return config


def save_config(config):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="config-", dir=CONFIG_DIR)
    try:
        with open(fd, "w", encoding="utf-8", closefd=True) as file:
            file.write(json.dumps(config, indent=2) + "\n")
        Path(temp_name).chmod(0o600)
        Path(temp_name).replace(CONFIG_FILE)
        CONFIG_FILE.chmod(0o600)
    finally:
        Path(temp_name).unlink(missing_ok=True)
    logging.info("saved app config to %s", CONFIG_FILE)


def build_playlist_url(config):
    url = config["url"].strip().rstrip("/")
    if not url.split("?", 1)[0].lower().endswith("/get.php"):
        url = f"{url}/get.php"
    params = {
        "username": config["username"],
        "password": config["password"],
        "type": "m3u_plus",
    }
    logging.debug("requesting playlist from %s (credentials redacted)", url)
    return url, params


def fetch_playlist(config):
    url, params = build_playlist_url(config)
    try:
        response = requests.get(url, params=params, timeout=60)
        response.raise_for_status()
    except requests.RequestException as exc:
        logging.error("playlist request failed (%s)", type(exc).__name__)
        raise RuntimeError("Could not fetch playlist. Check the server URL and network connection.") from exc
    text = response.text
    if text.lstrip().startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            user_info = payload.get("user_info")
            if isinstance(user_info, dict) and str(user_info.get("auth", "")) == "0":
                raise RuntimeError("Xtream rejected these credentials.")
    if not text.strip():
        raise RuntimeError("The server returned an empty playlist.")
    logging.info("playlist response: %d bytes, HTTP %d", len(text), response.status_code)
    return text


def read_cache():
    try:
        return CACHE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        logging.warning("could not read playlist cache: %s", exc)
        return None


def write_cache(text):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="playlist-", dir=CACHE_DIR)
    try:
        with open(fd, "w", encoding="utf-8", closefd=True) as file:
            file.write(text)
        Path(temp_name).replace(CACHE_FILE)
    finally:
        Path(temp_name).unlink(missing_ok=True)
    logging.info("cached playlist at %s (%d bytes)", CACHE_FILE, len(text))


def name_after_comma(line):
    in_quotes = False
    for index, char in enumerate(line):
        if char == '"':
            in_quotes = not in_quotes
        elif char == "," and not in_quotes:
            return line[index + 1 :].strip()
    return ""


def parse_m3u(text):
    records = []
    name = ""
    logo = ""
    category = "Uncategorized"
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            attrs = dict(ATTR_RE.findall(line))
            name = name_after_comma(line) or attrs.get("tvg-name", "")
            logo = attrs.get("tvg-logo", "")
            category = attrs.get("group-title", "") or "Uncategorized"
        elif line.startswith("#"):
            continue
        else:
            path = urlsplit(line).path
            suffix = path.rsplit("/", 1)[-1].rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
            stream_type = "mpegts" if suffix in {"", "ts", "m2ts"} else "native"
            records.append({"id": len(records), "name": name, "category": category, "logo": logo, "url": line, "streamType": stream_type})
    logging.info("parsed %d playlist entries", len(records))
    return records


class PlaylistState:
    def __init__(self):
        self.lock = threading.RLock()
        self.refresh_lock = threading.Lock()
        self.config = load_config()
        self.items = []
        self.cache_loaded = False
        self.last_error = ""
        text = read_cache()
        if text:
            self.items = parse_m3u(text)
            self.cache_loaded = True
            logging.info("loaded %d entries from cache", len(self.items))

    def replace_items(self, text):
        parsed = parse_m3u(text)
        if not parsed:
            raise RuntimeError("The response did not contain any playlist entries.")
        write_cache(text)
        with self.lock:
            self.items = parsed
            self.cache_loaded = True
            self.last_error = ""
        download_manager.update_catalog(parsed)
        return len(parsed)

    def categories(self):
        with self.lock:
            counts = Counter(item["category"] for item in self.items)
        return [{"name": name, "count": count} for name, count in sorted(counts.items(), key=lambda row: row[0].casefold())]


state = PlaylistState()
app = Flask(__name__)
recording_lock = threading.RLock()
upstream_request_queue = UpstreamRequestQueue(state.config.get("max_connections", 1))
playback_sessions = PlaybackSessionManager()
download_manager = DownloadManager(DOWNLOADS_DIR, upstream_request_queue, state.config.get("download_limit_gb", DOWNLOAD_LIMIT_GB_DEFAULT) * 1024 * 1024 * 1024)
download_manager.update_catalog(state.items)
range_cache = RangeCache(CACHE_DIR / "vod", VOD_CACHE_MAX_BYTES)
stream_taps_lock = threading.RLock()
stream_taps_changed = threading.Condition(stream_taps_lock)
active_streams = {}
library_index_lock = threading.Lock()
library_index_source = None
library_index = None
recording = {
    "status": "idle",
    "channel": "",
    "started_at": 0,
    "temp_path": None,
    "output_path": None,
    "process": None,
    "stream_tap": None,
    "feed": None,
    "item_id": None,
    "thread": None,
    "error": "",
}


def recording_status():
    with recording_lock:
        status = recording["status"]
        elapsed = max(0, int(time.time() - recording["started_at"])) if recording["started_at"] else 0
        return {
            "status": status,
            "channel": recording["channel"],
            "elapsed": elapsed,
            "filePath": str(recording["output_path"]) if status == "completed" and recording["output_path"] else "",
            "error": recording["error"],
        }


def register_stream_tap(tap):
    with stream_taps_changed:
        current = active_streams.get(tap.item_id)
        if current and current.is_active():
            return False
        active_streams[tap.item_id] = tap
        stream_taps_changed.notify_all()
        return True


def active_stream_tap(item_id, timeout=5):
    deadline = time.monotonic() + timeout
    with stream_taps_changed:
        while True:
            tap = active_streams.get(item_id)
            if tap and tap.is_ready():
                return tap
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            stream_taps_changed.wait(remaining)


def release_stream_tap(tap):
    tap.finish()
    with stream_taps_changed:
        if active_streams.get(tap.item_id) is tap:
            active_streams.pop(tap.item_id, None)
        stream_taps_changed.notify_all()
    upstream_request_queue.release(tap.upstream_lease)


def run_recording(tap, feed, process, temp_path, output_path):
    input_error = ""
    final_status = "failed"
    final_error = "The stream ended before FFmpeg could create a playable recording."
    try:
        while True:
            chunk = feed.read()
            if chunk is None:
                break
            process.stdin.write(chunk)
    except OSError as exc:
        input_error = type(exc).__name__
        tap.detach(feed, "Recording input failed while writing to FFmpeg.")
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
    return_code = process.wait()
    feed_error = feed.failure
    try:
        if feed_error:
            final_error = feed_error
            temp_path.unlink(missing_ok=True)
            logging.error("recording failed for stream %d: %s", tap.item_id, feed_error)
        elif not input_error and temp_path.exists() and temp_path.stat().st_size > 0 and return_code == 0:
            temp_path.replace(output_path)
            output_path.chmod(0o600)
            final_status = "completed"
            final_error = ""
            logging.info("recording completed: %s", output_path.name)
        else:
            temp_path.unlink(missing_ok=True)
            logging.error("recording failed (ffmpeg exit %s, input %s)", return_code, input_error or "complete")
    except OSError:
        temp_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        final_error = "Could not finalize the recording file."
        logging.exception("could not finalize recording")
    with recording_lock:
        recording["status"] = final_status
        recording["error"] = final_error
        recording["process"] = None
        recording["stream_tap"] = None
        recording["feed"] = None
        recording["item_id"] = None
        recording["thread"] = None


def shutdown_recording():
    with recording_lock:
        if recording["status"] not in {"starting", "recording", "stopping"}:
            return
        recording["status"] = "stopping"
        tap = recording["stream_tap"]
        feed = recording["feed"]
        process = recording["process"]
        worker = recording["thread"]
    if tap and feed:
        tap.detach(feed)
    if worker:
        worker.join(timeout=10)
        if worker.is_alive() and process:
            process.kill()
            worker.join(timeout=5)


def json_error(message, status):
    return jsonify({"error": message}), status


def request_is_local():
    host = request.host.split(":", 1)[0].strip("[]").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def request_has_local_origin():
    origin = request.headers.get("Origin")
    if not origin:
        return True
    return origin in {f"http://{request.host}", f"http://localhost:{request.environ.get('SERVER_PORT')}"}


@app.before_request
def log_client_request():
    logging.debug("client request: %s %s", request.method, request.path)


@app.after_request
def log_client_response(response):
    logging.debug("client response: %s %s %s", request.method, request.path, response.status_code)
    return response


@app.before_request
def restrict_local_access():
    if not request_is_local():
        return json_error("Local access only.", 403)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not request_has_local_origin():
        return json_error("Cross-origin request rejected.", 403)
    return None


@app.get("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.get("/assets/<path:filename>")
def assets(filename):
    return send_from_directory(WEB_DIR / "assets", filename)


@app.get("/api/state")
def get_state():
    with state.lock:
        favorite_keys = set(state.config.get("favorites", []))
        recently_played_keys = state.config.get("recently_played", [])
        recent_key_set = set(recently_played_keys)
        favorites = []
        recent_items = {}
        for item in state.items:
            key = hashlib.sha256(item["url"].encode("utf-8")).hexdigest()
            public_item = {
                **{field: item[field] for field in ("id", "name", "category", "logo", "streamType")},
                "favoriteKey": key,
            }
            if key in favorite_keys:
                favorites.append(public_item)
            if key in recent_key_set:
                recent_items[key] = public_item
        recently_played = [recent_items[key] for key in recently_played_keys if key in recent_items]
        return jsonify({
            "configured": all(state.config.get(key) for key in CONFIG_KEYS),
            "maxConnections": state.config.get("max_connections", 1),
            "liveBufferMb": state.config.get("live_buffer_mb", LIVE_BUFFER_DEFAULT_MB),
            "downloadLimitGb": state.config.get("download_limit_gb", DOWNLOAD_LIMIT_GB_DEFAULT),
            "hasCache": state.cache_loaded,
            "total": len(state.items),
            "categories": state.categories(),
            "favorites": favorites,
            "recentlyPlayed": recently_played,
            "error": state.last_error,
        })


@app.post("/api/random-channel")
def get_random_channel():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("excludeIds", []), list):
        return json_error("Expected a list of channel IDs to exclude.", 400)
    excluded_ids = data.get("excludeIds", [])
    if any(not isinstance(item_id, int) or isinstance(item_id, bool) for item_id in excluded_ids):
        return json_error("Excluded channel IDs must be integers.", 400)
    excluded_ids = set(excluded_ids)
    with state.lock:
        available_items = [item for item in state.items if item["id"] not in excluded_ids]
        if not available_items:
            return json_error("No untried channels remain.", 404)
        item = random.choice(available_items)
        favorite_key = hashlib.sha256(item["url"].encode("utf-8")).hexdigest()
        return jsonify({
            **{field: item[field] for field in ("id", "name", "category", "logo", "streamType")},
            "favoriteKey": favorite_key,
            "favorite": favorite_key in set(state.config.get("favorites", [])),
        })


@app.put("/api/settings")
def put_settings():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return json_error("Expected playback settings.", 400)
    max_connections = data.get("maxConnections")
    live_buffer_mb = data.get("liveBufferMb")
    download_limit_gb = data.get("downloadLimitGb", state.config.get("download_limit_gb", DOWNLOAD_LIMIT_GB_DEFAULT))
    if type(max_connections) is not int or not 1 <= max_connections <= MAX_UPSTREAM_CONNECTIONS:
        return json_error(f"Maximum upstream connections must be between 1 and {MAX_UPSTREAM_CONNECTIONS}.", 400)
    if type(live_buffer_mb) is not int or not LIVE_BUFFER_MIN_MB <= live_buffer_mb <= LIVE_BUFFER_MAX_MB:
        return json_error(f"Live buffer disk budget must be between {LIVE_BUFFER_MIN_MB} and {LIVE_BUFFER_MAX_MB} MB.", 400)
    if type(download_limit_gb) is not int or not 1 <= download_limit_gb <= 100:
        return json_error("Download storage limit must be between 1 and 100 GB.", 400)
    with state.lock:
        config = dict(state.config)
        config["max_connections"] = max_connections
        config["live_buffer_mb"] = live_buffer_mb
        config["download_limit_gb"] = download_limit_gb
        save_config(config)
        state.config = config
        upstream_request_queue.set_limit(max_connections)
        download_manager.set_limit(download_limit_gb * 1024 * 1024 * 1024)
    return jsonify({"saved": True, "maxConnections": max_connections, "liveBufferMb": live_buffer_mb, "downloadLimitGb": download_limit_gb})


@app.post("/api/credentials")
def put_credentials():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return json_error("Expected JSON credentials.", 400)
    config = {key: str(data.get(key) or "") for key in CONFIG_KEYS}
    max_connections = data.get("maxConnections", state.config.get("max_connections", 1))
    if type(max_connections) is not int or not 1 <= max_connections <= MAX_UPSTREAM_CONNECTIONS:
        return json_error(f"Maximum upstream connections must be between 1 and {MAX_UPSTREAM_CONNECTIONS}.", 400)
    config["max_connections"] = max_connections
    config["live_buffer_mb"] = state.config.get("live_buffer_mb", LIVE_BUFFER_DEFAULT_MB)
    config["download_limit_gb"] = state.config.get("download_limit_gb", DOWNLOAD_LIMIT_GB_DEFAULT)
    if not all(config.values()):
        return json_error("Server URL, username, and password are required.", 400)
    if not re.match(r"^https?://", config["url"], re.IGNORECASE):
        return json_error("Server URL must start with http:// or https://.", 400)
    with state.lock:
        config["favorites"] = state.config.get("favorites", [])
        config["recently_played"] = state.config.get("recently_played", [])
        save_config(config)
        state.config = config
        upstream_request_queue.set_limit(max_connections)
    logging.info("credentials updated")
    return jsonify({"saved": True})


@app.put("/api/favorites/<favorite_key>")
def put_favorite(favorite_key):
    if not re.fullmatch(r"[a-f0-9]{64}", favorite_key):
        return json_error("Invalid favorite.", 400)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("favorite"), bool):
        return json_error("Expected a favorite boolean.", 400)
    with state.lock:
        item_exists = any(hashlib.sha256(item["url"].encode("utf-8")).hexdigest() == favorite_key for item in state.items)
        if not item_exists:
            return json_error("Channel not found.", 404)
        favorites = set(state.config.get("favorites", []))
        if data["favorite"]:
            favorites.add(favorite_key)
        else:
            favorites.discard(favorite_key)
        state.config["favorites"] = sorted(favorites)
        save_config(state.config)
    return jsonify({"saved": True, "favorite": data["favorite"]})


@app.delete("/api/recently-played")
def clear_recently_played():
    with state.lock:
        state.config["recently_played"] = []
        save_config(state.config)
    return jsonify({"cleared": True})


@app.post("/api/recently-played/<favorite_key>")
def add_recently_played(favorite_key):
    if not re.fullmatch(r"[a-f0-9]{64}", favorite_key):
        return json_error("Invalid channel.", 400)
    with state.lock:
        if not any(hashlib.sha256(item["url"].encode("utf-8")).hexdigest() == favorite_key for item in state.items):
            return json_error("Channel not found.", 404)
        recently_played = state.config.get("recently_played", [])
        state.config["recently_played"] = [favorite_key, *(key for key in recently_played if key != favorite_key)][:MAX_RECENTLY_PLAYED]
        save_config(state.config)
    return jsonify({"saved": True})


@app.post("/api/playback-sessions")
def create_playback_session():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get("itemId")) is not int or type(data.get("generation")) is not int or data["generation"] < 1:
        return json_error("Expected a channel and playback generation.", 400)
    client_id = data.get("clientId")
    if not isinstance(client_id, str) or not re.fullmatch(r"[a-f0-9]{32}", client_id):
        return json_error("Invalid playback client.", 400)
    with state.lock:
        if data["itemId"] < 0 or data["itemId"] >= len(state.items):
            return json_error("Channel not found.", 404)
    session_id = uuid4().hex
    session = playback_sessions.create(client_id, data["itemId"], session_id, data["generation"])
    if not session:
        return json_error("A newer playback request has already started.", 409)
    logging.debug("created playback session id=%d", data["itemId"])
    return jsonify({"sessionId": session.session_id})


@app.delete("/api/playback-sessions/<session_id>")
def delete_playback_session(session_id):
    data = request.get_json(silent=True)
    client_id = data.get("clientId") if isinstance(data, dict) else None
    if not re.fullmatch(r"[a-f0-9]{32}", session_id) or not isinstance(client_id, str) or not re.fullmatch(r"[a-f0-9]{32}", client_id):
        return json_error("Invalid playback session.", 400)
    return jsonify({"cancelled": playback_sessions.cancel(session_id, client_id)})


@app.get("/api/downloads")
def get_downloads():
    return jsonify(download_manager.status())


@app.post("/api/downloads")
def start_download():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get("itemId")) is not int:
        return json_error("Select an On Demand item to download.", 400)
    with state.lock:
        if data["itemId"] < 0 or data["itemId"] >= len(state.items):
            return json_error("Playlist item not found.", 404)
        item = dict(state.items[data["itemId"]])
    if item["streamType"] != "native" or not is_on_demand_item(item):
        return json_error("Only native On Demand files can be downloaded.", 400)
    try:
        return jsonify(download_manager.enqueue(item)), 202
    except OSError:
        logging.exception("could not queue On Demand download")
        return json_error("Could not create the local download queue.", 507)


@app.post("/api/downloads/<download_id>/pause")
def pause_download(download_id):
    if not DOWNLOAD_ID_RE.fullmatch(download_id):
        return json_error("Invalid download.", 400)
    if not download_manager.pause(download_id):
        return json_error("This download cannot be paused.", 409)
    return jsonify({"updated": True})


@app.post("/api/downloads/<download_id>/resume")
def resume_download(download_id):
    if not DOWNLOAD_ID_RE.fullmatch(download_id):
        return json_error("Invalid download.", 400)
    if not download_manager.resume(download_id):
        return json_error("This download cannot be resumed.", 409)
    return jsonify({"updated": True})


@app.delete("/api/downloads/<download_id>")
def delete_download(download_id):
    if not DOWNLOAD_ID_RE.fullmatch(download_id):
        return json_error("Invalid download.", 400)
    if not download_manager.remove(download_id):
        return json_error("Download not found.", 404)
    return jsonify({"deleted": True})


@app.get("/api/downloads/<download_id>/file")
def play_download(download_id):
    path = download_manager.complete_path(download_id)
    if not path:
        return json_error("This download is not ready for playback.", 404)
    return send_file(path, conditional=True, etag=True, max_age=0)


@app.get("/api/recording")
def get_recording():
    return jsonify(recording_status())


@app.post("/api/recording/start")
def start_recording():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get("itemId")) is not int:
        return json_error("Select a channel before starting a recording.", 400)
    if not shutil.which("ffmpeg"):
        return json_error("FFmpeg is required to record streams. Install FFmpeg and restart MacStream.", 503)
    with state.lock:
        if data["itemId"] < 0 or data["itemId"] >= len(state.items):
            return json_error("Channel not found.", 404)
        item = dict(state.items[data["itemId"]])
    if is_on_demand_item(item):
        return json_error("Recording is available for Live TV streams.", 400)
    with recording_lock:
        if recording["status"] in {"starting", "recording", "stopping"}:
            return json_error("A recording is already active.", 409)
        recording.update({
            "status": "starting",
            "channel": item["name"] or "Unnamed channel",
            "started_at": time.time(),
            "temp_path": None,
            "output_path": None,
            "process": None,
            "stream_tap": None,
            "feed": None,
            "item_id": item["id"],
            "thread": None,
            "error": "",
        })
    tap = active_stream_tap(item["id"])
    if not tap:
        with recording_lock:
            recording["status"] = "failed"
            recording["error"] = "Start playback before recording. Recording shares the active playback connection."
        return json_error("Start playback before recording. Recording shares the active playback connection.", 409)
    temp_path = None
    output_path = None
    process = None
    try:
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        RECORDINGS_DIR.chmod(0o700)
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", item["name"]).strip("._-")[:80] or "channel"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        file_name = f"{safe_name}-{stamp}-{time.time_ns() % 1000000:06d}.mp4"
        output_path = RECORDINGS_DIR / file_name
        temp_path = RECORDINGS_DIR / f".{file_name}.partial.mp4"
        process = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-nostdin", "-i", "pipe:0", "-map", "0:v:0?", "-map", "0:a:0?", "-sn", "-dn", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-f", "mp4", str(temp_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        if temp_path:
            temp_path.unlink(missing_ok=True)
        with recording_lock:
            recording["status"] = "failed"
            recording["error"] = "Could not start the recording."
        logging.exception("could not start recording")
        return json_error("Could not start the recording. Check that FFmpeg can encode H.264 and AAC.", 503)
    feed = RecordingFeed()
    if not tap.attach(feed):
        process.stdin.close()
        process.wait()
        temp_path.unlink(missing_ok=True)
        with recording_lock:
            recording["status"] = "failed"
            recording["error"] = "The playback stream ended before recording could start."
        return json_error("The playback stream ended before recording could start. Try again.", 409)
    with recording_lock:
        recording.update({
            "status": "recording",
            "temp_path": temp_path,
            "output_path": output_path,
            "process": process,
            "stream_tap": tap,
            "feed": feed,
        })
        worker = threading.Thread(target=run_recording, args=(tap, feed, process, temp_path, output_path), daemon=True)
        recording["thread"] = worker
        worker.start()
    logging.info("recording attached to playback stream for channel %d", item["id"])
    return jsonify(recording_status())


@app.post("/api/recording/stop")
def stop_recording():
    with recording_lock:
        if recording["status"] != "recording":
            return json_error("There is no active recording to stop.", 409)
        recording["status"] = "stopping"
        tap = recording["stream_tap"]
        feed = recording["feed"]
    if tap and feed:
        tap.detach(feed)
    logging.info("recording stop requested; playback stream remains connected")
    return jsonify(recording_status())


@app.post("/api/refresh")
def refresh_playlist():
    if not state.refresh_lock.acquire(blocking=False):
        return json_error("A refresh is already in progress.", 409)
    try:
        with state.lock:
            config = dict(state.config)
        if not all(config.get(key) for key in CONFIG_KEYS):
            return json_error("Enter and save server credentials before refreshing.", 400)
        text = fetch_playlist(config)
        count = state.replace_items(text)
        logging.info("playlist refresh completed: %d entries", count)
        return jsonify({"refreshed": True, "total": count})
    except RuntimeError as exc:
        with state.lock:
            state.last_error = str(exc)
        logging.warning("playlist refresh failed: %s", exc)
        return json_error(str(exc), 502)
    except OSError:
        logging.exception("could not update playlist cache")
        return json_error("Could not save the playlist cache.", 500)
    finally:
        state.refresh_lock.release()


def title_year(title):
    years = TITLE_YEAR_RE.findall(title)
    return int(years[-1]) if years else None


def title_year_sort_key(item, descending):
    year = title_year(item["name"])
    year_order = -year if descending and year is not None else year or 0
    return year is None, year_order, item["name"].casefold()


@app.get("/api/items")
def get_items():
    query = request.args.get("q", "").strip().casefold()
    category = request.args.get("category", "")
    category_parent = request.args.get("categoryParent", "").strip()
    category_root = request.args.get("categoryRoot", "")
    if category_root not in {"", "on-demand", "live-tv"}:
        return json_error("Invalid category root.", 400)
    sort = request.args.get("sort", "playlist")
    if sort not in {"playlist", "name-asc", "name-desc", "category", "favorites", "recently-played", "year-asc", "year-desc"}:
        return json_error("Invalid channel sort order.", 400)
    divider = category.find("|")
    nested_category = divider >= 0 and category[:divider].strip() and category[divider + 1 :].strip()
    on_demand_context = not category_parent and not nested_category and not SECTION_CATEGORY_RE.fullmatch(category) and (
        category_root == "on-demand" or category_root == "" and category not in {"", "All"}
    )
    if sort in {"year-asc", "year-desc"} and not on_demand_context:
        return json_error("Year sorting is only available for On Demand channels.", 400)
    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(PAGE_SIZE_MAX, max(1, int(request.args.get("limit", str(PAGE_SIZE_DEFAULT)))))
        focus_id = int(request.args["focusId"]) if "focusId" in request.args else None
        if focus_id is not None and focus_id < 0:
            raise ValueError
    except ValueError:
        return json_error("Invalid pagination values.", 400)
    with state.lock:
        items = list(state.items)
        if category_parent:
            items = [item for item in items if "|" in item["category"] and item["category"].split("|", 1)[0].strip() == category_parent]
        elif category and category != "All":
            items = [item for item in items if item["category"] == category]
        elif category_root == "live-tv":
            items = [item for item in items if "|" in item["category"]]
        elif category_root == "on-demand":
            items = [item for item in items if "|" not in item["category"] and not SECTION_CATEGORY_RE.fullmatch(item["category"])]
        if query:
            items = [item for item in items if query in item["name"].casefold() or query in item["category"].casefold()]
        favorite_keys = set(state.config.get("favorites", []))
        recently_played = state.config.get("recently_played", [])
        if sort == "name-asc":
            items.sort(key=lambda item: item["name"].casefold())
        elif sort == "name-desc":
            items.sort(key=lambda item: item["name"].casefold(), reverse=True)
        elif sort == "category":
            items.sort(key=lambda item: (item["category"].casefold(), item["name"].casefold()))
        elif sort == "year-asc":
            items.sort(key=lambda item: title_year_sort_key(item, False))
        elif sort == "year-desc":
            items.sort(key=lambda item: title_year_sort_key(item, True))
        elif sort == "favorites":
            items.sort(key=lambda item: hashlib.sha256(item["url"].encode("utf-8")).hexdigest() not in favorite_keys)
        elif sort == "recently-played":
            recent_order = {key: index for index, key in enumerate(recently_played)}
            items.sort(key=lambda item: (recent_order.get(hashlib.sha256(item["url"].encode("utf-8")).hexdigest(), len(recent_order)),))
        if focus_id is not None:
            items.sort(key=lambda item: item["id"] != focus_id)
        total = len(items)
        page = items[offset : offset + limit]
        public_page = [
            {
                **{key: item[key] for key in ("id", "name", "category", "logo", "streamType")},
                "favoriteKey": hashlib.sha256(item["url"].encode("utf-8")).hexdigest(),
                "favorite": hashlib.sha256(item["url"].encode("utf-8")).hexdigest() in favorite_keys,
            }
            for item in page
        ]
    return jsonify({"items": public_page, "offset": offset, "limit": limit, "total": total})


def get_library_index(items):
    global library_index_source, library_index
    with library_index_lock:
        if library_index_source is not items:
            library_index = build_index(items, SECTION_CATEGORY_RE)
            library_index_source = items
        return library_index


def public_library_item(item, favorite_keys):
    public_item = library_item(item)
    favorite_key = hashlib.sha256(item["url"].encode("utf-8")).hexdigest()
    public_item["favoriteKey"] = favorite_key
    public_item["favorite"] = favorite_key in favorite_keys
    return public_item


@app.get("/api/library")
def get_library():
    view = request.args.get("view", "series")
    if view not in {"series", "episodes"}:
        return json_error("Invalid library view.", 400)
    query = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    series_key = request.args.get("seriesKey", "")
    sort = request.args.get("sort", "title-asc")
    if sort not in {"title-asc", "year-desc", "year-asc"}:
        return json_error("Invalid library sort order.", 400)
    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(PAGE_SIZE_MAX, max(1, int(request.args.get("limit", str(PAGE_SIZE_DEFAULT)))))
    except ValueError:
        return json_error("Invalid pagination values.", 400)
    with state.lock:
        items = state.items
        favorite_keys = set(state.config.get("favorites", []))
    index = get_library_index(items)
    if view == "series":
        matches = matching_series(index["series"], query, category)
        if sort == "year-desc":
            matches.sort(key=lambda group: (group["year"] is None, -(group["year"] or 0), group["title"].casefold()))
        elif sort == "year-asc":
            matches.sort(key=lambda group: (group["year"] is None, group["year"] or 0, group["title"].casefold()))
        else:
            matches.sort(key=lambda group: group["title"].casefold())
        total = len(matches)
        page = [
            {key: group[key] for key in ("key", "title", "year", "categories", "episodeCount")}
            for group in matches[offset : offset + limit]
        ]
        return jsonify({"view": view, "items": page, "offset": offset, "limit": limit, "total": total})
    if not re.fullmatch(r"[a-f0-9]{64}", series_key):
        return json_error("A valid series key is required.", 400)
    group = index["series"].get(series_key)
    if not group:
        return json_error("Series not found.", 404)
    matches = matching_episodes(group["episodes"], query, category)
    total = len(matches)
    page = [public_library_item(item, favorite_keys) for item in matches[offset : offset + limit]]
    return jsonify({"view": view, "title": group["title"], "items": page, "offset": offset, "limit": limit, "total": total})


@app.post("/api/playback-diagnostics")
def playback_diagnostics():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get("itemId")) is not int:
        return json_error("Invalid playback diagnostics.", 400)
    event = data.get("event", "stats")
    if event not in {"stats", "waiting", "stalled", "playing", "error", "network_error", "reconnecting", "recovered", "recovery_failed", "codec_error", "recording_interrupted"}:
        return json_error("Invalid playback event.", 400)
    numeric_fields = ("speedKibS", "bufferedSeconds", "decodedFrames", "droppedFrames", "readyState", "networkState")
    values = {}
    for field in numeric_fields:
        value = data.get(field)
        if value is not None and (not isinstance(value, (int, float)) or not math.isfinite(value)):
            return json_error("Invalid playback diagnostics.", 400)
        values[field] = value
    with state.lock:
        if data["itemId"] < 0 or data["itemId"] >= len(state.items):
            return json_error("Channel not found.", 404)
        channel = state.items[data["itemId"]]["name"]
    logging.debug(
        "playback diagnostic id=%d channel=%r event=%s speed_kib_s=%s buffered_s=%s decoded=%s dropped=%s ready=%s network=%s",
        data["itemId"], channel, event, values["speedKibS"], values["bufferedSeconds"], values["decodedFrames"], values["droppedFrames"], values["readyState"], values["networkState"],
    )
    return jsonify({"logged": True})


def is_on_demand_item(item):
    category = item.get("category", "")
    return not SECTION_CATEGORY_RE.fullmatch(category) and "|" not in category


def parse_byte_range(value, total):
    match = RANGE_RE.fullmatch(value or "")
    if not match:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        if total is None or int(last) == 0:
            return None
        start = max(0, total - int(last))
        end = total - 1
    else:
        start = int(first)
        end = int(last) if last else total - 1 if total is not None else None
    if total is not None:
        if start >= total:
            return "unsatisfiable"
        end = min(end, total - 1) if end is not None else None
    if end is not None and end < start:
        return None
    return start, end


def cached_range_response(stream_url, session):
    entry = range_cache.acquire_existing(stream_url)
    if not entry:
        return None
    keep_entry = False
    try:
        range_header = request.headers.get("Range")
        if request.headers.get("If-Range") and request.headers.get("If-Range") != entry.validator:
            return None
        if range_header:
            requested = parse_byte_range(range_header, entry.total)
            if requested == "unsatisfiable":
                response = Response(status=416, headers={"Content-Range": f"bytes */{entry.total}", "Accept-Ranges": "bytes"})
                return response
            if not requested:
                return None
            start, end = requested
            status = 206
        else:
            start, end = 0, entry.total - 1
            status = 200
        if end is None or not entry.covers(start, end + 1):
            return None
        headers = {
            "Content-Type": entry.content_type or "application/octet-stream",
            "Content-Length": str(end - start + 1),
            "Accept-Ranges": "bytes",
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{entry.total}"
        if entry.validator:
            headers[entry.validator_header] = entry.validator

        release_lock = threading.Lock()
        released = False

        def release_entry():
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            range_cache.release(entry)

        def relay_cached_range():
            try:
                yield from entry.read(start, end + 1, session.cancelled)
            finally:
                release_entry()

        keep_entry = True
        logging.debug("served cached range id=%d start=%d end=%d", session.item_id, start, end)
        response = Response(stream_with_context(relay_cached_range()), status=status, headers=headers, direct_passthrough=True)
        response.call_on_close(release_entry)
        return response
    finally:
        if not keep_entry:
            range_cache.release(entry)


@app.get("/api/live-buffer/<int:item_id>")
def get_live_buffer(item_id):
    session = playback_sessions.get(request.args.get("sessionId", ""), item_id)
    tap = active_stream_tap(item_id, timeout=0)
    if not session or not tap or getattr(tap, "session_id", "") != session.session_id or not tap.live_buffer:
        return json_error("The Live TV rewind buffer is not available for this playback session.", 409)
    return jsonify(tap.live_buffer.status())


@app.get("/api/live-buffer/<int:item_id>/stream")
def stream_live_buffer(item_id):
    session = playback_sessions.get(request.args.get("sessionId", ""), item_id)
    tap = active_stream_tap(item_id, timeout=0)
    if not session or not tap or getattr(tap, "session_id", "") != session.session_id or not tap.live_buffer:
        return json_error("The Live TV rewind buffer is not available for this playback session.", 409)
    offset = request.args.get("offset")
    try:
        offset = float(offset) if offset is not None else None
        if offset is not None and (not math.isfinite(offset) or offset < 0):
            raise ValueError
    except ValueError:
        return json_error("Invalid Live TV rewind position.", 400)

    def relay_buffer():
        meter = TransferMeter("live-buffer-client", item_id)
        try:
            for chunk in tap.live_buffer.read_from(offset):
                meter.add(len(chunk))
                yield chunk
        except LiveBufferExpired:
            logging.warning("live buffer overran a seek reader for stream %d", item_id)
        finally:
            meter.finish()

    return Response(stream_with_context(relay_buffer()), headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"}, direct_passthrough=True)


@app.get("/api/stream/<int:item_id>")
def proxy_stream(item_id):
    with state.lock:
        if item_id < 0 or item_id >= len(state.items):
            return json_error("Stream not found.", 404)
        item = dict(state.items[item_id])
        stream_url = item["url"]
        stream_type = item["streamType"]
    session = playback_sessions.get(request.args.get("sessionId", ""), item_id)
    if not session:
        return json_error("Playback session expired or was cancelled.", 410)
    with recording_lock:
        if recording["status"] in {"starting", "recording", "stopping"} and recording["item_id"] != item_id:
            return json_error("Stop the active recording before switching channels.", 409)
    if stream_type != "mpegts" and is_on_demand_item(item):
        cached_response = cached_range_response(stream_url, session)
        if cached_response:
            return cached_response
    queue_started = time.monotonic()
    lease = upstream_request_queue.acquire(UPSTREAM_QUEUE_TIMEOUT, session.cancelled, stream_url)
    queue_wait = time.monotonic() - queue_started
    if lease is None:
        if session.cancelled.is_set():
            return json_error("Playback session expired or was cancelled.", 410)
        logging.warning("upstream stream queue timed out id=%d wait_s=%.1f", item_id, queue_wait)
        response, status = json_error("The stream is busy. Try again shortly.", 503)
        response.headers["Retry-After"] = "2"
        return response, status
    if queue_wait >= 0.1:
        logging.info("upstream stream request queued id=%d wait_s=%.1f", item_id, queue_wait)
    with recording_lock:
        if recording["status"] in {"starting", "recording", "stopping"} and recording["item_id"] != item_id:
            upstream_request_queue.release(lease)
            return json_error("Stop the active recording before switching channels.", 409)
    if session.cancelled.is_set():
        upstream_request_queue.release(lease)
        return json_error("Playback session expired or was cancelled.", 410)
    if stream_type != "mpegts" and is_on_demand_item(item):
        cached_response = cached_range_response(stream_url, session)
        if cached_response:
            upstream_request_queue.release(lease)
            return cached_response
    live_buffer = None
    if stream_type == "mpegts":
        with state.lock:
            live_buffer_mb = state.config.get("live_buffer_mb", LIVE_BUFFER_DEFAULT_MB)
        try:
            live_buffer = LiveBuffer(CONFIG_DIR / "live-buffer", live_buffer_mb * 1024 * 1024)
        except OSError:
            upstream_request_queue.release(lease)
            logging.exception("could not allocate live buffer for stream %d", item_id)
            return json_error("Could not create the Live TV rewind buffer. Check available disk space.", 507)
    tap = StreamTap(item_id, live_buffer)
    tap.session_id = session.session_id
    tap.upstream_lease = lease
    if not register_stream_tap(tap):
        tap.dispose()
        release_stream_tap(tap)
        return json_error("A playback connection for this channel is already active.", 409)
    headers = {"Accept-Encoding": "identity"}
    if stream_type != "mpegts" and request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    upstream = None
    try:
        upstream = session.open_upstream(lambda: requests.get(stream_url, headers=headers, stream=True, timeout=(10, 60)))
        upstream.raise_for_status()
    except PlaybackCancelled:
        tap.dispose()
        release_stream_tap(tap)
        return json_error("Playback session expired or was cancelled.", 410)
    except requests.RequestException as exc:
        if upstream is not None:
            session.close_upstream(upstream)
        tap.dispose()
        release_stream_tap(tap)
        logging.error("stream request failed (%s)", type(exc).__name__)
        return json_error("Could not connect to this stream.", 502)
    response_headers = {}
    if stream_type == "mpegts":
        if not shutil.which("ffmpeg"):
            session.close_upstream(upstream)
            tap.dispose()
            release_stream_tap(tap)
            return json_error("FFmpeg is required to play MPEG-TS streams. Install FFmpeg and restart MacStream.", 503)
        try:
            transcoder = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-map", "0:v?", "-map", "0:a?", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-f", "mpegts", "pipe:1"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError:
            session.close_upstream(upstream)
            tap.dispose()
            release_stream_tap(tap)
            logging.exception("could not start FFmpeg")
            return json_error("Could not start FFmpeg to convert this stream.", 503)
        tap.mark_ready()
        response_headers["Content-Type"] = "video/mp2t"
        logging.debug("started FFmpeg audio conversion for stream %d", item_id)

        def stop_transcoder():
            session.close_upstream(upstream)
            if transcoder.poll() is None:
                transcoder.terminate()
            try:
                transcoder.wait(timeout=2)
            except subprocess.TimeoutExpired:
                transcoder.kill()
                transcoder.wait()
            transcoder.stdout.close()
            tap.dispose()
            release_stream_tap(tap)
            logging.debug("stopped FFmpeg audio conversion for stream %d", item_id)

        cleanup_transcoder = Once(stop_transcoder)
        session.add_cleanup(cleanup_transcoder)
        if session.cancelled.is_set():
            return json_error("Playback session expired or was cancelled.", 410)

        def feed_transcoder():
            meter = TransferMeter("upstream", item_id)
            try:
                for chunk in upstream.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        meter.add(len(chunk))
                        tap.publish(chunk)
                        transcoder.stdin.write(chunk)
            except (OSError, requests.RequestException) as exc:
                logging.debug("transcoder input ended (%s)", type(exc).__name__)
            finally:
                meter.finish()
                try:
                    transcoder.stdin.close()
                except OSError:
                    pass
                session.close_upstream(upstream)

        def capture_transcoded():
            try:
                while True:
                    chunk = transcoder.stdout.read(64 * 1024)
                    if not chunk:
                        break
                    tap.publish_output(chunk)
            except OSError as exc:
                logging.debug("transcoder output ended (%s)", type(exc).__name__)
            finally:
                tap.live_buffer.close()
                release_stream_tap(tap)

        threading.Thread(target=feed_transcoder, daemon=True).start()
        threading.Thread(target=capture_transcoded, daemon=True).start()

        def relay_transcoded(offset=None):
            meter = TransferMeter("client-output", item_id)
            try:
                for chunk in tap.live_buffer.read_from(offset):
                    meter.add(len(chunk))
                    yield chunk
            except LiveBufferExpired:
                logging.warning("live buffer overran a reader for stream %d", item_id)
            finally:
                meter.finish()

        response = Response(stream_with_context(relay_transcoded()), headers=response_headers, direct_passthrough=True)
        return response

    for header in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control", "Last-Modified", "ETag"):
        value = upstream.headers.get(header)
        if value:
            response_headers[header] = value
    cache_entry = None
    cache_offset = 0
    if stream_type != "mpegts" and is_on_demand_item(item):
        content_range = CONTENT_RANGE_RE.fullmatch(upstream.headers.get("Content-Range", ""))
        total = None
        if upstream.status_code == 206 and content_range:
            cache_offset = int(content_range.group(1))
            total = int(content_range.group(3))
        elif upstream.status_code == 200:
            try:
                total = int(upstream.headers.get("Content-Length", ""))
            except ValueError:
                total = None
        if total:
            etag = upstream.headers.get("ETag")
            last_modified = upstream.headers.get("Last-Modified")
            validator = etag or last_modified
            validator_header = "ETag" if etag else "Last-Modified" if last_modified else ""
            try:
                cache_entry = range_cache.create_or_acquire(
                    stream_url,
                    total,
                    validator,
                    validator_header,
                    upstream.headers.get("Content-Type", "application/octet-stream"),
                )
            except OSError:
                logging.warning("could not allocate On Demand range cache id=%d", item_id)
            if cache_entry:
                logging.debug("caching On Demand bytes id=%d offset=%d total=%d", item_id, cache_offset, total)

    def finish_native_stream():
        nonlocal cache_entry
        session.close_upstream(upstream)
        if cache_entry:
            range_cache.release(cache_entry)
            cache_entry = None
        release_stream_tap(tap)

    cleanup_native_stream = Once(finish_native_stream)

    def relay():
        nonlocal cache_entry
        meter = TransferMeter("native-client", item_id)
        cache_position = cache_offset
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    meter.add(len(chunk))
                    tap.publish(chunk)
                    if cache_entry:
                        try:
                            cache_entry.write(cache_position, chunk)
                            cache_position += len(chunk)
                        except OSError:
                            logging.warning("range cache write failed id=%d", item_id)
                            range_cache.release(cache_entry)
                            cache_entry = None
                    yield chunk
        except requests.RequestException as exc:
            logging.error("stream relay interrupted (%s)", type(exc).__name__)
        finally:
            meter.finish()
            cleanup_native_stream()

    tap.mark_ready()
    response = Response(stream_with_context(relay()), status=upstream.status_code, headers=response_headers, direct_passthrough=True)
    response.call_on_close(cleanup_native_stream)
    return response


def main(args):
    logging.debug("starting local web app")
    if args.reset:
        CONFIG_FILE.unlink(missing_ok=True)
        with state.lock:
            state.config = {"max_connections": 1, "live_buffer_mb": LIVE_BUFFER_DEFAULT_MB, "download_limit_gb": DOWNLOAD_LIMIT_GB_DEFAULT}
        upstream_request_queue.set_limit(1)
        download_manager.set_limit(DOWNLOAD_LIMIT_GB_DEFAULT * 1024 * 1024 * 1024)
        logging.info("saved credentials removed")
    if args.refresh and all(state.config.get(key) for key in CONFIG_KEYS):
        try:
            state.replace_items(fetch_playlist(state.config))
        except (RuntimeError, OSError) as exc:
            state.last_error = str(exc)
            logging.warning("startup refresh failed: %s", exc)
    if not state.cache_loaded and not args.refresh and all(state.config.get(key) for key in CONFIG_KEYS):
        try:
            state.replace_items(fetch_playlist(state.config))
        except (RuntimeError, OSError) as exc:
            state.last_error = str(exc)
            logging.warning("initial playlist fetch failed: %s", exc)
    server = make_server("127.0.0.1", args.port, app, threaded=True)
    server.timeout = 0.5
    url = f"http://127.0.0.1:{args.port}/"
    logging.info("serving MacStream at %s", url)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("stopping local web server")
    finally:
        playback_sessions.shutdown()
        shutdown_recording()
        server.server_close()


if __name__ == "__main__":
    args = parse_args()
    setup_logging(args.verbose)
    main(args)
