"""
Copyright 2022 NUCOSen運営会議

This file is part of NUCOSen Broadcast.

NUCOSen Broadcast is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

NUCOSen Broadcast is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with NUCOSen Broadcast.  If not, see <https://www.gnu.org/licenses/>.
"""

from __future__ import annotations

import os
import re
import sys
import collections
import threading
import time
from datetime import datetime, timedelta, timezone
from logging import getLogger
from os import getcwd
from pathlib import Path
from traceback import format_exc
from xml.etree.ElementTree import ParseError

import requests
from decouple import AutoConfig

from nucosen import clock, comment_listener, db, live, personality, quote, sessionCookie


_SETTINGS_KEYS = {
    "LIVE_TITLE", "COMMUNITY", "TAGS", "REQTAGS", "REQTAGS_EXACT", "CATEGORY_TAGS", "GENRE_TAGS",
    "DISCORD_ON_VIDEOINFO", "DISCORD_VIDEOINFO_WEBHOOK", "DISCORD_VIDEOINFO_TEXT",
    "BROADCASTER_ON_VIDEOINFO", "BROADCASTER_VIDEOINFO_TEXT",
    "QUEUE_PRELOAD_SIZE", "NG_TAGS", "NG_TAGS_EXACT",
    "USE_OLD_VIDEO_API", "USE_OLD_QUOTE_BOT", "IGNORE_QUOTABLE_CHECK",
    "MAINTENANCE_VIDEO_ID", "CLOSING_VIDEO_ID", "NUCOSEN_UA_PREFIX",
    "NUCOSEN_LIVE_DESCRIPTION", "NUCOSEN_TIMESHIFT_ENABLED",
    "NUCOSEN_USER_AD_DISABLED", "NUCOSEN_MAINTENANCE_MESSAGE",
    "NUCOSEN_CLOSING_MESSAGE", "OPENING_VIDEO_ID", "NUCOSEN_OPENING_MESSAGE",
    "MIN_ALLOWABLE_DURATION",
    "MAX_ALLOWABLE_DURATION", "NG_VIDEO_IDS",
    "MAIN_VOLUME", "SUB_VOLUME", "DURATION_OVERWRITE",
    "QUOTE_LAYOUT",
    "NICO_REQUEST_DELAY", "NUCOSEN_AUTO_RESERVE",
    "RESERVE_SLOTS", "RESERVE_WEEKDAYS", "RESERVE_TIMEZONE_OFFSET",
    "RESERVE_CALENDAR", "RESERVE_BLACKOUTS",
    "RESERVE_MIN_LEAD_MINUTES", "RESERVE_MAINTENANCE_STEP_MINUTES",
    "RESERVE_MAINTENANCE_MAX_HOURS", "RESERVE_MAX_QUALITY",
    "COOLDOWN_SIZE", "COOLDOWN_AFFECTS_REQUESTS",
    "MINOR_MIN_VIEW", "MINOR_MIN_MYLIST", "MINOR_MIN_LIKE",
    "PICKUP_PREPARE_TIME", "PICKUP_START_TIME", "PICKUP_END_TIME",
    "PICKUP_LIMIT", "PICKUP_MODE_ACTIVE", "PICKUP_MAX_AGE_HOURS", "PICKUP_FORCE_PREPARE"
}
_REQUIRED_SETTINGS = {"LIVE_TITLE", "COMMUNITY", "TAGS", "REQTAGS"}
_SENSITIVE_SETTINGS = {"DISCORD_VIDEOINFO_WEBHOOK"}


class CooldownStore:
    """Thread-safe cooldown video history supporting dynamic maxlen updates."""

    def __init__(self, max_size: int = 50) -> None:
        self._lock = threading.Lock()
        self._history: collections.deque[str] = collections.deque(maxlen=max(0, max_size))

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self._history)

    def contains(self, video_id: str) -> bool:
        with self._lock:
            return video_id in self._history

    def record(self, video_id: str, max_size: int) -> None:
        normalized_size = max(0, max_size)
        with self._lock:
            if normalized_size != self._history.maxlen:
                self._history = collections.deque(list(self._history), maxlen=normalized_size)
            if normalized_size > 0:
                self._history.append(video_id)


def _apply_database_settings(settings, settings_keys):
    for key, value in settings.items():
        if key not in settings_keys:
            continue
        if value == "" and key in _REQUIRED_SETTINGS:
            continue
        os.environ[key] = value


def _build_video_info_message(template: str, info: dict) -> str:
    text = template.replace("\\n", "\n")
    mapping = {
        "id": info.get("id", ""),
        "title": info.get("title", ""),
        "length": info.get("length", ""),
        "view": info.get("view_counter", 0),
        "comment": info.get("comment_num", 0),
        "mylist": info.get("mylist_counter", 0),
        "description": info.get("description", ""),
        "username": info.get("user_nickname", ""),
        "url": f"https://nico.ms/{info.get('id', '')}",
    }
    return re.sub(
        r"\{(id|title|length|view|comment|mylist|description|username|url)\}",
        lambda m: str(mapping[m.group(1)]),
        text,
    )


def _get_publishable_settings(settings_keys, config):
    settings = {}
    for key in settings_keys:
        if key in _SENSITIVE_SETTINGS:
            continue
        value = config(key, default="")
        if value != "":
            settings[key] = value
    return settings


