const pageSize = 100;
const state = { category: "All", query: "", offset: 0, total: 0, categories: [], configured: false, loading: false, searchTimer: null, selectedId: null };
let mpegtsPlayer = null;
const elements = {
  categories: document.querySelector("#categories"),
  grid: document.querySelector("#grid"),
  count: document.querySelector("#result-count"),
  status: document.querySelector("#status"),
  search: document.querySelector("#search"),
  refresh: document.querySelector("#refresh-button"),
  more: document.querySelector("#load-more"),
  panel: document.querySelector("#connection-panel"),
  form: document.querySelector("#connection-form"),
  connection: document.querySelector("#connection-button"),
  closeConnection: document.querySelector("#close-connection"),
  connectionHint: document.querySelector("#connection-hint"),
  playerPanel: document.querySelector("#player-panel"),
  playerEmpty: document.querySelector("#player-empty"),
  player: document.querySelector("#video-player"),
  playerTitle: document.querySelector("#player-title"),
  playerCategory: document.querySelector("#player-category"),
  playerMessage: document.querySelector("#player-message"),
  closePlayer: document.querySelector("#close-player")
};

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) }
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function showStatus(message, isError = false) {
  elements.status.textContent = message;
  elements.status.classList.toggle("error", isError);
  elements.status.hidden = !message;
}

function setConnectionPanel(open) {
  elements.panel.hidden = !open;
  if (open) document.querySelector("#server-url").focus();
}

function makeCategoryButton(label, count) {
  const button = document.createElement("button");
  const active = state.category === label;
  button.type = "button";
  button.className = `category-row${active ? " active" : ""}`;
  button.setAttribute("aria-pressed", String(active));
  const name = document.createElement("span");
  name.className = "category-name";
  name.textContent = label;
  const total = document.createElement("span");
  total.className = "category-count";
  total.textContent = count.toLocaleString();
  button.append(name, total);
  button.addEventListener("click", () => {
    if (state.category === label) return;
    closePlayer();
    state.category = label;
    renderCategories();
    reloadItems();
  });
  return button;
}

function renderCategories() {
  const fragment = document.createDocumentFragment();
  const allCount = state.categories.reduce((sum, category) => sum + category.count, 0);
  fragment.append(makeCategoryButton("All", allCount));
  for (const category of state.categories) {
    fragment.append(makeCategoryButton(category.name, category.count));
  }
  elements.categories.replaceChildren(fragment);
}

