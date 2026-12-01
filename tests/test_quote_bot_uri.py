import unittest
from unittest.mock import patch

from nucosen import quote


class QuoteBotUriTests(unittest.TestCase):
    def test_false_values_select_the_current_api(self):
        current_api = (
            "https://services-eapi.spi.nicovideo.jp"
            "/v1/tools/live/contents/{0}/quotation"
        )
        for value in ("False", "false", "0", "no", ""):
            with self.subTest(value=value), patch.object(
                quote, "config", return_value=value
            ):
                self.assertEqual(quote._quote_bot_uri(), current_api)

    def test_true_values_select_the_legacy_api(self):
        legacy_api = (
            "https://services-eapi.spi.nicovideo.jp"
            "/v1/services/quotation/contents/{0}/bots"
        )
        for value in ("True", "true", "1", "yes"):
            with self.subTest(value=value), patch.object(
                quote, "config", return_value=value
            ):
                self.assertEqual(quote._quote_bot_uri(), legacy_api)

    def test_uri_uses_the_current_setting_instead_of_a_cached_value(self):
        with patch.object(quote, "config", return_value="False"):
            self.assertIn("/tools/live/", quote._quote_bot_uri())
        with patch.object(quote, "config", return_value="True"):
            self.assertIn("/services/quotation/", quote._quote_bot_uri())


if __name__ == "__main__":
    unittest.main()
