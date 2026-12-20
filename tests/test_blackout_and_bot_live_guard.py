import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from nucosen import live, nucosen


def _make_response(status_code, json_data=None):
    resp = Mock()
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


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

    def test_get_program_info_uses_timeout_and_dynamic_user_agent(self):
        session = Mock()
        session.cookie = {"user_session": "tok"}
        ok_resp = _make_response(200, {"data": {"title": "t"}})
        ok_resp.raise_for_status = Mock()

        with (
            patch("nucosen.live.get_user_agent", return_value="TestUA / NUCOSen Backend"),
            patch("nucosen.live.get", return_value=ok_resp) as get_mock,
        ):
            data = live.getProgramInfo("lv123", session)

        self.assertEqual(data, {"title": "t"})
        get_mock.assert_called_once_with(
            "https://live2.nicovideo.jp/unama/watch/lv123/programinfo",
            headers={"User-Agent": "TestUA / NUCOSen Backend"},
            cookies=session.cookie,
            timeout=live.DEFAULT_TIMEOUT,
        )

    def test_evaluate_and_is_bot_managed_live_three_condition_and_whitelist(self):
        session = Mock()
        session.cookie = {"user_session": "tok"}

        valid_info = {
            "title": "【STSen】VOCALOID動画紹介 リクエスト可能",
            "description": "welcome<br />========== Powered by STSen ==========",
            "categories": ["動画紹介"],
        }
        wrong_title = {
            "title": "通常の雑談・歌枠です",
            "description": "前回枠のコピー ========== Powered by STSen ==========",
            "categories": ["動画紹介"],
        }
        missing_marker = {
            "title": "【STSen】VOCALOID動画紹介",
            "description": "手動枠の説明文",
            "categories": ["動画紹介"],
        }
        wrong_category = {
            "title": "【STSen】VOCALOID動画紹介",
            "description": "========== Powered by STSen ==========",
            "categories": ["雑談"],
        }
        missing_category = {
            "title": "【STSen】VOCALOID動画紹介",
            "description": "========== Powered by STSen ==========",
        }

        cfg = {"LIVE_TITLE": "【STSen】VOCALOID動画紹介"}
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": cfg.get(key, default),
        ):
            with patch(
                "nucosen.live.getProgramInfo",
                side_effect=[
                    valid_info,
                    wrong_title,
                    missing_marker,
                    wrong_category,
                    missing_category,
                    None,
                ],
            ):
                self.assertTrue(live.isBotManagedLive("lv_ok", session))
                self.assertFalse(live.isBotManagedLive("lv_title", session))
                self.assertFalse(live.isBotManagedLive("lv_marker", session))
                self.assertFalse(live.isBotManagedLive("lv_cat", session))
                self.assertFalse(live.isBotManagedLive("lv_nocat", session))
                self.assertFalse(live.isBotManagedLive("lv_404", session))

            # LIVE_TITLE 未設定時は fail-closed
            self.assertFalse(
                live.isBotManagedLive("lv_empty_cfg", session, expected_title="", info=valid_info)
            )

            # DBホワイトリスト登録済みならタイトル・説明文・カテゴリに関わらず許可
            self.assertTrue(
                live.isBotManagedLive(
                    "lv_db",
                    session,
                    managed_live_ids={"lv_db"},
                    info={"title": "別タイトル", "description": "", "categories": ["雑談"]},
                )
            )
            # ただし 404（番組情報取得不可）なら fail-closed
            with patch("nucosen.live.getProgramInfo", return_value=None):
                self.assertFalse(
                    live.isBotManagedLive("lv_db_404", session, managed_live_ids={"lv_db_404"})
                )

    def test_should_skip_live_frame_fetches_program_info_once_and_notifies(self):
        session = Mock()
        logger = Mock()
        on_non_bot = Mock()

        manual_info = {
            "title": "手動雑談枠",
            "description": "Powered by STSen",
            "categories": ["動画紹介"],
            "beginAt": int(datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc).timestamp()),
        }
        with patch("nucosen.live.getProgramInfo", return_value=manual_info) as info_mock:
            skipped = nucosen._should_skip_live_frame(
                "lv351936137",
                session,
                logger,
                expected_title="NUCOSen放送",
                on_non_bot_detected=on_non_bot,
            )
        self.assertTrue(skipped)
        info_mock.assert_called_once_with("lv351936137", session)
        on_non_bot.assert_called_once()
        self.assertEqual(on_non_bot.call_args.args[0], "lv351936137")

        blackout_info = {
            "title": "NUCOSen放送",
            "description": "Powered by STSen",
            "categories": ["動画紹介"],
            "beginAt": int(datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc).timestamp()),
        }
        with (
            patch("nucosen.live.getProgramInfo", return_value=blackout_info) as info_mock2,
            patch("nucosen.nucosen.live.is_blackout_time", return_value=True),
            patch("nucosen.nucosen.live.getStartTime") as get_start_mock,
        ):
            self.assertTrue(
                nucosen._should_skip_live_frame(
                    "lv_blackout",
                    session,
                    logger,
                    expected_title="NUCOSen放送",
                )
            )
        info_mock2.assert_called_once()
        get_start_mock.assert_not_called()

        valid_info = {
            "title": "NUCOSen放送",
            "description": "Powered by STSen",
            "categories": ["動画紹介"],
            "beginAt": int(datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc).timestamp()),
        }
        with (
            patch("nucosen.live.getProgramInfo", return_value=valid_info) as info_mock3,
            patch("nucosen.nucosen.live.is_blackout_time", return_value=False),
            patch("nucosen.nucosen.live.getStartTime") as get_start_mock2,
        ):
            self.assertFalse(
                nucosen._should_skip_live_frame(
                    "lv351936785",
                    session,
                    logger,
                    expected_title="NUCOSen放送",
                )
            )
        info_mock3.assert_called_once()
        get_start_mock2.assert_not_called()

    def test_bot_managed_live_store_persists_prunes_and_checks_future_reservation(self):
        database = Mock()
        session = Mock()
        now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        future_start = now + timedelta(hours=2)
        future_end = now + timedelta(hours=8)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(nucosen.BOT_MANAGED_LIVE_IDS_KEY, None)
            # 文字列配列のフォールバック読み込み
            store = nucosen.BotManagedLiveStore(
                config=lambda k, default="": (
                    json.dumps(["lv_legacy"]) if k == nucosen.BOT_MANAGED_LIVE_IDS_KEY else default
                )
            )
            self.assertTrue(store.contains("lv_legacy"))

            # record で時刻範囲付き保存
            info_future = {
                "beginAt": int(future_start.timestamp()),
                "endAt": int(future_end.timestamp()),
                "status": "reserved",
            }
            with patch("nucosen.nucosen.live.getProgramInfo", return_value=info_future):
                store.record(["lv_future"], session=session, database=database, now_utc=now)
            self.assertTrue(store.contains("lv_future"))
            database.publish_settings.assert_called()

            # 終了・404枠の自動掃除と将来枠判定
            def fake_program_info(lid, _sess):
                if lid == "lv_legacy":
                    return None  # 手動キャンセル想定
                if lid == "lv_ended":
                    return {
                        "beginAt": int((now - timedelta(hours=3)).timestamp()),
                        "endAt": int((now + timedelta(hours=1)).timestamp()),
                        "status": "end",
                    }
                if lid == "lv_future":
                    return info_future
                return None

            with patch("nucosen.nucosen.live.getProgramInfo", side_effect=fake_program_info):
                store.record(["lv_ended"], session=None, database=None, now_utc=now)
                found = store.has_valid_future_reservation(
                    after_utc=now,
                    exclude_id="lv_current",
                    session=session,
                    database=database,
                    now_utc=now,
                )
            self.assertEqual(found, "lv_future")
            self.assertFalse(store.contains("lv_legacy"))
            self.assertFalse(store.contains("lv_ended"))
            self.assertTrue(store.contains("lv_future"))

    def test_ops_alert_deduplicator_sends_once_via_info_and_discord(self):
        deduper = nucosen.OpsAlertDeduplicator()
        logger = Mock()
        def config(k, default=""):
            return (
                "https://discord.com/api/webhooks/1/tok"
                if k == "LOGGING_DISCORD_WEBHOOK"
                else default
            )
        with patch("nucosen.nucosen._send_logging_discord_message") as send_mock:
            first = deduper.notify_once("non_bot", "lv1:reason", "msg1", config=config, logger=logger)
            second = deduper.notify_once("non_bot", "lv1:reason", "msg1", config=config, logger=logger)
            third = deduper.notify_once("non_bot", "lv2:reason", "msg2", config=config, logger=logger)

        self.assertTrue(first)
        self.assertFalse(second)
        self.assertTrue(third)
        self.assertEqual(send_mock.call_count, 2)
        self.assertEqual(logger.info.call_count, 2)
        logger.warning.assert_not_called()

    def test_get_next_reservation_slot_skips_overlapping_but_allows_adjacent(self):
        cfg = {
            "RESERVE_TIMEZONE_OFFSET": "9",
            "RESERVE_MIN_LEAD_MINUTES": "0",
            "RESERVE_WEEKDAYS": "mon,tue,wed,thu,fri,sat,sun",
            "RESERVE_SLOTS": "12:00/720,00:00/720",
            "DURATION_OVERWRITE": "720",
            "RESERVE_CALENDAR": "[]",
            "RESERVE_BLACKOUTS": "[]",
        }
        now = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)  # 11:00 JST
        # 20:00-21:00 JST (11:00-12:00 UTC) -> 12:00-24:00 JST と重複するため丸ごとスキップ
        blocked = [
            (
                datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
            )
        ]
        skipped = []
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": cfg.get(key, default),
        ):
            start, dur = live.getNextReservationSlot(
                now=now,
                blocked_intervals=blocked,
                on_slot_skipped=lambda s, e, bs, be: skipped.append((s, e, bs, be)),
            )
        # 翌日 00:00 JST -> 2026-12-01 15:00 UTC
        self.assertEqual(start, datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc))
        self.assertEqual(dur, 720)
        self.assertEqual(len(skipped), 1)

        # 境界一致 (24:00 JST = 15:00 UTC 開始の非Bot枠) は重複とみなさない
        adjacent = [
            (
                datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc),
            )
        ]
        with patch(
            "nucosen.live._get_conf",
            side_effect=lambda key, default="": cfg.get(key, default),
        ):
            start_adj, _ = live.getNextReservationSlot(now=now, blocked_intervals=adjacent)
        self.assertEqual(start_adj, datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc))

    def test_reserve_live_retries_next_slot_on_program_overlap_400(self):
        session = Mock()
        slot1 = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)
        slot2 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        overlap_resp = _make_response(
            400, {"meta": {"status": 400, "errorCode": "OVERLAP_PROGRAM"}}
        )
        ok_resp = _make_response(201, {"meta": {"status": 201}, "data": {"id": "lv_next_ok"}})
        skipped_calls = []

        with (
            patch("nucosen.live.generateLiveDict", return_value={}),
            patch(
                "nucosen.live.getNextReservationSlot",
                side_effect=[(slot1, 720), (slot2, 720)],
            ) as slot_mock,
            patch("nucosen.live.takeReservation", side_effect=[overlap_resp, ok_resp]),
        ):
            result = live.reserveLive(
                "title",
                "co1",
                ["tag"],
                session,
                on_slot_skipped=lambda s, e, bs, be: skipped_calls.append((s, e, bs, be)),
            )

        self.assertEqual(result, ["lv_next_ok"])
        self.assertEqual(slot_mock.call_count, 2)
        self.assertEqual(len(skipped_calls), 1)
        self.assertEqual(skipped_calls[0][0], slot1)

    def test_reservation_monitor_reserves_around_non_bot_next_and_prevents_double_booking(self):
        session = Mock()
        logger = Mock()
        database = Mock()
        now = datetime(2026, 12, 1, 11, 55, tzinfo=timezone.utc)
        current_end = now + timedelta(minutes=5)
        manual_start = now + timedelta(hours=2)
        manual_end = now + timedelta(hours=3)
        cfg = {
            "LIVE_TITLE": "NUCOSen放送",
            "COMMUNITY": "co1",
            "TAGS": "VOCALOID",
            "RESERVE_MIN_LEAD_MINUTES": "5",
        }
        def config(k, default=""):
            return cfg.get(k, default)

        # ケース1: DBに将来Bot予約枠なし -> 重複回避しつつ予約し store へ記録
        store1 = nucosen.BotManagedLiveStore()
        sleep_count = 0

        def stop_after_one(_s):
            nonlocal sleep_count
            sleep_count += 1
            raise SystemExit()

        def fake_eval(lid, _sess, **_kwargs):
            if lid == "lv_cur":
                return (True, "ok", {"beginAt": 1, "endAt": int(current_end.timestamp())})
            return (
                False,
                "Bot管理外枠 (タイトル不一致)",
                {
                    "title": "手動枠",
                    "beginAt": int(manual_start.timestamp()),
                    "endAt": int(manual_end.timestamp()),
                },
            )

        with (
            patch("nucosen.nucosen.live.getLives", return_value=("lv_cur", "lv_manual")),
            patch("nucosen.nucosen.live.evaluate_bot_managed_live", side_effect=fake_eval),
            patch("nucosen.nucosen.live.getEndTime", return_value=current_end),
            patch("nucosen.nucosen.live.shouldReserveNextLive", return_value=True),
            patch("nucosen.nucosen.live.reserveLive", return_value=["lv_new_bot"]) as reserve_mock,
            patch("nucosen.nucosen.live.getProgramInfo", return_value=None),
            patch("nucosen.nucosen.live.showMessage"),
            patch("nucosen.nucosen.time.sleep", side_effect=stop_after_one),
            patch.dict(os.environ, {}, clear=False),
        ):
            t = nucosen.start_reservation_monitor(
                session,
                config,
                lambda _k, default=True: default,
                logger,
                database=database,
                managed_live_store=store1,
            )
            t.join(timeout=2)

        reserve_mock.assert_called_once()
        self.assertEqual(
            reserve_mock.call_args.kwargs["blocked_intervals"],
            [
                (
                    datetime.fromtimestamp(int(manual_start.timestamp()), timezone.utc),
                    datetime.fromtimestamp(int(manual_end.timestamp()), timezone.utc),
                )
            ],
        )
        self.assertTrue(store1.contains("lv_new_bot"))

        # ケース2: DBに有効な将来Bot予約枠あり -> 二重予約しない
        store2 = nucosen.BotManagedLiveStore()
        with patch.object(
            store2, "has_valid_future_reservation", return_value="lv_already_reserved"
        ):
            with (
                patch("nucosen.nucosen.live.getLives", return_value=("lv_cur", "lv_manual")),
                patch("nucosen.nucosen.live.evaluate_bot_managed_live", side_effect=fake_eval),
                patch("nucosen.nucosen.live.getEndTime", return_value=current_end),
                patch("nucosen.nucosen.live.shouldReserveNextLive", return_value=True),
                patch("nucosen.nucosen.live.reserveLive") as reserve_mock2,
                patch("nucosen.nucosen.time.sleep", side_effect=stop_after_one),
            ):
                t2 = nucosen.start_reservation_monitor(
                    session,
                    config,
                    lambda _k, default=True: default,
                    logger,
                    database=database,
                    managed_live_store=store2,
                )
                t2.join(timeout=2)
        reserve_mock2.assert_not_called()

    def test_public_notifications_are_suppressed_during_non_bot_live(self):
        database = Mock()
        database.getPickupQueueCount.return_value = 1
        session = Mock()
        jst = timezone(timedelta(hours=9))
        now_utc = datetime(2026, 12, 3, 19, 30, tzinfo=jst).astimezone(timezone.utc)
        env = {
            "PICKUP_START_TIME": "19:00",
            "PICKUP_END_TIME": "21:00",
            "PICKUP_MODE_ACTIVE": "False",
        }
        def config(k, default=""):
            return env.get(k, default)

        # 新着ピックアップ: suppress_public_notifications=True で公開通知抑止
        with patch.dict(os.environ, {}, clear=False):
            pickup_coord = nucosen.NewArrivalPickupCoordinator(config=config)
            started = pickup_coord.try_start(
                database=database,
                config=config,
                now_utc=now_utc,
                target_end_time=now_utc + timedelta(minutes=5),
                is_special=False,
                active_event=None,
                live_id=None,
                session=None,
                suppress_public_notifications=True,
            )
        self.assertTrue(started)
        database.publishPublicNotificationAsync.assert_not_called()

        # イベントピックアップ: suppress_public_notifications=True で公開通知抑止、False で送信
        active_event = live.EventPickupConfig(
            slot_key="2026-12-03T19:00",
            start_utc=now_utc - timedelta(minutes=10),
            end_utc=now_utc + timedelta(hours=1),
            tags=("VOCALOID",),
            exact_tags=(),
            probability=50,
            event_name="テスト祭",
        )
        ev_coord1 = nucosen.EventPickupCoordinator()
        with patch("nucosen.nucosen.live.get_active_event_pickup", return_value=active_event):
            ev_coord1.sync(
                live_id=None,
                session=session,
                database=database,
                config=None,
                notify_discord=Mock(),
                suppress_public_notifications=True,
            )
        database.publishPublicNotificationAsync.assert_not_called()

        ev_coord2 = nucosen.EventPickupCoordinator()
        with patch("nucosen.nucosen.live.get_active_event_pickup", return_value=active_event):
            ev_coord2.sync(
                live_id=None,
                session=session,
                database=database,
                config=None,
                notify_discord=Mock(),
                suppress_public_notifications=False,
            )
        database.publishPublicNotificationAsync.assert_called_once()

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
