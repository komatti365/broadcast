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

from dataclasses import dataclass
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from logging import getLogger
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import json
import os
import re
import sys
import time
from threading import Lock

from requests import get, post, put
from requests.exceptions import ConnectionError as ConnError
from requests.exceptions import HTTPError
from requests.exceptions import Timeout as RequestTimeout
from requests.models import Response
from retry import retry

from nucosen.sessionCookie import Session
from decouple import AutoConfig
from os import getcwd


class ReLoggedIn(Exception):
    pass


_config_loader = AutoConfig(getcwd())


def _get_conf(key: str, default: Any = "") -> str:
    if key in os.environ:
        return str(os.environ[key])
    return str(_config_loader(key, default=default))


def _get_conf_int(key: str, default: int) -> int:
    raw = _get_conf(key, default=str(default)).strip()
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _get_conf_bool(key: str, default: bool = False) -> bool:
    raw = _get_conf(key, default="true" if default else "false").strip().lower()
    return raw in ("true", "1", "t", "y", "yes")


config = _config_loader

NetworkErrors = (HTTPError, ConnError, RequestTimeout, ReLoggedIn)
DEFAULT_TIMEOUT = 20


def get_user_agent() -> str:
    return _get_conf("NUCOSEN_UA_PREFIX", default="anonymous") + " / NUCOSen Backend"


UserAgent = get_user_agent()

_WEEKDAY_MAP = {
    "mon": 0, "0": 0, "月": 0,
    "tue": 1, "1": 1, "火": 1,
    "wed": 2, "2": 2, "水": 2,
    "thu": 3, "3": 3, "木": 3,
    "fri": 4, "4": 4, "金": 4,
    "sat": 5, "5": 5, "土": 5,
    "sun": 6, "6": 6, "日": 6,
}
RESERVE_BEFORE_END_MINUTES = 10
BOT_LIVE_DESCRIPTION_MARKER = "Powered by STSen"
BOT_LIVE_REQUIRED_CATEGORY = "動画紹介"


def is_program_overlap_error(error_code: str) -> bool:
    code = (error_code or "").strip().upper()
    if not code or code == "OVERLAP_MAINTENANCE":
        return False
    return (
        "OVERLAP" in code
        or "CONFLICT" in code
        or code in {"ALREADY_RESERVED", "PROGRAM_DUPLICATED"}
    )


def _intervals_overlap(
    start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime
) -> bool:
    return start_a < end_b and start_b < end_a


class NoReservationSlotError(RuntimeError):
    pass


def _get_reserve_tz() -> timezone:
    offset_hours = max(-12, min(14, _get_conf_int("RESERVE_TIMEZONE_OFFSET", 9)))
    return timezone(timedelta(hours=offset_hours))


def format_local_datetime(dt: Optional[datetime]) -> str:
    if dt is None:
        return "予定なし"
    offset_hours = max(-12, min(14, _get_conf_int("RESERVE_TIMEZONE_OFFSET", 9)))
    local_dt = dt.astimezone(timezone(timedelta(hours=offset_hours)))
    if offset_hours == 9:
        tz_label = "JST"
    elif offset_hours == 0:
        tz_label = "UTC"
    else:
        tz_label = f"UTC{offset_hours:+d}"
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} {tz_label}"


def parse_reserve_weekdays() -> set[int]:
    raw = _get_conf("RESERVE_WEEKDAYS", default="mon,tue,wed,thu,fri,sat,sun")
    days: set[int] = set()
    for part in raw.split(","):
        token = part.strip().lower()
        if token in _WEEKDAY_MAP:
            days.add(_WEEKDAY_MAP[token])
    return days or {0, 1, 2, 3, 4, 5, 6}


def parse_reserve_slots() -> List[Tuple[int, int, Optional[int]]]:
    """Parse RESERVE_SLOTS (e.g. '00:00,12:00' or '00:00/360,20:00/240') into sorted (hour, minute, duration_or_None)."""
    raw = _get_conf("RESERVE_SLOTS", default="00:00")
    slots: List[Tuple[int, int, Optional[int]]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        dur: Optional[int] = None
        if "/" in item:
            time_part, dur_part = item.split("/", 1)
            try:
                parsed_dur = int(dur_part.strip())
                if parsed_dur > 0:
                    dur = parsed_dur
            except ValueError:
                getLogger(__name__).warning("無効なスロット放送時間指定を無視します: %s", item)
        else:
            time_part = item

        parts = time_part.strip().split(":")
        if len(parts) != 2:
            getLogger(__name__).warning("無効なスロット時刻指定を無視します: %s", item)
            continue
        try:
            hh, mm = int(parts[0]), int(parts[1])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                slots.append((hh, mm, dur))
        except ValueError:
            getLogger(__name__).warning("無効なスロット時刻指定を無視します: %s", item)

    if not slots:
        slots = [(0, 0, None)]
    slots.sort(key=lambda x: (x[0], x[1]))
    return slots


def parse_reserve_blackout_periods() -> List[Tuple[date, date]]:
    """Parse inclusive reservation blackout date ranges."""
    raw = _get_conf("RESERVE_BLACKOUTS", default="[]").strip()
    if not raw:
        return []
    try:
        periods = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("RESERVE_BLACKOUTS の JSON が不正です") from exc
    if not isinstance(periods, list):
        raise ValueError("RESERVE_BLACKOUTS は配列で指定してください")

    parsed: List[Tuple[date, date]] = []
    for period in periods:
        try:
            if not isinstance(period, dict):
                raise ValueError("休止期間データがオブジェクトではありません")
            start_text = str(period["start_date"])
            end_text = str(period["end_date"])
            start_date = date.fromisoformat(start_text)
            end_date = date.fromisoformat(end_text)
            if start_date.isoformat() != start_text or end_date.isoformat() != end_text:
                raise ValueError("日付は YYYY-MM-DD 形式で指定してください")
            if start_date > end_date:
                raise ValueError("休止期間の終了日は開始日以降にしてください")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"無効な RESERVE_BLACKOUTS 期間です: {exc}") from exc
        parsed.append((start_date, end_date))
    return sorted(parsed)


