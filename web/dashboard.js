const formatTime = (seconds) => {
  const total = Math.max(0, Math.floor(seconds || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  return [hours, minutes, secs].map((part) => String(part).padStart(2, "0")).join(":");
};

const byId = (id) => document.getElementById(id);
const hypeTrainEventFields = {
  follows: "hype_train_2x_follows",
  subscriptions: "hype_train_2x_subscriptions",
  tier2_subscriptions: "hype_train_2x_tier2_subscriptions",
  tier3_subscriptions: "hype_train_2x_tier3_subscriptions",
  gift_subscriptions: "hype_train_2x_gift_subscriptions",
  tier2_gift_subscriptions: "hype_train_2x_tier2_gift_subscriptions",
  tier3_gift_subscriptions: "hype_train_2x_tier3_gift_subscriptions",
  bits: "hype_train_2x_bits",
  raids: "hype_train_2x_raids",
};
const overlayFontStacks = {
  Impact: 'Impact, "Arial Narrow", sans-serif',
  Arial: "Arial, sans-serif",
  Georgia: "Georgia, serif",
  Verdana: "Verdana, sans-serif",
  "Courier New": '"Courier New", monospace',
};
const timeIncrementFields = new Set([
  "follow_seconds",
  "subscription_seconds",
  "tier2_subscription_seconds",
  "tier3_subscription_seconds",
  "gift_subscription_seconds",
  "tier2_gift_subscription_seconds",
  "tier3_gift_subscription_seconds",
  "bits_seconds_per_unit",
  "raid_seconds_per_viewer",
  "raid_max_seconds",
]);
let toastTimer;
let currentSettingsSignature;
let csrfToken = "";
let supportsCustomFonts = false;
let customFontName = "";
let streamerDisplayName = "";

function showToast(message) {
  const toast = byId("toast");
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 2800);
}

async function post(path, body = {}) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken },
    body: JSON.stringify(body),
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Request failed.");
  return payload;
}

function renderConnection(connection) {
  const pill = byId("connection-pill");
  const connected = Boolean(connection.connected);
  pill.textContent = connected ? "TWITCH CONNECTED" : "TWITCH DISCONNECTED";
  pill.className = `pill ${connected ? "online" : "offline"}`;
  byId("connection-title").textContent = connection.username ? `@${connection.username}` : connection.status;
  byId("connection-detail").textContent = connection.status;
  byId("connect-button").classList.toggle("hidden", connected);
  byId("disconnect-button").classList.toggle("hidden", !connected);
  const list = byId("subscription-list");
  list.replaceChildren();
  for (const name of connection.subscriptions || []) {
    const item = document.createElement("li");
    item.textContent = name;
    list.append(item);
  }
  const warning = byId("connection-warning");
  const warnings = connection.warnings || [];
  warning.textContent = warnings.join(" · ");
  warning.classList.toggle("hidden", warnings.length === 0);
  const needsChatPermission = warnings.some((item) => item.includes("broadcaster chat commands"));
  const needsHypeTrainPermission = warnings.some((item) => item.includes("Hype Train EventSub"));
  byId("connect-button").classList.toggle(
    "hidden",
    connected && !needsChatPermission && !needsHypeTrainPermission,
  );
}

function renderTimer(timer, settings) {
  byId("timer-display").textContent = formatTime(timer.remaining_seconds);
  byId("timer-state").textContent = timer.running ? "RUNNING" : "PAUSED";
  byId("timer-state").className = `pill ${timer.running ? "online" : ""}`;
  const form = byId("settings-form");
  const signature = JSON.stringify(settings);
  if (settings && signature !== currentSettingsSignature) {
    currentSettingsSignature = signature;
    form.elements.start_hours.value = Math.floor(settings.start_seconds / 3600);
    form.elements.start_minutes.value = Math.floor((settings.start_seconds % 3600) / 60);
    form.elements.start_seconds.value = settings.start_seconds % 60;
    for (const [name, enabled] of Object.entries(settings.events)) {
      form.elements[name].checked = enabled;
    }
    for (const [name, value] of Object.entries(settings.increments)) {
      form.elements[name].value = timeIncrementFields.has(name)
        ? Number((value / 60).toFixed(4))
        : value;
    }
    form.elements.overlay_color.value = settings.overlay.color;
    form.elements.overlay_font.value = settings.overlay.font;
    form.elements.overlay_font_size_percent.value = settings.overlay.font_size_percent;
    form.elements.overlay_gradient_enabled.checked = settings.overlay.gradient_enabled;
    form.elements.overlay_gradient_top_color.value = settings.overlay.gradient_top_color;
    form.elements.overlay_gradient_bottom_color.value = settings.overlay.gradient_bottom_color;
    form.elements.overlay_outline_enabled.checked = settings.overlay.outline_enabled;
    form.elements.overlay_outline_color.value = settings.overlay.outline_color;
    form.elements.overlay_outline_width.value = settings.overlay.outline_width;
    byId("overlay-gradient-controls").classList.toggle(
      "hidden",
      !settings.overlay.gradient_enabled,
    );
    byId("overlay-outline-controls").classList.toggle(
      "hidden",
      !settings.overlay.outline_enabled,
    );
    form.elements.hype_train_2x_enabled.checked = settings.hype_train_2x_enabled;
    for (const [eventType, fieldName] of Object.entries(hypeTrainEventFields)) {
      form.elements[fieldName].checked = settings.hype_train_2x_events[eventType];
    }
    byId("hype-train-event-options").classList.toggle(
      "hidden",
      !settings.hype_train_2x_enabled,
    );
  }
}

