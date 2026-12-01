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

from datetime import datetime, time as datetime_time, timedelta, timezone
from logging import getLogger
from typing import Any, Dict, List, Optional, Tuple
import os
import sys
import time

from threading import Lock
from requests import get, post, put
from requests.exceptions import ConnectionError as ConnError
from requests.exceptions import HTTPError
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

NetworkErrors = (HTTPError, ConnError, ReLoggedIn)
UserAgent = _get_conf("NUCOSEN_UA_PREFIX", default="anonymous") + " / NUCOSen Backend"

_WEEKDAY_MAP = {
    "mon": 0, "0": 0, "月": 0,
    "tue": 1, "1": 1, "火": 1,
    "wed": 2, "2": 2, "水": 2,
    "thu": 3, "3": 3, "木": 3,
    "fri": 4, "4": 4, "金": 4,
    "sat": 5, "5": 5, "土": 5,
    "sun": 6, "6": 6, "日": 6,
}


def _get_reserve_tz() -> timezone:
    offset_hours = max(-12, min(14, _get_conf_int("RESERVE_TIMEZONE_OFFSET", 9)))
    return timezone(timedelta(hours=offset_hours))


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
    raw = _get_conf("RESERVE_SLOTS", default="00:00,12:00")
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
        slots = [(0, 0, None), (12, 0, None)]
    slots.sort(key=lambda x: (x[0], x[1]))
    return slots


