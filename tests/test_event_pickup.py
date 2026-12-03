import json
import os
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from nucosen import live, nucosen, personality
from nucosen.db import RestDbIo


class EventPickupLiveTests(unittest.TestCase):
    def _config(self, calendar_entries, blackout_periods=None):
        return {
            "RESERVE_TIMEZONE_OFFSET": "9",
            "RESERVE_MIN_LEAD_MINUTES": "0",
            "RESERVE_WEEKDAYS": "mon,tue,wed,thu,fri,sat,sun",
            "RESERVE_SLOTS": "19:00",
            "DURATION_OVERWRITE": "720",
            "RESERVE_CALENDAR": json.dumps(calendar_entries),
            "RESERVE_BLACKOUTS": json.dumps(blackout_periods or []),
        }

    def test_active_event_pickup_lifecycle_and_cross_midnight(self):
        entries = [
            {
                "date": "2026-12-03",
                "time": "23:00",
                "duration_minutes": 180,
                "event_pickup_enabled": True,
                "event_name": "深夜ボカコレ祭",
                "event_tags": ["ボカコレ2026", "VOCALOID"],
                "event_tags_exact": ["ボカコレ2026冬TOP100"],
                "event_probability": 80,
            }
        ]
        cfg = self._config(entries)
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": cfg.get(key, default),
        ):
            before = datetime(2026, 12, 3, 13, 59, tzinfo=timezone.utc)  # 22:59 JST
            during = datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)  # 12/04 00:30 JST
            at_end = datetime(2026, 12, 3, 17, 0, tzinfo=timezone.utc)   # 12/04 02:00 JST

            self.assertIsNone(live.get_active_event_pickup(now=before))
            active = live.get_active_event_pickup(now=during)
            self.assertIsNotNone(active)
            self.assertEqual(active.event_name, "深夜ボカコレ祭")
            self.assertEqual(active.tags, ("ボカコレ2026", "VOCALOID"))
            self.assertEqual(active.exact_tags, ("ボカコレ2026冬TOP100",))
            self.assertEqual(active.probability, 80)
            self.assertIsNone(live.get_active_event_pickup(now=at_end))

    def test_blackout_disables_active_event_pickup(self):
        entries = [
            {
                "date": "2026-12-03",
                "time": "20:00",
                "duration_minutes": 120,
                "event_pickup_enabled": True,
                "event_name": "休止日イベント",
                "event_tags": ["VOCALOID"],
                "event_probability": 75,
            }
        ]
        cfg = self._config(
            entries,
            blackout_periods=[{"start_date": "2026-12-03", "end_date": "2026-12-03"}],
        )
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": cfg.get(key, default),
        ):
            during = datetime(2026, 12, 3, 11, 30, tzinfo=timezone.utc)  # 20:30 JST
            self.assertIsNone(live.get_active_event_pickup(now=during))

    def test_event_pickup_without_tags_is_ignored(self):
        entries = [
            {
                "date": "2026-12-03",
                "time": "20:00",
                "duration_minutes": 120,
                "event_pickup_enabled": True,
                "event_name": "タグなし",
                "event_tags": [],
                "event_tags_exact": [],
            }
        ]
        cfg = self._config(entries)
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": cfg.get(key, default),
        ):
            during = datetime(2026, 12, 3, 11, 30, tzinfo=timezone.utc)
            self.assertIsNone(live.get_active_event_pickup(now=during))
            self.assertIn(
                datetime(2026, 12, 3).date(),
                live.parse_reserve_calendar(),
            )

    def test_apply_event_pickup_to_live_metadata_merges_title_and_tags(self):
        ep = live.EventPickupConfig(
            slot_key="2026-12-03T20:00",
            event_name="テスト祭",
            tags=("新タグ1", "existing"),
            exact_tags=("完全タグ1",),
            probability=70,
            start_utc=datetime(2026, 12, 3, 11, 0, tzinfo=timezone.utc),
            end_utc=datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc),
        )
        base_tags = [f"tag{i}" for i in range(8)] + ["EXISTING"]
        title, tags = live.apply_event_pickup_to_live_metadata(
            "通常放送", base_tags, ep, max_tags=10, max_title_length=100
        )
        self.assertEqual(title, "通常放送 【テスト祭】")
        self.assertEqual(len(tags), 10)
        self.assertIn("新タグ1", tags)
        self.assertNotIn("完全タグ1", tags)  # capped at 10

        # Does not duplicate marker if already present
        title2, _ = live.apply_event_pickup_to_live_metadata("通常放送 【テスト祭】", [], ep)
        self.assertEqual(title2, "通常放送 【テスト祭】")

    def test_reserve_live_applies_event_metadata_for_matching_slot(self):
        session = Mock()
        slot_start = datetime(2026, 12, 3, 11, 0, tzinfo=timezone.utc)
        ep = live.EventPickupConfig(
            slot_key="2026-12-03T20:00",
            event_name="イベントX",
            tags=("イベントタグ",),
            exact_tags=(),
            probability=80,
            start_utc=slot_start,
            end_utc=slot_start + timedelta(minutes=120),
        )
        resp = Mock()
        resp.json.return_value = {"meta": {"status": 201}, "data": {"id": "lv999"}}

        with (
            patch("nucosen.live.getNextReservationSlot", return_value=(slot_start, 120)),
            patch("nucosen.live.get_event_pickup_for_slot", return_value=ep),
            patch("nucosen.live.generateLiveDict", return_value={}) as gen_dict,
            patch("nucosen.live.takeReservation", return_value=resp),
        ):
            result = live.reserveLive("通常タイトル", "co1", ["通常タグ"], session)

        self.assertEqual(result, ["lv999"])
        gen_dict.assert_called_once_with(
            "通常タイトル 【イベントX】",
            "co1",
            ["通常タグ", "イベントタグ"],
        )