def _is_blackout_date(target_date: date, periods: List[Tuple[date, date]]) -> bool:
    return any(start <= target_date <= end for start, end in periods)


def is_blackout_time(target_time: Optional[datetime] = None) -> bool:
    """Return whether target_time falls on a blackout date in the configured reserve timezone."""
    tz = _get_reserve_tz()
    base_time = datetime.now(timezone.utc) if target_time is None else target_time.astimezone(timezone.utc)
    local_date = base_time.astimezone(tz).date()
    return _is_blackout_date(local_date, parse_reserve_blackout_periods())


@dataclass(frozen=True)
class EventPickupConfig:
    slot_key: str
    event_name: str
    tags: Tuple[str, ...]
    exact_tags: Tuple[str, ...]
    probability: int
    start_utc: datetime
    end_utc: datetime


def _normalize_tag_tuple(raw: Any) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        return ()

    normalized: List[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        lowered = cleaned.lower()
        if lowered not in seen:
            seen.add(lowered)
            normalized.append(cleaned)
    return tuple(normalized)


def _parse_event_pickup_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "t", "y", "yes")
    return bool(value)


def _parse_event_probability(value: Any, default: int = 70) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(100, parsed))


def parse_reserve_calendar_entries() -> Dict[date, List[Dict[str, Any]]]:
    """Parse one-off reservation entries (including optional event pickup settings) keyed by local date."""
    raw = _get_conf("RESERVE_CALENDAR", default="[]").strip()
    if not raw:
        return {}
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError:
        getLogger(__name__).warning("RESERVE_CALENDAR の JSON が不正なため、週次設定を使用します")
        return {}
    if not isinstance(entries, list):
        getLogger(__name__).warning("RESERVE_CALENDAR は配列で指定してください")
        return {}

    tz = _get_reserve_tz()
    by_date: Dict[date, List[Dict[str, Any]]] = {}
    for entry in entries:
        try:
            if not isinstance(entry, dict):
                raise ValueError("予定データがオブジェクトではありません")
            date_text = str(entry["date"])
            event_date = date.fromisoformat(date_text)
            if event_date.isoformat() != date_text:
                raise ValueError("日付は YYYY-MM-DD 形式で指定してください")
            time_text = str(entry["time"])
            event_time = datetime_time.fromisoformat(time_text)
            if event_time.strftime("%H:%M") != time_text:
                raise ValueError("時刻は HH:MM 形式で指定してください")
            duration = int(entry["duration_minutes"])
            if not 30 <= duration <= 1440:
                raise ValueError("放送時間は30〜1440分で指定してください")
        except (KeyError, TypeError, ValueError) as exc:
            getLogger(__name__).warning("無効な RESERVE_CALENDAR 予定を無視します: %s", exc)
            continue

        event_pickup: Optional[EventPickupConfig] = None
        if _parse_event_pickup_bool(entry.get("event_pickup_enabled", False)):
            slot_key = f"{event_date.isoformat()}T{event_time.strftime('%H:%M')}"
            event_tags = _normalize_tag_tuple(entry.get("event_tags"))
            event_tags_exact = _normalize_tag_tuple(entry.get("event_tags_exact"))
            if event_tags or event_tags_exact:
                start_local = datetime.combine(event_date, event_time, tzinfo=tz)
                start_utc = start_local.astimezone(timezone.utc)
                end_utc = start_utc + timedelta(minutes=duration)
                event_name = str(entry.get("event_name") or "").strip()[:60]
                probability = _parse_event_probability(entry.get("event_probability", 70))
                event_pickup = EventPickupConfig(
                    slot_key=slot_key,
                    event_name=event_name,
                    tags=event_tags,
                    exact_tags=event_tags_exact,
                    probability=probability,
                    start_utc=start_utc,
                    end_utc=end_utc,
                )
            else:
                getLogger(__name__).warning(
                    "イベントピックアップが有効ですが優先タグが未設定のため無視します: %s",
                    slot_key,
                )

        by_date.setdefault(event_date, []).append(
            {
                "hour": event_time.hour,
                "minute": event_time.minute,
                "duration_minutes": duration,
                "event_pickup": event_pickup,
            }
        )

    for day_slots in by_date.values():
        day_slots.sort(key=lambda slot: (slot["hour"], slot["minute"]))
    return by_date


def parse_reserve_calendar() -> Dict[date, List[Tuple[int, int, int]]]:
    """Parse one-off reservation entries keyed by local date."""
    parsed_entries = parse_reserve_calendar_entries()
    return {
        event_date: [
            (slot["hour"], slot["minute"], slot["duration_minutes"])
            for slot in day_slots
        ]
        for event_date, day_slots in parsed_entries.items()
    }


def get_active_event_pickup(now: Optional[datetime] = None) -> Optional[EventPickupConfig]:
    """Return the active EventPickupConfig for the given time, or None if inactive."""
    tz = _get_reserve_tz()
    now_utc = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    local_today = now_utc.astimezone(tz).date()
    blackout_periods = parse_reserve_blackout_periods()
    entries_by_date = parse_reserve_calendar_entries()

    active_candidates: List[EventPickupConfig] = []
    for day_offset in (-1, 0, 1):
        entry_date = local_today + timedelta(days=day_offset)
        if _is_blackout_date(entry_date, blackout_periods):
            continue
        for entry in entries_by_date.get(entry_date, []):
            event_pickup = entry.get("event_pickup")
            if event_pickup is not None and event_pickup.start_utc <= now_utc < event_pickup.end_utc:
                active_candidates.append(event_pickup)

    if not active_candidates:
        return None
    return max(active_candidates, key=lambda ep: ep.start_utc)


