import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from nucosen import db, live
from nucosen.nucosen import EventPickupCoordinator, _notify_reserved_slots


class PublicNotificationsTests(unittest.TestCase):
    def _make_db(self, monkeypatch_env: dict[str, str]) -> db.RestDbIo:
        env = {
            "QUEUE_URL": "http://127.0.0.1:8888/rest/queue",
            "REQUEST_URL": "http://127.0.0.1:8888/rest/requests",
            "DB_KEY": "test-key",
        }
        env.update(monkeypatch_env)
        with patch.dict(os.environ, env, clear=True):
            return db.RestDbIo()

    def test_bot_notifications_url_derivation_and_override(self):
        d1 = self._make_db({})
        self.assertEqual(
            d1._RestDbIo__botNotificationsUrl,
            "http://127.0.0.1:8888/rest/bot_notifications",
        )

        d2 = self._make_db({"BOT_NOTIFICATIONS_URL": "http://example.local/custom_notifs"})
        self.assertEqual(
            d2._RestDbIo__botNotificationsUrl,
            "http://example.local/custom_notifs",
        )

        d3 = self._make_db({"BOT_NOTIFICATIONS_URL": "disabled"})
        self.assertIsNone(d3._RestDbIo__botNotificationsUrl)
        self.assertFalse(d3.publishPublicNotification("videoinfo", "hello"))

    def test_publish_payload_404_disable_and_prune(self):
        database = self._make_db({})

        resp_404 = Mock()
        resp_404.status_code = 404
        with patch("nucosen.db.post", return_value=resp_404) as mock_post:
            self.assertFalse(database.publishPublicNotification("videoinfo", "msg", {"id": "sm1"}))
            # 2nd call is skipped without hitting HTTP because 404 disabled it
            self.assertFalse(database.publishPublicNotification("videoinfo", "msg2"))
        self.assertEqual(mock_post.call_count, 1)

        # Fresh instance: verify JSON payload and 20th-call pruning
        database2 = self._make_db({})
        resp_ok = Mock()
        resp_ok.status_code = 201
        resp_ok.json.return_value = {"_id": "250"}
        resp_ok.raise_for_status.return_value = None

        with patch("nucosen.db.post", return_value=resp_ok) as mock_post2, patch(
            "nucosen.db.delete"
        ) as mock_delete:
            for i in range(20):
                self.assertTrue(
                    database2.publishPublicNotification(
                        "videoinfo",
                        f"msg-{i}",
                        {"id": f"sm{i}"},
                    )
                )

        self.assertEqual(mock_post2.call_count, 20)
        first_json = mock_post2.call_args_list[0].kwargs["json"]
        self.assertEqual(first_json["eventType"], "videoinfo")
        self.assertEqual(first_json["message"], "msg-0")
        self.assertEqual(json.loads(first_json["payload"]), {"id": "sm0"})

        mock_delete.assert_called_once()
        delete_url = mock_delete.call_args.args[0]
        self.assertIn("_id", delete_url)
        self.assertIn("50", delete_url)

    def test_event_pickup_coordinator_coexists_with_webhook(self):
        coord = EventPickupCoordinator()
        active_event = live.EventPickupConfig(
            slot_key="2026-12-03_19:00",
            start_utc=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
            end_utc=datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc),
            tags=("VOCALOID",),
            exact_tags=(),
            probability=50,
            event_name="ボカロ祭り",
        )

        database = Mock()
        notify_discord = Mock()
        session = Mock()

        with patch("nucosen.nucosen.live.get_active_event_pickup", return_value=active_event), patch(
            "nucosen.nucosen.live.showMessage"
        ):
            coord.sync(
                live_id="lv100",
                session=session,
                database=database,
                config=None,
                notify_discord=notify_discord,
            )

        notify_discord.assert_called_once()
        database.publishPublicNotificationAsync.assert_called_once()
        event_type, msg, payload = database.publishPublicNotificationAsync.call_args.args
        self.assertEqual(event_type, "event_pickup")
        self.assertIn("ボカロ祭り", msg)
        self.assertEqual(payload["action"], "start")

        # Works without notify_discord (bot-only) or without database (standalone webhook)
        coord2 = EventPickupCoordinator()
        with patch("nucosen.nucosen.live.get_active_event_pickup", return_value=active_event), patch(
            "nucosen.nucosen.live.showMessage"
        ):
            coord2.sync(live_id="lv100", session=session, database=database, config=None, notify_discord=None)
        self.assertEqual(database.publishPublicNotificationAsync.call_count, 2)

        coord3 = EventPickupCoordinator()
        notify_only = Mock()
        with patch("nucosen.nucosen.live.get_active_event_pickup", return_value=active_event), patch(
            "nucosen.nucosen.live.showMessage"
        ):
            coord3.sync(live_id="lv100", session=session, database=None, config=None, notify_discord=notify_only)
        notify_only.assert_called_once()

    def test_notify_reserved_slots_backwards_compat_and_live_status_publish(self):
        session = Mock()
        logger = Mock()
        database = Mock()

        with patch("nucosen.nucosen.live.showMessage"):
            # Backwards compatible without database
            _notify_reserved_slots("lv100", ["lv200"], session, logger)
            # With database
            _notify_reserved_slots("lv100", ["lv300"], session, logger, database=database)

        database.publishPublicNotificationAsync.assert_called_once_with(
            "live_status",
            "次の放送枠を予約しました: lv300",
            {"action": "reserved", "live_id": "lv300", "current_live_id": "lv100"},
        )


if __name__ == "__main__":
    unittest.main()
