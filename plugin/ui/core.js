// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// The page of the oeHoe plugin in OpenHop, served by OpenHop at /plugins/oehoe/. It talks only to OpenHop's
// own plugin API, with the login of the OpenHop dashboard (same origin): the status comes from runtime.json,
// which oeHoe rewrites every few seconds; the settings are config.json. Only what OpenHop itself cannot show
// or set is here. This file: the shared parts of all tabs (helpers, the API, the theme, the status signs,
// figures as on a measuring instrument, the tooltip and the formatting).
"use strict";

const ID = "oehoe";
const TOKEN_KEY = "pymc_jwt_token"; // where the OpenHop dashboard keeps its login
// link: what the page itself knows about its news (app.js). null: what it shows is of now. {kind: "offline"}: OpenHop
// gives no answer; {kind: "login"}: the login has ended; {kind: "stale", plugin}: oeHoe no longer writes its state, and
// plugin is what OpenHop says of it (state, last_exit_code), or null.
const page = { runtime: {}, settings: null, tab: "overview", link: null };

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

// OpenHop's theme (cookie openhop_theme, set by its dashboard): "light" is the house style in light, every
// other theme of OpenHop is dark and gets the night variant. Without the cookie, the setting of the system.
// The button at the top of the page can deviate from it: that choice is kept in this browser only while it
// differs from OpenHop's theme, so choosing what OpenHop shows follows OpenHop again.
const THEME_KEY = "oehoe_theme"; // "light" or "dark": the choice made on this page
function openHopThemeId() {
  const m = document.cookie.match(/(?:^|;\s*)openhop_theme=([^;]+)/);
  if (!m) return null;
  try { return decodeURIComponent(m[1]); } catch (err) { return m[1]; } // a stray "%": as it is
}
function openHopDark() {
  const id = openHopThemeId();
  return id ? id !== "light" : !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
}
function ownTheme() {
  let v = null;
  try { v = localStorage.getItem(THEME_KEY); } catch (err) { /* no storage: OpenHop's theme */ }
  return v === "light" || v === "dark" ? v : null;
}
function setOwnTheme(dark) {
  try {
    if (dark === openHopDark()) localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY, dark ? "dark" : "light");
  } catch (err) { /* no storage: for this visit only */ }
}
function applyTheme() {
  const own = ownTheme();
  document.documentElement.classList.toggle("dark", own ? own === "dark" : openHopDark());
}
(function startTheme() {
  const own = ownTheme();
  if (own) setOwnTheme(own === "dark"); // dropped when OpenHop shows the same by now
  applyTheme();
})();

// An element: h("div", "class", child, ...) or h("a", {href, class, text, onclick}, child, ...).
function h(tag, props, ...kids) {
  const node = document.createElement(tag);
  if (typeof props === "string") node.className = props;
  else if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k === "dataset") Object.assign(node.dataset, v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
  }
  for (const kid of kids.flat()) {
    if (kid !== null && kid !== undefined && kid !== false) node.append(kid instanceof Node ? kid : String(kid));
  }
  return node;
}

const SVG_NS = "http://www.w3.org/2000/svg";
function svg(tag, attrs, text) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
  if (text !== undefined) node.textContent = text;
  return node;
}

// options.timeout: how long the whole answer may take, in ms. Without it the browser waits as long as it likes, which
// is minutes for a Pi that lost its power: what the page reads by itself, again and again, gives one (READ_TIMEOUT_MS).
const READ_TIMEOUT_MS = 10000;
async function api(path, options = {}) {
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) {
    $("#login").hidden = false;
    throw new Error("not logged in");
  }
  const headers = Object.assign({ Authorization: "Bearer " + token }, options.headers || {});
  const init = Object.assign({}, options, { headers });
  delete init.timeout;
  const offline = () => Object.assign(new Error("No connection with OpenHop"), { offline: true });
  let res, timer = 0, late = false;
  if (options.timeout && typeof AbortController === "function") {
    const stop = new AbortController();
    init.signal = stop.signal;
    timer = setTimeout(() => { late = true; stop.abort(); }, options.timeout);
  }
  let body;
  try {
    try {
      res = await fetch(path, init);
    } catch (err) { // no answer at all; what a browser calls it differs ("Failed to fetch", "Load failed")
      throw offline();
    }
    if (res.status === 401) {
      $("#login").hidden = false;
      throw new Error("not logged in");
    }
    body = await res.json().catch(() => ({}));
    if (late) throw offline(); // the answer began and never ended
  } finally {
    clearTimeout(timer);
  }
  // with the status of the answer: "not there" (404) is another matter than a fault inside OpenHop
  if (!res.ok || body.success === false) throw Object.assign(new Error(body.error || res.status + " " + res.statusText), { status: res.status });
  $("#login").hidden = true;
  return body;
}