class EventPickupPersonalityTests(unittest.TestCase):
    def test_probability_routing_and_fallback(self):
        session = Mock()
        with (
            patch("nucosen.personality.randint", return_value=50),
            patch(
                "nucosen.personality.randomSelection",
                return_value=("sm100", "イベントタグ"),
            ) as rand_sel,
        ):
            vid, tag, is_event = personality.randomSelectionWithEventPickup(
                ["通常タグ"],
                session,
                {"ng"},
                {"cd"},
                categoryTags=["音楽"],
                genreTags=["VOCALOID"],
                exactTags=["通常完全"],
                ngTagsExact={"ng_exact"},
                eventTags=["イベントタグ"],
                eventExactTags=["イベント完全"],
                eventProbability=70,
            )

        self.assertEqual((vid, tag, is_event), ("sm100", "イベントタグ", True))
        rand_sel.assert_called_once_with(
            ["イベントタグ"],
            session,
            {"ng"},
            {"cd"},
            categoryTags=["音楽"],
            genreTags=["VOCALOID"],
            exactTags=["イベント完全"],
            ngTagsExact={"ng_exact"},
        )

        # Roll above probability -> normal tags
        with (
            patch("nucosen.personality.randint", return_value=85),
            patch(
                "nucosen.personality.randomSelection",
                return_value=("sm200", "通常タグ"),
            ) as rand_sel_normal,
        ):
            vid, tag, is_event = personality.randomSelectionWithEventPickup(
                ["通常タグ"],
                session,
                set(),
                eventTags=["イベントタグ"],
                eventProbability=70,
            )

        self.assertEqual((vid, tag, is_event), ("sm200", "通常タグ", False))
        self.assertEqual(rand_sel_normal.call_args.args[0], ["通常タグ"])

        # Event selection error -> fallback to normal tags
        with (
            patch("nucosen.personality.randint", return_value=10),
            patch(
                "nucosen.personality.randomSelection",
                side_effect=[personality.RetryRequested("empty"), ("sm300", "通常タグ")],
            ),
        ):
            vid, tag, is_event = personality.randomSelectionWithEventPickup(
                ["通常タグ"],
                session,
                set(),
                eventTags=["イベントタグ"],
                eventProbability=90,
            )

        self.assertEqual((vid, tag, is_event), ("sm300", "通常タグ", False))


class EventPickupDbTests(unittest.TestCase):
    def test_clear_non_priority_queue_preserves_priority_items(self):
        database = RestDbIo.__new__(RestDbIo)
        database._RestDbIo__queueUrl = "https://example.test/queue"
        database._RestDbIo__header = {"x-apikey": "test"}

        list_resp = Mock()
        list_resp.json.return_value = [
            {"_id": "req-1", "priority": True},
            {"_id": "auto-1", "priority": False},
            {"_id": "auto-2"},
        ]
        del_resp = Mock()

        with (
            patch("nucosen.db.get", return_value=list_resp),
            patch("nucosen.db.delete", return_value=del_resp) as delete_mock,
        ):
            removed = database.clearNonPriorityQueue()

        self.assertEqual(removed, 2)
        delete_mock.assert_called_once_with(
            'https://example.test/queue/*?q={"_id":{"$in":["auto-1", "auto-2"]}}',
            headers={"x-apikey": "test"},
            timeout=20,
        )

    def test_clear_non_priority_queue_skips_delete_when_only_priority_items(self):
        database = RestDbIo.__new__(RestDbIo)
        database._RestDbIo__queueUrl = "https://example.test/queue"
        database._RestDbIo__header = {}

        list_resp = Mock()
        list_resp.json.return_value = [{"_id": "req-1", "priority": True}]

        with (
            patch("nucosen.db.get", return_value=list_resp),
            patch("nucosen.db.delete") as delete_mock,
        ):
            removed = database.clearNonPriorityQueue()

        self.assertEqual(removed, 0)
        delete_mock.assert_not_called()


