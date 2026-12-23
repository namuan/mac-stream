const pageSize = 100;
const state = { category: "All", categoryParent: "", categoryRoot: "", expandedCategoryParents: new Set(), query: "", categoryQuery: "", sort: "playlist", contentView: "channels", seriesKey: "", offset: 0, total: 0, categories: [], favorites: [], recentlyPlayed: [], downloads: [], configured: false, maxConnections: 1, downloadLimitGb: 20, loading: false, reloadPending: false, pendingFocusId: null, searchTimer: null, selectedId: null, selectedItem: null };
let mpegtsPlayer = null;
let playbackGeneration = 0;
let playbackSessionId = null;
const playbackClientId = window.crypto?.randomUUID ? window.crypto.randomUUID().replaceAll("-", "") : Array.from({ length: 32 }, () => Math.floor(Math.random() * 16).toString(16)).join("");
let recordingInfo = { status: "idle", channel: "", elapsed: 0, filePath: "", error: "" };
let recordingPollTimer = null;
let downloadsPollTimer = null;
let recentPlayQueue = Promise.resolve();
let randomPlayback = { active: false, triedIds: new Set(), currentId: null, timer: null, requesting: false };
let randomPlaybackGeneration = 0;
let lastPlaybackDiagnosticAt = 0;
let lastPlaybackStats = {};
let playbackRecovery = { attempts: 0, timer: null, generation: 0 };
let playbackStallTimer = null;
let statusDismissTimer = null;
let statusGeneration = 0;
let liveBufferTimer = null;
let liveBufferInfo = null;
let liveSourceOffset = null;
let liveSourceStartedAt = 0;
let livePausedAt = null;
let liveSourceSwitching = false;
let adaptiveStashInitialSize = 1024 * 1024;
const playbackRecoveryDelays = [1000, 2000, 4000];
const minimumStashInitialSize = 512 * 1024;
const maximumStashInitialSize = 2 * 1024 * 1024;
const elements = {
  categories: document.querySelector("#categories"),
  grid: document.querySelector("#grid"),
  channelsPane: document.querySelector(".channels-pane"),
  favorites: document.querySelector("#favorites"),
  recentChannel: document.querySelector("#recent-channel"),
  clearRecentHistory: document.querySelector("#clear-recent-history"),
  count: document.querySelector("#result-count"),
  channelsTitle: document.querySelector("#channels-title"),
  libraryViews: document.querySelector("#library-view-controls"),
  libraryBack: document.querySelector("#library-back"),
  status: document.querySelector("#status"),
  search: document.querySelector("#search"),
  categorySearch: document.querySelector("#category-search"),
  categoryModeOnDemand: document.querySelector("#category-mode-on-demand"),
  categoryModeLiveTv: document.querySelector("#category-mode-live-tv"),
  channelSort: document.querySelector("#channel-sort"),
  refresh: document.querySelector("#refresh-button"),
  downloadsButton: document.querySelector("#downloads-button"),
  downloadsPanel: document.querySelector("#downloads-panel"),
  downloadsSummary: document.querySelector("#downloads-summary"),
  downloadsList: document.querySelector("#downloads-list"),
  closeDownloads: document.querySelector("#close-downloads"),
  more: document.querySelector("#load-more"),
  panel: document.querySelector("#connection-panel"),
  form: document.querySelector("#connection-form"),
  playbackSettingsForm: document.querySelector("#playback-settings-form"),
  connection: document.querySelector("#connection-button"),
  randomChannel: document.querySelector("#random-channel-button"),
  closeConnection: document.querySelector("#close-connection"),
  connectionHint: document.querySelector("#connection-hint"),
  maxConnections: document.querySelector("#max-connections"),
  liveBufferMb: document.querySelector("#live-buffer-mb"),
  downloadLimitGb: document.querySelector("#download-limit-gb"),
  playerPanel: document.querySelector("#player-panel"),
  playerEmpty: document.querySelector("#player-empty"),
  player: document.querySelector("#video-player"),
  playerTitle: document.querySelector("#player-title"),
  playerCategory: document.querySelector("#player-category"),
  playerMessage: document.querySelector("#player-message"),
  dismissPlayerMessage: document.querySelector("#dismiss-player-message"),
  playerDiagnostics: document.querySelector("#player-diagnostics"),
  diagnosticsContent: document.querySelector("#diagnostics-content"),
  copyDiagnostics: document.querySelector("#copy-diagnostics"),
  closePlayer: document.querySelector("#close-player"),
  startRecording: document.querySelector("#start-recording"),
  stopRecording: document.querySelector("#stop-recording"),
  recordingStatus: document.querySelector("#recording-status"),
  liveControls: document.querySelector("#live-controls"),
  livePause: document.querySelector("#live-pause"),
  liveSeek: document.querySelector("#live-seek"),
  liveBufferStatus: document.querySelector("#live-buffer-status"),
  liveGo: document.querySelector("#live-go")
};

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) }
  });
  const body = await response.text();
  let data;
  try {
    data = JSON.parse(body);
  } catch {
    if (path === "/api/random-channel" && response.status === 404) {
      throw new Error("Random channel API is unavailable. Restart MacStream to load the latest server code.");
    }
    throw new Error(`Server returned an invalid response (${response.status}).`);
  }
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function setPlayerMessage(message) {
  elements.playerMessage.textContent = message;
  elements.dismissPlayerMessage.hidden = !message;
}

function showStatus(message, isError = false) {
  clearTimeout(statusDismissTimer);
  statusDismissTimer = null;
  const generation = ++statusGeneration;
  elements.status.textContent = message;
  elements.status.classList.toggle("error", isError);
  elements.status.hidden = !message;
  if (message && isError) {
    statusDismissTimer = setTimeout(() => {
      if (generation !== statusGeneration) return;
      elements.status.textContent = "";
      elements.status.classList.remove("error");
      elements.status.hidden = true;
      statusDismissTimer = null;
    }, 8000);
  }
}

function setConnectionPanel(open) {
  elements.panel.hidden = !open;
  if (open) document.querySelector("#server-url").focus();
}

function selectCategory(category, parent = "", root = "") {
  const categoryChanged = state.category !== category || state.categoryParent !== parent || state.categoryRoot !== root;
  const searchChanged = Boolean(state.query);
  state.query = "";
  elements.search.value = "";
  clearTimeout(state.searchTimer);
  if (parent) state.expandedCategoryParents.add(`prefix:${parent}`);
  if (!categoryChanged) {
    if (searchChanged) reloadItems();
    return;
  }
  state.category = category;
  state.categoryParent = parent;
  state.categoryRoot = root;
  if (root !== "on-demand" && state.contentView !== "channels") state.contentView = "channels";
  state.seriesKey = "";
  renderCategories();
  renderLibraryControls();
  reloadItems();
}

function makeCategoryButton(label, count, category, parent = "", className = "", expandParent = "", onSelect = null) {
  const button = document.createElement("button");
  const active = parent ? state.categoryParent === parent : category === "All" ? !state.categoryParent && !state.categoryRoot && state.category === category : !state.categoryParent && state.category === category;
  button.type = "button";
  button.className = `category-row${className ? ` ${className}` : ""}${active ? " active" : ""}`;
  button.setAttribute("aria-pressed", String(active));
  const name = document.createElement("span");
  name.className = "category-name";
  name.textContent = label;
  const total = document.createElement("span");
  total.className = "category-count";
  total.textContent = count.toLocaleString();
  button.append(name, total);
  button.addEventListener("click", () => {
    if (onSelect) {
      onSelect();
      return;
    }
    if (expandParent) state.expandedCategoryParents.add(expandParent);
    selectCategory(category, parent);
  });
  return button;
}

function categoryNodeMatches(node, query) {
  return node.name.toLocaleLowerCase().includes(query) || (node.children || []).some(child => categoryNodeMatches(child, query));
}

function selectCategoryNode(node, ancestors) {
  for (const key of ancestors) state.expandedCategoryParents.add(key);
  if (node.children) state.expandedCategoryParents.add(node.key);
  if (node.kind === "prefix") selectCategory("All", node.name, state.categoryRoot);
  else selectCategory(node.category.name, "", state.categoryRoot);
}