function renderEvents(events) {
  const list = byId("event-list");
  byId("clear-events-button").disabled = events.length === 0;
  list.replaceChildren();
  if (!events.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "No events yet. Connect your channel to start listening.";
    list.append(empty);
    return;
  }
  const icons = {
    "New follower": "🐾",
    "New subscription": "⭐",
    "Tier 1 subscription": "⭐",
    "Tier 2 subscription": "🌟",
    "Tier 3 subscription": "💎",
    "Manual time added": "⏱️",
  };
  for (const event of events) {
    const row = document.createElement("div");
    row.className = "event-item";
    const icon = document.createElement("span");
    icon.className = "event-icon";
    icon.textContent = icons[event.label] || (event.label.includes("Raid") ? "🚀" : event.label.includes("Bits") ? "💜" : "🎁");
    const copy = document.createElement("span");
    const label = document.createElement("strong");
    label.textContent = `${event.user || "Savage"} · ${event.label}`;
    const timestamp = document.createElement("small");
    timestamp.textContent = new Date(event.created_at * 1000).toLocaleTimeString();
    copy.append(label, timestamp);
    const added = document.createElement("span");
    added.className = "event-added";
    added.textContent = `+${formatTime(event.seconds_added)}`;
    row.append(icon, copy, added);
    list.append(row);
  }
}

function renderPendingEvents(events) {
  const panel = byId("pending-event-panel");
  const list = byId("pending-event-list");
  panel.classList.toggle("hidden", events.length === 0);
  byId("pending-event-count").textContent = `(${events.length})`;
  byId("approve-all-pending").disabled = events.length === 0;
  list.replaceChildren();
  for (const event of events) {
    const row = document.createElement("div");
    row.className = "pending-event-item";
    const copy = document.createElement("span");
    copy.className = "pending-event-copy";
    const label = document.createElement("strong");
    label.textContent = `${event.user || "Viewer"} · ${event.label}`;
    const details = document.createElement("small");
    details.textContent = `${new Date(event.created_at * 1000).toLocaleString()} · +${formatTime(event.seconds_added)}`;
    copy.append(label, details);
    const actions = document.createElement("span");
    actions.className = "pending-event-actions";
    const approve = document.createElement("button");
    approve.className = "button button-primary";
    approve.type = "button";
    approve.dataset.eventAction = "approve";
    approve.dataset.eventId = event.id;
    approve.textContent = "Approve";
    const discard = document.createElement("button");
    discard.className = "button button-quiet";
    discard.type = "button";
    discard.dataset.eventAction = "discard";
    discard.dataset.eventId = event.id;
    discard.textContent = "Discard";
    actions.append(approve, discard);
    row.append(copy, actions);
    list.append(row);
  }
}

