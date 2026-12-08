import unittest
import macstream
from ondemand import build_index, parse_episode


def item(identifier, name, category="Movies", stream_type="native"):
    return {
        "id": identifier,
        "name": name,
        "category": category,
        "logo": "",
        "url": f"https://provider.example/{identifier}.mp4?token=private",
        "streamType": stream_type,
    }


class OnDemandParsingTests(unittest.TestCase):
    def test_only_explicit_season_episode_markers_are_grouped(self):
        self.assertEqual(parse_episode("Red Dwarf (1988) S01 E02"), {"title": "Red Dwarf (1988)", "season": 1, "episode": 2})
        self.assertEqual(parse_episode("Red Dwarf S00E101 - Special"), {"title": "Red Dwarf", "season": 0, "episode": 101})
        self.assertIsNone(parse_episode("Posehn 25x2 - 2017"))
        self.assertIsNone(parse_episode("A movie with S01 E02 in a subtitle"))

    def test_index_keeps_ambiguous_titles_and_sorts_series_episodes_numerically(self):
        entries = [
            item(0, "Series S01E10"),
            item(1, "A Movie (2020)"),
            item(2, "Series S01E02"),
            item(3, "Mystery title"),
            item(4, "Live item S01E01", "Sports|Live"),
            item(5, "Divider", "▼▼▼ EVENTS ▼▼▼"),
            item(6, "Posehn 25x2 - 2017"),
        ]
        index = build_index(entries, macstream.SECTION_CATEGORY_RE)
        self.assertEqual(set(index), {"series"})
        self.assertEqual(len(index["series"]), 1)
        series = next(iter(index["series"].values()))
        self.assertEqual(series["title"], "Series")
        self.assertEqual([episode[1] for episode in series["episodes"]], [2, 10])
        self.assertEqual([episode[2]["id"] for episode in series["episodes"]], [2, 0])


class OnDemandApiTests(unittest.TestCase):
    def setUp(self):
        self.client = macstream.app.test_client()
        with macstream.state.lock:
            self.previous_items = macstream.state.items
            self.previous_config = macstream.state.config
            macstream.state.items = [
                item(0, "B Movie (2021)"),
                item(1, "Show (2020) S01E10"),
                item(2, "Show (2020) S01E02"),
                item(3, "A Movie (2019)", "Drama"),
                item(4, "Sports Live S01E01", "Sports|Live"),
            ]
            macstream.state.config = {**self.previous_config, "favorites": []}

    def tearDown(self):
        with macstream.state.lock:
            macstream.state.items = self.previous_items
            macstream.state.config = self.previous_config

    def test_series_and_episodes_are_paginated_without_disclosing_stream_urls(self):
        series = self.client.get("/api/library?view=series&limit=1&sort=year-desc")
        self.assertEqual(series.status_code, 200)
        self.assertEqual(series.json["total"], 1)
        show = series.json["items"][0]
        self.assertEqual(show["title"], "Show (2020)")
        self.assertEqual(show["year"], 2020)
        self.assertEqual(show["episodeCount"], 2)
        self.assertNotIn("url", show)

        episodes = self.client.get(f"/api/library?view=episodes&seriesKey={show['key']}")
        self.assertEqual(episodes.status_code, 200)
        self.assertEqual([entry["episode"] for entry in episodes.json["items"]], [2, 10])
        self.assertTrue(all("url" not in entry for entry in episodes.json["items"]))
        self.assertNotIn("token", episodes.get_data(as_text=True))

    def test_category_and_query_filters_apply_to_series_and_episodes(self):
        result = self.client.get("/api/library?view=series&category=Drama&q=Show")
        self.assertEqual(result.json["total"], 0)
        series = self.client.get("/api/library?view=series")
        key = series.json["items"][0]["key"]
        episodes = self.client.get(f"/api/library?view=episodes&seriesKey={key}&category=Drama")
        self.assertEqual(episodes.json["total"], 0)

    def test_invalid_views_and_missing_series_keys_are_rejected(self):
        self.assertEqual(self.client.get("/api/library?view=unknown").status_code, 400)
        self.assertEqual(self.client.get("/api/library?view=titles").status_code, 400)
        self.assertEqual(self.client.get("/api/library?view=episodes").status_code, 400)
        self.assertEqual(self.client.get("/api/library?view=episodes&seriesKey=" + "f" * 64).status_code, 404)


if __name__ == "__main__":
    unittest.main()
