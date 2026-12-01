import os
import unittest

from nucosen.nucosen import (
    _SETTINGS_KEYS,
    _apply_database_settings,
    _get_publishable_settings,
)


class DiscordVideoInfoSettingsTests(unittest.TestCase):
    def test_video_info_webhook_is_loaded_from_database_settings(self):
        key = "DISCORD_VIDEOINFO_WEBHOOK"
        previous_value = os.environ.pop(key, None)
        try:
            _apply_database_settings(
                {key: "https://discord.com/api/webhooks/example"},
                _SETTINGS_KEYS,
            )
            self.assertEqual(
                os.environ.get(key),
                "https://discord.com/api/webhooks/example",
            )
        finally:
            os.environ.pop(key, None)
            if previous_value is not None:
                os.environ[key] = previous_value

    def test_database_webhook_is_not_published_back_from_environment(self):
        values = {
            "DISCORD_VIDEOINFO_WEBHOOK": "https://discord.com/api/webhooks/example",
            "DISCORD_ON_VIDEOINFO": "True",
        }

        published = _get_publishable_settings(
            _SETTINGS_KEYS,
            lambda key, default="": values.get(key, default),
        )

        self.assertNotIn("DISCORD_VIDEOINFO_WEBHOOK", published)
        self.assertEqual(published["DISCORD_ON_VIDEOINFO"], "True")


if __name__ == "__main__":
    unittest.main()
