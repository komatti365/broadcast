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

from decouple import AutoConfig
from os import getcwd
from datetime import timedelta
from logging import getLogger
from typing import Optional, Tuple, Dict, Any, Iterable
from time import sleep
from random import uniform

from requests import delete, get, post, patch
from requests.exceptions import ConnectionError as ConnError
from requests.exceptions import HTTPError
from requests.exceptions import Timeout as RequestTimeout
from retry import retry

from nucosen.sessionCookie import Session

from defusedxml import ElementTree as ET


N_Q_GVI_WARNED_OLD_API = False


class ReLoggedIn(Exception):
    pass


class RetryRequired(Exception):
    pass


config = AutoConfig(getcwd())
NetworkErrors = (HTTPError, ConnError, RequestTimeout, ReLoggedIn, RetryRequired)
DEFAULT_TIMEOUT = 20

def boolConfig(key, default=False):
    value = config(key, default=default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "t", "y", "yes", "on")


def floatConfig(key, default=0.0):
    try:
        return float(config(key, default=str(default)))
    except (TypeError, ValueError):
        return default

NICO_REQUEST_DELAY = max(0.0, floatConfig("NICO_REQUEST_DELAY", 1.0))

def nicovideo_delay():
    delay = max(0.0, floatConfig("NICO_REQUEST_DELAY", 1.0))
    if delay <= 0:
        return
    sleep(delay * uniform(0.9, 1.1))

def get_layout_settings() -> dict:
    """環境変数（またはDBから反映された値）から最新のレイアウト・音量設定を動的に生成します。"""
    layout_mode = config("QUOTE_LAYOUT", default="3")
    
    quote_main = True
    sub_sound_only = False
    
    if layout_mode in ("1", 1):
        quote_main = False
        sub_sound_only = False
    elif layout_mode in ("2", 2):
        quote_main = False
        sub_sound_only = True
    elif layout_mode in ("3", 3):
        quote_main = True
        sub_sound_only = False
    elif layout_mode in ("4", 4):
        quote_main = True
        sub_sound_only = True
    else:
        quote_main = True
        sub_sound_only = False

    sourceList = ("quote", "self") if quote_main else ("self", "quote")
    return {
        "main": {
            "source": sourceList[0],
            "volume": floatConfig("MAIN_VOLUME", 0.5)
        },
        "sub": {
            "source": sourceList[1],
            "volume": floatConfig("SUB_VOLUME", 0.5),
            "isSoundOnly": sub_sound_only
        }
    }
def _quote_bot_uri() -> str:
    if boolConfig("USE_OLD_QUOTE_BOT", default=False):
        return "https://services-eapi.spi.nicovideo.jp/v1/services/quotation/contents/{0}/bots"
    return "https://services-eapi.spi.nicovideo.jp/v1/tools/live/contents/{0}/quotation"

GET_CURRENT_500_RETRIES = 3
GET_CURRENT_500_DELAY = 2.0


@retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".getCurrent"))
def getCurrent(liveId: str, session: Session) -> Optional[str]:
    url = _quote_bot_uri()
    logger = getLogger(__name__ + ".getCurrent")
    for attempt in range(GET_CURRENT_500_RETRIES):
        nicovideo_delay()
        resp = get(url.format(liveId), cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
        if resp.status_code == 401:
            session.login()
            raise ReLoggedIn("L10 ログインセッション更新")
        if resp.status_code == 404:
            return None
        if resp.status_code == 500:
            if attempt + 1 < GET_CURRENT_500_RETRIES:
                wait_seconds = GET_CURRENT_500_DELAY * (attempt + 1)
                logger.info(
                    "引用状態の取得で500エラーが発生しました (%s, %d/%d)。%.0f秒後に再試行します。",
                    liveId,
                    attempt + 1,
                    GET_CURRENT_500_RETRIES,
                    wait_seconds,
                )
                sleep(wait_seconds)
                continue
            logger.info(
                "引用状態の取得が500エラーのため、未引用として処理を続行します: %s",
                liveId,
            )
            return None
        resp.raise_for_status()
        quotationData = dict(resp.json())
        quotationContent = (quotationData.get("currentContent") or {}).get("id", None)
        return quotationContent
    return None


@retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".stop"))
def stop(liveId: str, session: Session):
    url = _quote_bot_uri()
    nicovideo_delay()
    resp = delete(url.format(liveId), cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
    if resp.status_code == 401:
        session.login()
        raise ReLoggedIn("L11 ログインセッション更新")
    if resp.status_code == 404:
        getLogger(__name__).info("停止すべき引用が存在しませんでした。")
        return
    resp.raise_for_status()


def hasNgTag(video_tags: Iterable[str], ngTags: set, ngTagsExact: set = None) -> bool:
    tags = [t.strip() for t in video_tags if isinstance(t, str) and t.strip()]
    tags_set = set(tags)

    # 完全一致でのNGチェック
    if ngTagsExact:
        clean_exact = {t.strip() for t in ngTagsExact if isinstance(t, str) and t.strip()}
        if len(clean_exact & tags_set) > 0:
            return True

    # 部分一致でのNGチェック
    for ng_tag in ngTags or ():
        if not isinstance(ng_tag, str):
            continue
        clean_ng_tag = ng_tag.strip()
        if not clean_ng_tag:
            continue
        for tag in tags:
            if clean_ng_tag in tag:
                return True
    return False


@retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".checkNgTag"))
def checkNgTag(videoId: str, ngTags: set, ngTagsExact: set = None) -> bool:
    url = "https://ext.nicovideo.jp/api/getthumbinfo/{0}"
    nicovideo_delay()
    resp = get(url.format(videoId), timeout=DEFAULT_TIMEOUT)
    resp.raise_for_status()
    videoThumbInfo = ET.fromstring(resp.text)
    tagsElement = videoThumbInfo.findall(".//tag")
    tags = [x.text for x in tagsElement if x.text]
    return not hasNgTag(tags, ngTags, ngTagsExact)


@retry(NetworkErrors, tries=3, delay=1, backoff=2, logger=getLogger(__name__ + ".getThumbInfo"))
def getThumbInfo(videoId: str) -> Dict[str, Any]:
    url = "https://ext.nicovideo.jp/api/getthumbinfo/{0}"
    nicovideo_delay()
    resp = get(url.format(videoId), timeout=10)
    resp.raise_for_status()
    videoThumbInfo = ET.fromstring(resp.text)
    error = videoThumbInfo.findtext("error")
    if error:
        raise ValueError("getthumbinfo error: {0}".format(error))

    thumb = videoThumbInfo.find("thumb")
    if thumb is None:
        raise ValueError("getthumbinfo response missing thumb element")

    def get_text(name: str, default: str = "") -> str:
        element = thumb.find(name)
        return element.text if element is not None and element.text is not None else default

    def get_int(name: str) -> int:
        try:
            return int(get_text(name, "0"))
        except ValueError:
            return 0

    tags = [tag.text for tag in thumb.findall("tags/tag") if tag.text]
    length_text = get_text("length")
    length_seconds = 0
    if length_text:
        parts = length_text.split(":")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            length_seconds = int(parts[0]) * 60 + int(parts[1])

    return {
        "id": get_text("video_id"),
        "title": get_text("title"),
        "description": get_text("description"),
        "thumbnail_url": get_text("thumbnail_url"),
        "first_retrieve": get_text("first_retrieve"),
        "length": length_text,
        "length_seconds": length_seconds,
        "view_counter": get_int("view_counter"),
        "comment_num": get_int("comment_num"),
        "mylist_counter": get_int("mylist_counter"),
        "user_id": get_text("user_id"),
        "user_nickname": get_text("user_nickname"),
        "tags": tags,
    }