function makeCategoryTreeNode(node, query, ancestors = [], includeAll = false) {
  const matchesName = node.name.toLocaleLowerCase().includes(query);
  if (query && !includeAll && !categoryNodeMatches(node, query)) return null;
  if (!node.children) {
    const leaf = document.createElement("div");
    leaf.className = "category-tree-leaf";
    leaf.append(makeCategoryButton(node.name, node.count, node.category.name, "", ancestors.length ? "category-child" : "", "", () => selectCategoryNode(node, ancestors)));
    return leaf;
  }
  const root = document.createElement("div");
  root.className = `category-tree-group category-tree-${node.kind}`;
  const heading = document.createElement("div");
  heading.className = "category-tree-heading";
  const expanded = query ? true : state.expandedCategoryParents.has(node.key);
  const disclosure = document.createElement("button");
  disclosure.type = "button";
  disclosure.className = "category-disclosure";
  disclosure.textContent = expanded ? "▾" : "▸";
  disclosure.setAttribute("aria-label", `${expanded ? "Collapse" : "Expand"} ${node.name}`);
  disclosure.setAttribute("aria-expanded", String(expanded));
  disclosure.disabled = Boolean(query);
  disclosure.addEventListener("click", () => {
    if (state.expandedCategoryParents.has(node.key)) state.expandedCategoryParents.delete(node.key);
    else state.expandedCategoryParents.add(node.key);
    renderCategories();
  });
  const selection = node.kind === "prefix"
    ? makeCategoryButton(node.name, node.count, "All", node.name, "category-parent", "", () => selectCategoryNode(node, ancestors))
    : makeCategoryButton(node.name, node.count, node.category.name, "", "category-child", "", () => selectCategoryNode(node, ancestors));
  heading.append(disclosure, selection);
  root.append(heading);
  if (expanded && node.children) {
    const children = document.createElement("div");
    children.className = "category-tree-children";
    const includeAllChildren = !query || includeAll || matchesName;
    const visibleChildren = includeAllChildren ? node.children : node.children.filter(child => categoryNodeMatches(child, query));
    for (const child of visibleChildren) {
      const childNode = makeCategoryTreeNode(child, query, [...ancestors, node.key], includeAllChildren);
      if (childNode) children.append(childNode);
    }
    root.append(children);
  }
  return root;
}

function categoryTree() {
  const groups = new Map();
  const onDemand = [];
  for (const category of state.categories) {
    if (category.count === 1 && /^▼{3}\s.+\s▼{3}$/.test(category.name)) continue;
    const divider = category.name.indexOf("|");
    if (divider < 0) {
      onDemand.push({ key: `category:${category.name}`, kind: "leaf", name: category.name, count: category.count, category });
      continue;
    }
    const parent = category.name.slice(0, divider).trim();
    const label = category.name.slice(divider + 1).trim();
    if (!parent || !label) {
      onDemand.push({ key: `category:${category.name}`, kind: "leaf", name: category.name, count: category.count, category });
      continue;
    }
    if (!groups.has(parent)) groups.set(parent, { key: `prefix:${parent}`, kind: "prefix", name: parent, count: 0, children: [] });
    const group = groups.get(parent);
    group.count += category.count;
    group.children.push({ key: `category:${category.name}`, kind: "leaf", name: label, count: category.count, category });
  }
  const liveTvGroups = [...groups.values()].sort((left, right) => left.name.localeCompare(right.name, undefined, { sensitivity: "base" }));
  for (const group of liveTvGroups) group.children.sort((left, right) => left.name.localeCompare(right.name, undefined, { sensitivity: "base" }));
  onDemand.sort((left, right) => left.name.localeCompare(right.name, undefined, { sensitivity: "base" }));
  if (state.categoryRoot === "on-demand") return onDemand;
  if (state.categoryRoot === "live-tv") return liveTvGroups;
  return [...onDemand, ...liveTvGroups].sort((left, right) => left.name.localeCompare(right.name, undefined, { sensitivity: "base" }));
}

function isOnDemandContext() {
  const category = state.category;
  const divider = category.indexOf("|");
  const nestedCategory = divider >= 0 && category.slice(0, divider).trim() && category.slice(divider + 1).trim();
  return !state.categoryParent && !nestedCategory && !/^▼{3}\s.+\s▼{3}$/.test(category) && (
    state.categoryRoot === "on-demand" || state.categoryRoot === "" && category !== "All"
  );
}

function updateChannelSortOptions() {
  const library = state.categoryRoot === "on-demand" && state.contentView !== "channels";
  const onDemand = isOnDemandContext();
  for (const option of elements.channelSort.querySelectorAll("[data-channel-sort]")) option.hidden = library;
  for (const option of elements.channelSort.querySelectorAll("[data-library-sort]")) option.hidden = !library && !onDemand;
  if (library && !["title-asc", "year-asc", "year-desc"].includes(state.sort)) state.sort = "title-asc";
  if (!library && !["playlist", "name-asc", "name-desc", "category", "favorites", "recently-played", "year-asc", "year-desc"].includes(state.sort)) state.sort = "playlist";
  elements.channelSort.value = state.sort;
}