def get_event_pickup_for_slot(start_time_utc: datetime) -> Optional[EventPickupConfig]:
    """Return EventPickupConfig matching the exact slot start time, if any."""
    tz = _get_reserve_tz()
    target_utc = start_time_utc.astimezone(timezone.utc)
    local_date = target_utc.astimezone(tz).date()
    blackout_periods = parse_reserve_blackout_periods()
    if _is_blackout_date(local_date, blackout_periods):
        return None

    for entry in parse_reserve_calendar_entries().get(local_date, []):
        event_pickup = entry.get("event_pickup")
        if event_pickup is not None and event_pickup.start_utc == target_utc:
            return event_pickup
    return None


def apply_event_pickup_to_live_metadata(
    title: str,
    tags: List[str],
    event_pickup: Optional[EventPickupConfig],
    max_tags: int = 10,
    max_title_length: int = 100,
) -> Tuple[str, List[str]]:
    """Apply event name to live title and append event priority tags to broadcast tags."""
    if event_pickup is None:
        return title, list(tags)

    effective_title = (title or "").strip()
    if event_pickup.event_name:
        marker = f"【{event_pickup.event_name}】"
        if marker not in effective_title:
            candidate = f"{effective_title} {marker}" if effective_title else marker
            if len(candidate) <= max_title_length:
                effective_title = candidate
            elif len(marker) >= max_title_length:
                effective_title = marker[:max_title_length]
            else:
                avail = max_title_length - len(marker) - 1
                if avail > 0 and effective_title:
                    effective_title = f"{effective_title[:avail].rstrip()} {marker}"
                else:
                    effective_title = marker

    merged_tags: List[str] = []
    seen_tags: set[str] = set()
    for tag in list(tags) + list(event_pickup.tags) + list(event_pickup.exact_tags):
        if not isinstance(tag, str):
            continue
        cleaned = tag.strip()
        if not cleaned:
            continue
        lowered = cleaned.lower()
        if lowered in seen_tags:
            continue
        seen_tags.add(lowered)
        merged_tags.append(cleaned)
        if len(merged_tags) >= max_tags:
            break

    return effective_title, merged_tags


def getNextReservationSlot(
    now: Optional[datetime] = None,
    include_lead_time: bool = True,
    blocked_intervals: Optional[Iterable[Tuple[datetime, datetime]]] = None,
    on_slot_skipped: Optional[
        Callable[[datetime, datetime, Optional[datetime], Optional[datetime]], None]
    ] = None,
) -> Tuple[datetime, int]:
    """Return (start_time_utc, duration_minutes) for the next allowed reservation slot."""
    tz = _get_reserve_tz()
    default_duration = max(30, _get_conf_int("DURATION_OVERWRITE", 720))
    lead_minutes = max(0, _get_conf_int("RESERVE_MIN_LEAD_MINUTES", 5)) if include_lead_time else 0
    allowed_weekdays = parse_reserve_weekdays()
    slots = parse_reserve_slots()
    calendar = parse_reserve_calendar()
    blackout_periods = parse_reserve_blackout_periods()
    base_now = datetime.now(tz=tz) if now is None else now.astimezone(tz)
    threshold = base_now + timedelta(minutes=lead_minutes)
    normalized_blocks: List[Tuple[datetime, datetime]] = []
    if blocked_intervals:
        for b_start, b_end in blocked_intervals:
            bs_utc = b_start.astimezone(timezone.utc)
            be_utc = b_end.astimezone(timezone.utc)
            if be_utc > bs_utc:
                normalized_blocks.append((bs_utc, be_utc))

    for day_offset in range(0, 367):
        target_date = base_now.date() + timedelta(days=day_offset)
        if _is_blackout_date(target_date, blackout_periods):
            continue
        calendar_slots = calendar.get(target_date)
        if calendar_slots is not None:
            day_slots = calendar_slots
        elif target_date.weekday() in allowed_weekdays:
            day_slots = [
                (hh, mm, slot_dur if slot_dur is not None else default_duration)
                for hh, mm, slot_dur in slots
            ]
        else:
            continue

        for hh, mm, duration in day_slots:
            candidate = datetime.combine(target_date, datetime_time(hour=hh, minute=mm, tzinfo=tz))
            if candidate < threshold:
                continue
            candidate_utc = candidate.astimezone(timezone.utc)
            candidate_end_utc = candidate_utc + timedelta(minutes=duration)
            overlapping = next(
                (
                    (b_start, b_end)
                    for b_start, b_end in normalized_blocks
                    if _intervals_overlap(candidate_utc, candidate_end_utc, b_start, b_end)
                ),
                None,
            )
            if overlapping is not None:
                b_start, b_end = overlapping
                getLogger(__name__).info(
                    "予約候補スロット (%s 〜 %s) が既存の非Bot枠 (%s 〜 %s) と重複するためスキップします。",
                    format_local_datetime(candidate_utc),
                    format_local_datetime(candidate_end_utc),
                    format_local_datetime(b_start),
                    format_local_datetime(b_end),
                )
                if on_slot_skipped is not None:
                    on_slot_skipped(candidate_utc, candidate_end_utc, b_start, b_end)
                continue
            return (candidate_utc, duration)

    raise NoReservationSlotError("E10 次の367日間に予約可能な放送枠がありません")