function render(state) {
  csrfToken = state.csrf_token || csrfToken;
  if (state.features) {
    supportsCustomFonts = state.features.custom_fonts === true;
  }
  if (state.profile && typeof state.profile.overlay_font_name === "string") {
    customFontName = state.profile.overlay_font_name;
  }
  byId("custom-font-controls").classList.toggle("hidden", !supportsCustomFonts);
  const customFontOption = byId("custom-font-option");
  customFontOption.disabled = !customFontName;
  customFontOption.textContent = customFontName
    ? `Uploaded: ${customFontName}`
    : "Upload a font first";
  renderConnection(state.connection);
  renderTimer(state.timer, state.settings);
  renderEvents(state.latest_events || []);
  renderPendingEvents(state.pending_events || []);
  const hypeTrainEventsSelected = Object.values(
    state.settings.hype_train_2x_events,
  ).some(Boolean);
  byId("hype-train-status").textContent = state.hype_train_active
    ? state.settings.hype_train_2x_enabled
      ? hypeTrainEventsSelected
        ? "Hype Train active — selected event types add 2× time."
        : "Hype Train active — no event types are selected for 2×."
      : "Hype Train detected — the 2× setting is turned off."
    : "No Hype Train is active. Selected event time is normal.";
  if (state.profile) {
      const profileName = state.profile.display_name || state.profile.login;
      if (typeof profileName === "string" && profileName.trim()) {
        streamerDisplayName = profileName.trim();
      }
  }
  if (!streamerDisplayName && typeof state.connection?.username === "string") {
      streamerDisplayName = state.connection.username.trim();
  }
  byId("streamer-heading-name").textContent = streamerDisplayName || "Savage";
  if (state.profile) {
    byId("connection-title").textContent = `@${state.profile.display_name || state.profile.login}`;
  }
  if (state.overlay_url) {
    byId("overlay-link").href = state.overlay_url;
    byId("overlay-url").textContent = state.overlay_url;
  }
}

async function refresh() {
  const response = await fetch("/api/state", { cache: "no-store" });
  if (!response.ok) throw new Error("Could not load app state.");
  render(await response.json());
}

function valueAsInt(form, name) {
  const value = Number(form.elements[name].value);
  if (!Number.isInteger(value)) throw new Error(`${name.replaceAll("_", " ")} must be a whole number.`);
  return value;
}

function valueAsSeconds(form, name) {
  const minutes = Number(form.elements[name].value);
  if (!Number.isFinite(minutes) || minutes < 0 || minutes > 1440) {
    throw new Error(`${name.replaceAll("_", " ")} must be between 0 and 1440 minutes.`);
  }
  return Math.round(minutes * 60);
}

function valueAsStartSeconds(form) {
  const hours = valueAsInt(form, "start_hours");
  const minutes = valueAsInt(form, "start_minutes");
  const seconds = valueAsInt(form, "start_seconds");
  if (
    hours < 0 ||
    hours > 24 ||
    minutes < 0 ||
    minutes > 59 ||
    seconds < 0 ||
    seconds > 59
  ) {
    throw new Error("Starting time fields must use 0–24 hours and 0–59 minutes and seconds.");
  }
  const totalSeconds = hours * 3600 + minutes * 60 + seconds;
  if (totalSeconds < 60 || totalSeconds > 24 * 3600) {
    throw new Error("Starting time must be between 1 minute and 24 hours.");
  }
  return totalSeconds;
}

byId("connect-button").addEventListener("click", async () => {
  window.location.assign("/auth/twitch");
});

byId("disconnect-button").addEventListener("click", async () => {
  try {
    await post("/api/disconnect");
    showToast("Twitch disconnected.");
  } catch (error) {
    showToast(error.message);
  }
});

