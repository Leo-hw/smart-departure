from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from shared.config.runtime_config import get_enabled_channels, load_settings, validate_environment


class RuntimeConfigTests(unittest.TestCase):
    def test_commute_defaults_are_disabled_with_string_times(self):
        commute = load_settings()["commute"]
        self.assertIn(commute["enabled"], (False, "false"))
        self.assertEqual(commute["leave"], "08:20")
        self.assertEqual(commute["return"], "19:00")

        with patch.dict("sys.modules", {"yaml": None}):
            fallback = load_settings()["commute"]
        self.assertEqual(fallback["enabled"], "false")
        self.assertEqual(fallback["leave"], "08:20")
        self.assertEqual(fallback["return"], "19:00")

    def test_prep_profiles_load_with_stage_lists(self):
        profiles = load_settings()["prep_profiles"]
        self.assertEqual(set(profiles), {"formal", "semi_formal", "casual", "travel", "sports"})
        self.assertEqual(profiles["formal"]["stages"][0]["minutes_before_departure"], 120)

    def test_get_enabled_channels_normalizes_unique_values(self):
        settings = {
            "notification": {
                "enabled_channels": [" Discord ", " ", "telegram", "discord", 7],
            }
        }
        self.assertEqual(get_enabled_channels(settings), ["discord", "telegram", "7"])

    def test_get_enabled_channels_accepts_string(self):
        settings = {"notification": {"enabled_channels": " Telegram "}}
        self.assertEqual(get_enabled_channels(settings), ["telegram"])

    def test_get_enabled_channels_accepts_empty_list_and_missing_key(self):
        for notification in ({"enabled_channels": []}, {}):
            with self.subTest(notification=notification):
                self.assertEqual(get_enabled_channels({"notification": notification}), [])

    def test_load_settings_defaults_to_discord_when_channels_are_missing(self):
        with patch("shared.config.runtime_config._read_yaml_settings", return_value={"notification": {}}):
            settings = load_settings()
        self.assertEqual(settings["notification"]["enabled_channels"], ["discord"])

    def test_invalid_enabled_channels_raise_configuration_error(self):
        message = "notification.enabled_channels must be a string or a list"
        for validate in (get_enabled_channels, validate_environment):
            for value in (None, 7, {"discord": True}):
                with self.subTest(function=validate.__name__, value=value):
                    with self.assertRaises(RuntimeError) as error:
                        validate({"notification": {"enabled_channels": value}})
                    self.assertEqual(str(error.exception), message)

    def test_validate_environment_requires_only_enabled_channel_vars(self):
        settings = {
            "notification": {
                "enabled_channels": ["discord"],
            }
        }
        env = {
            "GOOGLE_SERVICE_ACCOUNT_JSON": '{"type":"service_account"}',
            "GOOGLE_CALENDAR_IDS": "primary",
            "GOOGLE_MAPS_API_KEY": "maps-key",
            "HOME_ADDRESS": "Seoul",
            "DISCORD_WEBHOOK_URL": "https://discord.test/webhook",
        }

        with patch.dict(os.environ, env, clear=True):
            validated = validate_environment(settings)

        self.assertIn("DISCORD_WEBHOOK_URL", validated)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", validated)

    def test_validate_environment_rejects_unsupported_channel(self):
        settings = {
            "notification": {
                "enabled_channels": ["kakao"],
            }
        }
        with self.assertRaisesRegex(RuntimeError, "Unsupported notification channels"):
            validate_environment(settings)


if __name__ == "__main__":
    unittest.main()
