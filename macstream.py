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
import re
import shutil
import subprocess
import tempfile
import threading
import webbrowser
from argparse import ArgumentParser, RawDescriptionHelpFormatter
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import requests
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context
from werkzeug.serving import make_server

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
CONFIG_DIR = Path.home() / ".macstream"
CONFIG_FILE = CONFIG_DIR / "config.json"
CACHE_DIR = BASE_DIR / "cache"
CACHE_FILE = CACHE_DIR / "playlist.m3u"
CONFIG_KEYS = ("url", "username", "password")
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
PAGE_SIZE_DEFAULT = 100
PAGE_SIZE_MAX = 200


def setup_logging(verbosity):
    logging_level = logging.WARNING
    if verbosity == 1:
        logging_level = logging.INFO
    elif verbosity >= 2:
        logging_level = logging.DEBUG
    logging.basicConfig(
        handlers=[logging.StreamHandler()],
        format="%(asctime)s - %(filename)s:%(lineno)d - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        level=logging_level,
    )
    logging.captureWarnings(capture=True)
    for noisy in ("urllib3", "requests", "charset_normalizer", "chardet", "werkzeug"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def parse_args():
    parser = ArgumentParser(description=__doc__, formatter_class=RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="count", default=0, dest="verbose")
    parser.add_argument("--port", type=int, default=8765, help="Local web server port")
    parser.add_argument("--refresh", action="store_true", help="Fetch a fresh playlist on startup")
    parser.add_argument("--reset", action="store_true", help="Forget saved credentials")
    return parser.parse_args()


def load_config():
    logging.debug("loading credentials from %s", CONFIG_FILE)
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logging.info("no saved credentials found")
        return {}
    except (OSError, ValueError) as exc:
        logging.warning("could not read credentials file: %s", exc)
        return {}
    if not isinstance(data, dict):
        logging.warning("ignoring malformed credentials file")
        return {}
    config = {key: str(data.get(key) or "") for key in CONFIG_KEYS}
    favorites = data.get("favorites", [])
    config["favorites"] = list(dict.fromkeys(value for value in favorites if isinstance(value, str))) if isinstance(favorites, list) else []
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
    logging.info("saved credentials to %s", CONFIG_FILE)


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
        return len(parsed)

    def categories(self):
        with self.lock:
            counts = Counter(item["category"] for item in self.items)
        return [{"name": name, "count": count} for name, count in sorted(counts.items(), key=lambda row: row[0].casefold())]


state = PlaylistState()
app = Flask(__name__)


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
        favorites = [
            {
                **{key: item[key] for key in ("id", "name", "category", "logo", "streamType")},
                "favoriteKey": hashlib.sha256(item["url"].encode("utf-8")).hexdigest(),
            }
            for item in state.items
            if hashlib.sha256(item["url"].encode("utf-8")).hexdigest() in favorite_keys
        ]
        return jsonify({
            "configured": all(state.config.get(key) for key in CONFIG_KEYS),
            "hasCache": state.cache_loaded,
            "total": len(state.items),
            "categories": state.categories(),
            "favorites": favorites,
            "error": state.last_error,
        })


@app.post("/api/credentials")
def put_credentials():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return json_error("Expected JSON credentials.", 400)
    config = {key: str(data.get(key) or "") for key in CONFIG_KEYS}
    if not all(config.values()):
        return json_error("Server URL, username, and password are required.", 400)
    if not re.match(r"^https?://", config["url"], re.IGNORECASE):
        return json_error("Server URL must start with http:// or https://.", 400)
    with state.lock:
        config["favorites"] = state.config.get("favorites", [])
        save_config(config)
        state.config = config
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


@app.get("/api/items")
def get_items():
    query = request.args.get("q", "").strip().casefold()
    category = request.args.get("category", "")
    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(PAGE_SIZE_MAX, max(1, int(request.args.get("limit", str(PAGE_SIZE_DEFAULT)))))
    except ValueError:
        return json_error("Invalid pagination values.", 400)
    with state.lock:
        items = state.items
        if category and category != "All":
            items = [item for item in items if item["category"] == category]
        if query:
            items = [item for item in items if query in item["name"].casefold() or query in item["category"].casefold()]
        total = len(items)
        page = items[offset : offset + limit]
        favorite_keys = set(state.config.get("favorites", []))
        public_page = [
            {
                **{key: item[key] for key in ("id", "name", "category", "logo", "streamType")},
                "favoriteKey": hashlib.sha256(item["url"].encode("utf-8")).hexdigest(),
                "favorite": hashlib.sha256(item["url"].encode("utf-8")).hexdigest() in favorite_keys,
            }
            for item in page
        ]
    return jsonify({"items": public_page, "offset": offset, "limit": limit, "total": total})


@app.get("/api/stream/<int:item_id>")
def proxy_stream(item_id):
    with state.lock:
        if item_id < 0 or item_id >= len(state.items):
            return json_error("Stream not found.", 404)
        stream_url = state.items[item_id]["url"]
        stream_type = state.items[item_id]["streamType"]
    headers = {"Accept-Encoding": "identity"}
    if stream_type != "mpegts" and request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    try:
        upstream = requests.get(stream_url, headers=headers, stream=True, timeout=(10, 60))
        upstream.raise_for_status()
    except requests.RequestException as exc:
        logging.error("stream request failed (%s)", type(exc).__name__)
        return json_error("Could not connect to this stream.", 502)
    response_headers = {}
    if stream_type == "mpegts":
        if not shutil.which("ffmpeg"):
            upstream.close()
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
            upstream.close()
            logging.exception("could not start FFmpeg")
            return json_error("Could not start FFmpeg to convert this stream.", 503)
        response_headers["Content-Type"] = "video/mp2t"
        logging.debug("started FFmpeg audio conversion for stream %d", item_id)

        def feed_transcoder():
            try:
                for chunk in upstream.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        transcoder.stdin.write(chunk)
            except (OSError, requests.RequestException) as exc:
                logging.debug("transcoder input ended (%s)", type(exc).__name__)
            finally:
                try:
                    transcoder.stdin.close()
                except OSError:
                    pass
                upstream.close()

        threading.Thread(target=feed_transcoder, daemon=True).start()

        def relay_transcoded():
            try:
                while True:
                    chunk = transcoder.stdout.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                upstream.close()
                if transcoder.poll() is None:
                    transcoder.terminate()
                try:
                    transcoder.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    transcoder.kill()
                    transcoder.wait()
                transcoder.stdout.close()
                logging.debug("stopped FFmpeg audio conversion for stream %d", item_id)

        return Response(stream_with_context(relay_transcoded()), headers=response_headers, direct_passthrough=True)

    for header in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control", "Last-Modified", "ETag"):
        value = upstream.headers.get(header)
        if value:
            response_headers[header] = value

    def relay():
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        except requests.RequestException as exc:
            logging.error("stream relay interrupted (%s)", type(exc).__name__)
        finally:
            upstream.close()

    return Response(stream_with_context(relay()), status=upstream.status_code, headers=response_headers, direct_passthrough=True)


def main(args):
    logging.debug("starting local web app")
    if args.reset:
        CONFIG_FILE.unlink(missing_ok=True)
        with state.lock:
            state.config = {}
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
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("stopping local web server")
    finally:
        server.server_close()


if __name__ == "__main__":
    args = parse_args()
    setup_logging(args.verbose)
    main(args)