byId("upload-font-button").addEventListener("click", async () => {
  const file = byId("custom-font-file").files[0];
  if (!file) {
    showToast("Choose a font file first.");
    return;
  }
  const formData = new FormData();
  formData.append("font", file);
  try {
    const response = await fetch("/api/overlay/font", {
      method: "POST",
      headers: { "X-CSRF-Token": csrfToken },
      body: formData,
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "Font upload failed.");
    byId("custom-font-file").value = "";
    byId("custom-font-message").textContent = `${payload.filename} uploaded and applied.`;
    currentSettingsSignature = null;
    await refresh();
  } catch (error) {
    byId("custom-font-message").textContent = error.message;
    showToast(error.message);
  }
});

byId("logout-button").addEventListener("click", async () => {
  try {
    const response = await fetch("/logout", {
      method: "POST",
      headers: { "X-CSRF-Token": csrfToken },
    });
    if (!response.ok) throw new Error("Could not sign out.");
    window.location.assign("/login");
  } catch (error) {
    showToast(error.message);
  }
});

byId("start-button").addEventListener("click", async () => {
  try {
    await post("/api/timer/start");
    await refresh();
  } catch (error) { showToast(error.message); }
});
byId("pause-button").addEventListener("click", async () => {
  try {
    await post("/api/timer/pause");
    await refresh();
  } catch (error) { showToast(error.message); }
});
byId("reset-button").addEventListener("click", async () => {
  try {
    await post("/api/timer/reset");
    await refresh();
  } catch (error) { showToast(error.message); }
});
byId("add-time-button").addEventListener("click", async () => {
  try {
    const minutes = Number(byId("manual-minutes").value);
    if (!Number.isInteger(minutes) || minutes < 1 || minutes > 1440) {
      throw new Error("Choose a whole number of minutes from 1 to 1440.");
    }
    await post("/api/timer/add", { seconds: minutes * 60 });
    await refresh();
    showToast(`${minutes} minute(s) added.`);
  } catch (error) {
    showToast(error.message);
  }
});

byId("clear-events-button").addEventListener("click", async () => {
  try {
    const result = await post("/api/events/clear");
    await refresh();
    showToast(result.cleared ? "Activity feed cleared." : "Activity feed is already empty.");
  } catch (error) {
    showToast(error.message);
  }
});

byId("approve-all-pending").addEventListener("click", async () => {
  try {
    const result = await post("/api/pending-events/approve-all");
    await refresh();
    showToast(`${result.approved} pending event(s) approved.`);
  } catch (error) {
    showToast(error.message);
  }
});

byId("pending-event-list").addEventListener("click", async (event) => {
  if (!(event.target instanceof Element)) return;
  const button = event.target.closest("button[data-event-action]");
  if (!button) return;
  const action = button.dataset.eventAction;
  const eventId = encodeURIComponent(button.dataset.eventId);
  try {
    await post(`/api/pending-events/${eventId}/${action}`);
    await refresh();
    showToast(action === "approve" ? "Event approved and time added." : "Event discarded.");
  } catch (error) {
    showToast(error.message);
  }
});

byId("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const message = byId("settings-message");
  try {
    const events = {};
    for (const name of [
      "follows",
      "subscriptions",
      "tier2_subscriptions",
      "tier3_subscriptions",
      "gift_subscriptions",
      "tier2_gift_subscriptions",
      "tier3_gift_subscriptions",
      "bits",
      "raids",
    ]) {
      events[name] = form.elements[name].checked;
    }
    const hypeTrainEvents = {};
    for (const [eventType, fieldName] of Object.entries(hypeTrainEventFields)) {
      hypeTrainEvents[eventType] = form.elements[fieldName].checked;
    }
    const increments = {};
    for (const name of [
      "follow_seconds",
      "subscription_seconds",
      "tier2_subscription_seconds",
      "tier3_subscription_seconds",
      "gift_subscription_seconds",
      "tier2_gift_subscription_seconds",
      "tier3_gift_subscription_seconds",
      "raid_seconds_per_viewer",
      "raid_max_seconds",
      "bits_seconds_per_unit",
    ]) increments[name] = valueAsSeconds(form, name);
    increments.bits_per_unit = valueAsInt(form, "bits_per_unit");
    await post("/api/settings", {
      start_seconds: valueAsStartSeconds(form),
      events,
      increments,
      hype_train_2x_enabled: form.elements.hype_train_2x_enabled.checked,
      hype_train_2x_events: hypeTrainEvents,
      overlay: {
        color: form.elements.overlay_color.value,
        font: form.elements.overlay_font.value,
        font_size_percent: valueAsInt(form, "overlay_font_size_percent"),
        gradient_enabled: form.elements.overlay_gradient_enabled.checked,
        gradient_top_color: form.elements.overlay_gradient_top_color.value,
        gradient_bottom_color: form.elements.overlay_gradient_bottom_color.value,
        outline_enabled: form.elements.overlay_outline_enabled.checked,
        outline_color: form.elements.overlay_outline_color.value,
        outline_width: valueAsInt(form, "overlay_outline_width"),
      },
    });
    currentSettingsSignature = null;
    message.textContent = "Rules saved.";
    showToast("Subathon rules saved.");
    await refresh();
  } catch (error) {
    message.textContent = error.message;
    showToast(error.message);
  }
});

byId("settings-form").elements.overlay_gradient_enabled.addEventListener("change", (event) => {
  byId("overlay-gradient-controls").classList.toggle("hidden", !event.currentTarget.checked);
});
byId("settings-form").elements.overlay_outline_enabled.addEventListener("change", (event) => {
  byId("overlay-outline-controls").classList.toggle("hidden", !event.currentTarget.checked);
});
byId("settings-form").elements.hype_train_2x_enabled.addEventListener("change", (event) => {
  byId("hype-train-event-options").classList.toggle("hidden", !event.currentTarget.checked);
});

const stream = new EventSource("/events");
stream.onmessage = (event) => {
  try { render(JSON.parse(event.data)); } catch (error) { console.error("Bad state update", error); }
};
stream.onerror = () => byId("connection-detail").textContent = "Reconnecting to Savage Subathon…";
refresh().catch((error) => showToast(error.message));
