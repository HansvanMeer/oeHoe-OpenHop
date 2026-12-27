// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page: what moves, and when.
//
// The page reads the state of oeHoe every few seconds; between two readings it knows nothing. What moves here still
// shows what the radio really did: oeHoe gives every frame and every packet of the last minutes with its moment
// ("recent" in runtime.json), and the page plays those moments back at their own speed, one reading behind. So a
// frame comes onto the strip when it came in, lasts as long as it was on the air, and each one shows once.
// Nothing moves for decoration, and nothing moves at all with "less motion" chosen on the device or on this page.
"use strict";

const MOTION_KEY = "oehoe_motion"; // "on" or "off": the choice made on this page; without one the device decides

const motion = (function () {
  // ---------------------------------------------------------------- may the page move?
  // A browser without animation frames (and the stand-in of the tests) shows everything still.
  const can = typeof requestAnimationFrame === "function" && typeof window.matchMedia === "function";
  const calm = can ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  const wall = () => (typeof performance === "object" && performance.timeOrigin ? performance.timeOrigin + performance.now() : Date.now());
  function own() {
    try {
      const v = localStorage.getItem(MOTION_KEY);
      return v === "on" || v === "off" ? v : null;
    } catch (err) { return null; }
  }
  const device = () => !(calm && calm.matches); // what the device asks for: true is "may move"
  const wanted = () => (own() ? own() === "on" : device());
  const moving = () => can && wanted() && !document.hidden;
  // The choice on this page; one that says the same as the device is not kept, so the page follows the device again.
  function setOwn(on) {
    try {
      if (on === device()) localStorage.removeItem(MOTION_KEY); else localStorage.setItem(MOTION_KEY, on ? "on" : "off");
    } catch (err) { /* a browser that keeps nothing: the choice lasts until the page is closed */ }
    apply();
  }
  // style.css stops every transition and animation under html.still. told: who wants to hear of it (the button in the header).
  let applied = null, told = null;
  function apply() {
    applied = wanted();
    if (document.documentElement && document.documentElement.classList) document.documentElement.classList.toggle("still", !applied);
    for (const p of pieces.values()) p.dirty = true;
    if (told) told();
    settle();
  }

  // ---------------------------------------------------------------- the moments oeHoe gave
  const KEEP_MS = 150000; // how long the page keeps a frame: longer than the widest strip shows
  const AHEAD_MS = 5000; // a moment this far after the one oeHoe wrote at cannot be of this oeHoe as it runs now
  const store = { has: false, last: 0, since: null, list: [], noise: [] };
  function merge(recent) {
    const col = {};
    (recent.fields || []).forEach((name, i) => { col[name] = i; });
    const rows = recent.entries || [];
    if (col.seq === undefined || col.t_ms === undefined || col.kind === undefined) return;
    const since = typeof recent.since_ms === "number" ? recent.since_ms : null;
    if (since !== store.since) { store.list = []; store.noise = []; store.last = 0; store.since = since; } // oeHoe was started again: its count too
    if (rows.length) {
      const top = rows[rows.length - 1][col.seq];
      if (top < store.last) { store.list = []; store.last = 0; } // a count that went back: the same
      for (const e of rows) {
        if (e[col.seq] <= store.last) {
          // Whether the second receiver had a frame of the first too, is known only a moment after the frame.
          const have = !e[col.second] && isNum(e[col.other]) && store.list.find((x) => x.seq === e[col.seq]);
          if (have) have.other = e[col.other];
          continue;
        }
        store.list.push({ seq: e[col.seq], t: e[col.t_ms], kind: e[col.kind], modem: e[col.modem], second: !!e[col.second],
          other: e[col.other], rssi: e[col.rssi_dbm], snr: e[col.snr_db], bytes: e[col.bytes], air: e[col.airtime_ms] || 0,
          node: e[col.node] });
      }
      store.last = top;
    }
    // Only what lies in the time the page keeps: nothing older, and nothing from after the moment oeHoe wrote (a clock
    // that was set back leaves such moments behind; oeHoe then starts its list again, this is for one that does not).
    // While the strip is held (hold) nothing goes that it shows.
    const horizon = Math.min(recent.now_ms, holding.t === null ? Infinity : holding.t) - KEEP_MS, ahead = recent.now_ms + AHEAD_MS;
    const inside = (e) => e.t >= horizon && e.t <= ahead;
    if (!store.list.every(inside)) store.list = store.list.filter(inside);
    // the noise floor of each receiver, once per reading of oeHoe
    const at = {};
    (recent.noise_fields || []).forEach((name, i) => { at[name] = i; });
    if (at.t_ms === undefined || at.modem === undefined || at.dbm === undefined) return;
    const newest = store.noise.length ? store.noise[store.noise.length - 1].t : -Infinity;
    for (const v of recent.noise || []) {
      if (v[at.t_ms] > newest) store.noise.push({ t: v[at.t_ms], kind: "noise", modem: v[at.modem], second: !!v[at.second], dbm: v[at.dbm], air: 0 });
    }
    if (!store.noise.every(inside)) store.noise = store.noise.filter(inside);
  }
  const entries = (modem) => store.list.filter((e) => e.modem === modem);
  const floors = (modem) => store.noise.filter((e) => e.modem === modem);
  // What went out on the other channels: the board has one antenna, so nothing comes in on this one meanwhile.
  const sentElsewhere = (modem) => store.list.filter((e) => e.kind === "sent" && e.modem !== modem);
  // The frames and packets that are on the air at moment t, or ended at most `after` ms before it.
  const active = (t, after) => store.list.filter((e) => t >= e.t - e.air && t <= e.t + after);
  // The moment the next frame or packet that the page knows of begins, after moment t (of this channel, or of any);
  // Infinity when it knows none.
  const next = (t, modem) => store.list.reduce((best, e) => {
    const start = e.t - e.air;
    return start > t && start < best && (modem === undefined || e.modem === modem) ? start : best;
  }, Infinity);

  // ---------------------------------------------------------------- the pointer on a mark holds the time
  // While the pointer is on a mark the strip and the scales stand still, so that the mark can be read; oeHoe is read on
  // meanwhile, and nothing is lost. When the pointer leaves the mark the strip runs to where it would have been, in
  // CATCH_MS. A short wait before that (LEAVE_MS) lets the pointer go from one mark to the next. A pointer that is left
  // on a mark holds it for HOLD_MAX_MS at most: what the page knows of longer ago would fill it.
  const HOLD_MAX_MS = 600000, LEAVE_MS = 250, CATCH_MS = 700;
  const holding = { t: null, part: null, entry: null, since: 0, leave: 0, run: null }; // run: {from, start} while it catches up
  const redraw = () => { for (const p of pieces.values()) p.dirty = true; settle(); };
  function hold(part, entry) {
    if (holding.leave) { clearTimeout(holding.leave); holding.leave = 0; }
    if (holding.t !== null && holding.entry === entry) return;
    if (holding.t === null) {
      const now = wall();
      const t = moving() ? playhead(now) : stillhead(now);
      if (t === null) return;
      Object.assign(holding, { t, since: now, run: null });
    }
    Object.assign(holding, { part, entry });
    redraw();
  }
  function letGo() {
    if (holding.leave) { clearTimeout(holding.leave); holding.leave = 0; }
    if (holding.t === null) return;
    const now = wall();
    if (moving()) holding.run = { from: holding.t, start: now };
    clock.shown = holding.t; clock.shownAt = now;
    const part = holding.part;
    Object.assign(holding, { t: null, part: null, entry: null });
    if (part) showMarkTip(part, null);
    redraw();
  }
  const leave = () => { if (holding.t !== null && !holding.leave) holding.leave = setTimeout(letGo, LEAVE_MS); };
  const paused = () => holding.t !== null;
  // The part whose mark holds the time is gone, its tab is, or it lasts too long: the time goes on.
  const holdEnds = (now) => holding.t !== null && (!showing(holding.part) || now - holding.since > HOLD_MAX_MS
    || !(store.list.includes(holding.entry) || store.noise.includes(holding.entry)));

  // ---------------------------------------------------------------- the clock of the strip
  // oeHoe writes its state every period (period_s in "recent"; 5 s). The page reads it right after: it looks a little
  // earlier each time until a reading brings nothing new, and then knows when oeHoe writes; from there it keeps that
  // pace, a fraction earlier each time, so it finds that moment again every two minutes. The strip runs one period and
  // a margin behind the Pi, so that every frame is known before its turn comes. The clocks of the Pi and of this device
  // may differ by any amount: only the difference between them counts, and that is measured (the smallest of the last
  // LAGS readings: the one that came soonest after its write).
  const PERIOD_MS = 5000, MARGIN_MS = 1300, STEP_MS = 400, BIAS_MS = 15, LAGS = 30;
  const clock = { base: PERIOD_MS, period: PERIOD_MS, periods: [], nowMs: null, at: 0, asked: 0, lags: [], late: 0, locked: false,
    same: 0, fresh: false, shown: null, shownAt: 0, missed: 0, doubt: false, over: 0 };
  const median = (list) => { const s = list.slice().sort((a, b) => a - b); return s[Math.floor(s.length / 2)]; };

  // A reading of runtime.json came in; asked: the moment the page asked for it (the answer takes a while to come).
  function take(rt, asked) {
    const r = rt && rt.recent;
    if (!r || typeof r.now_ms !== "number") { store.has = false; clock.fresh = false; return; }
    // An answer that is older than one the page already took (two questions were on their way, and the first came
    // last) says nothing new. The same oeHoe never writes an earlier moment after a later one: when its clock is set
    // back it starts its list again (another since_ms). It counts as a reading without an answer: the page keeps the
    // plain pace until news comes, where it would else ask again every quarter of a second for as long as OpenHop
    // gives the old answer.
    const back = store.has && clock.nowMs !== null ? clock.nowMs - r.now_ms : 0;
    if (back > 0 && back <= 20000 && (r.since_ms === undefined || r.since_ms === store.since)) { clock.missed += 1; return; }
    store.has = true;
    clock.missed = 0;
    const at = wall();
    clock.asked = typeof asked === "number" ? asked : at; // the next question is timed from this one, whatever the answers take
    const base = r.period_s > 0 ? r.period_s * 1000 : PERIOD_MS; // how often oeHoe says it writes
    if (base !== clock.base) { clock.base = base; clock.period = base; clock.periods = []; }
    clock.fresh = r.now_ms !== clock.nowMs;
    if (!clock.fresh) { clock.same += 1; return; } // read before oeHoe wrote again
    const step = clock.nowMs === null ? 0 : r.now_ms - clock.nowMs;
    if (step > 0.8 * base && step < 1.4 * base) { // one period, as the Pi measured it
      clock.periods.push(step);
      if (clock.periods.length > 9) clock.periods.shift();
      clock.period = median(clock.periods);
    }
    const lag = at - r.now_ms; // the difference of the two clocks, plus how long after the write this reading came
    const least = clock.lags.length ? Math.min(...clock.lags) : null;
    const found = clock.same > 0 && clock.same <= 3; // the reading before this one was too early: this one came right after a write
    if (least === null || Math.abs(lag - least) > 20000) clock.lags = []; // the first, or a clock was set by a lot
    else if (lag - least > 1200) {
      if (found) {
        // Right after a write and still this far off. When the page looked for the moment because its readings came
        // late, a clock was set: the old differences count no more. Else this one answer was slow, and says nothing.
        if (clock.doubt) clock.lags = [];
      } else if (!document.hidden) {
        // oeHoe writes at another moment now (a change of a setting does that), or one answer was slow: the second in
        // a row counts, and then the page looks for the moment again. Not behind another page: its timers run late.
        clock.late += 1;
        if (clock.late >= 2) { clock.locked = false; clock.doubt = true; }
      }
    } else clock.late = 0;
    clock.lags.push(lag);
    if (clock.lags.length > LAGS) clock.lags.shift();
    if (found) { clock.locked = true; clock.late = 0; clock.doubt = false; }
    // How much longer after its write this reading came than the margin of the strip allows for: the strip holds back
    // by that much, so that every frame is still known before its turn comes (playhead).
    clock.over = Math.max(0, lag - Math.min(...clock.lags) - MARGIN_MS);
    clock.same = 0;
    clock.nowMs = r.now_ms;
    clock.at = clock.asked;
    merge(r);
    wake();
  }

  // A reading that brought no answer (OpenHop restarts, a phone without a network, nobody logged in).
  function miss() { clock.missed += 1; }

  // How long until the page reads again, in ms.
  function wait() {
    if (!store.has || clock.nowMs === null) return clock.base; // an oeHoe that gives no moments, or none yet
    // Without an answer to the last question, or behind another page (its timers run late there), the page keeps the
    // plain pace: the moment oeHoe writes cannot be followed then. Neither can it when the last answer is this old,
    // whatever the reason: a page that asks ten times a second helps nobody.
    if (clock.missed || document.hidden || wall() - clock.asked > 2 * clock.base) return clock.base;
    // nothing new: oeHoe writes within a moment, or has stopped
    if (!clock.fresh) return clock.same > 3 ? clock.base : Math.max(100, STEP_MS - (wall() - clock.asked));
    const spent = wall() - clock.at; // the answer and drawing the page took this long
    return Math.max(250, clock.period - (clock.locked ? BIAS_MS : STEP_MS) - spent);
  }

  // The moment the strip shows, on the clock of the Pi; null without moments from oeHoe. It runs evenly: when the
  // estimate moves it catches up or holds back by at most four tenths of the speed, and only a large difference (a
  // clock that was set, a tab that slept) makes it jump.
  // The moment the strip aims for: one period and a margin behind the Pi, and further behind while the readings come
  // late after their write. Never past the moment oeHoe last wrote at: of what came after it the page knows nothing.
  const present = (now) => now - Math.min(...clock.lags); // the clock of the Pi now, as the page knows it
  const ahead = (now) => present(now) - clock.period - MARGIN_MS - clock.over;
  const aim = (now) => Math.min(ahead(now), clock.nowMs);
  // Has the strip shown all the page knows? Then it stands still at the last moment oeHoe told of, and nothing is "on
  // the air now" for the page. It happens when a reading fails or comes late; not while the readings come in.
  const held = (now) => store.has && !paused() && clock.lags.length > 0 && ahead(now) > clock.nowMs;
  // How long ago oeHoe last told the page anything, in ms, once that is longer than two readings; else 0. One reading
  // that fails says little; from the second one on the strip says that it has no news.
  const silence = (now) => {
    if (!store.has || !clock.lags.length || paused()) return 0;
    const age = present(now) - clock.nowMs;
    return age > 2 * clock.period + MARGIN_MS ? age : 0;
  };
  function playhead(now) {
    if (!store.has || !clock.lags.length) return null;
    if (paused()) { clock.shown = holding.t; clock.shownAt = now; return clock.shown; }
    const target = aim(now);
    if (holding.run) { // the pointer left the mark: on to where the strip would have been
      const u = (now - holding.run.start) / CATCH_MS;
      clock.shown = u >= 1 ? target : holding.run.from + (target - holding.run.from) * ease(u);
      clock.shownAt = now;
      if (u >= 1) holding.run = null;
      return clock.shown;
    }
    const dt = now - clock.shownAt;
    if (clock.shown === null || dt > 2000 || dt < 0 || Math.abs(target - clock.shown - dt) > 20000) clock.shown = target;
    else clock.shown += dt + Math.max(-0.4 * dt, Math.min(0.4 * dt, target - clock.shown - dt));
    if (clock.shown > clock.nowMs) clock.shown = clock.nowMs; // it stops where the news ends, however fast it came there
    clock.shownAt = now;
    return clock.shown;
  }
  // The same moment without the even running: for a page that stands still and shows each reading as it is.
  const stillhead = (now) => (!store.has || !clock.lags.length ? null : paused() ? holding.t : aim(now));
  // How long, by the clock of this device, until the strip shows moment m; Infinity when it does not get there by
  // itself (it stops where the news ends). The strip runs as fast as the clock, 1.4 times as fast while it catches
  // up with its aim and 0.6 times while it holds back (playhead).
  function until(m, now) {
    if (clock.shown === null || paused()) return Infinity;
    if (holding.run) return 0;
    const d = m - clock.shown;
    if (d <= 0) return 0;
    if (m > clock.nowMs) return Infinity;
    const gap = aim(now) - clock.shown;
    if (gap > 0) return d <= 3.5 * gap ? d / 1.4 : d - gap;
    if (gap < 0) return d <= -1.5 * gap ? d / 0.6 : d - gap;
    return d;
  }
  // How long, in ms, what the page knows of the news itself stays as it is: until the strip has shown all it knows
  // (held), then until it says so (silence); from then on its words count the seconds.
  function lasting(now) {
    if (!store.has || !clock.lags.length || paused()) return Infinity;
    const toHeld = clock.nowMs - ahead(now);
    if (toHeld >= 0) return toHeld + 1;
    const toSilence = 2 * clock.period + MARGIN_MS - (present(now) - clock.nowMs);
    return toSilence >= 0 ? toSilence + 1 : 250;
  }

  // ---------------------------------------------------------------- the parts that are drawn for every frame of the screen
  // A part (a canvas with its own drawing) outlives the redraws of its tab: the tab is made anew every few seconds, and
  // the part is put into the new drawing as it is. live(key, tab, make) gives the part of that key, made once.
  //
  // The screen is not asked for a frame while nothing moves. Each time a part is drawn it says how long it can do
  // without: 0 while something in it moves (the next frame of the screen), else the ms until the next thing it knows
  // of (a frame that begins, the strip that moves on by a pixel, a tick that fades). The page sleeps that long, a
  // second at most, and wakes at once for news, a tab that is drawn, a window that changes: so the browser comes to
  // rest on a page where the air is quiet, and a phone does not draw sixty times a second for nothing.
  const NAP_MS = 20, IDLE_MS = 1000; // a rest shorter than a frame or so is not worth a timer; the longest sleep
  const pieces = new Map();
  function live(key, tab, make) {
    let p = pieces.get(key);
    if (!p) {
      p = make();
      p.key = key;
      p.tab = tab;
      p.seen = true;
      if (typeof IntersectionObserver === "function" && p.node instanceof Element) {
        p.watch = new IntersectionObserver((list) => { p.seen = list[list.length - 1].isIntersecting; if (p.seen) wake(); });
        p.watch.observe(p.node);
      }
      pieces.set(key, p);
    }
    p.used = wall();
    wake(); // its tab is being drawn: what it shows may be another thing now
    return p;
  }
  const showing = (p) => p.tab === page.tab && p.node.isConnected;

  let raf = 0, nap = 0;
  function frame() {
    raf = 0;
    if (!moving()) {
      // a browser tells a change of "less motion" only to a page that did not look in between, and this one looks
      // again and again: so it sees the change here
      if (wanted() !== applied) apply();
      return;
    }
    const now = wall();
    if (holdEnds(now)) letGo();
    const t = playhead(now);
    let rest = Infinity, parts = 0; // how long the parts that show can do without a frame, and how many show
    for (const [key, p] of pieces) {
      if (!showing(p)) {
        if (now - p.used > 60000) { if (p.watch) p.watch.disconnect(); pieces.delete(key); } // its channel is gone
        continue;
      }
      if (!p.seen) continue; // scrolled out of the window
      parts += 1;
      const spare = p.draw(t, now, false);
      rest = Math.min(rest, typeof spare === "number" && spare > 0 ? spare : 0); // a part that does not say: the next frame
    }
    for (const [key, tw] of tweens) {
      const u = Math.min(1, (now - tw.start) / tw.ms);
      if (!tw.node.isConnected) { tweens.delete(key); continue; }
      const text = tw.fmt(u >= 1 ? tw.to : tw.from + (tw.to - tw.from) * ease(u));
      if (tw.node.textContent !== text) tw.node.textContent = text;
      if (u >= 1) tweens.delete(key); else rest = 0;
    }
    if (rest < NAP_MS) raf = requestAnimationFrame(frame);
    // Nothing moves now. While a part shows the page looks again within a second at most: the moment of the strip
    // then goes on evenly (playhead), and a change of "less motion" is seen. With no part in view it waits for wake().
    else if (parts) nap = setTimeout(() => { nap = 0; wake(); }, Math.min(rest, IDLE_MS));
  }
  function wake() {
    if (!can || raf || !moving()) return;
    if (nap) { clearTimeout(nap); nap = 0; }
    raf = requestAnimationFrame(frame);
  }

  // After a tab was drawn: a page that stands still shows each part once, as the reading left it; one that moves goes on.
  function settle() {
    if (!can) return;
    if (wanted() !== applied) { apply(); return; } // the device changed its mind and did not say so (see frame)
    if (moving()) { wake(); return; }
    const now = wall();
    if (holdEnds(now)) letGo();
    const t = stillhead(now);
    for (const p of pieces.values()) if (showing(p)) p.draw(t, now, true);
  }

  if (can) {
    document.addEventListener("visibilitychange", () => { if (!document.hidden) { for (const p of pieces.values()) p.dirty = true; wake(); } });
    window.addEventListener("resize", () => { for (const p of pieces.values()) { p.measure = true; p.dirty = true; } settle(); });
    if (calm && calm.addEventListener) calm.addEventListener("change", apply);
    window.addEventListener("storage", (e) => { if (e.key === MOTION_KEY) apply(); }); // the same choice in another tab of this page
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { for (const p of pieces.values()) p.dirty = true; settle(); });
  }

  // ---------------------------------------------------------------- what the page showed last, per value
  // The easing of the house style, cubic-bezier(.2, .7, .2, 1), for what the page draws itself.
  function ease(u) {
    if (u <= 0) return 0;
    if (u >= 1) return 1;
    let s = u;
    for (let i = 0; i < 6; i++) {
      const x = 0.6 * s * (1 - s) * (1 - s) + 0.6 * s * s * (1 - s) + s * s * s - u;
      const dx = 0.6 * (1 - s) * (1 - s) + 2.4 * s * s;
      if (Math.abs(x) < 1e-5 || dx < 1e-6) break;
      s = Math.max(0, Math.min(1, s - x / dx));
    }
    return 2.1 * s * (1 - s) * (1 - s) + 3 * s * s * (1 - s) + s * s * s;
  }

  const shown = new Map();
  // What stood under this key at the last drawing (undefined the first time), and keep what stands there now.
  function before(key, value) {
    const was = shown.get(key);
    shown.set(key, value);
    return was;
  }
  // Did the value under this key change since the last drawing? Not the first time, and never on a page that stands still.
  const turned = (key, value) => { const was = before(key, value); return was !== undefined && was !== value && moving(); };

  // A number that changed runs from its old value to its new one, once, in the time of the house style.
  const tweens = new Map();
  const NUMBER = /^([−-]?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?$/;
  function run(key, node, text) {
    const m = NUMBER.exec(text);
    const now = m ? { n: Number((m[1] ? "-" : "") + m[2].replace(/,/g, "") + (m[3] ? "." + m[3] : "")), decimals: (m[3] || "").length,
      grouped: m[2].includes(",") } : null;
    const was = before("n:" + key, now ? now.n : null);
    if (!now || typeof was !== "number" || was === now.n || !moving()) return;
    const fmt = (v) => v.toLocaleString("en-US", { minimumFractionDigits: now.decimals, maximumFractionDigits: now.decimals,
      useGrouping: now.grouped }).replace(/^-/, "−");
    node.textContent = fmt(was);
    tweens.set(key, { node, from: was, to: now.n, fmt, start: wall(), ms: 900 });
    wake();
  }

  return { can, wanted, moving, device, own, setOwn, apply, take, miss, wait, held, silence, entries, floors, sentElsewhere, hold, leave, letGo, paused,
    focus: () => holding.entry, active, next, until, lasting, live, settle, wake, ease,
    before, turned, run,
    has: () => store.has, watch: (fn) => { told = fn; }, moment: (now, still) => (still ? stillhead(now) : playhead(now)), clock, wall };
})();

