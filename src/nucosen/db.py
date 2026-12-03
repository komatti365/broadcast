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

import json
import random
from logging import getLogger
from os import getcwd
from re import match, sub
from typing import Any, Dict, Iterable, List, Optional, Tuple
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from decouple import AutoConfig
from requests import delete, get, patch, post
from requests.exceptions import ConnectionError as ConnError
from requests.exceptions import HTTPError
from requests.exceptions import Timeout as RequestTimeout
from retry import retry

NetworkErrors = (HTTPError, ConnError, RequestTimeout)
DEFAULT_TIMEOUT = 20


class RestDbIo(object):
    # TODO - 非同期実行ができるリクエストにスレッドを使って高速化
    def __init__(self):
        config = AutoConfig(getcwd())

        def get_secret(key: str, default=None):
            from pathlib import Path
            file_path = str(config(f"{key}_FILE", default=""))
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

        queueUrl = config("QUEUE_URL", default=None)
        requestUrl = config("REQUEST_URL", default=None)
        quotedUrl = config("QUOTED_URL", default=None)
        key = get_secret("DB_KEY", default=None)
        if None in (queueUrl, requestUrl, key):
            raise Exception(
                "V0E 環境変数エラー QUEUE_URL={0} REQUEST_URL={1} DB_KEY_SET={2}".format(
                    bool(queueUrl), bool(requestUrl), bool(key)
                )
            )
        header = {'x-apikey': str(key), 'cache-control': "no-cache"}

        pickupQueueUrl = config("PICKUP_QUEUE_URL", default=None)
        if not pickupQueueUrl:
            pickupQueueUrl = sub(r"/queue/?$", "/pickup_queue", str(queueUrl))

        backupQueueUrl = config("BACKUP_QUEUE_URL", default=None)
        if not backupQueueUrl:
            backupQueueUrl = sub(r"/queue/?$", "/backup_queue", str(queueUrl))

        rawBotNotificationsUrl = config("BOT_NOTIFICATIONS_URL", default=None)
        if rawBotNotificationsUrl is None:
            derived = sub(r"/queue/?$", "/bot_notifications", str(queueUrl))
            botNotificationsUrl = derived if derived != str(queueUrl) else None
        else:
            stripped = str(rawBotNotificationsUrl).strip()
            if stripped.lower() in ("", "none", "disabled", "false"):
                botNotificationsUrl = None
            else:
                botNotificationsUrl = stripped

        # 防御的バリデーション: 自動生成されたURLが本番キューURLと同一になっていないかチェック
        if str(pickupQueueUrl) == str(queueUrl):
            raise Exception("V0E 環境変数エラー: PICKUP_QUEUE_URL が本番キューURLと同一です。カスタムコレクション名を使用している場合は、個別に環境変数 PICKUP_QUEUE_URL を指定してください。")
        if str(backupQueueUrl) == str(queueUrl):
            raise Exception("V0E 環境変数エラー: BACKUP_QUEUE_URL が本番キューURLと同一です。カスタムコレクション名を使用している場合は、個別に環境変数 BACKUP_QUEUE_URL を指定してください。")

        self.__queueUrl = str(queueUrl)
        self.__requestUrl = str(requestUrl)
        self.__quotedUrl = quotedUrl
        self.__settingsUrl = config("SETTINGS_URL", default=None)
        self.__nowplayingUrl = config("NOWPLAYING_URL", default=None)
        self.__pickupQueueUrl = str(pickupQueueUrl)
        self.__backupQueueUrl = str(backupQueueUrl)
        self.__botNotificationsUrl = botNotificationsUrl
        self.__botNotificationsUnsupported = False
        self.__botNotificationPublishCount = 0
        self.__botNotificationLock = Lock()
        self.__header = header
        self.__commentRequestNumbers: Dict[str, List[Tuple[str, int]]] = {}
        self.__commentRequestNumbersLock = Lock()
        self.__lastDequeuedWasRequest = False
        self.__lastDequeuedRequestTagsValidated = False
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="db_async")

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".dequeue"))
    def dequeue(self) -> str | None:
        self.__lastDequeuedWasRequest = False
        self.__lastDequeuedRequestTagsValidated = False
        # キャッシュ競合を防ぐため、常にDBから最優先レコードを1件だけ取得してデキュー
        # priority: -1 (True優先の降順), _id: 1 (古い順の昇順)
        query = '?q={}&h={"$orderby": {"priority": -1, "_id": 1}}&max=1'
        resp = get(self.__queueUrl + query, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        queues: List[Dict[str, str]] = resp.json()
        
        if not queues:
            return None
        result = queues[0]
        self.__lastDequeuedWasRequest = bool(result.get("isRequest", False))
        self.__lastDequeuedRequestTagsValidated = bool(
            result.get("tagsValidated", False)
        )
        self.__deleteQueueItem(result["_id"])
        return result["videoId"]

    def wasLastDequeuedRequest(self) -> bool:
        return self.__lastDequeuedWasRequest

    def wasLastDequeuedRequestTagsValidated(self) -> bool:
        return self.__lastDequeuedRequestTagsValidated

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".getQueueVideoIds"))
    def getQueueVideoIds(self) -> set[str]:
        query = '?h={"$fields":{"videoId":1}}'
        resp = get(self.__queueUrl + query, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        queues: List[Dict[str, str]] = resp.json()
        return {item["videoId"] for item in queues if item.get("videoId")}

    def getQueueCount(self) -> int:
        return len(self.getQueueVideoIds())

    @retry(NetworkErrors, tries=10, delay=1, backoff=2, logger=getLogger(__name__ + ".__deleteQueueItem"))
    def __deleteQueueItem(self, itemId: str):
        resp = delete(self.__queueUrl+"/"+itemId, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".clearNonPriorityQueue"))
    def clearNonPriorityQueue(self) -> int:
        """自動補充された通常キュー（priority が True でない要素）のみを削除します。"""
        query = '?h={"$fields":{"_id":1,"priority":1}}'
        resp = get(self.__queueUrl + query, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        items: List[Dict[str, Any]] = resp.json()
        target_ids = [
            item["_id"]
            for item in items
            if item.get("_id") is not None and not item.get("priority", False)
        ]
        if not target_ids:
            return 0
        import json
        delete_query = '?q={"_id":{"$in":' + json.dumps(target_ids) + '}}'
        delete_resp = delete(self.__queueUrl + "/*" + delete_query, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        delete_resp.raise_for_status()
        return len(target_ids)

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".get_settings"))
    def get_settings(self) -> Dict[str, str]:
        if self.__settingsUrl is None:
            return {}

        resp = get(self.__settingsUrl + "?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        documents: List[Dict[str, Any]] = resp.json()
        
        settings = {}
        for doc in documents:
            if "key" in doc and "value" in doc and doc["value"] is not None:
                settings[doc["key"]] = str(doc["value"])
        return settings

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".publish_settings"))
    def publish_settings(self, settings: Dict[str, str]):
        if self.__settingsUrl is None or len(settings) < 1:
            return

        resp = get(self.__settingsUrl + "?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        documents: List[Dict[str, Any]] = resp.json()
        
        # 値が変更されたかどうかを検知するため、IDと既存の値をマッピング
        existing_map = {doc["key"]: (doc["_id"], doc.get("value")) for doc in documents if "key" in doc}
        
        for k, v in settings.items():
            payload = {"key": k, "value": str(v)}
            if k in existing_map:
                doc_id, current_val = existing_map[k]
                # 値がすでに同一なら余計なPATCHリクエストを送信せずスキップ
                if str(current_val) == str(v):
                    continue
                patch_resp = patch(self.__settingsUrl + "/" + str(doc_id), json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
                patch_resp.raise_for_status()
            else:
                post_resp = post(self.__settingsUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
                post_resp.raise_for_status()

    @retry(NetworkErrors, tries=10, delay=1, backoff=2, logger=getLogger(__name__ + ".enqueueByList"))
    def enqueueByList(self, items: Iterable[str]):
        existingVideoIds = self.getQueueVideoIds()
        payload = list()
        from nucosen.quote import getThumbInfo
        for item in items:
            if not match("^[a-z][a-z][0-9]+$", item):
                getLogger(__name__).error("E09 通常エンキューのアボート {0}".format(item))
                continue
            if item in existingVideoIds:
                getLogger(__name__).debug("重複動画をスキップしました: {0}".format(item))
                continue
            
            title = None
            thumbnailUrl = None
            try:
                videoDetail = getThumbInfo(item)
                title = videoDetail.get("title")
                thumbnailUrl = videoDetail.get("thumbnail_url")
            except Exception as e:
                getLogger(__name__).warning("通常追加用の動画情報取得に失敗しました ({0}): {1}".format(item, e))
                
            data = {"videoId": item}
            if title:
                data["title"] = title
            if thumbnailUrl:
                data["thumbnailUrl"] = thumbnailUrl
            payload.append(data)
            existingVideoIds.add(item)
        if len(payload) < 1:
            return
        resp = post(self.__queueUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()

    @retry(
        NetworkErrors,
        tries=5,
        delay=1,
        backoff=2,
        logger=getLogger(__name__ + ".priorityEnqueueByList"),
    )
    def priorityEnqueueByList(self, items: Iterable[str]) -> List[str]:
        payload = []
        enqueued_items = []
        seen_items = set()

        for item in items:
            if item in seen_items:
                continue
            seen_items.add(item)
            if not match("^[a-z][a-z][0-9]+$", item):
                getLogger(__name__).error("E01 優先エンキューのアボート {0}".format(item))
                continue

            payload.append(
                {
                    "videoId": item,
                    "priority": True,
                    "isRequest": True,
                    "tagsValidated": True,
                }
            )
            enqueued_items.append(item)

        if not payload:
            return []

        resp = post(self.__queueUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        return enqueued_items

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".priorityEnqueue"))
    def priorityEnqueue(self, item: str, *, is_request: bool = False, tags_validated: bool = False):
        if not match("^[a-z][a-z][0-9]+$", item):
            getLogger(__name__).error("E01 優先エンキューのアボート {0}".format(item))
            return
        
        title = None
        thumbnailUrl = None
        try:
            from nucosen.quote import getThumbInfo
            videoDetail = getThumbInfo(item)
            title = videoDetail.get("title")
            thumbnailUrl = videoDetail.get("thumbnail_url")
        except Exception as e:
            getLogger(__name__).warning("優先追加用の動画情報取得に失敗しました: {0}".format(e))
            
        payload: Dict[str, Any] = {"videoId": item, "priority": True}
        if is_request:
            payload["isRequest"] = True
        if tags_validated:
            payload["tagsValidated"] = True
        if title:
            payload["title"] = title
        if thumbnailUrl:
            payload["thumbnailUrl"] = thumbnailUrl
            
        resp = post(self.__queueUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()

    @retry(NetworkErrors, tries=10, delay=1, backoff=2, logger=getLogger(__name__ + ".getAndResetRequests"))
    def getAndResetRequests(self) -> Optional[List[str]]:
        query = '?h={"$orderby":{"_id":1}}'
        resp = get(self.__requestUrl + query, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        results: List[Dict[str, Any]] = resp.json()
        if len(results) < 1:
            return None
        deletionIds = []
        requestVideoIds = []
        commentNumbersByVideo: Dict[str, List[Tuple[str, int]]] = {}
        for result in results:
            deletionIds.append(result["_id"])
            video_id = result["videoId"]
            requestVideoIds.append(video_id)
            try:
                comment_no = int(result.get("commentNo", 0))
            except (TypeError, ValueError):
                comment_no = 0
            live_id = result.get("liveId")
            if comment_no > 0 and isinstance(live_id, str) and live_id:
                commentNumbersByVideo.setdefault(video_id, []).append(
                    (live_id, comment_no)
                )
        self.__deleteRequestItems(deletionIds)
        with self.__commentRequestNumbersLock:
            for video_id, comment_numbers in commentNumbersByVideo.items():
                self.__commentRequestNumbers.setdefault(video_id, []).extend(
                    comment_numbers
                )
        return requestVideoIds

    def popCommentRequestNumbers(self, item: str) -> List[Tuple[str, int]]:
        with self.__commentRequestNumbersLock:
            return self.__commentRequestNumbers.pop(item, [])

    @retry(
        NetworkErrors + (RequestTimeout,),
        tries=5,
        delay=1,
        backoff=2,
        logger=getLogger(__name__ + ".submitCommentRequest"),
    )
    def submitCommentRequest(self, item: str, comment_no: int, live_id: str):
        if not match("^(sm|nm)[0-9]+$", item):
            raise ValueError("無効なコメントリクエスト動画IDです: {0}".format(item))
        payload: Dict[str, Any] = {"videoId": item}
        if comment_no > 0:
            payload["commentNo"] = comment_no
            payload["liveId"] = live_id
        resp = post(
            self.__requestUrl,
            json=payload,
            headers=self.__header,
            timeout=10,
        )
        resp.raise_for_status()

    @retry(NetworkErrors, tries=10, delay=1, backoff=2, logger=getLogger(__name__ + ".__deleteRequestItems"))
    def __deleteRequestItems(self, items: List[str]):
        if not items:
            return
        # RestDBの仕様に基づき、/*?q={"_id":{"$in":[...]}} 形式でクエリパラメータによる一括削除を実行
        import json
        query = '?q={"_id":{"$in":' + json.dumps(items) + '}}'
        resp = delete(
            self.__requestUrl+"/*" + query, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()


    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".recordQuotedVideo"))
    def _recordQuotedVideo(self, videoId: str, liveId: str, title: str = None, thumbnailUrl: str = None) -> bool:
        payload = {
            "videoId": videoId,
            "liveId": liveId,
            "quotedAt": datetime.now(timezone.utc).isoformat()
        }
        if title:
            payload["title"] = title
        if thumbnailUrl:
            payload["thumbnailUrl"] = thumbnailUrl
            
        resp = post(self.__quotedUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        getLogger(__name__).debug("引用済み動画を記録しました: {0} (Live: {1})".format(videoId, liveId))
        return True

    def recordQuotedVideo(self, videoId: str, liveId: str, title: str = None, thumbnailUrl: str = None) -> bool:
        """Record a quoted/broadcasted video to the database.
        
        Args:
            videoId: The video ID (e.g., 'sm12345678')
            liveId: The live broadcast ID (e.g., 'lv123456789')
            title: Optional video title
            thumbnailUrl: Optional video thumbnail url
            
        Returns:
            bool: True if recording was successful, False if database URL is not configured
        """
        if self.__quotedUrl is None:
            getLogger(__name__).debug("QUOTED_URL が設定されていないため、引用済み動画の記録をスキップします")
            return False
        
        if not match("^[a-z][a-z][0-9]+$", videoId):
            getLogger(__name__).error("E02 引用済み動画記録のアボート 無効な動画ID {0}".format(videoId))
            return False
        
        try:
            return self._recordQuotedVideo(videoId, liveId, title=title, thumbnailUrl=thumbnailUrl)
        except Exception as e:
            getLogger(__name__).error("引用済み動画の記録に失敗しました: {0}".format(e))
            return False

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".updateNowPlaying"))
    def _updateNowPlaying(self, videoId: str, title: str, duration: int) -> Optional[str]:
        # 常に最新の1件にするため、既存の情報を全クリア
        delete_resp = delete(self.__nowplayingUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        delete_resp.raise_for_status()
        
        payload = {
            "videoId": videoId,
            "title": title,
            "duration": duration,
            "remainingTime": duration
        }
        post_resp = post(self.__nowplayingUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        post_resp.raise_for_status()
        
        data = post_resp.json()
        if isinstance(data, list) and len(data) > 0:
            return data[0].get("_id")
        elif isinstance(data, dict):
            return data.get("_id")
        return None

    def updateNowPlaying(self, videoId: str, title: str, duration: int = 0) -> Optional[str]:
        if self.__nowplayingUrl is None:
            return None
        
        try:
            return self._updateNowPlaying(videoId, title, duration)
        except Exception as e:
            getLogger(__name__).error("nowplayingの更新に失敗しました: {0}".format(e))
            return None

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".patchNowPlayingTime"))
    def _patchNowPlayingTime(self, doc_id: str, remainingTime: int) -> bool:
        patch_resp = patch(self.__nowplayingUrl + "/" + str(doc_id), json={"remainingTime": remainingTime}, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        patch_resp.raise_for_status()
        return True

    def patchNowPlayingTime(self, doc_id: str, remainingTime: int) -> bool:
        if self.__nowplayingUrl is None or not doc_id:
            return False
            
        try:
            return self._patchNowPlayingTime(doc_id, remainingTime)
        except Exception as e:
            getLogger(__name__).error("nowplayingの残り時間更新に失敗しました: {0}".format(e))
            return False

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".clearNowPlaying"))
    def _clearNowPlaying(self) -> bool:
        delete_resp = delete(self.__nowplayingUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        delete_resp.raise_for_status()
        return True

    def clearNowPlaying(self) -> bool:
        if self.__nowplayingUrl is None:
            return False
        
        try:
            return self._clearNowPlaying()
        except Exception as e:
            getLogger(__name__).error("nowplayingのクリアに失敗しました: {0}".format(e))
            return False

    def _async_callback(self, future):
        """非同期スレッドで発生した未キャッチ例外を検知してログ出力します。"""
        try:
            exception = future.exception()
            if exception:
                getLogger(__name__ + ".async").error(
                    "バックグラウンド非同期処理で例外が発生しました:",
                    exc_info=exception
                )
        except Exception as e:
            getLogger(__name__ + ".async").error(
                "非同期コールバックの実行中にエラーが発生しました:",
                exc_info=e
            )

    def enqueueByListAsync(self, items: Iterable[str]):
        """非同期でリストからエンキュー処理を行います。"""
        future = self._executor.submit(self.enqueueByList, items)
        future.add_done_callback(self._async_callback)

    def priorityEnqueueAsync(self, item: str, *, is_request: bool = False, tags_validated: bool = False):
        """非同期で優先エンキュー処理を行います。"""
        future = self._executor.submit(
            self.priorityEnqueue,
            item,
            is_request=is_request,
            tags_validated=tags_validated,
        )
        future.add_done_callback(self._async_callback)

    def publishPublicNotification(
        self,
        event_type: str,
        message: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """一般向け通知イベントを bot_notifications コレクションへ記録する。"""
        if not self.__botNotificationsUrl or self.__botNotificationsUnsupported:
            return False

        body: Dict[str, Any] = {
            "eventType": str(event_type)[:64],
            "message": str(message),
            "payload": json.dumps(payload, ensure_ascii=False) if payload is not None else None,
        }
        try:
            resp = post(
                self.__botNotificationsUrl,
                json=body,
                headers=self.__header,
                timeout=10,
            )
            if resp.status_code == 404:
                self.__botNotificationsUnsupported = True
                getLogger(__name__).info(
                    "bot_notifications エンドポイントが存在しないため、公開通知のDB記録を無効化します。"
                )
                return False
            resp.raise_for_status()

            should_prune_upto: Optional[int] = None
            with self.__botNotificationLock:
                self.__botNotificationPublishCount += 1
                if self.__botNotificationPublishCount % 20 == 0:
                    try:
                        data = resp.json()
                        raw_id = (
                            data[0].get("_id")
                            if isinstance(data, list) and data
                            else (data.get("_id") if isinstance(data, dict) else None)
                        )
                        if raw_id is not None and str(raw_id).isdigit() and int(str(raw_id)) > 200:
                            should_prune_upto = int(str(raw_id)) - 200
                    except Exception:
                        should_prune_upto = None

            if should_prune_upto is not None:
                try:
                    prune_query = json.dumps({"_id": {"$lte": should_prune_upto}})
                    delete(
                        f"{self.__botNotificationsUrl}/*?q={prune_query}",
                        headers=self.__header,
                        timeout=10,
                    )
                except Exception as prune_err:
                    getLogger(__name__).debug("bot_notifications の古い通知クリーンアップに失敗: %s", prune_err)

            return True
        except Exception as err:
            getLogger(__name__).warning("公開通知のDB記録に失敗しました (%s): %s", event_type, err)
            return False

    def publishPublicNotificationAsync(
        self,
        event_type: str,
        message: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        """非同期で一般向け通知イベントをDBへ記録する。"""
        if not self.__botNotificationsUrl or self.__botNotificationsUnsupported:
            return
        future = self._executor.submit(
            self.publishPublicNotification,
            event_type,
            message,
            payload,
        )
        future.add_done_callback(self._async_callback)

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".getPickupQueueCount"))
    def getPickupQueueCount(self) -> int:
        resp = get(self.__pickupQueueUrl + '?h={"$fields":{"videoId":1}}', headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()
        items = resp.json()
        return len(items)

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".clearPickupQueue"))
    def clearPickupQueue(self):
        resp = delete(self.__pickupQueueUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".addPickupQueueItems"))
    def addPickupQueueItems(self, items: List[str]):
        """新着ピックアップキューに動画を登録します。"""
        if not items:
            return
        payload = []
        from nucosen.quote import getThumbInfo
        for item in items:
            if not match("^[a-z][a-z][0-9]+$", item):
                getLogger(__name__).error("E09 ピックアップエンキューのアボート {0}".format(item))
                continue
            title = None
            thumbnailUrl = None
            try:
                videoDetail = getThumbInfo(item)
                title = videoDetail.get("title")
                thumbnailUrl = videoDetail.get("thumbnail_url")
            except Exception as e:
                getLogger(__name__).warning("ピックアップ動画情報取得失敗 ({0}): {1}".format(item, e))
                
            data = {"videoId": item, "priority": False}
            if title:
                data["title"] = title
            if thumbnailUrl:
                data["thumbnailUrl"] = thumbnailUrl
            payload.append(data)

        if not payload:
            return
        resp = post(self.__pickupQueueUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        resp.raise_for_status()

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".backupCurrentQueue"))
    def backupCurrentQueue(self):
        """現在の queue テーブルを全退避し、queue テーブルを空にします。"""
        # 1. バックアップ先のクリア
        delete_backup_resp = delete(self.__backupQueueUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        delete_backup_resp.raise_for_status()

        # 2. 現在のキューを全取得
        get_queue_resp = get(self.__queueUrl + '?h={"$orderby": {"priority": -1, "_id": 1}}', headers=self.__header, timeout=DEFAULT_TIMEOUT)
        get_queue_resp.raise_for_status()
        queues = get_queue_resp.json()

        if not queues:
            return

        # 3. 取得したキューを backup_queue へコピー
        payload = []
        for q in queues:
            video_id = q.get("videoId")
            if not video_id:
                continue
            data: Dict[str, Any] = {
                "videoId": video_id,
                "priority": q.get("priority", False),
            }
            if q.get("isRequest"):
                data["isRequest"] = True
            if q.get("tagsValidated"):
                data["tagsValidated"] = True
            if q.get("title"):
                data["title"] = q["title"]
            if q.get("thumbnailUrl"):
                data["thumbnailUrl"] = q["thumbnailUrl"]
            payload.append(data)

        if not payload:
            return

        post_backup_resp = post(self.__backupQueueUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        post_backup_resp.raise_for_status()

        # 4. 元のキューを空にする
        delete_queue_resp = delete(self.__queueUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        delete_queue_resp.raise_for_status()

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".restoreBackupQueue"))
    def restoreBackupQueue(self):
        """backup_queue テーブルの内容を queue テーブルに戻し、backup_queue を空にします。"""
        # 1. バックアップされているキューの取得
        get_backup_resp = get(self.__backupQueueUrl + '?h={"$orderby": {"_id": 1}}', headers=self.__header, timeout=DEFAULT_TIMEOUT)
        get_backup_resp.raise_for_status()
        backups = get_backup_resp.json()

        if not backups:
            return

        payload = []
        for b in backups:
            video_id = b.get("videoId")
            if not video_id:
                continue
            data: Dict[str, Any] = {
                "videoId": video_id,
                "priority": b.get("priority", False),
            }
            if b.get("isRequest"):
                data["isRequest"] = True
            if b.get("tagsValidated"):
                data["tagsValidated"] = True
            if b.get("title"):
                data["title"] = b["title"]
            if b.get("thumbnailUrl"):
                data["thumbnailUrl"] = b["thumbnailUrl"]
            payload.append(data)

        if not payload:
            return

        # 2. queue テーブルをクリアしてバックアップを書き戻す
        delete_queue_resp = delete(self.__queueUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        delete_queue_resp.raise_for_status()

        post_queue_resp = post(self.__queueUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
        post_queue_resp.raise_for_status()

        # 3. backup_queue をクリア（失敗しても本番 queue を再削除させない）
        try:
            delete_backup_resp = delete(self.__backupQueueUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
            delete_backup_resp.raise_for_status()
        except Exception as err:
            getLogger(__name__).warning("backup_queue のクリアに失敗しました: %s", err)

    @retry(NetworkErrors, tries=5, delay=1, backoff=2, logger=getLogger(__name__ + ".replaceQueueWithPickup"))
    def replaceQueueWithPickup(self):
        """pickup_queue テーブルの内容を queue テーブルにランダムな順序でコピーします。"""
        # 1. ピックアップキューを取得
        get_pickup_resp = get(self.__pickupQueueUrl + '?h={"$orderby": {"_id": 1}}', headers=self.__header, timeout=DEFAULT_TIMEOUT)
        get_pickup_resp.raise_for_status()
        pickups = get_pickup_resp.json()

        # 2. queue テーブルをクリア
        delete_queue_resp = delete(self.__queueUrl + "/*?q={}", headers=self.__header, timeout=DEFAULT_TIMEOUT)
        delete_queue_resp.raise_for_status()

        if pickups:
            # 毎回ランダムな順番でコピーするため、リストをシャッフルする
            random.shuffle(pickups)

            # 3. queue テーブルへコピー
            payload = []
            for p in pickups:
                video_id = p.get("videoId")
                if not video_id:
                    continue
                data = {
                    "videoId": video_id,
                    "priority": p.get("priority", False)
                }
                if p.get("title"):
                    data["title"] = p["title"]
                if p.get("thumbnailUrl"):
                    data["thumbnailUrl"] = p["thumbnailUrl"]
                payload.append(data)

            post_queue_resp = post(self.__queueUrl, json=payload, headers=self.__header, timeout=DEFAULT_TIMEOUT)
            post_queue_resp.raise_for_status()

