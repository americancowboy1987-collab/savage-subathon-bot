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
        self.assertNotIn("features", first_state)
        self.assertNotEqual(first_state["overlay_url"], second_state["overlay_url"])

    def test_dashboard_uses_minutes_and_has_no_youtube_controls(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")

        response = self.client.get("/", base_url=self.base_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"YouTube", response.data)
        self.assertIn(b'name="start_minutes"', response.data)
        self.assertIn(b"minutes</small>", response.data)
        self.assertIn(b"minutes each", response.data)
        self.assertIn(b"minutes / viewer", response.data)
        self.assertIn(b"raid cap (minutes)", response.data)
        self.assertIn(b'name="overlay_color" type="color"', response.data)
        self.assertIn(b'name="overlay_font"', response.data)
        response.close()

        script = self.client.get("/static/dashboard.js", base_url=self.base_url)
        self.assertIn(b"return Math.round(minutes * 60)", script.data)
        self.assertIn(b"value / 60", script.data)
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

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            self.client.get("/api/state", base_url=self.base_url).get_json()["timer"]["remaining_seconds"],
            3600,
        )

    def test_overlay_url_exposes_only_overlay_state(self) -> None:
        self._sign_in(self.client, "1001", "csrf-one")
        signature = public_app._overlay_signature("1001")
        settings_response = self.client.post(
            "/api/settings",
            base_url=self.base_url,
            json={"overlay": {"color": "#F04A88", "font": "Georgia"}},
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
            {"timer", "settings", "latest_events", "streamer_name"},
        )
        self.assertEqual(set(payload["settings"]), {"start_seconds", "overlay"})
        self.assertEqual(
            payload["settings"]["overlay"],
            {"color": "#F04A88", "font": "Georgia"},
        )
        self.assertEqual(payload["streamer_name"], "Streamer 1001")
        self.assertEqual(
            self.client.get(
                f"/api/overlay/2002/{signature}", base_url=self.base_url
            ).status_code,
            404,
        )

    def test_twitch_sign_in_uses_one_time_oauth_state(self) -> None:
        with patch.object(public_app, "TWITCH_CLIENT_ID", "test-client-id"):
            response = self.client.get("/auth/twitch", base_url=self.base_url)

        self.assertEqual(response.status_code, 302)
        authorization = urlparse(response.headers["Location"])
        query = parse_qs(authorization.query)
        self.assertEqual(query["redirect_uri"], [public_app.TWITCH_REDIRECT_URI])
        self.assertEqual(query["scope"], [" ".join(public_app.SCOPE_VALUES)])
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