motion.apply();

// ---------------------------------------------------------------- drawing on a canvas, in the colours of the theme

// The colours of the theme now, for a canvas (which knows no CSS variables).
let inks = null; // as read last, with the classes of the page they were read under (the theme is one of them)
function canvasInks() {
  const theme = String(document.documentElement.className || "");
  if (inks && inks.theme === theme) return inks;
  const s = getComputedStyle(document.documentElement);
  const v = (name) => s.getPropertyValue(name).trim();
  inks = { theme, accent: v("--accent"), fg: v("--fg"), fg2: v("--fg2"), muted: v("--muted"), line: v("--line"), line2: v("--line2"),
    tick: v("--tick"), warn: v("--s3"), surface: v("--surface"), mono: v("--mono"), sans: v("--sans") };
  return inks;
}

// The canvas of a part at the size of its box and the sharpness of the screen; null while it has no size (a hidden tab).
function canvasOf(p) {
  if (p.measure || !p.w) {
    const w = p.canvas.clientWidth;
    const dpr = window.devicePixelRatio || 1;
    if (!w) return null;
    if (w !== p.w || dpr !== p.dpr || p.height !== p.h) {
      p.w = w; p.dpr = dpr; p.h = p.height;
      p.canvas.width = Math.round(w * dpr);
      p.canvas.height = Math.round(p.height * dpr);
      p.dirty = true;
    }
    p.measure = false;
  }
  if (!p.ctx) p.ctx = p.canvas.getContext("2d");
  p.ctx.setTransform(p.dpr, 0, 0, p.dpr, 0, 0);
  return p.ctx;
}