// A receiver of an SX1302 board in words, the same on every tab. A board that names its receivers itself brings the
// words along (slots[].label, radios[].label).
const RECEIVER_WORDS = { multisf: "SX1302, every SF at once", lora_std: "SX1302, one SF", radio_b: "Radio B (SX1250)" };

// The TX powers of a board in words: "12–27" for steps of 1 dB, else each of them.
const powerSteps = (p) => (p.every((v, i) => i === 0 || v === p[i - 1] + 1) ? p[0] + "–" + p[p.length - 1] : p.join(", "));
// A sync word as OpenHop's configuration writes it: 0x12.
const hexWord = (v) => "0x" + Number(v).toString(16).toUpperCase().padStart(2, "0");

// What OpenHop can set for a channel, one entry per field of its radio screen: { key, label, can, more }. `can` is
// the limit in words and `more` what narrows it further (or null). OpenHop itself takes any value for a radio of
// oeHoe; oeHoe refuses what the channel cannot do. So everything here comes from what oeHoe checks with, as it says it
// in runtime.json (receiver_caps and the board): the page promises nothing that would be refused. With the bandwidth
// of the channel the distance to the RF centre is that of this bandwidth. null when the receiver is not known.
function channelLimits(receiver, board, c, bandwidthHz) {
  const r = ((c || {}).receivers || {})[receiver];
  if (!r) return null;
  const b = board || {};
  const every = c.every_channel || {};
  const sx1302 = (b.backend || "sx1302") === "sx1302";
  const or = (xs) => (xs.length > 1 ? xs.slice(0, -1).join(", ") + " or " + xs[xs.length - 1] : String(xs[0]));
  const band = Array.isArray(b.frequency_range_hz) && b.frequency_range_hz.length === 2 ? b.frequency_range_hz : null;
  const powers = Array.isArray(b.tx_powers_dbm) ? b.tx_powers_dbm : null;
  const sends = !!powers && powers.length > 0 && !b.receive_only && !r.receive_only;
  // the channels of an SX1302 that receive through one radio: they must fit around its RF centre
  const shared = sx1302 && c.shared_radio && c.shared_radio.receivers.includes(receiver) ? c.shared_radio.max_offset_hz : null;
  let near = null;
  if (shared) {
    const widths = r.bandwidths_hz.includes(bandwidthHz) ? [bandwidthHz] : r.bandwidths_hz;
    near = "at most " + or(widths.map((w) => shared[w] / 1000)) + " kHz" + (widths.length > 1 ? " (at " + or(widths.map((w) => w / 1000)) + " kHz)" : "")
      + " from the RF centre it shares with the other SX1302 channels";
  }
  const sfMore = [];
  const tx = sx1302 && sends ? c.tx : null; // every channel of an SX1302 board transmits through the SX1302
  if (tx && r.bandwidths_hz.includes(62500) && (tx.sf_62k5[0] > r.sf[0] || tx.sf_62k5[1] < r.sf[1])) {
    sfMore.push("at 62.5 kHz it transmits SF" + tx.sf_62k5[0] + "–" + tx.sf_62k5[1] + " only");
  }
  const cadFrom = sx1302 && sends ? ((c.receivers || {}).sx1261 || {}).cad_min_sf : null; // the check runs on the side radio
  if (cadFrom && r.sf[0] < cadFrom) sfMore.push("below SF" + cadFrom + " it transmits only with Check before sending (CAD) off");
  const range = (pair, text) => (Array.isArray(pair) && pair.length === 2 ? text(pair[0], pair[1]) : null);
  return [
    { key: "frequency", label: "Frequency", can: band ? "within " + band[0] / 1e6 + "–" + band[1] / 1e6 + " MHz" : null, more: near },
    { key: "bandwidth", label: "Bandwidth", can: or(r.bandwidths_hz.map((w) => w / 1000)) + " kHz" + (r.bandwidths_hz.length === 1 ? " only" : "") },
    { key: "sf", label: "Spreading factor", can: "SF" + r.sf[0] + "–" + r.sf[1], more: sfMore.join("; ") || null },
    { key: "coding_rate", label: "Coding rate", can: range(every.coding_rate, (lo, hi) => "4/" + lo + "–4/" + hi) },
    { key: "tx_power", label: "TX power", can: !powers ? null : sends ? powerSteps(powers) + " dBm" : "not used: this board only receives",
      more: sends ? b.tx_power_note || null : null },
    { key: "preamble", label: "Preamble", can: range(every.preamble, (lo) => lo + " symbols or more") },
    { key: "sync_word", label: "Sync word", can: r.sync_words ? or(r.sync_words.map(hexWord)) + " only"
      : range(r.sync_word_range, (lo, hi) => hexWord(lo) + "–" + hexWord(hi)) },
    { key: "rx_boost", label: "RX boost", can: r.rx_boost ? "on or off" : null, more: "Radio RX Boosted Gain in OpenHop" },
  ].filter((row) => row.can).map((row) => Object.assign({ more: null }, row));
}

