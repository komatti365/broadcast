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

import collections
import json
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass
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
    "PICKUP_LIMIT", "PICKUP_MODE_ACTIVE", "PICKUP_MAX_AGE_HOURS", "PICKUP_FORCE_PREPARE",
    "PICKUP_AUTO_STATE",
    "BOT_MANAGED_LIVE_IDS",
}
PICKUP_AUTO_STATE_KEY = "PICKUP_AUTO_STATE"
BOT_MANAGED_LIVE_IDS_KEY = "BOT_MANAGED_LIVE_IDS"
_REQUIRED_SETTINGS = {"LIVE_TITLE", "COMMUNITY", "TAGS", "REQTAGS"}
_SENSITIVE_SETTINGS = {"DISCORD_VIDEOINFO_WEBHOOK"}


def _is_truthy(value: object) -> bool:
    return str(value).strip().lower() in ("true", "1", "t", "y", "yes")


@dataclass(frozen=True)
class PickupAutoState:
    """Persistent state for scheduled new-arrival pickup mode."""

    active: bool = False
    slot_key: str | None = None
    slot_index: int | None = None
    end_at: datetime | None = None
    last_started_slot_key: str | None = None
    last_started_slot_index: int | None = None

    def to_json(self) -> str:
        payload = {
            "active": self.active,
            "slot_key": self.slot_key,
            "slot_index": self.slot_index,
            "end_at": (
                self.end_at.astimezone(timezone.utc).isoformat()
                if self.end_at is not None
                else None
            ),
            "last_started_slot_key": self.last_started_slot_key,
            "last_started_slot_index": self.last_started_slot_index,
        }
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str | None, logger=None) -> "PickupAutoState":
        if not raw or not str(raw).strip():
            return cls()
        try:
            data = json.loads(raw)
        except Exception as err:
            if logger is not None:
                logger.warning("PICKUP_AUTO_STATE の解析に失敗しました: %s", err)
            return cls()
        if not isinstance(data, dict):
            if logger is not None:
                logger.warning("PICKUP_AUTO_STATE の形式が不正です")
            return cls()

        def _opt_str(val: object) -> str | None:
            if isinstance(val, str):
                cleaned = val.strip()
                return cleaned or None
            return None

        def _opt_int(val: object) -> int | None:
            if isinstance(val, bool) or val is None:
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        end_at = None
        end_raw = _opt_str(data.get("end_at"))
        if end_raw:
            try:
                parsed = datetime.fromisoformat(end_raw)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                else:
                    parsed = parsed.astimezone(timezone.utc)
                end_at = parsed
            except ValueError:
                if logger is not None:
                    logger.warning("PICKUP_AUTO_STATE.end_at の解析に失敗しました: %s", end_raw)

        return cls(
            active=bool(data.get("active", False)),
            slot_key=_opt_str(data.get("slot_key")),
            slot_index=_opt_int(data.get("slot_index")),
            end_at=end_at,
            last_started_slot_key=_opt_str(data.get("last_started_slot_key")),
            last_started_slot_index=_opt_int(data.get("last_started_slot_index")),
        )


def get_pickup_slots(
    config,
    now: datetime | None = None,
    logger=None,
) -> list[tuple[datetime, datetime, int, str]]:
    """PICKUP_START_TIME と PICKUP_END_TIME から本日（または跨ぎ）の複数の時間枠（UTC）のリストを生成します。"""
    starts = [s.strip() for s in config("PICKUP_START_TIME", default="19:00").split(",") if s.strip()]
    ends = [e.strip() for e in config("PICKUP_END_TIME", default="21:00").split(",") if e.strip()]

    if len(starts) != len(ends) and logger is not None:
        logger.warning(
            "設定エラー: PICKUP_START_TIME (要素数 %d) と PICKUP_END_TIME (要素数 %d) の数が一致しません。短い方に合わせて処理されます。",
            len(starts),
            len(ends),
        )

    slots: list[tuple[datetime, datetime, int, str]] = []
    jst = timezone(timedelta(hours=9))
    now_jst = now.astimezone(jst) if now is not None else datetime.now(jst)

    for idx, (s_str, e_str) in enumerate(zip(starts, ends)):
        try:
            s_h, s_m = map(int, s_str.split(":"))
            e_h, e_m = map(int, e_str.split(":"))
            start_jst = now_jst.replace(hour=s_h, minute=s_m, second=0, microsecond=0)
            end_jst = now_jst.replace(hour=e_h, minute=e_m, second=0, microsecond=0)
        except Exception:
            continue

        if end_jst < start_jst:
            end_jst += timedelta(days=1)

        slot_key = start_jst.strftime("%Y-%m-%d")
        slots.append((start_jst.astimezone(timezone.utc), end_jst.astimezone(timezone.utc), idx, slot_key))

        # 前日開始のスロット（日またぎ対応）
        start_prev = start_jst - timedelta(days=1)
        end_prev = end_jst - timedelta(days=1)
        prev_key = start_prev.strftime("%Y-%m-%d")
        slots.append((start_prev.astimezone(timezone.utc), end_prev.astimezone(timezone.utc), idx, prev_key))

    return slots


def resolve_active_auto_pickup_end(
    state: PickupAutoState,
    config,
    now_utc: datetime,
    logger=None,
) -> datetime | None:
    """Resolve the current effective end time for an active auto-started pickup slot."""
    if not state.active:
        return None

    starts = [s.strip() for s in config("PICKUP_START_TIME", default="19:00").split(",") if s.strip()]
    ends = [e.strip() for e in config("PICKUP_END_TIME", default="21:00").split(",") if e.strip()]
    pairs = list(zip(starts, ends))

    if state.slot_index is None or state.slot_index < 0 or state.slot_index >= len(pairs):
        return now_utc

    s_str, e_str = pairs[state.slot_index]
    try:
        s_h, s_m = map(int, s_str.split(":"))
        e_h, e_m = map(int, e_str.split(":"))
        if not state.slot_key:
            raise ValueError("missing slot_key")
        base_date = datetime.strptime(state.slot_key, "%Y-%m-%d")
        jst = timezone(timedelta(hours=9))
        start_jst = datetime(base_date.year, base_date.month, base_date.day, s_h, s_m, tzinfo=jst)
        end_jst = datetime(base_date.year, base_date.month, base_date.day, e_h, e_m, tzinfo=jst)
    except Exception as err:
        if logger is not None:
            logger.warning("実行中のピックアップ終了時刻再計算に失敗しました: %s", err)
        return state.end_at if state.end_at is not None else now_utc

    if end_jst < start_jst:
        end_jst += timedelta(days=1)
    return end_jst.astimezone(timezone.utc)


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