// The decagon of the house style, as a path around (cx, cy).
function decagonPath(ctx, cx, cy, r) {
  ctx.beginPath();
  for (let i = 0; i < 10; i++) {
    const a = (i * 36 * Math.PI) / 180;
    const x = cx + r * Math.cos(a), y = cy + r * Math.sin(a);
    if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y);
  }
  ctx.closePath();
}

const clockText = (ms) => { const d = new Date(ms); return [d.getHours(), d.getMinutes(), d.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":"); };
const dbText = (v, unit) => (typeof v === "number" ? minus(fmtRounded(v, 1)) + " " + unit : null);

// What one frame or packet was, in words, for the explanation under the pointer. elsewhere: the name of the channel of a
// packet that went out on another one.
function entryWords(e, lane, elsewhere) {
  const at = ["Time", clockText(e.t)];
  const of = (what) => (lane === "Received" ? upFirst(what) : lane + ": " + what); // with one receiver its lane has no name of its own
  if (e.kind === "noise") return [of("noise floor"), at, ["Level", dbText(e.dbm, "dBm")]];
  const what = { frame: "received", crc: "CRC error", header: "header error" }[e.kind] || e.kind;
  return [
    e.kind === "sent" ? (elsewhere ? "Sent on " + elsewhere : "Sent") : of(what),
    at,
    typeof e.rssi === "number" ? ["RSSI", dbText(e.rssi, "dBm")] : null,
    typeof e.snr === "number" ? ["SNR", minus(fmtRounded(e.snr, 2)) + " dB"] : null,
    typeof e.bytes === "number" ? ["Length", count(e.bytes, "byte")] : null,
    e.air ? ["On the air", Math.round(e.air) + " ms"] : null,
    e.node ? ["From node", e.node] : null,
    typeof e.other === "number" && e.kind === "frame" ? ["Heard by", e.other ? "both radios" : "only " + lane] : null,
    elsewhere ? "Nothing comes in on this channel meanwhile." : null,
    e.kind === "crc" ? "Damaged, so not passed on." : null,
    e.kind === "header" ? "No frame followed." : null,
  ].filter(Boolean);
}