// The red bar under the navigation: one message per source, and each part of the page clears only its own ("state":
// reading oeHoe's state, every 5 s; "restart", "settings", "charts", "log": what the user asked there; "top", "tab":
// a fault of this page itself). A message stays until its source works again or the user closes it; with `retry` it
// has a button that tries once more.
const pageErrors = new Map();
function showError(err, source = "page", retry = null) {
  if (!err || String(err.message) === "not logged in") pageErrors.delete(source);
  else pageErrors.set(source, { text: String(err.message || err), retry });
  const box = $("#error");
  box.replaceChildren(...[...pageErrors].map(([key, e]) => h("div", "error-line", h("span", null, e.text),
    e.retry ? h("button", { type: "button", class: "button light small", onclick: () => { showError(null, key); e.retry(); } }, "Try again") : null,
    h("button", { type: "button", class: "close", "aria-label": "Close this message", title: "Close", onclick: () => showError(null, key) }, "×"))));
  box.hidden = !pageErrors.size;
}

// A fault while drawing must not leave an empty page without a word: an older script in the browser's memory after an
// update, or a part of oeHoe's state that this script does not expect. `part` names what was drawn ("top", "tab").
function drawFault(err, part) {
  if (typeof console !== "undefined") console.error(err);
  showError(new Error("This page could not show everything (" + String((err && err.message) || err)
    + "). Reload the page; if that does not help, report this text."), part);
}
function drawn(part, fn) {
  try {
    const done = fn();
    if (done && typeof done.then === "function") done.then(() => showError(null, part), (err) => drawFault(err, part));
    else showError(null, part);
    return true;
  } catch (err) {
    drawFault(err, part);
    return false;
  }
}

// ---------------------------------------------------------------- status signs: the decagon of the house style

const TONES = new Set(["good", "warn", "bad", "muted", "info"]);
const toneOf = (t) => (TONES.has(t) ? t : "muted");
const DECAGON = Array.from({ length: 10 }, (_, i) => {
  const a = (i * 36 * Math.PI) / 180;
  return (7 + 6.4 * Math.cos(a)).toFixed(2) + "," + (7 + 6.4 * Math.sin(a)).toFixed(2);
}).join(" ");

// A status sign; never alone: always next to a word that says the same.
function icon(tone, big) {
  const t = toneOf(tone);
  const node = svg("svg", { viewBox: "0 0 14 14", class: "icon" + (big ? " large" : ""), "aria-hidden": "true" });
  const ring = (attrs) => node.append(svg("polygon", Object.assign({ points: DECAGON, "stroke-width": big ? 0.8 : 1.3 }, attrs)));
  const line = (d, color, width) => node.append(svg("path", { d, fill: "none", stroke: color, "stroke-width": width || 1.5,
    "stroke-linecap": "round", "stroke-linejoin": "round" }));
  if (t === "good") {
    ring({ fill: "var(--good)", stroke: "var(--good)" });
    line("M4.4 7.2l1.8 1.8 3.5-3.7", "var(--surface)");
  } else if (t === "warn") {
    ring({ fill: "var(--surface)", stroke: "var(--warn)" });
    line("M7 4v3.6", "var(--warn)");
    node.append(svg("circle", { cx: 7, cy: 10, r: 0.85, fill: "var(--warn)" }));
  } else if (t === "bad") {
    ring({ fill: "var(--surface)", stroke: "var(--bad)" });
    line("M4.9 4.9l4.2 4.2M9.1 4.9l-4.2 4.2", "var(--bad)");
  } else if (t === "info") {
    ring({ fill: "var(--surface)", stroke: "var(--accent)" });
    line("M7 6.4v3.6", "var(--accent)");
    node.append(svg("circle", { cx: 7, cy: 4.4, r: 0.85, fill: "var(--accent)" }));
  } else {
    ring({ fill: "var(--surface)", stroke: "var(--line2)" });
    node.append(svg("circle", { cx: 7, cy: 7, r: 1.4, fill: "var(--muted)" }));
  }
  return node;
}

