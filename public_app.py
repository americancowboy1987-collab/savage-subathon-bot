from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet, InvalidToken
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from waitress import serve
from werkzeug.utils import secure_filename

import app as core


core.load_local_env()
ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / "web"
DATA_ROOT = Path(os.environ.get("SAVAGE_DATA_DIR", str(ROOT / "data"))).resolve()
USERS_ROOT = DATA_ROOT / "users"
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8765").rstrip("/")
TWITCH_CLIENT_ID = os.environ.get("TWITCH_CLIENT_ID", "").strip()
TWITCH_CLIENT_SECRET = os.environ.get("TWITCH_CLIENT_SECRET", "").strip()
TWITCH_REDIRECT_URI = os.environ.get(
    "TWITCH_REDIRECT_URI", f"{PUBLIC_BASE_URL}/auth/twitch/callback"
).strip()
SCOPE_VALUES = [
    "moderator:read:followers",
    "channel:read:subscriptions",
    "channel:read:hype_train",
    "bits:read",
    "user:read:chat",
]
USER_ID_PATTERN = re.compile(r"^[0-9]{1,24}$")
FONT_UPLOAD_MAX_BYTES = 5 * 1024 * 1024
FONT_MIME_TYPES = {
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}
FONT_SIGNATURES = {
    ".ttf": {b"\x00\x01\x00\x00", b"true"},
    ".otf": {b"OTTO", b"\x00\x01\x00\x00"},
    ".woff": {b"wOFF"},
    ".woff2": {b"wOF2"},
}

app = Flask(__name__, template_folder=str(WEB_ROOT), static_folder=None)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=PUBLIC_BASE_URL.startswith("https://"),
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
    MAX_CONTENT_LENGTH=FONT_UPLOAD_MAX_BYTES + 64 * 1024,
)

STATE_LOCK = threading.RLock()
USER_STATES: dict[str, core.SubathonState] = {}
USER_CONTROLLERS: dict[str, core.TwitchController] = {}
EVENT_CLIENTS: dict[str, set[queue.Queue[str]]] = {}
EVENT_CLIENTS_LOCK = threading.Lock()
LOOP: asyncio.AbstractEventLoop | None = None
LOOP_THREAD: threading.Thread | None = None


def _fernet() -> Fernet:
    key = os.environ.get("TOKEN_ENCRYPTION_KEY", "").strip().encode("ascii")
    if not key:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be configured before connecting accounts.")
    try:
        return Fernet(key)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be a Fernet-generated key.") from exc


def _user_dir(user_id: str) -> Path:
    if not USER_ID_PATTERN.fullmatch(user_id):
        raise ValueError("Invalid Twitch account identifier.")
    return USERS_ROOT / user_id


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        logging.error("Could not read account data at %s: %s", path, exc)
        raise RuntimeError("Saved account data could not be read.") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Saved account data has an invalid format.")
    return value


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            logging.exception("Could not remove temporary account file.")
        raise


def _save_profile(user_id: str, profile: dict[str, Any]) -> None:
    _atomic_json_write(_user_dir(user_id) / "profile.json", profile)


def _load_profile(user_id: str) -> dict[str, Any]:
    return _read_json(_user_dir(user_id) / "profile.json")


def _save_auth(user_id: str, token_data: dict[str, Any]) -> None:
    encrypted = _fernet().encrypt(json.dumps(token_data).encode("utf-8"))
    path = _user_dir(user_id) / "auth.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encrypted)


def _oauth_request(url: str, data: dict[str, str] | None = None) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    body = None
    if data is not None:
        body = urlencode(data).encode("ascii")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = Request(url, data=body, headers=headers)
    try:
        with urlopen(req, timeout=20) as response:
            value = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        logging.error("Twitch OAuth request failed: %s", exc)
        raise RuntimeError("Twitch authorization could not be completed. Please try again.") from exc
    if not isinstance(value, dict):
        raise RuntimeError("Twitch returned an invalid authorization response.")
    return value


def _exchange_code(code: str) -> dict[str, Any]:
    if not TWITCH_CLIENT_ID or not TWITCH_CLIENT_SECRET:
        raise RuntimeError("Set the Twitch app credentials in the hosting environment.")
    value = _oauth_request(
        "https://id.twitch.tv/oauth2/token",
        {
            "client_id": TWITCH_CLIENT_ID,
            "client_secret": TWITCH_CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": TWITCH_REDIRECT_URI,
        },
    )
    if not all(isinstance(value.get(key), str) and value[key] for key in ("access_token", "refresh_token")):
        raise RuntimeError("Twitch did not return the required authorization tokens.")
    if not isinstance(value.get("expires_in"), int):
        raise RuntimeError("Twitch returned an invalid token lifetime.")
    value["expires_at"] = time.time() + value["expires_in"]
    return value


