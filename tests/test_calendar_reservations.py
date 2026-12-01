import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from nucosen.live import (
    NoReservationSlotError,
    getNextReservationSlot,
    shouldReserveNextLive,
)


class CalendarReservationTests(unittest.TestCase):
    def _config(self, calendar_entries, blackout_periods=None, slots="19:00"):
        return {
            "RESERVE_TIMEZONE_OFFSET": "9",
            "RESERVE_MIN_LEAD_MINUTES": "0",
            "RESERVE_WEEKDAYS": "mon,tue,wed,thu,fri,sat,sun",
            "RESERVE_SLOTS": slots,
            "DURATION_OVERWRITE": "720",
            "RESERVE_CALENDAR": json.dumps(calendar_entries),
            "RESERVE_BLACKOUTS": json.dumps(blackout_periods or []),
        }

    def _next_slot(self, now, calendar_entries, blackout_periods=None, slots="19:00"):
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": self._config(
                calendar_entries, blackout_periods, slots
            ).get(key, default),
        ):
            return getNextReservationSlot(now=now)

    def test_calendar_entry_overrides_weekly_slot_and_duration(self):
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

        start, duration = self._next_slot(
            now,
            [{"date": "2026-12-01", "time": "20:00", "duration_minutes": 90}],
        )

        self.assertEqual(start, datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc))
        self.assertEqual(duration, 90)

    def test_calendar_entry_uses_its_custom_start_and_duration(self):
        now = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)

        start, duration = self._next_slot(
            now,
            [{"date": "2026-12-01", "time": "18:30", "duration_minutes": 60}],
        )

        self.assertEqual(start, datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc))
        self.assertEqual(duration, 60)

    def test_calendar_date_suppresses_weekly_slots_even_if_its_events_passed(self):
        now = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)

        start, duration = self._next_slot(
            now,
            [{"date": "2026-12-01", "time": "12:00", "duration_minutes": 60}],
        )

        self.assertEqual(start, datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(duration, 720)

    def test_unregistered_dates_continue_to_use_weekly_schedule(self):
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

        start, duration = self._next_slot(now, [])

        self.assertEqual(start, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(duration, 720)

    def test_blackout_period_skips_all_reservations_inclusive_of_end_date(self):
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        blackout_periods = [
            {"start_date": "2026-12-01", "end_date": "2026-12-02"}
        ]

        start, duration = self._next_slot(now, [], blackout_periods)

        self.assertEqual(start, datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(duration, 720)

    def test_blackout_period_overrides_calendar_entry(self):
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        calendar_entries = [
            {"date": "2026-12-01", "time": "20:00", "duration_minutes": 90}
        ]
        blackout_periods = [
            {"start_date": "2026-12-01", "end_date": "2026-12-01"}
        ]

        start, _ = self._next_slot(now, calendar_entries, blackout_periods)

        self.assertEqual(start, datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc))

    def test_reservation_trigger_is_ten_minutes_before_current_end(self):
        current_end = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)

        self.assertFalse(
            shouldReserveNextLive(
                current_end,
                now=current_end - timedelta(minutes=10, seconds=1),
            )
        )
        self.assertTrue(
            shouldReserveNextLive(
                current_end,
                now=current_end - timedelta(minutes=10),
            )
        )

    def test_no_reservation_slot_is_returned_when_all_horizon_dates_are_blackouts(self):
        config = self._config(
            [],
            blackout_periods=[
                {"start_date": "2026-01-01", "end_date": "2028-01-01"}
            ],
        )
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": config.get(key, default),
        ):
            with self.assertRaises(NoReservationSlotError):
                getNextReservationSlot(now=now)

    def test_next_upcoming_weekly_slot_is_selected_from_multiple_daily_slots(self):
        start, duration = self._next_slot(
            datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            [],
            slots="12:00,20:00",
        )

        self.assertEqual(start, datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc))
        self.assertEqual(duration, 720)

    def test_multiple_weekly_slots_roll_over_to_next_day(self):
        start, _ = self._next_slot(
            datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
            [],
            slots="12:00,20:00",
        )

        self.assertEqual(start, datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc))

    def test_next_upcoming_calendar_slot_is_selected_from_multiple_daily_entries(self):
        now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
        entries = [
            {"date": "2026-12-01", "time": "12:00", "duration_minutes": 60},
            {"date": "2026-12-01", "time": "20:00", "duration_minutes": 90},
        ]

        start, duration = self._next_slot(now, entries)

        self.assertEqual(start, datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc))
        self.assertEqual(duration, 90)


if __name__ == "__main__":
    unittest.main()