def getNextReservationSlot(now: Optional[datetime] = None, include_lead_time: bool = True) -> Tuple[datetime, int]:
    """Return (start_time_utc, duration_minutes) for the next allowed reservation slot."""
    tz = _get_reserve_tz()
    default_duration = max(30, _get_conf_int("DURATION_OVERWRITE", 720))
    lead_minutes = max(0, _get_conf_int("RESERVE_MIN_LEAD_MINUTES", 5)) if include_lead_time else 0
    allowed_weekdays = parse_reserve_weekdays()
    slots = parse_reserve_slots()

    base_now = datetime.now(tz=tz) if now is None else now.astimezone(tz)
    threshold = base_now + timedelta(minutes=lead_minutes)

    for day_offset in range(0, 15):
        target_date = base_now.date() + timedelta(days=day_offset)
        if target_date.weekday() not in allowed_weekdays:
            continue
        for hh, mm, slot_dur in slots:
            candidate = datetime.combine(target_date, datetime_time(hour=hh, minute=mm, tzinfo=tz))
            if candidate >= threshold:
                return (candidate.astimezone(timezone.utc), slot_dur if slot_dur is not None else default_duration)

    getLogger(__name__).error("E10 放送開始時刻算出エラー (フォールバック時刻を使用します)")
    fallback = datetime.combine(base_now.date() + timedelta(days=1), datetime_time(hour=0, tzinfo=tz))
    return (fallback.astimezone(timezone.utc), default_duration)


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
        "X-niconico-session": session.cookie.get("user_session"),
        "User-agent": UserAgent,
    }
    resp = get(url, headers=header)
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
    header = {"User-Agent": UserAgent}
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
    for tag in tags:
        tagDicts.append({"label": tag, "isLocked": True})
    # TODO - Trueではなく"true"とするべき？
    #        quote.py isSoundOnlyは"true"でないと機能しない

    # ピックアップ時間の動的パースとフォーマット
    starts = [s.strip() for s in config("PICKUP_START_TIME", default="19:00").split(",") if s.strip()]
    ends = [e.strip() for e in config("PICKUP_END_TIME", default="21:00").split(",") if e.strip()]
    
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
    base_description = str(
        config(
            "NUCOSEN_LIVE_DESCRIPTION",
            default='<font size="+1">NUCOSenへようこそ！</font>',
        )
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
_operator_comment_lock = Lock()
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
    header = {"User-Agent": UserAgent, "X-niconico-session": session.getSessionString()}
    payload = liveDict
    payload["reservationBeginTime"] = startTime.strftime("%Y-%m-%dT%H:%M:%SZ")
    payload["durationMinutes"] = duration
    response = post(url=url, headers=header, json=payload)
    responseJson: dict = response.json()
    responseMeta: dict = responseJson.get("meta", {})

    if response.status_code == 401:
        session.login()
        raise ReLoggedIn("L03 ログインセッション更新")
    if (
        response.status_code == 400
        and responseMeta.get("errorCode", "") == "OVERLAP_MAINTENANCE"
    ):
        return response
    if response.status_code > 399:
        getLogger(__name__).info("枠予約失敗 : {0}".format(response.text))
        response.raise_for_status()
    return response


def getStartTimeOfNextLive(now: Optional[datetime] = None) -> datetime:
    start_utc, _ = getNextReservationSlot(now=now, include_lead_time=(now is None))
    return start_utc


def reserveLiveToGetOverMaintenance(
    liveDict: Dict[Any, Any], defaultStartTime: datetime, session: Session
):
    step_minutes = max(5, _get_conf_int("RESERVE_MAINTENANCE_STEP_MINUTES", 30))
    max_hours = max(1, _get_conf_int("RESERVE_MAINTENANCE_MAX_HOURS", 24))

    endTime = getStartTimeOfNextLive(defaultStartTime + timedelta(minutes=1))
    currentDuration = int((endTime - defaultStartTime).total_seconds()) // 60
    if currentDuration <= 0:
        getLogger(__name__).warning("W21 枠予約アボート")
    else:
        while currentDuration > 0:
            resp = takeReservation(dict(liveDict), defaultStartTime, currentDuration, session)
            if resp.status_code == 201:
                break
            currentDuration -= step_minutes
            getLogger(__name__).info("メンテ回避短縮再試行: %s (%d分)", defaultStartTime.isoformat(), currentDuration)
        else:
            getLogger(__name__).error("E20 枠予約失敗")

    currentStartTime: datetime = defaultStartTime + timedelta(minutes=max(step_minutes, currentDuration))
    max_attempts = max(1, (max_hours * 60) // step_minutes)
    for _ in range(max_attempts):
        endTime = getStartTimeOfNextLive(currentStartTime + timedelta(minutes=1))
        liveDuration = int((endTime - currentStartTime).total_seconds()) // 60
        if liveDuration <= 0:
            currentStartTime += timedelta(minutes=step_minutes)
            continue
        resp = takeReservation(dict(liveDict), currentStartTime, liveDuration, session)
        if resp.status_code == 201:
            break
        currentStartTime += timedelta(minutes=step_minutes)
        getLogger(__name__).info("メンテ回避シフト再試行: %s (%d分)", currentStartTime.isoformat(), liveDuration)
    else:
        getLogger(__name__).error("E21 枠予約失敗")


@retry(
    NetworkErrors,
    tries=10,
    delay=1,
    backoff=2,
    logger=getLogger(__name__ + ".reserveLive"),
)
def reserveLive(
    title: str, communityId: str, tags: List[str], session: Session
) -> None:
    liveDict = generateLiveDict(title, communityId, tags)
    startTime, duration = getNextReservationSlot()
    getLogger(__name__).info(
        "次枠予約を実行します: start=%s (UTC), duration=%d分",
        startTime.strftime("%Y-%m-%dT%H:%M:%SZ"),
        duration,
    )

    response = takeReservation(dict(liveDict), startTime, duration, session)
    responseJson: dict = response.json()
    responseMeta: dict = responseJson.get("meta", {})
    if responseMeta.get("status", 0) not in [201, 400]:
        getLogger(__name__).warning("W20 枠予約失敗 {0}".format(responseJson))
        response.raise_for_status()
        return
    elif responseMeta["status"] == 201:
        getLogger(__name__).info("予約完了/{0}".format(responseJson))
    elif responseMeta.get("errorCode", "") == "OVERLAP_MAINTENANCE":
        reserveLiveToGetOverMaintenance(liveDict, startTime, session)
    else:
        response.raise_for_status()


@retry(
    NetworkErrors,
    tries=5,
    delay=1,
    backoff=2,
    logger=getLogger(__name__ + ".getStartTime"),
)
def getStartTime(liveId: str, session: Session) -> datetime:
    url = "https://live2.nicovideo.jp/unama/watch/{0}/programinfo".format(liveId)
    header = {"User-Agent": UserAgent}
    response = get(url, headers=header, cookies=session.cookie)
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
    header = {"User-Agent": UserAgent}
    response = get(url, headers=header, cookies=session.cookie)
    if response.status_code == 401:
        session.login()
        raise ReLoggedIn("L05 ログインセッション更新")
    if response.status_code == 404:
        return datetime.now(timezone.utc)
    response.raise_for_status()
    result = response.json()
    beginUnixTime = int(result["data"]["endAt"])
    return datetime.fromtimestamp(beginUnixTime, timezone.utc)
