import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app


class SubathonStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.temp_dir.name) / "state.json"
        self.clock_patch = patch.object(app.time, "time", return_value=1000)
        self.clock_patch.start()
        self.state = app.SubathonState(self.state_path)
        self.previous_state = app.STATE
        app.STATE = self.state

    def tearDown(self) -> None:
        app.STATE = self.previous_state
        self.clock_patch.stop()
        self.temp_dir.cleanup()

    def _start_timer(self) -> None:
        self.state.start()

    def test_timer_counts_down_pauses_and_persists(self) -> None:
        with patch.object(app.time, "time", return_value=1000):
            self.state.start()
        with patch.object(app.time, "time", return_value=1300):
            self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3300)
            self.state.pause()

        restored = app.SubathonState(self.state_path)
        self.assertFalse(restored.snapshot()["timer"]["running"])
        self.assertEqual(restored.snapshot()["timer"]["remaining_seconds"], 3300)

    def test_manual_time_is_added_while_paused(self) -> None:
        self.state.add_time(120, "New subscription", "TestMember")
        snapshot = self.state.snapshot()
        self.assertFalse(snapshot["timer"]["running"])
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3720)
        self.assertEqual(snapshot["latest_events"][0]["label"], "New subscription")

    def test_twitch_event_queues_while_paused_and_approval_does_not_resume_timer(self) -> None:
        self.state.add_event_time(120, "New subscription", "TestMember", "subscriptions")

        pending = self.state.snapshot()
        self.assertFalse(pending["timer"]["running"])
        self.assertEqual(pending["timer"]["remaining_seconds"], 3600)
        self.assertEqual(len(pending["pending_events"]), 1)

        self.assertTrue(self.state.approve_pending_event(pending["pending_events"][0]["id"]))
        approved = self.state.snapshot()
        self.assertFalse(approved["timer"]["running"])
        self.assertEqual(approved["timer"]["remaining_seconds"], 3720)
        self.assertEqual(approved["pending_events"], [])
        self.assertEqual(approved["latest_events"][0]["label"], "New subscription")

    def test_clearing_live_feed_preserves_pending_approval_events(self) -> None:
        self.state.add_time(60, "Manual time added")
        self.state.add_event_time(30, "Bits", "Cheerer", "bits")

        self.assertTrue(self.state.clear_live_feed())
        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["latest_events"], [])
        self.assertEqual(len(snapshot["pending_events"]), 1)
        self.assertFalse(self.state.clear_live_feed())

        restored = app.SubathonState(self.state_path)
        self.assertEqual(restored.snapshot()["latest_events"], [])
        self.assertEqual(len(restored.snapshot()["pending_events"]), 1)

    def test_twitch_event_is_added_immediately_while_timer_is_running(self) -> None:
        with patch.object(app.time, "time", return_value=1000):
            self.state.start()
            self.state.add_event_time(120, "New subscription", "TestMember", "subscriptions")

            snapshot = self.state.snapshot()

        self.assertTrue(snapshot["timer"]["running"])
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3720)
        self.assertEqual(snapshot["pending_events"], [])

    def test_all_twitch_event_types_queue_while_paused_and_can_be_approved(self) -> None:
        self.state.update_settings({
            "increments": {
                "raid_seconds_per_viewer": 5,
                "raid_max_seconds": 3600,
            },
        })
        with patch.object(app.time, "time", return_value=1000):
            follow = SimpleNamespace(user_id="12345", user_name="Follower")
            app._record_follow_event(self.state, follow)
            app._record_subscription_event(
                self.state,
                SimpleNamespace(is_gift=False, tier="1000", user_name="Subscriber"),
            )
            app._record_gift_subscription_event(
                self.state,
                SimpleNamespace(is_gift=True, total=2, tier="1000", user_name="Gifter"),
            )
            app._record_cheer_event(
                self.state,
                SimpleNamespace(bits=50, user_name="Cheerer"),
            )
            self.state.add_event_time(30, "Raid with 6 viewers", "Raider", "raids")

            queued = self.state.snapshot()["pending_events"]
            self.assertEqual(len(queued), 5)
            self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3600)
            self.assertEqual(
                [event["seconds_added"] for event in queued],
                [30, 30, 1200, 600, 60],
            )

            restored = app.SubathonState(self.state_path)
            self.assertEqual(restored.snapshot()["pending_events"], queued)
            self.assertFalse(app._record_follow_event(restored, follow))
            self.assertEqual(restored.approve_all_pending_events(), 5)
            snapshot = restored.snapshot()

        self.assertFalse(snapshot["timer"]["running"])
        self.assertEqual(snapshot["pending_events"], [])
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 5520)
        self.assertEqual(len(snapshot["latest_events"]), 5)

    def test_paused_queue_supports_individual_approval_and_discard(self) -> None:
        self.state.add_event_time(60, "New subscription", "Subscriber", "subscriptions")
        self.state.add_event_time(30, "Bits", "Cheerer", "bits")
        first, second = self.state.snapshot()["pending_events"]

        self.assertTrue(self.state.discard_pending_event(first["id"]))
        self.assertTrue(self.state.approve_pending_event(second["id"]))
        self.assertFalse(self.state.approve_pending_event(second["id"]))
        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["pending_events"], [])
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3660)
        self.assertEqual(snapshot["latest_events"][0]["label"], "New subscription")

    def test_events_process_normally_while_timer_is_running(self) -> None:
        with patch.object(app.time, "time", return_value=1000):
            self.state.start()
            self.state.add_event_time(60, "New subscription", "Subscriber", "subscriptions")
            self.state.add_event_time(30, "Bits", "Cheerer", "bits")

            snapshot = self.state.snapshot()
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3690)
        self.assertEqual(snapshot["pending_events"], [])

    def test_pending_event_stays_queued_when_timer_is_full(self) -> None:
        self.state.update_settings({"start_seconds": app.MAX_EVENT_SECONDS})
        self.state.reset()
        self.state.add_event_time(60, "New subscription", "Subscriber", "subscriptions")
        event_id = self.state.snapshot()["pending_events"][0]["id"]

        self.assertFalse(self.state.approve_pending_event(event_id))
        snapshot = self.state.snapshot()
        self.assertEqual(len(snapshot["pending_events"]), 1)
        self.assertEqual(snapshot["timer"]["remaining_seconds"], app.MAX_EVENT_SECONDS)

    def test_follow_is_rewarded_only_once_and_persists_across_restart(self) -> None:
        self._start_timer()
        event = SimpleNamespace(user_id="12345", user_name="FirstFollower")
        self.assertTrue(app._record_follow_event(self.state, event))
        self.assertFalse(app._record_follow_event(self.state, event))
        self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3660)

        restored = app.SubathonState(self.state_path)
        self.assertFalse(app._record_follow_event(restored, event))
        snapshot = restored.snapshot()
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3660)
        self.assertEqual(len(snapshot["latest_events"]), 1)

    def test_follow_seen_while_disabled_is_not_rewarded_on_refollow(self) -> None:
        self.state.update_settings({"events": {"follows": False}})
        event = SimpleNamespace(user_id="98765", user_name="Follower")
        self.assertTrue(app._record_follow_event(self.state, event))
        self.state.update_settings({"events": {"follows": True}})

        self.assertFalse(app._record_follow_event(self.state, event))
        self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3600)

    def test_tier_two_and_three_subscriptions_are_labeled_correctly(self) -> None:
        self._start_timer()
        self.state.update_settings({
            "increments": {
                "tier2_subscription_seconds": 120,
                "tier3_subscription_seconds": 180,
            },
        })
        for tier, expected_label in (
            ("2000", "Tier 2 subscription"),
            ("3000", "Tier 3 subscription"),
        ):
            app._record_subscription_event(
                self.state,
                SimpleNamespace(is_gift=False, tier=tier, user_name="Subscriber"),
            )
            self.assertEqual(
                self.state.snapshot()["latest_events"][0]["label"],
                expected_label,
            )

        events = self.state.snapshot()["latest_events"]
        self.assertEqual(len(events), 2)
        self.assertEqual(
            self.state.snapshot()["timer"]["remaining_seconds"],
            3900,
        )
        self.assertTrue(all(event["user"] == "Subscriber" for event in events))

    def test_gifted_subscriptions_are_counted_once_with_gifter_and_tier(self) -> None:
        self._start_timer()
        event = SimpleNamespace(
            is_gift=True,
            total=3,
            tier="2000",
            user_name="GiftGiver",
        )
        app._record_subscription_event(self.state, event)
        self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3600)

        app._record_gift_subscription_event(self.state, event)
        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 5400)
        self.assertEqual(snapshot["latest_events"][0]["label"], "3 Tier 2 gifted subscriptions")
        self.assertEqual(snapshot["latest_events"][0]["user"], "GiftGiver")

    def test_tier_two_and_three_gifted_subs_have_separate_settings(self) -> None:
        self._start_timer()
        self.state.update_settings({
            "increments": {
                "tier2_gift_subscription_seconds": 120,
                "tier3_gift_subscription_seconds": 180,
            },
        })
        app._record_gift_subscription_event(
            self.state,
            SimpleNamespace(is_gift=True, total=2, tier="2000", user_name="Gifter"),
        )
        app._record_gift_subscription_event(
            self.state,
            SimpleNamespace(is_gift=True, total=1, tier="3000", user_name="Gifter"),
        )
        self.state.update_settings({
            "events": {"tier3_gift_subscriptions": False},
        })
        app._record_gift_subscription_event(
            self.state,
            SimpleNamespace(is_gift=True, total=1, tier="3000", user_name="Gifter"),
        )

        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 4020)
        self.assertEqual(snapshot["latest_events"][0]["label"], "Tier 3 gifted subscription")
        self.assertEqual(snapshot["latest_events"][0]["seconds_added"], 180)
        self.assertEqual(snapshot["latest_events"][1]["label"], "2 Tier 2 gifted subscriptions")
        self.assertEqual(snapshot["latest_events"][1]["seconds_added"], 240)
        self.assertTrue(all(event["user"] == "Gifter" for event in snapshot["latest_events"]))

    def test_bits_time_scales_proportionally_for_any_positive_cheer_amount(self) -> None:
        self._start_timer()
        self.state.update_settings({
            "increments": {
                "bits_per_unit": 100,
                "bits_seconds_per_unit": 60,
            },
        })

        for bits in (50, 150, 1):
            app._record_cheer_event(
                self.state,
                SimpleNamespace(bits=bits, user_name="Cheerer"),
            )

        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3721)
        self.assertEqual(
            [event["seconds_added"] for event in snapshot["latest_events"]],
            [1, 90, 30],
        )
        self.assertEqual(
            [event["label"] for event in snapshot["latest_events"]],
            ["1 Bits", "150 Bits", "50 Bits"],
        )

    def test_bits_event_can_be_disabled_or_configured_for_zero_time(self) -> None:
        cheer = SimpleNamespace(bits=100, user_name="Cheerer")
        self.state.update_settings({"events": {"bits": False}})
        app._record_cheer_event(self.state, cheer)
        self.state.update_settings({
            "events": {"bits": True},
            "increments": {"bits_seconds_per_unit": 0},
        })
        app._record_cheer_event(self.state, cheer)

        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["timer"]["remaining_seconds"], 3600)
        self.assertEqual(snapshot["latest_events"], [])

    def test_hype_train_can_select_tier_two_gifted_subs_separately(self) -> None:
        self._start_timer()
        self.state.update_settings({
            "hype_train_2x_enabled": True,
            "hype_train_2x_events": {
                "tier2_gift_subscriptions": True,
                "tier3_gift_subscriptions": False,
            },
        })
        self.state.set_hype_train_active("train-1")

        app._record_gift_subscription_event(
            self.state,
            SimpleNamespace(is_gift=True, total=1, tier="2000", user_name="Gifter"),
        )
        app._record_gift_subscription_event(
            self.state,
            SimpleNamespace(is_gift=True, total=1, tier="3000", user_name="Gifter"),
        )

        events = self.state.snapshot()["latest_events"]
        self.assertEqual(events[0]["seconds_added"], 600)
        self.assertEqual(events[0]["label"], "Tier 3 gifted subscription")
        self.assertEqual(events[1]["seconds_added"], 1200)
        self.assertEqual(
            events[1]["label"],
            "Tier 2 gifted subscription (Hype Train 2×)",
        )

    def test_legacy_gift_settings_are_migrated_to_tiered_gift_settings(self) -> None:
        self.state.update_settings({
            "events": {"gift_subscriptions": False},
            "hype_train_2x_enabled": True,
            "hype_train_2x_events": {"gift_subscriptions": False},
            "increments": {"gift_subscription_seconds": 900},
        })
        saved_state = json.loads(self.state_path.read_text(encoding="utf-8"))
        for name in ("tier2_gift_subscriptions", "tier3_gift_subscriptions"):
            saved_state["settings"]["events"].pop(name)
            saved_state["settings"]["hype_train_2x_events"].pop(name)
        for name in ("tier2_gift_subscription_seconds", "tier3_gift_subscription_seconds"):
            saved_state["settings"]["increments"].pop(name)
        self.state_path.write_text(json.dumps(saved_state), encoding="utf-8")

        restored = app.SubathonState(self.state_path)
        settings = restored.snapshot()["settings"]
        self.assertFalse(settings["events"]["tier2_gift_subscriptions"])
        self.assertFalse(settings["events"]["tier3_gift_subscriptions"])
        self.assertFalse(settings["hype_train_2x_events"]["tier2_gift_subscriptions"])
        self.assertFalse(settings["hype_train_2x_events"]["tier3_gift_subscriptions"])
        self.assertEqual(settings["increments"]["tier2_gift_subscription_seconds"], 900)
        self.assertEqual(settings["increments"]["tier3_gift_subscription_seconds"], 900)

    def test_tier_subscription_events_can_be_disabled_independently(self) -> None:
        self._start_timer()
        self.state.update_settings({
            "events": {"tier2_subscriptions": False},
        })
        app._record_subscription_event(
            self.state,
            SimpleNamespace(is_gift=False, tier="2000", user_name="Subscriber"),
        )
        self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3600)

        app._record_subscription_event(
            self.state,
            SimpleNamespace(is_gift=False, tier="3000", user_name="Subscriber"),
        )
        self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 4200)

    def test_hype_train_doubles_twitch_events_only_while_active_and_enabled(self) -> None:
        self._start_timer()
        self.state.update_settings({"hype_train_2x_enabled": True})
        self.state.set_hype_train_active("train-1")

        app._record_subscription_event(
            self.state,
            SimpleNamespace(is_gift=False, tier="1000", user_name="Subscriber"),
        )
        active_event = self.state.snapshot()["latest_events"][0]
        self.assertEqual(active_event["seconds_added"], 1200)
        self.assertEqual(
            active_event["label"],
            "Tier 1 subscription (Hype Train 2×)",
        )

        self.assertTrue(self.state.end_hype_train("train-1"))
        app._record_subscription_event(
            self.state,
            SimpleNamespace(is_gift=False, tier="1000", user_name="Subscriber"),
        )
        self.state.add_time(120, "Manual time added")
        snapshot = self.state.snapshot()

        self.assertEqual(snapshot["timer"]["remaining_seconds"], 5520)
        self.assertEqual(snapshot["latest_events"][0]["seconds_added"], 120)
        self.assertFalse(snapshot["hype_train_active"])

    def test_hype_train_multiplier_can_be_selected_per_event_type(self) -> None:
        self._start_timer()
        self.state.update_settings({
            "hype_train_2x_enabled": True,
            "hype_train_2x_events": {
                "subscriptions": False,
                "tier2_gift_subscriptions": True,
                "tier3_gift_subscriptions": False,
            },
        })
        self.state.set_hype_train_active("train-1")

        app._record_subscription_event(
            self.state,
            SimpleNamespace(is_gift=False, tier="1000", user_name="Subscriber"),
        )
        app._record_follow_event(
            self.state,
            SimpleNamespace(user_id="54321", user_name="Follower"),
        )

        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["latest_events"][0]["seconds_added"], 120)
        self.assertEqual(
            snapshot["latest_events"][0]["label"],
            "New follower (Hype Train 2×)",
        )
        self.assertEqual(snapshot["latest_events"][1]["seconds_added"], 600)
        self.assertEqual(snapshot["latest_events"][1]["label"], "Tier 1 subscription")

    def test_hype_train_state_sync_does_not_override_newer_eventsub_event(self) -> None:
        revision = self.state.hype_train_revision()
        self.state.set_hype_train_active("new-train")

        self.assertFalse(self.state.sync_hype_train_active(None, revision))
        self.assertFalse(self.state.end_hype_train("old-train"))
        self.assertTrue(self.state.snapshot()["hype_train_active"])
        self.assertTrue(self.state.end_hype_train("new-train"))
        self.assertFalse(self.state.snapshot()["hype_train_active"])

    def test_hype_train_multiplier_setting_persists_but_active_train_does_not(self) -> None:
        self.state.update_settings({
            "hype_train_2x_enabled": True,
            "hype_train_2x_events": {"subscriptions": False, "bits": False},
        })
        self.state.set_hype_train_active("train-1")

        restored = app.SubathonState(self.state_path)

        self.assertTrue(restored.snapshot()["settings"]["hype_train_2x_enabled"])
        self.assertFalse(
            restored.snapshot()["settings"]["hype_train_2x_events"]["subscriptions"]
        )
        self.assertFalse(restored.snapshot()["settings"]["hype_train_2x_events"]["bits"])
        self.assertTrue(restored.snapshot()["settings"]["hype_train_2x_events"]["follows"])
        self.assertFalse(restored.snapshot()["hype_train_active"])

    def test_follow_time_is_doubled_during_enabled_hype_train(self) -> None:
        self._start_timer()
        self.state.update_settings({"hype_train_2x_enabled": True})
        self.state.set_hype_train_active("train-1")

        app._record_follow_event(
            self.state,
            SimpleNamespace(user_id="54321", user_name="Follower"),
        )
        event = self.state.snapshot()["latest_events"][0]

        self.assertEqual(event["seconds_added"], 120)
        self.assertEqual(event["label"], "New follower (Hype Train 2×)")

    def test_broadcaster_chat_commands_are_owner_only(self) -> None:
        self.state.start()

        self.assertFalse(app.apply_broadcaster_chat_command(self.state, "!subpause", False))
        self.assertFalse(app.apply_broadcaster_chat_command(self.state, "!addtime 15", False))
        self.assertTrue(self.state.snapshot()["timer"]["running"])
        self.assertTrue(app.apply_broadcaster_chat_command(self.state, " !SUBPAUSE ", True))
        self.assertFalse(self.state.snapshot()["timer"]["running"])
        self.assertTrue(app.apply_broadcaster_chat_command(self.state, "!subresume", True))
        self.assertTrue(self.state.snapshot()["timer"]["running"])
        self.assertFalse(app.apply_broadcaster_chat_command(self.state, "!pause", True))
        self.assertFalse(app.apply_broadcaster_chat_command(self.state, "!resume", True))
        self.assertFalse(app.apply_broadcaster_chat_command(self.state, "!reset", True))

    def test_moderators_can_pause_and_resume_but_cannot_add_time(self) -> None:
        self.state.start()
        self.assertTrue(
            app.apply_broadcaster_chat_command(
                self.state, "!subpause", False, True
            )
        )
        self.assertFalse(self.state.snapshot()["timer"]["running"])
        self.assertTrue(
            app.apply_broadcaster_chat_command(
                self.state, "!subresume", False, True
            )
        )
        self.assertTrue(self.state.snapshot()["timer"]["running"])
        remaining = self.state.snapshot()["timer"]["remaining_seconds"]

        self.assertFalse(
            app.apply_broadcaster_chat_command(
                self.state, "!addtime 15", False, True
            )
        )
        self.assertEqual(
            self.state.snapshot()["timer"]["remaining_seconds"],
            remaining,
        )
        self.assertFalse(
            app.apply_broadcaster_chat_command(
                self.state, "!subpause", False, False
            )
        )

    def test_twitch_moderator_chat_badge_is_recognized(self) -> None:
        moderator_message = SimpleNamespace(
            badges=[SimpleNamespace(set_id="moderator")]
        )
        other_message = SimpleNamespace(
            badges=[SimpleNamespace(set_id="subscriber")]
        )

        self.assertTrue(app._has_moderator_badge(moderator_message))
        self.assertFalse(app._has_moderator_badge(other_message))

    def test_broadcaster_addtime_command_adds_minutes(self) -> None:
        with patch.object(app.time, "time", return_value=1000):
            self.state.start()
            self.assertTrue(
                app.apply_broadcaster_chat_command(
                    self.state, " !ADDTIME   15 ", True
                )
            )
            snapshot = self.state.snapshot()

        self.assertEqual(snapshot["timer"]["remaining_seconds"], 4500)
        self.assertTrue(snapshot["timer"]["running"])
        self.assertEqual(snapshot["latest_events"][0]["label"], "Manual time added")
        self.assertEqual(snapshot["latest_events"][0]["seconds_added"], 900)

    def test_addtime_command_rejects_invalid_minute_values(self) -> None:
        for command in (
            "!addtime",
            "!addtime 0",
            "!addtime 1441",
            "!addtime 2.5",
            "!addtime 10 minutes",
            f"!addtime {'9' * 5000}",
        ):
            with self.subTest(command=command):
                self.assertFalse(
                    app.apply_broadcaster_chat_command(self.state, command, True)
                )
        self.assertEqual(self.state.snapshot()["timer"]["remaining_seconds"], 3600)

    def test_time_increment_settings_remain_seconds_in_state(self) -> None:
        self.state.update_settings({
            "increments": {"subscription_seconds": 900},
        })

        restored = app.SubathonState(self.state_path)
        settings = restored.snapshot()["settings"]
        self.assertEqual(settings["increments"]["subscription_seconds"], 900)

    def test_overlay_appearance_settings_are_saved_and_validated(self) -> None:
        self.state.update_settings({
            "overlay": {
                "color": "#12abEF",
                "font": "Georgia",
                "font_size_percent": 135,
                "gradient_enabled": True,
                "gradient_top_color": "#FFFFFF",
                "gradient_bottom_color": "#123456",
                "outline_enabled": True,
                "outline_color": "#000000",
                "outline_width": 3,
            },
        })
        restored = app.SubathonState(self.state_path)
        appearance = restored.snapshot()["settings"]["overlay"]
        self.assertEqual(
            appearance,
            {
                "color": "#12ABEF",
                "font": "Georgia",
                "font_size_percent": 135,
                "gradient_enabled": True,
                "gradient_top_color": "#FFFFFF",
                "gradient_bottom_color": "#123456",
                "outline_enabled": True,
                "outline_color": "#000000",
                "outline_width": 3,
            },
        )

        with self.assertRaises(ValueError):
            self.state.update_settings({
                "overlay": {"color": "red", "font": "Arial"},
            })
        self.assertEqual(
            self.state.snapshot()["settings"]["overlay"],
            appearance,
        )

        with self.assertRaises(ValueError):
            self.state.update_settings({
                "overlay": {"font": "Comic Sans"},
            })
        self.assertEqual(
            self.state.snapshot()["settings"]["overlay"],
            appearance,
        )

        with self.assertRaises(ValueError):
            self.state.update_settings({
                "overlay": {"gradient_enabled": "yes"},
            })
        self.assertEqual(
            self.state.snapshot()["settings"]["overlay"],
            appearance,
        )

        with self.assertRaises(ValueError):
            self.state.update_settings({
                "overlay": {"gradient_bottom_color": "blue"},
            })
        self.assertEqual(
            self.state.snapshot()["settings"]["overlay"],
            appearance,
        )
        with self.assertRaises(ValueError):
            self.state.update_settings({
                "overlay": {"outline_width": 6},
            })
        self.assertEqual(
            self.state.snapshot()["settings"]["overlay"],
            appearance,
        )
        with self.assertRaises(ValueError):
            self.state.update_settings({
                "overlay": {"font_size_percent": 201},
            })
        self.assertEqual(
            self.state.snapshot()["settings"]["overlay"],
            appearance,
        )

    def test_settings_validation_does_not_partially_apply_invalid_update(self) -> None:
        original = self.state.snapshot()["settings"]
        with self.assertRaises(ValueError):
            self.state.update_settings({
                "start_seconds": 7200,
                "events": {"follows": "yes"},
            })
        self.assertEqual(self.state.snapshot()["settings"], original)
        with self.assertRaises(ValueError):
            self.state.update_settings({"hype_train_2x_enabled": "yes"})
        self.assertEqual(self.state.snapshot()["settings"], original)
        with self.assertRaises(ValueError):
            self.state.update_settings({
                "hype_train_2x_events": {"bits": "yes"},
            })
        self.assertEqual(self.state.snapshot()["settings"], original)


if __name__ == "__main__":
    unittest.main()
