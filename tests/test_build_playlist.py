import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_query_parameters_are_preserved_and_affect_deduplication(self):
        channel = {"allowed_hosts": []}
        url, reason, _ = playlist.inspect_url(
            "http://example.org/live.m3u8?fmt=ts2hls", channel, check_dns=False
        )
        self.assertIsNone(reason)
        self.assertEqual(url, "http://example.org/live.m3u8?fmt=ts2hls")
        self.assertNotEqual(
            playlist.endpoint_key(url),
            playlist.endpoint_key("http://example.org/live.m3u8?fmt=other"),
        )

    def test_sensitive_query_and_fragment_are_rejected(self):
        channel = {"allowed_hosts": []}
        self.assertEqual(
            playlist.inspect_url("https://example.org/live.m3u8?token=secret", channel, check_dns=False)[1],
            "sensitive_query_rejected",
        )
        self.assertEqual(
            playlist.inspect_url("https://example.org/live.m3u8#fragment", channel, check_dns=False)[1],
            "fragment_rejected",
        )

    def test_output_accepts_safe_query_parameter(self):
        channels = [{"id": "test", "name": "Test", "group": "Test"}]
        playlist_text = (
            '#EXTM3U\n#EXTINF:-1 tvg-id="test",Test\n'
            'http://example.org/live.m3u8?fmt=ts2hls\n'
        )
        self.assertEqual(playlist.validate_output(playlist_text, channels), {"test": 1})

    def test_coverage_guard_rejects_large_drop(self):
        with self.assertRaisesRegex(ValueError, "coverage_drop_guard"):
            playlist.validate_coverage(58, 65, 55, 0.9)

    def test_fixed_video_is_excluded(self):
        self.assertTrue(playlist.is_obviously_non_live({"name": "CCTV-1", "display": "CCTV-1", "url": "https://example.org/test.mp4"}))

    def test_runner_404_is_unverified_but_410_is_invalid(self):
        self.assertFalse(playlist.is_explicitly_invalid_probe("http_404"))
        self.assertTrue(playlist.is_explicitly_invalid_probe("http_410"))

    def test_reachable_new_line_can_replace_baseline_in_full_channel(self):
        candidates = [
            {"url": f"https://old{i}.example/live.m3u8", "baseline": True, "reachable": False, "resolution": 720, "secure": True, "source_priority": 100}
            for i in range(3)
        ]
        new_line = {"url": "https://new.example/live.m3u8", "baseline": False, "reachable": True, "resolution": 720, "secure": True, "source_priority": 40}
        selected = playlist.select_candidate_lines(candidates + [new_line], 3)
        self.assertIn(new_line, selected)
        self.assertEqual(len(selected), 3)

    def test_unverified_higher_resolution_candidate_can_compete(self):
        candidates = [
            {"url": f"https://old{i}.example/live.m3u8", "baseline": True, "reachable": False, "resolution": 720, "secure": True, "source_priority": 100}
            for i in range(3)
        ]
        new_line = {"url": "https://new.example/live.m3u8", "baseline": False, "reachable": False, "resolution": 1080, "secure": True, "source_priority": 40}
        selected = playlist.select_candidate_lines(candidates + [new_line], 3)
        self.assertIn(new_line, selected)

    def test_unverified_zhejiang_mobile_candidate_can_compete_with_baseline(self):
        candidates = [
            {"url": f"https://old{i}.example/live.m3u8", "channel": {"id": "ZJEconomy.cn"}, "sources": ["published-baseline"], "baseline": True, "reachable": False, "resolution": 1080, "secure": True, "source_priority": 100}
            for i in range(3)
        ]
        mobile = {
            "url": "http://hwltc.example/live.m3u8?fmt=ts2hls",
            "channel": {"id": "ZJEconomy.cn"}, "sources": ["xisohi-zhejiang-mobile"],
            "baseline": False, "reachable": False, "resolution": None, "secure": False,
            "source_priority": 44,
        }
        self.assertIn(mobile, playlist.select_candidate_lines(candidates + [mobile], 3))

    def test_zhejiang_mobile_priority_does_not_change_cctv_order(self):
        baseline = {"url": "https://old.example/live.m3u8", "channel": {"id": "CCTV1.cn"}, "sources": ["published-baseline"], "baseline": True, "reachable": False, "resolution": 1080, "secure": True, "source_priority": 100}
        mobile = {"url": "http://hwltc.example/live.m3u8?fmt=ts2hls", "channel": {"id": "CCTV1.cn"}, "sources": ["xisohi-zhejiang-mobile"], "baseline": False, "reachable": False, "resolution": None, "secure": False, "source_priority": 44}
        self.assertLess(playlist.candidate_selection_key(baseline), playlist.candidate_selection_key(mobile))

    def test_all_sources_failed_is_detected_for_publish_guard(self):
        self.assertTrue(playlist.all_sources_failed([{"id": "a", "failed": "tls"}, {"id": "b", "failed": "timeout"}]))
        self.assertFalse(playlist.all_sources_failed([{"id": "a", "fetched": 2}, {"id": "b", "failed": "tls"}]))

    def test_all_source_fetch_failures_leave_previous_playlist_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / "site").mkdir()
            channels = [{"id": "ZJEconomy.cn", "name": "浙江经济生活", "group": "浙江广电", "aliases": [], "allowed_hosts": []}]
            sources = {
                "max_lines_per_channel": 3,
                "request_timeout_seconds": 1,
                "probe_timeout_seconds": 1,
                "max_probes_total": 0,
                "max_probes_per_channel": 0,
                "minimum_covered_channels": 1,
                "minimum_coverage_ratio": 0.9,
                "required_channel_ids": [],
                "sources": [{"id": "source", "url": "https://source.example/list.m3u", "enabled": True, "output_eligible": True}],
            }
            (root / "config/channels.json").write_text(json.dumps({"channels": channels}), encoding="utf-8")
            (root / "config/sources.json").write_text(json.dumps(sources), encoding="utf-8")
            output = root / "site/channels.m3u"
            previous = '#EXTM3U\n#EXTINF:-1 tvg-id="ZJEconomy.cn",浙江经济生活\nhttps://old.example/live.m3u8\n'
            output.write_text(previous, encoding="utf-8")
            status = root / "site/status.txt"
            status.write_text("previous status\n", encoding="utf-8")
            with patch.object(playlist, "ROOT", root), patch.object(playlist, "fetch_text", side_effect=OSError("TLS failed")):
                with self.assertRaisesRegex(ValueError, "all_sources_failed"):
                    playlist.build(output, status)
            self.assertEqual(output.read_text(encoding="utf-8"), previous)
            self.assertEqual(status.read_text(encoding="utf-8"), "previous status\n")

    def test_source_publication_is_explicit(self):
        config = playlist.read_json(playlist.ROOT / "config/sources.json")
        self.assertTrue(all("output_eligible" in source for source in config["sources"]))
        eligibility = {source["id"]: source["output_eligible"] for source in config["sources"]}
        self.assertTrue(eligibility["vbskycn"])
        self.assertFalse(eligibility["maitel2020"])
        self.assertFalse(eligibility["free-tv-china"])
        self.assertFalse(eligibility["kimwang-collect-txt"])
        self.assertTrue(eligibility["xisohi-zhejiang-mobile"])
        self.assertFalse(eligibility["imdazui-zhejiang-mobile"])

    def test_zhejiang_mobile_sources_are_scoped_to_target_channels(self):
        source = {
            "output_eligible": True,
            "output_eligible_channel_ids": ["ZJEconomy.cn"],
            "probe_eligible": True,
            "probe_eligible_channel_ids": ["ZJEconomy.cn"],
        }
        self.assertTrue(playlist.source_flag_for_channel(source, "output_eligible", "ZJEconomy.cn"))
        self.assertFalse(playlist.source_flag_for_channel(source, "output_eligible", "CCTV1.cn"))
        self.assertTrue(playlist.source_flag_for_channel(source, "probe_eligible", "ZJEconomy.cn"))
        self.assertFalse(playlist.source_flag_for_channel(source, "probe_eligible", "CCTV1.cn"))


if __name__ == "__main__":
    unittest.main()