def shouldReserveNextLive(
    current_live_end: datetime,
    now: Optional[datetime] = None,
    minutes_before_end: Optional[int] = None,
) -> bool:
    """Return whether the current live is within the reservation trigger window before its scheduled end."""
    now_utc = datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)
    end_utc = current_live_end.astimezone(timezone.utc)
    lead_minutes = RESERVE_BEFORE_END_MINUTES if minutes_before_end is None else max(0, minutes_before_end)
    return now_utc >= end_utc - timedelta(minutes=lead_minutes)


@retry(
    NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".getLives")
)
def getLives(session: Session) -> Tuple[Optional[str], Optional[str]]:
    # NOTE - 戻り値 : (オンエア枠, 次枠)
    if session.cookie is None:
        session.login()
        raise ReLoggedIn("L00 ログインセッション更新")
    url = "https://live2.nicovideo.jp/unama/tool/v2/onairs/user"
    header = {
        "X-niconico-session": session.getSessionString(),
        "User-agent": get_user_agent(),
    }
    resp = get(url, headers=header, timeout=DEFAULT_TIMEOUT)
    if resp.status_code == 401:
        session.login()
        raise ReLoggedIn("L01 ログインセッション更新")
    resp.raise_for_status()
    result = dict(resp.json()).get("data", {})
    currentProgram = result.get("programId", None)
    nextProgram = result.get("nextProgramId", None)
    if nextProgram == currentProgram:
        nextProgram = None
    return (currentProgram, nextProgram)


def sGetLives(session: Session) -> Tuple[str, str]:
    result = getLives(session)
    if result[0] is None or result[1] is None:
        getLogger(__name__).critical(
            "C0L 枠情報取得エラー {0} {1}".format(result[0], result[1])
        )
        sys.exit(1)
    else:
        return (str(result[0]), str(result[1]))


_last_message_time = 0.0
_operator_comment_lock = Lock()


@retry(
    NetworkErrors,
    tries=10,
    delay=1,
    backoff=2,
    logger=getLogger(__name__ + ".showMessage"),
)
def showMessage(liveId: str, msg: str, session: Session, *, permanent: bool = False):
    global _last_message_time
    url = "https://live2.nicovideo.jp/watch/{0}/operator_comment".format(liveId)
    payload = {"text": msg, "isPermanent": permanent}
    header = {"User-Agent": get_user_agent()}
    with _operator_comment_lock:
        now = time.monotonic()
        if _last_message_time > 0:
            elapsed = now - _last_message_time
            if elapsed < 3.0:
                time.sleep(3.0 - elapsed)
        resp = put(url, json=payload, headers=header, cookies=session.cookie, timeout=10)
        _last_message_time = time.monotonic()

    if resp.status_code == 400:
        try:
            resp_json = resp.json()
            error_code = resp_json.get("meta", {}).get("errorCode", "")
        except Exception:
            error_code = ""

        if error_code == "TOO_MANY_ACCESS":
            getLogger(__name__).warning(
                "短時間に大量の投稿を行ったため、運営コメントの送信をスキップします: {0}".format(msg)
            )
            return
        else:
            error_msg = "運営コメントの送信で不明なエラーが発生しました: {0}".format(resp.text)
            getLogger(__name__).error(error_msg)
            raise RuntimeError(error_msg)

    if resp.status_code == 401:
        session.login()
        raise ReLoggedIn("L02 ログインセッション更新")
    resp.raise_for_status()


def generateLiveDict(category: str, communityId: str, tags: List[str]):
    tagDicts = []
    seen_tags: set[str] = set()
    for tag in tags:
        if not isinstance(tag, str):
            continue
        cleaned = tag.strip()
        if not cleaned or cleaned in seen_tags:
            continue
        seen_tags.add(cleaned)
        tagDicts.append({"label": cleaned, "isLocked": True})
    # TODO - Trueではなく"true"とするべき？
    #        quote.py isSoundOnlyは"true"でないと機能しない

    # ピックアップ時間の動的パースとフォーマット
    starts = [s.strip() for s in _get_conf("PICKUP_START_TIME", default="19:00").split(",") if s.strip()]
    ends = [e.strip() for e in _get_conf("PICKUP_END_TIME", default="21:00").split(",") if e.strip()]
    
    if len(starts) != len(ends):
        getLogger(__name__).warning(
            "設定エラー: PICKUP_START_TIME (要素数 %d) と PICKUP_END_TIME (要素数 %d) の数が一致しません。短い方に合わせて処理されます。",
            len(starts), len(ends)
        )
    
    pickup_ranges = []
    for s, e in zip(starts, ends):
        pickup_ranges.append(f"{s}〜{e}")
        
    pickup_time_str = ", ".join(pickup_ranges) if pickup_ranges else "未設定"

    # 番組説明文の取得と置換
    base_description = _get_conf(
        "NUCOSEN_LIVE_DESCRIPTION",
        default='<font size="+1">NUCOSenへようこそ！</font>',
    )
    replaced_description = base_description.replace("{pickup_time}", pickup_time_str)

    return {
        "title": "{0}".format(category),
        # NOTE - For users who will modify this text:
        #        （以下の権利表示を変更しようとしている方へ：）
        #        If you modify the program (including this text),
        #        you must disclose the source code in accordance with AGPLv3.
        #        Violation of the license will be actionable under copyright law.
        "description": replaced_description
        + "<br /><br />========== Powered by STSen =========="
        + "<br />この生放送はBotにより自動的に配信されています。<br />"
        + "配信システムのソースコードは "
        + "https://github.com/komatti365/broadcast"
        + " で入手できます<br />"
        + "尚、私が改変する前のソースコードはこちらで公開されています。"
        + " https://github.com/nucosen/broadcast by sitting-cat <br />"
        + "=======================================",
        "category": "動画紹介",
        "tags": tagDicts,
        "communityId": communityId,
        "optionalCategories": [],
        "isTagOwnerLock": True,
        "isMemberOnly": False,
        "isTimeshiftEnabled": _get_conf_bool("NUCOSEN_TIMESHIFT_ENABLED", default=False),
        "isUadEnabled": not _get_conf_bool("NUCOSEN_USER_AD_DISABLED", default=False),
        "isAutoCommentFilterEnabled": False,
        "maxQuality": _get_conf("RESERVE_MAX_QUALITY", default="6Mbps720p") or "6Mbps720p",
        "rightsItems": [],
        "isCppLinkable": False,
        "isCppAutoRegistration": False
    }