// The explanation of a mark on a canvas: a small box in the part itself, over the mark it belongs to.
function showMarkTip(p, hit) {
  const tip = p.tip;
  if (!hit) { if (!tip.hidden) tip.hidden = true; p.tipOf = null; return; }
  if (p.tipOf !== hit.e) {
    tip.replaceChildren(...entryWords(hit.e, hit.lane, hit.elsewhere).flatMap((line, i) => (Array.isArray(line)
      ? [h("span", "name", line[0]), h("span", "what", line[1])] : [h(i ? "p" : "b", null, line)])));
    p.tipOf = hit.e;
    tip.hidden = false;
  }
  const w = tip.offsetWidth, x = (hit.x0 + hit.x1) / 2;
  tip.style.left = Math.max(0, Math.min(p.w - w, x - w / 2)) + "px";
  tip.style.top = hit.y1 + 8 + "px";
}

// A pointer over a canvas with marks: the mark under it (p.hits, from the last drawing), a little wider than it is.
function markUnder(p, x, y) {
  let best = null;
  for (const hit of p.hits) {
    if (y < hit.y0 - 2 || y > hit.y1 + 2) continue;
    const d = x < hit.x0 ? hit.x0 - x : x > hit.x1 ? x - hit.x1 : 0;
    if (d <= 4 && (!best || d <= best.d)) best = Object.assign({ d }, hit);
  }
  return best;
}

// The pointer that comes onto a mark holds the time (motion.hold), and the one that leaves it lets go. Only a pointer that
// moves does: a mark that comes by under one that lies still does not stop the strip. A finger has no "over": a tap on a
// mark holds it until the next tap somewhere else.
function watchPointer(p) {
  const at = (ev) => { const r = p.canvas.getBoundingClientRect(); return [ev.clientX - r.left, ev.clientY - r.top]; };
  const look = (ev) => {
    const hit = markUnder(p, ...at(ev));
    if (hit) { showMarkTip(p, hit); motion.hold(p, hit.e); } else motion.leave();
  };
  p.canvas.addEventListener("pointermove", (ev) => { if (ev.pointerType !== "touch") look(ev); });
  p.canvas.addEventListener("pointerdown", look);
  p.canvas.addEventListener("pointerleave", (ev) => { if (ev.pointerType !== "touch") motion.leave(); });
}
if (motion.can) document.addEventListener("pointerdown", (ev) => { if (!(ev.target instanceof HTMLCanvasElement)) motion.letGo(); });

