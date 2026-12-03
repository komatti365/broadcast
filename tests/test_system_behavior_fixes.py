import os
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from requests.exceptions import HTTPError

from nucosen import comment_listener, live, nucosen, personality, quote, sessionCookie
from nucosen.db import RestDbIo


def _make_response(status_code, json_data=None, text=""):
    resp = Mock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("not json")
    if status_code >= 400:
        resp.raise_for_status.side_effect = HTTPError(f"HTTP {status_code}", response=resp)
    return resp


class QuoteFixesTests(unittest.TestCase):
    def test_get_video_info_respects_use_old_video_api_and_legacy_fallback(self):
        session = Mock()
        session.cookie = {"user_session": "dummy"}
        old_api_resp = _make_response(
            200,
            {"data": {"id": "sm1", "title": "Title", "length": 120, "quotable": True}},
        )

        with (
            patch.object(
                quote,
                "config",
                side_effect=lambda k, default="": "1" if k == "USE_OLD_VIDEO_API" else default,
            ),
            patch("nucosen.quote.nicovideo_delay"),
            patch("nucosen.quote.get", return_value=old_api_resp) as get_mock,
            patch("nucosen.quote.checkNgTag", return_value=True),
        ):
            quotable, length, _ = quote.getVideoInfo("sm1", session, set())

        self.assertTrue(quotable)
        self.assertEqual(length, timedelta(seconds=120))
        self.assertEqual(get_mock.call_count, 1)

        with (
            patch.object(
                quote,
                "config",
                side_effect=lambda k, default="": "1" if k == "USE_OLD_VINFO_API" else default,
            ),
            patch("nucosen.quote.nicovideo_delay"),
            patch("nucosen.quote.get", return_value=old_api_resp) as get_mock_fallback,
            patch("nucosen.quote.checkNgTag", return_value=True),
        ):
            quotable2, _, _ = quote.getVideoInfo("sm1", session, set())

        self.assertTrue(quotable2)
        self.assertEqual(get_mock_fallback.call_count, 1)

    def test_nicovideo_delay_reads_current_setting_dynamically(self):
        with (
            patch("nucosen.quote.floatConfig", side_effect=[0.0, 2.0]),
            patch("nucosen.quote.uniform", return_value=1.0),
            patch("nucosen.quote.sleep") as sleep_mock,
        ):
            quote.nicovideo_delay()
            sleep_mock.assert_not_called()
            quote.nicovideo_delay()
            sleep_mock.assert_called_once_with(2.0)

    def test_once_skips_redundant_get_video_info_when_known_length_provided(self):
        session = Mock()
        session.cookie = {"user_session": "dummy"}
        post_resp = _make_response(201, {})
        known = timedelta(seconds=95)

        with (
            patch("nucosen.quote.stop"),
            patch("nucosen.quote.sleep"),
            patch("nucosen.quote.nicovideo_delay"),
            patch("nucosen.quote.post", return_value=post_resp),
            patch("nucosen.quote.getVideoInfo") as get_info_mock,
        ):
            result = quote.once("lv100", "sm1", session, known_length=known)

        self.assertEqual(result, known)
        get_info_mock.assert_not_called()

    def test_has_ng_tag_detects_partial_and_exact_matches(self):
        self.assertTrue(quote.hasNgTag(["VOCALOID", "テスト曲"], {"テスト"}, set()))
        self.assertTrue(quote.hasNgTag(["VOCALOID", "NG完全"], set(), {"NG完全"}))
        self.assertFalse(quote.hasNgTag(["VOCALOID", "NG完全でない"], set(), {"NG完全"}))


