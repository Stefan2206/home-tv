import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.build_playlist import Channel, build, deduplicate, normalize, parse_m3u, render


class PlaylistTests(unittest.TestCase):
    def test_parser_preserves_epg_logo_and_directive(self):
        text = '#EXTM3U x-tvg-url="https://epg.example/guide.xml"\n#EXTINF:-1 tvg-id="A.de@HD" tvg-logo="https://img/a.png" group-title="Old",A HD (1080p)\n#EXTVLCOPT:http-referrer=https://example.test/\nhttps://stream.example/a.m3u8\n'
        channels, epg = parse_m3u(text)
        self.assertEqual(epg, ["https://epg.example/guide.xml"])
        self.assertEqual(channels[0].attrs["tvg-logo"], "https://img/a.png")
        self.assertEqual(channels[0].directives, ["#EXTVLCOPT:http-referrer=https://example.test/"])

    def test_resolution_preference(self):
        variants = [Channel("A (576p)", "https://x/sd", {"tvg-id": "A.de@SD"}),
                    Channel("A (720p)", "https://x/720", {"tvg-id": "A.de@HD"}),
                    Channel("A (1080p)", "https://x/1080", {"tvg-id": "A.de@HD"})]
        selected, removed = deduplicate(variants)
        self.assertEqual(selected[0].url, "https://x/1080")
        self.assertEqual(removed, 2)

    def test_normalize_keeps_favorites_exact(self):
        self.assertEqual(normalize("RTL (Germany) HD"), "rtl")
        self.assertNotEqual(normalize("RTL"), normalize("RTL Zwei"))

    def test_favorite_prefers_exact_tvg_id_over_foreign_name_collision(self):
        catalog = [
            Channel("NTV (Canada)", "https://x/ca", {"tvg-id": "NTVPlus.ca@SD"}),
            Channel("n-tv", "https://x/de", {"tvg-id": "ntv.de@SD"}),
        ]
        playlist, found, missing = render(catalog, [], [{"name": "n-tv", "tvg_ids": ["ntv.de"], "aliases": ["ntv"]}])
        favorite_section = playlist.split('group-title="All Channels A-Z"', 1)[0]
        self.assertIn("https://x/de", favorite_section)
        self.assertNotIn("https://x/ca", favorite_section)
        self.assertEqual(found, ["n-tv"])
        self.assertEqual(missing, [])

    def test_failure_retains_last_good_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "config.json"
            config.write_text(json.dumps({"sources": ["https://invalid.example/x"], "favorites": [], "minimum_channels": 1, "request_timeout_seconds": 1, "user_agent": "test"}))
            output = root / "home-tv.m3u"
            output.write_text("LAST GOOD\n")
            status = root / "status.json"
            with patch("src.build_playlist.fetch", side_effect=RuntimeError("network down")):
                result = build(config, output, status)
            self.assertEqual(result, 1)
            self.assertEqual(output.read_text(), "LAST GOOD\n")
            self.assertTrue(json.loads(status.read_text())["last_good_output_retained"])


if __name__ == "__main__":
    unittest.main()
