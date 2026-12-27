// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page: the tabs (one per address: #overview, #radios, ...), reading runtime.json every few
// seconds, and the state in the navigation bar. A board with an extension of its own has one tab more (board).
"use strict";

const TABS = ["overview", "radios", "board", "charts", "settings", "log"];
const RENDER = {
  overview: (rt) => renderOverview(rt),
  radios: (rt) => renderRadios(rt),
  board: (rt) => renderBoard(rt),
  settings: (rt) => syncDirect(rt),
};

// The tab of a board with an extension (board_page in runtime.json), under the name the extension gives it: only such a
// board has more to show than fits on Overview. While oeHoe starts it reports no board: the tab then stays as it was.
let boardTab = null; // its name, or null without one
function syncBoardTab(rt) {
  if (rt.board_page) boardTab = rt.board_page.title || "Board";
  else if (reports(rt)) boardTab = null;
  const a = $('.tabs a[data-tab="board"]');
  a.hidden = !boardTab;
  a.textContent = boardTab || "Board";
  if (!boardTab && page.tab === "board") location.hash = "overview"; // another board was chosen
  // The page was opened on this tab while oeHoe started: Overview stood in for it until the board reported.
  else if (boardTab && page.tab && page.tab !== currentTab()) showTab(currentTab());
}

