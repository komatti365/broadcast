"""
Copyright 2026 NUCOSen運営会議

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

from collections import OrderedDict
import html
import json
import re
import threading
import time
from logging import getLogger
from typing import TYPE_CHECKING, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

if TYPE_CHECKING:
    from nucosen.sessionCookie import Session

logger = getLogger(__name__)

_VIDEO_ID_PATTERN = re.compile(r"(?<![a-zA-Z0-9])(?:sm|nm)\d+")
_MAX_FRAME_SIZE = 4 * 1024 * 1024
_MAX_SEEN_ENTRIES = 5000
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def extract_video_id(text: str) -> Optional[str]:
    """Return the first NicoNico video ID in a listener comment."""
    match = _VIDEO_ID_PATTERN.search(text)
    return match.group(0) if match else None


def _submit_request_and_reply(
    video_id: str,
    live_id: str,
    comment_no: int,
    submit_request: Callable[[str, int, str], None],
    reply_to_comment: Callable[[str, int, str], None],
    validate_request: Optional[Callable[[str], Optional[str]]] = None,
) -> None:
    rejection_message = (
        validate_request(video_id) if validate_request is not None else None
    )
    if rejection_message:
        if comment_no > 0:
            try:
                reply_to_comment(live_id, comment_no, rejection_message)
            except Exception:
                logger.exception("ニコ生コメントの対象外返信に失敗しました")
        return

    submit_request(video_id, comment_no, live_id)
    if comment_no <= 0:
        return
    try:
        reply_to_comment(live_id, comment_no, "リクエストを受け付けました")
    except Exception:
        logger.exception("ニコ生コメントの受付返信に失敗しました")


def reply_to_requests(
    comment_requests: List[Tuple[str, int]],
    reply_to_comment: Callable[[str, int, str], None],
    message: str,
) -> None:
    for live_id, comment_no in comment_requests:
        try:
            reply_to_comment(live_id, comment_no, message)
        except Exception:
            logger.exception("リクエスト対象外のコメント返信に失敗しました")


def reply_to_unquotable_requests(
    comment_requests: List[Tuple[str, int]],
    reply_to_comment: Callable[[str, int, str], None],
) -> None:
    reply_to_requests(
        comment_requests, reply_to_comment, "生放送で引用できない動画です"
    )


def _read_varint(data: bytes, offset: int) -> Tuple[int, int]:
    value = 0
    shift = 0
    while offset < len(data) and shift < 70:
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, offset
        shift += 7
    raise ValueError("Malformed Protocol Buffers varint")


def _protobuf_fields(data: bytes) -> Dict[int, List[Tuple[int, object]]]:
    """Read protobuf wire fields without requiring generated schema modules."""
    fields: Dict[int, List[Tuple[int, object]]] = {}
    offset = 0
    while offset < len(data):
        tag, offset = _read_varint(data, offset)
        field_number, wire_type = tag >> 3, tag & 7
        if field_number == 0:
            raise ValueError("Invalid Protocol Buffers field number")
        if wire_type == 0:
            value, offset = _read_varint(data, offset)
        elif wire_type == 1:
            if offset + 8 > len(data):
                raise ValueError("Truncated Protocol Buffers fixed64 field")
            value = data[offset:offset + 8]
            offset += 8
        elif wire_type == 2:
            length, offset = _read_varint(data, offset)
            if length > _MAX_FRAME_SIZE or offset + length > len(data):
                raise ValueError("Invalid Protocol Buffers field length")
            value = data[offset:offset + length]
            offset += length
        elif wire_type == 5:
            if offset + 4 > len(data):
                raise ValueError("Truncated Protocol Buffers fixed32 field")
            value = data[offset:offset + 4]
            offset += 4
        else:
            raise ValueError("Unsupported Protocol Buffers wire type")
        fields.setdefault(field_number, []).append((wire_type, value))
    return fields


def _first_field(
    fields: Dict[int, List[Tuple[int, object]]], number: int, wire_type: int
) -> Optional[object]:
    for found_type, value in fields.get(number, []):
        if found_type == wire_type:
            return value
    return None


def _decode_chat_message(frame: bytes) -> Optional[Tuple[str, int, float]]:
    """Extract (comment text, comment number, timestamp) from a ChunkedMessage."""
    root = _protobuf_fields(frame)
    nicolive_message = _first_field(root, 2, 2)
    if not isinstance(nicolive_message, bytes):
        return None
    message_fields = _protobuf_fields(nicolive_message)
    chat = _first_field(message_fields, 1, 2)
    if not isinstance(chat, bytes):
        return None
    chat_fields = _protobuf_fields(chat)
    content = _first_field(chat_fields, 1, 2)
    if not isinstance(content, bytes):
        return None
    comment_no = _first_field(chat_fields, 8, 0)
    timestamp = 0.0
    meta = _first_field(root, 1, 2)
    if isinstance(meta, bytes):
        meta_fields = _protobuf_fields(meta)
        timestamp_message = _first_field(meta_fields, 2, 2)
        if isinstance(timestamp_message, bytes):
            timestamp_fields = _protobuf_fields(timestamp_message)
            seconds = _first_field(timestamp_fields, 1, 0)
            nanos = _first_field(timestamp_fields, 2, 0)
            timestamp = float(seconds or 0) + float(nanos or 0) / 1_000_000_000
    return (
        content.decode("utf-8", errors="replace"),
        int(comment_no or 0),
        timestamp,
    )


def _iter_delimited_messages(chunks: Iterator[bytes]) -> Iterator[bytes]:
    buffer = bytearray()
    for chunk in chunks:
        buffer.extend(chunk)
        while buffer:
            try:
                length, payload_offset = _read_varint(buffer, 0)
            except ValueError:
                if len(buffer) > 10:
                    raise
                break
            if length > _MAX_FRAME_SIZE:
                raise ValueError("Comment server frame exceeds size limit")
            frame_end = payload_offset + length
            if frame_end > len(buffer):
                break
            yield bytes(buffer[payload_offset:frame_end])
            del buffer[:frame_end]
    if buffer:
        raise ValueError("Comment server ended with a truncated frame")


def _decode_entry(frame: bytes) -> Tuple[Optional[str], Optional[int]]:
    fields = _protobuf_fields(frame)
    segment = _first_field(fields, 1, 2)
    next_entry = _first_field(fields, 4, 2)
    uri = None
    next_at = None
    if isinstance(segment, bytes):
        segment_fields = _protobuf_fields(segment)
        segment_uri = _first_field(segment_fields, 3, 2)
        if isinstance(segment_uri, bytes):
            uri = segment_uri.decode("utf-8", errors="replace")
    if isinstance(next_entry, bytes):
        next_fields = _protobuf_fields(next_entry)
        at = _first_field(next_fields, 1, 0)
        if at is not None:
            next_at = int(at)
    return uri, next_at


def _watch_websocket_url(live_info: dict) -> str:
    site = live_info.get("site") or {}
    relive = site.get("relive") or {}
    url = relive.get("webSocketUrl")
    if not url:
        raise ValueError("配信情報に視聴WebSocket URLがありません")
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    frontend_id = site.get("frontendId")
    if frontend_id and "frontend_id" not in query:
        query["frontend_id"] = str(frontend_id)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _get_live_info(live_id: str, session: Session) -> dict:
    import requests

    response = requests.get(
        "https://live.nicovideo.jp/watch/" + live_id,
        cookies=session.cookie,
        headers={"User-Agent": _BROWSER_USER_AGENT},
        timeout=20,
    )
    response.raise_for_status()
    page = response.text
    match = re.search(
        r'<script\b[^>]*\bid=["\']embedded-data["\'][^>]*\bdata-props=["\'](.*?)["\']',
        page,
        re.DOTALL,
    )
    if match is None:
        match = re.search(
            r'<script\b[^>]*\bid=["\']embedded-data["\'][^>]*>(.*?)</script>',
            page,
            re.DOTALL,
        )
    if match is None:
        raise ValueError("放送ページから embedded-data を取得できません")
    raw = html.unescape(match.group(1))
    live_info = json.loads(raw)
    _watch_websocket_url(live_info)
    return live_info


def _record_bounded_seen(seen: OrderedDict[str, None], key: str, max_size: int = _MAX_SEEN_ENTRIES) -> bool:
    """Record key if unseen; returns True if newly added, evicting oldest beyond max_size."""
    if key in seen:
        return False
    seen[key] = None
    while len(seen) > max_size:
        seen.popitem(last=False)
    return True


def _listen_comment_segments(
    view_uri: str,
    live_id: str,
    session: Session,
    stop_event: threading.Event,
    connected_at: float,
    submit_request: Callable[[str, int, str], None],
    reply_to_comment: Callable[[str, int, str], None],
    seen_comments: OrderedDict[str, None] | set[str],
    seen_lock: threading.Lock,
    validate_request: Optional[Callable[[str], Optional[str]]] = None,
) -> None:
    import requests

    def handle_segment(uri: str) -> None:
        try:
            with requests.get(
                uri,
                cookies=session.cookie,
                headers={"User-Agent": _BROWSER_USER_AGENT},
                stream=True,
                timeout=(10, 60),
            ) as response:
                response.raise_for_status()
                for frame in _iter_delimited_messages(response.iter_content(8192)):
                    parsed = _decode_chat_message(frame)
                    if parsed is None:
                        continue
                    text, comment_no, timestamp = parsed
                    if timestamp < connected_at:
                        continue
                    video_id = extract_video_id(text)
                    if not video_id:
                        continue
                    comment_key = str(comment_no) if comment_no else f"{timestamp}:{text}"
                    with seen_lock:
                        if isinstance(seen_comments, OrderedDict):
                            added = _record_bounded_seen(seen_comments, comment_key)
                        else:
                            added = comment_key not in seen_comments
                            if added:
                                seen_comments.add(comment_key)
                        if not added:
                            continue
                    try:
                        _submit_request_and_reply(
                            video_id,
                            live_id,
                            comment_no,
                            submit_request,
                            reply_to_comment,
                            validate_request,
                        )
                    except Exception:
                        with seen_lock:
                            if isinstance(seen_comments, OrderedDict):
                                seen_comments.pop(comment_key, None)
                            else:
                                seen_comments.discard(comment_key)
                        raise
                    logger.info(
                        "ニコ生コメントからリクエストを受信しました: %s (コメント番号: %s)",
                        video_id,
                        comment_no or "不明",
                    )
        except requests.RequestException as exc:
            if not stop_event.is_set():
                logger.warning("コメントセグメント取得に失敗しました: %s", exc)
        except Exception:
            if not stop_event.is_set():
                logger.exception("コメントセグメントの処理に失敗しました")

    next_at: Optional[int] = int(time.time()) - 300
    seen_segments: OrderedDict[str, None] = OrderedDict()
    while not stop_event.is_set():
        if next_at is None:
            next_at = int(time.time()) - 30
        parts = urlsplit(view_uri)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query["at"] = str(next_at)
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
        try:
            with requests.get(
                url,
                cookies=session.cookie,
                headers={"User-Agent": _BROWSER_USER_AGENT},
                stream=True,
                timeout=(10, 60),
            ) as response:
                response.raise_for_status()
                following_at = None
                for frame in _iter_delimited_messages(response.iter_content(8192)):
                    if stop_event.is_set():
                        return
                    segment_uri, entry_next_at = _decode_entry(frame)
                    if segment_uri and _record_bounded_seen(seen_segments, segment_uri):
                        threading.Thread(
                            target=handle_segment,
                            args=(segment_uri,),
                            name="NicoCommentSegment",
                            daemon=True,
                        ).start()
                    if entry_next_at is not None:
                        following_at = entry_next_at
                if following_at is None:
                    stop_event.wait(5)
                    next_at = int(time.time()) - 30
                else:
                    next_at = following_at
        except requests.RequestException as exc:
            if not stop_event.is_set():
                logger.warning("コメントサーバーの接続に失敗しました: %s", exc)
            stop_event.wait(5)
        except Exception:
            if not stop_event.is_set():
                logger.exception("コメントサーバーの応答を処理できません")
            stop_event.wait(5)


def _run_live_listener(
    live_id: str,
    session: Session,
    database,
    stop_event: threading.Event,
    reply_to_comment: Callable[[str, int, str], None],
    validate_request: Optional[Callable[[str], Optional[str]]] = None,
) -> None:
    import websocket

    connected_at = time.time()
    seen_comments: OrderedDict[str, None] = OrderedDict()
    seen_lock = threading.Lock()
    websocket_url = None
    reconnect = False

    while not stop_event.is_set():
        reconnect_wait = 5
        received_reconnect = False
        try:
            if websocket_url is None:
                live_info = _get_live_info(live_id, session)
                websocket_url = _watch_websocket_url(live_info)
            cookie_header = "; ".join(
                f"{cookie.name}={cookie.value}" for cookie in (session.cookie or [])
            )
            ws = websocket.create_connection(
                websocket_url,
                timeout=20,
                cookie=cookie_header,
                origin="https://live.nicovideo.jp",
            )
            ws.settimeout(1)
            ws.send(json.dumps({
                "type": "startWatching",
                "data": {"reconnect": True} if reconnect else {},
            }))
            reconnect = True
            keep_seat_interval = 30
            next_keep_seat = time.monotonic() + keep_seat_interval
            segment_stop = threading.Event()
            segment_thread = None

            try:
                while not stop_event.is_set():
                    if time.monotonic() >= next_keep_seat:
                        ws.send('{"type":"keepSeat"}')
                        next_keep_seat = time.monotonic() + keep_seat_interval
                    try:
                        raw_message = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw_message:
                        break
                    command = json.loads(raw_message)
                    command_type = command.get("type")
                    body = command.get("data") or {}
                    if command_type == "ping":
                        ws.send('{"type":"pong"}')
                    elif command_type == "seat":
                        keep_seat_interval = max(1, int(body.get("keepIntervalSec") or 30))
                        next_keep_seat = time.monotonic() + keep_seat_interval
                    elif command_type == "messageServer" and body.get("viewUri"):
                        if segment_thread is not None:
                            segment_stop.set()
                            segment_thread.join(timeout=2)
                        segment_stop = threading.Event()
                        segment_thread = threading.Thread(
                            target=_listen_comment_segments,
                            args=(
                                body["viewUri"],
                                live_id,
                                session,
                                segment_stop,
                                connected_at,
                                database.submitCommentRequest,
                                reply_to_comment,
                                seen_comments,
                                seen_lock,
                                validate_request,
                            ),
                            name="NicoCommentRequests",
                            daemon=True,
                        )
                        segment_thread.start()
                        logger.info("ニコ生コメント受信を開始しました: %s", live_id)
                    elif command_type == "reconnect":
                        token = body.get("audienceToken")
                        if token:
                            parts = urlsplit(websocket_url)
                            query = dict(parse_qsl(parts.query, keep_blank_values=True))
                            query["audience_token"] = token
                            websocket_url = urlunsplit((
                                parts.scheme, parts.netloc, parts.path,
                                urlencode(query), parts.fragment,
                            ))
                        reconnect_wait = max(0, float(body.get("waitTimeSec") or 0))
                        received_reconnect = True
                        break
                    elif command_type == "disconnect":
                        reason = body.get("reason", "UNKNOWN")
                        if reason == "END_PROGRAM":
                            stop_event.set()
                        logger.info("ニコ生視聴WebSocketが切断されました: %s", reason)
                        break
            finally:
                segment_stop.set()
                if segment_thread is not None:
                    segment_thread.join(timeout=2)
                ws.close()
        except Exception as exc:
            if not stop_event.is_set():
                logger.warning("ニコ生コメント受信の接続に失敗しました (%s): %s", live_id, exc)
        if not received_reconnect:
            websocket_url = None
            reconnect = False
        if not stop_event.is_set():
            stop_event.wait(reconnect_wait)


def start_comment_listener(
    live_id: str,
    session: Session,
    database,
    reply_to_comment: Callable[[str, int, str], None],
    validate_request: Optional[Callable[[str], Optional[str]]] = None,
):
    """Start a background listener for requests sent in live comments."""
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_run_live_listener,
        args=(
            live_id,
            session,
            database,
            stop_event,
            reply_to_comment,
            validate_request,
        ),
        name=f"NicoCommentListener-{live_id}",
        daemon=True,
    )
    thread.start()
    return stop_event, thread
