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

async function setup(picks) {
  const elements = new Map();
  const element = selector => {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  };
  const saved = [];
  const exclusions = [];
  const sessions = [];
  const timers = new Map();
  let timerId = 0;
  let itemLoad = null;
  const response = (data, ok = true) => ({ ok, text: async () => JSON.stringify(data) });
  vm.runInNewContext(app, {
    document: {
      querySelector: element,
      querySelectorAll: () => [],
      createElement: () => new Element(),
      createDocumentFragment: () => Object.assign(new Element(), { fragment: true })
    },
    URL, URLSearchParams,
    window: { crypto: { randomUUID: () => "client-id" }, location: { href: "http://localhost/" }, addEventListener() {} },
    setTimeout: callback => { timers.set(++timerId, callback); return timerId; },
    clearTimeout: id => timers.delete(id),
    fetch: async (url, { method, body }) => {
      if (url === "/api/state") return response({ configured: true, hasCache: true, categories: [], favorites: [] });
      if (url === "/api/recording") return response({ status: "idle" });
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
      if (url.startsWith("/api/recently-played/") && method === "POST") saved.push(url.split("/").pop());
      return response({});
    }
  }, { filename: "app.js" });
  await flush();

  return {
    saved, exclusions, sessions, timers,
    pauseItemLoad: () => {
      let release;
      itemLoad = new Promise(resolve => { release = resolve; });
      return () => { itemLoad = null; release(); };
    },
    player: element("#video-player"),
    startRandom: () => element("#random-channel-button").dispatchEvent(new Event("click")),
    close: () => element("#close-player").dispatchEvent(new Event("click")),
    playManually: () => element("#grid").querySelector(".channel-play").dispatchEvent(new Event("click")),
    recentOptions: () => element("#recent-channel").children.slice(1).map(option => option.value)
  };
}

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