// A status with its sign: st("good", "connected").
function st(tone, text) {
  return h("span", "st " + toneOf(tone), icon(tone), h("span", { text }));
}

// The decagon of the labels (the kicker of a page or a section): the regular decagon around the eyes of the logo,
// with a corner on the left and on the right, as in the house style.
function labelIcon() {
  const node = svg("svg", { viewBox: "0 0 13 13", "aria-hidden": "true" });
  node.append(svg("polygon", { points: "12.40,6.50 11.27,9.97 8.32,12.11 4.68,12.11 1.73,9.97 0.60,6.50 1.73,3.03 4.68,0.89 8.32,0.89 11.27,3.03",
    fill: "none", stroke: "var(--accent)", "stroke-width": 1.2 }));
  node.append(svg("circle", { cx: 6.5, cy: 6.5, r: 2, fill: "var(--accent)" }));
  return node;
}
const label = (text) => h("div", "label", labelIcon(), text);

// ---------------------------------------------------------------- figures as on a measuring instrument
// Straight lines with round ends, like the E and the H of the word mark; the same drawing as the oeHoe site.

// was: what stood there at the last drawing; each character that differs from it draws itself (style.css, .seg path.draw).
function segment(text, height, was) {
  const hgt = height || 30;
  const sw = hgt * 0.1;
  const gap = hgt * 0.2;
  let x = 0;
  const paths = [];
  const chars = [...String(text)];
  const old = typeof was === "string" ? [...was] : null;
  for (const [i, ch] of chars.entries()) {
    const anew = !!old && old[old.length - (chars.length - i)] !== ch; // counted from the right: the units stay the units
    const w = /[0-9OF]/.test(ch) ? hgt * 0.52 : ch === "," || ch === "." ? hgt * 0.14 : ch === " " ? hgt * 0.22 : hgt * 0.42;
    const L = x, R = x + w, T = 0, M = hgt / 2, B = hgt, xm = x + w / 2;
    const d = {
      0: `M${L} ${T}H${R}V${B}H${L}Z`, 1: `M${xm - w * 0.3} ${T + w * 0.3}L${xm} ${T}V${B}`, 2: `M${L} ${T}H${R}V${M}H${L}V${B}H${R}`,
      3: `M${L} ${T}H${R}V${B}H${L}M${L + w * 0.3} ${M}H${R}`, 4: `M${L} ${T}V${M}H${R}M${R} ${T}V${B}`,
      5: `M${R} ${T}H${L}V${M}H${R}V${B}H${L}`, 6: `M${R} ${T}H${L}V${B}H${R}V${M}H${L}`, 7: `M${L} ${T}H${R}V${B}`,
      8: `M${L} ${T}H${R}V${B}H${L}ZM${L} ${M}H${R}`, 9: `M${R} ${M}H${L}V${T}H${R}V${B}H${L}`,
      "−": `M${L} ${M}H${R}`, "-": `M${L} ${M}H${R}`, "+": `M${L} ${M}H${R}M${xm} ${M - w / 2}V${M + w / 2}`,
      O: `M${L} ${T}H${R}V${B}H${L}Z`, F: `M${R} ${T}H${L}V${B}M${L} ${M}H${L + w * 0.8}`,
      ",": `M${xm} ${B}L${xm - w * 0.55} ${B + hgt * 0.18}`, ".": `M${xm} ${B}L${xm} ${B + 0.01}`,
      "<": `M${R} ${M - w * 0.55}L${L} ${M}L${R} ${M + w * 0.55}`, ">": `M${L} ${M - w * 0.55}L${R} ${M}L${L} ${M + w * 0.55}`,
    }[ch];
    if (d) paths.push(svg("path", Object.assign({ d, "stroke-width": sw, pathLength: 1 }, anew ? { class: "draw" } : {})));
    x = R + gap;
  }
  const W = Math.max(0, x - gap);
  const H = hgt + 2 * sw + hgt * 0.2;
  const node = svg("svg", { class: "seg", viewBox: `${-sw} ${-sw} ${W + 2 * sw} ${H}`, width: W + 2 * sw, height: H,
    "aria-hidden": "true" });
  node.append(...paths);
  return node;
}

