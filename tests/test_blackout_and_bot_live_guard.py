import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from nucosen import live, nucosen


class BlackoutAndBotLiveGuardTests(unittest.TestCase):
    def _config(self, blackouts=None, offset="9"):
        return {
            "RESERVE_TIMEZONE_OFFSET": offset,
            "RESERVE_BLACKOUTS": json.dumps(blackouts or []),
        }

    def test_is_blackout_time_uses_configured_timezone(self):
        cfg = self._config(
            blackouts=[{"start_date": "2026-12-04", "end_date": "2026-12-04"}],
            offset="9",
        )
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": cfg.get(key, default),
        ):
            # 2026-12-03 23:59 JST -> 14:59 UTC (not blackout)
            self.assertFalse(
                live.is_blackout_time(datetime(2026, 12, 3, 14, 59, tzinfo=timezone.utc))
            )
            # 2026-12-04 00:00 JST -> 2026-12-03 15:00 UTC (blackout!)
            self.assertTrue(
                live.is_blackout_time(datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc))
            )
            # 2026-12-05 00:00 JST -> 2026-12-04 15:00 UTC (not blackout)
            self.assertFalse(
                live.is_blackout_time(datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc))
            )

    def test_format_local_datetime_formats_jst_utc_and_none(self):
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": {"RESERVE_TIMEZONE_OFFSET": "9"}.get(key, default),
        ):
            self.assertEqual(live.format_local_datetime(None), "予定なし")
            self.assertEqual(
                live.format_local_datetime(datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)),
                "2026-12-05 00:00 JST",
            )
            self.assertEqual(
                live.format_local_datetime(datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)),
                "2026-12-04 00:00 JST",
            )

        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": {"RESERVE_TIMEZONE_OFFSET": "0"}.get(key, default),
        ):
            self.assertEqual(
                live.format_local_datetime(datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)),
                "2026-12-03 15:00 UTC",
            )

    def test_is_bot_managed_live_checks_description_marker(self):
        session = Mock()
        session.cookie = {"user_session": "tok"}

        bot_resp = Mock(status_code=200)
        bot_resp.json.return_value = {
            "data": {"description": "welcome<br />========== Powered by STSen =========="}
        }
        manual_resp = Mock(status_code=200)
        manual_resp.json.return_value = {"data": {"description": "通常の雑談・歌枠です"}}
        not_found_resp = Mock(status_code=404)

        with patch("nucosen.live.get", side_effect=[bot_resp, manual_resp, not_found_resp]):
            self.assertTrue(live.isBotManagedLive("lv1", session))
            self.assertFalse(live.isBotManagedLive("lv2", session))
            self.assertFalse(live.isBotManagedLive("lv3", session))

    def test_should_skip_live_frame_for_manual_and_blackout_frames(self):
        session = Mock()
        logger = Mock()

        with patch("nucosen.nucosen.live.isBotManagedLive", return_value=False):
            self.assertTrue(nucosen._should_skip_live_frame("lv351936137", session, logger))

        with (
            patch("nucosen.nucosen.live.isBotManagedLive", return_value=True),
            patch(
                "nucosen.nucosen.live.getStartTime",
                return_value=datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc),
            ),
            patch("nucosen.nucosen.live.is_blackout_time", return_value=True),
        ):
            self.assertTrue(nucosen._should_skip_live_frame("lv_blackout", session, logger))

        with (
            patch("nucosen.nucosen.live.isBotManagedLive", return_value=True),
            patch(
                "nucosen.nucosen.live.getStartTime",
                return_value=datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc),
            ),
            patch("nucosen.nucosen.live.is_blackout_time", return_value=False),
        ):
            self.assertFalse(nucosen._should_skip_live_frame("lv351936785", session, logger))

    def test_build_reservation_mismatch_message_uses_local_time_and_live_id(self):
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": {"RESERVE_TIMEZONE_OFFSET": "9"}.get(key, default),
        ):
            msg = nucosen._build_reservation_mismatch_message(
                "lv999",
                datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc),
            )
        self.assertIn("lv999", msg)
        self.assertIn("予定: 2026-12-05 00:00 JST", msg)
        self.assertIn("予約済み: 2026-12-04 00:00 JST", msg)


if __name__ == "__main__":
    unittest.main()
