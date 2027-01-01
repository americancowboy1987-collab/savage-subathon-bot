from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.oauth import UserAuthenticator
from twitchAPI.twitch import Twitch
from twitchAPI.type import AuthScope, TwitchAPIException


ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / "web"
DATA_ROOT = ROOT / "data"
STATE_PATH = DATA_ROOT / "state.json"
HOST = "127.0.0.1"
PORT = 8765
MAX_EVENT_SECONDS = 24 * 60 * 60
OVERLAY_FONTS = {"Impact", "Arial", "Georgia", "Verdana", "Courier New", "custom"}

DEFAULT_SETTINGS: dict[str, Any] = {
    "start_seconds": 3600,
    "hype_train_2x_enabled": False,
    "hype_train_2x_events": {
        "follows": True,
        "subscriptions": True,
        "tier2_subscriptions": True,
        "tier3_subscriptions": True,
        "gift_subscriptions": True,
        "tier2_gift_subscriptions": True,
        "tier3_gift_subscriptions": True,
        "bits": True,
        "raids": True,
    },
    "overlay": {
        "color": "#78A9FF",
        "font": "Impact",
        "font_size_percent": 100,
        "gradient_enabled": False,
        "gradient_top_color": "#FFFFFF",
        "gradient_bottom_color": "#78A9FF",
        "outline_enabled": False,
        "outline_color": "#000000",
        "outline_width": 2,
    },
    "events": {
        "follows": True,
        "subscriptions": True,
        "tier2_subscriptions": True,
        "tier3_subscriptions": True,
        "gift_subscriptions": True,
        "tier2_gift_subscriptions": True,
        "tier3_gift_subscriptions": True,
        "bits": True,
        "raids": True,
    },
    "increments": {
        "follow_seconds": 60,
        "subscription_seconds": 600,
        "tier2_subscription_seconds": 600,
        "tier3_subscription_seconds": 600,
        "gift_subscription_seconds": 600,
        "tier2_gift_subscription_seconds": 600,
        "tier3_gift_subscription_seconds": 600,
        "bits_per_unit": 100,
        "bits_seconds_per_unit": 60,
        "raid_seconds_per_viewer": 1,
        "raid_max_seconds": 3600,
    },
}


def load_local_env() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))
    except OSError as exc:
        logging.error("Could not read local environment file: %s", exc)


