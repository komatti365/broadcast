import logging
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

from nucosen import nucosen, quote


def _make_response(status_code, json_data=None):
    resp = Mock()
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


class QuoteGetCurrentTests(unittest.TestCase):
    def test_get_current_retries_500_then_returns_none_without_warning(self):
        session = Mock()
        session.cookie = {"user_session": "dummy"}
        responses = [_make_response(500) for _ in range(quote.GET_CURRENT_500_RETRIES)]

        with patch("nucosen.quote.nicovideo_delay"), patch(
            "nucosen.quote.sleep"
        ) as sleep_mock, patch(
            "nucosen.quote.get", side_effect=responses
        ) as get_mock, self.assertLogs(
            "nucosen.quote.getCurrent", level=logging.INFO
        ) as logs:
            result = quote.getCurrent("lv351924581", session)

        self.assertIsNone(result)
        self.assertEqual(get_mock.call_count, quote.GET_CURRENT_500_RETRIES)
        self.assertEqual(sleep_mock.call_count, quote.GET_CURRENT_500_RETRIES - 1)
        self.assertFalse(
            any(record.levelno >= logging.WARNING for record in logs.records)
        )

    def test_get_current_succeeds_after_transient_500(self):
        session = Mock()
        session.cookie = {"user_session": "dummy"}
        responses = [
            _make_response(500),
            _make_response(200, {"currentContent": {"id": "sm12345"}}),
        ]

        with patch("nucosen.quote.nicovideo_delay"), patch(
            "nucosen.quote.sleep"
        ) as sleep_mock, patch("nucosen.quote.get", side_effect=responses):
            result = quote.getCurrent("lv351924581", session)

        self.assertEqual(result, "sm12345")
        sleep_mock.assert_called_once_with(quote.GET_CURRENT_500_DELAY)

    def test_get_current_returns_none_when_current_content_is_null(self):
        session = Mock()
        session.cookie = {"user_session": "dummy"}
        resp = _make_response(200, {"currentContent": None})

        with patch("nucosen.quote.nicovideo_delay"), patch(
            "nucosen.quote.get", return_value=resp
        ):
            result = quote.getCurrent("lv351924581", session)

        self.assertIsNone(result)

    def test_once_skips_stop_when_skip_stop_is_true(self):
        session = Mock()
        session.cookie = {"user_session": "dummy"}
        post_resp = _make_response(201, {})

        with patch("nucosen.quote.stop") as stop_mock, patch(
            "nucosen.quote.sleep"
        ), patch("nucosen.quote.nicovideo_delay"), patch(
            "nucosen.quote.post", return_value=post_resp
        ), patch(
            "nucosen.quote.getVideoInfo",
            return_value=(True, timedelta(seconds=60), "title / sm1"),
        ):
            quote.once("lv100", "sm1", session, skip_stop=True)

        stop_mock.assert_not_called()

    def test_once_calls_stop_by_default(self):
        session = Mock()
        session.cookie = {"user_session": "dummy"}
        post_resp = _make_response(201, {})

        with patch("nucosen.quote.stop") as stop_mock, patch(
            "nucosen.quote.sleep"
        ), patch("nucosen.quote.nicovideo_delay"), patch(
            "nucosen.quote.post", return_value=post_resp
        ), patch(
            "nucosen.quote.getVideoInfo",
            return_value=(True, timedelta(seconds=60), "title / sm1"),
        ):
            quote.once("lv100", "sm1", session)

        stop_mock.assert_called_once_with("lv100", session)

    def test_get_existing_quote_skips_api_call_on_fresh_frame(self):
        session = Mock()
        logger = Mock()

        with patch("nucosen.nucosen.quote.getCurrent") as get_current_mock:
            fresh_result = nucosen._get_existing_quote("lv200", session, True, logger)
            existing_result = nucosen._get_existing_quote(
                "lv200", session, False, logger
            )

        self.assertIsNone(fresh_result)
        get_current_mock.assert_called_once_with("lv200", session)
        self.assertEqual(existing_result, get_current_mock.return_value)


if __name__ == "__main__":
    unittest.main()