// The explanation of a mark that is still there stays with it; what is drawn anew may have moved it (another width).
function keepTip(p) {
  if (!p.tipOf) return;
  const hit = p.hits.find((x) => x.e === p.tipOf);
  if (hit && motion.focus() === p.tipOf) showMarkTip(p, hit); else showMarkTip(p, null);
}

// ---------------------------------------------------------------- the strip: what was on the air, by the clock
// The ruler of the house style is its time axis: a tick is a second, a long tick ten seconds. A frame is a bar that
// is as wide as it was on the air and as high as its SNR; it comes out of the line of now while it is received. One
// lane per receiver of the channel, and one for what the channel sent.

const AIR = { axis: 26, lane: 24, left: 86, right: 18, pps: 12, pulse: 900 };
const SNR_LOW_DB = -20, SNR_HIGH_DB = 12; // the lowest bar and the highest

function airPiece() {
  const canvas = h("canvas", { class: "air-canvas", role: "img" });
  const tip = h("div", { class: "mark-tip", role: "tooltip", hidden: true });
  const p = { node: h("div", "air", canvas, tip), canvas, tip, lanes: [], modem: 0, hits: [], height: AIR.axis + AIR.lane + 1, measure: true };
  // set({modem, lanes: [{kind: "first" | "second" | "sent", label}], names, words}): what this strip shows now; names: of
  // the channels by their number, for what went out on another one
  p.set = (cfg) => {
    p.modem = cfg.modem;
    p.lanes = cfg.lanes;
    p.names = cfg.names || [];
    p.height = AIR.axis + cfg.lanes.length * AIR.lane + 1;
    canvas.style.height = p.height + "px";
    canvas.setAttribute("aria-label", cfg.words);
    p.measure = true;
    p.dirty = true;
  };
  p.draw = (t, now, still) => drawAir(p, t, now, still);
  if (motion.can) watchPointer(p);
  return p;
}

const laneOf = (p, e) => p.lanes.findIndex((l) => l.kind === (e.kind === "sent" ? "sent" : e.second ? "second" : "first"));

// What a part gives back when it was drawn: how long it can do without the next frame, in ms (0: something moves).
function drawAir(p, t, now, still) {
  const ctx = canvasOf(p);
  if (!ctx) return Infinity;
  const w = p.w, dpr = p.dpr;
  const nowX = w - AIR.right, left = AIR.left, top = AIR.axis, bottom = top + p.lanes.length * AIR.lane;
  if (t === null) { ctx.clearRect(0, 0, w, p.h); p.hits = []; return Infinity; }
  const list = motion.sentElsewhere(p.modem).concat(motion.entries(p.modem)); // the first only show in a lane of what is sent
  const paused = motion.paused();
  const perMs = (AIR.pps * dpr) / 1000; // pixels of the screen the strip moves in a ms
  const shift = Math.round(t * perMs);
  // Without news from oeHoe the strip stands still at the last moment it knows of (held), and says so when it lasts.
  const held = motion.held(now), silent = motion.silence(now);
  const quiet = silent ? "No news for " + fmtDuration(silent / 1000) : paused ? "Paused" : "";
  const busy = !still && !held && !paused && list.some((e) => t >= e.t - e.air - 60 && t <= e.t + AIR.pulse + 60);
  // While nothing comes in the strip only moves on: until it is a pixel further, until the next frame of this channel
  // begins (a moment before, as above), or until the news itself changes.
  const spare = busy ? 0 : Math.min(motion.until((Math.floor(t * perMs + 0.5) + 0.5) / perMs, now), motion.until(motion.next(t + 60, p.modem) - 60, now),
    motion.lasting(now));
  if (!p.dirty && !busy && shift === p.shift && quiet === p.quiet && held === p.held) return spare;
  p.dirty = false;
  p.shift = shift;
  p.quiet = quiet;
  p.held = held;
  const ink = canvasInks();
  const snap = (x) => Math.round(x * dpr) / dpr;
  const X = (ms) => snap(nowX - ((t - ms) * AIR.pps) / 1000);
  ctx.clearRect(0, 0, w, p.h);
  ctx.lineWidth = 1;

  // the time axis: the ruler, moving with the clock. Its clock times leave room for the words "no news", beside the pointer.
  ctx.textBaseline = "alphabetic";
  ctx.font = "600 11px " + ink.sans;
  const timesEnd = nowX - 34 - (quiet ? ctx.measureText(quiet).width + 8 : 0);
  ctx.fillStyle = ink.line2;
  ctx.fillRect(left, top - 1, w - left, 1);
  ctx.font = "10.5px " + ink.mono;
  ctx.textAlign = "center";
  const firstS = Math.ceil((t - ((nowX - left) * 1000) / AIR.pps) / 1000), lastS = Math.floor(t / 1000);
  for (let s = firstS; s <= lastS; s++) {
    const x = X(s * 1000), long = new Date(s * 1000).getSeconds() % 10 === 0;
    ctx.fillStyle = ink.line2;
    ctx.fillRect(x, top - (long ? 9 : 5), 1, long ? 8 : 4);
    if (long && x > left + 30 && x < timesEnd) { ctx.fillStyle = ink.muted; ctx.fillText(clockText(s * 1000), x, 11); }
  }

  // the lanes
  ctx.fillStyle = ink.line;
  for (let i = 1; i <= p.lanes.length; i++) ctx.fillRect(left, top + i * AIR.lane, w - left, 1);

  // the marks, cut off where the names of the lanes begin
  const hits = [];
  let onAir = null;
  ctx.save();
  ctx.beginPath();
  ctx.rect(left, top, w - left, bottom - top);
  ctx.clip();
  for (const e of list) {
    const lane = laneOf(p, e);
    const start = e.t - e.air;
    if (lane < 0 || start > t || X(e.t) < left - 2) continue; // not of this strip, not begun yet, or out of the window
    const base = top + (lane + 1) * AIR.lane - 2;
    const x1 = X(Math.min(e.t, t)), x0 = Math.min(X(start), x1 - 2);
    let hgt = AIR.lane - 7, y;
    if (e.kind === "header") {
      hgt = 6; y = base - hgt;
      ctx.fillStyle = ink.muted;
      ctx.fillRect(x1 - 2, y, 2, hgt);
    } else if (e.kind === "sent") {
      y = base - hgt;
      if (e.modem === p.modem) { ctx.fillStyle = ink.fg; ctx.fillRect(x0, y, x1 - x0, hgt); }
      else { ctx.strokeStyle = ink.muted; ctx.strokeRect(x0 + 0.5, y + 0.5, Math.max(1, x1 - x0 - 1), hgt - 1); } // on another channel: open
    } else {
      const u = typeof e.snr === "number" ? Math.max(0, Math.min(1, (e.snr - SNR_LOW_DB) / (SNR_HIGH_DB - SNR_LOW_DB))) : 0;
      hgt = 4 + Math.round((AIR.lane - 11) * u); y = base - hgt;
      if (e.kind === "crc") {
        ctx.globalAlpha = 0.22; ctx.fillStyle = ink.warn; ctx.fillRect(x0, y, x1 - x0, hgt);
        ctx.globalAlpha = 1; ctx.strokeStyle = ink.warn; ctx.strokeRect(x0 + 0.5, y + 0.5, Math.max(1, x1 - x0 - 1), hgt - 1);
      } else {
        ctx.fillStyle = ink.accent;
        ctx.fillRect(x0, y, x1 - x0, hgt);
        if (e.other === 0) { ctx.beginPath(); ctx.arc((x0 + x1) / 2, y - 3.5, 2.2, 0, 2 * Math.PI); ctx.fill(); } // only this receiver had it
      }
    }
    if (e === motion.focus()) { ctx.strokeStyle = ink.fg; ctx.strokeRect(x0 - 2.5, y - 2.5, Math.max(2, x1 - x0) + 5, hgt + 5); }
    if (t < e.t) onAir = e.kind === "sent" ? "sent" : onAir || "rx";
    hits.push({ e, lane: p.lanes[lane].label, elsewhere: e.kind === "sent" && e.modem !== p.modem ? p.names[e.modem] || "another channel" : null, x0: e.kind === "header" ? x1 - 2 : x0, x1, y0: y, y1: base });
  }
  ctx.restore();
  p.hits = hits;

  // the names of the lanes
  ctx.textAlign = "left";
  ctx.fillStyle = ink.muted;
  ctx.font = "600 10px " + ink.sans;
  if ("letterSpacing" in ctx) ctx.letterSpacing = "1.4px";
  p.lanes.forEach((l, i) => ctx.fillText(l.label.toUpperCase(), 0, top + i * AIR.lane + AIR.lane / 2 + 4));
  if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";

  // nothing in the window: say so, where the marks would be
  if (!hits.length && !quiet) {
    ctx.font = "13px " + ink.sans;
    ctx.textAlign = "center";
    ctx.fillStyle = ink.muted;
    ctx.fillText("Nothing on the air in the last " + Math.round((nowX - left) / AIR.pps) + " s", left + (nowX - left) / 2, top + (bottom - top) / 2 + 4);
  }

  // the line of now, with the decagon as its pointer: filled while a frame is on the air
  ctx.fillStyle = ink.fg2;
  ctx.fillRect(snap(nowX), top - 9, 1, bottom - top + 9);
  if (quiet) {
    // not the line of now any more: the last moment oeHoe told of. In words beside the pointer, which is empty then,
    // both in the ink of a warning.
    ctx.font = "600 11px " + ink.sans;
    ctx.textAlign = "right";
    ctx.fillStyle = paused ? ink.fg2 : ink.warn;
    ctx.fillText(quiet, nowX - 12, 11);
  }
  decagonPath(ctx, snap(nowX) + 0.5, top - 15, 5.2);
  ctx.fillStyle = held || paused ? ink.surface : onAir === "sent" ? ink.fg : onAir ? ink.accent : ink.surface;
  ctx.fill();
  ctx.strokeStyle = paused ? ink.fg2 : quiet ? ink.warn : held ? ink.muted : onAir === "sent" ? ink.fg : ink.accent;
  ctx.lineWidth = 1.2;
  ctx.stroke();
  if (!onAir && !held && !paused) { ctx.beginPath(); ctx.arc(snap(nowX) + 0.5, top - 15, 1.7, 0, 2 * Math.PI); ctx.fillStyle = ink.accent; ctx.fill(); }

  // one ring per frame, when it is in: at the line of now, in its lane
  if (!still && !held && !paused) {
    for (const e of list) {
      const age = t - e.t, lane = laneOf(p, e);
      if (age < 0 || age > AIR.pulse || lane < 0) continue;
      const u = age / AIR.pulse;
      decagonPath(ctx, snap(nowX) + 0.5, top + lane * AIR.lane + AIR.lane / 2, 3 + 10 * motion.ease(u));
      ctx.globalAlpha = 0.8 * (1 - u);
      ctx.strokeStyle = e.kind === "sent" ? ink.fg : e.kind === "frame" ? ink.accent : e.kind === "crc" ? ink.warn : ink.muted;
      ctx.lineWidth = 1.3;
      ctx.stroke();
      ctx.globalAlpha = 1;
    }
  }
  keepTip(p);
  return spare;
}