// A figure: a label in capitals, a large value with its unit, and what it is.
// value: a number or text; opts: {unit, note, tone, seg (height of instrument figures), key}
// key: a name of this figure that stays the same from one drawing to the next. With it a value that changed shows it:
// instrument figures draw their new digits, a plain number runs from the old value to the new one (motion.js).
function figure(name, value, opts = {}) {
  const box = h("div", "figure");
  box.append(h("div", "f-label", opts.tone && opts.tone !== "muted" ? icon(opts.tone) : null, name, info(opts.about)));
  const val = h("div", "f-value");
  const shown = value === null || value === undefined || value === "" ? "–" : value;
  if (opts.seg && shown !== "–" && /^(OFF|[<>−\-+0-9., ]+)$/.test(String(shown))) {
    const was = opts.key ? motion.before("d:" + opts.key, String(shown)) : undefined;
    val.append(segment(String(shown), opts.seg, motion.moving() ? was : null), h("span", "visually-hidden", String(shown)));
  } else {
    const number = h("span", { class: "f-number" + (shown === "–" ? " t-muted" : ""), text: shown });
    val.append(number);
    if (opts.key) motion.run(opts.key, number, String(shown));
  }
  if (opts.unit && shown !== "–") val.append(h("span", "f-unit", opts.unit));
  box.append(val);
  if (opts.note) box.append(h("div", "f-what", opts.note));
  return box;
}

// ---------------------------------------------------------------- the tooltip
// A small (i) next to a label or a heading keeps a longer explanation out of the way. A mouse shows it while it is
// over the sign; the keyboard while the sign has the focus. A click or a tap keeps it open, until the next click or
// tap (anywhere), Escape, or a scroll. The page is drawn anew every few seconds: an open explanation then moves on
// to the same sign in the new drawing (tooltips.rebind).

function info(text) {
  if (!text) return null;
  return h("button", { type: "button", class: "info", "aria-label": "About this", "aria-expanded": "false", "data-tip": text, text: "i" });
}

const tooltips = (function () {
  const tip = () => $("#tip");
  const sameTip = (text) => $$("[data-tip]").filter((e) => e.dataset.tip === text);
  let current = null; // the sign whose explanation shows
  let nth = 0; // which one it is among the signs with the same text, to find it again in a new drawing
  let pinned = false; // opened with a click or a tap: it stays when the pointer or the focus leaves
  let quiet = false; // the page itself moves the focus: that opens nothing
  let drawing = false; // the page is drawn anew: a sign that goes away closes nothing
  const place = (target) => {
    const box = tip();
    const r = target.getBoundingClientRect();
    const w = box.offsetWidth, hgt = box.offsetHeight;
    const left = Math.max(12, Math.min(r.left + r.width / 2 - w / 2, window.innerWidth - w - 12));
    let top = r.bottom + 8;
    if (top + hgt > window.innerHeight - 8) top = Math.max(8, r.top - hgt - 8);
    box.style.left = left + "px";
    box.style.top = top + "px";
  };
  const show = (target, pin) => {
    const box = tip();
    if (!box) return;
    if (current && current !== target) current.setAttribute("aria-expanded", "false");
    current = target;
    pinned = !!pin;
    nth = Math.max(0, sameTip(target.dataset.tip).indexOf(target));
    box.textContent = target.dataset.tip;
    box.hidden = false;
    place(target);
    target.setAttribute("aria-expanded", "true");
  };
  const hide = () => {
    if (current) current.setAttribute("aria-expanded", "false");
    current = null;
    pinned = false;
    if (tip()) tip().hidden = true;
  };
  const signOf = (e) => (e.target instanceof Element ? e.target.closest("[data-tip]") : null);
  // Only a real mouse hovers: a finger also sends "mouse over", just before its click.
  document.addEventListener("pointerover", (e) => {
    const t = signOf(e);
    if (t && e.pointerType === "mouse" && !(pinned && current === t)) show(t, false);
  });
  document.addEventListener("pointerout", (e) => {
    if (e.pointerType === "mouse" && !pinned && !drawing && current && signOf(e) === current) hide();
  });
  document.addEventListener("focusin", (e) => {
    const t = signOf(e);
    // the keyboard came here (a click also gives the focus, and then the click itself opens it)
    if (t && !quiet && current !== t && t.matches(":focus-visible")) show(t, false);
  });
  document.addEventListener("focusout", (e) => {
    // The focus went elsewhere; not: its sign was drawn anew.
    if (current && !drawing && signOf(e) === current && (e.relatedTarget || !pinned)) hide();
  });
  document.addEventListener("click", (e) => {
    const t = signOf(e);
    if (!t) { hide(); return; }
    e.preventDefault();
    if (current === t && pinned) hide(); else show(t, true);
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && current) hide(); });
  // The page moved under the explanation: it goes along with its sign, and goes away when the sign leaves the window.
  const follow = () => {
    if (!current || !current.isConnected) return;
    const r = current.getBoundingClientRect();
    if (r.bottom < 0 || r.top > window.innerHeight) hide(); else place(current);
  };
  window.addEventListener("scroll", follow, { passive: true });
  window.addEventListener("resize", follow);
  // After a new drawing: the explanation stays with the same sign, or goes when that sign is gone.
  const rebind = () => {
    if (!current || current.isConnected) return;
    const again = sameTip(current.dataset.tip)[nth];
    if (!again) { hide(); return; }
    current = again;
    again.setAttribute("aria-expanded", "true");
    place(again);
  };
  return {
    rebind,
    // Draw a part of the page anew with fn, and keep an open explanation with its sign.
    redraw(fn) { drawing = true; try { fn(); } finally { drawing = false; } rebind(); },
    // Move the focus without opening an explanation (the page puts the focus back after a new drawing).
    quietly(fn) { quiet = true; try { fn(); } finally { quiet = false; } },
  };
})();