class BotManagedLiveStore:
    """Botが自動予約した放送枠IDと時刻範囲をDB(SETTINGS_URL)へ永続化し、スレッドセーフに管理する。"""

    _MAX_ENTRIES = 50
    _EXPIRE_GRACE = timedelta(hours=24)

    def __init__(self, config=None, logger=None) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, str | None]] = {}
        self._last_raw = ""
        if config is not None:
            self.refresh_from_config(config, logger=logger)

    @staticmethod
    def _parse_iso_utc(raw: str | None) -> datetime | None:
        if not raw or not isinstance(raw, str):
            return None
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _parse_entries(cls, raw: str, logger=None) -> dict[str, dict[str, str | None]]:
        if not raw or not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except Exception as err:
            if logger is not None:
                logger.warning("BOT_MANAGED_LIVE_IDS の解析に失敗しました: %s", err)
            return {}
        if not isinstance(data, list):
            if logger is not None:
                logger.warning("BOT_MANAGED_LIVE_IDS の形式が不正です（配列を想定）")
            return {}

        parsed: dict[str, dict[str, str | None]] = {}
        for item in data:
            if isinstance(item, str):
                lid = item.strip()
                if lid:
                    parsed[lid] = {"id": lid, "start_utc": None, "end_utc": None}
            elif isinstance(item, dict):
                lid = str(item.get("id") or "").strip()
                if not lid:
                    continue
                start_dt = cls._parse_iso_utc(item.get("start_utc"))
                end_dt = cls._parse_iso_utc(item.get("end_utc"))
                parsed[lid] = {
                    "id": lid,
                    "start_utc": start_dt.isoformat() if start_dt else None,
                    "end_utc": end_dt.isoformat() if end_dt else None,
                }
        return parsed

    @classmethod
    def _serialize_entries(cls, entries: dict[str, dict[str, str | None]]) -> str:
        items = list(entries.values())
        if len(items) > cls._MAX_ENTRIES:
            items = items[-cls._MAX_ENTRIES :]
        return json.dumps(items, separators=(",", ":"), ensure_ascii=False)

    def _persist_locked(self, database, logger=None) -> None:
        if len(self._entries) > self._MAX_ENTRIES:
            keys_to_keep = list(self._entries.keys())[-self._MAX_ENTRIES :]
            self._entries = {k: self._entries[k] for k in keys_to_keep}
        serialized = self._serialize_entries(self._entries)
        self._last_raw = serialized
        os.environ[BOT_MANAGED_LIVE_IDS_KEY] = serialized
        if database is None:
            return
        try:
            database.publish_settings({BOT_MANAGED_LIVE_IDS_KEY: serialized})
        except Exception as err:
            if logger is not None:
                logger.warning("BOT_MANAGED_LIVE_IDS のDB永続化に失敗しました: %s", err)

    def refresh_from_config(self, config, logger=None) -> None:
        if config is None:
            return
        raw = str(config(BOT_MANAGED_LIVE_IDS_KEY, default="") or "")
        with self._lock:
            if raw == self._last_raw:
                return
            self._entries = self._parse_entries(raw, logger=logger)
            self._last_raw = raw

    def ids(self) -> set[str]:
        with self._lock:
            return set(self._entries.keys())

    def contains(self, live_id: str) -> bool:
        cleaned = (live_id or "").strip()
        if not cleaned:
            return False
        with self._lock:
            return cleaned in self._entries

    def record(
        self,
        live_ids,
        *,
        session=None,
        database=None,
        now_utc: datetime | None = None,
        logger=None,
    ) -> None:
        cleaned_ids = [
            lid.strip()
            for lid in (live_ids or ())
            if isinstance(lid, str) and lid.strip()
        ]
        if not cleaned_ids:
            return

        fetched_ranges: dict[str, tuple[str | None, str | None]] = {}
        if session is not None:
            for lid in cleaned_ids:
                try:
                    info = live.getProgramInfo(lid, session)
                except sessionCookie.AuthenticationError:
                    raise
                except Exception as err:
                    if logger is not None:
                        logger.warning("予約枠(%s)の時刻情報取得に失敗しました: %s", lid, err)
                    info = None
                time_range = live.parse_program_time_range(info)
                if time_range is not None:
                    fetched_ranges[lid] = (
                        time_range[0].isoformat(),
                        time_range[1].isoformat(),
                    )
                else:
                    start_dt = live.parse_program_start_time(info)
                    fetched_ranges[lid] = (
                        start_dt.isoformat() if start_dt else None,
                        None,
                    )

        base_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        cutoff = base_now - self._EXPIRE_GRACE
        with self._lock:
            for lid in list(self._entries.keys()):
                end_dt = self._parse_iso_utc(self._entries[lid].get("end_utc"))
                if end_dt is not None and end_dt <= cutoff:
                    del self._entries[lid]
            for lid in cleaned_ids:
                existing = self._entries.get(lid, {"id": lid, "start_utc": None, "end_utc": None})
                start_iso, end_iso = fetched_ranges.get(
                    lid, (existing.get("start_utc"), existing.get("end_utc"))
                )
                self._entries[lid] = {
                    "id": lid,
                    "start_utc": start_iso or existing.get("start_utc"),
                    "end_utc": end_iso or existing.get("end_utc"),
                }
            self._persist_locked(database, logger=logger)

    def prune_invalid_and_expired(
        self,
        *,
        session=None,
        database=None,
        now_utc: datetime | None = None,
        logger=None,
    ) -> list[dict[str, str | None]]:
        base_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        changed = False
        with self._lock:
            snapshot = {k: dict(v) for k, v in self._entries.items()}

        remove_ids: set[str] = set()
        updates: dict[str, dict[str, str | None]] = {}

        for lid, entry in snapshot.items():
            end_dt = self._parse_iso_utc(entry.get("end_utc"))
            if end_dt is not None and end_dt <= base_now:
                remove_ids.add(lid)
                continue
            if session is None:
                continue
            try:
                info = live.getProgramInfo(lid, session)
            except sessionCookie.AuthenticationError:
                raise
            except Exception as err:
                if logger is not None:
                    logger.warning("Bot予約枠(%s)の生存確認に失敗しました: %s", lid, err)
                continue
            if info is None or live.is_program_ended(info):
                remove_ids.add(lid)
                continue
            time_range = live.parse_program_time_range(info)
            if time_range is not None:
                new_start = time_range[0].isoformat()
                new_end = time_range[1].isoformat()
                if time_range[1] <= base_now:
                    remove_ids.add(lid)
                    continue
                if entry.get("start_utc") != new_start or entry.get("end_utc") != new_end:
                    updates[lid] = {"id": lid, "start_utc": new_start, "end_utc": new_end}

        with self._lock:
            for lid in remove_ids:
                if lid in self._entries:
                    del self._entries[lid]
                    changed = True
            for lid, updated in updates.items():
                if lid in self._entries and lid not in remove_ids:
                    self._entries[lid] = updated
                    changed = True
            if changed:
                self._persist_locked(database, logger=logger)
            return [dict(v) for v in self._entries.values()]

    def has_valid_future_reservation(
        self,
        *,
        after_utc: datetime,
        exclude_id: str | None = None,
        session=None,
        database=None,
        now_utc: datetime | None = None,
        logger=None,
    ) -> str | None:
        base_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        target_after = after_utc.astimezone(timezone.utc)
        valid_entries = self.prune_invalid_and_expired(
            session=session,
            database=database,
            now_utc=base_now,
            logger=logger,
        )
        for entry in valid_entries:
            lid = entry.get("id")
            if not lid or (exclude_id and lid == exclude_id):
                continue
            end_dt = self._parse_iso_utc(entry.get("end_utc"))
            if end_dt is not None and end_dt <= target_after:
                continue
            start_dt = self._parse_iso_utc(entry.get("start_utc"))
            if start_dt is None or start_dt >= target_after - timedelta(minutes=1):
                return lid
        return None


