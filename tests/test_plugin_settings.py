import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from astrbot.api import AstrBotConfig
from astrbot_plugin_kirby_catalog.plugin_settings import get_setting, migrate_layout

SCHEMA = json.loads(
    (Path(__file__).parents[1] / "_conf_schema.json").read_text(encoding="utf-8")
)


class PluginSettingsTests(TestCase):
    def test_settings_migrate_through_astrbot_schema_and_keep_later_edits(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "kirby_config.json"
            path.write_text(
                json.dumps(
                    {
                        "draw_settings": {
                            "daily_draw_limit": 5,
                            "bot_draw_enabled": False,
                            "forward_retry_count": 0,
                        },
                        "daily_intro_settings": {"daily_ally_intro_times": ["09:00"]},
                        "delivery_settings": {"wiki_card_max_width_px": 1600},
                        "qq_official_settings": {
                            "qq_official_image_delivery": "自建图床外链",
                            "qq_official_card_display_height": 510,
                            "qq_official_auto_migrate_by_name": True,
                            "image_display": {"qq_official_card_display_height": 600},
                        },
                        "wikirby_settings": {
                            "wikirby_proxy_token": "example-test-token"
                        },
                    }
                ),
                encoding="utf-8",
            )
            config = AstrBotConfig(str(path), schema=SCHEMA)
            self.assertTrue(migrate_layout(config))
            config.save_config()
            config = AstrBotConfig(str(path), schema=SCHEMA)
            self.assertFalse(migrate_layout(config))
            self.assertEqual(get_setting(config, "daily_draw_limit", 3), 5)
            self.assertEqual(
                get_setting(config, "daily_ally_intro_times", []), ["09:00"]
            )
            self.assertFalse(get_setting(config, "bot_draw_enabled", True))
            self.assertEqual(
                config["delivery_settings"]["onebot_forward"]["forward_retry_count"], 0
            )
            self.assertEqual(
                config["wiki_output_settings"]["cards"]["wiki_card_max_width_px"], 1600
            )
            self.assertEqual(
                get_setting(config, "qq_official_image_delivery", ""), "自建图床外链"
            )
            self.assertEqual(
                get_setting(config, "qq_official_card_display_height", 420), 600
            )
            self.assertTrue(config["data_settings"]["qq_official_auto_migrate_by_name"])
            self.assertEqual(
                config["wikirby_settings"]["connection"]["wikirby_proxy_token"],
                "example-test-token",
            )

            config["draw_settings"]["bot_identity"]["bot_draw_enabled"] = True
            config.save_config()
            config = AstrBotConfig(str(path), schema=SCHEMA)
            self.assertFalse(migrate_layout(config))
            self.assertTrue(get_setting(config, "bot_draw_enabled", True))
