import unittest

from scripts import build_playlist as playlist


class PlaylistTests(unittest.TestCase):
    def test_txt_parser_keeps_group_and_ignores_group_row(self):
        entries = playlist.parse_txt_playlist("频道分组,#genre#\n浙江少儿,https://example.org/live.m3u8\n")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["group"], "频道分组")
        self.assertEqual(entries[0]["name"], "浙江少儿")

    def test_channel_id_name_conflict_is_rejected(self):
        channels = [
            {"id": "CCTV1.cn", "name": "CCTV-1 综合", "aliases": ["CCTV1"]},
            {"id": "CCTV2.cn", "name": "CCTV-2 财经", "aliases": ["CCTV2"]},
        ]
        by_id = {channel["id"]: channel for channel in channels}
        aliases = {}
        for channel in channels:
            for value in [channel["id"], channel["name"], *channel["aliases"]]:
                aliases.setdefault(playlist.normalized_name(value), set()).add(channel["id"])
        found, reason = playlist.match_channel({"name": "CCTV1", "tvg_name": "CCTV1", "display": "CCTV1", "id": "CCTV2.cn"}, by_id, aliases)
        self.assertIsNone(found)
        self.assertEqual(reason, "channel_id_name_conflict")

    def test_http_and_https_same_endpoint_deduplicate(self):
        self.assertEqual(
            playlist.endpoint_key("http://example.org:8080/live.m3u8"),
            playlist.endpoint_key("https://example.org:8080/live.m3u8"),
        )

    def test_coverage_guard_rejects_large_drop(self):
        with self.assertRaisesRegex(ValueError, "coverage_drop_guard"):
            playlist.validate_coverage(58, 65, 55, 0.9)

    def test_fixed_video_is_excluded(self):
        self.assertTrue(playlist.is_obviously_non_live({"name": "CCTV-1", "display": "CCTV-1", "url": "https://example.org/test.mp4"}))


if __name__ == "__main__":
    unittest.main()