class PersonalityFixesTests(unittest.TestCase):
    def test_random_selection_raises_retry_requested_on_503(self):
        session = Mock()
        resp_503 = _make_response(503)

        with (
            patch.object(personality, "config", side_effect=lambda k, default="": default),
            patch("nucosen.personality.nicovideo_delay"),
            patch("nucosen.personality.get", return_value=resp_503),
        ):
            with self.assertRaises(personality.RetryRequested):
                personality.randomSelection.__wrapped__(["VOCALOID"], session, set())

    def test_random_selection_trims_ng_video_ids_and_handles_empty_duration(self):
        session = Mock()
        resp_ok = _make_response(
            200,
            {"meta": {"totalCount": 2}, "data": [{"contentId": "sm1"}, {"contentId": "sm2"}]},
        )

        def fake_config(key, default=""):
            mapping = {
                "MIN_ALLOWABLE_DURATION": "",
                "MAX_ALLOWABLE_DURATION": " ",
                "NG_VIDEO_IDS": " sm1 , ",
            }
            return mapping.get(key, default)

        with (
            patch.object(personality, "config", side_effect=fake_config),
            patch("nucosen.personality.nicovideo_delay"),
            patch("nucosen.personality.get", return_value=resp_ok),
            patch(
                "nucosen.personality.quote.getVideoInfo",
                return_value=(True, timedelta(seconds=60), "t / sm2"),
            ),
        ):
            winner, _ = personality.randomSelection.__wrapped__(["VOCALOID"], session, set())

        self.assertEqual(winner, "sm2")


class DbFixesTests(unittest.TestCase):
    def _make_db(self):
        database = RestDbIo.__new__(RestDbIo)
        database._RestDbIo__queueUrl = "https://example.test/queue"
        database._RestDbIo__pickupQueueUrl = "https://example.test/pickup_queue"
        database._RestDbIo__backupQueueUrl = "https://example.test/backup_queue"
        database._RestDbIo__requestUrl = "https://example.test/requests"
        database._RestDbIo__header = {}
        return database

    def test_restore_backup_queue_does_not_wipe_queue_when_backup_is_empty(self):
        database = self._make_db()
        backup_resp = _make_response(200, [])

        with (
            patch("nucosen.db.get", return_value=backup_resp),
            patch("nucosen.db.delete") as delete_mock,
            patch("nucosen.db.post") as post_mock,
        ):
            database.restoreBackupQueue()

        delete_mock.assert_not_called()
        post_mock.assert_not_called()

    def test_backup_and_restore_preserve_is_request_and_tags_validated(self):
        database = self._make_db()
        queue_items = [
            {
                "_id": "1",
                "videoId": "sm123",
                "priority": True,
                "isRequest": True,
                "tagsValidated": True,
                "title": "Song",
            }
        ]
        del_resp = _make_response(200, {})
        get_queue_resp = _make_response(200, queue_items)
        post_resp = _make_response(201, [])

        with (
            patch("nucosen.db.delete", return_value=del_resp),
            patch("nucosen.db.get", return_value=get_queue_resp),
            patch("nucosen.db.post", return_value=post_resp) as post_backup,
        ):
            database.backupCurrentQueue()

        posted_backup = post_backup.call_args.kwargs["json"]
        self.assertEqual(posted_backup[0]["isRequest"], True)
        self.assertEqual(posted_backup[0]["tagsValidated"], True)

        with (
            patch("nucosen.db.get", return_value=get_queue_resp),
            patch("nucosen.db.delete", return_value=del_resp),
            patch("nucosen.db.post", return_value=post_resp) as post_restore,
        ):
            database.restoreBackupQueue()

        restored_queue = post_restore.call_args.kwargs["json"]
        self.assertEqual(restored_queue[0]["isRequest"], True)
        self.assertEqual(restored_queue[0]["tagsValidated"], True)

    def test_priority_enqueue_passes_request_flags_when_specified(self):
        database = self._make_db()
        post_resp = _make_response(201, {})

        with (
            patch("nucosen.quote.getThumbInfo", side_effect=RuntimeError("skip")),
            patch("nucosen.db.post", return_value=post_resp) as post_mock,
        ):
            database.priorityEnqueue("sm123", is_request=True, tags_validated=True)

        payload = post_mock.call_args.kwargs["json"]
        self.assertEqual(
            payload,
            {"videoId": "sm123", "priority": True, "isRequest": True, "tagsValidated": True},
        )

    def test_derived_queue_urls_only_replace_trailing_queue_segment(self):
        cfg = {
            "QUEUE_URL": "https://queue.example.test/rest/queue",
            "REQUEST_URL": "https://queue.example.test/rest/requests",
            "DB_KEY": "secret",
        }
        with patch("nucosen.db.AutoConfig") as auto_cfg:
            auto_cfg.return_value.side_effect = lambda k, default=None: cfg.get(k, default)
            database = RestDbIo()

        self.assertEqual(
            database._RestDbIo__pickupQueueUrl,
            "https://queue.example.test/rest/pickup_queue",
        )
        self.assertEqual(
            database._RestDbIo__backupQueueUrl,
            "https://queue.example.test/rest/backup_queue",
        )


