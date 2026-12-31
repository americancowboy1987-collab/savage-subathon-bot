# Savage Subathon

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