class OpsAlertDeduplicator:
    """運営用Discord通知の同一キー重複送信を抑止する。"""

    def __init__(self, max_keys: int = 500) -> None:
        self._lock = threading.Lock()
        self._max_keys = max(1, max_keys)
        self._seen: collections.OrderedDict[tuple[str, str], None] = collections.OrderedDict()

    def notify_once(
        self,
        category: str,
        key: str,
        message: str,
        *,
        config=None,
        logger=None,
    ) -> bool:
        dedupe_key = (category, key)
        with self._lock:
            if dedupe_key in self._seen:
                return False
            self._seen[dedupe_key] = None
            while len(self._seen) > self._max_keys:
                self._seen.popitem(last=False)

        log = logger or getLogger(__name__ + ".ops_alert")
        # cli.py の DiscordHandler が WARNING 以上を自動送信するため INFO を使用して二重通知を防ぐ
        log.info(message)
        if config is not None:
            _send_logging_discord_message(config, message, log)
        return True


class NewArrivalPickupCoordinator:
    """新着ピックアップモードの自動開始・終了・手動OFF復元・DB永続化を管理する。"""

    def __init__(
        self,
        config=None,
        pickup_transition_lock: threading.Lock | None = None,
    ) -> None:
        self._lock = pickup_transition_lock or threading.Lock()
        if config is not None:
            raw_state = str(config(PICKUP_AUTO_STATE_KEY, default=""))
            self._state = PickupAutoState.from_json(raw_state)
            self._last_raw_state = raw_state
            self._last_observed_active = _is_truthy(config("PICKUP_MODE_ACTIVE", default="False"))
        else:
            self._state = PickupAutoState()
            self._last_raw_state = ""
            self._last_observed_active = False
        self._pending_db_stop: dict[str, str] | None = None

    def should_ignore_db_setting(self, key: str) -> bool:
        with self._lock:
            return self._pending_db_stop is not None and key in self._pending_db_stop

    def flush_pending_db_stop(self, database, logger=None) -> bool:
        log = logger or getLogger(__name__ + ".pickup")
        with self._lock:
            if self._pending_db_stop is None:
                return True
            pending = dict(self._pending_db_stop)
        try:
            database.publish_settings(pending)
        except Exception as err:
            log.warning("保留中の新着ピックアップ停止状態のDB反映に失敗しました: %s", err)
            return False
        with self._lock:
            if self._pending_db_stop == pending:
                self._pending_db_stop = None
        return True

    def _persist_settings_locked(
        self,
        database,
        updates: dict[str, str],
        *,
        is_stop: bool,
        logger,
    ) -> None:
        for k, v in updates.items():
            os.environ[k] = v
        if database is None:
            if is_stop:
                self._pending_db_stop = None
            return
        try:
            database.publish_settings(updates)
            if is_stop:
                self._pending_db_stop = None
        except Exception as err:
            logger.error("DB設定の更新に失敗しました (%s): %s", list(updates.keys()), err)
            if is_stop:
                self._pending_db_stop = dict(updates)
            else:
                raise

    def _refresh_state_from_config_locked(self, config, logger) -> None:
        if config is None or self._pending_db_stop is not None:
            return
        raw_state = str(config(PICKUP_AUTO_STATE_KEY, default=""))
        if raw_state != self._last_raw_state:
            self._state = PickupAutoState.from_json(raw_state, logger=logger)
            self._last_raw_state = raw_state

    def _restore_queue_for_stop(self, database, logger) -> None:
        if database is None:
            return
        try:
            database.restoreBackupQueue(clear_non_priority_if_empty=True)
        except Exception as err:
            logger.error("新着ピックアップ終了時のキュー復元に失敗しました: %s", err)

    def _build_inactive_state_locked(
        self,
        config,
        now_utc: datetime,
        logger,
        *,
        infer_active_slot: bool = False,
    ) -> PickupAutoState:
        suppress_key = self._state.last_started_slot_key
        suppress_idx = self._state.last_started_slot_index
        if self._state.active and self._state.slot_key is not None and self._state.slot_index is not None:
            suppress_key = self._state.slot_key
            suppress_idx = self._state.slot_index
        elif infer_active_slot and config is not None:
            for slot_start, slot_end, idx, slot_key in get_pickup_slots(config, now=now_utc, logger=logger):
                if slot_start <= now_utc < slot_end:
                    suppress_key = slot_key
                    suppress_idx = idx
                    break
        return PickupAutoState(
            active=False,
            slot_key=None,
            slot_index=None,
            end_at=None,
            last_started_slot_key=suppress_key,
            last_started_slot_index=suppress_idx,
        )

    def _apply_inactive_state_locked(
        self,
        database,
        inactive_state: PickupAutoState,
        *,
        include_mode_flag: bool,
        wake_preloader,
        logger,
    ) -> None:
        serialized = inactive_state.to_json()
        self._state = inactive_state
        self._last_raw_state = serialized
        self._last_observed_active = False
        updates = {PICKUP_AUTO_STATE_KEY: serialized}
        if include_mode_flag:
            updates["PICKUP_MODE_ACTIVE"] = "False"
        self._persist_settings_locked(database, updates, is_stop=True, logger=logger)
        if wake_preloader is not None:
            wake_preloader.set()

    def _publish_pickup_notification(
        self,
        database,
        action: str,
        message: str,
        live_id: str | None,
        session,
        logger,
        *,
        suppress_public_notifications: bool = False,
    ) -> None:
        if live_id and session is not None:
            try:
                live.showMessage(live_id, message, session)
            except sessionCookie.AuthenticationError:
                raise
            except Exception as notify_err:
                logger.warning("新着ピックアップ通知の送信に失敗しました: %s", notify_err)
        if (
            not suppress_public_notifications
            and database is not None
            and hasattr(database, "publishPublicNotificationAsync")
        ):
            try:
                database.publishPublicNotificationAsync(
                    "pickup",
                    message,
                    {"action": action, "live_id": live_id},
                )
            except Exception as pub_err:
                logger.warning("新着ピックアップ公開通知の記録に失敗しました: %s", pub_err)

    def sync(
        self,
        *,
        database,
        config,
        now_utc: datetime | None = None,
        target_end_time: datetime | None = None,
        live_id: str | None = None,
        session=None,
        wake_preloader=None,
        logger=None,
        suppress_public_notifications: bool = False,
    ) -> bool:
        """新着ピックアップ状態と終了時刻・手動OFF遷移を同期する。同期後のアクティブ状態を返す。"""
        log = logger or getLogger(__name__ + ".pickup")
        now_utc = now_utc or datetime.now(timezone.utc)
        self.flush_pending_db_stop(database, log)

        should_notify_end = False
        with self._lock:
            self._refresh_state_from_config_locked(config, log)
            pickup_active = _is_truthy(config("PICKUP_MODE_ACTIVE", default="False"))

            # 外部（管理画面/DB）から True -> False へ手動変更された場合
            if self._last_observed_active and not pickup_active:
                log.info("PICKUP_MODE_ACTIVE の手動停止を検知しました。通常キューへの復元を行います。")
                self._restore_queue_for_stop(database, log)
                inactive_state = self._build_inactive_state_locked(
                    config,
                    now_utc,
                    log,
                    infer_active_slot=True,
                )
                self._apply_inactive_state_locked(
                    database,
                    inactive_state,
                    include_mode_flag=True,
                    wake_preloader=wake_preloader,
                    logger=log,
                )
                return False

            self._last_observed_active = pickup_active

            # 自動開始されたピックアップのみ終了時刻を監視する
            if pickup_active and self._state.active:
                effective_end = resolve_active_auto_pickup_end(
                    self._state, config, now_utc, logger=log
                )
                is_end_time_over = effective_end is not None and (
                    now_utc >= effective_end
                    or (target_end_time is not None and target_end_time >= effective_end)
                )
                if is_end_time_over:
                    log.info("新着ピックアップモードの終了条件を検知しました。キューの復元を行います。")
                    self._restore_queue_for_stop(database, log)
                    inactive_state = self._build_inactive_state_locked(
                        config,
                        now_utc,
                        log,
                        infer_active_slot=False,
                    )
                    self._apply_inactive_state_locked(
                        database,
                        inactive_state,
                        include_mode_flag=True,
                        wake_preloader=wake_preloader,
                        logger=log,
                    )
                    should_notify_end = True
                    pickup_active = False

        if should_notify_end:
            end_msg = (
                "【運営からのお知らせ】この動画をもちまして「新着ピックアップモード」を終了し、"
                "通常運用（通常リクエストおよびランダム再生）に戻ります。ご視聴ありがとうございました！"
            )
            self._publish_pickup_notification(
                database,
                "end",
                end_msg,
                live_id,
                session,
                log,
                suppress_public_notifications=suppress_public_notifications,
            )

        return pickup_active

    def try_start(
        self,
        *,
        database,
        config,
        now_utc: datetime | None = None,
        target_end_time: datetime,
        is_special: bool,
        active_event,
        live_id: str | None,
        session,
        logger=None,
        suppress_public_notifications: bool = False,
    ) -> bool:
        """開始条件を満たす場合に新着ピックアップを開始する。開始できたら True を返す。"""
        log = logger or getLogger(__name__ + ".pickup")
        if is_special or active_event is not None:
            return False

        now_utc = now_utc or datetime.now(timezone.utc)
        pickup_slots = get_pickup_slots(config, now=now_utc, logger=log)

        with self._lock:
            self._refresh_state_from_config_locked(config, log)
            if _is_truthy(config("PICKUP_MODE_ACTIVE", default="False")):
                return False

            active_slot = None
            active_slot_idx = None
            active_slot_key = None
            last_started = (
                self._state.last_started_slot_key,
                self._state.last_started_slot_index,
            )

            for slot_start, slot_end, idx, slot_key in pickup_slots:
                if now_utc < slot_end and target_end_time >= slot_start:
                    if last_started != (slot_key, idx):
                        active_slot = (slot_start, slot_end)
                        active_slot_idx = idx
                        active_slot_key = slot_key
                        break

            if not active_slot or database.getPickupQueueCount() <= 0:
                return False

            log.info(
                "新着ピックアップモードの開始条件を検知しました。スロット [%d]: %s 〜 %s",
                active_slot_idx,
                active_slot[0],
                active_slot[1],
            )
            prev_state = self._state
            prev_raw = self._last_raw_state
            prev_observed = self._last_observed_active
            backup_done = False

            new_state = PickupAutoState(
                active=True,
                slot_key=active_slot_key,
                slot_index=active_slot_idx,
                end_at=active_slot[1],
                last_started_slot_key=active_slot_key,
                last_started_slot_index=active_slot_idx,
            )
            serialized = new_state.to_json()

            try:
                self._persist_settings_locked(
                    database,
                    {"PICKUP_MODE_ACTIVE": "True", PICKUP_AUTO_STATE_KEY: serialized},
                    is_stop=False,
                    logger=log,
                )
                self._state = new_state
                self._last_raw_state = serialized
                self._last_observed_active = True
                self._pending_db_stop = None

                database.backupCurrentQueue()
                backup_done = True
                database.replaceQueueWithPickup()
            except sessionCookie.AuthenticationError:
                raise
            except Exception as e:
                log.error("新着ピックアップモードの開始処理中に例外が発生しました。ロールバックを実行します: %s", e)
                if backup_done:
                    try:
                        database.restoreBackupQueue(clear_non_priority_if_empty=True)
                    except Exception as restore_err:
                        log.critical("ロールバック中のキュー復元に失敗しました: %s", restore_err)
                else:
                    log.info("バックアップが未作成のため、ロールバックでのキュー復元はスキップします。")

                self._state = prev_state
                self._last_raw_state = prev_raw or prev_state.to_json()
                self._last_observed_active = prev_observed
                self._persist_settings_locked(
                    database,
                    {"PICKUP_MODE_ACTIVE": "False", PICKUP_AUTO_STATE_KEY: prev_state.to_json()},
                    is_stop=True,
                    logger=log,
                )
                return False

        start_msg = (
            "【運営からのお知らせ】次の動画より、前日のニコニコ新着動画をお届けする"
            "「新着ピックアップモード」を開始します！通常のリクエスト動画も割り込んで優先再生されます。"
        )
        self._publish_pickup_notification(
            database,
            "start",
            start_msg,
            live_id,
            session,
            log,
            suppress_public_notifications=suppress_public_notifications,
        )
        return True

    def stop_for_event_preemption(self, *, database, config, logger=None) -> None:
        """イベントピックアップ開始に伴う新着ピックアップの割り込み終了を行う。"""
        log = logger or getLogger(__name__ + ".pickup")
        now_utc = datetime.now(timezone.utc)
        with self._lock:
            self._refresh_state_from_config_locked(config, log)
            if not _is_truthy(config("PICKUP_MODE_ACTIVE", default="False")):
                return
            log.info("イベントピックアップモード開始のため、進行中の新着ピックアップモードを終了します。")
            self._restore_queue_for_stop(database, log)
            inactive_state = self._build_inactive_state_locked(
                config,
                now_utc,
                log,
                infer_active_slot=True,
            )
            self._apply_inactive_state_locked(
                database,
                inactive_state,
                include_mode_flag=True,
                wake_preloader=None,
                logger=log,
            )