// ---------------------------------------------------------------- the scales: RSSI, SNR and noise floor
// Three rulers under the strip, drawn the same way: a row per receiver, in the order of the strip, and a tick for every
// frame at its value, that fades in two minutes. On the scale of the noise floor a tick is a value oeHoe measured (one per
// reading). Beside each row stands the number of now. What lies under the noise is shaded: on the scale of the RSSI up to
// the noise floor of that receiver, on that of the SNR up to 0 dB. The decagon is the pointer of the meter: it goes to
// the value of a frame while that frame is on the air; the one of the RSSI then falls back to the noise floor at the pace of
// a level meter (20 dB in 1.7 s), the one of the SNR goes out, and the one of the noise floor stays on its value.

const SCALE = { row: 24, axis: 24, left: 86, right: 16, narrow: 300, hold: 350, fade: 600, keep: 120000 };
const SCALES = {
  rssi: { unit: "dBm", lo: -135, hi: -35, head: 18, words: [10, 20, 40], decimals: 1, zone: "noise floor", fall: 20 / 1700,
    of: (e) => (e.kind === "noise" ? null : e.rssi) },
  snr: { unit: "dB", lo: -20, hi: 15, head: 18, words: [5, 10], decimals: 2, zone: "below the noise", of: (e) => (e.kind === "noise" ? null : e.snr) },
  noise: { unit: "dBm", lo: -130, hi: -100, head: 8, words: [5, 10, 20], decimals: 1, of: (e) => (e.kind === "noise" ? e.dbm : null) },
};

function scalePiece(what) {
  const canvas = h("canvas", { class: "air-canvas", role: "img" });
  const tip = h("div", { class: "mark-tip", role: "tooltip", hidden: true });
  const numbers = h("div", "scale-numbers");
  const scale = SCALES[what];
  const p = { node: h("div", "scale-box", h("div", "air", canvas, tip), numbers), what, canvas, tip, numbers, rows: [], modem: 0, hits: [],
    pointers: {}, floors: {}, cells: {}, height: scale.head + SCALE.row + SCALE.axis, measure: true, last: 0 };
  // set({modem, rows: [{kind: "first" | "second", label, noise, rssi, snr, why}], words}); rssi and snr: of the last frame
  // oeHoe knows of, for when it is longer ago than the strip goes back; why: [long, short], why there is no noise floor
  p.set = (cfg) => {
    p.modem = cfg.modem;
    p.rows = cfg.rows;
    p.height = scale.head + SCALE.row * cfg.rows.length + SCALE.axis;
    canvas.style.height = p.height + "px";
    canvas.setAttribute("aria-label", cfg.words);
    p.cells = {};
    numbers.style.paddingTop = scale.head + "px"; // beside the rows of the drawing
    numbers.replaceChildren(...cfg.rows.map((row) => {
      const cell = h("span");
      p.cells[row.kind] = { node: cell, of: undefined };
      return h("div", null, h("span", "visually-hidden", row.label + " "), cell);
    }));
    scaleNumbers(p, null);
    p.measure = true;
    p.dirty = true;
  };
  p.draw = (t, now, still) => drawScale(p, t, now, still);
  if (motion.can) watchPointer(p);
  return p;
}

const scaleNumber = (v, scale) => (typeof v === "number" ? [minus(fmtRounded(v, scale.decimals)), h("small", null, " " + scale.unit)] : ["–"]);
const marksOf = (p) => (p.what === "noise" ? motion.floors(p.modem) : motion.entries(p.modem).filter((e) => e.kind === "frame" || e.kind === "crc"));

// The number of each receiver at moment t: of its last frame that was in by then, or its noise floor then.
function scaleNumbers(p, t) {
  const scale = SCALES[p.what];
  const list = t === null ? [] : marksOf(p).filter((e) => e.t <= t);
  for (const row of p.rows) {
    const cell = p.cells[row.kind];
    const e = list.filter((x) => x.second === (row.kind === "second") && typeof scale.of(x) === "number").pop();
    const v = e ? scale.of(e) : row[p.what];
    if (cell.of === v) continue;
    cell.of = v;
    cell.node.replaceChildren(...scaleNumber(v, scale));
  }
}

