import tempfile
import time
import unittest
from pathlib import Path

from playback import LiveBuffer


def packet(value):
    return bytes([0x47]) + bytes([value]) * 187


class LiveBufferTests(unittest.TestCase):
    def test_ring_expiration_keeps_the_newest_complete_transport_packets(self):
        with tempfile.TemporaryDirectory() as directory:
            buffer = LiveBuffer(directory, 188 * 3)
            expected = packet(2) + packet(3) + packet(4)
            buffer.append(packet(0) + packet(1))
            buffer.append(packet(2) + packet(3))
            buffer.append(packet(4))
            buffer.close()
            self.assertEqual(b"".join(buffer.read_from(0, chunk_size=188)), expected)
            buffer.dispose()
            self.assertFalse(buffer.path.exists())

    def test_status_exposes_a_rewind_window_and_stream_follows_new_data(self):
        with tempfile.TemporaryDirectory() as directory:
            buffer = LiveBuffer(directory, 188 * 10)
            buffer.append(packet(1))
            first_status = buffer.status()
            time.sleep(0.02)
            buffer.append(packet(2))
            latest_status = buffer.status()
            self.assertTrue(latest_status["ready"])
            self.assertGreater(latest_status["liveOffset"], first_status["liveOffset"])
            self.assertGreater(latest_status["availableSeconds"], 0)

            stream = buffer.read_from(0, chunk_size=188)
            self.assertEqual(next(stream), packet(1))
            self.assertEqual(next(stream), packet(2))
            buffer.close()
            self.assertEqual(list(stream), [])
            buffer.dispose()

    def test_buffer_files_are_owner_only_and_the_directory_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            buffer = LiveBuffer(directory, 188 * 2)
            self.assertEqual(buffer.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(directory).stat().st_mode & 0o777, 0o700)
            buffer.dispose()


if __name__ == "__main__":
    unittest.main()
