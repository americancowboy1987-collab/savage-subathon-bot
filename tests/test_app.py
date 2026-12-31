import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class SubathonStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.temp_dir.name) / "state.json"
        self.state = app.SubathonState(self.state_path)
        self.previous_state = app.STATE
        app.STATE = self.state

    def tearDown(self) -> None:
        app.STATE = self.previous_state
        self.temp_dir.cleanup()

    def test_timer_counts_down_pauses_and_persists(self) -> None:
        with patch.object(app.time, "time", return_value=1000):
            self.state.start()
        with patch.object(app.time, "time", return_value=1300):
            self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3300)
            self.state.pause()

        restored = app.SubathonState(self.state_path)
        self.assertFalse(restored.snapshot()["timer"]["running"])
        self.assertEqual(restored.snapshot()["timer"]["remaining_seconds"], 3300)

    def test_twitch_event_time_is_added_while_paused(self) -> None:
        self.state.add_time(120, "New subscription", "TestMember")
        snapshot = self.state.snapshot()
        self.assertFalse(snapshot["timer"]["running"])
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3720)
        self.assertEqual(snapshot["latest_events"][0]["label"], "New subscription")

    def test_broadcaster_chat_commands_are_owner_only(self) -> None:
        self.state.start()

        self.assertFalse(app.apply_broadcaster_chat_command(self.state, "!pause", False))
        self.assertTrue(self.state.snapshot()["timer"]["running"])
        self.assertTrue(app.apply_broadcaster_chat_command(self.state, " !PAUSE ", True))
        self.assertFalse(self.state.snapshot()["timer"]["running"])
        self.assertTrue(app.apply_broadcaster_chat_command(self.state, "!resume", True))
        self.assertTrue(self.state.snapshot()["timer"]["running"])
        self.assertFalse(app.apply_broadcaster_chat_command(self.state, "!reset", True))

    def test_time_increment_settings_remain_seconds_in_state(self) -> None:
        self.state.update_settings({
            "increments": {"subscription_seconds": 900},
        })

        restored = app.SubathonState(self.state_path)
        settings = restored.snapshot()["settings"]
        self.assertEqual(settings["increments"]["subscription_seconds"], 900)

    def test_settings_validation_does_not_partially_apply_invalid_update(self) -> None:
        original = self.state.snapshot()["settings"]
        with self.assertRaises(ValueError):
            self.state.update_settings({
                "start_seconds": 7200,
                "events": {"follows": "yes"},
            })
        self.assertEqual(self.state.snapshot()["settings"], original)


if __name__ == "__main__":
    unittest.main()