@retry(NetworkErrors, tries=3, delay=1, backoff=2, logger=getLogger(__name__ + ".getVideoInfo"))
def getVideoInfo(videoId: str, session: Session, ngTags: set, ngTagsExact: set = None) -> Tuple[bool, timedelta, str]:
    # NOTE - 戻り値: (引用可能性, 動画長, 紹介メッセージ)
    url = "https://services-eapi.spi.nicovideo.jp/v1/tools/live/quote/services/video/contents/{0}"
    nicovideo_delay()
    resp = get(url.format(videoId), cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
    if resp.status_code == 401:
        session.login()
        raise ReLoggedIn("L12 ログインセッション更新")
    if resp.status_code == 500:
        return (False, timedelta(seconds=0), "ERROR")
    resp.raise_for_status()
    videoData: Dict[str, Any] = dict(resp.json()).get("data", {})
    raw_old_api = str(config("USE_OLD_VIDEO_API", default="")).strip()
    if raw_old_api != "":
        use_old_video_api = raw_old_api.lower() in ("1", "true", "t", "y", "yes", "on")
    else:
        use_old_video_api = boolConfig("USE_OLD_VINFO_API", False)
    if use_old_video_api:
        # NOTE - This is old api
        global N_Q_GVI_WARNED_OLD_API
        if not N_Q_GVI_WARNED_OLD_API:
            getLogger(__name__).warning("旧APIの呼び出し")
            N_Q_GVI_WARNED_OLD_API = True
        quotable = boolConfig("IGNORE_QUOTABLE_CHECK", False)\
            or videoData.get("quotable", False)
    else:
        url = "https://services-eapi.spi.nicovideo.jp/v1/services/select_content/video/{0}"
        nicovideo_delay()
        resp = get(url.format(videoId), cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
        if resp.status_code == 401:
            session.login()
            raise ReLoggedIn("L15 ログインセッション更新")
        if resp.status_code == 500:
            return (False, timedelta(seconds=0), "ERROR")
        resp.raise_for_status()
        newApiVideoData: Dict[str, Any] = dict(resp.json())\
            .get("data", {}).get("content", {})
        quotable = boolConfig("IGNORE_QUOTABLE_CHECK", False)\
            or newApiVideoData.get("isQuotableByOtherContents", False)
    # NOTE : 重いので引用可能動画のみNGタグの処理を行う
    if quotable:
        quotable = checkNgTag(videoId, ngTags, ngTagsExact)
    length = timedelta(seconds=videoData.get("length", 0))
    introducing = "{0} / {1}".format(
        videoData.get("title", "（無題）"),
        videoData.get("id", "sm0")
    )
    return (quotable, length, introducing)


@retry(NetworkErrors, tries=10, delay=5, backoff=2, logger=getLogger(__name__ + ".once"))
def once(liveId: str, videoId: str, session: Session, *, skip_stop: bool = False, known_length: Optional[timedelta] = None) -> timedelta:
    if not skip_stop:
        stop(liveId, session)

    url = _quote_bot_uri()
    payload = {
        "layout": get_layout_settings(),
        "contents": [
            {
                "id": videoId,
                "type": "video"
            }
        ]
    }
    sleep(1.5)
    nicovideo_delay()
    resp = post(url.format(liveId), json=payload, cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
    if resp.status_code == 409:
        resp = patch(
            (url + "/contents").format(liveId),
            json={"contents": [{"id": videoId, "type": "video"}]},
            cookies=session.cookie,
            timeout=DEFAULT_TIMEOUT
        )
    if resp.status_code == 401:
        session.login()
        raise ReLoggedIn("L13 ログインセッション更新")

    if resp.status_code == 400:
        getLogger(__name__).info((
            "400 Error Log ==========\n" +
            "Target : {0}\n" +
            "Cookie : {1}\n" +
            "Response body ; \n{2}").format(
                url.format(liveId),
                "Bad" if session.getSessionString() is None else "Good",
                resp.text
        ))
        raise RetryRequired("W01 引用拒否発生")

    resp.raise_for_status()
    if known_length is not None:
        return known_length
    postedVideoLength = getVideoInfo(videoId, session, set())[1]
    return postedVideoLength


def loop(liveId: str, videoId: str, session: Session):
    once(liveId, videoId, session)
    setLoop(liveId, session)


@retry(NetworkErrors, tries=10, delay=1, backoff=2, logger=getLogger(__name__ + ".setLoop"))
def setLoop(liveId: str, session: Session):
    sleep(1)
    nicovideo_delay()
    url = _quote_bot_uri() + "/layout"
    payload = {
        "layout": get_layout_settings(),
        "repeat": True
    }
    resp = patch(url.format(liveId), json=payload, cookies=session.cookie, timeout=DEFAULT_TIMEOUT)
    if resp.status_code == 401:
        session.login()
        raise ReLoggedIn("L14 ログインセッション更新")
    resp.raise_for_status()
