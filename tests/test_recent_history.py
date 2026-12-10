import hashlib
import unittest
from unittest.mock import patch

import macstream


class RecentHistoryApiTests(unittest.TestCase):
    def setUp(self):
        self.client = macstream.app.test_client()
        with macstream.state.lock:
            self.previous_items = macstream.state.items
            self.previous_config = macstream.state.config
            macstream.state.items = [{
                "id": 0,
                "name": "Test channel",
                "category": "Test",
                "logo": "",
                "url": "https://provider.example/channel.mp4?token=private",
                "streamType": "native",
            }]
            self.key = hashlib.sha256(macstream.state.items[0]["url"].encode("utf-8")).hexdigest()
            macstream.state.config = {**self.previous_config, "recently_played": [self.key]}

    def tearDown(self):
        with macstream.state.lock:
            macstream.state.items = self.previous_items
            macstream.state.config = self.previous_config

    def test_clearing_history_persists_empty_history(self):
        with patch.object(macstream, "save_config") as save_config:
            response = self.client.delete("/api/recently-played")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"cleared": True})
        self.assertEqual(macstream.state.config["recently_played"], [])
        save_config.assert_called_once_with(macstream.state.config)


if __name__ == "__main__":
    unittest.main()
