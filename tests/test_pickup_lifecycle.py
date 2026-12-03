import os
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from nucosen import nucosen
from nucosen.db import RestDbIo

JST = timezone(timedelta(hours=9))


def _make_response(status_code: int, json_data):
    resp = Mock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.raise_for_status.return_value = None
    return resp


def _make_env_config(env: dict[str, str]):
    def _config(key: str, default: str = "") -> str:
        return env.get(key, default)

    return _config


def _make_db_mock(env: dict[str, str]):
    database = Mock()
    database.getPickupQueueCount.return_value = 3

    def _publish_settings(updates: dict[str, str]):
        env.update({k: str(v) for k, v in updates.items()})

    database.publish_settings.side_effect = _publish_settings
    return database


class PickupLifecycleTests(unittest.TestCase):
    def test_auto_pickup_persists_across_frame_and_restart_and_stops_at_end_time(self):
        env = {
            "PICKUP_START_TIME": "19:00",
            "PICKUP_END_TIME": "21:00",
            "PICKUP_MODE_ACTIVE": "False",
        }
        config = _make_env_config(env)
        database = _make_db_mock(env)
        session = Mock()

        with patch.dict(os.environ, {}, clear=False):
            coord = nucosen.NewArrivalPickupCoordinator(config=config)
            start_now = datetime(2026, 12, 3, 18, 58, tzinfo=JST).astimezone(timezone.utc)
            with patch("nucosen.nucosen.live.showMessage") as show_msg:
                started = coord.try_start(
                    database=database,
                    config=config,
                    now_utc=start_now,
                    target_end_time=start_now + timedelta(minutes=5),
                    is_special=False,
                    active_event=None,
                    live_id="lv100",
                    session=session,
                )

            self.assertTrue(started)
            self.assertEqual(env["PICKUP_MODE_ACTIVE"], "True")
            state = nucosen.PickupAutoState.from_json(env[nucosen.PICKUP_AUTO_STATE_KEY])
            self.assertTrue(state.active)
            self.assertEqual(state.slot_key, "2026-12-03")
            self.assertEqual(state.slot_index, 0)
            show_msg.assert_called_once()

            # Simulate process restart / frame switch before end time (20:30 JST)
            restarted_coord = nucosen.NewArrivalPickupCoordinator(config=config)
            mid_now = datetime(2026, 12, 3, 20, 30, tzinfo=JST).astimezone(timezone.utc)
            with patch("nucosen.nucosen.live.showMessage") as show_msg:
                active = restarted_coord.sync(
                    database=database,
                    config=config,
                    now_utc=mid_now,
                    target_end_time=mid_now + timedelta(minutes=5),
                    live_id="lv101",
                    session=session,
                )
            self.assertTrue(active)
            database.restoreBackupQueue.assert_not_called()
            show_msg.assert_not_called()

            # Video expected to cross 21:00 JST triggers automatic stop in new frame
            near_end = datetime(2026, 12, 3, 20, 57, tzinfo=JST).astimezone(timezone.utc)
            with patch("nucosen.nucosen.live.showMessage") as show_msg:
                active = restarted_coord.sync(
                    database=database,
                    config=config,
                    now_utc=near_end,
                    target_end_time=near_end + timedelta(minutes=5),
                    live_id="lv101",
                    session=session,
                )

            self.assertFalse(active)
            self.assertEqual(env["PICKUP_MODE_ACTIVE"], "False")
            database.restoreBackupQueue.assert_called_once_with(clear_non_priority_if_empty=True)
            show_msg.assert_called_once()
            database.publishPublicNotificationAsync.assert_called()
            end_state = nucosen.PickupAutoState.from_json(env[nucosen.PICKUP_AUTO_STATE_KEY])
            self.assertFalse(end_state.active)
            self.assertEqual(end_state.last_started_slot_key, "2026-12-03")
            self.assertEqual(end_state.last_started_slot_index, 0)

    def test_restart_after_end_time_stops_offline_without_live_comment(self):
        end_utc = datetime(2026, 12, 3, 21, 0, tzinfo=JST).astimezone(timezone.utc)
        initial_state = nucosen.PickupAutoState(
            active=True,
            slot_key="2026-12-03",
            slot_index=0,
            end_at=end_utc,
            last_started_slot_key="2026-12-03",
            last_started_slot_index=0,
        )
        env = {
            "PICKUP_START_TIME": "19:00",
            "PICKUP_END_TIME": "21:00",
            "PICKUP_MODE_ACTIVE": "True",
            nucosen.PICKUP_AUTO_STATE_KEY: initial_state.to_json(),
        }
        config = _make_env_config(env)
        database = _make_db_mock(env)

        with patch.dict(os.environ, {}, clear=False):
            coord = nucosen.NewArrivalPickupCoordinator(config=config)
            after_end = datetime(2026, 12, 3, 21, 15, tzinfo=JST).astimezone(timezone.utc)
            with patch("nucosen.nucosen.live.showMessage") as show_msg:
                active = coord.sync(
                    database=database,
                    config=config,
                    now_utc=after_end,
                    live_id=None,
                    session=None,
                )

            self.assertFalse(active)
            self.assertEqual(env["PICKUP_MODE_ACTIVE"], "False")
            database.restoreBackupQueue.assert_called_once_with(clear_non_priority_if_empty=True)
            show_msg.assert_not_called()
            database.publishPublicNotificationAsync.assert_called_once()

    def test_manual_pickup_mode_without_auto_state_is_not_auto_stopped(self):
        env = {
            "PICKUP_START_TIME": "19:00",
            "PICKUP_END_TIME": "21:00",
            "PICKUP_MODE_ACTIVE": "True",
        }
        config = _make_env_config(env)
        database = _make_db_mock(env)

        with patch.dict(os.environ, {}, clear=False):
            coord = nucosen.NewArrivalPickupCoordinator(config=config)
            after_end = datetime(2026, 12, 3, 22, 0, tzinfo=JST).astimezone(timezone.utc)
            active = coord.sync(
                database=database,
                config=config,
                now_utc=after_end,
                target_end_time=after_end + timedelta(minutes=5),
                live_id="lv200",
                session=Mock(),
            )

        self.assertTrue(active)
        self.assertEqual(env["PICKUP_MODE_ACTIVE"], "True")
        database.restoreBackupQueue.assert_not_called()

    def test_manual_disable_restores_queue_and_suppresses_restart_in_same_slot(self):
        env = {
            "PICKUP_START_TIME": "19:00",
            "PICKUP_END_TIME": "21:00",
            "PICKUP_MODE_ACTIVE": "True",
        }
        config = _make_env_config(env)
        database = _make_db_mock(env)
        wake_event = threading.Event()
        during_slot = datetime(2026, 12, 3, 19, 30, tzinfo=JST).astimezone(timezone.utc)

        with patch.dict(os.environ, {}, clear=False):
            coord = nucosen.NewArrivalPickupCoordinator(config=config)
            # Admin switches PICKUP_MODE_ACTIVE to False
            env["PICKUP_MODE_ACTIVE"] = "False"
            active = coord.sync(
                database=database,
                config=config,
                now_utc=during_slot,
                live_id="lv201",
                session=Mock(),
                wake_preloader=wake_event,
            )

            self.assertFalse(active)
            database.restoreBackupQueue.assert_called_once_with(clear_non_priority_if_empty=True)
            self.assertTrue(wake_event.is_set())

            # Even after restart during the same slot, auto-start remains suppressed
            restarted_coord = nucosen.NewArrivalPickupCoordinator(config=config)
            started = restarted_coord.try_start(
                database=database,
                config=config,
                now_utc=during_slot + timedelta(minutes=5),
                target_end_time=during_slot + timedelta(minutes=10),
                is_special=False,
                active_event=None,
                live_id="lv201",
                session=Mock(),
            )
            self.assertFalse(started)
            database.backupCurrentQueue.assert_not_called()

    def test_dynamic_end_time_update_and_cross_midnight_and_removed_slot(self):
        # Cross-midnight slot 23:00 -> 01:00 started on 2026-12-03
        initial_state = nucosen.PickupAutoState(
            active=True,
            slot_key="2026-12-03",
            slot_index=0,
            end_at=datetime(2026, 12, 4, 1, 0, tzinfo=JST).astimezone(timezone.utc),
            last_started_slot_key="2026-12-03",
            last_started_slot_index=0,
        )
        env = {
            "PICKUP_START_TIME": "23:00",
            "PICKUP_END_TIME": "01:00",
            "PICKUP_MODE_ACTIVE": "True",
            nucosen.PICKUP_AUTO_STATE_KEY: initial_state.to_json(),
        }
        config = _make_env_config(env)
        database = _make_db_mock(env)

        with patch.dict(os.environ, {}, clear=False):
            coord = nucosen.NewArrivalPickupCoordinator(config=config)
            # Extend end time to 02:00 JST -> at 01:10 JST it must still continue
            env["PICKUP_END_TIME"] = "02:00"
            at_01_10 = datetime(2026, 12, 4, 1, 10, tzinfo=JST).astimezone(timezone.utc)
            self.assertTrue(
                coord.sync(
                    database=database,
                    config=config,
                    now_utc=at_01_10,
                    target_end_time=at_01_10 + timedelta(minutes=5),
                    live_id="lv300",
                    session=Mock(),
                )
            )

            # Pull end time earlier to 00:30 JST -> at 01:10 JST it stops immediately
            env["PICKUP_END_TIME"] = "00:30"
            self.assertFalse(
                coord.sync(
                    database=database,
                    config=config,
                    now_utc=at_01_10,
                    target_end_time=at_01_10 + timedelta(minutes=5),
                    live_id="lv300",
                    session=Mock(),
                )
            )
            self.assertEqual(env["PICKUP_MODE_ACTIVE"], "False")

            # Removing active slot from config also resolves to immediate end
            env["PICKUP_MODE_ACTIVE"] = "True"
            env[nucosen.PICKUP_AUTO_STATE_KEY] = initial_state.to_json()
            env["PICKUP_START_TIME"] = ""
            env["PICKUP_END_TIME"] = ""
            coord2 = nucosen.NewArrivalPickupCoordinator(config=config)
            self.assertFalse(
                coord2.sync(
                    database=database,
                    config=config,
                    now_utc=datetime(2026, 12, 3, 23, 30, tzinfo=JST).astimezone(timezone.utc),
                    live_id="lv300",
                    session=Mock(),
                )
            )

    def test_db_stop_failure_is_retried_and_reloader_ignores_stale_db_flag(self):
        end_utc = datetime(2026, 12, 3, 21, 0, tzinfo=JST).astimezone(timezone.utc)
        initial_state = nucosen.PickupAutoState(
            active=True,
            slot_key="2026-12-03",
            slot_index=0,
            end_at=end_utc,
            last_started_slot_key="2026-12-03",
            last_started_slot_index=0,
        )
        env = {
            "PICKUP_START_TIME": "19:00",
            "PICKUP_END_TIME": "21:00",
            "PICKUP_MODE_ACTIVE": "True",
            nucosen.PICKUP_AUTO_STATE_KEY: initial_state.to_json(),
        }
        config = _make_env_config(env)
        database = Mock()
        database.publish_settings.side_effect = [RuntimeError("DB timeout"), None]

        with patch.dict(os.environ, env, clear=False):
            coord = nucosen.NewArrivalPickupCoordinator(config=config)
            after_end = datetime(2026, 12, 3, 21, 5, tzinfo=JST).astimezone(timezone.utc)
            with patch("nucosen.nucosen.live.showMessage"):
                active = coord.sync(
                    database=database,
                    config=config,
                    now_utc=after_end,
                    live_id="lv400",
                    session=Mock(),
                )

            self.assertFalse(active)
            self.assertEqual(os.environ["PICKUP_MODE_ACTIVE"], "False")
            # Stale DB keys must be ignored by SettingsReloader while pending retry exists
            self.assertTrue(coord.should_ignore_db_setting("PICKUP_MODE_ACTIVE"))
            self.assertTrue(coord.should_ignore_db_setting(nucosen.PICKUP_AUTO_STATE_KEY))

            # Next flush succeeds and clears pending guard
            self.assertTrue(coord.flush_pending_db_stop(database))
            self.assertFalse(coord.should_ignore_db_setting("PICKUP_MODE_ACTIVE"))
            self.assertEqual(database.publish_settings.call_count, 2)

    def test_restore_backup_queue_preserves_priority_requests_and_clears_empty_backup(self):
        database = RestDbIo.__new__(RestDbIo)
        database._RestDbIo__queueUrl = "https://example.test/queue"
        database._RestDbIo__pickupQueueUrl = "https://example.test/pickup_queue"
        database._RestDbIo__backupQueueUrl = "https://example.test/backup_queue"
        database._RestDbIo__requestUrl = "https://example.test/requests"
        database._RestDbIo__header = {}

        # Case 1: backup_queue is empty, clear_non_priority_if_empty=True clears pickup items only
        with (
            patch("nucosen.db.get", side_effect=[
                _make_response(200, []),
                _make_response(200, [
                    {"_id": "p1", "videoId": "sm900", "priority": True},
                    {"_id": "n1", "videoId": "sm100", "priority": False},
                ]),
            ]),
            patch("nucosen.db.delete", return_value=_make_response(200, {})) as delete_mock,
            patch("nucosen.db.post") as post_mock,
        ):
            database.restoreBackupQueue(clear_non_priority_if_empty=True)

        self.assertEqual(delete_mock.call_count, 1)
        self.assertIn('["n1"]', delete_mock.call_args.args[0])
        post_mock.assert_not_called()

        # Case 2: backup_queue has items -> clears only non-priority queue items, preserves priority requests
        with (
            patch("nucosen.db.get", side_effect=[
                _make_response(200, [{"_id": "b1", "videoId": "sm200", "priority": False}]),
                _make_response(200, [
                    {"_id": "req1", "videoId": "sm999", "priority": True},
                    {"_id": "pick1", "videoId": "sm300", "priority": False},
                ]),
            ]),
            patch("nucosen.db.delete", return_value=_make_response(200, {})) as delete_mock,
            patch("nucosen.db.post", return_value=_make_response(201, [])) as post_mock,
        ):
            database.restoreBackupQueue(clear_non_priority_if_empty=True)

        self.assertEqual(delete_mock.call_count, 2)
        self.assertIn('["pick1"]', delete_mock.call_args_list[0].args[0])
        self.assertIn("backup_queue/*?q={}", delete_mock.call_args_list[1].args[0])
        post_mock.assert_called_once()
        self.assertEqual(post_mock.call_args.kwargs["json"][0]["videoId"], "sm200")

    def test_event_preemption_persists_inactive_auto_state_and_clears_queue(self):
        from nucosen import live

        active_state = nucosen.PickupAutoState(
            active=True,
            slot_key="2026-12-03",
            slot_index=0,
            end_at=datetime(2026, 12, 3, 21, 0, tzinfo=JST).astimezone(timezone.utc),
            last_started_slot_key="2026-12-03",
            last_started_slot_index=0,
        )
        env = {
            "PICKUP_START_TIME": "19:00",
            "PICKUP_END_TIME": "21:00",
            "PICKUP_MODE_ACTIVE": "True",
            nucosen.PICKUP_AUTO_STATE_KEY: active_state.to_json(),
        }
        config = _make_env_config(env)
        database = _make_db_mock(env)
        database.clearNonPriorityQueue.return_value = 2
        ep = live.EventPickupConfig(
            slot_key="2026-12-03T20:00",
            event_name="イベント",
            tags=("ボカコレ",),
            exact_tags=(),
            probability=70,
            start_utc=datetime(2026, 12, 3, 20, 0, tzinfo=JST).astimezone(timezone.utc),
            end_utc=datetime(2026, 12, 3, 22, 0, tzinfo=JST).astimezone(timezone.utc),
        )

        with (
            patch.dict(os.environ, env, clear=False),
            patch("nucosen.nucosen.live.get_active_event_pickup", return_value=ep),
            patch("nucosen.nucosen.live.showMessage"),
        ):
            pickup_coord = nucosen.NewArrivalPickupCoordinator(config=config)
            event_coord = nucosen.EventPickupCoordinator(pickup_coordinator=pickup_coord)
            active_event = event_coord.sync(
                live_id="lv500",
                session=Mock(),
                database=database,
                config=config,
                wake_preloader=threading.Event(),
            )

        self.assertEqual(active_event, ep)
        self.assertEqual(env["PICKUP_MODE_ACTIVE"], "False")
        database.restoreBackupQueue.assert_called_once_with(clear_non_priority_if_empty=True)
        persisted = nucosen.PickupAutoState.from_json(env[nucosen.PICKUP_AUTO_STATE_KEY])
        self.assertFalse(persisted.active)
        self.assertEqual(persisted.last_started_slot_key, "2026-12-03")
        self.assertEqual(persisted.last_started_slot_index, 0)


if __name__ == "__main__":
    unittest.main()