class SubathonState:
    def __init__(self, path: Path = STATE_PATH, on_change: Any | None = None):
        self.path = path
        self.on_change = on_change
        self.lock = threading.RLock()
        self.settings = json.loads(json.dumps(DEFAULT_SETTINGS))
        self.running = False
        self.remaining_seconds = DEFAULT_SETTINGS["start_seconds"]
        self.ends_at: float | None = None
        self.active_hype_train_id: str | None = None
        self._hype_train_revision = 0
        self.latest_events: list[dict[str, Any]] = []
        self.pending_events: list[dict[str, Any]] = []
        self.seen_follower_ids: set[str] = set()
        self.connection: dict[str, Any] = {
            "connected": False,
            "status": "Not connected",
            "username": None,
            "subscriptions": [],
            "warnings": [],
        }
        self._load()

    def _publish(self) -> None:
        if self.on_change is not None:
            self.on_change(self)
        else:
            publish_state(self)

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            saved_settings = data.get("settings", {})
            saved_timer = data.get("timer", {})
            self.settings["start_seconds"] = self._bounded_int(
                saved_settings.get("start_seconds", self.settings["start_seconds"]),
                60,
                MAX_EVENT_SECONDS,
                "start_seconds",
            )
            hype_train_2x_enabled = saved_settings.get("hype_train_2x_enabled")
            if isinstance(hype_train_2x_enabled, bool):
                self.settings["hype_train_2x_enabled"] = hype_train_2x_enabled
            saved_hype_train_events = saved_settings.get("hype_train_2x_events", {})
            if isinstance(saved_hype_train_events, dict):
                for name in self.settings["hype_train_2x_events"]:
                    enabled = saved_hype_train_events.get(name)
                    if isinstance(enabled, bool):
                        self.settings["hype_train_2x_events"][name] = enabled
                for name in ("tier2_gift_subscriptions", "tier3_gift_subscriptions"):
                    if name not in saved_hype_train_events:
                        self.settings["hype_train_2x_events"][name] = (
                            self.settings["hype_train_2x_events"]["gift_subscriptions"]
                        )
            saved_events = saved_settings.get("events", {})
            for name in self.settings["events"]:
                value = saved_events.get(name)
                if isinstance(value, bool):
                    self.settings["events"][name] = value
            for name in ("tier2_gift_subscriptions", "tier3_gift_subscriptions"):
                if name not in saved_events:
                    self.settings["events"][name] = self.settings["events"]["gift_subscriptions"]
            saved_increments = saved_settings.get("increments", {})
            for name, default in self.settings["increments"].items():
                maximum = (
                    100000
                    if name == "bits_per_unit"
                    else MAX_EVENT_SECONDS
                )
                self.settings["increments"][name] = self._bounded_int(
                    saved_increments.get(name, default),
                    1 if name == "bits_per_unit" else 0,
                    maximum,
                    name,
                )
            for name in (
                "tier2_gift_subscription_seconds",
                "tier3_gift_subscription_seconds",
            ):
                if name not in saved_increments:
                    self.settings["increments"][name] = self.settings["increments"][
                        "gift_subscription_seconds"
                    ]
            saved_overlay = saved_settings.get("overlay", {})
            if not isinstance(saved_overlay, dict):
                raise ValueError("overlay settings must be an object.")
            overlay_color = self._overlay_color(
                saved_overlay.get("color", self.settings["overlay"]["color"])
            )
            overlay_font = self._overlay_font(
                saved_overlay.get("font", self.settings["overlay"]["font"])
            )
            font_size_percent = self._bounded_int(
                saved_overlay.get(
                    "font_size_percent",
                    self.settings["overlay"]["font_size_percent"],
                ),
                50,
                200,
                "overlay font size",
            )
            gradient_enabled = saved_overlay.get(
                "gradient_enabled", self.settings["overlay"]["gradient_enabled"]
            )
            if not isinstance(gradient_enabled, bool):
                raise ValueError("overlay gradient setting must be enabled or disabled.")
            gradient_top_color = self._overlay_color(
                saved_overlay.get(
                    "gradient_top_color",
                    self.settings["overlay"]["gradient_top_color"],
                )
            )
            gradient_bottom_color = self._overlay_color(
                saved_overlay.get(
                    "gradient_bottom_color",
                    self.settings["overlay"]["gradient_bottom_color"],
                )
            )
            outline_enabled = saved_overlay.get(
                "outline_enabled", self.settings["overlay"]["outline_enabled"]
            )
            if not isinstance(outline_enabled, bool):
                raise ValueError("overlay outline setting must be enabled or disabled.")
            outline_color = self._overlay_color(
                saved_overlay.get("outline_color", self.settings["overlay"]["outline_color"])
            )
            outline_width = self._bounded_int(
                saved_overlay.get("outline_width", self.settings["overlay"]["outline_width"]),
                1,
                5,
                "overlay outline width",
            )
            self.settings["overlay"]["color"] = overlay_color
            self.settings["overlay"]["font"] = overlay_font
            self.settings["overlay"]["font_size_percent"] = font_size_percent
            self.settings["overlay"]["gradient_enabled"] = gradient_enabled
            self.settings["overlay"]["gradient_top_color"] = gradient_top_color
            self.settings["overlay"]["gradient_bottom_color"] = gradient_bottom_color
            self.settings["overlay"]["outline_enabled"] = outline_enabled
            self.settings["overlay"]["outline_color"] = outline_color
            self.settings["overlay"]["outline_width"] = outline_width
            self.running = bool(saved_timer.get("running", False))
            self.remaining_seconds = self._bounded_int(
                saved_timer.get("remaining_seconds", self.settings["start_seconds"]),
                0,
                MAX_EVENT_SECONDS,
                "remaining_seconds",
            )
            end_time = saved_timer.get("ends_at")
            self.ends_at = float(end_time) if self.running and end_time is not None else None
            if self.running and self.ends_at is None:
                self.running = False
            self.latest_events = [
                event for event in data.get("latest_events", [])
                if isinstance(event, dict)
            ][:20]
            saved_pending_events = data.get("pending_events", [])
            if not isinstance(saved_pending_events, list):
                raise ValueError("saved pending events must be a list.")
            self.pending_events = []
            for event in saved_pending_events:
                if (
                    not isinstance(event, dict)
                    or not isinstance(event.get("id"), str)
                    or not event["id"]
                    or not isinstance(event.get("label"), str)
                    or not isinstance(event.get("user"), str)
                    or isinstance(event.get("seconds_added"), bool)
                    or not isinstance(event.get("seconds_added"), int)
                    or not 1 <= event["seconds_added"] <= MAX_EVENT_SECONDS
                    or isinstance(event.get("created_at"), bool)
                    or not isinstance(event.get("created_at"), (int, float))
                ):
                    raise ValueError("saved pending event has an invalid format.")
                self.pending_events.append(event)
            seen_followers = data.get("seen_follower_ids", [])
            if not isinstance(seen_followers, list) or any(
                not isinstance(user_id, str) or not user_id
                for user_id in seen_followers
            ):
                raise ValueError("saved follower IDs must be a list of non-empty strings.")
            self.seen_follower_ids = set(seen_followers)
            self._remaining_locked()
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logging.error("Could not load saved subathon state; using defaults: %s", exc)

    @staticmethod
    def _bounded_int(value: Any, minimum: int, maximum: int, name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be a whole number.")
        if not minimum <= value <= maximum:
            raise ValueError(f"{name} must be between {minimum} and {maximum}.")
        return value

    @staticmethod
    def _overlay_color(value: Any) -> str:
        if (
            not isinstance(value, str)
            or len(value) != 7
            or value[0] != "#"
            or any(character not in "0123456789abcdefABCDEF" for character in value[1:])
        ):
            raise ValueError("overlay color must be a six-digit hex color.")
        return value.upper()

    @staticmethod
    def _overlay_font(value: Any) -> str:
        if not isinstance(value, str) or value not in OVERLAY_FONTS:
            raise ValueError("overlay font is not supported.")
        return value

    def _remaining_locked(self) -> int:
        if self.running and self.ends_at is not None:
            remaining = max(0, int(self.ends_at - time.time()))
            if remaining == 0:
                self.running = False
                self.ends_at = None
                self.remaining_seconds = 0
                self._save_locked()
            return remaining
        return self.remaining_seconds

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "settings": self.settings,
            "timer": {
                "running": self.running,
                "remaining_seconds": self._remaining_locked_without_save(),
                "ends_at": self.ends_at,
            },
            "latest_events": self.latest_events[:20],
            "pending_events": self.pending_events,
            "seen_follower_ids": sorted(self.seen_follower_ids),
        }
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            logging.error("Could not save subathon state: %s", exc)
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logging.error("Could not remove temporary state file: %s", cleanup_exc)

    def _remaining_locked_without_save(self) -> int:
        if self.running and self.ends_at is not None:
            return max(0, int(self.ends_at - time.time()))
        return self.remaining_seconds

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            remaining = self._remaining_locked()
            return {
                "timer": {
                    "running": self.running,
                    "remaining_seconds": remaining,
                    "ends_at": self.ends_at,
                },
                "settings": json.loads(json.dumps(self.settings)),
                "hype_train_active": self.active_hype_train_id is not None,
                "latest_events": list(self.latest_events),
                "pending_events": json.loads(json.dumps(self.pending_events)),
                "connection": json.loads(json.dumps(self.connection)),
            }

    def set_connection(
        self,
        status: str,
        connected: bool = False,
        username: str | None = None,
        subscriptions: list[str] | None = None,
        warnings: list[str] | None = None,
    ) -> None:
        with self.lock:
            self.connection = {
                "connected": connected,
                "status": status,
                "username": username,
                "subscriptions": subscriptions or [],
                "warnings": warnings or [],
            }
        self._publish()

    def update_settings(self, data: dict[str, Any]) -> None:
        with self.lock:
            updated = json.loads(json.dumps(self.settings))
            if "start_seconds" in data:
                updated["start_seconds"] = self._bounded_int(
                    data["start_seconds"], 60, MAX_EVENT_SECONDS, "start_seconds"
                )
            if "hype_train_2x_enabled" in data:
                if not isinstance(data["hype_train_2x_enabled"], bool):
                    raise ValueError("hype_train_2x_enabled must be enabled or disabled.")
                updated["hype_train_2x_enabled"] = data["hype_train_2x_enabled"]
            hype_train_2x_events = data.get("hype_train_2x_events", {})
            if not isinstance(hype_train_2x_events, dict):
                raise ValueError("hype_train_2x_events must be an object.")
            for name in updated["hype_train_2x_events"]:
                if name in hype_train_2x_events:
                    if not isinstance(hype_train_2x_events[name], bool):
                        raise ValueError(f"{name} must be enabled or disabled.")
                    updated["hype_train_2x_events"][name] = hype_train_2x_events[name]
            events = data.get("events", {})
            if not isinstance(events, dict):
                raise ValueError("events must be an object.")
            for name in updated["events"]:
                if name in events:
                    if not isinstance(events[name], bool):
                        raise ValueError(f"{name} must be enabled or disabled.")
                    updated["events"][name] = events[name]
            increments = data.get("increments", {})
            if not isinstance(increments, dict):
                raise ValueError("increments must be an object.")
            for name in updated["increments"]:
                if name in increments:
                    minimum = 1 if name == "bits_per_unit" else 0
                    maximum = 100000 if name == "bits_per_unit" else MAX_EVENT_SECONDS
                    updated["increments"][name] = self._bounded_int(
                        increments[name], minimum, maximum, name
                    )
            overlay = data.get("overlay", {})
            if not isinstance(overlay, dict):
                raise ValueError("overlay settings must be an object.")
            if "color" in overlay:
                updated["overlay"]["color"] = self._overlay_color(overlay["color"])
            if "font" in overlay:
                updated["overlay"]["font"] = self._overlay_font(overlay["font"])
            if "font_size_percent" in overlay:
                updated["overlay"]["font_size_percent"] = self._bounded_int(
                    overlay["font_size_percent"], 50, 200, "overlay font size"
                )
            if "gradient_enabled" in overlay:
                if not isinstance(overlay["gradient_enabled"], bool):
                    raise ValueError("overlay gradient setting must be enabled or disabled.")
                updated["overlay"]["gradient_enabled"] = overlay["gradient_enabled"]
            if "gradient_top_color" in overlay:
                updated["overlay"]["gradient_top_color"] = self._overlay_color(
                    overlay["gradient_top_color"]
                )
            if "gradient_bottom_color" in overlay:
                updated["overlay"]["gradient_bottom_color"] = self._overlay_color(
                    overlay["gradient_bottom_color"]
                )
            if "outline_enabled" in overlay:
                if not isinstance(overlay["outline_enabled"], bool):
                    raise ValueError("overlay outline setting must be enabled or disabled.")
                updated["overlay"]["outline_enabled"] = overlay["outline_enabled"]
            if "outline_color" in overlay:
                updated["overlay"]["outline_color"] = self._overlay_color(
                    overlay["outline_color"]
                )
            if "outline_width" in overlay:
                updated["overlay"]["outline_width"] = self._bounded_int(
                    overlay["outline_width"], 1, 5, "overlay outline width"
                )
            self.settings = updated
            self._save_locked()
        self._publish()

    def start(self) -> None:
        with self.lock:
            remaining = self._remaining_locked()
            if remaining <= 0:
                remaining = self.settings["start_seconds"]
            self.remaining_seconds = remaining
            self.ends_at = time.time() + remaining
            self.running = True
            self._save_locked()
        self._publish()

    def pause(self) -> None:
        with self.lock:
            self.remaining_seconds = self._remaining_locked()
            self.running = False
            self.ends_at = None
            self._save_locked()
        self._publish()

    def reset(self) -> None:
        with self.lock:
            self.running = False
            self.ends_at = None
            self.remaining_seconds = self.settings["start_seconds"]
            self._save_locked()
        self._publish()

    def add_time(self, seconds: int, label: str, user: str = "Savage") -> None:
        if seconds <= 0:
            return
        with self.lock:
            self._add_time_locked(seconds, label, user)
            self._save_locked()
        self._publish()

    def add_event_time(
        self, seconds: int, label: str, user: str, event_type: str
    ) -> None:
        if seconds <= 0:
            return
        with self.lock:
            if not self._record_event_time_locked(seconds, label, user, event_type):
                return
            self._save_locked()
        self._publish()

    def clear_live_feed(self) -> bool:
        with self.lock:
            if not self.latest_events:
                return False
            self.latest_events = []
            self._save_locked()
        self._publish()
        return True

    def _record_event_time_locked(
        self, seconds: int, label: str, user: str, event_type: str
    ) -> bool:
        self._remaining_locked()
        multiplier = (
            2
            if self.active_hype_train_id is not None
            and self.settings["hype_train_2x_enabled"]
            and self.settings["hype_train_2x_events"][event_type]
            else 1
        )
        event_label = f"{label} (Hype Train 2×)" if multiplier == 2 else label
        seconds_added = min(seconds * multiplier, MAX_EVENT_SECONDS)
        if not self.running:
            self.pending_events.insert(0, {
                "id": uuid.uuid4().hex,
                "label": event_label,
                "user": user,
                "seconds_added": seconds_added,
                "created_at": time.time(),
            })
            return True
        return bool(self._add_time_locked(seconds_added, event_label, user))

    def approve_pending_event(self, event_id: str) -> bool:
        with self.lock:
            index = next(
                (
                    index for index, event in enumerate(self.pending_events)
                    if event["id"] == event_id
                ),
                None,
            )
            if index is None:
                return False
            event = self.pending_events[index]
            if not self._add_time_locked(
                event["seconds_added"], event["label"], event["user"]
            ):
                return False
            self.pending_events.pop(index)
            self._save_locked()
        self._publish()
        return True

    def discard_pending_event(self, event_id: str) -> bool:
        with self.lock:
            index = next(
                (
                    index for index, event in enumerate(self.pending_events)
                    if event["id"] == event_id
                ),
                None,
            )
            if index is None:
                return False
            self.pending_events.pop(index)
            self._save_locked()
        self._publish()
        return True

    def approve_all_pending_events(self) -> int:
        approved = 0
        with self.lock:
            while self.pending_events:
                event = self.pending_events[0]
                if not self._add_time_locked(
                    event["seconds_added"], event["label"], event["user"]
                ):
                    break
                self.pending_events.pop(0)
                approved += 1
            if approved:
                self._save_locked()
        if approved:
            self._publish()
        return approved

    def set_hype_train_active(self, train_id: str | None) -> None:
        if train_id is not None and (not isinstance(train_id, str) or not train_id):
            raise ValueError("Hype Train ID must be a non-empty string.")
        with self.lock:
            if self.active_hype_train_id == train_id:
                return
            self.active_hype_train_id = train_id
            self._hype_train_revision += 1
        self._publish()

    def hype_train_revision(self) -> int:
        with self.lock:
            return self._hype_train_revision

    def sync_hype_train_active(
        self, train_id: str | None, expected_revision: int
    ) -> bool:
        if train_id is not None and (not isinstance(train_id, str) or not train_id):
            raise ValueError("Hype Train ID must be a non-empty string.")
        with self.lock:
            if self._hype_train_revision != expected_revision:
                return False
            if self.active_hype_train_id == train_id:
                return True
            self.active_hype_train_id = train_id
            self._hype_train_revision += 1
        self._publish()
        return True

    def end_hype_train(self, train_id: str) -> bool:
        if not isinstance(train_id, str) or not train_id:
            logging.warning("Ignoring Twitch Hype Train end event without a train ID.")
            return False
        with self.lock:
            if self.active_hype_train_id != train_id:
                return False
            self.active_hype_train_id = None
            self._hype_train_revision += 1
        self._publish()
        return True

    def add_first_follow(
        self, user_id: str, seconds: int, user_name: str
    ) -> bool:
        if not isinstance(user_id, str) or not user_id:
            raise ValueError("follower ID is required.")
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 0:
            raise ValueError("follow time must be a non-negative whole number.")
        with self.lock:
            if user_id in self.seen_follower_ids:
                return False
            self.seen_follower_ids.add(user_id)
            recorded = (
                self._record_event_time_locked(
                    seconds, "New follower", user_name, "follows"
                )
                if seconds > 0
                else False
            )
            self._save_locked()
        if recorded:
            self._publish()
        return True

    def _add_time_locked(self, seconds: int, label: str, user: str) -> int:
        if seconds <= 0:
            return 0
        seconds = min(seconds, MAX_EVENT_SECONDS)
        remaining = self._remaining_locked()
        total = min(remaining + seconds, MAX_EVENT_SECONDS)
        seconds_added = total - remaining
        if self.running:
            self.ends_at = time.time() + total
        else:
            self.remaining_seconds = total
        if seconds_added:
            self.latest_events.insert(0, {
                "label": label,
                "user": user,
                "seconds_added": seconds_added,
                "created_at": time.time(),
            })
            self.latest_events = self.latest_events[:20]
        return seconds_added