def _load_auth(user_id: str, refresh: bool = True) -> dict[str, Any]:
    path = _user_dir(user_id) / "auth.bin"
    try:
        encrypted = path.read_bytes()
        token_data = json.loads(_fernet().decrypt(encrypted).decode("utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError("Sign in with Twitch again to connect your account.") from exc
    except (OSError, InvalidToken, json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        logging.error("Could not decrypt saved Twitch authorization for account %s.", user_id)
        raise RuntimeError("Saved Twitch authorization is unavailable; sign in again.") from exc
    if not isinstance(token_data, dict):
        raise RuntimeError("Saved Twitch authorization has an invalid format.")
    if refresh and float(token_data.get("expires_at", 0)) <= time.time() + 120:
        renewed = _oauth_request(
            "https://id.twitch.tv/oauth2/token",
            {
                "client_id": TWITCH_CLIENT_ID,
                "client_secret": TWITCH_CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": str(token_data.get("refresh_token", "")),
            },
        )
        if not isinstance(renewed.get("access_token"), str) or not isinstance(renewed.get("expires_in"), int):
            raise RuntimeError("Twitch token refresh failed; sign in with Twitch again.")
        token_data["access_token"] = renewed["access_token"]
        token_data["refresh_token"] = renewed.get("refresh_token", token_data["refresh_token"])
        token_data["expires_at"] = time.time() + renewed["expires_in"]
        _save_auth(user_id, token_data)
    return token_data


def _twitch_user(access_token: str) -> dict[str, Any]:
    req = Request(
        "https://api.twitch.tv/helix/users",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Client-Id": TWITCH_CLIENT_ID,
            "Accept": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=20) as response:
            value = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        logging.error("Could not retrieve the authorized Twitch account: %s", exc)
        raise RuntimeError("Twitch account verification failed. Please sign in again.") from exc
    data = value.get("data") if isinstance(value, dict) else None
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise RuntimeError("Twitch did not return the authorized account.")
    user = data[0]
    if not USER_ID_PATTERN.fullmatch(str(user.get("id", ""))) or not user.get("login"):
        raise RuntimeError("Twitch returned an invalid account identifier.")
    return user


def _publish_user_state(user_id: str, state: core.SubathonState) -> None:
    message = json.dumps(state.snapshot(), separators=(",", ":"))
    with EVENT_CLIENTS_LOCK:
        clients = list(EVENT_CLIENTS.get(user_id, set()))
    for client in clients:
        try:
            if client.full():
                client.get_nowait()
            client.put_nowait(message)
        except (queue.Empty, queue.Full):
            pass


def _get_state(user_id: str) -> core.SubathonState:
    with STATE_LOCK:
        state = USER_STATES.get(user_id)
        if state is None:
            state_path = _user_dir(user_id) / "state.json"
            state = core.SubathonState(
                state_path,
                on_change=lambda current, uid=user_id: _publish_user_state(uid, current),
            )
            USER_STATES[user_id] = state
        return state


def _get_controller(user_id: str) -> core.TwitchController:
    with STATE_LOCK:
        controller = USER_CONTROLLERS.get(user_id)
        if controller is None:
            controller = core.TwitchController(_get_state(user_id))
            USER_CONTROLLERS[user_id] = controller
        return controller


def _overlay_signature(user_id: str) -> str:
    key = str(app.secret_key).encode("utf-8")
    return hmac.new(key, f"savage-overlay:{user_id}".encode("ascii"), hashlib.sha256).hexdigest()


def _valid_overlay(user_id: str, signature: str) -> bool:
    try:
        return USER_ID_PATTERN.fullmatch(user_id) is not None and hmac.compare_digest(
            _overlay_signature(user_id), signature
        )
    except (TypeError, ValueError):
        return False


def _overlay_display_name(user_id: str) -> str:
    profile = _load_profile(user_id)
    for key in ("display_name", "login"):
        value = profile.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "Streamer"


def _overlay_font_path(
    user_id: str, profile: dict[str, Any] | None = None
) -> Path | None:
    profile = profile if profile is not None else _load_profile(user_id)
    extension = profile.get("overlay_font_extension")
    digest = profile.get("overlay_font_sha256")
    if (
        not isinstance(extension, str)
        or extension not in FONT_MIME_TYPES
        or not isinstance(digest, str)
        or re.fullmatch(r"[a-f0-9]{64}", digest) is None
    ):
        return None
    return _user_dir(user_id) / f"overlay-font-{digest}{extension}"


def _overlay_font_url(user_id: str, signature: str) -> str | None:
    profile = _load_profile(user_id)
    font_path = _overlay_font_path(user_id, profile)
    digest = profile.get("overlay_font_sha256")
    if (
        font_path is None
        or not font_path.is_file()
        or not isinstance(digest, str)
        or re.fullmatch(r"[a-f0-9]{64}", digest) is None
    ):
        return None
    return f"/overlay-font/{user_id}/{signature}?v={digest[:16]}"


def _overlay_state(
    state: dict[str, Any],
    streamer_name: str,
    custom_font_url: str | None,
) -> dict[str, Any]:
    return {
        "timer": state["timer"],
        "settings": {
            "start_seconds": state["settings"]["start_seconds"],
            "overlay": state["settings"]["overlay"],
        },
        "latest_events": state["latest_events"],
        "streamer_name": streamer_name,
        "custom_font_url": custom_font_url,
    }


def _require_user_id() -> str:
    user_id = session.get("user_id")
    if not isinstance(user_id, str) or not USER_ID_PATTERN.fullmatch(user_id):
        abort(401)
    return user_id


def _require_csrf() -> None:
    provided = request.headers.get("X-CSRF-Token", "")
    expected = session.get("csrf_token", "")
    if not isinstance(expected, str) or not expected or not hmac.compare_digest(provided, expected):
        abort(403, description="Request verification failed. Reload the page and try again.")


@app.before_request
def enforce_configured_host() -> None:
    expected_host = urlparse(PUBLIC_BASE_URL).netloc.lower()
    extra_hosts = {
        item.strip().lower()
        for item in os.environ.get("ALLOWED_HOSTS", "").split(",")
        if item.strip()
    }
    if request.host.lower() != expected_host and request.host.lower() not in extra_hosts:
        abort(400, description="This host is not configured for Savage Subathon.")


@app.after_request
def add_security_headers(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'self'; "
        "form-action 'self'; frame-ancestors 'none'",
    )
    return response


@app.errorhandler(413)
def request_too_large(error: Exception):
    logging.warning("Rejected request exceeding the upload size limit: %s", error)
    return jsonify(error="Font uploads must be 5 MB or smaller."), 413


@app.get("/")
def dashboard():
    if "user_id" not in session:
        return redirect(url_for("login"))
    return send_from_directory(WEB_ROOT, "dashboard.html")


@app.get("/login")
def login():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("login.html")


@app.get("/static/<path:filename>")
def static_asset(filename: str):
    if filename not in {"style.css", "dashboard.js", "overlay.js"}:
        abort(404)
    return send_from_directory(WEB_ROOT, filename)


@app.get("/auth/twitch")
def twitch_login():
    if not TWITCH_CLIENT_ID:
        return render_template(
            "login.html", error="Twitch sign-in is not configured yet."
        ), 503
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    query = urlencode({
        "client_id": TWITCH_CLIENT_ID,
        "redirect_uri": TWITCH_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPE_VALUES),
        "state": state,
        "force_verify": "true",
    })
    return redirect(f"https://id.twitch.tv/oauth2/authorize?{query}")


@app.get("/auth/twitch/callback")
def twitch_callback():
    returned_state = request.args.get("state", "")
    saved_state = session.pop("oauth_state", "")
    if not saved_state or not hmac.compare_digest(saved_state, returned_state):
        return render_template("login.html", error="Twitch sign-in expired. Please try again."), 400
    if request.args.get("error"):
        return render_template("login.html", error="Twitch authorization was canceled.")
    code = request.args.get("code", "")
    if not code:
        return render_template("login.html", error="Twitch did not provide an authorization code."), 400
    try:
        token_data = _exchange_code(code)
        twitch_user = _twitch_user(token_data["access_token"])
        user_id = str(twitch_user["id"])
        token_data["scopes"] = token_data.get("scope", [])
        if not isinstance(token_data["scopes"], list):
            token_data["scopes"] = []
        _save_auth(user_id, token_data)
        _save_profile(user_id, {
            **_load_profile(user_id),
            "login": twitch_user["login"],
            "display_name": twitch_user.get("display_name", twitch_user["login"]),
            "connected": True,
        })
    except (RuntimeError, OSError, ValueError) as exc:
        logging.error("Twitch sign-in failed: %s", exc)
        return render_template("login.html", error=str(exc)), 503

    session.clear()
    session["user_id"] = user_id
    session["csrf_token"] = secrets.token_urlsafe(32)
    _get_state(user_id)
    controller = _get_controller(user_id)
    loop = LOOP
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(
            lambda: asyncio.create_task(controller.reconnect_with_tokens(
                token_data["access_token"],
                token_data["refresh_token"],
                token_data["scopes"],
            ))
        )
    return redirect(url_for("dashboard"))


@app.post("/logout")
def logout():
    _require_user_id()
    _require_csrf()
    session.clear()
    return redirect(url_for("login"))


@app.get("/api/state")
def api_state():
    user_id = _require_user_id()
    state = _get_state(user_id).snapshot()
    profile = _load_profile(user_id)
    state["profile"] = {
        "login": profile.get("login", ""),
        "display_name": profile.get("display_name", ""),
        "overlay_font_name": (
            profile.get("overlay_font_name", "")
            if isinstance(profile.get("overlay_font_name", ""), str)
            else ""
        ),
    }
    state["csrf_token"] = session.get("csrf_token", "")
    state["features"] = {"custom_fonts": True}
    state["overlay_url"] = (
        f"{PUBLIC_BASE_URL}/overlay/{user_id}/{_overlay_signature(user_id)}"
    )
    return jsonify(state)


@app.get("/events")
def dashboard_events():
    user_id = _require_user_id()
    state = _get_state(user_id)
    client: queue.Queue[str] = queue.Queue(maxsize=1)
    client.put_nowait(json.dumps(state.snapshot(), separators=(",", ":")))
    with EVENT_CLIENTS_LOCK:
        EVENT_CLIENTS.setdefault(user_id, set()).add(client)

    def stream():
        try:
            while True:
                try:
                    yield f"data: {client.get(timeout=15)}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        except GeneratorExit:
            raise
        finally:
            with EVENT_CLIENTS_LOCK:
                EVENT_CLIENTS.get(user_id, set()).discard(client)

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _post_json() -> dict[str, Any]:
    if not request.is_json:
        abort(415, description="Content-Type must be application/json.")
    body = request.get_json()
    if not isinstance(body, dict):
        abort(400, description="Request body must be a JSON object.")
    return body


@app.post("/api/connect")
def api_connect():
    user_id = _require_user_id()
    _require_csrf()
    try:
        token_data = _load_auth(user_id)
    except (RuntimeError, OSError) as exc:
        return jsonify(error=str(exc)), 401
    _save_profile(user_id, {**_load_profile(user_id), "connected": True})
    controller = _get_controller(user_id)
    if LOOP is None or not LOOP.is_running():
        return jsonify(error="The Twitch connection service is not available."), 503
    LOOP.call_soon_threadsafe(
        controller.request_connect_with_tokens,
        token_data["access_token"],
        token_data["refresh_token"],
        token_data.get("scopes", []),
    )
    return jsonify(ok=True, message="Twitch connection starting."), 202


@app.post("/api/disconnect")
def api_disconnect():
    user_id = _require_user_id()
    _require_csrf()
    _save_profile(user_id, {**_load_profile(user_id), "connected": False})
    controller = _get_controller(user_id)
    if LOOP is None or not LOOP.is_running():
        return jsonify(error="The Twitch connection service is not available."), 503
    LOOP.call_soon_threadsafe(lambda: asyncio.create_task(controller.disconnect()))
    return jsonify(ok=True, message="Twitch disconnecting."), 202


@app.post("/api/timer/<action>")
def api_timer(action: str):
    user_id = _require_user_id()
    _require_csrf()
    state = _get_state(user_id)
    try:
        if action == "start":
            state.start()
        elif action == "pause":
            state.pause()
        elif action == "reset":
            state.reset()
        elif action == "add":
            body = _post_json()
            seconds = core.SubathonState._bounded_int(
                body.get("seconds"), 1, core.MAX_EVENT_SECONDS, "seconds"
            )
            state.add_time(seconds, "Manual time added")
        else:
            abort(404)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@app.post("/api/settings")
def api_settings():
    user_id = _require_user_id()
    _require_csrf()
    try:
        settings = _post_json()
        overlay_settings = settings.get("overlay", {})
        if (
            isinstance(overlay_settings, dict)
            and overlay_settings.get("font") == "custom"
        ):
            font_path = _overlay_font_path(user_id)
            if font_path is None or not font_path.is_file():
                return jsonify(error="Upload a custom font before selecting it."), 400
        _get_state(user_id).update_settings(settings)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


@app.post("/api/events/clear")
def api_clear_live_feed():
    user_id = _require_user_id()
    _require_csrf()
    cleared = _get_state(user_id).clear_live_feed()
    return jsonify(ok=True, cleared=cleared)


@app.post("/api/pending-events/approve-all")
def api_approve_all_pending_events():
    user_id = _require_user_id()
    _require_csrf()
    state = _get_state(user_id)
    approved = state.approve_all_pending_events()
    remaining = len(state.snapshot()["pending_events"])
    if remaining and not approved:
        return jsonify(error="The timer is full; pending events remain in the queue."), 409
    return jsonify(ok=True, approved=approved)


@app.post("/api/pending-events/<event_id>/approve")
def api_approve_pending_event(event_id: str):
    user_id = _require_user_id()
    _require_csrf()
    if _get_state(user_id).approve_pending_event(event_id):
        return jsonify(ok=True)
    return jsonify(
        error="The event is no longer pending or the timer is full; it remains queued."
    ), 409


@app.post("/api/pending-events/<event_id>/discard")
def api_discard_pending_event(event_id: str):
    user_id = _require_user_id()
    _require_csrf()
    if not _get_state(user_id).discard_pending_event(event_id):
        return jsonify(error="The event is no longer pending."), 404
    return jsonify(ok=True)


@app.post("/api/overlay/font")
def api_upload_overlay_font():
    user_id = _require_user_id()
    _require_csrf()
    uploaded_file = request.files.get("font")
    if uploaded_file is None:
        return jsonify(error="Choose a font file to upload."), 400

    filename = secure_filename(uploaded_file.filename or "")
    extension = Path(filename).suffix.lower()
    if not filename or extension not in FONT_MIME_TYPES:
        return jsonify(error="Use a .ttf, .otf, .woff, or .woff2 font file."), 400

    font_data = uploaded_file.stream.read(FONT_UPLOAD_MAX_BYTES + 1)
    if not font_data:
        return jsonify(error="The selected font file is empty."), 400
    if len(font_data) > FONT_UPLOAD_MAX_BYTES:
        return jsonify(error="Font uploads must be 5 MB or smaller."), 413
    if font_data[:4] not in FONT_SIGNATURES[extension]:
        return jsonify(error="The file does not appear to be a valid font of that type."), 400

    user_dir = _user_dir(user_id)
    profile = _load_profile(user_id)
    previous_font_path = _overlay_font_path(user_id, profile)
    digest = hashlib.sha256(font_data).hexdigest()
    font_path = user_dir / f"overlay-font-{digest}{extension}"
    temporary_path = user_dir / f"overlay-font-{secrets.token_hex(8)}.tmp"
    try:
        user_dir.mkdir(parents=True, exist_ok=True)
        temporary_path.write_bytes(font_data)
        os.replace(temporary_path, font_path)
        profile.update({
            "overlay_font_name": filename,
            "overlay_font_extension": extension,
            "overlay_font_sha256": digest,
        })
        _save_profile(user_id, profile)
    except OSError as exc:
        logging.error("Could not save uploaded overlay font for account %s: %s", user_id, exc)
        for path in (temporary_path, font_path):
            if path != previous_font_path:
                try:
                    path.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    logging.error("Could not remove incomplete font upload: %s", cleanup_exc)
        return jsonify(error="The font file could not be saved."), 500

    if previous_font_path is not None and previous_font_path != font_path:
        try:
            previous_font_path.unlink(missing_ok=True)
        except OSError as exc:
            logging.warning("Could not remove previous overlay font for account %s: %s", user_id, exc)

    _get_state(user_id).update_settings({"overlay": {"font": "custom"}})
    return jsonify(ok=True, filename=filename)


@app.get("/overlay/<user_id>/<signature>")
def overlay(user_id: str, signature: str):
    if not _valid_overlay(user_id, signature):
        abort(404)
    template = (WEB_ROOT / "overlay.html").read_text(encoding="utf-8")
    rendered = template.replace("__OVERLAY_USER_ID__", user_id).replace(
        "__OVERLAY_SIGNATURE__", signature
    )
    return Response(rendered, mimetype="text/html")


@app.get("/overlay-font/<user_id>/<signature>")
def overlay_font(user_id: str, signature: str):
    if not _valid_overlay(user_id, signature):
        abort(404)
    profile = _load_profile(user_id)
    font_path = _overlay_font_path(user_id, profile)
    if font_path is None or not font_path.is_file():
        abort(404)
    extension = profile["overlay_font_extension"]
    return send_from_directory(
        font_path.parent,
        font_path.name,
        mimetype=FONT_MIME_TYPES[extension],
        max_age=31536000,
    )


@app.get("/api/overlay/<user_id>/<signature>")
def api_overlay_state(user_id: str, signature: str):
    if not _valid_overlay(user_id, signature):
        abort(404)
    return jsonify(_overlay_state(
        _get_state(user_id).snapshot(),
        _overlay_display_name(user_id),
        _overlay_font_url(user_id, signature),
    ))


@app.get("/overlay-events/<user_id>/<signature>")
def overlay_events(user_id: str, signature: str):
    if not _valid_overlay(user_id, signature):
        abort(404)
    state = _get_state(user_id)
    client: queue.Queue[str] = queue.Queue(maxsize=1)
    client.put_nowait(json.dumps(state.snapshot(), separators=(",", ":")))
    with EVENT_CLIENTS_LOCK:
        EVENT_CLIENTS.setdefault(user_id, set()).add(client)

    def stream():
        try:
            while True:
                try:
                    current_state = json.loads(client.get(timeout=15))
                    overlay_state = _overlay_state(
                        current_state,
                        _overlay_display_name(user_id),
                        _overlay_font_url(user_id, signature),
                    )
                    yield f"data: {json.dumps(overlay_state)}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        except GeneratorExit:
            raise
        finally:
            with EVENT_CLIENTS_LOCK:
                EVENT_CLIENTS.get(user_id, set()).discard(client)

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _refresh_saved_auth(user_id: str) -> dict[str, Any]:
    return _load_auth(user_id, refresh=True)


async def _restore_connections() -> None:
    if not USERS_ROOT.exists():
        return
    for user_dir in USERS_ROOT.iterdir():
        user_id = user_dir.name
        if not USER_ID_PATTERN.fullmatch(user_id):
            continue
        profile = _load_profile(user_id)
        if profile.get("connected"):
            try:
                token_data = await asyncio.to_thread(_refresh_saved_auth, user_id)
            except (RuntimeError, OSError) as exc:
                logging.error("Could not restore Twitch connection for account %s: %s", user_id, exc)
                _get_state(user_id).set_connection("Sign in with Twitch again to reconnect.")
            else:
                _get_controller(user_id).request_connect_with_tokens(
                    token_data["access_token"],
                    token_data["refresh_token"],
                    token_data.get("scopes", []),
                )
async def _broadcast_loop() -> None:
    while True:
        with STATE_LOCK:
            states = list(USER_STATES.items())
        for user_id, state in states:
            _publish_user_state(user_id, state)
        await asyncio.sleep(1)


def start_runtime() -> None:
    global LOOP, LOOP_THREAD
    if LOOP_THREAD is not None and LOOP_THREAD.is_alive():
        return
    LOOP = asyncio.new_event_loop()
    core.APP_LOOP = LOOP

    def run_loop() -> None:
        asyncio.set_event_loop(LOOP)
        LOOP.create_task(_broadcast_loop())
        LOOP.create_task(_restore_connections())
        LOOP.run_forever()

    LOOP_THREAD = threading.Thread(target=run_loop, name="savage-eventsub", daemon=True)
    LOOP_THREAD.start()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not TWITCH_CLIENT_ID or not TWITCH_CLIENT_SECRET:
        raise RuntimeError("Set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in Render environment variables.")
    if PUBLIC_BASE_URL.startswith("https://") and not os.environ.get("SECRET_KEY"):
        raise RuntimeError("Set a persistent SECRET_KEY before hosting this public app.")
    if PUBLIC_BASE_URL.startswith("https://") and not os.environ.get("TOKEN_ENCRYPTION_KEY"):
        raise RuntimeError("Set TOKEN_ENCRYPTION_KEY before hosting this public app.")
    start_runtime()
    serve(
        app,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8765")),
        threads=int(os.environ.get("WEB_THREADS", "100")),
    )


if __name__ == "__main__":
    main()