function renderLibraryControls() {
  const available = state.categoryRoot === "on-demand";
  elements.libraryViews.hidden = !available;
  elements.channelsPane.classList.toggle("library-active", available && state.contentView !== "channels");
  for (const button of elements.libraryViews.querySelectorAll("[data-view]")) {
    const active = button.dataset.view === state.contentView;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  elements.libraryBack.hidden = !state.seriesKey;
  elements.channelsTitle.textContent = state.seriesKey ? "Series episodes" : state.contentView === "series" ? "Series" : "Channels";
  elements.search.placeholder = state.contentView === "series" ? "Search series" : "Search channels";
  elements.channelSort.setAttribute("aria-label", state.contentView === "channels" ? "Sort channels" : "Sort series");
  document.querySelector(".channel-sort-wrap .sr-only").textContent = state.contentView === "channels" ? "Sort channels" : "Sort series";
  elements.search.setAttribute("aria-label", state.contentView === "series" ? "Search series" : "Search channels");
  document.querySelector(".recent-tools").hidden = available && state.contentView !== "channels";
  updateChannelSortOptions();
}

function renderCategories() {
  const fragment = document.createDocumentFragment();
  const allCount = state.categories.reduce((sum, category) => sum + category.count, 0);
  fragment.append(makeCategoryButton("All", allCount, "All"));
  const query = state.categoryQuery.trim().toLocaleLowerCase();
  for (const node of categoryTree()) {
    const treeNode = makeCategoryTreeNode(node, query);
    if (treeNode) fragment.append(treeNode);
  }
  elements.categories.replaceChildren(fragment);
  elements.categoryModeOnDemand.classList.toggle("active", state.categoryRoot === "on-demand");
  elements.categoryModeOnDemand.setAttribute("aria-pressed", String(state.categoryRoot === "on-demand"));
  elements.categoryModeLiveTv.classList.toggle("active", state.categoryRoot === "live-tv");
  elements.categoryModeLiveTv.setAttribute("aria-pressed", String(state.categoryRoot === "live-tv"));
  renderLibraryControls();
  elements.categories.querySelector(".active")?.scrollIntoView({ block: "nearest" });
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

function makeChannelButton(item, onPlay = () => playItem(item)) {
  const row = document.createElement("div");
  const selected = item.id === state.selectedId;
  row.className = `channel-row${selected ? " selected" : ""}`;
  row.dataset.streamId = item.id;
  row.dataset.favoriteKey = item.favoriteKey;
  const play = document.createElement("button");
  play.type = "button";
  play.className = "channel-play";
  play.setAttribute("aria-label", `Play ${item.name || "unnamed channel"}`);
  play.setAttribute("aria-pressed", String(selected));
  play.addEventListener("click", onPlay);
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
  play.append(logo, name);
  const star = document.createElement("button");
  star.type = "button";
  star.className = `favorite-toggle${item.favorite ? " active" : ""}`;
  star.textContent = "★";
  star.setAttribute("aria-label", `${item.favorite ? "Remove" : "Add"} ${item.name || "unnamed channel"} ${item.favorite ? "from" : "to"} favorites`);
  star.setAttribute("aria-pressed", String(item.favorite));
  star.addEventListener("click", () => toggleFavorite(item, star));
  row.append(play, star);
  if (item.streamType === "native" && !isLiveItem(item)) {
    const download = document.createElement("button");
    const saved = state.downloads.find(entry => entry.id === item.favoriteKey);
    download.type = "button";
    download.className = "channel-download";
    download.textContent = saved?.status === "complete" ? "✓" : "↓";
    download.title = saved?.status === "complete" ? "Play downloaded file" : "Download for offline playback";
    download.setAttribute("aria-label", `${saved?.status === "complete" ? "Play downloaded" : "Download"} ${item.name || "unnamed channel"}`);
    download.addEventListener("click", () => {
      const current = state.downloads.find(entry => entry.id === item.favoriteKey);
      if (current?.status === "complete") playDownloaded(current);
      else enqueueDownload(item);
    });
    row.append(download);
  }
  return row;
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const power = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  return `${(bytes / 1024 ** power).toFixed(power ? 1 : 0)} ${units[power]}`;
}

async function enqueueDownload(item) {
  try {
    await api("/api/downloads", { method: "POST", body: JSON.stringify({ itemId: item.id }) });
    await openDownloads();
    showStatus(`Added ${item.name || "item"} to Downloads.`);
  } catch (error) {
    showStatus(error.message, true);
  }
}

function playDownloaded(download) {
  void playItem({
    name: download.name,
    category: download.category,
    streamType: "native",
    downloadId: download.id,
    offlineUrl: `/api/downloads/${download.id}/file`
  }, false);
}

async function openDownloads() {
  elements.downloadsPanel.hidden = false;
  await refreshDownloads();
  clearInterval(downloadsPollTimer);
  downloadsPollTimer = setInterval(() => refreshDownloads().catch(() => {}), 1200);
}

function closeDownloads() {
  elements.downloadsPanel.hidden = true;
  clearInterval(downloadsPollTimer);
  downloadsPollTimer = null;
}

async function refreshDownloads() {
  const result = await api("/api/downloads");
  state.downloads = result.items;
  elements.downloadsSummary.textContent = `${formatBytes(result.usedBytes)} of ${formatBytes(result.limitBytes)} used · ${formatBytes(result.freeBytes)} free on disk`;
  const fragment = document.createDocumentFragment();
  if (!result.items.length) {
    const empty = document.createElement("p");
    empty.className = "downloads-empty";
    empty.textContent = "No downloads yet. Use the ↓ button beside an On Demand title.";
    fragment.append(empty);
  }
  for (const item of result.items) {
    const row = document.createElement("article");
    row.className = "download-entry";
    row.dataset.downloadId = item.id;
    const heading = document.createElement("div");
    heading.className = "download-entry-heading";
    const title = document.createElement("h2");
    title.textContent = item.name;
    const status = document.createElement("span");
    status.className = `download-status download-status--${item.status}`;
    status.textContent = item.status === "waiting" ? "waiting for provider" : item.status;
    heading.append(title, status);
    const meta = document.createElement("p");
    meta.className = "muted";
    meta.textContent = `${item.category} · ${formatBytes(item.bytesDownloaded)}${item.totalBytes ? ` of ${formatBytes(item.totalBytes)}` : ""}${item.extension ? ` · .${item.extension}` : ""}${item.status === "waiting" ? " · Playback has priority for the provider connection." : ""}`;
    row.append(heading, meta);
    if (item.status === "downloading" || item.status === "waiting" || item.status === "queued" || item.status === "paused") {
      const progress = document.createElement("progress");
      progress.max = 100;
      progress.value = item.totalBytes ? item.progress : 0;
      progress.setAttribute("aria-label", `${item.name} download progress`);
      row.append(progress);
    }
    if (item.error) {
      const error = document.createElement("p");
      error.className = "download-error";
      error.textContent = item.error;
      row.append(error);
    }
    const actions = document.createElement("div");
    actions.className = "download-actions";
    if (item.canPlay) {
      const play = document.createElement("button");
      play.type = "button";
      play.className = "button primary";
      play.textContent = "Play offline";
      play.addEventListener("click", () => playDownloaded(item));
      actions.append(play);
    }
    if (["queued", "waiting", "downloading"].includes(item.status)) {
      const pause = document.createElement("button");
      pause.type = "button";
      pause.className = "button secondary";
      pause.textContent = "Pause";
      pause.addEventListener("click", () => updateDownload(item.id, "pause"));
      actions.append(pause);
    }
    if (["paused", "failed"].includes(item.status)) {
      const resume = document.createElement("button");
      resume.type = "button";
      resume.className = "button secondary";
      resume.textContent = "Resume";
      resume.addEventListener("click", () => updateDownload(item.id, "resume"));
      actions.append(resume);
    }
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "button secondary";
    remove.textContent = "Remove";
    remove.addEventListener("click", () => removeDownload(item.id));
    actions.append(remove);
    row.append(actions);
    fragment.append(row);
  }
  elements.downloadsList.replaceChildren(fragment);
  for (const row of elements.grid.querySelectorAll(".channel-row")) {
    const button = row.querySelector(".channel-download");
    if (!button) continue;
    const item = state.downloads.find(entry => entry.id === row.dataset.favoriteKey);
    button.textContent = item?.status === "complete" ? "✓" : "↓";
    button.title = item?.status === "complete" ? "Play downloaded file" : "Download for offline playback";
    button.setAttribute("aria-label", `${item?.status === "complete" ? "Play downloaded" : "Download"} ${row.querySelector(".channel-name")?.textContent || "item"}`);
  }
}

async function updateDownload(downloadId, action) {
  try {
    await api(`/api/downloads/${downloadId}/${action}`, { method: "POST", body: "{}" });
    await refreshDownloads();
  } catch (error) {
    showStatus(error.message, true);
  }
}

async function removeDownload(downloadId) {
  try {
    await api(`/api/downloads/${downloadId}`, { method: "DELETE" });
    await refreshDownloads();
  } catch (error) {
    showStatus(error.message, true);
  }
}

function renderRecentlyPlayed() {
  state.recentlyPlayed = Array.isArray(state.recentlyPlayed) ? state.recentlyPlayed : [];
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = state.recentlyPlayed.length ? "Select a recent channel…" : "No recently played channels";
  placeholder.disabled = state.recentlyPlayed.length === 0;
  const options = [placeholder];
  for (const item of state.recentlyPlayed) {
    const option = document.createElement("option");
    option.value = item.favoriteKey;
    option.textContent = `${item.name || "Unnamed channel"} · ${item.category || "Uncategorized"}`;
    options.push(option);
  }
  elements.recentChannel.replaceChildren(...options);
  elements.recentChannel.value = "";
  elements.clearRecentHistory.disabled = state.recentlyPlayed.length === 0;
}

function renderFavorites() {
  const fragment = document.createDocumentFragment();
  const heading = document.createElement("span");
  heading.className = "favorites-heading";
  heading.textContent = "FAVORITES";
  fragment.append(heading);
  for (const item of state.favorites) {
    const chip = document.createElement("div");
    chip.className = "favorite-chip";
    const pill = document.createElement("button");
    pill.type = "button";
    pill.className = "favorite-pill";
    pill.textContent = item.name || "Unnamed channel";
    pill.title = item.category || item.name || "Favorite channel";
    pill.addEventListener("click", () => openChannel(item));
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "favorite-remove";
    remove.textContent = "×";
    remove.setAttribute("aria-label", `Remove ${item.name || "unnamed channel"} from favorites`);
    remove.setAttribute("aria-pressed", "true");
    remove.addEventListener("click", () => toggleFavorite(item, remove));
    chip.append(pill, remove);
    fragment.append(chip);
  }
  elements.favorites.replaceChildren(fragment);
  elements.favorites.hidden = state.favorites.length === 0;
}

async function toggleFavorite(item, button) {
  button.disabled = true;
  try {
    const favorite = button.getAttribute("aria-pressed") !== "true";
    await api(`/api/favorites/${item.favoriteKey}`, { method: "PUT", body: JSON.stringify({ favorite }) });
    item.favorite = favorite;
    button.classList.toggle("active", favorite);
    button.setAttribute("aria-pressed", String(favorite));
    button.setAttribute("aria-label", `${favorite ? "Remove" : "Add"} ${item.name || "unnamed channel"} ${favorite ? "from" : "to"} favorites`);
    for (const row of elements.grid.querySelectorAll(".channel-row")) {
      if (row.dataset.favoriteKey !== item.favoriteKey) continue;
      const star = row.querySelector(".favorite-toggle");
      star.classList.toggle("active", favorite);
      star.setAttribute("aria-pressed", String(favorite));
      star.setAttribute("aria-label", `${favorite ? "Remove" : "Add"} ${item.name || "unnamed channel"} ${favorite ? "from" : "to"} favorites`);
    }
    const existing = state.favorites.findIndex(entry => entry.favoriteKey === item.favoriteKey);
    if (favorite && existing < 0) state.favorites.push({ ...item });
    if (!favorite && existing >= 0) state.favorites.splice(existing, 1);
    renderFavorites();
    if (state.sort === "favorites") loadPage(false);
  } catch (error) {
    showStatus(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function renderRecordingStatus(info) {
  recordingInfo = info;
  const active = ["starting", "recording", "stopping"].includes(info.status);
  const category = state.selectedItem?.category || "";
  const liveChannel = category.includes("|") || /^▼{3}\s.+\s▼{3}$/.test(category) || state.selectedItem?.streamType === "mpegts";
  elements.startRecording.disabled = !Number.isInteger(state.selectedId) || !liveChannel || active;
  elements.randomChannel.disabled = active;
  elements.stopRecording.hidden = info.status !== "recording";
  elements.stopRecording.disabled = info.status === "stopping";
  if (info.status === "recording") {
    const minutes = String(Math.floor(info.elapsed / 60)).padStart(2, "0");
    const seconds = String(info.elapsed % 60).padStart(2, "0");
    elements.recordingStatus.textContent = `Recording ${info.channel} · ${minutes}:${seconds}`;
  } else if (info.status === "starting") {
    elements.recordingStatus.textContent = `Starting recording ${info.channel}…`;
  } else if (info.status === "stopping") {
    elements.recordingStatus.textContent = "Finalizing playable MP4…";
  } else if (info.status === "completed") {
    const filePath = info.filePath || (info.fileName ? `~/.macstream/recordings/${info.fileName}` : "");
    elements.recordingStatus.textContent = filePath
      ? `Recording ready · ${filePath}`
      : "Recording finished. Restart MacStream to display its path.";
  } else if (info.status === "failed") {
    elements.recordingStatus.textContent = info.error || "Recording failed.";
  } else {
    elements.recordingStatus.textContent = "";
  }
}

async function pollRecordingStatus() {
  try {
    const info = await api("/api/recording");
    renderRecordingStatus(info);
    clearTimeout(recordingPollTimer);
    if (["starting", "recording", "stopping"].includes(info.status)) {
      recordingPollTimer = setTimeout(pollRecordingStatus, 1000);
    }
  } catch (error) {
    elements.recordingStatus.textContent = error.message;
  }
}

async function beginRecording() {
  if (!Number.isInteger(state.selectedId)) return;
  elements.startRecording.disabled = true;
  recordingInfo = { ...recordingInfo, status: "starting", channel: state.selectedItem?.name || "" };
  renderRecordingStatus(recordingInfo);
  try {
    const info = await api("/api/recording/start", {
      method: "POST",
      body: JSON.stringify({ itemId: state.selectedId })
    });
    renderRecordingStatus(info);
    pollRecordingStatus();
  } catch (error) {
    recordingInfo = { status: "failed", channel: "", elapsed: 0, filePath: "", error: error.message };
    renderRecordingStatus(recordingInfo);
  }
}

async function endRecording() {
  elements.stopRecording.disabled = true;
  try {
    const info = await api("/api/recording/stop", { method: "POST", body: "{}" });
    renderRecordingStatus(info);
    pollRecordingStatus();
  } catch (error) {
    elements.recordingStatus.textContent = error.message;
    elements.stopRecording.disabled = false;
  }
}

function currentBufferedSeconds() {
  let bufferedSeconds = 0;
  for (let index = 0; index < elements.player.buffered.length; index += 1) {
    const start = elements.player.buffered.start(index);
    const end = elements.player.buffered.end(index);
    if (end >= elements.player.currentTime) bufferedSeconds = Math.max(bufferedSeconds, end - Math.max(start, elements.player.currentTime));
  }
  return bufferedSeconds;
}

function reportPlaybackDiagnostics(stats = lastPlaybackStats, event = "stats") {
  if (!Number.isInteger(state.selectedId)) return;
  const now = Date.now();
  if (event === "stats" && now - lastPlaybackDiagnosticAt < 5000) return;
  if (event === "stats") lastPlaybackDiagnosticAt = now;
  const payload = {
    itemId: state.selectedId,
    event,
    speedKibS: Number.isFinite(stats.speed) ? stats.speed : null,
    bufferedSeconds: currentBufferedSeconds(),
    decodedFrames: Number.isFinite(stats.decodedFrames) ? stats.decodedFrames : null,
    droppedFrames: Number.isFinite(stats.droppedFrames) ? stats.droppedFrames : null,
    readyState: elements.player.readyState,
    networkState: elements.player.networkState
  };
  api("/api/playback-diagnostics", { method: "POST", body: JSON.stringify(payload) }).catch(() => {});
}

function cancelPlaybackStallTimer() {
  clearTimeout(playbackStallTimer);
  playbackStallTimer = null;
}

function resetPlaybackRecovery() {
  clearTimeout(playbackRecovery.timer);
  cancelPlaybackStallTimer();
  playbackRecovery = { attempts: 0, timer: null, generation: playbackGeneration };
}

function handlePlaybackSignal(event) {
  if (elements.player.hidden || !Number.isInteger(state.selectedId)) return;
  const bufferedSeconds = currentBufferedSeconds();
  reportPlaybackDiagnostics(lastPlaybackStats, event);
  if (event === "playing") {
    cancelPlaybackStallTimer();
    if (playbackRecovery.attempts || elements.playerMessage.textContent) {
      if (playbackRecovery.attempts) reportPlaybackDiagnostics(lastPlaybackStats, "recovered");
      setPlayerMessage("");
      elements.playerDiagnostics.hidden = true;
      elements.diagnosticsContent.textContent = "";
      showStatus("");
    }
    if (bufferedSeconds >= 4 && Number.isFinite(lastPlaybackStats.speed) && lastPlaybackStats.speed > 1024) {
      adaptiveStashInitialSize = Math.max(minimumStashInitialSize, adaptiveStashInitialSize - 256 * 1024);
    }
    resetPlaybackRecovery();
    return;
  }
  if (bufferedSeconds < 1) {
    const increment = Number.isFinite(lastPlaybackStats.speed) && lastPlaybackStats.speed < 512 ? 512 * 1024 : 256 * 1024;
    adaptiveStashInitialSize = Math.min(maximumStashInitialSize, adaptiveStashInitialSize + increment);
  }
  if (playbackStallTimer || !Number.isInteger(state.selectedId)) return;
  const generation = playbackGeneration;
  playbackStallTimer = setTimeout(() => {
    playbackStallTimer = null;
    if (generation === playbackGeneration && !elements.player.paused && elements.player.readyState < 3) {
      handlePlaybackFailure("network", "The stream stopped delivering video.", generation);
    }
  }, 15000);
}

function cancelPlaybackSession() {
  const sessionId = playbackSessionId;
  playbackSessionId = null;
  stopPlayer();
  if (sessionId) void api(`/api/playback-sessions/${sessionId}`, { method: "DELETE", body: JSON.stringify({ clientId: playbackClientId }) }).catch(() => {});
}

function sanitizeDiagnosticValue(value, depth = 0, seen = new WeakSet()) {
  if (value === null || value === undefined || typeof value === "number" || typeof value === "boolean") return value ?? null;
  if (typeof value === "string") return value.replace(/https?:\/\/[^\s"'<>]+/gi, "[redacted URL]").slice(0, 2000);
  if (depth >= 5) return "[maximum detail depth reached]";
  if (typeof value !== "object") return String(value);
  if (seen.has(value)) return "[circular reference]";
  seen.add(value);
  if (Array.isArray(value)) return value.slice(0, 30).map(entry => sanitizeDiagnosticValue(entry, depth + 1, seen));
  return Object.fromEntries(Object.entries(value).filter(([key]) => !/(^url$|uri|source)/i.test(key)).slice(0, 40).map(([key, entry]) => [key, sanitizeDiagnosticValue(entry, depth + 1, seen)]));
}

function playbackDiagnosticReport(cause = {}) {
  const mediaError = elements.player.error;
  const buffered = [];
  try {
    for (let index = 0; index < elements.player.buffered.length; index += 1) {
      buffered.push({ start: elements.player.buffered.start(index), end: elements.player.buffered.end(index) });
    }
  } catch (error) {
    buffered.push({ error: error.message });
  }
  return sanitizeDiagnosticValue({
    timestamp: new Date().toISOString(),
    channel: { id: state.selectedId, name: state.selectedItem?.name, category: state.selectedItem?.category, streamType: state.selectedItem?.streamType },
    browser: typeof navigator === "undefined" ? "unavailable" : navigator.userAgent,
    capabilities: { mpegtsSupported: Boolean(window.mpegts?.isSupported?.()), mediaSource: typeof window.MediaSource !== "undefined", managedMediaSource: typeof window.ManagedMediaSource !== "undefined" },
    playback: { generation: playbackGeneration, sessionId: playbackSessionId, readyState: elements.player.readyState, networkState: elements.player.networkState, currentTime: elements.player.currentTime, duration: Number.isFinite(elements.player.duration) ? elements.player.duration : null, paused: elements.player.paused, errorCode: mediaError?.code ?? null, errorMessage: mediaError?.message ?? null, buffered, stats: lastPlaybackStats },
    cause
  });
}

function displayPlaybackFailure(message, cause = {}) {
  setPlayerMessage(message);
  elements.diagnosticsContent.textContent = JSON.stringify(playbackDiagnosticReport(cause), null, 2);
  elements.playerDiagnostics.hidden = false;
}

elements.dismissPlayerMessage.addEventListener("click", () => {
  setPlayerMessage("");
  elements.playerDiagnostics.hidden = true;
  elements.diagnosticsContent.textContent = "";
  showStatus("");
});

elements.copyDiagnostics.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(elements.diagnosticsContent.textContent);
    elements.copyDiagnostics.textContent = "Copied";
    setTimeout(() => { elements.copyDiagnostics.textContent = "Copy diagnostics"; }, 2000);
  } catch {
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(elements.diagnosticsContent);
    selection.removeAllRanges();
    selection.addRange(range);
  }
});

function handlePlaybackFailure(kind, message, generation = playbackGeneration, diagnosticContext = {}) {
  if (generation !== playbackGeneration || !Number.isInteger(state.selectedId)) return;
  if (["starting", "recording", "stopping"].includes(recordingInfo.status)) {
    const recordingMessage = "The stream was interrupted during recording. Stop recording to finalize the file; automatic reconnect is paused to protect the recording.";
    setPlayerMessage(recordingMessage);
    showStatus(recordingMessage, true);
    reportPlaybackDiagnostics(lastPlaybackStats, "recording_interrupted");
    return;
  }
  if (kind === "network") {
    if (playbackRecovery.timer) return;
    reportPlaybackDiagnostics(lastPlaybackStats, "network_error");
    cancelPlaybackSession();
    if (playbackRecovery.generation !== generation) playbackRecovery = { attempts: 0, timer: null, generation };
    if (playbackRecovery.attempts >= playbackRecoveryDelays.length) {
      const failure = `Connection could not be restored after ${playbackRecoveryDelays.length} retries. Try another channel.`;
      displayPlaybackFailure(failure, diagnosticContext);
      showStatus(failure, true);
      reportPlaybackDiagnostics(lastPlaybackStats, "recovery_failed");
      if (randomPlayback.active) retryRandomChannel();
      return;
    }
    const delay = playbackRecoveryDelays[playbackRecovery.attempts];
    playbackRecovery.attempts += 1;
    setPlayerMessage(`Connection interrupted. Reconnecting in ${delay / 1000} s (attempt ${playbackRecovery.attempts}/${playbackRecoveryDelays.length}).`);
    showStatus(elements.playerMessage.textContent);
    reportPlaybackDiagnostics(lastPlaybackStats, "reconnecting");
    playbackRecovery.timer = setTimeout(() => {
      playbackRecovery.timer = null;
      if (generation !== playbackGeneration || !state.selectedItem || ["starting", "recording", "stopping"].includes(recordingInfo.status)) return;
      const retry = playItem(state.selectedItem, false, randomPlayback.active, true);
      playbackRecovery.generation = playbackGeneration;
      void retry;
    }, delay);
    return;
  }
  displayPlaybackFailure(message, diagnosticContext);
  cancelPlaybackSession();
  showStatus(message, true);
  reportPlaybackDiagnostics(lastPlaybackStats, "codec_error");
  if (randomPlayback.active) retryRandomChannel();
}

for (const event of ["waiting", "stalled", "playing"]) {
  elements.player.addEventListener(event, () => handlePlaybackSignal(event));
}

elements.player.addEventListener("playing", () => {
  const item = state.selectedItem;
  if (randomPlayback.active && item && randomPlayback.currentId === item.id) {
    finishRandomPlayback();
    showStatus("");
    trackRecentlyPlayed(item);
  }
});

function finishRandomPlayback() {
  randomPlaybackGeneration += 1;
  clearTimeout(randomPlayback.timer);
  randomPlayback = { active: false, triedIds: new Set(), currentId: null, timer: null, requesting: false };
  elements.randomChannel.disabled = ["starting", "recording", "stopping"].includes(recordingInfo.status);
}

function retryRandomChannel(generation = randomPlaybackGeneration) {
  if (generation !== randomPlaybackGeneration || !randomPlayback.active || randomPlayback.requesting || randomPlayback.currentId !== state.selectedId) return;
  randomPlayback.currentId = null;
  clearTimeout(randomPlayback.timer);
  cancelPlaybackSession();
  setPlayerMessage(`${state.selectedItem?.name || "Channel"} is unavailable. Trying another random channel…`);
  showStatus(elements.playerMessage.textContent);
  void tryRandomChannel(generation);
}

async function tryRandomChannel(generation = randomPlaybackGeneration) {
  if (generation !== randomPlaybackGeneration || !randomPlayback.active || randomPlayback.requesting) return;
  randomPlayback.requesting = true;
  try {
    const item = await api("/api/random-channel", {
      method: "POST",
      body: JSON.stringify({ excludeIds: [...randomPlayback.triedIds] })
    });
    randomPlayback.requesting = false;
    if (generation !== randomPlaybackGeneration || !randomPlayback.active) return;
    randomPlayback.triedIds.add(item.id);
    await openChannel(item, false, true, generation);
    if (generation !== randomPlaybackGeneration || !randomPlayback.active || randomPlayback.currentId !== item.id) return;
    randomPlayback.timer = setTimeout(() => retryRandomChannel(generation), 20000);
  } catch (error) {
    if (generation !== randomPlaybackGeneration || !randomPlayback.active) return;
    const attempted = randomPlayback.triedIds.size;
    const exhausted = error.message === "No untried channels remain.";
    finishRandomPlayback();
    showStatus(exhausted ? `No available channels after trying ${attempted} channels.` : error.message, true);
  } finally {
    if (generation === randomPlaybackGeneration) randomPlayback.requesting = false;
  }
}

async function openChannel(item, trackRecent = true, randomAttempt = false, randomGeneration = null) {
  if (["starting", "recording", "stopping"].includes(recordingInfo.status)) {
    showStatus("Stop the recording before changing playback.", true);
    return;
  }
  const category = item.category || "Uncategorized";
  const hiddenSection = /^▼{3}\s.+\s▼{3}$/.test(category);
  const divider = category.indexOf("|");
  const nestedCategory = divider >= 0 && category.slice(0, divider).trim() && category.slice(divider + 1).trim();
  state.category = hiddenSection ? "All" : category;
  state.categoryParent = "";
  state.categoryRoot = hiddenSection ? "" : nestedCategory ? "live-tv" : "on-demand";
  if (nestedCategory) state.expandedCategoryParents.add(`prefix:${category.slice(0, divider).trim()}`);
  state.categoryQuery = "";
  state.query = "";
  elements.categorySearch.value = "";
  elements.search.value = "";
  elements.channelsPane.scrollTop = 0;
  renderCategories();
  await loadPage(false, item.id);
  if (randomAttempt && randomGeneration !== randomPlaybackGeneration) return;
  await playItem(item, trackRecent, randomAttempt);
}

function trackRecentlyPlayed(item) {
  if (!item.favoriteKey) return;
  recentPlayQueue = recentPlayQueue.then(() => api(`/api/recently-played/${item.favoriteKey}`, { method: "POST", body: "{}" })).then(() => {
    state.recentlyPlayed = [item, ...state.recentlyPlayed.filter(entry => entry.favoriteKey !== item.favoriteKey)].slice(0, 500);
    renderRecentlyPlayed();
    if (state.sort === "recently-played") loadPage(false);
  }).catch(error => showStatus(error.message, true));
}

function isLiveItem(item) {
  return Boolean(item && (item.category?.includes("|") || /^▼{3}\s.+\s▼{3}$/.test(item.category || "")));
}

function formatBufferTime(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total % 3600 / 60);
  const remainder = total % 60;
  return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}` : `${minutes}:${String(remainder).padStart(2, "0")}`;
}

function livePlaybackPosition() {
  if (livePausedAt !== null) return livePausedAt;
  if (liveSourceOffset === null) return Math.max(liveBufferInfo?.oldestOffset || 0, (liveBufferInfo?.liveOffset || 0) - 3);
  return Math.min(liveBufferInfo?.liveOffset ?? Infinity, liveSourceOffset + (performance.now() - liveSourceStartedAt) / 1000);
}

function renderLiveBuffer() {
  if (!liveBufferInfo?.ready) {
    elements.liveSeek.disabled = true;
    elements.liveGo.disabled = true;
    elements.liveBufferStatus.textContent = "Buffering Live TV…";
    return;
  }
  const oldest = liveBufferInfo.oldestOffset;
  const live = liveBufferInfo.liveOffset;
  const duration = Math.max(0, Math.ceil(live - oldest));
  const position = livePausedAt ?? livePlaybackPosition();
  elements.liveSeek.min = "0";
  elements.liveSeek.max = String(duration);
  elements.liveSeek.disabled = duration < 1;
  elements.liveGo.disabled = false;
  if (document.activeElement !== elements.liveSeek) elements.liveSeek.value = String(Math.max(0, Math.min(duration, Math.round(position - oldest))));
  elements.livePause.textContent = livePausedAt === null ? "Pause" : "Resume";
  const behind = Math.max(0, live - position);
  elements.liveBufferStatus.textContent = livePausedAt === null
    ? `${formatBufferTime(duration)} buffered${behind > 4 ? ` · ${formatBufferTime(behind)} behind live` : ""}`
    : `Paused · ${formatBufferTime(behind)} behind live`;
}

async function pollLiveBuffer(generation, sessionId) {
  if (generation !== playbackGeneration || playbackSessionId !== sessionId || !elements.liveControls || elements.liveControls.hidden) return;
  try {
    liveBufferInfo = await api(`/api/live-buffer/${state.selectedId}?sessionId=${encodeURIComponent(sessionId)}`);
    if (generation !== playbackGeneration || playbackSessionId !== sessionId) return;
    if (liveSourceOffset === null && liveBufferInfo.ready) {
      liveSourceOffset = Math.max(liveBufferInfo.oldestOffset, liveBufferInfo.liveOffset - 3);
      liveSourceStartedAt = performance.now();
    }
    renderLiveBuffer();
  } catch (error) {
    if (generation === playbackGeneration && playbackSessionId === sessionId) elements.liveBufferStatus.textContent = error.message;
  }
  if (generation === playbackGeneration && playbackSessionId === sessionId) liveBufferTimer = setTimeout(() => pollLiveBuffer(generation, sessionId), 1500);
}

function createMpegTsPlayer(url, item, generation) {
  mpegtsPlayer = window.mpegts.createPlayer(
    { type: "mpegts", isLive: true, url },
    {
      enableWorker: true,
      enableStashBuffer: true,
      stashInitialSize: adaptiveStashInitialSize,
      liveBufferLatencyChasing: true,
      liveBufferLatencyMaxLatency: 5,
      liveBufferLatencyMinRemain: 2
    }
  );
  mpegtsPlayer.on(window.mpegts.Events.ERROR, (type, detail) => {
    if (generation !== playbackGeneration || state.selectedId !== item.id) return;
    const failureType = `${type || ""} ${detail || ""}`;
    const networkFailure = /(network|timeout|http|loader|fetch|ioerror)/i.test(failureType);
    const message = networkFailure
      ? "The connection to the stream was interrupted."
      : "The stream format or codec is unsupported by this browser.";
    handlePlaybackFailure(networkFailure ? "network" : "codec", message, generation, { mpegts: { type, detail, info } });
  });
  mpegtsPlayer.on(window.mpegts.Events.STATISTICS_INFO, stats => {
    lastPlaybackStats = stats;
    reportPlaybackDiagnostics(stats);
  });
  mpegtsPlayer.attachMediaElement(elements.player);
  mpegtsPlayer.load();
  mpegtsPlayer.play().catch(() => {
    if (generation === playbackGeneration) setPlayerMessage("Stream connected, but playback did not start. Press Play in the controls.");
  });
}

function startBufferedPlayback(offset = null) {
  const item = state.selectedItem;
  const sessionId = playbackSessionId;
  const generation = playbackGeneration;
  if (!item || !sessionId || !isLiveItem(item)) return;
  liveSourceSwitching = true;
  if (mpegtsPlayer) {
    mpegtsPlayer.pause();
    mpegtsPlayer.unload();
    mpegtsPlayer.detachMediaElement();
    mpegtsPlayer.destroy();
    mpegtsPlayer = null;
  }
  setTimeout(() => { liveSourceSwitching = false; }, 250);
  const source = new URL(`/api/live-buffer/${item.id}/stream`, window.location.href);
  source.searchParams.set("sessionId", sessionId);
  if (offset !== null) source.searchParams.set("offset", String(Math.max(0, offset)));
  liveSourceOffset = offset;
  liveSourceStartedAt = performance.now();
  createMpegTsPlayer(`${source.pathname}${source.search}`, item, generation);
}

async function playItem(item, trackRecent = true, randomAttempt = false, recoveryAttempt = false) {
  if (["starting", "recording", "stopping"].includes(recordingInfo.status)) {
    showStatus("Stop the recording before changing playback.", true);
    return;
  }
  const offlinePlayback = Boolean(item.offlineUrl);
  if (!Number.isInteger(item.id) && !offlinePlayback) {
    showStatus("This playlist entry does not have a stream URL.", true);
    return;
  }
  if (!recoveryAttempt) resetPlaybackRecovery();
  if (!randomAttempt) finishRandomPlayback();
  const generation = ++playbackGeneration;
  playbackRecovery.generation = generation;
  state.selectedId = offlinePlayback ? null : item.id;
  state.selectedItem = item;
  if (trackRecent) trackRecentlyPlayed(item);
  lastPlaybackDiagnosticAt = 0;
  lastPlaybackStats = {};
  renderRecordingStatus(recordingInfo);
  for (const channel of elements.grid.querySelectorAll(".channel-row")) {
    const selected = Number(channel.dataset.streamId) === item.id;
    channel.classList.toggle("selected", selected);
    channel.querySelector(".channel-play").setAttribute("aria-pressed", String(selected));
  }
  elements.playerTitle.textContent = item.name || "Unnamed channel";
  elements.playerCategory.textContent = item.category || "Uncategorized";
  setPlayerMessage("");
  elements.playerDiagnostics.hidden = true;
  elements.diagnosticsContent.textContent = "";
  const previousSessionId = playbackSessionId;
  playbackSessionId = null;
  stopPlayer();
  // Only match playing events after the random pick reaches the player.
  if (randomAttempt) randomPlayback.currentId = item.id;
  if (previousSessionId) {
    void api(`/api/playback-sessions/${previousSessionId}`, { method: "DELETE", body: JSON.stringify({ clientId: playbackClientId }) }).catch(() => {});
  }
  elements.playerEmpty.hidden = true;
  elements.player.hidden = false;
  elements.closePlayer.hidden = false;
  if (offlinePlayback) {
    elements.liveControls.hidden = true;
    elements.player.src = item.offlineUrl;
    elements.player.load();
    elements.player.play().catch(() => {
      if (generation === playbackGeneration) setPlayerMessage("Playback did not start automatically. Press Play in the controls.");
    });
    elements.playerPanel.scrollIntoView({ behavior: "smooth", block: "start" });
    return;
  }
  if (item.streamType === "mpegts" && (!window.mpegts || !window.mpegts.isSupported())) {
    displayPlaybackFailure("This browser does not support MPEG-TS playback through Media Source Extensions.", { reason: "mpegts_unsupported" });
    elements.playerPanel.scrollIntoView({ behavior: "smooth", block: "start" });
    return;
  }
  try {
    const session = await api("/api/playback-sessions", {
      method: "POST",
      body: JSON.stringify({ itemId: item.id, clientId: playbackClientId, generation })
    });
    if (generation !== playbackGeneration || state.selectedId !== item.id) {
      void api(`/api/playback-sessions/${session.sessionId}`, { method: "DELETE", body: JSON.stringify({ clientId: playbackClientId }) }).catch(() => {});
      return;
    }
    playbackSessionId = session.sessionId;
    const streamUrl = new URL(`/api/stream/${item.id}`, window.location.href);
    streamUrl.searchParams.set("sessionId", session.sessionId);
    if (item.streamType === "mpegts") {
      createMpegTsPlayer(streamUrl.href, item, generation);
      elements.liveControls.hidden = !isLiveItem(item);
      if (isLiveItem(item)) void pollLiveBuffer(generation, session.sessionId);
    } else {
      elements.liveControls.hidden = true;
      elements.player.src = `${streamUrl.pathname}${streamUrl.search}`;
      elements.player.load();
      elements.player.play().catch(() => {
        if (generation === playbackGeneration) setPlayerMessage("Playback did not start automatically. Press Play in the controls.");
      });
    }
    elements.playerPanel.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    if (generation === playbackGeneration) handlePlaybackFailure("network", error.message, generation);
  }
}

function stopPlayer() {
  cancelPlaybackStallTimer();
  clearTimeout(liveBufferTimer);
  liveBufferTimer = null;
  liveBufferInfo = null;
  liveSourceOffset = null;
  livePausedAt = null;
  elements.liveControls.hidden = true;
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
  if (["starting", "recording", "stopping"].includes(recordingInfo.status)) {
    showStatus("Stop the recording before closing playback.", true);
    return;
  }
  finishRandomPlayback();
  resetPlaybackRecovery();
  playbackGeneration += 1;
  const sessionId = playbackSessionId;
  playbackSessionId = null;
  stopPlayer();
  if (sessionId) void api(`/api/playback-sessions/${sessionId}`, { method: "DELETE", body: JSON.stringify({ clientId: playbackClientId }) }).catch(() => {});
  setPlayerMessage("");
  elements.playerTitle.textContent = "Select a channel";
  elements.playerCategory.textContent = "Choose a channel from the middle pane.";
  elements.playerEmpty.hidden = false;
  elements.closePlayer.hidden = true;
  state.selectedId = null;
  state.selectedItem = null;
  renderRecordingStatus(recordingInfo);
  for (const channel of elements.grid.querySelectorAll(".channel-row")) {
    channel.classList.remove("selected");
    channel.querySelector(".channel-play").setAttribute("aria-pressed", "false");
  }
}

function makeSeriesCard(series) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "series-card";
  const title = document.createElement("span");
  title.className = "series-card-title";
  title.textContent = series.title;
  const meta = document.createElement("span");
  meta.className = "series-card-meta";
  const year = series.year ? ` · ${series.year}` : "";
  meta.textContent = `${series.episodeCount.toLocaleString()} episodes${year} · ${series.categories.slice(0, 2).join(", ")}`;
  button.append(title, meta);
  button.setAttribute("aria-label", `${series.title}, ${series.episodeCount} episodes${year}`);
  button.addEventListener("click", () => {
    state.seriesKey = series.key;
    state.offset = 0;
    renderLibraryControls();
    void loadPage(false);
  });
  return button;
}

function updateCount() {
  const shown = elements.grid.childElementCount;
  elements.count.textContent = `${state.total.toLocaleString()}${shown ? ` · ${shown.toLocaleString()} loaded` : ""}`;
}

async function loadLibrary(append = false) {
  if (state.loading) {
    if (!append) state.reloadPending = true;
    return;
  }
  state.loading = true;
  elements.more.disabled = true;
  if (!append) {
    state.offset = 0;
    elements.grid.replaceChildren();
    elements.count.textContent = "Loading library…";
  }
  const view = state.seriesKey ? "episodes" : "series";
  const params = new URLSearchParams({
    view,
    offset: String(state.offset),
    limit: String(pageSize),
    category: state.category,
    q: state.query,
    sort: state.sort === "year-desc" || state.sort === "year-asc" ? state.sort : "title-asc",
    ...(state.seriesKey ? { seriesKey: state.seriesKey } : {})
  });
  try {
    const result = await api(`/api/library?${params}`);
    if (result.title) elements.channelsTitle.textContent = result.title;
    state.total = result.total;
    const fragment = document.createDocumentFragment();
    if (view === "series") {
      for (const series of result.items) fragment.append(makeSeriesCard(series));
    } else {
      for (const item of result.items) fragment.append(makeChannelButton(item, () => openChannel(item)));
    }
    elements.grid.append(fragment);
    state.offset += result.items.length;
    elements.more.hidden = state.offset >= state.total;
    elements.more.textContent = state.seriesKey ? "Load more episodes" : "Load more";
    const noun = state.seriesKey ? "episodes" : "series";
    elements.count.textContent = `${state.total.toLocaleString()} ${noun}${state.offset ? ` · ${state.offset.toLocaleString()} loaded` : ""}`;
    if (state.total === 0) showStatus(state.configured ? "No library items match this filter." : "Connect to your Xtream server to load a playlist.");
    else showStatus("");
  } catch (error) {
    showStatus(error.message, true);
    if (!append) elements.count.textContent = "Library unavailable";
  } finally {
    state.loading = false;
    elements.more.disabled = false;
    if (state.reloadPending) {
      state.reloadPending = false;
      loadPage(false);
    }
  }
}

async function loadPage(append = false, focusId = null) {
  if (state.categoryRoot === "on-demand" && state.contentView !== "channels") return loadLibrary(append);
  if (state.loading) {
    if (!append) {
      state.reloadPending = true;
      if (focusId !== null) state.pendingFocusId = focusId;
    }
    return;
  }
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
      q: state.query,
      categoryParent: state.categoryParent,
      categoryRoot: state.categoryRoot,
      sort: state.sort,
      ...(focusId === null ? {} : { focusId: String(focusId) })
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
    if (state.reloadPending) {
      state.reloadPending = false;
      const focusId = state.pendingFocusId;
      state.pendingFocusId = null;
      loadPage(false, focusId);
    }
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
    state.maxConnections = result.maxConnections || 1;
    state.downloadLimitGb = result.downloadLimitGb || 20;
    elements.maxConnections.value = String(state.maxConnections);
    elements.liveBufferMb.value = String(result.liveBufferMb || 256);
    elements.downloadLimitGb.value = String(state.downloadLimitGb);
    state.categories = result.categories;
    state.favorites = result.favorites;
    state.recentlyPlayed = Array.isArray(result.recentlyPlayed) ? result.recentlyPlayed : [];
    renderCategories();
    renderFavorites();
    renderRecentlyPlayed();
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
          state.favorites = updated.favorites;
          state.recentlyPlayed = Array.isArray(updated.recentlyPlayed) ? updated.recentlyPlayed : [];
          renderCategories();
          renderFavorites();
          renderRecentlyPlayed();
          result.error = updated.error;
          result.hasCache = updated.hasCache;
        } catch (error) {
          result.error = error.message;
        }
      }
    }
    await refreshDownloads();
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

elements.categorySearch.addEventListener("input", () => {
  state.categoryQuery = elements.categorySearch.value;
  renderCategories();
});

elements.categoryModeOnDemand.addEventListener("click", () => selectCategory("All", "", "on-demand"));
elements.categoryModeLiveTv.addEventListener("click", () => {
  state.contentView = "channels";
  state.seriesKey = "";
  selectCategory("All", "", "live-tv");
});

elements.libraryViews.addEventListener("click", event => {
  const view = event.target.closest("[data-view]")?.dataset.view;
  if (!view || !["channels", "series"].includes(view)) return;
  state.contentView = view;
  state.seriesKey = "";
  state.query = "";
  elements.search.value = "";
  state.sort = view === "channels" ? "playlist" : "title-asc";
  renderLibraryControls();
  void loadPage(false);
});

elements.libraryBack.addEventListener("click", () => {
  state.seriesKey = "";
  state.offset = 0;
  renderLibraryControls();
  void loadPage(false);
});

elements.channelSort.addEventListener("change", () => {
  state.sort = elements.channelSort.value;
  loadPage(false);
});

elements.recentChannel.addEventListener("change", () => {
  const item = state.recentlyPlayed.find(entry => entry.favoriteKey === elements.recentChannel.value);
  elements.recentChannel.value = "";
  if (item) openChannel(item, false);
});

elements.clearRecentHistory.addEventListener("click", async () => {
  elements.clearRecentHistory.disabled = true;
  try {
    const clearing = recentPlayQueue.then(() => api("/api/recently-played", { method: "DELETE" }));
    recentPlayQueue = clearing.catch(() => {});
    await clearing;
    state.recentlyPlayed = [];
    renderRecentlyPlayed();
    if (state.sort === "recently-played") await loadPage(false);
    showStatus("Recent playback history cleared.");
  } catch (error) {
    showStatus(error.message, true);
  } finally {
    elements.clearRecentHistory.disabled = state.recentlyPlayed.length === 0;
  }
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
    state.favorites = current.favorites;
    state.recentlyPlayed = Array.isArray(current.recentlyPlayed) ? current.recentlyPlayed : [];
    renderCategories();
    renderFavorites();
    renderRecentlyPlayed();
    await loadPage(false);
    showStatus(`Playlist refreshed · ${result.total.toLocaleString()} channels`);
  } catch (error) {
    showStatus(`${error.message}${state.total ? " Showing the last cached playlist." : ""}`, true);
  } finally {
    elements.refresh.disabled = false;
    elements.refresh.innerHTML = "<span aria-hidden=\"true\">↻</span> Refresh";
  }
});

elements.downloadsButton.addEventListener("click", () => {
  if (elements.downloadsPanel.hidden) void openDownloads().catch(error => showStatus(error.message, true));
  else closeDownloads();
});
elements.closeDownloads.addEventListener("click", closeDownloads);
elements.randomChannel.addEventListener("click", () => {
  if (["starting", "recording", "stopping"].includes(recordingInfo.status)) return;
  finishRandomPlayback();
  randomPlayback.active = true;
  elements.randomChannel.disabled = true;
  showStatus("Looking for an available channel…");
  void tryRandomChannel(randomPlaybackGeneration);
});

elements.connection.addEventListener("click", () => {
  elements.maxConnections.value = String(state.maxConnections);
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
elements.livePause.addEventListener("click", () => {
  if (livePausedAt === null) {
    livePausedAt = livePlaybackPosition();
    elements.player.pause();
  } else {
    const offset = livePausedAt;
    livePausedAt = null;
    startBufferedPlayback(offset);
  }
  renderLiveBuffer();
});
elements.liveGo.addEventListener("click", () => {
  livePausedAt = null;
  startBufferedPlayback();
  renderLiveBuffer();
});
elements.liveSeek.addEventListener("change", () => {
  if (!liveBufferInfo?.ready) return;
  const offset = liveBufferInfo.oldestOffset + Number(elements.liveSeek.value);
  const edge = liveBufferInfo.liveOffset - 3;
  livePausedAt = null;
  startBufferedPlayback(offset >= edge ? null : offset);
  renderLiveBuffer();
});
elements.startRecording.addEventListener("click", beginRecording);
elements.stopRecording.addEventListener("click", endRecording);
window.addEventListener("pagehide", () => {
  if (!playbackSessionId) return;
  fetch(`/api/playback-sessions/${playbackSessionId}`, {
    method: "DELETE",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ clientId: playbackClientId }),
    keepalive: true
  });
});

function resizeColumn(column, width) {
  const layout = document.querySelector(".three-pane-layout");
  const handles = [...layout.querySelectorAll(".resize-handle")];
  const category = layout.children[0];
  const channels = layout.children[2];
  const layoutWidth = layout.clientWidth;
  const categoryWidth = category.getBoundingClientRect().width;
  const channelsWidth = channels.getBoundingClientRect().width;
  const minimum = column === 0 ? 140 : 180;
  const otherWidth = column === 0 ? channelsWidth : categoryWidth;
  const maximum = layoutWidth - 16 - otherWidth - 240;
  const adjusted = Math.max(minimum, Math.min(width, maximum));
  layout.style.setProperty(column === 0 ? "--category-width" : "--channels-width", `${adjusted / layoutWidth * 100}%`);
  handles[column].setAttribute("aria-valuenow", String(Math.round(adjusted)));
  handles[column].setAttribute("aria-valuemin", String(minimum));
  handles[column].setAttribute("aria-valuemax", String(Math.round(maximum)));
}

for (const [index, handle] of [...document.querySelectorAll(".resize-handle")].entries()) {
  handle.addEventListener("pointerdown", event => {
    const pane = handle.previousElementSibling;
    const startWidth = pane.getBoundingClientRect().width;
    const startX = event.clientX;
    handle.classList.add("dragging");
    handle.setPointerCapture(event.pointerId);
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", finish, { once: true });
    handle.addEventListener("pointercancel", finish, { once: true });
    function move(moveEvent) {
      resizeColumn(index, startWidth + moveEvent.clientX - startX);
    }
    function finish() {
      handle.classList.remove("dragging");
      handle.removeEventListener("pointermove", move);
    }
  });
  handle.addEventListener("keydown", event => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const pane = handle.previousElementSibling;
    const direction = event.key === "ArrowRight" ? 12 : -12;
    resizeColumn(index, pane.getBoundingClientRect().width + direction);
  });
}

elements.player.addEventListener("pause", () => {
  if (liveSourceSwitching || elements.liveControls.hidden || livePausedAt !== null || !isLiveItem(state.selectedItem)) return;
  livePausedAt = livePlaybackPosition();
  renderLiveBuffer();
});
elements.player.addEventListener("play", () => {
  if (liveSourceSwitching || elements.liveControls.hidden || livePausedAt === null || !isLiveItem(state.selectedItem)) return;
  const offset = livePausedAt;
  livePausedAt = null;
  startBufferedPlayback(offset);
});
elements.player.addEventListener("error", () => {
  if (elements.player.hidden) return;
  if (!playbackSessionId && state.selectedItem?.offlineUrl) {
    displayPlaybackFailure("This browser could not play the downloaded format or codec.", { reason: "offline_media_error", mediaError: elements.player.error });
    return;
  }
  if (!playbackSessionId) return;
  const source = elements.player.currentSrc || elements.player.src;
  if (source && !source.includes(`sessionId=${playbackSessionId}`)) return;
  const errorCode = elements.player.error?.code;
  if (errorCode === 1) return;
  if (errorCode === 2) {
    handlePlaybackFailure("network", "The browser lost its connection to the stream.", playbackGeneration, { reason: "media_element_error", mediaError: elements.player.error });
    return;
  }
  const message = errorCode === 4
    ? "This browser does not support the stream format. Try another channel or a browser that supports it."
    : "The stream could not be decoded. Its codec may not be supported by this browser.";
  handlePlaybackFailure("codec", message, playbackGeneration, { reason: "media_element_error", mediaError: elements.player.error });
});
elements.playbackSettingsForm.addEventListener("submit", async event => {
  event.preventDefault();
  const submit = elements.playbackSettingsForm.querySelector("button[type=submit]");
  submit.disabled = true;
  try {
    const maxConnections = Number(elements.maxConnections.value);
    const liveBufferMb = Number(elements.liveBufferMb.value);
    const downloadLimitGb = Number(elements.downloadLimitGb.value);
    await api("/api/settings", { method: "PUT", body: JSON.stringify({ maxConnections, liveBufferMb, downloadLimitGb }) });
    state.maxConnections = maxConnections;
    state.downloadLimitGb = downloadLimitGb;
    showStatus("Playback and download settings saved.");
  } catch (error) {
    showStatus(error.message, true);
  } finally {
    submit.disabled = false;
  }
});

elements.form.addEventListener("submit", async event => {
  event.preventDefault();
  const submit = elements.form.querySelector("button[type=submit]");
  submit.disabled = true;
  showStatus("Saving connection…");
  const credentials = {
    url: document.querySelector("#server-url").value.trim(),
    username: document.querySelector("#username").value.trim(),
    password: document.querySelector("#password").value,
    maxConnections: Number(elements.maxConnections.value)
  };
  try {
    await api("/api/credentials", { method: "POST", body: JSON.stringify(credentials) });
    state.configured = true;
    state.maxConnections = credentials.maxConnections;
    setConnectionPanel(false);
    const result = await api("/api/refresh", { method: "POST", body: "{}" });
    const current = await api("/api/state");
    state.categories = current.categories;
    state.favorites = current.favorites;
    state.recentlyPlayed = Array.isArray(current.recentlyPlayed) ? current.recentlyPlayed : [];
    renderCategories();
    renderFavorites();
    renderRecentlyPlayed();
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
pollRecordingStatus();
