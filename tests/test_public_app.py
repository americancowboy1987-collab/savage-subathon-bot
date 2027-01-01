from io import BytesIO
import os
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from cryptography.fernet import Fernet
import public_app


class PublicAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_users_root = public_app.USERS_ROOT
        self.previous_states = public_app.USER_STATES
        self.previous_controllers = public_app.USER_CONTROLLERS
        public_app.USERS_ROOT = Path(self.temp_dir.name) / "users"
        public_app.USER_STATES = {}
        public_app.USER_CONTROLLERS = {}
        self.client = public_app.app.test_client()
        self.base_url = "http://127.0.0.1:8765"

    def tearDown(self) -> None:
        public_app.USERS_ROOT = self.previous_users_root
        public_app.USER_STATES = self.previous_states
        public_app.USER_CONTROLLERS = self.previous_controllers
        self.temp_dir.cleanup()

    def _sign_in(self, client, user_id: str, csrf_token: str) -> None:
        with client.session_transaction(base_url=self.base_url) as session:
            session["user_id"] = user_id
            session["csrf_token"] = csrf_token
        public_app._save_profile(user_id, {
            "login": f"streamer{user_id}",
            "display_name": f"Streamer {user_id}",
        })

    def test_public_landing_page_and_assets_are_available(self) -> None:
        landing = self.client.get("/", base_url=self.base_url)
        login = self.client.get("/login", base_url=self.base_url)
        stylesheet = self.client.get("/static/style.css", base_url=self.base_url)

        self.assertEqual(landing.status_code, 302)
        self.assertIn("/login", landing.headers["Location"])
        self.assertEqual(login.status_code, 200)
        self.assertIn(b"Sign in with Twitch", login.data)
        self.assertEqual(stylesheet.status_code, 200)
        self.assertEqual(stylesheet.mimetype, "text/css")
        stylesheet.close()

    def test_dashboard_timer_data_is_isolated_per_twitch_account(self) -> None:
        second_client = public_app.app.test_client()
        self._sign_in(self.client, "1001", "csrf-one")
        self._sign_in(second_client, "2002", "csrf-two")

        response = self.client.post(
            "/api/timer/add",
            base_url=self.base_url,
            json={"seconds": 300},
            headers={"X-CSRF-Token": "csrf-one"},
        )

        self.assertEqual(response.status_code, 200)
        first_state = self.client.get("/api/state", base_url=self.base_url).get_json()
        second_state = second_client.get("/api/state", base_url=self.base_url).get_json()
        self.assertEqual(first_state["timer"]["remaining_seconds"], 3900)
        self.assertEqual(second_state["timer"]["remaining_seconds"], 3600)
        self.assertNotIn("youtube_connection", first_state)
        self.assertEqual(first_state["features"], {"custom_fonts": True})
        self.assertNotEqual(first_state["overlay_url"], second_state["overlay_url"])

    def test_timer_controls_change_state_without_saving_rules(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")

        for action, expected_running in (
            ("start", True),
            ("pause", False),
            ("reset", False),
        ):
            response = self.client.post(
                f"/api/timer/{action}",
                base_url=self.base_url,
                headers={"X-CSRF-Token": "csrf-one"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                self.client.get("/api/state", base_url=self.base_url)
                .get_json()["timer"]["running"],
                expected_running,
            )
            response.close()

    def test_clear_live_feed_api_is_csrf_protected_and_account_scoped(self) -> None:
        second_client = public_app.app.test_client()
        self._sign_in(self.client, "1001", "csrf-one")
        self._sign_in(second_client, "2002", "csrf-two")
        first_state = public_app._get_state("1001")
        second_state = public_app._get_state("2002")
        first_state.add_time(60, "Manual time added")
        first_state.add_event_time(30, "Bits", "Cheerer", "bits")
        second_state.add_time(120, "Manual time added")

        rejected = self.client.post(
            "/api/events/clear",
            base_url=self.base_url,
            headers={"X-CSRF-Token": "invalid"},
        )
        cleared = self.client.post(
            "/api/events/clear",
            base_url=self.base_url,
            headers={"X-CSRF-Token": "csrf-one"},
        )

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(cleared.status_code, 200)
        self.assertTrue(cleared.get_json()["cleared"])
        self.assertEqual(first_state.snapshot()["latest_events"], [])
        self.assertEqual(len(first_state.snapshot()["pending_events"]), 1)
        self.assertEqual(len(second_state.snapshot()["latest_events"]), 1)
        rejected.close()
        cleared.close()

    def test_paused_event_queue_api_is_csrf_protected_and_account_scoped(self) -> None:
        second_client = public_app.app.test_client()
        self._sign_in(self.client, "1001", "csrf-one")
        self._sign_in(second_client, "2002", "csrf-two")
        first_state = public_app._get_state("1001")
        second_state = public_app._get_state("2002")
        first_state.add_event_time(120, "New subscription", "Subscriber", "subscriptions")
        second_state.add_event_time(300, "Bits", "Cheerer", "bits")
        event_id = first_state.snapshot()["pending_events"][0]["id"]

        rejected = self.client.post(
            f"/api/pending-events/{event_id}/approve",
            base_url=self.base_url,
            headers={"X-CSRF-Token": "invalid"},
        )
        approved = self.client.post(
            f"/api/pending-events/{event_id}/approve",
            base_url=self.base_url,
            headers={"X-CSRF-Token": "csrf-one"},
        )
        first_data = self.client.get("/api/state", base_url=self.base_url).get_json()
        second_data = second_client.get("/api/state", base_url=self.base_url).get_json()

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(first_data["timer"]["remaining_seconds"], 3720)
        self.assertEqual(first_data["pending_events"], [])
        self.assertEqual(second_data["timer"]["remaining_seconds"], 3600)
        self.assertEqual(len(second_data["pending_events"]), 1)
        rejected.close()
        approved.close()

    def test_paused_event_queue_api_approves_all_and_discards_items(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")
        state = public_app._get_state("1001")
        state.add_event_time(120, "New subscription", "Subscriber", "subscriptions")
        state.add_event_time(60, "Bits", "Cheerer", "bits")

        approved = self.client.post(
            "/api/pending-events/approve-all",
            base_url=self.base_url,
            headers={"X-CSRF-Token": "csrf-one"},
        )
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.get_json()["approved"], 2)
        self.assertEqual(state.snapshot()["timer"]["remaining_seconds"], 3780)

        state.add_event_time(30, "Raid", "Raider", "raids")
        event_id = state.snapshot()["pending_events"][0]["id"]
        discarded = self.client.post(
            f"/api/pending-events/{event_id}/discard",
            base_url=self.base_url,
            headers={"X-CSRF-Token": "csrf-one"},
        )
        self.assertEqual(discarded.status_code, 200)
        self.assertEqual(state.snapshot()["pending_events"], [])
        approved.close()
        discarded.close()

    def test_approval_api_keeps_pending_event_when_timer_is_full(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")
        state = public_app._get_state("1001")
        state.update_settings({"start_seconds": 24 * 60 * 60})
        state.reset()
        state.add_event_time(60, "New subscription", "Subscriber", "subscriptions")
        event_id = state.snapshot()["pending_events"][0]["id"]

        response = self.client.post(
            f"/api/pending-events/{event_id}/approve",
            base_url=self.base_url,
            headers={"X-CSRF-Token": "csrf-one"},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(state.snapshot()["pending_events"]), 1)
        response.close()

    def test_dashboard_uses_minutes_and_has_no_youtube_controls(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")

        response = self.client.get("/", base_url=self.base_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"YouTube", response.data)
        self.assertIn(b'name="start_hours"', response.data)
        self.assertIn(b'name="start_minutes"', response.data)
        self.assertIn(b'name="start_seconds"', response.data)
        self.assertIn(b'<small>hours</small>', response.data)
        self.assertIn(b'<small>minutes</small>', response.data)
        self.assertIn(b'<small>seconds</small>', response.data)
        self.assertIn(b"minutes</small>", response.data)
        self.assertIn(b"minutes each", response.data)
        self.assertIn(b"Twitch chat commands", response.data)
        self.assertIn(b"The broadcaster and moderators can pause or resume.", response.data)
        self.assertIn(b"<code>!subpause</code>", response.data)
        self.assertIn(b"<code>!subresume</code>", response.data)
        self.assertIn(b"!addtime &lt;minutes&gt;", response.data)
        self.assertIn(b"Tier 2 subscriptions", response.data)
        self.assertIn(b"Tier 3 subscriptions", response.data)
        self.assertIn(b'id="streamer-heading-name"', response.data)
        self.assertIn(b'name="tier2_subscription_seconds"', response.data)
        self.assertIn(b'name="tier3_subscription_seconds"', response.data)
        self.assertIn(b'name="tier2_gift_subscriptions" type="checkbox"', response.data)
        self.assertIn(b'name="tier3_gift_subscriptions" type="checkbox"', response.data)
        self.assertIn(b'name="tier2_gift_subscription_seconds"', response.data)
        self.assertIn(b'name="tier3_gift_subscription_seconds"', response.data)
        self.assertIn(b"minutes / viewer", response.data)
        self.assertIn(b"raid cap (minutes)", response.data)
        self.assertIn(b"!addtime 5", response.data)
        self.assertIn(b'name="hype_train_2x_enabled" type="checkbox"', response.data)
        self.assertIn(b'id="pending-event-panel"', response.data)
        self.assertIn(b'id="clear-events-button"', response.data)
        self.assertIn(b"TIMER PAUSED", response.data)
        for event_type in (
            "follows",
            "subscriptions",
            "tier2_subscriptions",
            "tier3_subscriptions",
            "gift_subscriptions",
            "tier2_gift_subscriptions",
            "tier3_gift_subscriptions",
            "bits",
            "raids",
        ):
            self.assertIn(
                f'name="hype_train_2x_{event_type}" type="checkbox"'.encode(),
                response.data,
            )
        self.assertIn(b"Hype Trains are detected automatically", response.data)
        self.assertIn(b'name="overlay_color" type="color"', response.data)
        self.assertIn(b'name="overlay_font"', response.data)
        self.assertIn(b'name="overlay_font_size_percent" type="number"', response.data)
        self.assertIn(b'name="overlay_gradient_enabled" type="checkbox"', response.data)
        self.assertIn(b'name="overlay_gradient_top_color" type="color"', response.data)
        self.assertIn(b'name="overlay_gradient_bottom_color" type="color"', response.data)
        self.assertIn(b'name="overlay_outline_enabled" type="checkbox"', response.data)
        self.assertIn(b'name="overlay_outline_color" type="color"', response.data)
        self.assertIn(b'name="overlay_outline_width" type="number"', response.data)
        response.close()

        script = self.client.get("/static/dashboard.js", base_url=self.base_url)
        self.assertIn(b"return Math.round(minutes * 60)", script.data)
        self.assertIn(b"value / 60", script.data)
        self.assertIn(b"form.elements.start_minutes.value", script.data)
        self.assertIn(b"form.elements.start_seconds.value", script.data)
        self.assertIn(b"hours * 3600 + minutes * 60 + seconds", script.data)
        for action in ("start", "pause", "reset"):
            self.assertIn(
                f'await post("/api/timer/{action}");\n    await refresh();'.encode(),
                script.data.replace(b"\r\n", b"\n"),
            )
        time_increment_fields = script.data.split(
            b"const timeIncrementFields = new Set([", 1
        )[1].split(b"]);", 1)[0]
        self.assertIn(b'"tier2_gift_subscription_seconds"', time_increment_fields)
        self.assertIn(b'"tier3_gift_subscription_seconds"', time_increment_fields)
        self.assertIn(b'state.profile.display_name || state.profile.login', script.data)
        self.assertIn(b'byId("streamer-heading-name").textContent', script.data)
        script.close()

    def test_youtube_routes_are_removed(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")

        self.assertEqual(
            self.client.get("/auth/youtube", base_url=self.base_url).status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/auth/youtube/callback", base_url=self.base_url).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/youtube/disconnect",
                base_url=self.base_url,
                headers={"X-CSRF-Token": "csrf-one"},
            ).status_code,
            404,
        )

    def test_dashboard_mutations_require_csrf_token(self) -> None:
        self._sign_in(self.client, "1001", "expected-token")

        response = self.client.post(
            "/api/timer/add",
            base_url=self.base_url,
            json={"seconds": 300},
            headers={"X-CSRF-Token": "wrong-token"},
        )
        font_response = self.client.post(
            "/api/overlay/font",
            base_url=self.base_url,
            data={"font": (BytesIO(b"\x00\x01\x00\x00font"), "font.ttf")},
            headers={"X-CSRF-Token": "wrong-token"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(font_response.status_code, 403)
        self.assertEqual(
            self.client.get("/api/state", base_url=self.base_url).get_json()["timer"]["remaining_seconds"],
            3600,
        )
        response.close()
        font_response.close()

    def test_custom_font_upload_rejects_files_over_size_limit(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")

        with patch.object(public_app, "FONT_UPLOAD_MAX_BYTES", 4):
            response = self.client.post(
                "/api/overlay/font",
                base_url=self.base_url,
                data={"font": (BytesIO(b"\x00\x01\x00\x00x"), "large.ttf")},
                headers={"X-CSRF-Token": "csrf-one"},
            )

        self.assertEqual(response.status_code, 413)
        self.assertNotIn("overlay_font_sha256", public_app._load_profile("1001"))
        response.close()

    def test_overlay_url_exposes_only_overlay_state(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")
        signature = public_app._overlay_signature("1001")
        settings_response = self.client.post(
            "/api/settings",
            base_url=self.base_url,
            json={
                "overlay": {
                    "color": "#F04A88",
                    "font": "Georgia",
                    "font_size_percent": 125,
                    "gradient_enabled": True,
                    "gradient_top_color": "#FFFFFF",
                    "gradient_bottom_color": "#F04A88",
                    "outline_enabled": True,
                    "outline_color": "#111111",
                    "outline_width": 3,
                },
            },
            headers={"X-CSRF-Token": "csrf-one"},
        )
        self.assertEqual(settings_response.status_code, 200)

        response = self.client.get(
            f"/api/overlay/1001/{signature}", base_url=self.base_url
        )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(
            set(payload),
            {"timer", "settings", "latest_events", "streamer_name", "custom_font_url"},
        )
        self.assertEqual(set(payload["settings"]), {"start_seconds", "overlay"})
        self.assertEqual(
            payload["settings"]["overlay"],
            {
                "color": "#F04A88",
                "font": "Georgia",
                "font_size_percent": 125,
                "gradient_enabled": True,
                "gradient_top_color": "#FFFFFF",
                "gradient_bottom_color": "#F04A88",
                "outline_enabled": True,
                "outline_color": "#111111",
                "outline_width": 3,
            },
        )
        self.assertEqual(payload["streamer_name"], "Streamer 1001")
        self.assertIsNone(payload["custom_font_url"])
        self.assertEqual(
            self.client.get(
                f"/api/overlay/2002/{signature}", base_url=self.base_url
            ).status_code,
            404,
        )

    def test_custom_font_upload_is_validated_scoped_and_applied(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")
        font_data = b"\x00\x01\x00\x00" + b"test-font-data"

        response = self.client.post(
            "/api/overlay/font",
            base_url=self.base_url,
            data={"font": (BytesIO(font_data), "My Custom Font.ttf")},
            headers={"X-CSRF-Token": "csrf-one"},
        )

        self.assertEqual(response.status_code, 200)
        profile = public_app._load_profile("1001")
        self.assertEqual(profile["overlay_font_name"], "My_Custom_Font.ttf")
        self.assertEqual(
            public_app._get_state("1001").snapshot()["settings"]["overlay"]["font"],
            "custom",
        )
        signature = public_app._overlay_signature("1001")
        overlay_state = self.client.get(
            f"/api/overlay/1001/{signature}", base_url=self.base_url
        ).get_json()
        font_response = self.client.get(
            overlay_state["custom_font_url"], base_url=self.base_url
        )

        self.assertEqual(font_response.status_code, 200)
        self.assertEqual(font_response.mimetype, "font/ttf")
        self.assertEqual(font_response.data, font_data)
        font_response.close()
        response.close()

    def test_custom_font_upload_rejects_invalid_font_data(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")

        response = self.client.post(
            "/api/overlay/font",
            base_url=self.base_url,
            data={"font": (BytesIO(b"not-a-font"), "fake.ttf")},
            headers={"X-CSRF-Token": "csrf-one"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            self.client.get("/api/state", base_url=self.base_url).get_json()["profile"]["overlay_font_name"],
            "",
        )
        response.close()

    def test_twitch_sign_in_uses_one_time_oauth_state(self) -> None:
        with patch.object(public_app, "TWITCH_CLIENT_ID", "test-client-id"):
            response = self.client.get("/auth/twitch", base_url=self.base_url)

        self.assertEqual(response.status_code, 302)
        authorization = urlparse(response.headers["Location"])
        query = parse_qs(authorization.query)
        self.assertEqual(query["redirect_uri"], [public_app.TWITCH_REDIRECT_URI])
        self.assertEqual(query["scope"], [" ".join(public_app.SCOPE_VALUES)])
        self.assertIn("channel:read:hype_train", public_app.SCOPE_VALUES)
        self.assertTrue(query["state"][0])

        rejected = self.client.get(
            "/auth/twitch/callback?state=not-the-saved-state&code=test",
            base_url=self.base_url,
        )
        self.assertEqual(rejected.status_code, 400)

    def test_saved_twitch_tokens_are_encrypted(self) -> None:
        key = Fernet.generate_key().decode("ascii")
        token_data = {
            "access_token": "private-access-token",
            "refresh_token": "private-refresh-token",
            "expires_at": 9999999999,
            "scopes": public_app.SCOPE_VALUES,
        }
        with patch.dict(os.environ, {"TOKEN_ENCRYPTION_KEY": key}):
            public_app._save_auth("1001", token_data)
            encrypted = (Path(public_app.USERS_ROOT) / "1001" / "auth.bin").read_bytes()
            restored = public_app._load_auth("1001", refresh=False)

        self.assertNotIn(b"private-access-token", encrypted)
        self.assertEqual(restored, token_data)

if __name__ == "__main__":
    unittest.main()