STATE = SubathonState()
APP_LOOP: asyncio.AbstractEventLoop | None = None
EVENT_CLIENTS: set[queue.Queue[str]] = set()
EVENT_CLIENTS_LOCK = threading.Lock()


def publish_state(state: SubathonState | None = None) -> None:
    message = json.dumps((state or STATE).snapshot(), separators=(",", ":"))
    with EVENT_CLIENTS_LOCK:
        clients = list(EVENT_CLIENTS)
    for client in clients:
        try:
            if client.full():
                client.get_nowait()
            client.put_nowait(message)
        except (queue.Empty, queue.Full):
            pass


def _subscription_tier_number(tier: Any) -> str | None:
    return {
        "1": "1",
        "1000": "1",
        "2": "2",
        "2000": "2",
        "3": "3",
        "3000": "3",
    }.get(str(tier or ""))


def _record_subscription_event(state: SubathonState, event: Any) -> None:
    if getattr(event, "is_gift", False):
        return
    settings = state.snapshot()["settings"]
    tier = _subscription_tier_number(getattr(event, "tier", None))
    event_setting, increment_setting = {
        "2": ("tier2_subscriptions", "tier2_subscription_seconds"),
        "3": ("tier3_subscriptions", "tier3_subscription_seconds"),
    }.get(tier, ("subscriptions", "subscription_seconds"))
    if not settings["events"][event_setting]:
        return
    label = f"Tier {tier} subscription" if tier else "New subscription"
    state.add_event_time(
        settings["increments"][increment_setting],
        label,
        getattr(event, "user_name", None) or "A viewer",
        event_setting,
    )