class LiveFixesTests(unittest.TestCase):
    def test_maintenance_overrun_caps_duration_by_default_duration(self):
        session = Mock()
        start_time = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        overlap_resp = _make_response(400, {"meta": {"status": 400, "errorCode": "OVERLAP_MAINTENANCE"}})
        ok_resp = _make_response(201, {"meta": {"status": 201}, "data": {"id": "lv801"}})
        recorded_durations = []

        def fake_take(live_dict, st, dur, sess):
            recorded_durations.append((st, dur))
            if st == start_time and dur == 120:
                return overlap_resp
            if st == start_time and dur == 90:
                return ok_resp
            return ok_resp

        with (
            patch("nucosen.live.getStartTimeOfNextLive", side_effect=live.NoReservationSlotError()),
            patch("nucosen.live.parse_reserve_blackout_periods", return_value=[]),
            patch("nucosen.live.takeReservation", side_effect=fake_take),
        ):
            ids = live.reserveLiveToGetOverMaintenance(
                {}, start_time, session, default_duration=120
            )

        self.assertEqual(ids, ["lv801"])
        self.assertTrue(all(dur <= 120 and dur >= 30 for _, dur in recorded_durations))

    def test_maintenance_skips_sub_30_minute_segments(self):
        session = Mock()
        start_time = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)

        with (
            patch("nucosen.live.getStartTimeOfNextLive", side_effect=live.NoReservationSlotError()),
            patch("nucosen.live.parse_reserve_blackout_periods", return_value=[]),
            patch("nucosen.live.takeReservation") as take_mock,
        ):
            ids = live.reserveLiveToGetOverMaintenance(
                {}, start_time, session, default_duration=25
            )

        self.assertEqual(ids, [])
        take_mock.assert_not_called()

    def test_take_reservation_raises_http_error_on_502_html_and_auth_error_on_401(self):
        session = Mock()
        session.getSessionString.return_value = "sess"
        session.login.side_effect = sessionCookie.AuthenticationError("expired")

        html_502 = _make_response(502, json_data=None, text="<html>Bad Gateway</html>")
        with (
            patch("nucosen.live.post", return_value=html_502),
            patch("time.sleep"),
        ):
            with self.assertRaises(HTTPError):
                live.takeReservation({}, datetime.now(timezone.utc), 60, session)

        resp_401 = _make_response(401, {"meta": {"status": 401}})
        with patch("nucosen.live.post", return_value=resp_401):
            with self.assertRaises(sessionCookie.AuthenticationError):
                live.takeReservation({}, datetime.now(timezone.utc), 60, session)

    def test_generate_live_dict_strips_and_deduplicates_tags(self):
        with patch("nucosen.live._get_conf", side_effect=lambda k, default="": default):
            live_dict = live.generateLiveDict("Title", "co123", [" VOCALOID ", "", "  ", "VOCALOID", "音楽"])

        self.assertEqual(
            live_dict["tags"],
            [{"label": "VOCALOID", "isLocked": True}, {"label": "音楽", "isLocked": True}],
        )