class EventPickupCoordinator:
    """放送カレンダー連動のイベントピックアップ状態遷移・キュー再構築・通知を管理する。"""

    def __init__(self, pickup_coordinator: NewArrivalPickupCoordinator | None = None) -> None:
        self._lock = threading.Lock()
        self.current_event: live.EventPickupConfig | None = None
        self._pending_live_messages: list[str] = []
        self._pickup_coordinator = pickup_coordinator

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
        *,
        suppress_public_notifications: bool = False,
    ) -> None:
        if (
            suppress_public_notifications
            or database is None
            or not hasattr(database, "publishPublicNotificationAsync")
        ):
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
        if self._pickup_coordinator is not None:
            self._pickup_coordinator.stop_for_event_preemption(
                database=database,
                config=config,
                logger=logger,
            )
            return
        is_active = config("PICKUP_MODE_ACTIVE", default="False").lower() in ("true", "1", "t", "y", "yes")
        if not is_active:
            return
        logger.info("イベントピックアップモード開始のため、進行中の新着ピックアップモードを終了します。")
        try:
            if database is not None:
                database.restoreBackupQueue(clear_non_priority_if_empty=True)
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
        suppress_public_notifications: bool = False,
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
                    self._publish_public_event(
                        database,
                        "end",
                        previous,
                        end_msg,
                        log,
                        suppress_public_notifications=suppress_public_notifications,
                    )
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
                self._publish_public_event(
                    database,
                    "start",
                    active_event,
                    start_msg,
                    log,
                    suppress_public_notifications=suppress_public_notifications,
                )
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
                self._publish_public_event(
                    database,
                    "update",
                    active_event,
                    update_msg,
                    log,
                    suppress_public_notifications=suppress_public_notifications,
                )
            elif active_event is None and previous is not None:
                self.current_event = None
                self._clear_non_priority_queue(database, wake_preloader, log)
                end_msg = _build_event_pickup_end_message(previous)
                log.info("イベントピックアップモードを終了しました: %s", previous.event_name or previous.slot_key)
                self._dispatch_discord(end_msg, config, notify_discord, log)
                self._publish_public_event(
                    database,
                    "end",
                    previous,
                    end_msg,
                    log,
                    suppress_public_notifications=suppress_public_notifications,
                )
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
    pickup_coordinator: NewArrivalPickupCoordinator | None = None,
    suppress_public_notifications_getter=None,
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
                suppress_public = (
                    bool(suppress_public_notifications_getter())
                    if suppress_public_notifications_getter is not None
                    else False
                )
                if event_coordinator is not None:
                    active_event = event_coordinator.sync(
                        live_id=live_id_for_notify,
                        session=session,
                        database=database,
                        config=config,
                        wake_preloader=wake_event,
                        notify_discord=notify_discord,
                        logger=logger,
                        suppress_public_notifications=suppress_public,
                    )
                else:
                    try:
                        active_event = live.get_active_event_pickup()
                    except Exception:
                        active_event = None

                if pickup_coordinator is not None:
                    pickup_active = pickup_coordinator.sync(
                        database=database,
                        config=config,
                        live_id=live_id_for_notify,
                        session=session,
                        wake_preloader=wake_event,
                        logger=logger,
                        suppress_public_notifications=suppress_public,
                    )
                else:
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