def _record_gift_subscription_event(state: SubathonState, event: Any) -> None:
    settings = state.snapshot()["settings"]
    tier = _subscription_tier_number(getattr(event, "tier", None))
    event_setting, increment_setting = {
        "2": ("tier2_gift_subscriptions", "tier2_gift_subscription_seconds"),
        "3": ("tier3_gift_subscriptions", "tier3_gift_subscription_seconds"),
    }.get(tier, ("gift_subscriptions", "gift_subscription_seconds"))
    if not settings["events"][event_setting]:
        return
    total = max(1, int(getattr(event, "total", 1) or 1))
    tier_label = f"Tier {tier} " if tier else ""
    quantity = f"{total} " if total > 1 else ""
    noun = "gifted subscription" if total == 1 else "gifted subscriptions"
    giver = getattr(event, "user_name", None) or "Anonymous gifter"
    seconds = min(
        settings["increments"][increment_setting] * total,
        MAX_EVENT_SECONDS,
    )
    state.add_event_time(seconds, f"{quantity}{tier_label}{noun}", giver, event_setting)


def _record_cheer_event(state: SubathonState, event: Any) -> None:
    settings = state.snapshot()["settings"]
    if not settings["events"]["bits"]:
        return
    bits = max(0, int(getattr(event, "bits", 0) or 0))
    increments = settings["increments"]
    seconds_per_unit = increments["bits_seconds_per_unit"]
    if bits == 0 or seconds_per_unit == 0:
        return
    bits_per_unit = increments["bits_per_unit"]
    proportional_seconds = (
        bits * seconds_per_unit + bits_per_unit // 2
    ) // bits_per_unit
    seconds = min(max(1, proportional_seconds), MAX_EVENT_SECONDS)
    state.add_event_time(
        seconds,
        f"{bits:,} Bits",
        getattr(event, "user_name", None) or "Anonymous",
        "bits",
    )