// ---------------------------------------------------------------- formatting

const isNum = (v) => typeof v === "number" && isFinite(v);
// "1 packet", "2 packets": a count with its noun, singular for exactly one.
const count = (n, one, many) => fmtInt(n) + " " + (n === 1 ? one : many || one + "s");
// The size of a file: "640 kB", "12.4 MB", "500 MB", "1.5 GB" (steps of 1024, as the limits of oeHoe are set).
function fmtSize(bytes) {
  if (!isNum(bytes)) return "–";
  const mb = bytes / 1048576;
  if (mb < 1) return Math.ceil(bytes / 1024) + " kB";
  const fixed = (v) => (v < 99.95 ? v.toFixed(1) : String(Math.round(v)));
  return mb < 1023.5 ? fixed(mb) + " MB" : fixed(mb / 1024) + " GB";
}
// A real minus sign, as in print: −102.6 instead of -102.6.
const minus = (s) => String(s).replace(/^-/, "−");
function fmtInt(n) { return isNum(n) ? Math.round(n).toLocaleString("en-US") : "–"; }
// A measured value rounded for the page, without trailing zeros: -56.480000000000004 becomes −56.5.
function fmtRounded(v, decimals) { return String(Number(v.toFixed(decimals))); }
function fmtNum(v, decimals, unit) {
  if (!isNum(v)) return "–";
  return minus(decimals === undefined ? String(v) : v.toFixed(decimals)) + (unit ? " " + unit : "");
}
function fmtMHz(hz) { return hz ? (hz / 1e6).toFixed(3) + " MHz" : "–"; }
function fmtKHz(hz) { return hz ? hz / 1000 + " kHz" : "–"; }
const upFirst = (text) => (text.startsWith("oeHoe") ? text : text.charAt(0).toUpperCase() + text.slice(1)); // never "OeHoe"
// The same for an error of oeHoe; one that begins with the name of a setting ("tx.deadline_s must be ...") stays as it is:
// that name is written in small letters in the settings.
const errorText = (text) => (/^[a-z][a-z0-9]*[._]/.test(text) ? text : upFirst(text));
// Why lora_pkt_fwd was last restarted, in words ("lora_pkt_fwd had stopped"); "" when it never was.
const restartWhy = (hw) => hw.last_restart_why || hw.last_restart_reason || "";