def start_settings_reloader(
    database,
    settings_keys,
    config,
    logger,
    on_settings_updated=None,
    pickup_coordinator: NewArrivalPickupCoordinator | None = None,
):
    """DB設定をバックグラウンドスレッドで定期的に再ロードし、環境変数に反映する reloader を開始します。"""
    def reloader_loop():
        reloader_logger = getLogger(__name__ + ".settings_reloader")
        reloader_logger.info("バックグラウンドの設定再ロードスレッドを開始しました (確認間隔: 60秒)")
        
        while True:
            time.sleep(60) # 60秒ごとに確認
            try:
                if pickup_coordinator is not None:
                    pickup_coordinator.flush_pending_db_stop(database, reloader_logger)
                latest_settings = database.get_settings()
                updated_keys = []
                should_wake_preloader = False
                for key, value in latest_settings.items():
                    if key not in settings_keys:
                        continue
                    if pickup_coordinator is not None and pickup_coordinator.should_ignore_db_setting(key):
                        continue
                    if value == "" and key in _REQUIRED_SETTINGS:
                        continue
                    old_val = os.environ.get(key, "")
                    if old_val != value:
                        os.environ[key] = value
                        if key in (
                            "RESERVE_CALENDAR",
                            "RESERVE_BLACKOUTS",
                            "RESERVE_TIMEZONE_OFFSET",
                            "PICKUP_MODE_ACTIVE",
                            "PICKUP_START_TIME",
                            "PICKUP_END_TIME",
                            PICKUP_AUTO_STATE_KEY,
                        ):
                            should_wake_preloader = True
                        if (
                            key in _SENSITIVE_SETTINGS
                            or key
                            in (
                                "RESERVE_CALENDAR",
                                "RESERVE_BLACKOUTS",
                                PICKUP_AUTO_STATE_KEY,
                                BOT_MANAGED_LIVE_IDS_KEY,
                            )
                        ):
                            updated_keys.append(f"{key}: updated")
                        else:
                            updated_keys.append(f"{key}: {old_val} -> {value}")
                if updated_keys:
                    if should_wake_preloader and on_settings_updated is not None:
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


