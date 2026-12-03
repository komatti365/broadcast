import unittest
from threading import Lock
from unittest.mock import Mock, patch

from nucosen.db import RestDbIo


class CommentRequestDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.database = RestDbIo.__new__(RestDbIo)
        self.database._RestDbIo__queueUrl = "https://example.test/queue"
        self.database._RestDbIo__requestUrl = "https://example.test/requests"
        self.database._RestDbIo__header = {}
        self.database._RestDbIo__commentRequestNumbers = {}
        self.database._RestDbIo__commentRequestNumbersLock = Lock()
        self.database._RestDbIo__lastDequeuedWasRequest = False
        self.database._RestDbIo__lastDequeuedRequestTagsValidated = False

    def test_dequeue_exposes_whether_item_is_a_request(self):
        response_for_request = Mock()
        response_for_request.json.return_value = [
            {
                "_id": "request-1",
                "videoId": "sm123",
                "isRequest": True,
                "tagsValidated": True,
            }
        ]
        response_for_queue = Mock()
        response_for_queue.json.return_value = [
            {"_id": "queue-1", "videoId": "nm456"}
        ]

        with patch(
            "nucosen.db.get",
            side_effect=[response_for_request, response_for_queue],
        ):
            with patch.object(self.database, "_RestDbIo__deleteQueueItem"):
                self.assertEqual(self.database.dequeue(), "sm123")
                self.assertTrue(self.database.wasLastDequeuedRequest())
                self.assertTrue(
                    self.database.wasLastDequeuedRequestTagsValidated()
                )
                self.assertEqual(self.database.dequeue(), "nm456")
                self.assertFalse(self.database.wasLastDequeuedRequest())
                self.assertFalse(
                    self.database.wasLastDequeuedRequestTagsValidated()
                )

    def test_get_and_reset_preserves_comment_numbers_for_unquotable_replies(self):
        response = Mock()
        response.json.return_value = [
            {
                "_id": "request-1",
                "videoId": "sm123",
                "liveId": "lv123",
                "commentNo": 42,
            },
            {
                "_id": "request-2",
                "videoId": "sm123",
                "liveId": "lv123",
                "commentNo": "43",
            },
            {"_id": "request-3", "videoId": "nm456"},
        ]

        with patch("nucosen.db.get", return_value=response) as get:
            with patch.object(self.database, "_RestDbIo__deleteRequestItems"):
                self.assertEqual(
                    self.database.getAndResetRequests(),
                    ["sm123", "sm123", "nm456"],
                )

        get.assert_called_once_with(
            'https://example.test/requests?h={"$orderby":{"_id":1}}',
            headers={},
            timeout=20,
        )
        self.assertEqual(
            self.database.popCommentRequestNumbers("sm123"),
            [("lv123", 42), ("lv123", 43)],
        )
        self.assertEqual(self.database.popCommentRequestNumbers("nm456"), [])

    def test_submit_comment_request_stores_comment_number(self):
        response = Mock()
        with patch("nucosen.db.post", return_value=response) as post:
            self.database.submitCommentRequest("sm123", 42, "lv123")

        post.assert_called_once_with(
            "https://example.test/requests",
            json={"videoId": "sm123", "commentNo": 42, "liveId": "lv123"},
            headers={},
            timeout=10,
        )

    def test_priority_enqueue_preserves_request_order_and_deduplicates(self):
        response = Mock()

        with patch("nucosen.db.post", return_value=response) as post:
            enqueued = self.database.priorityEnqueueByList(
                ["sm123", "nm456", "sm123"]
            )

        self.assertEqual(enqueued, ["sm123", "nm456"])
        post.assert_called_once_with(
            "https://example.test/queue",
            json=[
                {
                    "videoId": "sm123",
                    "priority": True,
                    "isRequest": True,
                    "tagsValidated": True,
                },
                {
                    "videoId": "nm456",
                    "priority": True,
                    "isRequest": True,
                    "tagsValidated": True,
                },
            ],
            headers={},
            timeout=20,
        )


if __name__ == "__main__":
    unittest.main()