function drawScale(p, t, now, still) {
  const ctx = canvasOf(p);
  if (!ctx) return Infinity;
  const scale = SCALES[p.what], w = p.w, dpr = p.dpr;
  if (t === null) { ctx.clearRect(0, 0, w, p.h); p.hits = []; return Infinity; }
  const paused = motion.paused();
  const dt = paused ? 0 : Math.max(0, Math.min(250, now - p.last));
  p.last = now;
  const list = marksOf(p);
  // the pointers: where each receiver is at this moment; back to rest while the page has no news
  const held = motion.held(now);
  let busy = false;
  for (const row of p.rows) {
    const second = row.kind === "second";
    let floor = null; // where the noise is on this scale, and where the pointer rests
    if (p.what !== "snr") {
      const last = p.what === "noise" ? list.filter((e) => e.second === second && e.t <= t).pop() : null;
      floor = last ? last.dbm : typeof row.noise === "number" ? row.noise : null;
    }
    const ptr = p.pointers[row.kind] || (p.pointers[row.kind] = { level: null, alpha: 0 });
    const was = p.floors[row.kind];
    if (floor !== null && typeof was === "number" && Math.abs(floor - was) > 0.02 && !still) { // it glides to a new value
      p.floors[row.kind] = was + (floor - was) * (1 - Math.exp((-Math.LN2 * dt) / 300));
      busy = !paused;
    } else p.floors[row.kind] = floor;
    if (still) { ptr.level = null; ptr.alpha = 0; continue; }
    if (paused || p.what === "noise") continue;
    let on = null;
    for (const e of held ? [] : list) {
      if (e.second !== second || typeof scale.of(e) !== "number") continue;
      const start = e.t - e.air;
      if (t >= start && t <= Math.max(e.t, start + SCALE.hold) && (!on || scale.of(e) > scale.of(on))) on = e;
    }
    if (on) { ptr.level = scale.of(on); ptr.alpha = 1; busy = true; }
    else if (ptr.level !== null) {
      if (floor === null) { ptr.alpha -= dt / SCALE.fade; if (ptr.alpha <= 0) { ptr.level = null; ptr.alpha = 0; } } // nothing to fall to: it fades where it is
      else { ptr.level = Math.max(floor, ptr.level - scale.fall * dt); if (ptr.level <= floor) ptr.level = null; }
      busy = true;
    }
  }
  // While no pointer moves: until the next frame of this channel begins (its pointer goes up then), until the news
  // itself changes (the pointers go back to rest), and once a second for the ticks, which fade slowly.
  const spare = busy ? 0 : Math.min(motion.until(motion.next(t, p.modem), now), motion.lasting(now));
  if (!p.dirty && !busy && now - (p.drawn || 0) < 1000) return Math.min(spare, Math.max(1, 1000 - (now - p.drawn)));
  p.dirty = false;
  p.drawn = now;
  scaleNumbers(p, t);

  const ink = canvasInks();
  // the names of the receivers stand under those of the strip; in a narrow panel they take only the room they need
  const nameFont = () => { ctx.font = "600 10px " + ink.sans; if ("letterSpacing" in ctx) ctx.letterSpacing = "1.4px"; };
  const plain = () => { if ("letterSpacing" in ctx) ctx.letterSpacing = "0px"; };
  nameFont();
  const left = w > SCALE.narrow ? SCALE.left : Math.min(SCALE.left, 10 + Math.ceil(Math.max(...p.rows.map((row) => ctx.measureText(row.label.toUpperCase()).width))));
  plain();
  const right = w - SCALE.right, perDb = (right - left) / (scale.hi - scale.lo);
  const snap = (x) => Math.round(x * dpr) / dpr;
  const X = (v) => snap(left + (Math.max(scale.lo, Math.min(scale.hi, v)) - scale.lo) * perDb);
  const top = scale.head, bottom = top + p.rows.length * SCALE.row;
  ctx.clearRect(0, 0, w, p.h);

  // what lies in the noise: shaded, with a line at its edge; its name stands above it, where no tick comes
  const zones = p.what === "noise" ? [] : p.rows.map((row) => (p.what === "snr" ? 0 : p.floors[row.kind]));
  zones.forEach((edge, i) => {
    if (edge === null) return;
    const x = X(edge), y = top + i * SCALE.row;
    ctx.globalAlpha = 0.55; ctx.fillStyle = ink.line; ctx.fillRect(left, y, x - left, SCALE.row); ctx.globalAlpha = 1;
    ctx.fillStyle = ink.muted; ctx.fillRect(x, y, 1, SCALE.row);
  });
  ctx.font = "11px " + ink.sans;
  ctx.textBaseline = "alphabetic";
  ctx.fillStyle = ink.muted;
  if (zones.some((edge) => edge !== null)) {
    const x = X(Math.max(...zones.filter((edge) => edge !== null)));
    ctx.fillRect(x, top - 5, 1, 5);
    ctx.textAlign = p.what === "snr" ? "right" : "left";
    ctx.fillText(scale.zone, p.what === "snr" ? x - 4 : x + 5, top - 6);
  }

  // the rows, and the scale under them
  ctx.fillStyle = ink.line;
  for (let i = 0; i < p.rows.length; i++) ctx.fillRect(left, top + i * SCALE.row, right - left + 1, 1);
  const stepDb = perDb >= 5 ? 1 : perDb >= 2.5 ? 2 : 5, wordDb = scale.words.find((db) => db * perDb >= 34) || scale.words[scale.words.length - 1];
  const longDb = p.what === "rssi" ? 10 : 5;
  ctx.fillStyle = ink.line2;
  ctx.fillRect(left, bottom, right - left + 1, 1);
  ctx.font = "10.5px " + ink.mono;
  ctx.textAlign = "center";
  for (let v = scale.lo; v <= scale.hi; v++) {
    const long = v % longDb === 0;
    if (v % stepDb !== 0 && !long) continue;
    ctx.fillStyle = ink.line2;
    ctx.fillRect(X(v), bottom + 1, 1, long ? 8 : 4);
    if (long && v % wordDb === 0) { ctx.fillStyle = ink.muted; ctx.fillText(minus(String(v)), X(v), bottom + 20); }
  }
  ctx.textAlign = "left";
  ctx.fillStyle = ink.muted;
  ctx.fillText(scale.unit, 0, bottom + 20);

  // the names of the receivers
  nameFont();
  p.rows.forEach((row, i) => ctx.fillText(row.label.toUpperCase(), 0, top + i * SCALE.row + SCALE.row / 2 + 4));
  plain();

  // no noise floor is known: the row says why
  if (p.what === "noise") {
    ctx.font = "12px " + ink.sans;
    p.rows.forEach((row, i) => {
      if (p.floors[row.kind] !== null || !row.why) return;
      const words = row.why.find((text) => ctx.measureText(text).width <= right - left - 8);
      if (words) ctx.fillText(words, left + 8, top + i * SCALE.row + SCALE.row / 2 + 4);
    });
  }

  // a tick per frame or value, fading with its age
  const hits = [];
  for (const e of list) {
    const row = p.rows.findIndex((r) => r.kind === (e.second ? "second" : "first"));
    const age = t - e.t, v = scale.of(e);
    if (row < 0 || age < 0 || age > SCALE.keep || typeof v !== "number") continue;
    const x = X(v), y = top + row * SCALE.row + 6, hgt = 13;
    const open = e.kind === "crc"; // an open tick, as its bar on the strip: not the colour alone says that it is an error
    const chosen = e === motion.focus();
    ctx.globalAlpha = chosen ? 1 : Math.max(0.14, 1 - age / SCALE.keep);
    if (open) { ctx.strokeStyle = ink.warn; ctx.lineWidth = 1; ctx.strokeRect(x - 0.5, y + 0.5, 3, hgt - 1); }
    else { ctx.fillStyle = ink.accent; ctx.fillRect(x, y, 1.5, hgt); }
    if (chosen) { ctx.strokeStyle = ink.fg; ctx.lineWidth = 1; ctx.strokeRect(x - 3.5, y - 2.5, open ? 9 : 8, hgt + 5); }
    hits.push({ e, lane: p.rows[row].label, x0: open ? x - 1 : x, x1: open ? x + 3 : x + 1.5, y0: y, y1: y + hgt });
  }
  ctx.globalAlpha = 1;
  p.hits = hits;

  // the pointers: open while they rest, filled while a frame holds them up
  p.rows.forEach((row, i) => {
    const ptr = p.pointers[row.kind], floor = p.floors[row.kind];
    const up = !!ptr && ptr.level !== null;
    if (!up && floor === null) return;
    const x = X(up ? ptr.level : floor) + 0.5, y = top + i * SCALE.row + SCALE.row / 2 + 0.5;
    ctx.globalAlpha = up ? Math.max(0, Math.min(1, ptr.alpha || 1)) : 1;
    decagonPath(ctx, x, y, up ? 5.6 : 4.6);
    ctx.fillStyle = up ? ink.accent : ink.surface;
    ctx.fill();
    if (!up) { ctx.strokeStyle = ink.accent; ctx.lineWidth = 1.2; ctx.stroke(); }
    ctx.globalAlpha = 1;
  });
  keepTip(p);
  return Math.min(spare, 1000);
}

