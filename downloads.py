import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests


CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$", re.IGNORECASE)
DOWNLOAD_ID_RE = re.compile(r"^[a-f0-9]{64}$")
DOWNLOAD_CHUNK_SIZE = 4 * 1024 * 1024


class DownloadManager:
    def __init__(self, directory, request_queue, max_bytes, request_get=None, chunk_size=DOWNLOAD_CHUNK_SIZE):
        self.directory = Path(directory)
        self.request_queue = request_queue
        self.max_bytes = max_bytes
        self.request_get = request_get or requests.get
        self.chunk_size = chunk_size
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.jobs = {}
        self.urls = {}
        self.events = {}
        self.remove_requested = set()
        self.active_id = None
        self.closed = False
        self.verified = set()
        self.metadata_path = self.directory / "downloads.json"
        self.part_directory = self.directory / "partial"
        self.complete_directory = self.directory / "complete"
        self._prepare_directories()
        self._load()
        self.worker = threading.Thread(target=self._run, daemon=True)
        self.worker.start()

    def _prepare_directories(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        self.part_directory.mkdir(mode=0o700, exist_ok=True)
        self.part_directory.chmod(0o700)
        self.complete_directory.mkdir(mode=0o700, exist_ok=True)
        self.complete_directory.chmod(0o700)

    def _load(self):
        try:
            records = json.loads(self.metadata_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return
        if not isinstance(records, list):
            return
        for record in records:
            if not isinstance(record, dict) or not DOWNLOAD_ID_RE.fullmatch(str(record.get("id", ""))):
                continue
            extension = record.get("extension", "bin")
            if not re.fullmatch(r"[a-z0-9]{1,8}", extension):
                extension = "bin"
            job = {
                "id": record["id"],
                "name": str(record.get("name") or "Unnamed download"),
                "category": str(record.get("category") or "Uncategorized"),
                "extension": extension,
                "status": record.get("status", "queued"),
                "bytesDownloaded": 0,
                "totalBytes": record.get("totalBytes") if isinstance(record.get("totalBytes"), int) else None,
                "etag": record.get("etag") if isinstance(record.get("etag"), str) else "",
                "lastModified": record.get("lastModified") if isinstance(record.get("lastModified"), str) else "",
                "rangeSupported": bool(record.get("rangeSupported")),
                "fullDownloadOnly": bool(record.get("fullDownloadOnly")),
                "sha256": record.get("sha256") if isinstance(record.get("sha256"), str) else "",
                "error": str(record.get("error") or ""),
                "createdAt": float(record.get("createdAt") or time.time()),
                "updatedAt": float(record.get("updatedAt") or time.time()),
            }
            complete_path = self._complete_path(job)
            part_path = self._part_path(job)
            if job["status"] == "complete" and complete_path.is_file():
                size = complete_path.stat().st_size
                if job["totalBytes"] is None or size == job["totalBytes"]:
                    job["bytesDownloaded"] = size
                else:
                    job["status"] = "failed"
                    job["error"] = "The saved download failed its size check. Remove it and download again."
                    complete_path.unlink(missing_ok=True)
            elif part_path.is_file():
                part_path.chmod(0o600)
                if job["rangeSupported"] and (job["etag"] or job["lastModified"]):
                    job["bytesDownloaded"] = part_path.stat().st_size
                else:
                    part_path.unlink(missing_ok=True)
                if job["status"] != "paused":
                    job["status"] = "queued"
            elif job["status"] not in {"failed", "unavailable", "paused"}:
                job["status"] = "queued"
            self.jobs[job["id"]] = job
        self._persist_locked()

    def update_catalog(self, items):
        urls = {self.source_key(item["url"]): item["url"] for item in items if item.get("url")}
        with self.condition:
            self.urls = urls
            for job in self.jobs.values():
                if job["status"] == "unavailable" and job["id"] in self.urls:
                    job["status"] = "queued"
                    job["error"] = ""
                    job["updatedAt"] = time.time()
                elif job["status"] == "queued" and job["id"] not in self.urls:
                    job["status"] = "unavailable"
                    job["error"] = "This item is no longer in the cached playlist."
                    job["updatedAt"] = time.time()
            self._persist_locked()
            self.condition.notify_all()

    @staticmethod
    def source_key(url):
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    @staticmethod
    def extension_for(url):
        name = Path(urlsplit(url).path).name
        extension = name.rsplit(".", 1)[-1].lower() if "." in name else "bin"
        return extension if re.fullmatch(r"[a-z0-9]{1,8}", extension) else "bin"

    def enqueue(self, item):
        key = self.source_key(item["url"])
        with self.condition:
            existing = self.jobs.get(key)
            if existing:
                if existing["status"] in {"failed", "unavailable"}:
                    existing["status"] = "queued"
                    existing["error"] = ""
                    existing["updatedAt"] = time.time()
                if existing["status"] == "paused":
                    existing["status"] = "queued"
                    self.events.pop(key, None)
                self._persist_locked()
                self.condition.notify_all()
                return self.public_item(existing)
            now = time.time()
            job = {
                "id": key,
                "name": str(item.get("name") or "Unnamed download"),
                "category": str(item.get("category") or "Uncategorized"),
                "extension": self.extension_for(item["url"]),
                "status": "queued",
                "bytesDownloaded": 0,
                "totalBytes": None,
                "etag": "",
                "lastModified": "",
                "rangeSupported": False,
                "fullDownloadOnly": False,
                "sha256": "",
                "error": "",
                "createdAt": now,
                "updatedAt": now,
            }
            self.jobs[key] = job
            self.urls[key] = item["url"]
            self._persist_locked()
            self.condition.notify_all()
            return self.public_item(job)

    def list_items(self):
        with self.lock:
            items = sorted(self.jobs.values(), key=lambda job: (-job["createdAt"], job["name"].casefold()))
            return [self.public_item(job) for job in items]

    def get_item(self, download_id):
        with self.lock:
            job = self.jobs.get(download_id)
            return self.public_item(job) if job else None

    def complete_path(self, download_id):
        if not DOWNLOAD_ID_RE.fullmatch(download_id):
            return None
        with self.lock:
            job = self.jobs.get(download_id)
            if not job or job["status"] != "complete":
                return None
            path = self._complete_path(job)
            if not path.is_file():
                job["status"] = "failed"
                job["error"] = "The saved download is missing. Resume to download it again."
                job["updatedAt"] = time.time()
                self._persist_locked()
                return None
            if path.stat().st_size != job["totalBytes"]:
                path.unlink(missing_ok=True)
                job["status"] = "failed"
                job["error"] = "The saved download failed its size check. Resume to download it again."
                job["updatedAt"] = time.time()
                self._persist_locked()
                return None
            if download_id not in self.verified:
                digest = self._hash_file(path)
                if not job["sha256"] or digest != job["sha256"]:
                    job["status"] = "failed"
                    job["error"] = "The saved download failed its integrity check. Resume to download it again."
                    path.unlink(missing_ok=True)
                    job["updatedAt"] = time.time()
                    self._persist_locked()
                    return None
                self.verified.add(download_id)
            return path

    def pause(self, download_id):
        with self.condition:
            job = self.jobs.get(download_id)
            if not job or job["status"] not in {"queued", "waiting", "downloading"}:
                return False
            job["status"] = "paused"
            job["updatedAt"] = time.time()
            event = self.events.get(download_id)
            if event:
                event.set()
            self._persist_locked()
            self.condition.notify_all()
            return True

    def resume(self, download_id):
        with self.condition:
            job = self.jobs.get(download_id)
            if not job or job["status"] not in {"paused", "failed"}:
                return False
            job["status"] = "queued" if download_id in self.urls else "unavailable"
            job["error"] = "" if download_id in self.urls else "This item is no longer in the cached playlist."
            job["updatedAt"] = time.time()
            self.events.pop(download_id, None)
            self._persist_locked()
            self.condition.notify_all()
            return True

    def remove(self, download_id):
        if not DOWNLOAD_ID_RE.fullmatch(download_id):
            return False
        with self.condition:
            job = self.jobs.get(download_id)
            if not job:
                return False
            if self.active_id == download_id:
                self.remove_requested.add(download_id)
                event = self.events.get(download_id)
                if event:
                    event.set()
                job["status"] = "removing"
                job["updatedAt"] = time.time()
            else:
                self._delete_job_locked(download_id)
            self._persist_locked()
            self.condition.notify_all()
            return True

    def set_limit(self, max_bytes):
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("Download storage limit must be a positive integer.")
        with self.condition:
            self.max_bytes = max_bytes
            self.condition.notify_all()

    def status(self):
        with self.lock:
            used = self._used_bytes_locked()
            free = shutil.disk_usage(self.directory).free
            return {"items": self.list_items(), "usedBytes": used, "limitBytes": self.max_bytes, "freeBytes": free}

    def shutdown(self):
        with self.condition:
            self.closed = True
            if self.active_id:
                job = self.jobs.get(self.active_id)
                if job and job["status"] in {"waiting", "downloading"}:
                    # An interruption is eligible to restart; an explicit Pause is not.
                    job["status"] = "queued"
                event = self.events.get(self.active_id)
                if event:
                    event.set()
            self.condition.notify_all()
        self.worker.join(timeout=5)

    @staticmethod
    def public_item(job):
        total = job["totalBytes"]
        return {
            "id": job["id"],
            "name": job["name"],
            "category": job["category"],
            "extension": job["extension"],
            "status": job["status"],
            "bytesDownloaded": job["bytesDownloaded"],
            "totalBytes": total,
            "progress": min(100, int(job["bytesDownloaded"] * 100 / total)) if total else 0,
            "canResume": bool(job["rangeSupported"] and (job["etag"] or job["lastModified"])),
            "canPlay": job["status"] == "complete",
            "sha256": job["sha256"],
            "error": job["error"],
        }

    def _run(self):
        while True:
            with self.condition:
                while not self.closed:
                    job = next((entry for entry in self.jobs.values() if entry["status"] == "queued" and entry["id"] in self.urls), None)
                    if job:
                        key = job["id"]
                        event = threading.Event()
                        self.events[key] = event
                        self.active_id = key
                        job["status"] = "waiting"
                        job["error"] = ""
                        job["updatedAt"] = time.time()
                        self._persist_locked()
                        url = self.urls[key]
                        break
                    self.condition.wait(0.5)
                if self.closed:
                    return
            result, error = self._download(key, url, event)
            with self.condition:
                job = self.jobs.get(key)
                self.events.pop(key, None)
                self.active_id = None
                if job:
                    if key in self.remove_requested:
                        self.remove_requested.discard(key)
                        self._delete_job_locked(key)
                    elif result == "paused" or (event.is_set() and result != "complete"):
                        # A late provider result must not undo the requested cancellation.
                        if job["status"] == "paused":
                            if not (job["rangeSupported"] and (job["etag"] or job["lastModified"])):
                                self._reset_partial_locked(job)
                        elif job["status"] != "queued":
                            job["status"] = "failed"
                            job["error"] = "The download stopped unexpectedly. Resume to try again."
                    elif result == "complete":
                        job["status"] = "complete"
                        job["error"] = ""
                    elif result in {"yielded", "retry"}:
                        if result == "yielded" and not job["rangeSupported"]:
                            self._reset_partial_locked(job)
                        job["status"] = "queued"
                    else:
                        job["status"] = "failed"
                        job["error"] = error or "The download failed. Try again."
                    job["updatedAt"] = time.time()
                    self._persist_locked()
                self.condition.notify_all()

    def _download(self, key, url, cancelled):
        while not cancelled.is_set():
            with self.lock:
                job = self.jobs.get(key)
                if not job or job["status"] not in {"waiting", "downloading"}:
                    return "paused", ""
                job["status"] = "waiting"
                part_path = self._part_path(job)
                offset = part_path.stat().st_size if part_path.exists() else 0
                if offset and not (job["rangeSupported"] and (job["etag"] or job["lastModified"])):
                    self._reset_partial_locked(job)
                    offset = 0
                expected_total = job["totalBytes"]
                validator = job["etag"] or job["lastModified"]
                full_download_only = job["fullDownloadOnly"]
            lease = self.request_queue.acquire(None, cancelled, url, priority=1)
            if lease is None:
                if cancelled.is_set():
                    return "paused", ""
                return "failed", "Could not acquire a provider connection."
            with self.lock:
                job = self.jobs.get(key)
                if not job or job["status"] != "waiting" or cancelled.is_set():
                    self.request_queue.release(lease)
                    return "paused", ""
                job["status"] = "downloading"
                job["updatedAt"] = time.time()
                self._persist_locked()
            response = None
            preempted = False
            try:
                headers = {} if full_download_only else {"Range": f"bytes={offset}-{offset + self.chunk_size - 1}"}
                if offset and validator:
                    headers["If-Range"] = validator
                response = self.request_get(url, headers=headers, stream=True, timeout=(10, 60))
                status = response.status_code
                if status == 416:
                    if not offset:
                        return "failed", "The provider rejected the initial download range."
                    with self.lock:
                        self._reset_partial_locked(job)
                        unsatisfied = re.fullmatch(r"bytes \*/(\d+)", response.headers.get("Content-Range", ""))
                        job["totalBytes"] = int(unsatisfied.group(1)) if unsatisfied else None
                        self._persist_locked()
                    return "retry", ""
                if status not in {200, 206}:
                    response.raise_for_status()
                    return "failed", "The provider returned an unexpected response."
                response_headers = response.headers
                response_etag = response_headers.get("ETag", "")
                response_modified = response_headers.get("Last-Modified", "")
                response_validator = response_etag or response_modified
                if status == 206:
                    match = CONTENT_RANGE_RE.fullmatch(response_headers.get("Content-Range", ""))
                    if not match:
                        return "failed", "The provider returned an invalid byte range."
                    range_start, range_end, total = (int(value) for value in match.groups())
                    if range_start != offset or range_end < range_start or range_end >= total:
                        return "failed", "The provider returned an unexpected byte range."
                    if offset and expected_total is not None and total != expected_total:
                        response.close()
                        response = None
                        with self.lock:
                            self._reset_partial_locked(job)
                            job["totalBytes"] = total
                            job["etag"] = response_etag
                            job["lastModified"] = response_modified
                            job["rangeSupported"] = True
                            self._persist_locked()
                        return "retry", ""
                    if offset and validator and response_validator != validator:
                        response.close()
                        response = None
                        with self.lock:
                            self._reset_partial_locked(job)
                            job["totalBytes"] = total
                            job["etag"] = response_etag
                            job["lastModified"] = response_modified
                            job["rangeSupported"] = True
                            self._persist_locked()
                        return "retry", ""
                    if not response_validator and total > range_end + 1:
                        response.close()
                        response = None
                        with self.lock:
                            self._reset_partial_locked(job)
                            job["totalBytes"] = total
                            job["rangeSupported"] = False
                            job["fullDownloadOnly"] = True
                            self._persist_locked()
                        return "retry", ""
                    with self.lock:
                        job["totalBytes"] = total
                        job["etag"] = response_etag or job["etag"]
                        job["lastModified"] = response_modified or job["lastModified"]
                        job["rangeSupported"] = True
                        self._persist_locked()
                    write_offset = offset
                    expected_bytes = range_end - range_start + 1
                else:
                    try:
                        total = int(response_headers.get("Content-Length", ""))
                    except ValueError:
                        total = None
                    if offset:
                        with self.lock:
                            self._reset_partial_locked(job)
                    with self.lock:
                        job["totalBytes"] = total
                        job["etag"] = response_etag
                        job["lastModified"] = response_modified
                        job["rangeSupported"] = False
                        self._persist_locked()
                    write_offset = 0
                    expected_bytes = total
                mode = "r+b" if write_offset and part_path.exists() else "wb"
                with part_path.open(mode) as output:
                    part_path.chmod(0o600)
                    output.seek(write_offset)
                    received = 0
                    for chunk in response.iter_content(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        if cancelled.is_set() or self.request_queue.has_waiting_priority(1):
                            output.flush()
                            os.fsync(output.fileno())
                            preempted = not cancelled.is_set()
                            break
                        if expected_bytes is not None and received + len(chunk) > expected_bytes:
                            return "failed", "The provider sent more bytes than requested."
                        with self.lock:
                            if self._used_bytes_locked() + len(chunk) > self.max_bytes:
                                return "failed", "The download storage limit has been reached. Remove files or increase the limit."
                        if shutil.disk_usage(self.directory).free < len(chunk):
                            return "failed", "There is not enough free disk space to continue this download."
                        output.write(chunk)
                        received += len(chunk)
                        with self.lock:
                            job["bytesDownloaded"] = write_offset + received
                            job["updatedAt"] = time.time()
                            if received % (1024 * 1024) < len(chunk):
                                self._persist_locked()
                    output.flush()
                    os.fsync(output.fileno())
                if cancelled.is_set():
                    return "paused", ""
                if preempted:
                    return "yielded", ""
                if status == 206 and received != expected_bytes:
                    return "failed", "The provider ended the range before all expected bytes arrived."
                with self.lock:
                    size = part_path.stat().st_size
                    job["bytesDownloaded"] = size
                    total = job["totalBytes"]
                    self._persist_locked()
                if total is None or size == total:
                    if total is None:
                        with self.lock:
                            job["totalBytes"] = size
                    self._complete(key, part_path)
                    return "complete", ""
                if size > total:
                    return "failed", "The downloaded file exceeded the expected size."
            except requests.RequestException:
                return "failed", "The provider connection failed during download."
            except OSError:
                return "failed", "The download could not be written to local storage."
            finally:
                if response is not None:
                    response.close()
                self.request_queue.release(lease)
        return "paused", ""

    def _complete(self, key, part_path):
        digest = self._hash_file(part_path)
        with self.lock:
            job = self.jobs[key]
            total = job["totalBytes"]
            size = part_path.stat().st_size
            if total is not None and size != total:
                raise OSError("The completed download failed its size check.")
            complete_path = self._complete_path(job)
            os.replace(part_path, complete_path)
            complete_path.chmod(0o600)
            job["bytesDownloaded"] = size
            job["totalBytes"] = size
            job["sha256"] = digest
            self.verified.add(key)
            self._persist_locked()

    @staticmethod
    def _hash_file(path):
        digest = hashlib.sha256()
        with Path(path).open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _part_path(self, job):
        return self.part_directory / f"{job['id']}.part"

    def _complete_path(self, job):
        return self.complete_directory / f"{job['id']}.{job['extension']}"

    def _reset_partial_locked(self, job):
        self._part_path(job).unlink(missing_ok=True)
        job["bytesDownloaded"] = 0
        job["etag"] = ""
        job["lastModified"] = ""
        job["rangeSupported"] = False

    def _used_bytes_locked(self):
        return sum(path.stat().st_size for folder in (self.part_directory, self.complete_directory) for path in folder.iterdir() if path.is_file())

    def _delete_job_locked(self, download_id):
        job = self.jobs.pop(download_id, None)
        self.events.pop(download_id, None)
        self.urls.pop(download_id, None)
        if job:
            self._part_path(job).unlink(missing_ok=True)
            self._complete_path(job).unlink(missing_ok=True)
        self.remove_requested.discard(download_id)

    def _persist_locked(self):
        records = [{key: value for key, value in job.items() if key not in {"bytesDownloaded"}} for job in self.jobs.values()]
        descriptor, temporary = tempfile.mkstemp(prefix="downloads-", dir=self.directory)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump(records, output, ensure_ascii=False)
                output.write("\n")
            Path(temporary).replace(self.metadata_path)
            self.metadata_path.chmod(0o600)
        finally:
            Path(temporary).unlink(missing_ok=True)