def _should_skip_live_frame(
    live_id: str,
    session,
    logger,
    *,
    managed_live_store: BotManagedLiveStore | None = None,
    expected_title: str | None = None,
    on_non_bot_detected=None,
    program_info: dict | None = None,
) -> bool:
    managed_ids = managed_live_store.ids() if managed_live_store is not None else ()
    is_managed, reason, info = live.evaluate_bot_managed_live(
        live_id,
        session,
        managed_live_ids=managed_ids,
        expected_title=expected_title,
        info=program_info,
    )
    if not is_managed:
        logger.info(
            "配信枠 (%s) はBot管理外の配信のため、操作をスキップして待機します。理由: %s",
            live_id,
            reason,
        )
        if on_non_bot_detected is not None:
            on_non_bot_detected(live_id, reason, info)
        return True
    start_time = live.parse_program_start_time(info)
    if start_time is None:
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
    managed_live_store: BotManagedLiveStore | None = None,
    on_non_bot_detected=None,
    on_slot_skipped=None,
):
    """Reserve the next slot before the current live ends."""
    def _is_auto_reserved(live_id: str) -> bool:
        if managed_live_store is not None and managed_live_store.contains(live_id):
            return True
        if auto_reserved_ids is None:
            return False
        if auto_reserved_lock is not None:
            with auto_reserved_lock:
                return live_id in auto_reserved_ids
        return live_id in auto_reserved_ids

    def _record_auto_reserved(live_ids: list[str], monitor_logger) -> None:
        if managed_live_store is not None:
            managed_live_store.record(
                live_ids,
                session=session,
                database=database,
                logger=monitor_logger,
            )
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

                if managed_live_store is not None:
                    managed_live_store.refresh_from_config(config, monitor_logger)
                managed_ids = managed_live_store.ids() if managed_live_store is not None else ()
                expected_title = config("LIVE_TITLE", default="")

                current_id, next_id = live.getLives(session)
                now = datetime.now(timezone.utc)
                if current_id is None:
                    reserved_for_current = None
                    last_mismatch = None
                    time.sleep(15)
                    continue

                current_is_bot, current_reason, current_info = live.evaluate_bot_managed_live(
                    current_id,
                    session,
                    managed_live_ids=managed_ids,
                    expected_title=expected_title,
                )
                if not current_is_bot:
                    if on_non_bot_detected is not None:
                        on_non_bot_detected(current_id, current_reason, current_info)
                    reserved_for_current = None
                    last_mismatch = None
                    time.sleep(15)
                    continue

                if next_id is not None:
                    next_is_bot, next_reason, next_info = live.evaluate_bot_managed_live(
                        next_id,
                        session,
                        managed_live_ids=managed_ids,
                        expected_title=expected_title,
                    )
                    if next_is_bot:
                        reserved_for_current = None
                        if _is_auto_reserved(next_id):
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
                        actual_start = live.parse_program_start_time(next_info)
                        if actual_start is None:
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

                    # next_id が非NUCOSenの事前予約枠の場合、重複しないスロットであれば自動予約を継続する
                    last_mismatch = None
                    if on_non_bot_detected is not None:
                        on_non_bot_detected(next_id, next_reason, next_info)
                    if reserved_for_current == current_id:
                        time.sleep(15)
                        continue

                    current_end = live.getEndTime(current_id, session)
                    if managed_live_store is not None:
                        existing_future_id = managed_live_store.has_valid_future_reservation(
                            after_utc=current_end,
                            exclude_id=current_id,
                            session=session,
                            database=database,
                            now_utc=now,
                            logger=monitor_logger,
                        )
                        if existing_future_id is not None:
                            monitor_logger.debug(
                                "DB登録済みの将来Bot予約枠 (%s) が存在するため二重予約をスキップします。",
                                existing_future_id,
                            )
                            reserved_for_current = current_id
                            time.sleep(15)
                            continue

                    try:
                        lead_minutes = max(0, int(config("RESERVE_MIN_LEAD_MINUTES", default="5")))
                    except (TypeError, ValueError):
                        lead_minutes = 5
                    trigger_minutes = max(live.RESERVE_BEFORE_END_MINUTES, lead_minutes + 1)
                    if live.shouldReserveNextLive(current_end, now, minutes_before_end=trigger_minutes):
                        time_range = live.parse_program_time_range(next_info)
                        blocked_intervals = [time_range] if time_range else None
                        reserved_live_ids = live.reserveLive(
                            title=config("LIVE_TITLE"),
                            communityId=config("COMMUNITY"),
                            tags=config("TAGS").split(","),
                            session=session,
                            blocked_intervals=blocked_intervals,
                            on_slot_skipped=on_slot_skipped,
                        )
                        if reserved_live_ids:
                            reserved_for_current = current_id
                            _record_auto_reserved(reserved_live_ids, monitor_logger)
                            _notify_reserved_slots(
                                current_id,
                                reserved_live_ids,
                                session,
                                monitor_logger,
                                database=database,
                            )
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
                        _record_auto_reserved(reserved_live_ids, monitor_logger)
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
    clock.reset_shutdown()
    prev_handlers: dict[int, object] = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_shutdown_signal(_signum, _frame):
            clock.request_shutdown()
            raise SystemExit(0)

        for sig in (signal.SIGTERM, signal.SIGINT):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_shutdown_signal)

    comment_request_stop = None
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
        managed_live_store = BotManagedLiveStore(config=config, logger=logger)
        alert_deduper = OpsAlertDeduplicator()
        pickup_coordinator = NewArrivalPickupCoordinator(
            config=config,
            pickup_transition_lock=pickup_transition_lock,
        )
        event_coordinator = EventPickupCoordinator(pickup_coordinator=pickup_coordinator)
        current_live_id_ref: list[str | None] = [None]
        non_bot_live_active_ref: list[bool] = [False]

        def on_non_bot_detected(live_id: str, reason: str, info: dict | None) -> None:
            title_text = str((info or {}).get("title") or "不明").strip() or "不明"
            start_dt = live.parse_program_start_time(info)
            start_text = live.format_local_datetime(start_dt) if start_dt else "不明"
            alert_msg = (
                f"【Bot管理外枠を検知】枠ID: {live_id} / 開始: {start_text} / "
                f"タイトル: {title_text} / 理由: {reason}"
            )
            alert_deduper.notify_once(
                "non_bot_live",
                f"{live_id}:{reason}",
                alert_msg,
                config=config,
                logger=logger,
            )

        def on_slot_skipped(
            slot_start: datetime,
            slot_end: datetime,
            blocked_start: datetime | None,
            blocked_end: datetime | None,
        ) -> None:
            slot_text = (
                f"{live.format_local_datetime(slot_start)} 〜 "
                f"{live.format_local_datetime(slot_end)}"
            )
            if blocked_start is not None and blocked_end is not None:
                reason_text = (
                    f"非Bot予約枠 ({live.format_local_datetime(blocked_start)} 〜 "
                    f"{live.format_local_datetime(blocked_end)}) と重複"
                )
            else:
                reason_text = "既存予約枠との重複応答"
            alert_msg = (
                f"【予約スロットをスキップ】候補: {slot_text} / 理由: {reason_text}。"
                "重複しない次のスロットを探します。"
            )
            alert_deduper.notify_once(
                "slot_skipped",
                f"{slot_start.isoformat()}:{reason_text}",
                alert_msg,
                config=config,
                logger=logger,
            )

        # 起動時に自動ピックアップ状態の期限超過や手動OFF残りを同期
        pickup_coordinator.sync(
            database=database,
            config=config,
            live_id=None,
            session=None,
            wake_preloader=preloader_wake_event,
            logger=logger,
        )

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
            pickup_coordinator=pickup_coordinator,
            suppress_public_notifications_getter=lambda: non_bot_live_active_ref[0],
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
            pickup_coordinator=pickup_coordinator,
        )

        start_reservation_monitor(
            session,
            config,
            config_bool,
            logger,
            auto_reserved_ids=auto_reserved_ids,
            auto_reserved_lock=auto_reserved_lock,
            database=database,
            managed_live_store=managed_live_store,
            on_non_bot_detected=on_non_bot_detected,
            on_slot_skipped=on_slot_skipped,
        )

        comment_request_stop = None
        pending_reservation_notifications = []
        quoted_video_count = 0
        previous_live_id = None
        while True:
            is_fresh_frame = False
            managed_live_store.refresh_from_config(config, logger)
            expected_title = config("LIVE_TITLE", default="")
            logger.debug("現枠・次枠の確保開始")
            liveIDs = live.getLives(session)
            if previous_live_id is not None and liveIDs[0] == previous_live_id:
                logger.info("前枠 (%s) の終了反映を待機しています。", previous_live_id)
                for _ in range(6):
                    clock.waitUntil(datetime.now(timezone.utc) + timedelta(seconds=5))
                    liveIDs = live.getLives(session)
                    if liveIDs[0] != previous_live_id:
                        break
            if liveIDs[0] is not None and _should_skip_live_frame(
                liveIDs[0],
                session,
                logger,
                managed_live_store=managed_live_store,
                expected_title=expected_title,
                on_non_bot_detected=on_non_bot_detected,
            ):
                non_bot_live_active_ref[0] = True
                current_live_id_ref[0] = None
                clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                continue
            if liveIDs[0] is None:
                non_bot_live_active_ref[0] = False
                current_live_id_ref[0] = None
                if liveIDs[1] is None:
                    logger.warning("W0L 枠未検出")
                    if config_bool("NUCOSEN_AUTO_RESERVE", default=True):
                        logger.info("現枠・次枠がないため、初回枠を確保します。")
                        reserved = live.reserveLive(
                            title=config("LIVE_TITLE"),
                            communityId=config("COMMUNITY"),
                            tags=config("TAGS").split(","),
                            session=session,
                            on_slot_skipped=on_slot_skipped,
                        )
                        if reserved:
                            managed_live_store.record(
                                reserved,
                                session=session,
                                database=database,
                                logger=logger,
                            )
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
                next_is_bot, next_reason, next_info = live.evaluate_bot_managed_live(
                    nextLive,
                    session,
                    managed_live_ids=managed_live_store.ids(),
                    expected_title=expected_title,
                )
                if not next_is_bot:
                    on_non_bot_detected(nextLive, next_reason, next_info)
                    if config_bool("NUCOSEN_AUTO_RESERVE", default=True):
                        now_utc = datetime.now(timezone.utc)
                        existing_future_id = managed_live_store.has_valid_future_reservation(
                            after_utc=now_utc,
                            session=session,
                            database=database,
                            now_utc=now_utc,
                            logger=logger,
                        )
                        if existing_future_id is None:
                            time_range = live.parse_program_time_range(next_info)
                            blocked_intervals = [time_range] if time_range else None
                            reserved = live.reserveLive(
                                title=config("LIVE_TITLE"),
                                communityId=config("COMMUNITY"),
                                tags=config("TAGS").split(","),
                                session=session,
                                blocked_intervals=blocked_intervals,
                                on_slot_skipped=on_slot_skipped,
                            )
                            if reserved:
                                managed_live_store.record(
                                    reserved,
                                    session=session,
                                    database=database,
                                    logger=logger,
                                )
                                with auto_reserved_lock:
                                    auto_reserved_ids.update(
                                        lid.strip()
                                        for lid in reserved
                                        if isinstance(lid, str) and lid.strip()
                                    )
                                pending_reservation_notifications.extend(reserved)
                                liveIDs = live.getLives(session)
                                candidate_next = liveIDs[0] or liveIDs[1]
                                if candidate_next and candidate_next != nextLive:
                                    nextLive = candidate_next
                                    next_is_bot, next_reason, next_info = (
                                        live.evaluate_bot_managed_live(
                                            nextLive,
                                            session,
                                            managed_live_ids=managed_live_store.ids(),
                                            expected_title=expected_title,
                                        )
                                    )
                                    if not next_is_bot:
                                        on_non_bot_detected(nextLive, next_reason, next_info)
                                        clock.waitUntil(
                                            datetime.now(timezone.utc) + timedelta(minutes=1)
                                        )
                                        continue
                                else:
                                    clock.waitUntil(
                                        datetime.now(timezone.utc) + timedelta(minutes=1)
                                    )
                                    continue
                        else:
                            logger.debug(
                                "DB登録済みの将来Bot予約枠 (%s) が存在するため待機を継続します。",
                                existing_future_id,
                            )
                            clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                            continue
                    else:
                        clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                        continue
                if _should_skip_live_frame(
                    nextLive,
                    session,
                    logger,
                    managed_live_store=managed_live_store,
                    expected_title=expected_title,
                    on_non_bot_detected=on_non_bot_detected,
                    program_info=next_info,
                ):
                    clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                    continue
                nextLiveBegin = live.parse_program_start_time(next_info)
                if nextLiveBegin is None:
                    nextLiveBegin = live.getStartTime(nextLive, session)
                remaining_sec = (nextLiveBegin - datetime.now(timezone.utc)).total_seconds()
                if remaining_sec > 60:
                    clock.waitUntil(datetime.now(timezone.utc) + timedelta(seconds=60))
                    continue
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

            if liveIDs[0] is None or _should_skip_live_frame(
                liveIDs[0],
                session,
                logger,
                managed_live_store=managed_live_store,
                expected_title=expected_title,
                on_non_bot_detected=on_non_bot_detected,
            ):
                non_bot_live_active_ref[0] = liveIDs[0] is not None
                current_live_id_ref[0] = None
                clock.waitUntil(datetime.now(timezone.utc) + timedelta(minutes=1))
                continue
            non_bot_live_active_ref[0] = False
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
                    if liveIDs[1] is None or _should_skip_live_frame(
                        liveIDs[1],
                        session,
                        logger,
                        managed_live_store=managed_live_store,
                        expected_title=expected_title,
                        on_non_bot_detected=on_non_bot_detected,
                    ):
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
                    was_pickup_active = _is_truthy(config("PICKUP_MODE_ACTIVE", "False"))
                    pickup_active_after = pickup_coordinator.sync(
                        database=database,
                        config=config,
                        now_utc=datetime.now(timezone.utc),
                        target_end_time=currentLiveEnd,
                        live_id=currentLiveId,
                        session=session,
                        wake_preloader=preloader_wake_event,
                        logger=logger,
                    )
                    ended_pickup_on_abort = was_pickup_active and not pickup_active_after
                    if (
                        nextVideoId not in get_specific_video_ids()
                        and nextVideoId != config("OPENING_VIDEO_ID")
                        and not (ended_pickup_on_abort and not is_requested)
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
                now_utc = datetime.now(timezone.utc)
                target_end_time = now_utc + videoInfo[1]

                pickup_active = pickup_coordinator.sync(
                    database=database,
                    config=config,
                    now_utc=now_utc,
                    target_end_time=None if is_special else target_end_time,
                    live_id=currentLiveId,
                    session=session,
                    wake_preloader=preloader_wake_event,
                    logger=logger,
                )
                if not pickup_active:
                    pickup_coordinator.try_start(
                        database=database,
                        config=config,
                        now_utc=now_utc,
                        target_end_time=target_end_time,
                        is_special=is_special,
                        active_event=active_event,
                        live_id=currentLiveId,
                        session=session,
                        logger=logger,
                    )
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
    except SystemExit:
        if comment_request_stop is not None:
            comment_request_stop.set()
        if clock.is_shutdown_requested():
            logger.info("終了シグナルを受信したため安全に終了します。")
        raise
    except Exception:
        if comment_request_stop is not None:
            comment_request_stop.set()
        t = format_exc()
        logger.critical("例外がキャッチされませんでした\n```\n{0}\n```".format(t))
        sys.exit(1)
    finally:
        for sig, prev in prev_handlers.items():
            signal.signal(sig, prev)