// ---------------------------------------------------------------- spots: where something of the page is heard right now
// A layer over a part of the page (the table of the nodes, the frequency plan) with a spot for each thing that can be
// heard. While a frame of that thing is on the air its spot shows the decagon, and when the frame is in, one ring goes
// out from it. On a page that stands still the layer stays empty: the part under it says the same in its own words.
// Not the colour alone tells what a spot is: a frame that comes in is a filled decagon, one with a CRC error an open
// one (as its bar on the strip), and a packet that goes out has a ring around it.

const SPOT = { r: 4.2, grow: 8, pulse: 900, halo: 2.6, same: 0.03 }; // same: two rings this close (of the pulse) are one frame
// Which one shows when two things are at one place at the same moment: what went out, a frame that came in whole, an error.
const SPOT_RANK = { sent: 0, frame: 1, crc: 2, header: 3 };
const spotRank = (m) => (m.kind in SPOT_RANK ? SPOT_RANK[m.kind] : 9);

function spotShape(ctx, x, y, kind, tone) {
  if (kind === "crc") {
    decagonPath(ctx, x, y, SPOT.r - 0.6);
    ctx.strokeStyle = tone; ctx.lineWidth = 1.3; ctx.stroke();
    return;
  }
  decagonPath(ctx, x, y, SPOT.r);
  ctx.fillStyle = tone; ctx.fill();
  if (kind === "sent") { decagonPath(ctx, x, y, SPOT.r + SPOT.halo); ctx.strokeStyle = tone; ctx.lineWidth = 1.2; ctx.stroke(); }
}

// The same shapes as a sign for a legend.
function spotSign(kind) {
  const points = (r) => Array.from({ length: 10 }, (_, i) => (8 + r * Math.cos((i * Math.PI) / 5)).toFixed(2) + "," + (8 + r * Math.sin((i * Math.PI) / 5)).toFixed(2)).join(" ");
  const node = svg("svg", { class: "spot-sign " + kind, viewBox: "0 0 16 16", width: 16, height: 16, "aria-hidden": "true" });
  if (kind === "crc") node.append(svg("polygon", { points: points(SPOT.r - 0.6), fill: "none", stroke: "currentColor", "stroke-width": 1.3 }));
  else {
    node.append(svg("polygon", { points: points(SPOT.r), fill: "currentColor" }));
    if (kind === "sent") node.append(svg("polygon", { points: points(SPOT.r + SPOT.halo), fill: "none", stroke: "currentColor", "stroke-width": 1.2 }));
  }
  return node;
}

function spotsPiece() {
  const canvas = h("canvas", { class: "spots-canvas", "aria-hidden": "true" });
  const p = { node: canvas, canvas, place: null, spots: null, height: 0, measure: true, empty: true };
  // set({place}): place() gives, once the part under the layer has its size, the function that tells where the spots
  // of an entry are: (entry) => [[x, y], ...] in px from the top left of the layer (null: the part has no size yet)
  p.set = (cfg) => { p.place = cfg.place; p.spots = null; p.measure = true; p.dirty = true; };
  p.draw = (t, now, still) => drawSpots(p, t, now, still || motion.held(now));
  return p;
}

// still: also while the page has shown all it knows (motion.held): what was on the air at that moment is not on the air now.
function drawSpots(p, t, now, still) {
  const list = t === null || still ? [] : motion.active(t, SPOT.pulse);
  // With nothing on the air the layer is empty until the next frame or packet begins; held: until there is news.
  const spare = list.length ? 0 : t === null || still ? Infinity : motion.until(motion.next(t), now);
  if (!list.length && p.empty && !p.dirty) return spare; // nothing to show, and nothing shown
  const height = p.canvas.clientHeight;
  if (height !== p.height) { p.height = height; p.measure = true; }
  if (p.measure) p.spots = null; // the part under the layer was drawn anew or changed its size: its places moved
  const ctx = canvasOf(p);
  if (!ctx) return Infinity;
  p.dirty = false;
  ctx.clearRect(0, 0, p.w, p.h);
  p.empty = true;
  if (!list.length) return spare;
  if (!p.spots) p.spots = p.place ? p.place() : null;
  if (!p.spots) return 0; // the part under the layer has no size yet: asked again at the next frame
  const ink = canvasInks();
  const toneOf = (kind) => (kind === "sent" ? ink.fg : kind === "frame" ? ink.accent : kind === "crc" ? ink.warn : ink.muted);
  // What shows at each place. One spot per place, however many things show there: a frame that both receivers of a
  // channel heard is one frame, and two spots over each other look darker than one while they fade.
  const places = new Map();
  for (const e of list) {
    const u = t < e.t ? 0 : (t - e.t) / SPOT.pulse; // 0 while the frame is on the air, then the ring goes out
    for (const [x, y] of p.spots(e) || []) {
      const key = Math.round(2 * x) + ":" + Math.round(2 * y);
      const at = places.get(key) || { x, y, marks: [] };
      at.marks.push({ u, kind: e.kind });
      places.set(key, at);
    }
  }
  for (const { x, y, marks } of places.values()) {
    marks.sort((a, b) => spotRank(a) - spotRank(b));
    // the spot: of the newest; of two that are equally new (one frame, heard twice) the one that says most
    const least = Math.min(...marks.map((m) => m.u));
    const top = marks.find((m) => m.u - least < SPOT.same);
    ctx.globalAlpha = 1 - top.u;
    spotShape(ctx, x, y, top.kind, toneOf(top.kind));
    const rings = []; // one ring per frame
    for (const m of marks) {
      if (m.u <= 0 || rings.some((u) => Math.abs(u - m.u) < SPOT.same)) continue;
      rings.push(m.u);
      decagonPath(ctx, x, y, SPOT.r + SPOT.grow * motion.ease(m.u));
      ctx.globalAlpha = 0.8 * (1 - m.u);
      ctx.strokeStyle = toneOf(m.kind);
      ctx.lineWidth = 1.3;
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
    p.empty = false;
  }
  return 0;
}