class CommentListenerFixesTests(unittest.TestCase):
    def test_segment_listener_continues_when_following_at_is_none(self):
        stop_event = threading.Event()
        session = Mock()
        session.cookie = []

        resp_empty = Mock()
        resp_empty.__enter__ = Mock(return_value=resp_empty)
        resp_empty.__exit__ = Mock(return_value=False)
        resp_empty.raise_for_status = Mock()
        resp_empty.iter_content.return_value = []

        call_count = 0

        def fake_get(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                stop_event.set()
            return resp_empty

        with (
            patch("requests.get", side_effect=fake_get),
            patch.object(stop_event, "wait", return_value=False),
        ):
            comment_listener._listen_comment_segments(
                "https://example.test/view",
                "lv123",
                session,
                stop_event,
                0.0,
                Mock(),
                Mock(),
                set(),
                threading.Lock(),
            )

        self.assertGreaterEqual(call_count, 2)

    def test_websocket_disconnect_resets_websocket_url(self):
        stop_event = threading.Event()
        session = Mock()
        session.cookie = []

        ws1 = Mock()
        ws1.recv.side_effect = ['{"type":"disconnect","data":{"reason":"INTERNAL_ERROR"}}']
        ws2 = Mock()
        ws2.recv.side_effect = ['{"type":"disconnect","data":{"reason":"END_PROGRAM"}}']

        with (
            patch(
                "nucosen.comment_listener._get_live_info",
                side_effect=[{"id": 1}, {"id": 2}],
            ) as get_info_mock,
            patch(
                "nucosen.comment_listener._watch_websocket_url",
                side_effect=["wss://example.test/ws1", "wss://example.test/ws2"],
            ),
            patch("websocket.create_connection", side_effect=[ws1, ws2]) as ws_connect,
            patch.object(stop_event, "wait", return_value=False),
        ):
            comment_listener._run_live_listener(
                "lv123", session, Mock(), stop_event, Mock()
            )

        self.assertEqual(get_info_mock.call_count, 2)
        self.assertEqual(ws_connect.call_args_list[0].args[0], "wss://example.test/ws1")
        self.assertEqual(ws_connect.call_args_list[1].args[0], "wss://example.test/ws2")


class NucosenFixesTests(unittest.TestCase):
    def test_apply_database_settings_clears_optional_but_protects_required(self):
        keys = {"LIVE_TITLE", "NG_TAGS", "OPENING_VIDEO_ID"}
        with patch.dict(
            os.environ,
            {"LIVE_TITLE": "KeepMe", "NG_TAGS": "old_ng", "OPENING_VIDEO_ID": "sm9"},
            clear=False,
        ):
            nucosen._apply_database_settings(
                {"LIVE_TITLE": "", "NG_TAGS": "", "OPENING_VIDEO_ID": ""},
                keys,
            )
            self.assertEqual(os.environ["LIVE_TITLE"], "KeepMe")
            self.assertEqual(os.environ["NG_TAGS"], "")
            self.assertEqual(os.environ["OPENING_VIDEO_ID"], "")

    def test_build_video_info_message_prevents_double_expansion(self):
        msg = nucosen._build_video_info_message(
            "{title} | {description}",
            {"title": "曲名 {description}", "description": "本物の説明"},
        )
        self.assertEqual(msg, "曲名 {description} | 本物の説明")

    def test_cooldown_store_updates_maxlen_in_place_across_readers(self):
        store = nucosen.CooldownStore(3)
        store.record("sm1", 3)
        store.record("sm2", 3)
        store.record("sm3", 3)
        store.record("sm4", 2)
        self.assertEqual(store.snapshot(), ["sm3", "sm4"])
        self.assertTrue(store.contains("sm4"))
        self.assertFalse(store.contains("sm1"))

    def test_session_get_session_string_prefers_nicovideo_domain_without_conflict(self):
        from requests.cookies import RequestsCookieJar

        jar = RequestsCookieJar()
        jar.set("user_session", "other_sess", domain=".example.com", path="/")
        jar.set("user_session", "nico_sess", domain=".nicovideo.jp", path="/")
        sess = sessionCookie.Session("", "", "")
        sess.cookie = jar
        self.assertEqual(sess.getSessionString(), "nico_sess")

    def test_pickup_preparer_marks_day_complete_even_when_zero_arrivals_found(self):
        database = Mock()
        database.getQueueVideoIds.return_value = set()
        session = Mock()

        cfg_values = {
            "PICKUP_FORCE_PREPARE": "False",
            "PICKUP_PREPARE_TIME": "00:00",
            "PICKUP_LIMIT": "10",
            "PICKUP_MAX_AGE_HOURS": "24",
            "REQTAGS": "VOCALOID",
        }
        sleep_calls = 0

        def fake_sleep(_seconds):
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls >= 2:
                raise SystemExit()

        with (
            patch("nucosen.nucosen.personality.selectNewArrivals", return_value=[]) as select_mock,
            patch("nucosen.nucosen.time.sleep", side_effect=fake_sleep),
        ):
            thread = nucosen.start_pickup_preparer(
                database,
                session,
                lambda k, default="": cfg_values.get(k, default),
            )
            thread.join(timeout=2)

        self.assertEqual(select_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
