import unittest
from unittest.mock import Mock, call

from nucosen.comment_listener import (
    _decode_chat_message,
    _decode_entry,
    _iter_delimited_messages,
    _submit_request_and_reply,
    extract_video_id,
    reply_to_requests,
    reply_to_unquotable_requests,
)


def _varint(value: int) -> bytes:
    encoded = bytearray()
    while value > 0x7F:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _length_delimited(field_number: int, value: bytes) -> bytes:
    return _varint((field_number << 3) | 2) + _varint(len(value)) + value


class CommentListenerTests(unittest.TestCase):
    def test_extracts_supported_video_ids_from_comment_text(self):
        self.assertEqual(extract_video_id("これ見て sm123456 よろしく"), "sm123456")
        self.assertEqual(extract_video_id("nm9876"), "nm9876")
        self.assertIsNone(extract_video_id("リクエスト sm abc"))
        self.assertIsNone(extract_video_id("xsm123"))

    def test_decodes_chat_content_and_timestamp_from_chunked_message(self):
        chat = _length_delimited(1, "曲 sm1234 お願い".encode("utf-8"))
        chat += _varint((8 << 3) | 0) + _varint(42)
        nicolive_message = _length_delimited(1, chat)
        timestamp = _varint((1 << 3) | 0) + _varint(1_700_000_000)
        meta = _length_delimited(2, timestamp)
        frame = _length_delimited(1, meta) + _length_delimited(2, nicolive_message)

        self.assertEqual(
            _decode_chat_message(frame),
            ("曲 sm1234 お願い", 42, 1_700_000_000.0),
        )

    def test_decodes_segment_and_next_cursor(self):
        segment = _length_delimited(3, b"https://example.test/segment")
        next_entry = _varint((1 << 3) | 0) + _varint(1_700_000_123)
        frame = _length_delimited(1, segment) + _length_delimited(4, next_entry)

        self.assertEqual(
            _decode_entry(frame),
            ("https://example.test/segment", 1_700_000_123),
        )

    def test_reads_length_delimited_frames_across_chunks(self):
        first = b"\x01a"
        second = b"\x02bc"
        self.assertEqual(
            list(_iter_delimited_messages(iter((first[:1], first[1:] + second)))),
            [b"a", b"bc"],
        )

    def test_sends_acceptance_reply_after_request_is_submitted(self):
        events = []

        def submit_request(video_id, comment_no, live_id):
            events.append(("submit", video_id, comment_no, live_id))

        def reply_to_comment(live_id, comment_no, message):
            events.append(("reply", live_id, comment_no, message))

        def validate_request(video_id):
            events.append(("validate", video_id))
            return None

        _submit_request_and_reply(
            "sm123",
            "lv123",
            42,
            submit_request,
            reply_to_comment,
            validate_request,
        )

        self.assertEqual(
            events,
            [
                ("validate", "sm123"),
                ("submit", "sm123", 42, "lv123"),
                ("reply", "lv123", 42, "リクエストを受け付けました"),
            ],
        )

    def test_failed_submission_does_not_send_acceptance_reply(self):
        submit_request = Mock(side_effect=RuntimeError("database unavailable"))
        reply_to_comment = Mock()

        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            _submit_request_and_reply(
                "sm123", "lv123", 42, submit_request, reply_to_comment
            )

        reply_to_comment.assert_not_called()

    def test_rejects_request_before_submission_when_validation_fails(self):
        submit_request = Mock()
        reply_to_comment = Mock()
        validate_request = Mock(
            return_value="リクエスト対象のタグが含まれていません"
        )

        _submit_request_and_reply(
            "sm123",
            "lv123",
            42,
            submit_request,
            reply_to_comment,
            validate_request,
        )

        validate_request.assert_called_once_with("sm123")
        submit_request.assert_not_called()
        reply_to_comment.assert_called_once_with(
            "lv123", 42, "リクエスト対象のタグが含まれていません"
        )

    def test_reply_failure_does_not_retry_the_database_submission(self):
        submit_request = Mock()
        reply_to_comment = Mock(side_effect=RuntimeError("comment API unavailable"))

        with self.assertLogs("nucosen.comment_listener", level="ERROR"):
            _submit_request_and_reply(
                "sm123", "lv123", 42, submit_request, reply_to_comment
            )

        submit_request.assert_called_once_with("sm123", 42, "lv123")

    def test_sends_unquotable_reply_to_each_request_comment(self):
        reply_to_comment = Mock()

        reply_to_unquotable_requests(
            [("lv123", 42), ("lv123", 43)], reply_to_comment
        )

        self.assertEqual(
            reply_to_comment.call_args_list,
            [
                call("lv123", 42, "生放送で引用できない動画です"),
                call("lv123", 43, "生放送で引用できない動画です"),
            ],
        )

    def test_sends_custom_rejection_reply_to_each_request_comment(self):
        reply_to_comment = Mock()

        reply_to_requests(
            [("lv123", 42), ("lv123", 43)],
            reply_to_comment,
            "リクエスト対象のタグが含まれていません",
        )

        self.assertEqual(
            reply_to_comment.call_args_list,
            [
                call("lv123", 42, "リクエスト対象のタグが含まれていません"),
                call("lv123", 43, "リクエスト対象のタグが含まれていません"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