function fmtDuration(s) {
  if (!isNum(s)) return "–";
  if (s < 120) return Math.round(s) + " s";
  if (s < 7200) return Math.round(s / 60) + " min";
  if (s < 172800) return (s / 3600).toFixed(1) + " h";
  return (s / 86400).toFixed(1) + " days";
}
function fmtAgo(epochS) {
  if (!isNum(epochS)) return null;
  const s = Math.max(0, Date.now() / 1000 - epochS);
  return s < 2 ? "just now" : fmtDuration(s) + " ago";
}
function fmtClock(when) {
  const d = typeof when === "number" ? new Date(when * 1000) : new Date(when);
  return isNaN(d) ? "" : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
}
// A moment by the clock of this browser, with its date when that is not today: "23 Dec 12:48:25".
function fmtMoment(when) {
  const d = typeof when === "number" ? new Date(when * 1000) : new Date(when);
  if (isNaN(d)) return "";
  const today = d.toDateString() === new Date().toDateString();
  return (today ? "" : d.toLocaleDateString("en-GB", { day: "numeric", month: "short" }) + " ") + fmtClock(when);
}
// A text of oeHoe with moments in UTC in it (2026-12-25T18:20:02Z): those by the clock of this browser too.
const localTimes = (text) => (typeof text === "string" ? text.replace(/\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ/g, (utc) => fmtMoment(utc)) : text);
const pct = (part, whole) => (isNum(part) && isNum(whole) && whole > 0 ? Math.round((100 * part) / whole) : null);
// The same as text: a part that is there but rounds to nothing reads as "<1" and not as "0", and "all but a few" as ">99".
function pctText(part, whole) {
  const p = pct(part, whole);
  return p === null ? null : p === 0 && part > 0 ? "<1" : p === 100 && part < whole ? ">99" : String(p);
}
// The keys of a sensor reading, as OpenHop knows them.
function fmtSensor(key, v) {
  if (!isNum(v)) return key + " " + v;
  if (key.endsWith("temperature_c")) return v.toFixed(1) + " °C";
  if (key === "bus_voltage_v") return v.toFixed(2) + " V";
  if (key === "current_ma") return Math.abs(v) >= 1000 ? (v / 1000).toFixed(2) + " A" : v.toFixed(0) + " mA";
  if (key === "power_mw") return Math.abs(v) >= 1000 ? (v / 1000).toFixed(2) + " W" : v.toFixed(0) + " mW";
  return key + " " + v;
}
// "SenseCAP M1 (868 MHz)": the name, and what is between the brackets.
function boardName(full) {
  const m = String(full || "").match(/^(.*?)\s*\((.*)\)\s*$/);
  return m ? [m[1], m[2]] : [String(full || "OpenHop plugin"), ""];
}

// The head of a tab: its label, a title and, on the right, a few facts.
function pageHead(kicker, title, detail, meta) {
  const left = h("div", null, kicker ? label(kicker) : null, h("h1", null, title, detail ? h("span", null, " " + detail) : null));
  const head = h("div", "head", left);
  if (meta) head.append(meta);
  return head;
}

// Panels in two columns that each stack on their own, so that a short panel leaves no hole next to a long one:
// sides[i] is 0 (left) or 1 (right); without sides the first, third, ... panel goes left. Narrow, they are one
// column again, in their own order (style.css, .grid.cols).
function columns(panels, sides) {
  const cols = [h("div", "col"), h("div", "col")];
  panels.forEach((p, i) => { p.style.order = String(i); cols[sides ? sides[i] : i % 2].append(p); });
  return cols;
}

// A section of a tab: the ruler of the house style, a label (null: none, where it would only repeat the title), a title
// and a note.
function section(kicker, title, sub, first) {
  const box = h("section", "section" + (first ? " first" : ""));
  const head = h("div", "section-head", h("div", null, kicker ? label(kicker) : null, title ? h("h2", null, title) : null));
  if (sub) head.append(sub instanceof Node ? sub : h("div", "sub", sub));
  box.append(head);
  return box;
}

// ---------------------------------------------------------------- the overall state of a board (board_page.health)