def _record_follow_event(state: SubathonState, event: Any) -> bool:
    follower_id = getattr(event, "user_id", None)
    if not isinstance(follower_id, str) or not follower_id:
        logging.warning("Ignoring Twitch follow event without a follower ID.")
        return False
    settings = state.snapshot()["settings"]
    seconds = (
        settings["increments"]["follow_seconds"]
        if settings["events"]["follows"]
        else 0
    )
    is_first_follow = state.add_first_follow(
        follower_id,
        seconds,
        getattr(event, "user_name", None) or "A viewer",
    )
    if not is_first_follow:
        logging.debug("Ignoring repeat Twitch follow from user %s.", follower_id)
    return is_first_follow


class TwitchController:
    def __init__(self, state: SubathonState | None = None) -> None:
        self.state = state or STATE
        self.client: Twitch | None = None
        self.eventsub: EventSubWebsocket | None = None
        self.user_id: str | None = None
        self.username: str | None = None
        self.connecting = False

    def request_connect(self) -> None:
        if self.connecting or self.client is not None:
            return
        self.connecting = True
        asyncio.create_task(self.connect())

    def request_connect_with_tokens(
        self, access_token: str, refresh_token: str, scopes: list[str]
    ) -> None:
        if self.connecting or self.client is not None:
            return
        self.connecting = True
        asyncio.create_task(self.connect(access_token, refresh_token, scopes))

    async def reconnect_with_tokens(
        self, access_token: str, refresh_token: str, scopes: list[str]
    ) -> None:
        await self.disconnect()
        self.request_connect_with_tokens(access_token, refresh_token, scopes)

    async def connect(
        self,
        access_token: str | None = None,
        refresh_token: str | None = None,
        granted_scopes: list[str] | None = None,
    ) -> None:
        client: Twitch | None = None
        eventsub: EventSubWebsocket | None = None
        try:
            client_id = os.environ.get("TWITCH_CLIENT_ID", "").strip()
            client_secret = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
            if not client_id or not client_secret:
                raise RuntimeError(
                    "Set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env before connecting."
                )

            self.state.set_connection("Opening Twitch authorization in your browser…")
            self.state.set_hype_train_active(None)
            required_scopes = [
                AuthScope.MODERATOR_READ_FOLLOWERS,
                AuthScope.CHANNEL_READ_SUBSCRIPTIONS,
                AuthScope.CHANNEL_READ_HYPE_TRAIN,
                AuthScope.BITS_READ,
                AuthScope.USER_READ_CHAT,
            ]
            client = await Twitch(client_id, client_secret)
            if access_token is None:
                auth = UserAuthenticator(
                    client,
                    required_scopes,
                    force_verify=True,
                    url="http://localhost:17563",
                    host="127.0.0.1",
                    port=17563,
                )
                token, refresh_token = await auth.authenticate()
                scopes = required_scopes
            else:
                token = access_token
                scopes = [AuthScope(scope) for scope in (granted_scopes or [])]
            await client.set_user_authentication(token, scopes, refresh_token)

            broadcaster = None
            async for user in client.get_users():
                broadcaster = user
                break
            if broadcaster is None or not getattr(broadcaster, "id", None):
                raise RuntimeError("Twitch did not return the authorized broadcaster account.")

            self.client = client
            self.user_id = str(broadcaster.id)
            self.username = str(broadcaster.login)
            eventsub = EventSubWebsocket(client)
            self.eventsub = eventsub
            eventsub.start()

            async def on_follow(data: Any) -> None:
                _record_follow_event(self.state, data.event)

            async def on_subscribe(data: Any) -> None:
                _record_subscription_event(self.state, data.event)

            async def on_gift_subscriptions(data: Any) -> None:
                _record_gift_subscription_event(self.state, data.event)

            async def on_cheer(data: Any) -> None:
                _record_cheer_event(self.state, data.event)

            async def on_raid(data: Any) -> None:
                settings = self.state.snapshot()["settings"]
                if not settings["events"]["raids"]:
                    return
                event = data.event
                viewers = max(0, int(getattr(event, "viewers", 0) or 0))
                increments = settings["increments"]
                seconds = min(
                    viewers * increments["raid_seconds_per_viewer"],
                    increments["raid_max_seconds"],
                    MAX_EVENT_SECONDS,
                )
                if seconds:
                    raider = getattr(event, "from_broadcaster_user_name", None) or "Another streamer"
                    self.state.add_event_time(
                        seconds, f"Raid with {viewers:,} viewers", raider, "raids"
                    )

            async def on_hype_train_begin_or_progress(data: Any) -> None:
                train_id = getattr(data.event, "id", None)
                if not isinstance(train_id, str) or not train_id:
                    logging.warning("Ignoring Twitch Hype Train event without a train ID.")
                    return
                self.state.set_hype_train_active(train_id)

            async def on_hype_train_end(data: Any) -> None:
                self.state.end_hype_train(getattr(data.event, "id", ""))

            async def on_chat_message(data: Any) -> None:
                event = data.event
                is_channel_message = (
                    getattr(event, "broadcaster_user_id", None) == self.user_id
                )
                is_broadcaster = (
                    getattr(event, "chatter_user_id", None) == self.user_id
                    and is_channel_message
                )
                is_moderator = is_channel_message and _has_moderator_badge(event)
                apply_broadcaster_chat_command(
                    self.state,
                    getattr(getattr(event, "message", None), "text", ""),
                    is_broadcaster,
                    is_moderator,
                )

            subscriptions = [
                ("follows", lambda: eventsub.listen_channel_follow_v2(
                    self.user_id, self.user_id, on_follow
                )),
                ("subscriptions", lambda: eventsub.listen_channel_subscribe(
                    self.user_id, on_subscribe
                )),
                ("gift subscriptions", lambda: eventsub.listen_channel_subscription_gift(
                    self.user_id, on_gift_subscriptions
                )),
                ("Bits", lambda: eventsub.listen_channel_cheer(self.user_id, on_cheer)),
                ("raids", lambda: eventsub.listen_channel_raid(
                    on_raid, to_broadcaster_user_id=self.user_id
                )),
                ("Hype Train EventSub begin", lambda: eventsub.listen_hype_train_begin(
                    self.user_id, on_hype_train_begin_or_progress
                )),
                ("Hype Train EventSub progress", lambda: eventsub.listen_hype_train_progress(
                    self.user_id, on_hype_train_begin_or_progress
                )),
                ("Hype Train EventSub end", lambda: eventsub.listen_hype_train_end(
                    self.user_id, on_hype_train_end
                )),
                ("broadcaster chat commands", lambda: eventsub.listen_channel_chat_message(
                    self.user_id, self.user_id, on_chat_message
                )),
            ]
            active: list[str] = []
            warnings: list[str] = []
            for label, subscribe in subscriptions:
                try:
                    await subscribe()
                    active.append(label)
                except Exception as exc:
                    warning = f"{label}: {exc}"
                    warnings.append(warning)
                    logging.error("Twitch EventSub subscription failed (%s): %s", label, exc)

            try:
                hype_train_revision = self.state.hype_train_revision()
                current_train_id = await self._fetch_active_hype_train_id(client)
                self.state.sync_hype_train_active(
                    current_train_id, hype_train_revision
                )
            except (
                HTTPError,
                URLError,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                TypeError,
                ValueError,
                RuntimeError,
                TwitchAPIException,
            ) as exc:
                logging.warning(
                    "Could not synchronize current Hype Train state for account %s: %s",
                    self.user_id,
                    exc,
                )

            status = f"Connected as @{self.username}"
            if warnings:
                status += " — some event subscriptions failed"
            self.state.set_connection(status, True, self.username, active, warnings)
        except Exception as exc:
            logging.exception("Could not connect Twitch")
            self.state.set_connection(f"Twitch connection failed: {exc}")
            if eventsub is not None:
                try:
                    await eventsub.stop()
                except Exception as stop_exc:
                    logging.error("Could not stop partial EventSub connection: %s", stop_exc)
            if client is not None:
                try:
                    await client.close()
                except Exception as close_exc:
                    logging.error("Could not close partial Twitch client: %s", close_exc)
            self.client = None
            self.eventsub = None
            self.user_id = None
            self.username = None
        finally:
            self.connecting = False

    async def _fetch_active_hype_train_id(self, client: Twitch) -> str | None:
        access_token = client.get_user_auth_token()
        if not access_token:
            raise RuntimeError("Twitch user authorization is not available.")
        if not self.user_id:
            raise RuntimeError("Twitch broadcaster ID is not available.")
        request = Request(
            f"https://api.twitch.tv/helix/hypetrain/status?broadcaster_id={self.user_id}",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Client-Id": os.environ.get("TWITCH_CLIENT_ID", "").strip(),
                "Accept": "application/json",
            },
        )

        def fetch_status() -> dict[str, Any]:
            with urlopen(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Twitch returned an invalid Hype Train status.")
            return payload

        payload = await asyncio.to_thread(fetch_status)
        data = payload.get("data")
        if not isinstance(data, list):
            raise ValueError("Twitch returned an invalid Hype Train status.")
        if not data:
            return None
        if not isinstance(data[0], dict):
            raise ValueError("Twitch returned an invalid Hype Train status.")
        current = data[0].get("current")
        if current is None:
            return None
        if not isinstance(current, dict):
            raise ValueError("Twitch returned an invalid active Hype Train.")
        train_id = current.get("id")
        if not isinstance(train_id, str) or not train_id:
            raise ValueError("Twitch returned an active Hype Train without an ID.")
        return train_id

    async def disconnect(self) -> None:
        eventsub, client = self.eventsub, self.client
        self.eventsub = None
        self.client = None
        self.user_id = None
        self.username = None
        warnings: list[str] = []
        if eventsub is not None:
            try:
                await eventsub.stop()
            except Exception as exc:
                warnings.append(f"EventSub shutdown: {exc}")
                logging.exception("Could not stop Twitch EventSub cleanly")
        if client is not None:
            try:
                await client.close()
            except Exception as exc:
                warnings.append(f"Twitch client shutdown: {exc}")
                logging.exception("Could not close Twitch client cleanly")
        status = "Disconnected" if not warnings else "Disconnected with cleanup warnings"
        self.state.set_hype_train_active(None)
        self.state.set_connection(status, warnings=warnings)


CONTROLLER = TwitchController()


def _has_moderator_badge(event: Any) -> bool:
    badges = getattr(event, "badges", None) or []
    return any(getattr(badge, "set_id", None) == "moderator" for badge in badges)


def apply_broadcaster_chat_command(
    state: SubathonState,
    message: str,
    is_broadcaster: bool,
    is_moderator: bool = False,
) -> bool:
    command = message.strip().casefold()
    if command == "!subpause":
        if not (is_broadcaster or is_moderator):
            return False
        state.pause()
        return True
    elif command == "!subresume":
        if not (is_broadcaster or is_moderator):
            return False
        state.start()
        return True
    if not is_broadcaster:
        return False
    parts = command.split()
    if (
        len(parts) != 2
        or parts[0] != "!addtime"
        or not parts[1].isascii()
        or not parts[1].isdecimal()
        or len(parts[1]) > 4
    ):
        return False
    minutes = int(parts[1])
    if not 1 <= minutes <= MAX_EVENT_SECONDS // 60:
        return False
    state.add_time(minutes * 60, "Manual time added")
    return True


def schedule_on_loop(callback: Any) -> None:
    if APP_LOOP is None:
        raise RuntimeError("The application event loop is not available.")
    APP_LOOP.call_soon_threadsafe(callback)


class LocalRequestHandler(BaseHTTPRequestHandler):
    server_version = "SavageSubathon/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        logging.info("HTTP %s - %s", self.address_string(), fmt % args)

    def _valid_local_origin(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        if host not in {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin.lower() in {
            f"http://localhost:{PORT}",
            f"http://127.0.0.1:{PORT}",
        }

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length < 0 or length > 65536:
            raise ValueError("Request body must be no larger than 64 KB.")
        raw = self.rfile.read(length)
        value = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object.")
        return value

    def do_GET(self) -> None:
        if not self._valid_local_origin():
            self._send_json(403, {"error": "Only local browser requests are allowed."})
            return
        path = urlparse(self.path).path
        if path == "/api/state":
            self._send_json(200, STATE.snapshot())
            return
        if path == "/events":
            self._send_events()
            return
        files = {
            "/": ("dashboard.html", "text/html; charset=utf-8"),
            "/overlay": ("overlay.html", "text/html; charset=utf-8"),
            "/static/style.css": ("style.css", "text/css; charset=utf-8"),
            "/static/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
            "/static/overlay.js": ("overlay.js", "text/javascript; charset=utf-8"),
        }
        selected = files.get(path)
        if selected is None:
            self._send_json(404, {"error": "Not found."})
            return
        filename, content_type = selected
        try:
            body = (WEB_ROOT / filename).read_bytes()
        except OSError as exc:
            logging.error("Could not read web asset %s: %s", filename, exc)
            self._send_json(500, {"error": "Could not read the app UI."})
            return
        self._send(200, body, content_type)

    def _send_events(self) -> None:
        client: queue.Queue[str] = queue.Queue(maxsize=1)
        client.put_nowait(json.dumps(STATE.snapshot(), separators=(",", ":")))
        with EVENT_CLIENTS_LOCK:
            EVENT_CLIENTS.add(client)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        def send_chunk(payload: bytes) -> None:
            self.wfile.write(f"{len(payload):X}\r\n".encode("ascii"))
            self.wfile.write(payload + b"\r\n")

        try:
            while True:
                try:
                    payload = client.get(timeout=15)
                    send_chunk(f"data: {payload}\n\n".encode("utf-8"))
                except queue.Empty:
                    send_chunk(b": keep-alive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with EVENT_CLIENTS_LOCK:
                EVENT_CLIENTS.discard(client)
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                pass

    def do_POST(self) -> None:
        if not self._valid_local_origin():
            self._send_json(403, {"error": "Only local browser requests are allowed."})
            return
        try:
            body = self._read_json()
            path = urlparse(self.path).path
            if path == "/api/connect":
                schedule_on_loop(CONTROLLER.request_connect)
                self._send_json(202, {"ok": True, "message": "Twitch connection starting."})
            elif path == "/api/disconnect":
                schedule_on_loop(lambda: asyncio.create_task(CONTROLLER.disconnect()))
                self._send_json(202, {"ok": True, "message": "Twitch disconnecting."})
            elif path == "/api/timer/start":
                STATE.start()
                self._send_json(200, {"ok": True})
            elif path == "/api/timer/pause":
                STATE.pause()
                self._send_json(200, {"ok": True})
            elif path == "/api/timer/reset":
                STATE.reset()
                self._send_json(200, {"ok": True})
            elif path == "/api/timer/add":
                seconds = SubathonState._bounded_int(body.get("seconds"), 1, MAX_EVENT_SECONDS, "seconds")
                STATE.add_time(seconds, "Manual time added")
                self._send_json(200, {"ok": True})
            elif path == "/api/events/clear":
                cleared = STATE.clear_live_feed()
                self._send_json(200, {"ok": True, "cleared": cleared})
            elif path == "/api/settings":
                STATE.update_settings(body)
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"error": "Not found."})
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            logging.error("Local action failed: %s", exc)
            self._send_json(503, {"error": str(exc)})


class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


async def timer_broadcast_loop() -> None:
    while True:
        publish_state()
        await asyncio.sleep(1)


def main() -> None:
    global APP_LOOP
    load_local_env()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    server = LocalHTTPServer((HOST, PORT), LocalRequestHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    loop = asyncio.new_event_loop()
    APP_LOOP = loop
    asyncio.set_event_loop(loop)
    ticker = loop.create_task(timer_broadcast_loop())
    server_thread.start()
    print(f"Savage Subathon is ready: http://{HOST}:{PORT}")
    print(f"OBS overlay: http://{HOST}:{PORT}/overlay")
    try:
        loop.run_forever()
    except KeyboardInterrupt:
        print("\nStopping Savage Subathon…")
    finally:
        ticker.cancel()
        loop.run_until_complete(asyncio.gather(ticker, return_exceptions=True))
        try:
            loop.run_until_complete(CONTROLLER.disconnect())
        except Exception:
            logging.exception("Error during Twitch shutdown")
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)
        loop.stop()
        loop.close()


if __name__ == "__main__":
    main()
