const timerElement = document.getElementById("overlay-timer");
const statusElement = document.getElementById("overlay-status");
const progressElement = document.getElementById("overlay-progress");
const alertElement = document.getElementById("overlay-alert");
const overlayElement = document.querySelector(".overlay");
let latestState;
let displayedAlertTime = 0;
let loadedCustomFontUrl = "";

function formatTime(seconds) {
  const total = Math.max(0, Math.floor(seconds || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  return [hours, minutes, secs].map((part) => String(part).padStart(2, "0")).join(":");
}

function render(state) {
  latestState = state;
  const appearance = state.settings.overlay;
  let font = overlayFontStacks[appearance.font] || overlayFontStacks.Impact;
  if (appearance.font === "custom" && state.custom_font_url) {
    font = `"SavageOverlayUploaded", ${overlayFontStacks.Impact}`;
    if (loadedCustomFontUrl !== state.custom_font_url) {
      loadedCustomFontUrl = state.custom_font_url;
      new FontFace(
        "SavageOverlayUploaded",
        `url("${state.custom_font_url}")`,
      ).load().then((fontFace) => {
        document.fonts.add(fontFace);
      }).catch((error) => {
        console.error("Could not load uploaded overlay font", error);
      });
    }
  }
  overlayElement.style.setProperty("--overlay-color", appearance.color);
  overlayElement.style.setProperty("--overlay-font", font);
  const fontScale = appearance.font_size_percent / 100;
  overlayElement.style.setProperty(
    "--overlay-timer-font-size",
    `clamp(${68 * fontScale}px, ${14 * fontScale}vw, ${106 * fontScale}px)`,
  );
  overlayElement.style.setProperty("--overlay-status-font-size", `${9 * fontScale}px`);
  overlayElement.style.setProperty("--overlay-alert-font-size", `${12 * fontScale}px`);
  overlayElement.style.setProperty("--overlay-gradient-top", appearance.gradient_top_color);
  overlayElement.style.setProperty("--overlay-gradient-bottom", appearance.gradient_bottom_color);
  overlayElement.style.setProperty("--overlay-outline-color", appearance.outline_color);
  overlayElement.style.setProperty("--overlay-outline-width", `${appearance.outline_width}px`);
  overlayElement.classList.toggle("text-gradient", appearance.gradient_enabled === true);
  overlayElement.classList.toggle("text-outline", appearance.outline_enabled === true);
  timerElement.textContent = formatTime(state.timer.remaining_seconds);
  statusElement.textContent = state.timer.running
    ? `${state.streamer_name || "Streamer"} is on the clock`
    : "Timer paused";
  const start = Math.max(1, state.settings.start_seconds);
  progressElement.style.width = `${Math.min(100, (state.timer.remaining_seconds / start) * 100)}%`;
  const event = state.latest_events?.[0];
  if (event && event.created_at > displayedAlertTime) {
    displayedAlertTime = event.created_at;
    alertElement.textContent = `${event.user} · ${event.label} · +${formatTime(event.seconds_added)}`;
    window.setTimeout(() => {
      if (displayedAlertTime === event.created_at) alertElement.textContent = "";
    }, 8000);
  }
}

const overlayFontStacks = {
  Impact: 'Impact, "Arial Narrow", sans-serif',
  Arial: "Arial, sans-serif",
  Georgia: "Georgia, serif",
  Verdana: "Verdana, sans-serif",
  "Courier New": '"Courier New", monospace',
};

const { userId, overlaySignature } = document.body.dataset;
const overlayPath = `/overlay-events/${encodeURIComponent(userId)}/${encodeURIComponent(overlaySignature)}`;
const statePath = `/api/overlay/${encodeURIComponent(userId)}/${encodeURIComponent(overlaySignature)}`;
const stream = new EventSource(overlayPath);
stream.onmessage = (event) => {
  try { render(JSON.parse(event.data)); } catch (error) { console.error("Bad state update", error); }
};
stream.onerror = () => { statusElement.textContent = "RECONNECTING TO CONTROL ROOM"; };
fetch(statePath, { cache: "no-store" }).then((response) => response.json()).then(render);