function safeLogoUrl(value) {
  if (!value) return "";
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

function makeChannelButton(item) {
  const button = document.createElement("button");
  const selected = item.id === state.selectedId;
  button.type = "button";
  button.className = `channel-row${selected ? " selected" : ""}`;
  button.setAttribute("aria-label", `Play ${item.name || "unnamed channel"}`);
  button.setAttribute("aria-pressed", String(selected));
  button.dataset.streamId = item.id;
  button.addEventListener("click", () => playItem(item));
  const logo = document.createElement("span");
  logo.className = "channel-logo";
  const initial = document.createElement("span");
  initial.textContent = (item.name || "?").trim().slice(0, 1).toUpperCase() || "?";
  logo.append(initial);
  const logoUrl = safeLogoUrl(item.logo);
  if (logoUrl) {
    const image = document.createElement("img");
    image.src = logoUrl;
    image.alt = "";
    image.loading = "lazy";
    image.referrerPolicy = "no-referrer";
    image.addEventListener("load", () => initial.remove(), { once: true });
    image.addEventListener("error", () => image.remove(), { once: true });
    logo.append(image);
  }
  const name = document.createElement("span");
  name.className = "channel-name";
  name.textContent = item.name || "Unnamed channel";
  name.title = item.name || "Unnamed channel";
  button.append(logo, name);
  return button;
}

function playItem(item) {
  if (!Number.isInteger(item.id)) {
    showStatus("This playlist entry does not have a stream URL.", true);
    return;
  }
  state.selectedId = item.id;
  for (const channel of elements.grid.querySelectorAll(".channel-row")) {
    const selected = Number(channel.dataset.streamId) === item.id;
    channel.classList.toggle("selected", selected);
    channel.setAttribute("aria-pressed", String(selected));
  }
  elements.playerTitle.textContent = item.name || "Unnamed channel";
  elements.playerCategory.textContent = item.category || "Uncategorized";
  elements.playerMessage.textContent = "";
  stopPlayer();
  elements.playerEmpty.hidden = true;
  elements.player.hidden = false;
  elements.closePlayer.hidden = false;
  if (item.streamType === "mpegts") {
    if (!window.mpegts || !window.mpegts.isSupported()) {
      elements.playerMessage.textContent = "This browser does not support MPEG-TS playback through Media Source Extensions.";
      elements.playerPanel.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    mpegtsPlayer = window.mpegts.createPlayer(
      { type: "mpegts", isLive: true, url: new URL(`/api/stream/${item.id}`, window.location.href).href },
      {
        enableWorker: true,
        enableStashBuffer: true,
        stashInitialSize: 384 * 1024,
        liveBufferLatencyChasing: true,
        liveBufferLatencyMaxLatency: 3,
        liveBufferLatencyMinRemain: 1
      }
    );
    mpegtsPlayer.on(window.mpegts.Events.ERROR, () => {
      elements.playerMessage.textContent = "The stream could not be decoded. It may be unavailable or use an unsupported video codec.";
    });
    mpegtsPlayer.attachMediaElement(elements.player);
    mpegtsPlayer.load();
    mpegtsPlayer.play().catch(() => {
      elements.playerMessage.textContent = "Stream connected, but playback did not start. Press Play in the controls.";
    });
  } else {
    elements.player.src = `/api/stream/${item.id}`;
    elements.player.load();
    elements.player.play().catch(() => {
      elements.playerMessage.textContent = "Playback did not start automatically. Press Play in the controls.";
    });
  }
  elements.playerPanel.scrollIntoView({ behavior: "smooth", block: "start" });
}

function stopPlayer() {
  elements.player.pause();
  if (mpegtsPlayer) {
    mpegtsPlayer.pause();
    mpegtsPlayer.unload();
    mpegtsPlayer.detachMediaElement();
    mpegtsPlayer.destroy();
    mpegtsPlayer = null;
  }
  elements.player.removeAttribute("src");
  elements.player.hidden = true;
  elements.player.load();
}

function closePlayer() {
  stopPlayer();
  elements.playerMessage.textContent = "";
  elements.playerTitle.textContent = "Select a channel";
  elements.playerCategory.textContent = "Choose a channel from the middle pane.";
  elements.playerEmpty.hidden = false;
  elements.closePlayer.hidden = true;
  state.selectedId = null;
  for (const channel of elements.grid.querySelectorAll(".channel-row")) {
    channel.classList.remove("selected");
    channel.setAttribute("aria-pressed", "false");
  }
}

function updateCount() {
  const shown = elements.grid.childElementCount;
  elements.count.textContent = `${state.total.toLocaleString()}${shown ? ` · ${shown.toLocaleString()} loaded` : ""}`;
}

async function loadPage(append = false) {
  if (state.loading) return;
  state.loading = true;
  elements.more.disabled = true;
  if (!append) {
    state.offset = 0;
    elements.grid.replaceChildren();
    elements.count.textContent = "Loading channels…";
  }
  try {
    const params = new URLSearchParams({
      offset: String(state.offset),
      limit: String(pageSize),
      category: state.category,
      q: state.query
    });
    const result = await api(`/api/items?${params}`);
    state.total = result.total;
    const fragment = document.createDocumentFragment();
    for (const item of result.items) fragment.append(makeChannelButton(item));
    elements.grid.append(fragment);
    state.offset += result.items.length;
    elements.more.hidden = state.offset >= state.total;
    updateCount();
    if (state.total === 0) showStatus(state.configured ? "No channels match this filter." : "Connect to your Xtream server to load a playlist.");
    else showStatus("");
  } catch (error) {
    showStatus(error.message, true);
    if (!append) elements.count.textContent = "Playlist unavailable";
  } finally {
    state.loading = false;
    elements.more.disabled = false;
  }
}

async function reloadItems() {
  await loadPage(false);
  renderCategories();
}

async function loadState() {
  try {
    const result = await api("/api/state");
    state.configured = result.configured;
    state.categories = result.categories;
    renderCategories();
    if (!state.configured) {
      setConnectionPanel(true);
      elements.connectionHint.textContent = "Enter all three details to save this connection.";
    } else {
      setConnectionPanel(false);
      if (!result.hasCache) {
        showStatus("Loading playlist from your server…");
        try {
          await api("/api/refresh", { method: "POST", body: "{}" });
          const updated = await api("/api/state");
          state.categories = updated.categories;
          renderCategories();
          result.error = updated.error;
          result.hasCache = updated.hasCache;
        } catch (error) {
          result.error = error.message;
        }
      }
    }
    await loadPage(false);
    if (result.error) showStatus(`${result.error}${result.hasCache ? " Showing the last cached playlist." : ""}`, true);
  } catch (error) {
    showStatus(error.message, true);
  }
}

elements.search.addEventListener("input", () => {
  state.query = elements.search.value.trim();
  clearTimeout(state.searchTimer);
  state.searchTimer = setTimeout(() => loadPage(false), 250);
});

elements.refresh.addEventListener("click", async () => {
  if (!state.configured) {
    setConnectionPanel(true);
    showStatus("Enter your connection details before refreshing.");
    return;
  }
  elements.refresh.disabled = true;
  elements.refresh.innerHTML = "<span aria-hidden=\"true\">↻</span> Refreshing…";
  showStatus("Fetching playlist from your server…");
  try {
    const result = await api("/api/refresh", { method: "POST", body: "{}" });
    const current = await api("/api/state");
    state.categories = current.categories;
    renderCategories();
    await loadPage(false);
    showStatus(`Playlist refreshed · ${result.total.toLocaleString()} channels`);
  } catch (error) {
    showStatus(`${error.message}${state.total ? " Showing the last cached playlist." : ""}`, true);
  } finally {
    elements.refresh.disabled = false;
    elements.refresh.innerHTML = "<span aria-hidden=\"true\">↻</span> Refresh";
  }
});

elements.connection.addEventListener("click", () => {
  setConnectionPanel(elements.panel.hidden);
  elements.connectionHint.textContent = state.configured
    ? "Enter all three details to replace the saved connection."
    : "Enter all three details to save this connection.";
});
elements.closeConnection.addEventListener("click", () => {
  if (state.configured) setConnectionPanel(false);
});
elements.more.addEventListener("click", () => loadPage(true));
elements.closePlayer.addEventListener("click", closePlayer);
elements.player.addEventListener("error", () => {
  if (elements.player.hidden) return;
  elements.playerMessage.textContent = "This browser could not play the selected stream or its video codec. Try another channel or a browser with support for this format.";
});
elements.form.addEventListener("submit", async event => {
  event.preventDefault();
  const submit = elements.form.querySelector("button[type=submit]");
  submit.disabled = true;
  showStatus("Saving connection…");
  const credentials = {
    url: document.querySelector("#server-url").value.trim(),
    username: document.querySelector("#username").value.trim(),
    password: document.querySelector("#password").value
  };
  try {
    await api("/api/credentials", { method: "POST", body: JSON.stringify(credentials) });
    state.configured = true;
    setConnectionPanel(false);
    const result = await api("/api/refresh", { method: "POST", body: "{}" });
    const current = await api("/api/state");
    state.categories = current.categories;
    renderCategories();
    await loadPage(false);
    showStatus(`Playlist loaded · ${result.total.toLocaleString()} channels`);
    elements.form.reset();
  } catch (error) {
    showStatus(error.message, true);
    if (!state.configured) setConnectionPanel(true);
  } finally {
    submit.disabled = false;
  }
});

loadState();
