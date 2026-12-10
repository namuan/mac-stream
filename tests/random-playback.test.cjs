const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../web/assets/app.js"), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element extends EventTarget {
  children = [];
  classList = { toggle() {}, remove() {} };
  dataset = {};
  buffered = { length: 0 };
  value = "";
  currentTime = 0;
  hidden = false;
  get childElementCount() { return this.children.length; }
  setAttribute() {}
  scrollIntoView() {}
  load() {}
  pause() {}
  play() { return Promise.resolve(); }
  removeAttribute(name) { delete this[name]; }
  append(...nodes) {
    for (const node of nodes) this.children.push(...(node.fragment ? node.children : [node]));
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.className?.split(" ").includes(selector.slice(1)) ? [child] : []),
      ...child.querySelectorAll(selector)
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}

const item = (id, name) => ({ id, name, favoriteKey: name, category: "Test", streamType: "mp4" });
const unavailable = item(1, "unavailable");
const available = item(2, "available");

async function setup(picks, enableMpegts = false) {
  const elements = new Map();
  const element = selector => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  const saved = [];
  let clearedHistory = 0;
  const exclusions = [];
  const sessions = [];
  const deletedSessions = [];
  const playerConfigs = [];
  const timers = new Map();
  const timerDelays = new Map();
  let timerId = 0;
  let itemLoad = null;
  const response = (data, ok = true) => ({ ok, text: async () => JSON.stringify(data) });
  const context = vm.createContext({
    document: {
      querySelector: element,
      querySelectorAll: () => [],
      createElement: () => new Element(),
      createDocumentFragment: () => Object.assign(new Element(), { fragment: true })
    },
    URL, URLSearchParams,
    window: {
      crypto: { randomUUID: () => "client-id" },
      location: { href: "http://localhost/" },
      addEventListener() {},
      ...(enableMpegts ? {
        mpegts: {
          Events: { ERROR: "error", STATISTICS_INFO: "statistics" },
          isSupported: () => true,
          createPlayer: config => {
            playerConfigs.push(config);
            return { on() {}, attachMediaElement() {}, load() {}, play: () => Promise.resolve(), pause() {}, unload() {}, detachMediaElement() {}, destroy() {} };
          }
        }
      } : {})
    },
    performance: { now: () => Date.now() },
    setTimeout: (callback, delay = 0) => {
      const id = ++timerId;
      timers.set(id, callback);
      timerDelays.set(id, delay);
      return id;
    },
    clearTimeout: id => { timers.delete(id); timerDelays.delete(id); },
    fetch: async (url, { method, body }) => {
      if (url === "/api/state") return response({ configured: true, hasCache: true, categories: [], favorites: [] });
      if (url === "/api/recording") return response({ status: "idle" });
      if (url === "/api/downloads") return response({ items: [], usedBytes: 0, limitBytes: 1024, freeBytes: 1024 });
      if (url.startsWith("/api/live-buffer/")) return response({ ready: true, oldestOffset: 0, liveOffset: 30, availableSeconds: 30, closed: false });
      if (url.startsWith("/api/items?")) {
        if (itemLoad) await itemLoad;
        return response({ total: 1, items: [available] });
      }
      if (url === "/api/random-channel" && method === "POST") {
        exclusions.push(JSON.parse(body).excludeIds);
        const pick = picks[exclusions.length - 1];
        return pick ? response(pick) : response({ error: "No untried channels remain." }, false);
      }
      if (url === "/api/playback-sessions" && method === "POST") {
        const sessionId = `session-${sessions.length + 1}`;
        sessions.push(sessionId);
        return response({ sessionId });
      }
      if (url.startsWith("/api/playback-sessions/") && method === "DELETE") deletedSessions.push(url.split("/").pop());
      if (url.startsWith("/api/recently-played/") && method === "POST") saved.push(url.split("/").pop());
      if (url === "/api/recently-played" && method === "DELETE") clearedHistory += 1;
      return response({});
    }
  });
  vm.runInContext(app, context, { filename: "app.js" });
  await flush();

  return {
    saved, exclusions, sessions, deletedSessions, playerConfigs, timers, timerDelays,
    clearHistory: () => element("#clear-recent-history").dispatchEvent(new Event("click")),
    clearedHistory: () => clearedHistory,
    status: element("#status"),
    diagnostics: element("#player-diagnostics"),
    diagnosticsContent: element("#diagnostics-content"),
    showStatus: (message, isError) => vm.runInContext(`showStatus(${JSON.stringify(message)}, ${Boolean(isError)})`, context),
    statusDismissTimer: () => vm.runInContext("statusDismissTimer", context),
    pendingActionTimers: () => [...timers.keys()].filter(id => id !== vm.runInContext("statusDismissTimer", context)).length,
    fail: code => {
      element("#video-player").error = { code, message: "Failed at https://user:pass@provider.example/live?token=secret" };
      element("#video-player").dispatchEvent(new Event("error"));
    },
    setRecordingStatus: status => vm.runInContext(`recordingInfo.status = ${JSON.stringify(status)}`, context),
    adaptiveStashSize: () => vm.runInContext("adaptiveStashInitialSize", context),
    runNextTimer: () => {
      const statusTimer = vm.runInContext("statusDismissTimer", context);
      const [id, callback] = [...timers.entries()].find(([timerId]) => timerId !== statusTimer);
      timers.delete(id);
      timerDelays.delete(id);
      callback();
    },
    pauseItemLoad: () => {
      let release;
      itemLoad = new Promise(resolve => { release = resolve; });
      return () => { itemLoad = null; release(); };
    },
    player: element("#video-player"),
    livePause: element("#live-pause"),
    liveGo: element("#live-go"),
    liveSeek: element("#live-seek"),
    liveStatus: element("#live-buffer-status"),
    play: item => {
      context.testItem = item;
      return vm.runInContext("playItem(testItem, false)", context);
    },
    startRandom: () => element("#random-channel-button").dispatchEvent(new Event("click")),
    close: () => element("#close-player").dispatchEvent(new Event("click")),
    playManually: () => element("#grid").querySelector(".channel-play").dispatchEvent(new Event("click")),
    recentOptions: () => element("#recent-channel").children.slice(1).map(option => option.value),
    bufferEvent: event => element("#video-player").dispatchEvent(new Event(event))
  };
}