class EventPickupCoordinatorTests(unittest.TestCase):
    def test_merge_request_tags_allows_event_tags_as_or_condition(self):
        ep = live.EventPickupConfig(
            slot_key="2026-12-03T20:00",
            event_name="イベント",
            tags=("イベント部分", "通常部分"),
            exact_tags=("イベント完全",),
            probability=70,
            start_utc=datetime(2026, 12, 3, 11, 0, tzinfo=timezone.utc),
            end_utc=datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc),
        )
        partial, exact = nucosen._merge_request_tags(["通常部分"], ["通常完全"], ep)
        self.assertEqual(partial, ["通常部分", "イベント部分"])
        self.assertEqual(exact, ["通常完全", "イベント完全"])

    def test_coordinator_start_update_end_and_pickup_preemption(self):
        ep1 = live.EventPickupConfig(
            slot_key="2026-12-03T20:00",
            event_name="テストイベント",
            tags=("ボカコレ",),
            exact_tags=(),
            probability=70,
            start_utc=datetime(2026, 12, 3, 11, 0, tzinfo=timezone.utc),
            end_utc=datetime(2026, 12, 3, 13, 0, tzinfo=timezone.utc),
        )
        ep1_updated = live.EventPickupConfig(
            slot_key="2026-12-03T20:00",
            event_name="テストイベント",
            tags=("ボカコレ", "新タグ"),
            exact_tags=(),
            probability=85,
            start_utc=ep1.start_utc,
            end_utc=ep1.end_utc,
        )

        database = Mock()
        database.clearNonPriorityQueue.return_value = 3
        session = Mock()
        wake_event = threading.Event()
        discord_msgs = []
        env_state = {"PICKUP_MODE_ACTIVE": "True"}

        def fake_config(key, default=""):
            return env_state.get(key, default)

        coordinator = nucosen.EventPickupCoordinator()

        with (
            patch.dict(os.environ, {"PICKUP_MODE_ACTIVE": "True"}, clear=False),
            patch("nucosen.nucosen.live.showMessage") as show_msg,
            patch(
                "nucosen.nucosen.live.get_active_event_pickup",
                side_effect=[ep1, ep1_updated, None],
            ),
        ):
            # 1. Start while offline (live_id=None), preempting new-arrival pickup
            active = coordinator.sync(
                live_id=None,
                session=session,
                database=database,
                config=fake_config,
                wake_preloader=wake_event,
                notify_discord=discord_msgs.append,
            )
            self.assertEqual(active, ep1)
            database.restoreBackupQueue.assert_called_once()
            database.publish_settings.assert_called_once_with({"PICKUP_MODE_ACTIVE": "False"})
            self.assertEqual(os.environ["PICKUP_MODE_ACTIVE"], "False")
            database.clearNonPriorityQueue.assert_called_once()
            self.assertTrue(wake_event.is_set())
            self.assertEqual(len(discord_msgs), 1)
            self.assertIn("テストイベント", discord_msgs[0])
            show_msg.assert_not_called()

            # 2. Update settings while live -> flushes pending start message + clears queue
            wake_event.clear()
            env_state["PICKUP_MODE_ACTIVE"] = "False"
            active = coordinator.sync(
                live_id="lv123",
                session=session,
                database=database,
                config=fake_config,
                wake_preloader=wake_event,
                notify_discord=discord_msgs.append,
            )
            self.assertEqual(active, ep1_updated)
            self.assertEqual(database.clearNonPriorityQueue.call_count, 2)
            self.assertTrue(wake_event.is_set())
            self.assertEqual(len(discord_msgs), 2)
            self.assertEqual(show_msg.call_count, 1)
            self.assertIn("テストイベント", show_msg.call_args.args[1])

            # 3. End event while live -> clears queue and sends end notifications
            wake_event.clear()
            active = coordinator.sync(
                live_id="lv123",
                session=session,
                database=database,
                config=fake_config,
                wake_preloader=wake_event,
                notify_discord=discord_msgs.append,
            )
            self.assertIsNone(active)
            self.assertEqual(database.clearNonPriorityQueue.call_count, 3)
            self.assertTrue(wake_event.is_set())
            self.assertEqual(len(discord_msgs), 3)
            self.assertIn("終了", discord_msgs[2])
            self.assertEqual(show_msg.call_count, 2)
            self.assertIn("終了", show_msg.call_args_list[1].args[1])


if __name__ == "__main__":
    unittest.main()