function currentTab() {
  const t = location.hash.replace(/^#/, "");
  return TABS.includes(t) && (t !== "board" || boardTab) ? t : "overview";
}

function showTab(name) {
  page.tab = name;
  for (const a of $$(".tabs a")) {
    if (a.dataset.tab === name) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  for (const s of $$("main > section")) {
    s.hidden = s.dataset.tab !== name;
    // the tab that was chosen comes up, once (style.css; nothing with "less motion")
    s.classList.remove("rise");
    if (!s.hidden && motion.moving()) { void s.offsetWidth; s.classList.add("rise"); }
  }
  drawn("tab", () => {
    if (name === "charts") return loadCharts();
    if (name === "settings") return loadSettings();
    if (name === "log") return loadLog();
    return RENDER[name] ? RENDER[name](page.runtime) : undefined;
  });
  window.scrollTo(0, 0);
  if (name !== "settings") scrollToAnchor(); // that tab loads first, and then goes there itself (loadSettings)
  motion.settle();
  // Charts and Log are read more slowly: back on another tab the page reads at its own pace again. Not while a reading
  // is on its way: that one plans the next (at the pace of the tab that is open then), and a second question would go
  // out beside it.
  if (reading && !busy) readOn();
}

// The state at the top of every tab: that of oeHoe, what is wrong with the board, or that the Overview has something
// that needs attention (the same words as there; a click on the state goes there). Then the name of this page in the
// browser says it too, for a page that is open behind another one. A screen reader says the words aloud when they change
// and only then: they stand in a part of their own that is left alone as long as they are the same, with the running time
// beside it.
function renderLive(rt) {
  const [state, stateTone] = stateOf(rt);
  const alarm = stateTone === "good" ? healthAlarm(rt) : null;
  const items = stateTone === "good" && !alarm ? attentionItems(rt) : [];
  const needs = items.length ? (items.length === 1 ? "one thing needs" : items.length + " things need") + " attention" : "";
  const worst = items.length ? items[0].tone : null;
  const [text, tone] = alarm ? [alarm.text, alarm.tone]
    : [needs ? state + " · " + needs : state, worst === "bad" || worst === "warn" ? worst : stateTone];
  const box = $("#live");
  const up = !page.link && rt.uptime_s !== undefined ? " · " + fmtDuration(rt.uptime_s) : ""; // not of an old state
  if (live.box !== box) {
    Object.assign(live, { box, sign: h("span", "live-sign"), words: h("b", { "aria-live": "polite" }), beside: h("span"),
      tone: null, text: null, up: null });
    box.replaceChildren(live.sign, h("span", "live-text", live.words, live.beside));
  }
  const beside = alarm || needs ? "" : up;
  if (live.tone !== tone) live.sign.replaceChildren(icon(live.tone = tone));
  if (live.text !== text) live.words.textContent = live.text = text;
  if (live.up !== beside) live.beside.textContent = live.up = beside;
  box.title = page.link ? state : "oeHoe " + (rt.version || "") + ": " + state.toLowerCase() + up +
    (alarm ? ". " + text : needs ? ". " + upFirst(needs) + ": see the Overview" : "");
  document.title = alarm || needs || page.link ? text + " · oeHoe" : "oeHoe";
}
const live = { box: null }; // the parts of that state, kept from one drawing to the next

// The button for light or night, next to the state: its sign shows what a click gives, its tooltip why the page
// looks as it does. A choice that differs from OpenHop is kept in this browser (core.js) and marked with a dot.
function themeIcon(kind) {
  const node = svg("svg", { viewBox: "0 0 16 16", "aria-hidden": "true" });
  const pen = { fill: "none", stroke: "currentColor", "stroke-width": 1.4, "stroke-linecap": "round", "stroke-linejoin": "round" };
  if (kind === "sun") {
    node.append(svg("circle", Object.assign({ cx: 8, cy: 8, r: 2.9 }, pen)));
    for (let i = 0; i < 8; i++) {
      const a = (i * Math.PI) / 4, x = Math.cos(a), y = Math.sin(a);
      node.append(svg("path", Object.assign({ d: "M" + (8 + 5 * x).toFixed(2) + " " + (8 + 5 * y).toFixed(2) +
        "L" + (8 + 6.6 * x).toFixed(2) + " " + (8 + 6.6 * y).toFixed(2) }, pen)));
    }
  } else {
    node.append(svg("path", Object.assign({ d: "M13.5 9.2A6 6 0 1 1 6.8 2.5a4.7 4.7 0 0 0 6.7 6.7z" }, pen)));
  }
  return node;
}

function showThemeButton() {
  const b = $("#theme");
  const dark = document.documentElement.classList.contains("dark");
  const own = ownTheme() !== null;
  const now = dark ? "night" : "light", to = dark ? "light" : "night";
  const source = openHopThemeId() ? "as in OpenHop" : "as set on this computer";
  b.replaceChildren(themeIcon(dark ? "sun" : "moon"));
  b.classList.toggle("own", own);
  b.setAttribute("aria-label", "Switch to " + to);
  b.title = own ? "Switch to " + to + ", " + source + ". Now " + now + ": your own choice, in this browser."
    : "Switch to " + to + ". Now " + now + ", " + source + ".";
}

// Charts take their colours when they are drawn: the open ones are drawn again in the new theme.
function redrawCharts() {
  if (radioSpectrum && radioSpectrum.chart) { radioSpectrum.chart.destroy(); radioSpectrum.chart = null; }
  if (page.tab === "charts") loadCharts();
  else if (page.tab === "radios") renderTab();
}

$("#theme").addEventListener("click", () => {
  const dark = !document.documentElement.classList.contains("dark");
  setOwnTheme(dark);
  document.documentElement.classList.toggle("dark", dark);
  showThemeButton();
  redrawCharts();
  motion.apply(); // what the page draws itself takes the colours of the theme too
});
window.addEventListener("storage", (e) => { // the same choice in another tab of this page
  if (e.key !== THEME_KEY) return;
  applyTheme();
  showThemeButton();
  redrawCharts();
  motion.apply();
});
showThemeButton();

// The button that holds the page still, next to the one for light or night: its sign shows what a click gives (pause
// while the page moves, play while it stands still). Without a choice here the page does what the device asks ("less
// motion"); a choice that differs from the device is kept in this browser (motion.js) and marked with a dot.
function motionIcon(kind) {
  const node = svg("svg", { viewBox: "0 0 16 16", "aria-hidden": "true" });
  const pen = { fill: "none", stroke: "currentColor", "stroke-width": 1.4, "stroke-linecap": "round", "stroke-linejoin": "round" };
  if (kind === "pause") node.append(svg("path", Object.assign({ d: "M5.6 3.6v8.8M10.4 3.6v8.8" }, pen)));
  else node.append(svg("path", Object.assign({ d: "M5.4 3.4l6.6 4.6-6.6 4.6z" }, pen)));
  return node;
}

function showMotionButton() {
  const b = $("#motion");
  const on = motion.wanted();
  const ownChoice = motion.own() !== null;
  b.hidden = !motion.can;
  b.replaceChildren(motionIcon(on ? "pause" : "play"));
  b.classList.toggle("own", ownChoice);
  // one name and a state, as for every button that stays in: "Hold the page still, pressed" while it stands still
  b.setAttribute("aria-label", "Hold the page still");
  b.setAttribute("aria-pressed", on ? "false" : "true");
  const source = ownChoice ? "your own choice, in this browser" : motion.device() ? "as this device allows" : "as this device asks (less motion)";
  b.title = on ? "Hold the page still. Now the live parts move: " + source + "."
    : "Let the page move. Now everything stands still and changes with each reading: " + source + ".";
}
$("#motion").addEventListener("click", () => {
  motion.setOwn(!motion.wanted());
  renderTab();
});
motion.watch(showMotionButton); // also when the device changes its mind, or the choice is made in another tab of this page
showMotionButton();

// Is what the page shows still of now? While oeHoe runs it rewrites runtime.json every 5 s, with a new time in
// "updated". The clocks of this device and of the Pi may differ (a Pi without internet does not know the time), so
// that time is not held against the clock here: what counts is how long it has not changed. Then the page asks
// OpenHop what it knows of the plugin (running, stopped, failed, switched off), at most every 15 s.
const STALE_MS = 12000, ASK_MS = 15000;
// news.plugin: what OpenHop last said of the plugin, kept here and not with the state of the page: the answer can come
// while a later reading already set that state (see refreshStatus), and is still what the page knows of the plugin.
const news = { updated: undefined, since: performance.now(), asked: -ASK_MS, plugin: null, failed: 0, turn: 0, taken: 0 };
async function judgeNews(rt) {
  const now = performance.now();
  if (rt.updated !== news.updated) { news.updated = rt.updated; news.since = now; }
  const writes = rt.state === "running" || rt.state === "starting"; // every other state is written once
  if (!writes || now - news.since < STALE_MS) { news.plugin = null; return null; }
  if (now - news.asked >= ASK_MS) {
    news.asked = now;
    try { news.plugin = await api("/api/plugins/" + ID, { timeout: READ_TIMEOUT_MS }); } catch (err) { news.plugin = null; } // OpenHop does not say
  }
  return { kind: "stale", plugin: news.plugin };
}

// Two readings can be on their way at once (the page reads by itself, and again right after a setting was saved): only
// the answer to the newest question counts, so the page never goes back to an older state.
async function refreshStatus() {
  const turn = ++news.turn;
  try {
    const asked = motion.wall();
    const res = await api("/api/plugins/runtime?id=" + ID, { timeout: READ_TIMEOUT_MS });
    if (turn < news.taken) return; // a later question was answered first
    news.taken = turn;
    page.runtime = res.exists && res.runtime ? res.runtime : { state: "starting", error: "oeHoe has not reported yet" };
    motion.take(page.runtime, asked); // the moments of the last frames, and when oeHoe wrote this
    news.failed = 0;
    const link = await judgeNews(page.runtime);
    // Asking OpenHop about the plugin can take as long as a reading: a later question that was answered meanwhile says
    // how the page stands, and draws it.
    if (turn < news.taken) return;
    page.link = link;
    showError(null, "state");
  } catch (err) {
    if (turn < news.taken) return; // an older question that failed, after a newer one was answered
    news.taken = turn;
    motion.miss(); // the page keeps the plain pace until an answer comes again
    showError(err.offline ? err.message + ". Trying again…" : err, "state");
    news.failed += 1;
    const login = String(err.message) === "not logged in";
    // One refresh that fails says little (OpenHop restarts, a phone wakes up): the second one counts.
    if (!login && news.failed < 2) return;
    page.link = { kind: login ? "login" : "offline", error: err.offline ? "" : String(err.message || err) }; // what OpenHop answered
    showError(null, "state"); // the state says it, in words
  }
  const rt = page.runtime;
  drawn("top", () => { renderLive(rt); syncBoardTab(rt); });
  if (!page.link) await refreshGps(rt);
  renderTab();
  tooltips.rebind();
  motion.settle();
}

// The open tab is drawn anew on every refresh. Four things of the user outlive that:
// - a click: a refresh that comes while a mouse button or a finger is down waits until it is up, because an element
//   made anew under the pointer would lose the click;
// - a selection (a command that is being copied): the tab is not drawn anew while text in it is selected, for at most
//   30 s after the selection last changed;
// - the keyboard's place: the focus goes back to the same control, found by its kind, its text and its place among
//   its equals (every (i) has the same text). An open explanation stays with its sign (tooltips.redraw);
// - a table that was scrolled sideways (on a phone the tables are wider than the screen): it stays where it was.
// What is open (a <details>, the counters of a channel) stays open: each tab keeps that itself, from the toggle event.
const pointer = { down: 0, waiting: false }; // down: when the button went down, 0 when it is up
document.addEventListener("pointerdown", () => { pointer.down = Date.now(); }, true);
for (const type of ["pointerup", "pointercancel"]) {
  document.addEventListener(type, () => {
    pointer.down = 0;
    // after the click, and after the toggle event of a <details> it opened: that event comes a little later
    if (pointer.waiting) { pointer.waiting = false; setTimeout(renderTab, 50); }
  }, true);
}
const selection = { changed: 0 };
document.addEventListener("selectionchange", () => { selection.changed = Date.now(); });
function selecting(tab) {
  const sel = window.getSelection ? window.getSelection() : null;
  return !!sel && !sel.isCollapsed && !!sel.anchorNode && tab.contains(sel.anchorNode) && Date.now() - selection.changed < 30000;
}

// The controls of a tab that look the same as this one, in the order of the page.
function twins(tab, el) {
  const same = (e) => e.textContent.trim() === el.textContent.trim() && e.getAttribute("aria-label") === el.getAttribute("aria-label")
    && e.dataset.tip === el.dataset.tip;
  return [...tab.querySelectorAll(el.tagName)].filter(same);
}

function renderTab() {
  const render = RENDER[page.tab];
  if (!render || !page.runtime) return;
  if (pointer.down && Date.now() - pointer.down < 3000) { pointer.waiting = true; return; } // a lost "up" waits 3 s at most
  const tab = $("#tab-" + page.tab);
  if (selecting(tab)) return; // the next refresh draws it
  const had = document.activeElement;
  const nth = had && had !== document.body && tab.contains(had) ? twins(tab, had).indexOf(had) : -1;
  const scrolled = [...tab.querySelectorAll(".table-box")].map((box) => box.scrollLeft);
  drawn("tab", () => tooltips.redraw(() => {
    render(page.runtime);
    const boxes = [...tab.querySelectorAll(".table-box")];
    if (boxes.length === scrolled.length) boxes.forEach((box, i) => { if (scrolled[i]) box.scrollLeft = scrolled[i]; });
    if (nth >= 0 && !tab.contains(had)) {
      const same = twins(tab, had)[nth];
      if (same) tooltips.quietly(() => same.focus({ preventScroll: true }));
    }
  }));
}

window.addEventListener("hashchange", () => showTab(currentTab()));
// OpenHop opens this page in a new tab, without its own menu: a way back, unless this page is OpenHop's start page.
$("#back").hidden = !location.pathname.startsWith("/plugins/");

// The page reads the state again right after oeHoe wrote it (motion.wait: every 5 s, at the moment oeHoe writes), so
// what it shows is at most a moment older than what oeHoe knows. Charts and Log show nothing of it but the state at the
// top: every 15 s is enough there. One reading at a time: the next one is planned when this one is in.
// Whatever a reading or the drawing after it comes to, the page reads on.
let reading = 0, busy = false;
function read() {
  busy = true;
  const next = () => { busy = false; readOn(); };
  return refreshStatus().catch((err) => drawFault(err, "top")).then(next, next);
}
function readOn() {
  clearTimeout(reading);
  const slow = page.tab === "charts" || page.tab === "log";
  reading = setTimeout(read, slow ? 15000 : motion.wait());
}
busy = true;
const showFirst = () => { try { showTab(currentTab()); } catch (err) { drawFault(err, "tab"); } finally { busy = false; readOn(); } };
refreshStatus().catch((err) => drawFault(err, "top")).then(showFirst, showFirst); // also when saying what went wrong fails itself
// A page that comes back from behind another one reads at once: its timers ran slowly meanwhile. Not while a reading
// is on its way: that one plans the next.
document.addEventListener("visibilitychange", () => { if (!document.hidden && reading && !busy) { clearTimeout(reading); read(); } });
