import hashlib
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from downloads import DownloadManager
from playback import UpstreamRequestQueue


class RangeFixture(BaseHTTPRequestHandler):
    payload = b""
    etag = '"fixture-v1"'
    send_validator = True
    requests = []

    def do_GET(self):
        self.__class__.requests.append((self.headers.get("Range", ""), self.headers.get("If-Range", "")))
        range_header = self.headers.get("Range", "")
        if range_header and self.headers.get("If-Range") not in {None, self.__class__.etag}:
            self.send_response(200)
            self.send_header("Content-Length", str(len(self.__class__.payload)))
            if self.__class__.send_validator:
                self.send_header("ETag", self.__class__.etag)
            self.end_headers()
            self.wfile.write(self.__class__.payload)
            return
        if range_header:
            start, end = (int(value) for value in range_header.removeprefix("bytes=").split("-"))
            if start >= len(self.__class__.payload):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(self.__class__.payload)}")
                self.end_headers()
                return
            end = min(end, len(self.__class__.payload) - 1)
            data = self.__class__.payload[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.__class__.payload)}")
            if self.__class__.send_validator:
                self.send_header("ETag", self.__class__.etag)
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.__class__.payload)))
        if self.__class__.send_validator:
            self.send_header("ETag", self.__class__.etag)
        self.end_headers()
        self.wfile.write(self.__class__.payload)

    def log_message(self, format, *args):
        return


