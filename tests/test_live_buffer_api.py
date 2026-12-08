import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

import macstream
from playback import LiveBuffer


class LiveBufferApiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is unavailable")
    def test_live_stream_is_transcoded_once_and_served_from_the_local_buffer(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "fixture.ts"
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=5", "-f", "lavfi", "-i", "sine=frequency=1000", "-t", "1", "-c:v", "mpeg2video", "-c:a", "mp2", "-f", "mpegts", "-y", str(fixture)],
                check=True,
                timeout=15,
            )
            source = fixture.read_bytes()
            upstream = type("FakeUpstream", (), {
                "status_code": 200,
                "headers": {"Content-Type": "video/mp2t"},
                "raise_for_status": lambda self: None,
                "iter_content": lambda self, chunk_size: (source[index:index + chunk_size] for index in range(0, len(source), chunk_size)),
                "close": lambda self: None,
            })()
            with macstream.state.lock:
                previous_items = macstream.state.items
                macstream.state.items = [{"id": 0, "name": "Local fixture", "category": "Fixture|Live", "logo": "", "url": "https://provider.example/live.ts", "streamType": "mpegts"}]
            client_id = uuid4().hex
            session_id = uuid4().hex
            macstream.playback_sessions.create(client_id, 0, session_id, 1)
            try:
                with patch("macstream.CONFIG_DIR", Path(directory)), patch("macstream.requests.get", return_value=upstream) as provider_request:
                    response = macstream.app.test_client().get(f"/api/stream/0?sessionId={session_id}")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["Content-Type"], "video/mp2t")
                    self.assertGreater(len(response.data), 0)
                    self.assertEqual(response.data[0], 0x47)
                    provider_request.assert_called_once()
                    self.assertEqual(macstream.upstream_request_queue.active_count(), 0)
            finally:
                macstream.playback_sessions.cancel(session_id, client_id)
                with macstream.state.lock:
                    macstream.state.items = previous_items

    def test_status_and_seek_stream_use_the_active_local_buffer_only(self):
        item_id = 912345
        client_id = uuid4().hex
        session_id = uuid4().hex
        session = macstream.playback_sessions.create(client_id, item_id, session_id, 1)
        with tempfile.TemporaryDirectory() as directory:
            tap = macstream.StreamTap(item_id, LiveBuffer(directory, 188 * 4))
            tap.session_id = session_id
            tap.live_buffer.append(bytes([0x47]) + bytes([3]) * 187)
            self.assertTrue(macstream.register_stream_tap(tap))
            tap.mark_ready()
            tap.live_buffer.close()
            try:
                with macstream.app.test_client() as client, patch("macstream.requests.get") as upstream_request:
                    status = client.get(f"/api/live-buffer/{item_id}?sessionId={session_id}")
                    stream = client.get(f"/api/live-buffer/{item_id}/stream?sessionId={session_id}&offset=0")
                    self.assertEqual(status.status_code, 200)
                    self.assertTrue(status.json["ready"])
                    self.assertEqual(stream.status_code, 200)
                    self.assertEqual(stream.headers["Content-Type"], "video/mp2t")
                    self.assertEqual(stream.data, bytes([0x47]) + bytes([3]) * 187)
                    upstream_request.assert_not_called()
            finally:
                macstream.playback_sessions.cancel(session_id, client_id)
                macstream.release_stream_tap(tap)
                tap.dispose()

    def test_live_buffer_budget_is_persisted_with_playback_settings(self):
        with macstream.state.lock:
            previous_config = macstream.state.config
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            try:
                with patch("macstream.CONFIG_DIR", Path(directory)), patch("macstream.CONFIG_FILE", config_path):
                    response = macstream.app.test_client().put("/api/settings", json={"maxConnections": 1, "liveBufferMb": 512})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json["liveBufferMb"], 512)
                    self.assertEqual(json.loads(config_path.read_text())["live_buffer_mb"], 512)
                    self.assertEqual(macstream.state.config["live_buffer_mb"], 512)
            finally:
                with macstream.state.lock:
                    macstream.state.config = previous_config
                    macstream.upstream_request_queue.set_limit(previous_config.get("max_connections", 1))

    def test_invalid_seek_position_is_rejected(self):
        item_id = 912346
        client_id = uuid4().hex
        session_id = uuid4().hex
        session = macstream.playback_sessions.create(client_id, item_id, session_id, 1)
        with tempfile.TemporaryDirectory() as directory:
            tap = macstream.StreamTap(item_id, LiveBuffer(directory, 188 * 4))
            tap.session_id = session_id
            tap.live_buffer.append(bytes([0x47]) + bytes([4]) * 187)
            self.assertTrue(macstream.register_stream_tap(tap))
            tap.mark_ready()
            try:
                response = macstream.app.test_client().get(f"/api/live-buffer/{item_id}/stream?sessionId={session_id}&offset=-1")
                self.assertEqual(response.status_code, 400)
            finally:
                macstream.playback_sessions.cancel(session_id, client_id)
                macstream.release_stream_tap(tap)
                tap.dispose()


if __name__ == "__main__":
    unittest.main()
