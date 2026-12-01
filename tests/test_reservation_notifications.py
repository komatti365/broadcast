import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from nucosen.nucosen import _notify_reserved_slots


class ReservationNotificationTests(unittest.TestCase):
    def test_reserved_slot_is_reported_in_operator_comment(self):
        start_time = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        session = Mock()
        logger = Mock()

        with patch("nucosen.nucosen.live.showMessage") as show_message:
            _notify_reserved_slots("live-id", [(start_time, 120)], session, logger)

        show_message.assert_called_once_with(
            "live-id",
            "放送枠を予約しました: 2026-12-01 15:00 UTC (放送時間 120分)",
            session,
        )

    def test_notification_failure_does_not_escape_reservation_flow(self):
        session = Mock()
        logger = Mock()

        with patch(
            "nucosen.nucosen.live.showMessage", side_effect=RuntimeError("failed")
        ):
            _notify_reserved_slots(
                "live-id",
                [(datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc), 120)],
                session,
                logger,
            )

        logger.error.assert_called_once()


if __name__ == "__main__":
    unittest.main()