def _merge_tag_lists(base_tags: list[str], extra_tags: tuple[str, ...] | list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for tag in list(base_tags) + list(extra_tags):
        if not isinstance(tag, str):
            continue
        cleaned = tag.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        merged.append(cleaned)
    return merged


def _merge_request_tags(
    base_tags: list[str],
    base_exact_tags: list[str],
    active_event: live.EventPickupConfig | None,
) -> tuple[list[str], list[str]]:
    if active_event is None:
        return list(base_tags), list(base_exact_tags)
    return (
        _merge_tag_lists(base_tags, active_event.tags),
        _merge_tag_lists(base_exact_tags, active_event.exact_tags),
    )


def _format_event_pickup_tags_summary(event_pickup: live.EventPickupConfig) -> str:
    parts = []
    if event_pickup.tags:
        parts.append("部分一致: " + ", ".join(event_pickup.tags))
    if event_pickup.exact_tags:
        parts.append("完全一致: " + ", ".join(event_pickup.exact_tags))
    return " / ".join(parts) if parts else "なし"


def _build_event_pickup_start_message(event_pickup: live.EventPickupConfig) -> str:
    label = event_pickup.event_name or "イベント"
    tags_summary = _format_event_pickup_tags_summary(event_pickup)
    return (
        f"【運営からのお知らせ】イベントピックアップモード「{label}」を開始します！"
        f"優先タグ対象動画の出現率が {event_pickup.probability}% になります。"
        f"（優先タグ: {tags_summary}）"
    )


def _build_event_pickup_end_message(event_pickup: live.EventPickupConfig) -> str:
    label = event_pickup.event_name or "イベント"
    return (
        f"【運営からのお知らせ】イベントピックアップモード「{label}」を終了し、"
        "通常運用に戻ります。"
    )


def _send_logging_discord_message(config, message: str, logger) -> None:
    webhook = config("LOGGING_DISCORD_WEBHOOK", default="")
    if not webhook or not webhook.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
        return
    try:
        resp = requests.post(webhook, json={"content": message}, timeout=10)
        resp.raise_for_status()
    except Exception as err:
        logger.warning("イベントピックアップ通知のDiscord送信に失敗しました: %s", err)


class EventPickupCoordinator:
    """放送カレンダー連動のイベントピックアップ状態遷移・キュー再構築・通知を管理する。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.current_event: live.EventPickupConfig | None = None
        self._pending_live_messages: list[str] = []

    def get_current_event(self) -> live.EventPickupConfig | None:
        with self._lock:
            return self.current_event

    def _dispatch_discord(self, message: str, config, notify_discord, logger) -> None:
        if notify_discord is not None:
            try:
                notify_discord(message)
            except Exception as err:
                logger.warning("イベントピックアップDiscord通知に失敗しました: %s", err)
            return
        if config is not None:
            _send_logging_discord_message(config, message, logger)

    def _publish_public_event(
        self,
        database,
        action: str,
        event_pickup: live.EventPickupConfig,
        message: str,
        logger,
    ) -> None:
        if database is None or not hasattr(database, "publishPublicNotificationAsync"):
            return
        try:
            payload = {
                "action": action,
                "event_name": event_pickup.event_name or "",
                "slot_key": event_pickup.slot_key,
                "probability": event_pickup.probability,
                "tags": list(event_pickup.tags),
                "exact_tags": list(event_pickup.exact_tags),
            }
            database.publishPublicNotificationAsync("event_pickup", message, payload)
        except Exception as err:
            logger.warning("イベントピックアップ公開通知の記録に失敗しました: %s", err)

    def _dispatch_live_message(self, message: str, live_id: str | None, session, logger) -> None:
        if live_id and session is not None:
            try:
                live.showMessage(live_id, message, session)
            except Exception as err:
                logger.warning("イベントピックアップの運営コメント送信に失敗しました: %s", err)
        else:
            self._pending_live_messages.append(message)

    def _stop_new_arrival_pickup_if_active(self, database, config, logger) -> None:
        if config is None:
            return
        is_active = config("PICKUP_MODE_ACTIVE", default="False").lower() in ("true", "1", "t", "y", "yes")
        if not is_active:
            return
        logger.info("イベントピックアップモード開始のため、進行中の新着ピックアップモードを終了します。")
        try:
            if database is not None:
                database.restoreBackupQueue()
        except Exception as err:
            logger.error("イベント移行時の新着ピックアップバックアップ復元に失敗しました: %s", err)
        try:
            if database is not None:
                database.publish_settings({"PICKUP_MODE_ACTIVE": "False"})
        except Exception as err:
            logger.error("イベント移行時の PICKUP_MODE_ACTIVE 更新に失敗しました: %s", err)
        os.environ["PICKUP_MODE_ACTIVE"] = "False"

    def _clear_non_priority_queue(self, database, wake_preloader, logger) -> None:
        if database is not None:
            try:
                removed = database.clearNonPriorityQueue()
                logger.info("イベントピックアップ切替に伴い自動補充キューを %d 件クリアしました", removed)
            except Exception as err:
                logger.warning("自動補充キューのクリアに失敗しました: %s", err)
        if wake_preloader is not None:
            wake_preloader.set()

    def sync(
        self,
        now: datetime | None = None,
        live_id: str | None = None,
        session=None,
        database=None,
        config=None,
        wake_preloader=None,
        notify_discord=None,
        logger=None,
    ) -> live.EventPickupConfig | None:
        log = logger or getLogger(__name__ + ".event_pickup")
        try:
            active_event = live.get_active_event_pickup(now=now)
        except Exception as err:
            log.warning("イベントピックアップ状態の判定に失敗しました: %s", err)
            return self.get_current_event()

        with self._lock:
            previous = self.current_event
            if active_event is not None and (previous is None or previous.slot_key != active_event.slot_key):
                if previous is not None:
                    end_msg = _build_event_pickup_end_message(previous)
                    self._dispatch_discord(end_msg, config, notify_discord, log)
                    self._publish_public_event(database, "end", previous, end_msg, log)
                    self._dispatch_live_message(end_msg, live_id, session, log)
                self._stop_new_arrival_pickup_if_active(database, config, log)
                self._clear_non_priority_queue(database, wake_preloader, log)
                self.current_event = active_event
                start_msg = _build_event_pickup_start_message(active_event)
                log.info(
                    "イベントピックアップモードを開始します: %s (出現率 %d%%, %s)",
                    active_event.event_name or active_event.slot_key,
                    active_event.probability,
                    _format_event_pickup_tags_summary(active_event),
                )
                self._dispatch_discord(start_msg, config, notify_discord, log)
                self._publish_public_event(database, "start", active_event, start_msg, log)
                self._dispatch_live_message(start_msg, live_id, session, log)
            elif active_event is not None and previous is not None and (
                previous.tags != active_event.tags
                or previous.exact_tags != active_event.exact_tags
                or previous.probability != active_event.probability
                or previous.event_name != active_event.event_name
            ):
                self._clear_non_priority_queue(database, wake_preloader, log)
                self.current_event = active_event
                label = active_event.event_name or "イベント"
                update_msg = (
                    f"【イベント設定更新】「{label}」の優先タグ・出現率 ({active_event.probability}%) "
                    f"を更新しました（優先タグ: {_format_event_pickup_tags_summary(active_event)}）。"
                )
                log.info(update_msg)
                self._dispatch_discord(update_msg, config, notify_discord, log)
                self._publish_public_event(database, "update", active_event, update_msg, log)
            elif active_event is None and previous is not None:
                self.current_event = None
                self._clear_non_priority_queue(database, wake_preloader, log)
                end_msg = _build_event_pickup_end_message(previous)
                log.info("イベントピックアップモードを終了しました: %s", previous.event_name or previous.slot_key)
                self._dispatch_discord(end_msg, config, notify_discord, log)
                self._publish_public_event(database, "end", previous, end_msg, log)
                self._dispatch_live_message(end_msg, live_id, session, log)

            if live_id and session is not None and self._pending_live_messages:
                pending = list(self._pending_live_messages)
                self._pending_live_messages.clear()
                for msg in pending:
                    try:
                        live.showMessage(live_id, msg, session)
                    except Exception as err:
                        log.warning("保留中イベント通知の運営コメント送信に失敗しました: %s", err)

            return self.current_event


def start_queue_preloader(
    database,
    session,
    cooldownHistory,
    cooldown_lock,
    config,
    event_coordinator: EventPickupCoordinator | None = None,
    wake_event: threading.Event | None = None,
    current_live_id_getter=None,
    notify_discord=None,
    pickup_transition_lock: threading.Lock | None = None,
):
    """キューの残り登録数をバックグラウンドスレッドで常に監視・補充する preloader を開始します。"""
    def _get_cooldown_snapshot() -> list[str]:
        if isinstance(cooldownHistory, CooldownStore):
            return cooldownHistory.snapshot()
        with cooldown_lock:
            return list(cooldownHistory)

    def _is_pickup_active() -> bool:
        return config("PICKUP_MODE_ACTIVE", default="False").lower() in ("true", "1", "t", "y", "yes")

    def preloader_loop():
        logger = getLogger(__name__ + ".preloader")
        logger.info("バックグラウンドのキュー監視スレッドを開始しました")
        
        # 新着枯渇時の連続リトライを防ぐクールダウンタイマー
        last_pickup_failed_time = datetime.min
        
        while True:
            try:
                live_id_for_notify = current_live_id_getter() if current_live_id_getter is not None else None
                if event_coordinator is not None:
                    active_event = event_coordinator.sync(
                        live_id=live_id_for_notify,
                        session=session,
                        database=database,
                        config=config,
                        wake_preloader=wake_event,
                        notify_discord=notify_discord,
                        logger=logger,
                    )
                else:
                    try:
                        active_event = live.get_active_event_pickup()
                    except Exception:
                        active_event = None

                pickup_active = _is_pickup_active()

                # QUEUE_PRELOAD_SIZE の動的取得
                try:
                    queuePreloadSize = max(1, int(config("QUEUE_PRELOAD_SIZE", "10")))
                except (TypeError, ValueError):
                    queuePreloadSize = 10

                current_queue_count = database.getQueueCount()
                if current_queue_count < queuePreloadSize:
                    missing = queuePreloadSize - current_queue_count
                    selections = []

                    # クールダウン（5分間）の判定
                    is_cooldown = pickup_active and (datetime.now() - last_pickup_failed_time).total_seconds() < 300

                    if is_cooldown:
                        logger.debug("【新着自動補充】新着枯渇によるクールダウン中のため、補充をスキップします。")
                    elif pickup_active:
                        # 新着ピックアップ用の自動補充
                        logger.info(
                            "キュー不足を検知しました（新着モード）: 現在 %d 件, 目標 %d 件。補充を開始します。",
                            current_queue_count,
                            queuePreloadSize,
                        )
                        logger.info("【新着自動補充】ピックアップモード中のキュー不足を検知しました。新着動画から %d 件補充します。", missing)
                        try:
                            # 設定パラメータの取得
                            try:
                                max_age_hours = max(1, int(config("PICKUP_MAX_AGE_HOURS", default="24")))
                            except ValueError:
                                max_age_hours = 24
                                
                            tags = config("REQTAGS").split(",")
                            exact_tags = [t.strip() for t in config("REQTAGS_EXACT", "").split(",") if t.strip()]
                            category_tags = [c.strip() for c in config("CATEGORY_TAGS", "").split(",") if c.strip()]
                            genre_tags = [g.strip() for g in config("GENRE_TAGS", "").split(",") if g.strip()]
                            
                            ng_tags_set = set(config("NG_TAGS", "").split(","))
                            ng_tags_exact_set = set(t.strip() for t in config("NG_TAGS_EXACT", "").split(",") if t.strip())
                            
                            # 現在のキューおよびcooldownHistoryとマージして重複を回避
                            existing_video_ids = database.getQueueVideoIds()
                            history_copy = _get_cooldown_snapshot()
                            temp_cooldown = set(history_copy) | existing_video_ids
                            
                            # 新着動画を選出して末尾に追加
                            new_arrivals = personality.selectNewArrivals(
                                tags=tags,
                                session=session,
                                limit=missing,
                                ngTags=ng_tags_set,
                                cooldownVideos=temp_cooldown,
                                categoryTags=category_tags,
                                genreTags=genre_tags,
                                exactTags=exact_tags,
                                ngTagsExact=ng_tags_exact_set,
                                maxAgeHours=max_age_hours
                            )
                            selections = new_arrivals
                            
                            # 1件も補充できなかった場合は、新着が枯渇していると判定してクールダウンを開始
                            if not selections:
                                logger.warning("【新着自動補充】条件に合う新着動画が検出されませんでした。5分間補充を保留（クールダウン）します。")
                                last_pickup_failed_time = datetime.now()
                        except Exception as pickup_err:
                            logger.error("【新着自動補充】新着自動補充の選出に失敗しました: %s", pickup_err)
                            selections = []
                    else:
                        # 通常のランダム自動補充（イベントピックアップ対応）
                        if active_event is not None:
                            logger.info(
                                "キュー不足を検知しました（イベントピックアップモード: %s, 出現率 %d%%）: 現在 %d 件, 目標 %d 件。補充を開始します。",
                                active_event.event_name or active_event.slot_key,
                                active_event.probability,
                                current_queue_count,
                                queuePreloadSize,
                            )
                        else:
                            logger.info(
                                "キュー不足を検知しました（通常モード）: 現在 %d 件, 目標 %d 件。補充を開始します。",
                                current_queue_count,
                                queuePreloadSize,
                            )
                        max_attempts = 5
                        
                        # 現在キューにあるIDとcooldownHistoryとマージして重複を防止
                        existing_video_ids = database.getQueueVideoIds()
                        history_copy = _get_cooldown_snapshot()
                        temp_cooldown = set(history_copy) | existing_video_ids
                        
                        # NG_TAGS の動的取得
                        ng_tags_set = set(config("NG_TAGS", "").split(","))
                        ng_tags_exact_set = set(t.strip() for t in config("NG_TAGS_EXACT", "").split(",") if t.strip())
                        
                        # REQTAGS_EXACT の動的取得
                        req_tags_exact = [t.strip() for t in config("REQTAGS_EXACT", "").split(",") if t.strip()]
                        
                        # CATEGORY_TAGS の動的取得
                        category_tags_list = [c.strip() for c in config("CATEGORY_TAGS", "").split(",") if c.strip()]
                        
                        # GENRE_TAGS の動的取得
                        genre_tags_list = [c.strip() for c in config("GENRE_TAGS", "").split(",") if c.strip()]
                        
                        while missing > 0 and max_attempts > 0:
                            try:
                                # 補充用動画IDの選定
                                if active_event is not None:
                                    selection, _, _ = personality.randomSelectionWithEventPickup(
                                        config("REQTAGS").split(","),
                                        session,
                                        ng_tags_set,
                                        temp_cooldown,
                                        categoryTags=category_tags_list,
                                        genreTags=genre_tags_list,
                                        exactTags=req_tags_exact,
                                        ngTagsExact=ng_tags_exact_set,
                                        eventTags=list(active_event.tags),
                                        eventExactTags=list(active_event.exact_tags),
                                        eventProbability=active_event.probability,
                                    )
                                else:
                                    selection, _ = personality.randomSelection(
                                        config("REQTAGS").split(","), session, ng_tags_set, temp_cooldown, categoryTags=category_tags_list, genreTags=genre_tags_list, exactTags=req_tags_exact, ngTagsExact=ng_tags_exact_set)
                                selections.append(selection)
                                temp_cooldown.add(selection)
                                missing -= 1
                            except Exception as err:
                                logger.warning("ランダム選定に失敗しました: %s", err)
                                max_attempts -= 1
                    
                    if selections:
                        if pickup_transition_lock is not None:
                            with pickup_transition_lock:
                                if _is_pickup_active() != pickup_active:
                                    logger.info("ピックアップモード切替と競合したため今回の補充をスキップします。")
                                else:
                                    logger.info("%d 件の動画をキューに補充します: %s", len(selections), selections)
                                    database.enqueueByList(selections)
                        else:
                            logger.info("%d 件の動画をキューに補充します: %s", len(selections), selections)
                            database.enqueueByList(selections)
            except Exception as err:
                logger.error("キュー補充監視スレッドで予期せぬエラーが発生しました: %s", err)
            
            if wake_event is not None:
                wake_event.wait(timeout=30)
                wake_event.clear()
            else:
                time.sleep(30) # 30秒ごとに監視

    t = threading.Thread(target=preloader_loop, name="QueuePreloader", daemon=True)
    t.start()
    return t


def start_pickup_preparer(database, session, config):
    """新着ピックアップ用キューを準備するバックグラウンドスレッドを開始します。"""
    def preparer_loop():
        logger = getLogger(__name__ + ".pickup_preparer")
        logger.info("バックグラウンドの新着ピックアップ準備スレッドを開始しました")
        
        # 多重実行防止用の本日準備済みフラグ
        last_prepared_date = None
        
        while True:
            try:
                # 1. 強制実行デバッグキーのチェック
                force_prepare = config("PICKUP_FORCE_PREPARE", default="False").lower() in ("true", "1", "t", "y", "yes")

                jst = timezone(timedelta(hours=9))
                now = datetime.now(jst)
                current_date = now.strftime("%Y-%m-%d")
                
                # 設定の準備時刻をパース（デフォルト 08:00）
                prepare_time_str = config("PICKUP_PREPARE_TIME", default="08:00")
                try:
                    p_hour, p_minute = map(int, prepare_time_str.split(":"))
                except ValueError:
                    p_hour, p_minute = 8, 0
                    
                # 本日の準備予定日時
                scheduled_time = now.replace(hour=p_hour, minute=p_minute, second=0, microsecond=0)
                
                # 定期実行条件
                should_prepare_periodic = (now >= scheduled_time and last_prepared_date != current_date)
                
                # 強制実行または定期実行のいずれかが真の場合に実行
                if force_prepare or should_prepare_periodic:
                    if force_prepare:
                        logger.info("【デバッグ】新着ピックアップキューの強制準備要求（PICKUP_FORCE_PREPARE）を検知しました。")
                    else:
                        logger.info("新着ピックアップキューの準備を開始します。ターゲット時刻: %s", prepare_time_str)
                    
                    try:
                        # パラメータ取得
                        try:
                            limit = max(1, int(config("PICKUP_LIMIT", default="10")))
                        except ValueError:
                            limit = 10
                        try:
                            max_age_hours = max(1, int(config("PICKUP_MAX_AGE_HOURS", default="24")))
                        except ValueError:
                            max_age_hours = 24
                            
                        # タグ・除外動画・過去履歴
                        tags = config("REQTAGS").split(",")
                        exact_tags = [t.strip() for t in config("REQTAGS_EXACT", "").split(",") if t.strip()]
                        category_tags = [c.strip() for c in config("CATEGORY_TAGS", "").split(",") if c.strip()]
                        genre_tags = [g.strip() for g in config("GENRE_TAGS", "").split(",") if g.strip()]
                        
                        ng_tags_set = set(config("NG_TAGS", "").split(","))
                        ng_tags_exact_set = set(t.strip() for t in config("NG_TAGS_EXACT", "").split(",") if t.strip())
                        
                        existing_queue_ids = database.getQueueVideoIds()
                        
                        # 新着選出
                        new_arrivals = personality.selectNewArrivals(
                            tags=tags,
                            session=session,
                            limit=limit,
                            ngTags=ng_tags_set,
                            cooldownVideos=existing_queue_ids,
                            categoryTags=category_tags,
                            genreTags=genre_tags,
                            exactTags=exact_tags,
                            ngTagsExact=ng_tags_exact_set,
                            maxAgeHours=max_age_hours
                        )
                        
                        if new_arrivals:
                            logger.info("新着動画 %d 件を検出しました: %s. pickup_queueに登録します。", len(new_arrivals), new_arrivals)
                            database.clearPickupQueue()
                            database.addPickupQueueItems(new_arrivals)
                            logger.info("新着ピックアップキューの登録が完了しました。")
                        else:
                            logger.warning("新着動画が検出されませんでした。")

                        if not force_prepare:
                            last_prepared_date = current_date
                            
                    finally:
                        # 強制実行の場合は、終了後に自動的にオフ（False）に戻す
                        if force_prepare:
                            logger.info("【デバッグ】強制準備処理が完了しました。PICKUP_FORCE_PREPARE をオフにします。")
                            try:
                                database.publish_settings({"PICKUP_FORCE_PREPARE": "False"})
                            except Exception as db_err:
                                logger.error("DB設定の PICKUP_FORCE_PREPARE オフ更新に失敗しました: %s", db_err)
                            os.environ["PICKUP_FORCE_PREPARE"] = "False"
                            
            except Exception as err:
                logger.error("新着ピックアップ準備スレッドでエラーが発生しました: %s", err)
                
            # 60秒ごとに確認
            time.sleep(60)

    t = threading.Thread(target=preparer_loop, name="PickupPreparer", daemon=True)
    t.start()
    return t


def start_settings_reloader(database, settings_keys, config, logger, on_settings_updated=None):
    """DB設定をバックグラウンドスレッドで定期的に再ロードし、環境変数に反映する reloader を開始します。"""
    def reloader_loop():
        reloader_logger = getLogger(__name__ + ".settings_reloader")
        reloader_logger.info("バックグラウンドの設定再ロードスレッドを開始しました (確認間隔: 60秒)")
        
        while True:
            time.sleep(60) # 60秒ごとに確認
            try:
                latest_settings = database.get_settings()
                updated_keys = []
                calendar_updated = False
                for key, value in latest_settings.items():
                    if key not in settings_keys:
                        continue
                    if value == "" and key in _REQUIRED_SETTINGS:
                        continue
                    old_val = os.environ.get(key, "")
                    if old_val != value:
                        os.environ[key] = value
                        if key in ("RESERVE_CALENDAR", "RESERVE_BLACKOUTS", "RESERVE_TIMEZONE_OFFSET"):
                            calendar_updated = True
                        if (
                            key in _SENSITIVE_SETTINGS
                            or key in ("RESERVE_CALENDAR", "RESERVE_BLACKOUTS")
                        ):
                            updated_keys.append(f"{key}: updated")
                        else:
                            updated_keys.append(f"{key}: {old_val} -> {value}")
                if updated_keys:
                    if calendar_updated and on_settings_updated is not None:
                        try:
                            on_settings_updated()
                        except Exception as cb_err:
                            reloader_logger.warning("設定更新コールバックの実行に失敗しました: %s", cb_err)
                    update_msg = "DB設定が更新され、環境変数に反映されました:\n" + "\n".join(updated_keys)
                    reloader_logger.info(update_msg)
                    webhook = config("LOGGING_DISCORD_WEBHOOK", default="")
                    if webhook and webhook.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
                        try:
                            resp = requests.post(webhook, json={"content": update_msg}, timeout=10)
                            resp.raise_for_status()
                        except Exception as e:
                            reloader_logger.warning("設定更新のDiscord通知に失敗しました: %s", e)
                else:
                    reloader_logger.debug("DB設定の再確認が完了しました (変更なし)")
            except Exception as err:
                reloader_logger.warning("DB設定の再確認に失敗しました: %s", err)

    t = threading.Thread(target=reloader_loop, name="SettingsReloader", daemon=True)
    t.start()
    return t


def _notify_reserved_slots(current_id, reserved_live_ids, session, logger, database=None):
    notified_ids = set()
    for next_live_id in reserved_live_ids:
        if not isinstance(next_live_id, str):
            continue
        cleaned_id = next_live_id.strip()
        if not cleaned_id or cleaned_id == current_id or cleaned_id in notified_ids:
            continue
        notified_ids.add(cleaned_id)
        message = f"次の放送枠を予約しました: {cleaned_id}"
        try:
            live.showMessage(current_id, message, session)
        except live.NetworkErrors + (RuntimeError, ValueError) as err:
            logger.error("予約完了後の運営コメント通知に失敗しました: %s", err)
        if database is not None and hasattr(database, "publishPublicNotificationAsync"):
            try:
                database.publishPublicNotificationAsync(
                    "live_status",
                    message,
                    {"action": "reserved", "live_id": cleaned_id, "current_live_id": current_id},
                )
            except Exception as err:
                logger.warning("予約完了後の公開通知記録に失敗しました: %s", err)


def _get_existing_quote(live_id, session, is_fresh_frame, logger):
    if is_fresh_frame:
        logger.info("新枠の開始を検知したため、既存引用の確認をスキップします: %s", live_id)
        return None
    return quote.getCurrent(live_id, session)


def _should_skip_live_frame(live_id: str, session, logger) -> bool:
    if not live.isBotManagedLive(live_id, session):
        logger.info("配信枠 (%s) はBot管理外の配信のため、操作をスキップして待機します。", live_id)
        return True
    start_time = live.getStartTime(live_id, session)
    if live.is_blackout_time(start_time):
        logger.info(
            "配信枠 (%s) は放送休止期間中の枠 (%s) のため、操作をスキップして待機します。",
            live_id,
            live.format_local_datetime(start_time),
        )
        return True
    return False


def _build_reservation_mismatch_message(
    next_id: str,
    expected_start: datetime | None,
    actual_start: datetime,
) -> str:
    expected_text = live.format_local_datetime(expected_start)
    actual_text = live.format_local_datetime(actual_start)
    return (
        f"スケジュールと予約済み次枠({next_id})が異なります。"
        f"予定: {expected_text} / 予約済み: {actual_text}。"
        "配信サイト側で手動取消し・変更してください。"
    )


def start_reservation_monitor(
    session,
    config,
    config_bool,
    logger,
    auto_reserved_ids: set[str] | None = None,
    auto_reserved_lock: threading.Lock | None = None,
    database=None,
):
    """Reserve the next slot before the current live ends."""
    def _is_auto_reserved(live_id: str) -> bool:
        if auto_reserved_ids is None:
            return False
        if auto_reserved_lock is not None:
            with auto_reserved_lock:
                return live_id in auto_reserved_ids
        return live_id in auto_reserved_ids

    def _record_auto_reserved(live_ids: list[str]) -> None:
        if auto_reserved_ids is None:
            return
        cleaned = [lid.strip() for lid in live_ids if isinstance(lid, str) and lid.strip()]
        if not cleaned:
            return
        if auto_reserved_lock is not None:
            with auto_reserved_lock:
                auto_reserved_ids.update(cleaned)
        else:
            auto_reserved_ids.update(cleaned)
    def monitor_loop():
        monitor_logger = getLogger(__name__ + ".reservation_monitor")
        monitor_logger.info("次枠予約監視スレッドを開始しました (確認間隔: 15秒)")
        reserved_for_current = None
        last_mismatch = None

        while True:
            try:
                if not config_bool("NUCOSEN_AUTO_RESERVE", default=True):
                    reserved_for_current = None
                    last_mismatch = None
                    time.sleep(15)
                    continue

                current_id, next_id = live.getLives(session)
                now = datetime.now(timezone.utc)
                if current_id is None:
                    reserved_for_current = None
                    last_mismatch = None
                    time.sleep(15)
                    continue

                if not live.isBotManagedLive(current_id, session):
                    reserved_for_current = None
                    last_mismatch = None
                    time.sleep(15)
                    continue

                if next_id is not None:
                    reserved_for_current = None
                    if _is_auto_reserved(next_id) or not live.isBotManagedLive(next_id, session):
                        last_mismatch = None
                        time.sleep(15)
                        continue
                    try:
                        expected_start_no_lead, _ = live.getNextReservationSlot(
                            now=now, include_lead_time=False
                        )
                    except live.NoReservationSlotError:
                        expected_start_no_lead = None
                    try:
                        expected_start_with_lead, _ = live.getNextReservationSlot(
                            now=now, include_lead_time=True
                        )
                    except live.NoReservationSlotError:
                        expected_start_with_lead = None
                    actual_start = live.getStartTime(next_id, session)
                    if actual_start not in (expected_start_no_lead, expected_start_with_lead):
                        mismatch = (current_id, next_id, expected_start_no_lead, actual_start)
                        if mismatch != last_mismatch:
                            message = _build_reservation_mismatch_message(
                                next_id, expected_start_no_lead, actual_start
                            )
                            try:
                                live.showMessage(current_id, message, session)
                            except live.NetworkErrors + (RuntimeError, ValueError) as err:
                                monitor_logger.error(
                                    "次枠の不一致通知に失敗しました: %s", err
                                )
                            last_mismatch = mismatch
                    else:
                        last_mismatch = None
                    time.sleep(15)
                    continue

                last_mismatch = None
                if reserved_for_current == current_id:
                    time.sleep(15)
                    continue

                current_end = live.getEndTime(current_id, session)
                try:
                    lead_minutes = max(0, int(config("RESERVE_MIN_LEAD_MINUTES", default="5")))
                except (TypeError, ValueError):
                    lead_minutes = 5
                trigger_minutes = max(live.RESERVE_BEFORE_END_MINUTES, lead_minutes + 1)
                if live.shouldReserveNextLive(current_end, now, minutes_before_end=trigger_minutes):
                    reserved_live_ids = live.reserveLive(
                        title=config("LIVE_TITLE"),
                        communityId=config("COMMUNITY"),
                        tags=config("TAGS").split(","),
                        session=session,
                    )
                    if reserved_live_ids:
                        reserved_for_current = current_id
                        _record_auto_reserved(reserved_live_ids)
                        _notify_reserved_slots(
                            current_id, reserved_live_ids, session, monitor_logger, database=database
                        )
                time.sleep(15)
            except live.NetworkErrors + (ValueError, RuntimeError) as err:
                monitor_logger.error("次枠予約監視でエラーが発生しました: %s", err)
                time.sleep(15)

    thread = threading.Thread(target=monitor_loop, name="ReservationMonitor", daemon=True)
    thread.start()
    return thread


def run():
    logger = getLogger(__name__)

    try:
        database = db.RestDbIo()
        settings_keys = _SETTINGS_KEYS
        db_settings = database.get_settings()
        _apply_database_settings(db_settings, settings_keys)

        configLoader = AutoConfig(getcwd())

        def config(key, default=""):
            # os.environ を最優先にし、なければ configLoader にフォールバックする
            if key in os.environ:
                return str(os.environ[key])
            return str(configLoader(key, default=default))

        def config_bool(key, default=False):
            if key in os.environ:
                val = os.environ[key]
                return val.lower() in ("true", "1", "t", "y", "yes")
            return configLoader(key, default=default, cast=bool)

        def config_int(key, default=0):
            if key in os.environ:
                try:
                    return int(os.environ[key])
                except (TypeError, ValueError):
                    pass
            try:
                return int(configLoader(key, default=default))
            except (TypeError, ValueError):
                return default

        current_settings = _get_publishable_settings(settings_keys, config)
        database.publish_settings(current_settings)

        cooldown_store = CooldownStore(config_int("COOLDOWN_SIZE", 50))
        cooldown_lock = cooldown_store._lock

        # 新着ピックアップの多重開始防止用（日付文字列, スロットインデックス）
        last_started_slot = (None, None)

        def _send_discord_notification(url: str, content: str):
            if not url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
                logger.warning("無効なDiscord Webhook URLのため通知をスキップしました")
                return
            try:
                resp = requests.post(url, json={"content": content}, timeout=10)
                resp.raise_for_status()
            except requests.RequestException as err:
                status_code = getattr(err.response, "status_code", None)
                if status_code is not None:
                    raise RuntimeError(
                        f"Discord Webhook送信失敗 (HTTP {status_code})"
                    ) from None
                raise RuntimeError("Discord Webhook送信失敗") from None

        def get_specific_video_ids() -> list[str]:
            return [
                (config("MAINTENANCE_VIDEO_ID") or "sm17759202"),
                (config("CLOSING_VIDEO_ID") or "sm17572946")
            ]
        MAINTENANCE, CLOSING = 0, 1

        def get_secret(key: str, default: str = "") -> str:
            """Read secret from {key}_FILE or fallback to {key} environment variable."""
            file_path = config(f"{key}_FILE", default="")
            if file_path:
                p = Path(file_path)
                if p.exists():
                    try:
                        with p.open("r", encoding="utf-8") as f:
                            return f.read().strip()
                    except Exception as e:
                        getLogger(__name__).warning(f"{key}_FILE の読み込みに失敗しました: {e}")
                else:
                    getLogger(__name__).warning(f"{key}_FILE に指定されたパスが見つかりません: {file_path}")
            return config(key, default=default)

        # Allow authentication via an access token extracted from cookies
        # (set the environment variable `NICO_TOKEN` or `NICO_TOKEN_FILE` to the `user_session` value),
        # or by reusing a previously saved cookie file (`NICO_COOKIE_FILE`).
        token = get_secret("NICO_TOKEN")
        cookie_file = config("NICO_COOKIE_FILE", default="")
        
        def _get_login_info():
            return get_secret("NICO_ID"), get_secret("NICO_PW"), get_secret("NICO_TFA")

        logininfo = _get_login_info()

        if token:
            session = sessionCookie.Session.from_access_token(token, *logininfo)
        elif cookie_file:
            p = Path(cookie_file)
            if p.exists():
                try:
                    session = sessionCookie.Session.from_cookie_file(cookie_file, *logininfo)
                except (ValueError, FileNotFoundError) as e:
                    raise sessionCookie.AuthenticationError(
                        f"クッキーファイルが無効です ({cookie_file}): {e}"
                    ) from e
            else:
                raise sessionCookie.AuthenticationError(
                    f"クッキーファイルが見つかりません ({cookie_file})。NICO_TOKEN (または NICO_TOKEN_FILE) を設定するか、有効なクッキーファイルを配置してください。"
                )
        else:
            raise sessionCookie.AuthenticationError(
                "認証情報が設定されていません。NICO_TOKEN (または NICO_TOKEN_FILE) か NICO_COOKIE_FILE を設定してください。"
            )
        logger.debug("チャンネルループ開始")

        preloader_wake_event = threading.Event()
        pickup_transition_lock = threading.Lock()
        auto_reserved_ids: set[str] = set()
        auto_reserved_lock = threading.Lock()
        event_coordinator = EventPickupCoordinator()
        current_live_id_ref: list[str | None] = [None]

        def _notify_event_discord(message: str) -> None:
            webhook = config("LOGGING_DISCORD_WEBHOOK", default="")
            if webhook:
                _send_discord_notification(webhook, message)

        # バックグラウンドでキュー監視・補充スレッドを起動
        start_queue_preloader(
            database,
            session,
            cooldown_store,
            cooldown_lock,
            config,
            event_coordinator=event_coordinator,
            wake_event=preloader_wake_event,
            current_live_id_getter=lambda: current_live_id_ref[0],
            notify_discord=_notify_event_discord,
            pickup_transition_lock=pickup_transition_lock,
        )

        # バックグラウンドで新着ピックアップキュー準備スレッドを起動
        start_pickup_preparer(database, session, config)

        # バックグラウンドでDB設定の定期更新スレッドを起動
        start_settings_reloader(
            database,
            settings_keys,
            config,
            logger,
            on_settings_updated=preloader_wake_event.set,
        )

        start_reservation_monitor(
            session,
            config,
            config_bool,
            logger,
            auto_reserved_ids=auto_reserved_ids,
            auto_reserved_lock=auto_reserved_lock,
            database=database,
        )

        comment_request_stop = None
        pending_reservation_notifications = []
        quoted_video_count = 0
        previous_live_id = None
        while True:
            is_fresh_frame = False
            logger.debug("現枠・次枠の確保開始")
            liveIDs = live.getLives(session)
            if previous_live_id is not None and liveIDs[0] == previous_live_id:
                logger.info("前枠 (%s) の終了反映を待機しています。", previous_live_id)
                for _ in range(6):
                    clock.waitUntil(datetime.now(timezone.utc) + timedelta(seconds=5))
                    liveIDs = live.getLives(session)
                    if liveIDs[0] != previous_live_id:
                        break
            if liveIDs[0] is not None and _should_skip_live_frame(liveIDs[0], session, logger):
                clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                continue
            if liveIDs[0] is None:
                if liveIDs[1] is None:
                    logger.warning("W0L 枠未検出")
                    if config_bool("NUCOSEN_AUTO_RESERVE", default=True):
                        logger.info("現枠・次枠がないため、初回枠を確保します。")
                        reserved = live.reserveLive(
                            title=config("LIVE_TITLE"),
                            communityId=config("COMMUNITY"),
                            tags=config("TAGS").split(","),
                            session=session
                        )
                        if reserved:
                            with auto_reserved_lock:
                                auto_reserved_ids.update(
                                    lid.strip() for lid in reserved if isinstance(lid, str) and lid.strip()
                                )
                        pending_reservation_notifications.extend(reserved)
                        liveIDs = live.getLives(session)
                        if liveIDs[0] is None and liveIDs[1] is None:
                            logger.warning("予約枠を確認できません。60秒後に再確認します。")
                            clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                            continue
                    else:
                        logger.info(
                            "自動枠取りは無効です。現在および次の枠が存在しないため、60秒後に再試行します。"
                        )
                        clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                        continue
                nextLive: str | None = liveIDs[0] or liveIDs[1]
                if nextLive is None:
                    raise Exception("V10 予約確認エラー")
                if _should_skip_live_frame(nextLive, session, logger):
                    clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                    continue
                nextLiveBegin = live.getStartTime(nextLive, session)
                clock.waitUntil(nextLiveBegin)
                is_fresh_frame = True
                for i in range(6):
                    liveIDs = live.getLives(session)
                    if liveIDs[0] is not None:
                        break
                    if i < 5:
                        logger.info("現枠の開始を待機しています。10秒後に再試行します。")
                        clock.waitUntil(datetime.now(timezone.utc) + timedelta(seconds=10))
                if liveIDs[0] is None:
                    logger.warning("現枠の開始を確認できないため、60秒後に再確認します。")
                    clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                    continue
            elif liveIDs[1] is None:
                if config_bool("NUCOSEN_AUTO_RESERVE", default=True):
                    logger.info("次枠予約は現在枠終了10分前の監視スレッドが実行します。")
                else:
                    logger.info("自動枠取りは無効です。次枠の予約はスキップします。")

            if liveIDs[0] is None or _should_skip_live_frame(liveIDs[0], session, logger):
                clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                continue
            if previous_live_id is not None and liveIDs[0] is not None and liveIDs[0] != previous_live_id:
                is_fresh_frame = True
            logger.info("現枠: {0}, 次枠: {1}".format(liveIDs[0], liveIDs[1]))

            logger.debug("現存する引用状態の処理")
            currentLiveEnd = live.getEndTime(liveIDs[0], session)
            currentQuote = _get_existing_quote(liveIDs[0], session, is_fresh_frame, logger)
            if currentQuote is not None:
                if currentQuote == get_specific_video_ids()[MAINTENANCE]:
                    logger.info("メンテナンス動画の引用を検知しました")
                    database.clearNowPlaying()
                elif currentQuote == get_specific_video_ids()[CLOSING]:
                    logger.info("エンディング動画の引用を検知しました")
                    if liveIDs[1] is None or _should_skip_live_frame(liveIDs[1], session, logger):
                        logger.info(
                            "次枠が未予約またはBot管理外・休止期間のため、現在の枠終了まで待機します。"
                        )
                        clock.waitUntil(currentLiveEnd)
                        database.clearNowPlaying()
                        previous_live_id = liveIDs[0]
                        continue
                    else:
                        nextLiveBegin = live.getStartTime(liveIDs[1], session)
                        clock.waitUntil(currentLiveEnd)
                        if not config_bool("NUCOSEN_AUTO_RESERVE", default=True):
                            logger.info(
                                "自動枠取りは無効です。次枠は手動で予約してください。"
                            )
                        database.clearNowPlaying()
                        clock.waitUntil(nextLiveBegin)
                        previous_live_id = liveIDs[0]
                        continue
                else:
                    logger.info("一般動画の引用を検知しました: {0}".format(currentQuote))
                    quote.stop(liveIDs[0], session)
                    maintenanceSpan = quote.once(
                        liveIDs[0], get_specific_video_ids()[MAINTENANCE], session)
                    maintenanceEnd = datetime.now(
                        timezone.utc) + maintenanceSpan
                    logger.error("E30 引用停止 {0}".format(currentQuote))
                    emergencyStopMessage = \
                        str(config("NUCOSEN_MAINTENANCE_MESSAGE"))\
                        or "システムが異常停止したため、自動回復機能により復旧しました。\n" +\
                        "ご迷惑をおかけし大変申し訳ございません。まもなく再開いたします。"
                    database.clearNowPlaying()
                    try:
                        live.showMessage(
                            liveIDs[0], emergencyStopMessage, session)
                    except sessionCookie.AuthenticationError:
                        raise
                    except Exception as err:
                        logger.warning("緊急復旧メッセージの送信に失敗しました: %s", err)
                    clock.waitUntil(maintenanceEnd)

            currentLiveId = liveIDs[0]
            if currentLiveId is None:
                raise RuntimeError("V10 現枠IDを取得できません")
            current_live_id_ref[0] = currentLiveId
            if pending_reservation_notifications:
                _notify_reserved_slots(
                    currentLiveId,
                    pending_reservation_notifications,
                    session,
                    logger,
                    database=database,
                )
                pending_reservation_notifications.clear()
            logger.info("放送の準備が整いました: {0}".format(currentLiveId))

            def _get_active_event_for_request():
                try:
                    return live.get_active_event_pickup()
                except Exception:
                    return event_coordinator.get_current_event()

            def send_request_reply(live_id: str, comment_no: int, message: str) -> None:
                live.showMessage(live_id, f">>{comment_no} {message}", session)

            def validate_comment_request(video_id: str) -> str | None:
                if (
                    config_bool("COOLDOWN_AFFECTS_REQUESTS", default=False)
                    and cooldown_store.contains(video_id)
                ):
                    logger.info(
                        "コメントリクエストをクールダウン履歴により受付時に拒否しました: %s",
                        video_id,
                    )
                    return "最近再生されたばかりのため、リクエストを受け付けられません"

                request_tags = [
                    tag.strip()
                    for tag in config("REQTAGS", "").split(",")
                    if tag.strip()
                ]
                request_tags_exact = [
                    tag.strip()
                    for tag in config("REQTAGS_EXACT", "").split(",")
                    if tag.strip()
                ]
                request_tags, request_tags_exact = _merge_request_tags(
                    request_tags,
                    request_tags_exact,
                    _get_active_event_for_request(),
                )
                ng_tags_list = [
                    tag.strip()
                    for tag in config("NG_TAGS", "").split(",")
                    if tag.strip()
                ]
                ng_tags_exact_set = {
                    tag.strip()
                    for tag in config("NG_TAGS_EXACT", "").split(",")
                    if tag.strip()
                }
                if (
                    not request_tags
                    and not request_tags_exact
                    and not ng_tags_list
                    and not ng_tags_exact_set
                ):
                    return None

                try:
                    video_tags = quote.getThumbInfo(video_id).get("tags", [])
                except (
                    requests.RequestException,
                    ValueError,
                    ParseError,
                ) as err:
                    logger.warning(
                        "コメントリクエスト動画の必須タグを確認できません: %s (%s)",
                        video_id,
                        err,
                    )
                    return "必須タグを確認できなかったため、リクエストを受け付けられません"

                if (ng_tags_list or ng_tags_exact_set) and quote.hasNgTag(
                    video_tags, set(ng_tags_list), ng_tags_exact_set
                ):
                    logger.info(
                        "コメントリクエストをNGタグ条件により受付時に拒否しました: %s",
                        video_id,
                    )
                    return "NGタグが含まれているため、リクエストを受け付けられません"

                if (request_tags or request_tags_exact) and not personality.matchesRequestTags(
                    video_tags, request_tags, request_tags_exact
                ):
                    logger.info(
                        "コメントリクエストを必須タグ条件により受付時に拒否しました: %s",
                        video_id,
                    )
                    return "リクエスト対象のタグが含まれていません"
                return None

            def _filter_cooldown_requests(request_ids: list[str] | None) -> list[str] | None:
                if not request_ids or not config_bool("COOLDOWN_AFFECTS_REQUESTS", default=False):
                    return request_ids
                cooldown_set = set(cooldown_store.snapshot())
                filtered: list[str] = []
                for req in request_ids:
                    if req in cooldown_set:
                        logger.info(
                            "リクエストをクールダウン履歴によりキュー登録前に除外しました: %s",
                            req,
                        )
                        comment_requests = database.popCommentRequestNumbers(req)
                        comment_listener.reply_to_requests(
                            comment_requests,
                            send_request_reply,
                            "最近再生されたばかりのため、今回は再生できませんでした",
                        )
                    else:
                        filtered.append(req)
                return filtered or None

            def enqueue_tag_matched_requests(request_ids: list[str]) -> None:
                request_tags = [
                    tag.strip()
                    for tag in config("REQTAGS", "").split(",")
                    if tag.strip()
                ]
                request_tags_exact = [
                    tag.strip()
                    for tag in config("REQTAGS_EXACT", "").split(",")
                    if tag.strip()
                ]
                request_tags, request_tags_exact = _merge_request_tags(
                    request_tags,
                    request_tags_exact,
                    _get_active_event_for_request(),
                )
                tag_lookup_errors: dict[str, Exception] = {}

                def get_video_tags(video_id: str) -> list[str]:
                    try:
                        return quote.getThumbInfo(video_id).get("tags", [])
                    except (
                        requests.RequestException,
                        ValueError,
                        ParseError,
                    ) as err:
                        tag_lookup_errors[video_id] = err
                        return []

                matched_request_ids, rejected_request_ids = (
                    personality.filterRequestVideos(
                        request_ids,
                        request_tags,
                        request_tags_exact,
                        get_video_tags,
                    )
                )
                for video_id in rejected_request_ids:
                    logger.info(
                        "リクエストを必須タグ条件でキュー登録前に除外しました: %s",
                        video_id,
                    )
                    tag_lookup_error = tag_lookup_errors.get(video_id)
                    if tag_lookup_error is not None:
                        logger.warning(
                            "リクエスト動画の必須タグを確認できず、キュー登録を見送りました: %s (%s)",
                            video_id,
                            tag_lookup_error,
                        )
                    comment_requests = database.popCommentRequestNumbers(video_id)
                    comment_listener.reply_to_requests(
                        comment_requests,
                        send_request_reply,
                        (
                            "タグを確認できなかったため、今回は再生できませんでした"
                            if tag_lookup_error is not None
                            else "リクエスト対象のタグが含まれていません"
                        ),
                    )

                if matched_request_ids:
                    database.priorityEnqueueByList(matched_request_ids)

            if comment_request_stop is not None:
                comment_request_stop.set()
            comment_request_stop, _ = comment_listener.start_comment_listener(
                currentLiveId,
                session,
                database,
                send_request_reply,
                validate_comment_request,
            )

            is_first_video = (currentQuote is None) and is_fresh_frame
            is_fresh_frame = False
            active_auto_pickup_end: datetime | None = None
            opening_fallback_unquotable = False
            while True:
                active_event = event_coordinator.sync(
                    live_id=currentLiveId,
                    session=session,
                    database=database,
                    config=config,
                    wake_preloader=preloader_wake_event,
                    notify_discord=_notify_event_discord,
                    logger=logger,
                )

                nextVideoId = None
                is_requested = False
                is_opening = is_first_video
                is_opening_fallback = False

                # 動画が決定するまで繰り返すセーフティループ
                last_wait_comment_time = datetime.min
                while nextVideoId is None:
                    try:
                        if is_first_video and config("OPENING_VIDEO_ID"):
                            nextVideoId = config("OPENING_VIDEO_ID")
                        else:
                            db_requests = _filter_cooldown_requests(database.getAndResetRequests())
                            if db_requests is not None:
                                enqueue_tag_matched_requests(db_requests)

                            nextVideoId = database.dequeue()
                            is_requested = database.wasLastDequeuedRequest()
                            if nextVideoId is None:
                                logger.debug("キューが空なので補充を行います")
                                request_ids = _filter_cooldown_requests(database.getAndResetRequests())
                                if request_ids is not None:
                                    enqueue_tag_matched_requests(request_ids)
                                    nextVideoId = database.dequeue()
                                    is_requested = database.wasLastDequeuedRequest()

                            if nextVideoId is None:
                                category_tags_list = [c.strip() for c in config("CATEGORY_TAGS", "").split(",") if c.strip()]
                                genre_tags_list = [c.strip() for c in config("GENRE_TAGS", "").split(",") if c.strip()]
                                req_tags_exact = [t.strip() for t in config("REQTAGS_EXACT", "").split(",") if t.strip()]
                                ng_tags_exact_set = set(t.strip() for t in config("NG_TAGS_EXACT", "").split(",") if t.strip())
                                history_copy = cooldown_store.snapshot()
                                pickup_now = config_bool("PICKUP_MODE_ACTIVE", default=False)
                                selection = None
                                if pickup_now:
                                    try:
                                        max_age_hours = max(1, config_int("PICKUP_MAX_AGE_HOURS", 24))
                                        arrivals = personality.selectNewArrivals(
                                            tags=config("REQTAGS").split(","),
                                            session=session,
                                            limit=1,
                                            ngTags=set(config("NG_TAGS").split(",")),
                                            cooldownVideos=set(history_copy),
                                            categoryTags=category_tags_list,
                                            genreTags=genre_tags_list,
                                            exactTags=req_tags_exact,
                                            ngTagsExact=ng_tags_exact_set,
                                            maxAgeHours=max_age_hours,
                                        )
                                        if arrivals:
                                            selection = arrivals[0]
                                    except Exception as pickup_err:
                                        logger.warning("緊急新着選出に失敗しました。通常ランダム選出にフォールバックします: %s", pickup_err)
                                if selection is None:
                                    if active_event is not None:
                                        selection, _, _ = personality.randomSelectionWithEventPickup(
                                            config("REQTAGS").split(","),
                                            session,
                                            set(config("NG_TAGS").split(",")),
                                            set(history_copy),
                                            categoryTags=category_tags_list,
                                            genreTags=genre_tags_list,
                                            exactTags=req_tags_exact,
                                            ngTagsExact=ng_tags_exact_set,
                                            eventTags=list(active_event.tags),
                                            eventExactTags=list(active_event.exact_tags),
                                            eventProbability=active_event.probability,
                                        )
                                    else:
                                        selection, _ = personality.randomSelection(
                                            config("REQTAGS").split(","), session, set(config("NG_TAGS").split(",")), set(history_copy), categoryTags=category_tags_list, genreTags=genre_tags_list, exactTags=req_tags_exact, ngTagsExact=ng_tags_exact_set)
                                nextVideoId = selection
                    except sessionCookie.AuthenticationError:
                        raise
                    except Exception as err:
                        logger.warning("動画の取得または緊急補充に失敗しました: %s", err)
                        nextVideoId = None

                    # それでも動画が見つからない（空）場合のセーフティ
                    if nextVideoId is None:
                        # 1. オープニング動画が設定されていれば、時間稼ぎとして引用
                        opening_video = config("OPENING_VIDEO_ID")
                        if opening_video and not opening_fallback_unquotable:
                            logger.info("キューが空のため、時間稼ぎとしてオープニング動画 (%s) を再生します", opening_video)
                            nextVideoId = opening_video
                            is_opening_fallback = True
                            break

                        # 2. オープニング動画もない場合は、キュー補充を待機
                        now = datetime.now()
                        if (now - last_wait_comment_time).total_seconds() >= 60:
                            wait_msg = "【お知らせ】現在リクエスト動画の補充を待機しています... (リクエスト歓迎！)"
                            try:
                                live.showMessage(currentLiveId, wait_msg, session)
                            except sessionCookie.AuthenticationError:
                                raise
                            except Exception as e:
                                logger.warning("待機メッセージのコメント送信に失敗しました: %s", e)
                            last_wait_comment_time = now

                        logger.info("再生可能な動画がないため、10秒間待機します...")
                        clock.waitUntil(datetime.now(timezone.utc) + timedelta(seconds=10))
                            
                videoDetail = None
                if (
                    is_requested
                    and not database.wasLastDequeuedRequestTagsValidated()
                ):
                    request_tags = [
                        tag.strip()
                        for tag in config("REQTAGS", "").split(",")
                        if tag.strip()
                    ]
                    request_tags_exact = [
                        tag.strip()
                        for tag in config("REQTAGS_EXACT", "").split(",")
                        if tag.strip()
                    ]
                    request_tags, request_tags_exact = _merge_request_tags(
                        request_tags,
                        request_tags_exact,
                        _get_active_event_for_request(),
                    )
                    if request_tags or request_tags_exact:
                        try:
                            videoDetail = quote.getThumbInfo(nextVideoId)
                        except (
                            requests.RequestException,
                            ValueError,
                            ParseError,
                        ) as err:
                            logger.warning(
                                "リクエスト動画の必須タグを確認できません: %s (%s)",
                                nextVideoId,
                                err,
                            )
                            comment_requests = database.popCommentRequestNumbers(
                                nextVideoId
                            )
                            comment_listener.reply_to_requests(
                                comment_requests,
                                send_request_reply,
                                "タグを確認できなかったため、今回は再生できませんでした",
                            )
                            continue

                        if not personality.matchesRequestTags(
                            videoDetail.get("tags", []),
                            request_tags,
                            request_tags_exact,
                        ):
                            logger.info(
                                "リクエストを必須タグ条件で除外しました: %s",
                                nextVideoId,
                            )
                            comment_requests = database.popCommentRequestNumbers(
                                nextVideoId
                            )
                            comment_listener.reply_to_requests(
                                comment_requests,
                                send_request_reply,
                                "リクエスト対象のタグが含まれていません",
                            )
                            continue

                logger.info("引用を開始します: {0}".format(nextVideoId))
                currentLiveEnd = live.getEndTime(currentLiveId, session)
                ng_tags_exact_set = set(t.strip() for t in config("NG_TAGS_EXACT", "").split(",") if t.strip())
                videoInfo = quote.getVideoInfo(nextVideoId, session, set(config("NG_TAGS").split(",")), ngTagsExact=ng_tags_exact_set)
                if videoInfo[0] is False:
                    logger.warning("V20 引用不能エラーのためスキップします: {0} {1}".format(nextVideoId, currentLiveId))
                    if is_opening:
                        is_first_video = False
                    if is_opening_fallback:
                        opening_fallback_unquotable = True

                    comment_requests = database.popCommentRequestNumbers(nextVideoId)
                    comment_listener.reply_to_unquotable_requests(
                        comment_requests, send_request_reply
                    )

                    if is_requested:
                        reject_msg_nico = "リクエスト動画({0})は引用不可のためスキップしました。".format(nextVideoId)
                        reject_msg_discord = "⚠️ リクエストスキップ: 動画 `{0}` は引用不許可またはNGタグが含まれているためスキップされました。".format(nextVideoId)

                        if not comment_requests:
                            try:
                                live.showMessage(currentLiveId, reject_msg_nico, session)
                            except sessionCookie.AuthenticationError:
                                raise
                            except Exception as err:
                                logger.warning("スキップ通知のニコ生コメント送信に失敗しました: %s", err)

                        webhook = config("DISCORD_VIDEOINFO_WEBHOOK", default="") or config("LOGGING_DISCORD_WEBHOOK", default="")
                        if webhook:
                            try:
                                _send_discord_notification(webhook, reject_msg_discord)
                            except Exception as err:
                                logger.warning("スキップ通知のDiscord送信に失敗しました: %s", err)
                        database.publishPublicNotificationAsync(
                            "request_skip",
                            reject_msg_discord,
                            {"videoId": nextVideoId, "live_id": currentLiveId, "reason": "unquotable_or_ng"},
                        )

                    continue
                opening_fallback_unquotable = False
                database.popCommentRequestNumbers(nextVideoId)
                if datetime.now(timezone.utc) + videoInfo[1] > currentLiveEnd - timedelta(minutes=1):
                    logger.info("引用アボート: 時間内に引用が終了しない見込みです")
                    if (
                        nextVideoId not in get_specific_video_ids()
                        and nextVideoId != config("OPENING_VIDEO_ID")
                    ):
                        database.priorityEnqueueAsync(
                            nextVideoId,
                            is_request=is_requested,
                            tags_validated=database.wasLastDequeuedRequestTagsValidated(),
                        )
                    try:
                        quote.loop(
                            currentLiveId, get_specific_video_ids()[CLOSING], session)
                    except sessionCookie.AuthenticationError:
                        raise
                    except Exception as err:
                        logger.warning("エンディング動画の引用開始に失敗しました: %s", err)
                    database.clearNowPlaying()
                    closing_msg = (
                        config("NUCOSEN_CLOSING_MESSAGE")
                        or "この枠の放送は終了しました。\nご視聴ありがとうございました。"
                    )
                    try:
                        live.showMessage(
                            currentLiveId,
                            closing_msg,
                            session, permanent=True)
                    except sessionCookie.AuthenticationError:
                        raise
                    except Exception as err:
                        logger.warning("エンディングメッセージの送信に失敗しました: %s", err)
                    database.publishPublicNotificationAsync(
                        "live_status",
                        closing_msg,
                        {"action": "closing", "live_id": currentLiveId},
                    )
                    clock.waitUntil(currentLiveEnd)
                    break
                # --- 新着ピックアップモード制御 ---
                is_special = nextVideoId in get_specific_video_ids() or nextVideoId == config("OPENING_VIDEO_ID")
                pickup_active = config("PICKUP_MODE_ACTIVE", "False").lower() in ("true", "1", "t", "y", "yes")
                if not pickup_active:
                    active_auto_pickup_end = None

                def get_pickup_slots() -> list[tuple[datetime, datetime, int]]:
                    """PICKUP_START_TIME と PICKUP_END_TIME から本日（または跨ぎ）の複数の時間枠（UTC）のリストを生成します。"""
                    starts = [s.strip() for s in config("PICKUP_START_TIME", default="19:00").split(",") if s.strip()]
                    ends = [e.strip() for e in config("PICKUP_END_TIME", default="21:00").split(",") if e.strip()]
                    
                    if len(starts) != len(ends):
                        logger.warning(
                            "設定エラー: PICKUP_START_TIME (要素数 %d) と PICKUP_END_TIME (要素数 %d) の数が一致しません。短い方に合わせて処理されます。",
                            len(starts), len(ends)
                        )
                    
                    slots = []
                    
                    jst = timezone(timedelta(hours=9))
                    now_jst = datetime.now(jst)
                    
                    for idx, (s_str, e_str) in enumerate(zip(starts, ends)):
                        try:
                            s_h, s_m = map(int, s_str.split(":"))
                            e_h, e_m = map(int, e_str.split(":"))
                        except Exception:
                            continue
                        
                        # 当日開始のスロット
                        start_jst = now_jst.replace(hour=s_h, minute=s_m, second=0, microsecond=0)
                        end_jst = now_jst.replace(hour=e_h, minute=e_m, second=0, microsecond=0)
                        if end_jst < start_jst:
                            end_jst += timedelta(days=1)
                            
                        slots.append((start_jst.astimezone(timezone.utc), end_jst.astimezone(timezone.utc), idx))
                        
                        # 前日開始のスロット（日またぎ対応）
                        start_prev = start_jst - timedelta(days=1)
                        end_prev = end_jst - timedelta(days=1)
                        slots.append((start_prev.astimezone(timezone.utc), end_prev.astimezone(timezone.utc), idx))
                    return slots

                pickup_slots = get_pickup_slots()
                now_utc = datetime.now(timezone.utc)
                target_end_time = now_utc + videoInfo[1]

                # 1. 開始判定：「次の引用でピックアップモードのいずれかの開始時刻を超えそうになると」
                if not pickup_active and not is_special and active_event is None:
                    active_slot = None
                    active_slot_idx = None
                    active_slot_key = None

                    for slot_start, slot_end, idx in pickup_slots:
                        if now_utc < slot_end and target_end_time >= slot_start:
                            # スロット開始予定日のローカル日付を一意なキーとして、日付またぎ時の多重開始を防ぐ
                            slot_start_jst = slot_start.astimezone(timezone(timedelta(hours=9)))
                            slot_key = slot_start_jst.strftime("%Y-%m-%d")
                            if last_started_slot != (slot_key, idx):
                                active_slot = (slot_start, slot_end)
                                active_slot_idx = idx
                                active_slot_key = slot_key
                                break
                            
                    if active_slot and database.getPickupQueueCount() > 0:
                        logger.info("新着ピックアップモードの開始条件を検知しました。スロット [%d]: %s 〜 %s", active_slot_idx, active_slot[0], active_slot[1])
                        backup_done = False
                        try:
                            with pickup_transition_lock:
                                # 先に開始済みスロットを記録して、多重開始を防ぐ
                                last_started_slot = (active_slot_key, active_slot_idx)

                                # 先にフラグをアクティブにし、Preloaderによる通常補充との競合を回避
                                database.publish_settings({"PICKUP_MODE_ACTIVE": "True"})
                                os.environ["PICKUP_MODE_ACTIVE"] = "True"
                                pickup_active = True

                                # 現在のキューを退避し、新着ピックアップと入れ替え
                                database.backupCurrentQueue()
                                backup_done = True
                                database.replaceQueueWithPickup()
                                active_auto_pickup_end = active_slot[1]

                            # 運営コメントで通知
                            start_msg = "【運営からのお知らせ】次の動画より、前日のニコニコ新着動画をお届けする「新着ピックアップモード」を開始します！通常のリクエスト動画も割り込んで優先再生されます。"
                            try:
                                live.showMessage(currentLiveId, start_msg, session)
                            except sessionCookie.AuthenticationError:
                                raise
                            except Exception as notify_err:
                                logger.warning("新着ピックアップ開始通知の送信に失敗しました: %s", notify_err)
                            database.publishPublicNotificationAsync(
                                "pickup",
                                start_msg,
                                {"action": "start", "live_id": currentLiveId},
                            )
                        except sessionCookie.AuthenticationError:
                            raise
                        except Exception as e:
                            logger.error("新着ピックアップモードの開始処理中に例外が発生しました。ロールバックを実行します: %s", e)
                            # 例外時は記録をリセット
                            last_started_slot = (None, None)
                            active_auto_pickup_end = None
                            if backup_done:
                                try:
                                    # バックアップから通常キューを復元（ロールバック）
                                    database.restoreBackupQueue()
                                except Exception as restore_err:
                                    logger.critical("ロールバック中のキュー復元に失敗しました: %s", restore_err)
                            else:
                                logger.info("バックアップが未作成のため、ロールバックでのキュー復元はスキップします。")
                            
                            # フラグを False に戻す
                            try:
                                database.publish_settings({"PICKUP_MODE_ACTIVE": "False"})
                            except Exception as db_err:
                                logger.error("ロールバック中のフラグ更新失敗: %s", db_err)
                            os.environ["PICKUP_MODE_ACTIVE"] = "False"
                            pickup_active = False

                # 2. 終了判定：自動開始した新着ピックアップのみ、終了時刻で通常運用へ戻す
                elif pickup_active and not is_special and active_auto_pickup_end is not None:
                    is_end_time_over = (now_utc >= active_auto_pickup_end) or (target_end_time >= active_auto_pickup_end)

                    if is_end_time_over:
                        logger.info("新着ピックアップモードの終了条件を検知しました。キューの復元を行います。")
                        try:
                            # 運営コメントで通知
                            end_msg = "【運営からのお知らせ】この動画をもちまして「新着ピックアップモード」を終了し、通常運用（通常リクエストおよびランダム再生）に戻ります。ご視聴ありがとうございました！"
                            try:
                                live.showMessage(currentLiveId, end_msg, session)
                            except sessionCookie.AuthenticationError:
                                raise
                            except Exception as notify_err:
                                logger.warning("新着ピックアップ終了通知の送信に失敗しました: %s", notify_err)
                            database.publishPublicNotificationAsync(
                                "pickup",
                                end_msg,
                                {"action": "end", "live_id": currentLiveId},
                            )

                            with pickup_transition_lock:
                                # バックアップした通常キューを復元
                                database.restoreBackupQueue()
                        except sessionCookie.AuthenticationError:
                            raise
                        except Exception as e:
                            logger.error("新着ピックアップモードの終了・キュー復元処理中に例外が発生しました: %s", e)
                        finally:
                            active_auto_pickup_end = None
                            # 例外が発生した場合でも、放送継続を優先するため確実にフラグを False に戻して自動補充を再開する
                            try:
                                database.publish_settings({"PICKUP_MODE_ACTIVE": "False"})
                            except Exception as db_err:
                                logger.error("DB設定のPICKUP_MODE_ACTIVE更新に失敗しました: %s", db_err)
                            os.environ["PICKUP_MODE_ACTIVE"] = "False"
                            pickup_active = False
                # ----------------------------------

                try:
                    quote.once(
                        currentLiveId,
                        nextVideoId,
                        session,
                        skip_stop=is_opening,
                        known_length=videoInfo[1],
                    )
                except sessionCookie.AuthenticationError:
                    raise
                except Exception as err:
                    logger.error("動画の引用開始に失敗しました (%s): %s", nextVideoId, err)
                    is_first_video = False
                    continue

                # 引用開始直後に再生終了見込み時刻を確定させる
                target_end_time = datetime.now(timezone.utc) + videoInfo[1]
                quoted_video_count += 1
                if quoted_video_count % 5 == 0:
                    try:
                        live.showMessage(
                            currentLiveId,
                            "リクエストは、sm/nmから始まる動画ID（例: sm123）をコメントに投稿しても可能です。",
                            session,
                        )
                    except sessionCookie.AuthenticationError:
                        raise
                    except Exception as err:
                        logger.warning(
                            "リクエスト方法の運営コメント送信に失敗しました: %s",
                            err,
                        )

                def _ensure_video_detail() -> dict | None:
                    nonlocal videoDetail
                    if videoDetail is None or videoDetail.get("id") != nextVideoId:
                        videoDetail = quote.getThumbInfo(nextVideoId)
                    return videoDetail

                if config_bool("DISCORD_ON_VIDEOINFO", default=False):
                    webhook = config("DISCORD_VIDEOINFO_WEBHOOK", default="") or config("LOGGING_DISCORD_WEBHOOK", default="")
                    if webhook:
                        try:
                            detail = _ensure_video_detail()
                            discordMessage = _build_video_info_message(
                                config("DISCORD_VIDEOINFO_TEXT", default="再生中:{title}\nhttps://nico.ms/{id} #{id}\n再生時間:{length} 再生数:{view} コメント:{comment} マイリスト:{mylist}"),
                                detail
                            )
                            _send_discord_notification(webhook, discordMessage)
                        except Exception as err:
                            logger.warning("Discord動画情報送信に失敗しました: %s", err)
                    else:
                        logger.warning("DISCORD_ON_VIDEOINFO が有効ですが、DISCORD_VIDEOINFO_WEBHOOK または LOGGING_DISCORD_WEBHOOK が設定されていません。")

                try:
                    detail = _ensure_video_detail()
                    public_video_msg = _build_video_info_message(
                        config("DISCORD_VIDEOINFO_TEXT", default="再生中:{title}\nhttps://nico.ms/{id} #{id}\n再生時間:{length} 再生数:{view} コメント:{comment} マイリスト:{mylist}"),
                        detail,
                    )
                    video_payload = {
                        "id": detail.get("id", nextVideoId),
                        "title": detail.get("title", ""),
                        "length": detail.get("length", ""),
                        "view_counter": detail.get("view_counter", 0),
                        "comment_num": detail.get("comment_num", 0),
                        "mylist_counter": detail.get("mylist_counter", 0),
                        "description": detail.get("description", ""),
                        "user_nickname": detail.get("user_nickname", ""),
                        "thumbnail_url": detail.get("thumbnail_url", ""),
                        "url": f"https://nico.ms/{detail.get('id', nextVideoId)}",
                        "live_id": currentLiveId,
                        "is_request": bool(is_requested),
                    }
                    database.publishPublicNotificationAsync("videoinfo", public_video_msg, video_payload)
                except Exception as err:
                    logger.warning("公開動画情報通知の記録に失敗しました: %s", err)

                if config_bool("BROADCASTER_ON_VIDEOINFO", default=False):
                    try:
                        detail = _ensure_video_detail()
                        broadcasterMessage = _build_video_info_message(
                            config("BROADCASTER_VIDEOINFO_TEXT", default="放送者コメント:{title}\n再生時間:{length} 再生数:{view} コメント:{comment} マイリスト:{mylist}"),
                            detail
                        )
                        live.showMessage(currentLiveId, broadcasterMessage, session)
                    except sessionCookie.AuthenticationError:
                        raise
                    except Exception as err:
                        logger.warning("放送者コメント動画情報送信に失敗しました: %s", err)
                title = None
                thumbnail_url = None
                try:
                    detail = _ensure_video_detail()
                    title = detail.get("title")
                    thumbnail_url = detail.get("thumbnail_url")
                except Exception as err:
                    logger.warning("引用履歴用の動画情報取得に失敗しました: %s", err)
                    if videoInfo and len(videoInfo) > 2 and videoInfo[2]:
                        parts = videoInfo[2].split(" / ")
                        if len(parts) > 1:
                            title = parts[0]
                
                database.recordQuotedVideo(nextVideoId, currentLiveId, title=title, thumbnailUrl=thumbnail_url)
                current_cooldown_size = max(0, config_int("COOLDOWN_SIZE", 50))
                if nextVideoId not in get_specific_video_ids():
                    cooldown_store.record(nextVideoId, current_cooldown_size)
                duration_seconds = int(videoInfo[1].total_seconds())
                nowplaying_doc_id = database.updateNowPlaying(nextVideoId, videoInfo[2], duration_seconds)
                try:
                    live.showMessage(currentLiveId, videoInfo[2], session)
                except sessionCookie.AuthenticationError:
                    raise
                except Exception as err:
                    logger.warning("再生中タイトルの運営コメント送信に失敗しました: %s", err)

                if is_opening:
                    if config("NUCOSEN_OPENING_MESSAGE"):
                        try:
                            live.showMessage(currentLiveId, config("NUCOSEN_OPENING_MESSAGE"), session)
                        except sessionCookie.AuthenticationError:
                            raise
                        except Exception as err:
                            logger.warning("オープニングメッセージの運営コメント送信に失敗しました: %s", err)
                    
                    # 初回動画の再生時に、設定されているタグのリスト全体を運営コメントに流す
                    try:
                        tags_message = f"【設定タグ】{config('TAGS')}\n【リクエスト対象タグ】{config('REQTAGS')}"
                        if config('REQTAGS_EXACT'):
                            tags_message += f"\n【リクエスト対象タグ（完全一致）】{config('REQTAGS_EXACT')}"
                        if config('CATEGORY_TAGS'):
                            tags_message += f"\n【対象カテゴリタグ】{config('CATEGORY_TAGS')}"
                        if config('GENRE_TAGS'):
                            tags_message += f"\n【対象ジャンル】{config('GENRE_TAGS')}"
                        if active_event is not None:
                            tags_message += (
                                f"\n【開催中イベント】{active_event.event_name or 'イベント'}"
                                f" (出現率 {active_event.probability}%, {_format_event_pickup_tags_summary(active_event)})"
                            )
                        live.showMessage(currentLiveId, tags_message, session)
                    except sessionCookie.AuthenticationError:
                        raise
                    except Exception as err:
                        logger.warning("タグ一覧の運営コメント送信に失敗しました: %s", err)
                
                is_first_video = False


                # 引用終了まで一気に待機せず、最大10秒刻みで残り時間をDBに更新し続ける
                while True:
                    now = datetime.now(timezone.utc)
                    if now >= target_end_time:
                        break
                    
                    remaining_seconds = int((target_end_time - now).total_seconds())
                    if nowplaying_doc_id:
                        database.patchNowPlayingTime(nowplaying_doc_id, remaining_seconds)
                        
                    sleep_duration = min(10.0, (target_end_time - now).total_seconds())
                    clock.waitUntil(now + timedelta(seconds=sleep_duration))

                logger.info("引用終了見込み時刻になりました")
                database.clearNowPlaying()
                
            if comment_request_stop is not None:
                comment_request_stop.set()
                comment_request_stop = None
            current_live_id_ref[0] = None
            logger.info("放送が終了しました: {0}".format(currentLiveId))
            previous_live_id = currentLiveId
    except Exception:
        if "comment_request_stop" in locals() and comment_request_stop is not None:
            comment_request_stop.set()
        t = format_exc()
        logger.critical("例外がキャッチされませんでした\n```\n{0}\n```".format(t))
        sys.exit(1)