class DownloadManagerTests(unittest.TestCase):
    def setUp(self):
        RangeFixture.payload = bytes((index * 19) % 251 for index in range(1024 * 1024))
        RangeFixture.etag = '"fixture-v1"'
        RangeFixture.send_validator = True
        RangeFixture.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), RangeFixture)
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/asset.mp4?token=private-fixture"
        self.item = {"name": "Fixture movie", "category": "Movies", "url": self.url}
        self.temp = TemporaryDirectory()
        self.directory = Path(self.temp.name) / "downloads"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)
        self.temp.cleanup()

    def make_manager(self, max_bytes=4 * 1024 * 1024, chunk_size=256 * 1024):
        manager = DownloadManager(self.directory, UpstreamRequestQueue(1), max_bytes, chunk_size=chunk_size)
        manager.update_catalog([self.item])
        return manager

    def wait_for_status(self, manager, download_id, expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            item = manager.get_item(download_id)
            if item and item["status"] == expected:
                return item
            time.sleep(0.01)
        self.fail(f"download did not reach {expected}: {manager.get_item(download_id)}")

    def test_download_completes_with_hash_and_keeps_provider_url_private(self):
        manager = self.make_manager()
        try:
            item = manager.enqueue(self.item)
            completed = self.wait_for_status(manager, item["id"], "complete")
            path = manager.complete_path(item["id"])
            self.assertEqual(path.read_bytes(), RangeFixture.payload)
            self.assertEqual(completed["sha256"], hashlib.sha256(RangeFixture.payload).hexdigest())
            self.assertTrue(completed["canPlay"])
            self.assertTrue(completed["canResume"])
            self.assertNotIn("private-fixture", json.dumps(manager.status()))
            self.assertNotIn(self.url, manager.metadata_path.read_text(encoding="utf-8"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(manager.directory.stat().st_mode & 0o777, 0o700)
        finally:
            manager.shutdown()

    def seed_partial_download(self, status):
        key = hashlib.sha256(self.url.encode("utf-8")).hexdigest()
        prefix = RangeFixture.payload[:131072]
        self.directory.joinpath("partial").mkdir(parents=True, mode=0o700, exist_ok=True)
        self.directory.joinpath("partial", f"{key}.part").write_bytes(prefix)
        self.directory.joinpath("downloads.json").write_text(json.dumps([{
            "id": key,
            "name": "Fixture movie",
            "category": "Movies",
            "extension": "mp4",
            "status": status,
            "totalBytes": len(RangeFixture.payload),
            "etag": RangeFixture.etag,
            "lastModified": "",
            "rangeSupported": True,
            "sha256": "",
            "error": "",
            "createdAt": time.time(),
            "updatedAt": time.time(),
        }]), encoding="utf-8")
        return key, prefix

    def test_restart_resumes_from_saved_range_and_validator(self):
        key, prefix = self.seed_partial_download("downloading")
        resumed = self.make_manager()
        try:
            self.wait_for_status(resumed, key, "complete")
            self.assertEqual(resumed.complete_path(key).read_bytes(), RangeFixture.payload)
            self.assertTrue(any(header == f"bytes={len(prefix)}-{len(prefix) + resumed.chunk_size - 1}" and validator == RangeFixture.etag for header, validator in RangeFixture.requests))
        finally:
            resumed.shutdown()

    def test_restart_preserves_manual_pause_without_partial_file(self):
        queue = UpstreamRequestQueue(1)
        blocker = queue.acquire(1, threading.Event(), "playback")
        manager = DownloadManager(self.directory, queue, 4 * 1024 * 1024)
        try:
            manager.update_catalog([self.item])
            key = manager.enqueue(self.item)["id"]
            self.wait_for_status(manager, key, "waiting")
            self.assertTrue(manager.pause(key))
        finally:
            manager.shutdown()
            queue.release(blocker)

        restarted = self.make_manager()
        try:
            paused = restarted.get_item(key)
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["bytesDownloaded"], 0)
            self.assertFalse((self.directory / "partial" / f"{key}.part").exists())
            self.assertEqual(RangeFixture.requests, [])
            self.assertTrue(restarted.resume(key))
            self.wait_for_status(restarted, key, "complete")
            self.assertEqual(restarted.complete_path(key).read_bytes(), RangeFixture.payload)
            self.assertEqual(RangeFixture.requests[0], (f"bytes=0-{restarted.chunk_size - 1}", ""))
        finally:
            restarted.shutdown()

    def test_restart_preserves_manual_pause_and_valid_partial(self):
        key, prefix = self.seed_partial_download("paused")
        restarted = self.make_manager()
        try:
            restarted.update_catalog([])
            restarted.update_catalog([self.item])
            paused = restarted.get_item(key)
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["bytesDownloaded"], len(prefix))
            self.assertEqual(RangeFixture.requests, [])
            self.assertTrue(restarted.resume(key))
            self.wait_for_status(restarted, key, "complete")
            self.assertEqual(restarted.complete_path(key).read_bytes(), RangeFixture.payload)
            self.assertEqual(RangeFixture.requests[0], (
                f"bytes={len(prefix)}-{len(prefix) + restarted.chunk_size - 1}", RangeFixture.etag
            ))
        finally:
            restarted.shutdown()

    def test_clean_shutdown_keeps_interrupted_download_eligible_to_resume(self):
        key, prefix = self.seed_partial_download("downloading")
        queue = UpstreamRequestQueue(1)
        blocker = queue.acquire(1, threading.Event(), "playback")
        manager = DownloadManager(self.directory, queue, 4 * 1024 * 1024)
        try:
            manager.update_catalog([self.item])
            self.wait_for_status(manager, key, "waiting")
        finally:
            manager.shutdown()
            queue.release(blocker)

        records = json.loads(manager.metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(records[0]["status"], "queued")
        restarted = self.make_manager()
        try:
            self.wait_for_status(restarted, key, "complete")
            self.assertEqual(restarted.complete_path(key).read_bytes(), RangeFixture.payload)
            self.assertEqual(RangeFixture.requests[0], (
                f"bytes={len(prefix)}-{len(prefix) + restarted.chunk_size - 1}", RangeFixture.etag
            ))
        finally:
            restarted.shutdown()

    def test_provider_error_during_cancellation_does_not_override_manual_pause(self):
        started = threading.Event()
        finish = threading.Event()

        def request_get(*args, **kwargs):
            started.set()
            finish.wait(3)
            raise OSError("fixture transport stopped")

        manager = DownloadManager(self.directory, UpstreamRequestQueue(1), 4 * 1024 * 1024, request_get=request_get)
        try:
            key = manager.enqueue(self.item)["id"]
            self.assertTrue(started.wait(2))
            self.assertTrue(manager.pause(key))
        finally:
            finish.set()
            manager.shutdown()
        self.assertEqual(manager.get_item(key)["status"], "paused")

    def test_missing_validator_falls_back_to_one_full_download_request(self):
        RangeFixture.send_validator = False
        manager = self.make_manager(chunk_size=128 * 1024)
        try:
            item = manager.enqueue(self.item)
            completed = self.wait_for_status(manager, item["id"], "complete")
            self.assertEqual(manager.complete_path(item["id"]).read_bytes(), RangeFixture.payload)
            self.assertFalse(completed["canResume"])
            self.assertTrue(RangeFixture.requests[0][0].startswith("bytes=0-"))
            self.assertEqual(RangeFixture.requests[1], ("", ""))
        finally:
            manager.shutdown()

    def test_changed_validator_restarts_instead_of_appending(self):
        key = hashlib.sha256(self.url.encode("utf-8")).hexdigest()
        prefix = b"old-content-prefix"
        self.directory.joinpath("partial").mkdir(parents=True, mode=0o700)
        self.directory.joinpath("complete").mkdir(mode=0o700)
        self.directory.joinpath("partial", f"{key}.part").write_bytes(prefix)
        self.directory.joinpath("downloads.json").write_text(json.dumps([{
            "id": key,
            "name": "Fixture movie",
            "category": "Movies",
            "extension": "mp4",
            "status": "queued",
            "totalBytes": len(RangeFixture.payload),
            "etag": '"older-version"',
            "lastModified": "",
            "rangeSupported": True,
            "sha256": "",
            "error": "",
            "createdAt": time.time(),
            "updatedAt": time.time(),
        }]), encoding="utf-8")
        manager = self.make_manager()
        try:
            self.wait_for_status(manager, key, "complete")
            self.assertEqual(manager.complete_path(key).read_bytes(), RangeFixture.payload)
            self.assertEqual(RangeFixture.requests[0][0], f"bytes={len(prefix)}-{len(prefix) + manager.chunk_size - 1}")
            self.assertEqual(RangeFixture.requests[0][1], '"older-version"')
        finally:
            manager.shutdown()

    def test_completed_download_survives_manager_restart(self):
        manager = self.make_manager()
        item = manager.enqueue(self.item)
        self.wait_for_status(manager, item["id"], "complete")
        manager.shutdown()
        restarted = self.make_manager()
        try:
            self.assertEqual(restarted.get_item(item["id"])["status"], "complete")
            self.assertEqual(restarted.complete_path(item["id"]).read_bytes(), RangeFixture.payload)
        finally:
            restarted.shutdown()

    def test_completed_file_integrity_is_checked_before_offline_playback(self):
        manager = self.make_manager()
        item = manager.enqueue(self.item)
        self.wait_for_status(manager, item["id"], "complete")
        path = manager.complete_path(item["id"])
        path.write_bytes(b"x" * path.stat().st_size)
        manager.shutdown()
        restarted = self.make_manager()
        try:
            self.assertIsNone(restarted.complete_path(item["id"]))
            failed = restarted.get_item(item["id"])
            self.assertEqual(failed["status"], "failed")
            self.assertIn("integrity", failed["error"])
        finally:
            restarted.shutdown()

    def test_download_waits_for_playback_slot_without_timing_out(self):
        class RecordingQueue(UpstreamRequestQueue):
            def __init__(self):
                super().__init__(1)
                self.timeouts = []

            def acquire(self, timeout, cancelled, key, priority=0):
                self.timeouts.append(timeout)
                return super().acquire(timeout, cancelled, key, priority)

        queue = RecordingQueue()
        blocker = queue.acquire(1, threading.Event(), "active")
        queue.timeouts.clear()
        manager = DownloadManager(self.directory, queue, 4 * 1024 * 1024, chunk_size=256 * 1024)
        manager.update_catalog([self.item])
        try:
            item = manager.enqueue(self.item)
            waiting = self.wait_for_status(manager, item["id"], "waiting")
            self.assertEqual(waiting["progress"], 0)
            self.assertIn(None, queue.timeouts)
            queue.release(blocker)
            self.wait_for_status(manager, item["id"], "complete")
        finally:
            queue.release(blocker)
            manager.shutdown()

    def test_pause_while_waiting_for_provider_slot_then_resume(self):
        queue = UpstreamRequestQueue(1)
        blocker = queue.acquire(1, threading.Event(), "active")
        manager = DownloadManager(self.directory, queue, 4 * 1024 * 1024, chunk_size=256 * 1024)
        manager.update_catalog([self.item])
        try:
            item = manager.enqueue(self.item)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with queue.condition:
                    waiting = bool(queue.waiters)
                if waiting:
                    break
                time.sleep(0.01)
            self.assertTrue(manager.pause(item["id"]))
            self.wait_for_status(manager, item["id"], "paused")
            queue.release(blocker)
            self.assertTrue(manager.resume(item["id"]))
            self.wait_for_status(manager, item["id"], "complete")
        finally:
            queue.release(blocker)
            manager.shutdown()

    def test_storage_limit_fails_clearly_without_publishing_partial_file(self):
        manager = self.make_manager(max_bytes=128)
        try:
            item = manager.enqueue(self.item)
            failed = self.wait_for_status(manager, item["id"], "failed")
            self.assertIn("storage limit", failed["error"])
            self.assertIsNone(manager.complete_path(item["id"]))
        finally:
            manager.shutdown()

    def test_priority_queue_places_interactive_playback_ahead_of_downloads(self):
        queue = UpstreamRequestQueue(1)
        blocker = queue.acquire(1, threading.Event(), "active")
        acquired = []
        low_ready = threading.Event()

        def acquire_download():
            low_ready.set()
            acquired.append(("download", queue.acquire(2, threading.Event(), "download", priority=1)))

        def acquire_playback():
            acquired.append(("playback", queue.acquire(2, threading.Event(), "playback")))

        low = threading.Thread(target=acquire_download)
        high = threading.Thread(target=acquire_playback)
        low.start()
        low_ready.wait(1)
        high.start()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with queue.condition:
                if len(queue.waiters) == 2:
                    break
            time.sleep(0.001)
        queue.release(blocker)
        low.join(2)
        high.join(2)
        self.assertEqual(acquired[0][0], "playback")
        for _, lease in acquired:
            if lease:
                queue.release(lease)


if __name__ == "__main__":
    unittest.main()