@retry(
    NetworkErrors,
    tries=10,
    delay=1,
    backoff=2,
    logger=getLogger(__name__ + ".takeReservation"),
)
def takeReservation(
    liveDict: Dict[Any, Any], startTime: datetime, duration: int, session: Session
) -> Response:
    # TODO - This function SHOULD returns JSON decodable response ONLY.
    url = "https://live2.nicovideo.jp/unama/api/v2/programs"
    header = {"User-Agent": get_user_agent(), "X-niconico-session": session.getSessionString()}
    payload = liveDict
    payload["reservationBeginTime"] = startTime.strftime("%Y-%m-%dT%H:%M:%SZ")
    payload["durationMinutes"] = duration
    response = post(url=url, headers=header, json=payload, timeout=DEFAULT_TIMEOUT)

    if response.status_code == 401:
        session.login()
        raise ReLoggedIn("L03 ログインセッション更新")

    try:
        responseJson: dict = response.json()
        responseMeta: dict = responseJson.get("meta", {}) if isinstance(responseJson, dict) else {}
    except ValueError:
        if response.status_code > 399:
            getLogger(__name__).info("枠予約失敗 (非JSON応答 HTTP %d): %s", response.status_code, response.text)
            response.raise_for_status()
        raise

    error_code = str(responseMeta.get("errorCode", "") or "")
    if response.status_code == 400 and (
        error_code == "OVERLAP_MAINTENANCE" or is_program_overlap_error(error_code)
    ):
        return response
    if response.status_code > 399:
        getLogger(__name__).info("枠予約失敗 : {0}".format(response.text))
        response.raise_for_status()
    return response


def getStartTimeOfNextLive(now: Optional[datetime] = None) -> datetime:
    start_utc, _ = getNextReservationSlot(now=now, include_lead_time=(now is None))
    return start_utc


def _extract_reserved_live_id(response: Response) -> Optional[str]:
    try:
        response_json = response.json()
    except (ValueError, TypeError, AttributeError):
        return None
    if not isinstance(response_json, dict):
        return None

    candidates: List[Dict[Any, Any]] = []
    data = response_json.get("data")
    if isinstance(data, dict):
        candidates.append(data)
        program = data.get("program")
        if isinstance(program, dict):
            candidates.append(program)
    candidates.append(response_json)

    for candidate in candidates:
        for key in ("id", "programId", "nvid", "liveId", "nicoliveProgramId"):
            val = candidate.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    for candidate in candidates:
        for key in ("watchPageUrl", "url"):
            val = candidate.get(key)
            if isinstance(val, str):
                match = re.search(r"\b(lv\d+)\b", val)
                if match:
                    return match.group(1)

    return None


def _resolve_reserved_live_id(
    response: Response, session: Session, seen_ids: Optional[set[str]] = None
) -> Optional[str]:
    reserved_id = _extract_reserved_live_id(response)
    if reserved_id:
        return reserved_id

    try:
        _, next_id = getLives(session)
    except NetworkErrors + (ValueError, RuntimeError) as err:
        getLogger(__name__).warning("予約後の次枠ID取得に失敗しました: %s", err)
        return None

    if isinstance(next_id, str):
        cleaned = next_id.strip()
        if cleaned and (seen_ids is None or cleaned not in seen_ids):
            return cleaned

    getLogger(__name__).warning("予約完了レスポンスから次枠IDを取得できませんでした")
    return None


def _overlaps_any_interval(
    start_utc: datetime,
    end_utc: datetime,
    intervals: List[Tuple[datetime, datetime]],
) -> bool:
    return any(_intervals_overlap(start_utc, end_utc, b_start, b_end) for b_start, b_end in intervals)