test("error banners dismiss automatically without an older timer hiding a newer message", async () => {
  const ui = await setup([]);
  ui.showStatus("First error", true);
  const firstTimer = ui.statusDismissTimer();
  assert.equal(ui.timerDelays.get(firstTimer), 8000);
  ui.showStatus("Second error", true);
  assert.equal(ui.timers.has(firstTimer), false);
  assert.equal(ui.status.textContent, "Second error");
  ui.timers.get(ui.statusDismissTimer())();
  assert.equal(ui.status.hidden, true);
  assert.equal(ui.status.textContent, "");
});

test("a random retry saves only the channel that starts, even after repeated playing events", async () => {
  const ui = await setup([unavailable, available]);
  ui.startRandom();
  await flush();
  assert.equal(ui.player.src, "/api/stream/1?sessionId=session-1");
  assert.deepEqual(ui.saved, []);

  ui.timers.values().next().value();
  await flush();
  assert.equal(ui.player.src, "/api/stream/2?sessionId=session-2");
  assert.deepEqual(ui.exclusions, [[], [1]]);
  assert.deepEqual(ui.saved, []);

  ui.player.dispatchEvent(new Event("playing"));
  ui.player.dispatchEvent(new Event("playing"));
  await flush();
  assert.deepEqual(ui.saved, ["available"]);
  assert.deepEqual(ui.recentOptions(), ["available"]);
  assert.equal(ui.timers.size, 0);
});

test("recent playback history can be cleared from the UI", async () => {
  const ui = await setup([]);
  ui.playManually();
  await flush();
  assert.deepEqual(ui.recentOptions(), ["available"]);
  ui.clearHistory();
  await flush();
  assert.equal(ui.clearedHistory(), 1);
  assert.deepEqual(ui.recentOptions(), []);
});

test("exhausted random playback leaves history empty", async () => {
  const ui = await setup([unavailable]);
  ui.startRandom();
  await flush();
  ui.player.dispatchEvent(new Event("error"));
  await flush();
  assert.deepEqual(ui.exclusions, [[], [1]]);
  assert.deepEqual(ui.saved, []);
});

test("closing the player before random playback starts leaves history empty", async () => {
  const ui = await setup([available]);
  ui.startRandom();
  await flush();
  assert.equal(ui.player.src, "/api/stream/2?sessionId=session-1");
  ui.close();
  ui.player.dispatchEvent(new Event("playing"));
  await flush();
  assert.deepEqual(ui.saved, []);
  assert.equal(ui.timers.size, 0);
});

test("manual selection still saves immediately and cancels the random attempt", async () => {
  const ui = await setup([unavailable]);
  ui.startRandom();
  await flush();
  ui.playManually();
  await flush();
  assert.deepEqual(ui.saved, ["available"]);
  assert.equal(ui.player.src, "/api/stream/2?sessionId=session-2");
  ui.player.dispatchEvent(new Event("playing"));
  await flush();
  assert.deepEqual(ui.saved, ["available"]);
});

