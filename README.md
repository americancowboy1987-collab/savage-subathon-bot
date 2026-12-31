# Savage Subathon

Savage Subathon is a Twitch subathon timer with real-time EventSub alerts and an OBS browser overlay. The public version gives every Twitch account its own dashboard, timer, rules, event feed, and signed overlay URL. YouTube is not included.

## Public Render deployment

The public app is `public_app.py`; it uses Twitch sign-in, stores each account's data separately, encrypts Twitch tokens at rest, and requires a CSRF token for dashboard actions. `render.yaml` configures a paid Render web service and persistent disk. Do not expose the local-only `app.py` server to the public internet.

1. Register `savagesubathonbot.com` with a domain registrar. A registry lookup returned no registration record, but confirm availability and price with the registrar before purchasing.
2. Put this project in a GitHub repository and create a Render Blueprint from that repository using `render.yaml`. The service gets a temporary `onrender.com` address first.
3. In the Render service's environment, set `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET` from a Twitch Developer application. Set `TOKEN_ENCRYPTION_KEY` to a new key generated with:

   ```powershell
   py -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   Keep this key private and backed up. Losing it makes saved Twitch authorizations unreadable. Render generates `SECRET_KEY` for the session cookies.
4. In the Twitch Developer application, add the exact callback URL configured in Render: `<PUBLIC_BASE_URL>/auth/twitch/callback`. The Render Blueprint starts with `https://savage-subathon.onrender.com/auth/twitch/callback`; update it if Render assigns a different service URL.
5. After the Render service is running, add `savagesubathonbot.com` as a custom domain in Render. Follow Render's displayed DNS instructions at the registrar; then set `PUBLIC_BASE_URL` to `https://savagesubathonbot.com` and `TWITCH_REDIRECT_URI` to `https://savagesubathonbot.com/auth/twitch/callback` in Render and in the Twitch Developer application.

The public service does not go live until someone publishes the code to a Git provider, configures the Twitch credentials and encryption key in Render, and completes the DNS setup. No hosting or domain purchase is performed by this project. The Render service and persistent disk have ongoing costs; check Render's current pricing before creating them.

This initial Render setup is a single service instance with a persistent disk. Keep it to one instance; the disk and in-memory EventSub connections are not configured for multi-instance scaling.

## Local Windows app

The original local-only dashboard remains available in `app.py`.

1. Create a Twitch Developer application and add `http://localhost:17563` as a callback URL.
2. Copy `.env.example` to `.env` and enter the Twitch app's client ID and secret.
3. Install dependencies and start the local app:

   ```powershell
   py -m pip install -r requirements.txt
   py app.py
   ```

4. Open `http://127.0.0.1:8765` and connect the broadcaster account.

For OBS with the local app, add a Browser source with `http://127.0.0.1:8765/overlay`. Keep the app running while using the overlay.

## Timer behavior

- Start, pause, reset, and manually add time from the dashboard.
- Configure the starting timer and time added for each supported event.
- Bits add time in configured units (default: 60 seconds per 100 Bits).
- Raids add time per viewer up to the configured per-raid cap.
- Events received while paused add to the saved remaining time but do not start the timer.
- A new event starts counting only after the timer is manually started.
