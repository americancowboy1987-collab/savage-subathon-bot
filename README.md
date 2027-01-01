# Savage Subathon

Savage Subathon is a Twitch subathon timer with an OBS browser overlay. The public version gives every Twitch account its own dashboard, timer, rules, event feed, and signed overlay URL.

## Public Render deployment

The public app is `public_app.py`; it uses Twitch sign-in, stores each account's data separately, encrypts Twitch tokens at rest, and requires a CSRF token for dashboard actions. `render.yaml` configures a paid Render web service and persistent disk. Do not expose the local-only `app.py` server to the public internet.

1. Register `savagesubathonbot.com` with a domain registrar. A registry lookup returned no registration record, but confirm availability and price with the registrar before purchasing.
2. Put this project in a GitHub repository and create a Render Blueprint from that repository using `render.yaml`. The service gets a temporary `onrender.com` address first.
3. In the Render service's environment, set `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET` from a Twitch Developer application. Set `TOKEN_ENCRYPTION_KEY` to a new key generated with:

   ```powershell
   py -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   Keep this key private and backed up. Losing it makes saved Twitch authorizations unreadable. Render generates `SECRET_KEY` for the session cookies.
4. In the Twitch Developer application, add `<PUBLIC_BASE_URL>/auth/twitch/callback` as an OAuth redirect URL. The Render Blueprint starts with `https://savage-subathon.onrender.com` for `PUBLIC_BASE_URL`; update the redirect URL if Render assigns a different service URL.
5. After the Render service is running, add `savagesubathonbot.com` as a custom domain in Render. Follow Render's displayed DNS instructions at the registrar; then set `PUBLIC_BASE_URL` to `https://savagesubathonbot.com` and `TWITCH_REDIRECT_URI` to `https://savagesubathonbot.com/auth/twitch/callback` in Render and update the Twitch provider console.

The broadcaster and channel moderators can enter `!subpause` or `!subresume` in Twitch chat. Only the broadcaster can use `!addtime <minutes>`, which accepts whole minutes from 1 to 1440. Other chatters' commands are ignored. Twitch sign-in requests the `user:read:chat` permission, so existing Twitch users may need to reconnect and approve it. Starting time is set with separate hours, minutes, and seconds fields; event increments remain in minutes, and all values are converted to seconds internally.

The public service does not go live until someone publishes the code to a Git provider, configures the Twitch credentials and encryption key in Render, and completes the DNS setup. No hosting or domain purchase is performed by this project. The Render service and persistent disk have ongoing costs; check Render's current pricing before creating them.

This initial Render setup is a single service instance with a persistent disk. Keep it to one instance; the disk and in-memory EventSub connections are not configured for multi-instance scaling.

## Local Windows app

The original local-only Twitch dashboard remains available in `app.py`.

1. Create a Twitch Developer application and add `http://localhost:17563` as a callback URL.
2. Copy `.env.example` to `.env` and enter the Twitch app's client ID and secret.
3. Install dependencies and start the local app:

   ```powershell
   py -m pip install -r requirements.txt
   py app.py
   ```

4. Open `http://127.0.0.1:8765` and connect the broadcaster account.

For OBS with the local app, add a Browser source with `http://127.0.0.1:8765/overlay`. Keep the app running while using the overlay.
The local app supports moderator and broadcaster `!subpause`/`!subresume` commands and broadcaster-only `!addtime <minutes>` in Twitch chat.

## Timer behavior

- Start, pause, reset, and manually add time from the dashboard.
- Configure the starting timer with exact hours, minutes, and seconds, and set time added for each supported Twitch event in minutes. Tier 1, Tier 2, and Tier 3 subscription events, including gifted subscriptions, have separate increments.
- Optionally double selected Twitch event types while a Hype Train is active. Choose whether follows, each subscription tier, each gifted-subscription tier, Bits, and raids receive 2× time. The bot detects Hype Trains automatically; reconnect Twitch once after updating to grant the required `channel:read:hype_train` permission.
- In the public dashboard, customize the OBS overlay accent color, font, and text size (including the paused status and alerts), enable a vertical top-to-bottom text gradient or text outline, or upload one custom TTF, OTF, WOFF, or WOFF2 font file up to 5 MB per Twitch account.
- Follow time is awarded once per Twitch user ID and remembered across restarts. Twitch follow history from before this tracking is enabled cannot be identified retroactively.
- Tier 1, Tier 2, and Tier 3 subscriptions are labeled separately; gifted subscriptions are counted from Twitch gift events and attributed to the gifter when Twitch provides a name.
- Bits add time proportionally to the configured Bits-to-minutes rate, including amounts below one configured unit; fractional seconds are rounded to the nearest second, with positive rewards having a one-second minimum.
- Raids add time per viewer up to the configured per-raid cap, both entered in minutes.
- When the subathon timer is paused, follows, subscriptions, gifted subscriptions, Bits, and raids wait in a persistent dashboard queue until approved or discarded. Approval adds time to the saved remaining time without starting the timer. The dashboard can approve events individually or all at once; stream status does not affect event queuing.
- The Activity feed has a manual Clear feed button. Clearing it does not remove pending approval events.
- A new event starts counting only after the timer is manually started.