const healthOf = (rt) => (rt.board_page || {}).health || null;
// What that state says when something is wrong, for the top of every tab: {tone, text}, or null.
function healthAlarm(rt) {
  const health = healthOf(rt);
  return health && (health.tone === "bad" || health.tone === "warn") ? health : null;
}
// How long ago something began, by its time in UTC.
const fmtSince = (utc) => fmtDuration(Math.max(0, (Date.now() - new Date(utc)) / 1000));
// Next to something that is wrong: since when, and what to do about it. A command for the Pi stands alone in its box.
function helpFor(finding) {
  const long = fmtSince(finding.since_utc);
  const when = finding.times > 1 ? "Came back " + count(finding.times - 1, "time") + " in the last " + long + "." : "For " + long + ".";
  const command = /^On the Pi: (sudo .+)$/.exec(finding.todo || "");
  return command ? { how: when + " On the Pi: ", code: command[1] } : { text: [when, finding.todo].filter(Boolean).join(" ") };
}
// A command to run on the Pi, alone in its box: one click or tap selects exactly the command, and the button copies
// it. OpenHop's page is plain http, where the browser gives no clipboard: then the old way (select and "copy"); when
// that fails too, the command stays selected, ready to copy by hand. "Copied" outlives the next drawing of the page.
const copied = { text: null, at: 0 };
function command(text) {
  const code = h("code", { class: "command", text });
  const fresh = () => copied.text === text && Date.now() - copied.at < 4000;
  const button = h("button", { type: "button", class: "copy" + (fresh() ? " done" : ""), text: fresh() ? "Copied" : "Copy" });
  button.setAttribute("aria-label", "Copy this command");
  button.addEventListener("click", async () => {
    let ok = false;
    try {
      if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); ok = true; }
    } catch (err) { /* the old way, below */ }
    const sel = window.getSelection();
    if (!ok && sel) {
      const range = document.createRange();
      range.selectNodeContents(code);
      sel.removeAllRanges();
      sel.addRange(range);
      try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
      if (ok) sel.removeAllRanges();
    }
    if (ok) { copied.text = text; copied.at = Date.now(); }
    button.textContent = ok ? "Copied" : "Selected: copy it now";
    button.classList.toggle("done", ok);
  });
  return h("span", "command-box", code, button);
}

// What to do, under what is wrong: a sentence, or a command in a box of its own with a few words around it.
function howto(it) {
  if (it.code) return h("div", "howto", it.how || "", command(it.code), it.then || "");
  return it.text ? h("div", "howto", it.text) : null;
}

// A list of values: [label, value, {tone, note, tip}] rows; a value of undefined leaves the row out.
function values(rows) {
  const dl = h("dl", "values");
  for (const row of rows) {
    if (!row) continue;
    const [name, value, opts = {}] = row;
    if (value === undefined) continue;
    const empty = value === null || value === "";
    const dd = h("dd", empty ? "empty" : null);
    if (opts.tone && !empty && opts.tone !== "muted" && opts.tone !== "") dd.append(icon(opts.tone));
    const strong = opts.tone === "warn" || opts.tone === "bad";
    dd.append(h("span", { class: strong ? "t-" + opts.tone : null, text: empty ? "–" : value }));
    const rowEl = h("div", "row", h("dt", null, name, info(opts.tip)), opts.scale ? limitScale(opts.scale) : null, dd);
    if (opts.note) rowEl.append(h("div", "remark", opts.note));
    dl.append(rowEl);
  }
  return dl;
}

// A value on a line, with the limits that matter as ticks: how far it is from them. scale: {from, to, at, limits}.
function limitScale(scale) {
  const place = (v) => Math.max(0, Math.min(100, (100 * (v - scale.from)) / (scale.to - scale.from))).toFixed(2) + "%";
  const limits = scale.limits || [];
  const past = limits.filter((l) => scale.at >= l).length;
  return h("div", { class: "limit-scale" + (past ? past === limits.length && past > 1 ? " bad" : " warn" : ""), "aria-hidden": "true" },
    h("i", { class: "at", style: "width:" + place(scale.at) }),
    limits.map((l, i) => h("i", { class: "limit" + (i ? " last" : ""), style: "left:" + place(l) })));
}

// The links of the page go to the tabs: #overview, #settings, and so on.
const tabLink = (tab, text) => h("a", { class: "link", href: "#" + tab }, text + " ", h("i", null, "→"));

// Scrolls to an element of the page, below the navigation bar: at once when the page stands still (motion.js: "less
// motion" on the device, or the button of this page).
function scrollToId(id) {
  const node = document.getElementById(id);
  if (node) node.scrollIntoView({ behavior: motion.wanted() ? "smooth" : "auto", block: "start" });
}
// To a tab, and there to an element (drawn later when the tab loads its data first).
function goTo(tab, id) {
  page.anchor = id || null;
  if (location.hash === "#" + tab) { if (id) scrollToId(id); page.anchor = null; } else location.hash = tab;
}
function scrollToAnchor() {
  if (!page.anchor) return;
  const id = page.anchor;
  page.anchor = null;
  requestAnimationFrame(() => scrollToId(id));
}
