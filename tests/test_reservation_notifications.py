import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from nucosen import live
from nucosen.nucosen import _notify_reserved_slots


def _make_response(status_code, json_data):
    resp = Mock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    return resp


class ReservationNotificationTests(unittest.TestCase):
    def test_reserved_slot_is_reported_in_operator_comment(self):
        session = Mock()
        logger = Mock()

        with patch("nucosen.nucosen.live.showMessage") as show_message:
            _notify_reserved_slots("lv100", ["lv123456789"], session, logger)

        show_message.assert_called_once_with(
            "lv100",
            "次の放送枠を予約しました: lv123456789",
            session,
        )

    def test_reserved_slot_skips_current_id_duplicates_and_empty_values(self):
        session = Mock()
        logger = Mock()

        with patch("nucosen.nucosen.live.showMessage") as show_message:
            _notify_reserved_slots(
                "lv100",
                ["lv100", "", None, "  ", "lv200", " lv200 ", "lv300"],
                session,
                logger,
            )

        self.assertEqual(show_message.call_count, 2)
        show_message.assert_any_call(
            "lv100", "次の放送枠を予約しました: lv200", session
        )
        show_message.assert_any_call(
            "lv100", "次の放送枠を予約しました: lv300", session
        )

    def test_notification_failure_does_not_escape_reservation_flow(self):
        session = Mock()
        logger = Mock()

        with patch(
            "nucosen.nucosen.live.showMessage", side_effect=RuntimeError("failed")
        ):
            _notify_reserved_slots(
                "lv100",
                ["lv123456789"],
                session,
                logger,
            )

        logger.error.assert_called_once()

    def test_extract_reserved_live_id_supports_known_response_shapes(self):
        cases = [
            ({"meta": {"status": 201}, "data": {"id": "lv111"}}, "lv111"),
            ({"meta": {"status": 201}, "data": {"programId": "lv222"}}, "lv222"),
            ({"meta": {"status": 201}, "data": {"nvid": "lv333"}}, "lv333"),
            (
                {"meta": {"status": 201}, "data": {"program": {"id": "lv444"}}},
                "lv444",
            ),
            (
                {
                    "meta": {"status": 201},
                    "data": {"watchPageUrl": "https://live.nicovideo.jp/watch/lv555"},
                },
                "lv555",
            ),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                resp = _make_response(201, payload)
                self.assertEqual(live._extract_reserved_live_id(resp), expected)

    def test_reserve_live_returns_id_from_response_without_calling_get_lives(self):
        session = Mock()
        start_time = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        resp = _make_response(201, {"meta": {"status": 201}, "data": {"id": "lv900"}})

        with patch("nucosen.live.generateLiveDict", return_value={}), patch(
            "nucosen.live.getNextReservationSlot", return_value=(start_time, 120)
        ), patch("nucosen.live.takeReservation", return_value=resp), patch(
            "nucosen.live.getLives"
        ) as get_lives:
            result = live.reserveLive("title", "co1", ["tag"], session)

        self.assertEqual(result, ["lv900"])
        get_lives.assert_not_called()

    def test_reserve_live_falls_back_to_get_lives_when_response_has_no_id(self):
        session = Mock()
        start_time = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        resp = _make_response(201, {"meta": {"status": 201}, "data": {}})

        with patch("nucosen.live.generateLiveDict", return_value={}), patch(
            "nucosen.live.getNextReservationSlot", return_value=(start_time, 120)
        ), patch("nucosen.live.takeReservation", return_value=resp), patch(
            "nucosen.live.getLives", return_value=("lv100", "lv901")
        ) as get_lives:
            result = live.reserveLive("title", "co1", ["tag"], session)

        self.assertEqual(result, ["lv901"])
        get_lives.assert_called_once_with(session)

    def test_reserve_live_to_get_over_maintenance_returns_reserved_ids(self):
        session = Mock()
        start_time = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        resp1 = _make_response(201, {"meta": {"status": 201}, "data": {"id": "lv701"}})
        resp2 = _make_response(201, {"meta": {"status": 201}, "data": {"nvid": "lv702"}})

        with patch(
            "nucosen.live.getStartTimeOfNextLive",
            side_effect=[
                start_time + timedelta_minutes(60),
                start_time + timedelta_minutes(180),
            ],
        ), patch("nucosen.live.parse_reserve_blackout_periods", return_value=[]), patch(
            "nucosen.live.takeReservation", side_effect=[resp1, resp2]
        ):
            result = live.reserveLiveToGetOverMaintenance({}, start_time, session)

        self.assertEqual(result, ["lv701", "lv702"])


def timedelta_minutes(minutes):
    from datetime import timedelta

    return timedelta(minutes=minutes)


if __name__ == "__main__":
    unittest.main()