def reserveLiveToGetOverMaintenance(
    liveDict: Dict[Any, Any],
    defaultStartTime: datetime,
    session: Session,
    default_duration: Optional[int] = None,
    blocked_intervals: Optional[Iterable[Tuple[datetime, datetime]]] = None,
) -> List[str]:
    step_minutes = max(5, _get_conf_int("RESERVE_MAINTENANCE_STEP_MINUTES", 30))
    max_hours = max(1, _get_conf_int("RESERVE_MAINTENANCE_MAX_HOURS", 24))
    reserved_live_ids: List[str] = []
    seen_ids: set[str] = set()
    normalized_blocks: List[Tuple[datetime, datetime]] = []
    if blocked_intervals:
        for b_start, b_end in blocked_intervals:
            bs_utc = b_start.astimezone(timezone.utc)
            be_utc = b_end.astimezone(timezone.utc)
            if be_utc > bs_utc:
                normalized_blocks.append((bs_utc, be_utc))

    def _is_program_overlap_response(resp: Response) -> bool:
        try:
            meta = resp.json().get("meta", {})
        except (ValueError, TypeError, AttributeError):
            return False
        return isinstance(meta, dict) and is_program_overlap_error(
            str(meta.get("errorCode", "") or "")
        )

    if default_duration is not None:
        slot_end_time = defaultStartTime + timedelta(minutes=default_duration)
        try:
            next_slot_start = getStartTimeOfNextLive(defaultStartTime + timedelta(minutes=1))
            slot_end_time = min(slot_end_time, next_slot_start)
        except NoReservationSlotError:
            pass

        currentDuration = int((slot_end_time - defaultStartTime).total_seconds()) // 60
        first_reserved = False
        if currentDuration < 30:
            getLogger(__name__).warning("W21 枠予約アボート")
        else:
            while currentDuration >= 30:
                candidate_end = defaultStartTime + timedelta(minutes=currentDuration)
                if _overlaps_any_interval(defaultStartTime, candidate_end, normalized_blocks):
                    currentDuration -= step_minutes
                    getLogger(__name__).info(
                        "メンテ回避短縮スキップ (既存枠重複): %s (%d分)",
                        defaultStartTime.isoformat(),
                        currentDuration,
                    )
                    continue
                resp = takeReservation(dict(liveDict), defaultStartTime, currentDuration, session)
                if resp.status_code == 201:
                    reserved_id = _resolve_reserved_live_id(resp, session, seen_ids)
                    if reserved_id and reserved_id not in seen_ids:
                        reserved_live_ids.append(reserved_id)
                        seen_ids.add(reserved_id)
                    first_reserved = True
                    break
                if resp.status_code == 400 and _is_program_overlap_response(resp):
                    getLogger(__name__).info(
                        "メンテ回避短縮中に他枠との重複応答を検知したため中断します: %s (%d分)",
                        defaultStartTime.isoformat(),
                        currentDuration,
                    )
                    break
                currentDuration -= step_minutes
                getLogger(__name__).info("メンテ回避短縮再試行: %s (%d分)", defaultStartTime.isoformat(), currentDuration)
            else:
                getLogger(__name__).error("E20 枠予約失敗")

        shift_start_offset = max(step_minutes, currentDuration) if first_reserved else step_minutes
        currentStartTime: datetime = defaultStartTime + timedelta(minutes=shift_start_offset)
        max_attempts = max(1, (max_hours * 60) // step_minutes)
        blackout_periods = parse_reserve_blackout_periods()
        for _ in range(max_attempts):
            if currentStartTime >= slot_end_time:
                break
            local_date = currentStartTime.astimezone(_get_reserve_tz()).date()
            if _is_blackout_date(local_date, blackout_periods):
                break
            liveDuration = int((slot_end_time - currentStartTime).total_seconds()) // 60
            if liveDuration < 30:
                break
            candidate_end = currentStartTime + timedelta(minutes=liveDuration)
            if _overlaps_any_interval(currentStartTime, candidate_end, normalized_blocks):
                currentStartTime += timedelta(minutes=step_minutes)
                getLogger(__name__).info(
                    "メンテ回避シフトスキップ (既存枠重複): %s (%d分)",
                    currentStartTime.isoformat(),
                    liveDuration,
                )
                continue
            resp = takeReservation(dict(liveDict), currentStartTime, liveDuration, session)
            if resp.status_code == 201:
                reserved_id = _resolve_reserved_live_id(resp, session, seen_ids)
                if reserved_id and reserved_id not in seen_ids:
                    reserved_live_ids.append(reserved_id)
                    seen_ids.add(reserved_id)
                break
            if resp.status_code == 400 and _is_program_overlap_response(resp):
                currentStartTime += timedelta(minutes=step_minutes)
                getLogger(__name__).info(
                    "メンテ回避シフト中に他枠との重複応答を検知しスキップ: %s (%d分)",
                    currentStartTime.isoformat(),
                    liveDuration,
                )
                continue
            currentStartTime += timedelta(minutes=step_minutes)
            getLogger(__name__).info("メンテ回避シフト再試行: %s (%d分)", currentStartTime.isoformat(), liveDuration)
        else:
            getLogger(__name__).error("E21 枠予約失敗")
        return reserved_live_ids

    try:
        endTime = getStartTimeOfNextLive(defaultStartTime + timedelta(minutes=1))
        currentDuration = min(1440, int((endTime - defaultStartTime).total_seconds()) // 60)
    except NoReservationSlotError:
        currentDuration = 0

    if currentDuration < 30:
        getLogger(__name__).warning("W21 枠予約アボート")
    else:
        while currentDuration >= 30:
            candidate_end = defaultStartTime + timedelta(minutes=currentDuration)
            if _overlaps_any_interval(defaultStartTime, candidate_end, normalized_blocks):
                currentDuration -= step_minutes
                getLogger(__name__).info(
                    "メンテ回避短縮スキップ (既存枠重複): %s (%d分)",
                    defaultStartTime.isoformat(),
                    currentDuration,
                )
                continue
            resp = takeReservation(dict(liveDict), defaultStartTime, currentDuration, session)
            if resp.status_code == 201:
                reserved_id = _resolve_reserved_live_id(resp, session, seen_ids)
                if reserved_id and reserved_id not in seen_ids:
                    reserved_live_ids.append(reserved_id)
                    seen_ids.add(reserved_id)
                break
            if resp.status_code == 400 and _is_program_overlap_response(resp):
                getLogger(__name__).info(
                    "メンテ回避短縮中に他枠との重複応答を検知したため中断します: %s (%d分)",
                    defaultStartTime.isoformat(),
                    currentDuration,
                )
                break
            currentDuration -= step_minutes
            getLogger(__name__).info("メンテ回避短縮再試行: %s (%d分)", defaultStartTime.isoformat(), currentDuration)
        else:
            getLogger(__name__).error("E20 枠予約失敗")

    currentStartTime = defaultStartTime + timedelta(minutes=max(step_minutes, currentDuration))
    max_attempts = max(1, (max_hours * 60) // step_minutes)
    blackout_periods = parse_reserve_blackout_periods()
    for _ in range(max_attempts):
        local_date = currentStartTime.astimezone(_get_reserve_tz()).date()
        if _is_blackout_date(local_date, blackout_periods):
            try:
                currentStartTime = getStartTimeOfNextLive(currentStartTime + timedelta(minutes=1))
            except NoReservationSlotError:
                break
            continue
        try:
            endTime = getStartTimeOfNextLive(currentStartTime + timedelta(minutes=1))
        except NoReservationSlotError:
            break
        liveDuration = min(1440, int((endTime - currentStartTime).total_seconds()) // 60)
        if liveDuration < 30:
            currentStartTime += timedelta(minutes=step_minutes)
            continue
        candidate_end = currentStartTime + timedelta(minutes=liveDuration)
        if _overlaps_any_interval(currentStartTime, candidate_end, normalized_blocks):
            currentStartTime += timedelta(minutes=step_minutes)
            getLogger(__name__).info(
                "メンテ回避シフトスキップ (既存枠重複): %s (%d分)",
                currentStartTime.isoformat(),
                liveDuration,
            )
            continue
        resp = takeReservation(dict(liveDict), currentStartTime, liveDuration, session)
        if resp.status_code == 201:
            reserved_id = _resolve_reserved_live_id(resp, session, seen_ids)
            if reserved_id and reserved_id not in seen_ids:
                reserved_live_ids.append(reserved_id)
                seen_ids.add(reserved_id)
            break
        if resp.status_code == 400 and _is_program_overlap_response(resp):
            currentStartTime += timedelta(minutes=step_minutes)
            getLogger(__name__).info(
                "メンテ回避シフト中に他枠との重複応答を検知しスキップ: %s (%d分)",
                currentStartTime.isoformat(),
                liveDuration,
            )
            continue
        currentStartTime += timedelta(minutes=step_minutes)
        getLogger(__name__).info("メンテ回避シフト再試行: %s (%d分)", currentStartTime.isoformat(), liveDuration)
    else:
        getLogger(__name__).error("E21 枠予約失敗")
    return reserved_live_ids


def reserveLive(
    title: str,
    communityId: str,
    tags: List[str],
    session: Session,
    *,
    blocked_intervals: Optional[Iterable[Tuple[datetime, datetime]]] = None,
    on_slot_skipped: Optional[
        Callable[[datetime, datetime, Optional[datetime], Optional[datetime]], None]
    ] = None,
    max_overlap_skips: int = 5,
) -> List[str]:
    search_from: Optional[datetime] = None
    attempts = max(1, max_overlap_skips + 1)

    for attempt in range(attempts):
        try:
            if (
                search_from is None
                and not blocked_intervals
                and on_slot_skipped is None
            ):
                startTime, duration = getNextReservationSlot()
            else:
                slot_kwargs: Dict[str, Any] = {}
                if search_from is not None:
                    slot_kwargs["now"] = search_from
                    slot_kwargs["include_lead_time"] = False
                if blocked_intervals:
                    slot_kwargs["blocked_intervals"] = blocked_intervals
                if on_slot_skipped is not None:
                    slot_kwargs["on_slot_skipped"] = on_slot_skipped
                startTime, duration = getNextReservationSlot(**slot_kwargs)
        except NoReservationSlotError:
            getLogger(__name__).warning("予約可能な放送枠がないため、枠予約をスキップします")
            return []

        event_pickup = get_event_pickup_for_slot(startTime)
        effective_title, effective_tags = apply_event_pickup_to_live_metadata(
            title, tags, event_pickup
        )
        liveDict = generateLiveDict(effective_title, communityId, effective_tags)
        getLogger(__name__).info(
            "次枠予約を実行します: start=%s (UTC), duration=%d分",
            startTime.strftime("%Y-%m-%dT%H:%M:%SZ"),
            duration,
        )

        response = takeReservation(dict(liveDict), startTime, duration, session)
        responseJson: dict = response.json()
        responseMeta: dict = responseJson.get("meta", {})
        status = responseMeta.get("status", 0)
        error_code = str(responseMeta.get("errorCode", "") or "")

        if status not in [201, 400]:
            getLogger(__name__).warning("W20 枠予約失敗 {0}".format(responseJson))
            response.raise_for_status()
            return []
        if status == 201:
            getLogger(__name__).info("予約完了/{0}".format(responseJson))
            reserved_id = _resolve_reserved_live_id(response, session)
            return [reserved_id] if reserved_id else []
        if error_code == "OVERLAP_MAINTENANCE":
            return reserveLiveToGetOverMaintenance(
                liveDict,
                startTime,
                session,
                default_duration=duration,
                blocked_intervals=blocked_intervals,
            )
        if is_program_overlap_error(error_code):
            slot_end = startTime + timedelta(minutes=duration)
            getLogger(__name__).info(
                "予約候補スロット (%s 〜 %s) が既存枠と重複したため (%s) 次のスロットを試行します (%d/%d)。",
                format_local_datetime(startTime),
                format_local_datetime(slot_end),
                error_code,
                attempt + 1,
                attempts,
            )
            if on_slot_skipped is not None:
                on_slot_skipped(startTime, slot_end, None, None)
            search_from = startTime + timedelta(minutes=1)
            continue

        response.raise_for_status()
        return []

    getLogger(__name__).warning(
        "既存枠との重複が %d 回連続したため、今回の枠予約を中断します。",
        attempts,
    )
    return []


@retry(
    NetworkErrors,
    tries=5,
    delay=1,
    backoff=2,
    logger=getLogger(__name__ + ".getStartTime"),
)
def getStartTime(liveId: str, session: Session) -> datetime:
    url = "https://live2.nicovideo.jp/unama/watch/{0}/programinfo".format(liveId)
    header = {"User-Agent": get_user_agent()}
    response = get(url, headers=header, cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
    if response.status_code == 401:
        session.login()
        raise ReLoggedIn("L04 ログインセッション更新")
    response.raise_for_status()
    result = response.json()
    beginUnixTime = int(result["data"]["beginAt"])
    return datetime.fromtimestamp(beginUnixTime, timezone.utc)


@retry(
    NetworkErrors,
    tries=5,
    delay=1,
    backoff=2,
    logger=getLogger(__name__ + ".getEndTime"),
)
def getEndTime(liveId: str, session: Session) -> datetime:
    url = "https://live2.nicovideo.jp/unama/watch/{0}/programinfo".format(liveId)
    header = {"User-Agent": get_user_agent()}
    response = get(url, headers=header, cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
    if response.status_code == 401:
        session.login()
        raise ReLoggedIn("L05 ログインセッション更新")
    if response.status_code == 404:
        return datetime.now(timezone.utc)
    response.raise_for_status()
    result = response.json()
    beginUnixTime = int(result["data"]["endAt"])
    return datetime.fromtimestamp(beginUnixTime, timezone.utc)


@retry(
    NetworkErrors,
    tries=5,
    delay=1,
    backoff=2,
    logger=getLogger(__name__ + ".getProgramInfo"),
)
def getProgramInfo(liveId: str, session: Session) -> Optional[Dict[str, Any]]:
    url = "https://live2.nicovideo.jp/unama/watch/{0}/programinfo".format(liveId)
    header = {"User-Agent": get_user_agent()}
    response = get(url, headers=header, cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
    if response.status_code == 401:
        session.login()
        raise ReLoggedIn("L06 ログインセッション更新")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    data = response.json().get("data")
    return data if isinstance(data, dict) else None


def parse_program_start_time(info: Optional[Dict[str, Any]]) -> Optional[datetime]:
    if not isinstance(info, dict):
        return None
    raw_begin = info.get("beginAt")
    if raw_begin is None or isinstance(raw_begin, bool):
        return None
    try:
        return datetime.fromtimestamp(int(raw_begin), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_program_time_range(
    info: Optional[Dict[str, Any]],
) -> Optional[Tuple[datetime, datetime]]:
    if not isinstance(info, dict):
        return None
    start_utc = parse_program_start_time(info)
    raw_end = info.get("endAt")
    if start_utc is None or raw_end is None or isinstance(raw_end, bool):
        return None
    try:
        end_utc = datetime.fromtimestamp(int(raw_end), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if end_utc <= start_utc:
        return None
    return (start_utc, end_utc)


def is_program_ended(info: Optional[Dict[str, Any]]) -> bool:
    if info is None:
        return True
    status = str(info.get("status") or "").strip().lower()
    return status in {"end", "ended", "closed"}


def _extract_program_categories(info: Dict[str, Any]) -> List[str]:
    categories: List[str] = []

    def _add(item: Any) -> None:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in categories:
                categories.append(cleaned)
        elif isinstance(item, dict):
            for key in ("name", "label", "id"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    cleaned = val.strip()
                    if cleaned not in categories:
                        categories.append(cleaned)
                    break

    raw_categories = info.get("categories")
    if isinstance(raw_categories, (list, tuple, set)):
        for entry in raw_categories:
            _add(entry)
    elif raw_categories is not None:
        _add(raw_categories)

    raw_category = info.get("category")
    if raw_category is not None:
        _add(raw_category)

    return categories


def _normalize_title_text(text: str) -> str:
    return " ".join(str(text or "").split())


def evaluate_bot_managed_live(
    liveId: str,
    session: Session,
    *,
    managed_live_ids: Optional[Iterable[str]] = None,
    expected_title: Optional[str] = None,
    info: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    cleaned_id = (liveId or "").strip()
    if not cleaned_id:
        return (False, "枠IDが空のためスキップ", None)

    program_info = getProgramInfo(cleaned_id, session) if info is None else info
    if not isinstance(program_info, dict):
        return (False, "番組情報を取得できないためスキップ", None)

    managed_set = {
        str(lid).strip()
        for lid in (managed_live_ids or ())
        if isinstance(lid, str) and lid.strip()
    }
    if cleaned_id in managed_set:
        return (True, "DB登録済みのBot予約枠", program_info)

    raw_expected_title = (
        expected_title
        if expected_title is not None
        else _get_conf("LIVE_TITLE", default="")
    )
    target_title = _normalize_title_text(raw_expected_title)
    actual_title = _normalize_title_text(str(program_info.get("title") or ""))
    description = str(program_info.get("description") or "")
    categories = _extract_program_categories(program_info)

    failed: List[str] = []
    if not target_title or target_title not in actual_title:
        failed.append("タイトル不一致")
    if BOT_LIVE_DESCRIPTION_MARKER not in description:
        failed.append("説明文マーカーなし")
    if BOT_LIVE_REQUIRED_CATEGORY not in categories:
        failed.append("カテゴリ不一致")

    if not failed:
        return (True, "メタデータ3条件一致（タイトル・説明文・カテゴリ）", program_info)
    return (False, f"Bot管理外枠 ({', '.join(failed)})", program_info)


def isBotManagedLive(
    liveId: str,
    session: Session,
    *,
    managed_live_ids: Optional[Iterable[str]] = None,
    expected_title: Optional[str] = None,
    info: Optional[Dict[str, Any]] = None,
) -> bool:
    is_managed, _, _ = evaluate_bot_managed_live(
        liveId,
        session,
        managed_live_ids=managed_live_ids,
        expected_title=expected_title,
        info=info,
    )
    return is_managed
