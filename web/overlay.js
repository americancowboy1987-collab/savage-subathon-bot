const timerElement = document.getElementById("overlay-timer");
const statusElement = document.getElementById("overlay-status");
const progressElement = document.getElementById("overlay-progress");
const alertElement = document.getElementById("overlay-alert");
let latestState;
let displayedAlertTime = 0;

function formatTime(seconds) {
  const total = Math.max(0, Math.floor(seconds || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  return [hours, minutes, secs].map((part) => String(part).padStart(2, "0")).join(":");
}

function render(state) {
  latestState = state;
  timerElement.textContent = formatTime(state.timer.remaining_seconds);
  statusElement.textContent = state.timer.running ? "SUBATHON RUNNING" : "TIMER PAUSED";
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

const { userId, overlaySignature } = document.body.dataset;
const overlayPath = `/overlay-events/${encodeURIComponent(userId)}/${encodeURIComponent(overlaySignature)}`;
const statePath = `/api/overlay/${encodeURIComponent(userId)}/${encodeURIComponent(overlaySignature)}`;
const stream = new EventSource(overlayPath);
stream.onmessage = (event) => {
  try { render(JSON.parse(event.data)); } catch (error) { console.error("Bad state update", error); }
};
stream.onerror = () => { statusElement.textContent = "RECONNECTING TO CONTROL ROOM"; };
fetch(statePath, { cache: "no-store" }).then((response) => response.json()).then(render);
