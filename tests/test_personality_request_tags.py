import unittest
from unittest.mock import Mock, call

from nucosen.personality import filterRequestVideos, matchesRequestTags


class RequestTagTests(unittest.TestCase):
    def test_accepts_any_configured_partial_tag(self):
        self.assertTrue(
            matchesRequestTags(
                ["初音ミク", "SynthesizerV", "音楽"],
                ["VOCALOID", "SynthesizerV", "NEUTRINO"],
                [],
            )
        )

    def test_exact_tags_require_a_full_tag_match(self):
        self.assertTrue(
            matchesRequestTags(["VOCALOID", "音楽"], [], ["VOCALOID"])
        )
        self.assertFalse(
            matchesRequestTags(["VOCALOID楽曲"], [], ["VOCALOID"])
        )

    def test_rejects_videos_without_any_configured_tag(self):
        self.assertFalse(
            matchesRequestTags(
                ["初音ミク", "音楽"],
                ["VOCALOID", "SynthesizerV"],
                ["NEUTRINO"],
            )
        )

    def test_allows_requests_when_no_required_tags_are_configured(self):
        self.assertTrue(matchesRequestTags(["音楽"], [], []))

    def test_filters_unmatched_requests_before_queueing_and_keeps_order(self):
        video_tags = {
            "sm123": ["SynthesizerV", "音楽"],
            "sm456": ["歌ってみた"],
        }
        get_video_tags = Mock(side_effect=video_tags.__getitem__)

        matched, rejected = filterRequestVideos(
            ["sm123", "sm456", "sm123"],
            ["VOCALOID", "SynthesizerV"],
            [],
            get_video_tags,
        )

        self.assertEqual(matched, ["sm123"])
        self.assertEqual(rejected, ["sm456"])
        self.assertEqual(
            get_video_tags.call_args_list,
            [call("sm123"), call("sm456")],
        )


if __name__ == "__main__":
    unittest.main()