test("a previous stream's playing event does not count while the same random channel is loading", async () => {
  const ui = await setup([available]);
  ui.playManually();
  await flush();
  const resume = ui.pauseItemLoad();
  ui.startRandom();
  await flush();
  ui.player.dispatchEvent(new Event("playing"));
  await flush();
  assert.deepEqual(ui.saved, ["available"]);

  resume();
  await flush();
  ui.player.dispatchEvent(new Event("playing"));
  await flush();
  assert.deepEqual(ui.saved, ["available", "available"]);
});

test("network recovery uses bounded exponential backoff", async () => {
  const ui = await setup([]);
  ui.playManually();
  await flush();

  for (const [index, delay] of [1000, 2000, 4000].entries()) {
    ui.fail(2);
    assert.match(ui.status.textContent, new RegExp(`attempt ${index + 1}/3`));
    assert.equal(ui.timerDelays.values().next().value, delay);
    ui.runNextTimer();
    await flush();
    assert.equal(ui.sessions.length, index + 2);
  }

  ui.fail(2);
  assert.match(ui.status.textContent, /after 3 retries/);
  assert.equal(ui.pendingActionTimers(), 0);
  assert.equal(ui.sessions.length, 4);
});

test("duplicate network errors schedule only one reconnect", async () => {
  const ui = await setup([]);
  ui.playManually();
  await flush();
  ui.fail(2);
  ui.fail(2);
  assert.equal(ui.pendingActionTimers(), 1);
  assert.match(ui.status.textContent, /attempt 1\/3/);
});

test("manual channel selection cancels a pending reconnect", async () => {
  const ui = await setup([]);
  ui.playManually();
  await flush();
  ui.fail(2);
  assert.equal(ui.pendingActionTimers(), 1);

  ui.playManually();
  await flush();
  assert.equal(ui.pendingActionTimers(), 0);
  assert.equal(ui.sessions.length, 2);
});

test("unsupported codecs are not retried", async () => {
  const ui = await setup([]);
  ui.playManually();
  await flush();
  ui.fail(3);
  assert.match(ui.status.textContent, /codec/i);
  assert.equal(ui.pendingActionTimers(), 0);
  assert.deepEqual(ui.deletedSessions, ["session-1"]);
  const report = JSON.parse(ui.diagnosticsContent.textContent);
  assert.equal(report.channel.name, "available");
  assert.equal(report.channel.streamType, "mp4");
  assert.equal(report.playback.errorCode, 3);
  assert.equal(report.playback.sessionId, "session-1");
  assert.match(report.playback.errorMessage, /\[redacted URL\]/);
  assert.doesNotMatch(JSON.stringify(report), /user:pass|token=secret/);
});

test("network failures during recording preserve the active playback session", async () => {
  const ui = await setup([]);
  ui.playManually();
  await flush();
  ui.setRecordingStatus("recording");
  ui.fail(2);
  assert.match(ui.status.textContent, /during recording/i);
  assert.equal(ui.pendingActionTimers(), 0);
  assert.deepEqual(ui.deletedSessions, []);
});

test("Live TV pause, rewind, resume, and Go Live reuse the active playback session", async () => {
  const ui = await setup([], true);
  await ui.play({ ...available, category: "Sports|Football", streamType: "mpegts" });
  await flush();
  assert.match(ui.liveStatus.textContent, /0:30 buffered/);
  assert.equal(ui.playerConfigs.length, 1);

  ui.livePause.dispatchEvent(new Event("click"));
  assert.equal(ui.livePause.textContent, "Resume");
  assert.equal(ui.playerConfigs.length, 1);

  ui.livePause.dispatchEvent(new Event("click"));
  assert.equal(ui.livePause.textContent, "Pause");
  assert.match(ui.playerConfigs[1].url, /\/api\/live-buffer\/2\/stream\?sessionId=session-1&offset=27/);

  ui.liveSeek.value = "5";
  ui.liveSeek.dispatchEvent(new Event("change"));
  assert.match(ui.playerConfigs[2].url, /offset=5/);

  ui.liveGo.dispatchEvent(new Event("click"));
  assert.doesNotMatch(ui.playerConfigs[3].url, /offset=/);
  assert.equal(ui.sessions.length, 1);
  assert.deepEqual(ui.deletedSessions, []);
});

test("low-buffer events increase stash size only up to its configured limit", async () => {
  const ui = await setup([]);
  ui.playManually();
  await flush();
  for (let index = 0; index < 10; index += 1) ui.bufferEvent("waiting");
  assert.equal(ui.adaptiveStashSize(), 2 * 1024 * 1024);
  assert.equal(ui.timerDelays.values().next().value, 15000);
});
