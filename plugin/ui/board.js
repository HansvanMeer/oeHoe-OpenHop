// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page, the tab of a board with an extension (board_page in runtime.json), under the name the extension
// gives it: the board around the radios, one panel per function with its figures on top and its groups of values below in
// columns, settings that apply at once and a history for the charts. A board without an extension has no such tab: its
// sensors, its GPS and its driver are on Overview (boardDetails). The radios themselves are on Radios.
"use strict";

const SECTION_TITLES = {
  Transmit: "Transmitting", Receive: "Receiving", Power: "Power supply", Cooling: "Temperatures and fan",
  "Controllers and services": "Controllers and services", GPS: "Position and time",
};
// Every group names the section of this tab it belongs to; a group of settings that applies at once names the
// section with the values it changes, which links to it on the tab Settings.
const OTHER_SECTION = "Controllers and services"; // for a group of settings that names none

const boardView = { shape: "", head: null, health: null, notes: null, sections: new Map() }; // name -> {box, panel, links}
const slug = (s) => String(s).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");

function renderBoard(rt) {
  const box = $("#tab-board");
  const bp = rt.board_page || null; // null while oeHoe starts: it reports nothing yet
  const groups = [...((bp && bp.groups) || [])]; // a copy: the GPS is added to it, not to runtime.json
  if (bp && (page.gps || page.gpsError)) groups.push(gpsGroup());
  const names = [];
  for (const g of groups) if (!names.includes(g.section || "Board")) names.push(g.section || "Board");
  const figures = (bp && bp.figures) || {}, keys = Object.keys(figures).filter((name) => figures[name].length);
  keys.forEach((name, i) => { if (!names.includes(name)) names.splice(i ? names.indexOf(keys[i - 1]) + 1 : 0, 0, name); }); // only figures now
  const shape = JSON.stringify([(rt.board_info || {}).id, names]);
  if (shape !== boardView.shape) {
    boardView.sections.clear();
    boardView.head = h("div");
    boardView.health = h("div");
    boardView.notes = h("div");
    boardView.log = h("div");
    const parts = [boardView.head, boardView.health, boardView.notes];
    names.forEach((name, i) => {
      const links = h("div", "to-settings");
      const sec = section(null, name !== "Board" ? SECTION_TITLES[name] || name : "Values", links, i === 0 && names.length <= 2);
      sec.id = "board-" + slug(name);
      const panel = h("div", "panel board-part");
      sec.append(panel);
      boardView.sections.set(name, { box: sec, panel, links });
      parts.push(sec);
    });
    box.replaceChildren(...parts, boardView.log);
    boardView.shape = shape;
  }
  boardView.head.replaceChildren(boardHead(rt));
  boardView.health.replaceChildren(...(healthOf(rt) ? healthPart(healthOf(rt)) : []));
  boardView.log.replaceChildren(...(healthOf(rt) ? healthLog(healthOf(rt)) : []));
  boardView.notes.replaceChildren(...(bp ? bp.notes || [] : [noReport(rt)]).map((n) => h("p", "hint", n)));
  for (const [name, view] of boardView.sections) {
    view.panel.replaceChildren(...sectionParts(figures[name], groups.filter((g) => (g.section || "Board") === name)));
  }
  placeDirect(rt);
}

// What stands in the panel of a section: its figures, and its groups beside each other in at most three columns. A wide
// group (wide: true, or the only one) takes the place of two, with its rows in two columns.
function sectionParts(figures, groups) {
  const wide = (g) => !!g.wide || groups.length === 1;
  const places = groups.reduce((n, g) => n + (wide(g) ? 2 : 1), 0);
  return [
    figures && figures.length ? h("div", "figures", figures.map((f) => figure(f.label, isNum(f.value) ? minus(String(f.value)) : f.value,
      { unit: f.unit, note: f.note, tone: f.tone, about: f.about, seg: 30, key: "board-" + slug(f.label) }))) : null,
    !groups.length ? null : h("div", "parts of-" + Math.min(3, places), groups.map((g) => {
      const part = groupPanel(g);
      part.className = "group" + (wide(g) ? " wide" : "");
      return part;
    })),
  ].filter(Boolean);
}

function boardHead(rt) {
  const [name, detail] = boardName((rt.board_info || {}).name || rt.board);
  const bp = rt.board_page || {};
  const { tone = "muted", text = null, detail: more = null } = bp.summary || {};
  const meta = h("div", "meta", h("div", null, st(tone, "State: " + (text || "unknown"))), more ? h("div", null, more) : null);
  return pageHead(null, name, detail || null, bp.health ? null : meta); // the overall state comes right below
}

// The overall state of the board: one verdict, and under it the checks that it comes from, each with its value and a link to
// where that comes from. What is wrong stands at its check instead of the explanation: since when, and what to do about it.
// What is over has its own list at the end of the tab (healthLog).
function healthPart(health) {
  const facts = [health.since_utc ? "for " + fmtSince(health.since_utc) : null, health.detail].filter(Boolean).join(" · ");
  const parts = [h("div", "state", icon(health.tone, true), h("div", "text",
    h("h2", null, health.text, " ", info(health.about)), facts ? h("p", null, facts) : null))];
  parts.push(h("ul", "checks", (health.checks || []).map(checkRow)));
  return parts;
}
// What was wrong and is over, at the end of the tab.
function healthLog(health) {
  const log = health.log || [];
  if (!log.length) return [];
  const sec = section(null, "What happened before", "What was wrong and is over, the last one first: the last 20, also from before a restart of oeHoe.");
  sec.id = "health-log";
  sec.append(h("div", "panel", h("ul", "events dated", log.map((e) => h("li", null, h("time", null, fmtMoment(e.from_utc)), icon(e.tone), h("div", null,
    h("span", "kind-name", e.check), h("span", "rest", " " + e.text + "; " + lasted(e))))))));
  return [sec];
}
function lasted(e) { // lost: when nothing measured it any more, so whether it was over then is not known
  const long = fmtDuration(Math.max(0, (new Date(e.to_utc) - new Date(e.from_utc)) / 1000));
  return (e.times > 1 ? count(e.times, "time") + " in " : e.lost ? "seen for " : "it lasted ") + long
    + (e.lost ? ", until it was no longer measured" : "");
}

function checkRow(c) {
  const found = c.findings || [];
  const words = h("div", "words", !found.length ? c.note : found.map((f) => h("div", "finding",
    h("div", "what t-" + toneOf(f.tone), found.length > 1 ? icon(f.tone) : null, h("span", null, f.text + ".")), howto(helpFor(f)))));
  const [tab, id] = c.tab ? [c.tab, null] : ["board", "board-" + slug(c.section || "")]; // on this tab: to the section of its values
  const link = c.tab || c.section ? h("a", { class: "link", href: "#" + tab, "aria-label": "Details of " + c.label,
    onclick: (ev) => { ev.preventDefault(); goTo(tab, id); } }, "Details ", h("i", null, "→")) : null;
  return h("li", { id: "check-" + c.id }, icon(c.tone), h("div", "name", c.label), h("div", "value", c.value ?? "–"), words, link);
}

// A group of values: a panel with its title, the explanation behind an (i), and its rows. Short notes stay under
// their value; a longer explanation goes behind an (i) at its label, unless it is what the row is about (full), and so
// does what a row says about itself (about). A row of a moment (at_utc) has its time as its label. A group can have a
// chart on the tab Charts: a link goes there.
function groupPanel(g) {
  const title = g.title || "";
  const tones = (g.items || []).map((it) => it.tone);
  const worst = tones.includes("bad") ? "bad" : tones.includes("warn") ? "warn" : null;
  // values of a service that gives nothing new (old: how old, "" when not known): the head says so, not only the (i)
  const aged = (age, some) => (age === undefined || age === null ? null : age ? some + "values of " + age + " ago" : some + "old values");
  const old = aged(g.old, "") || aged(g.old_part, "some "); // old_part: only some of its values, and those say it themselves
  const status = worst || old ? st(worst || "muted", [worst ? (worst === "bad" ? "fault" : "attention") : null, old].filter(Boolean).join(" · ")) : null;
  const rows = (g.items || []).map((it) => {
    const empty = it.value === null || it.value === undefined || it.value === "";
    const value = empty ? null : (isNum(it.value) ? minus(String(it.value)) : localTimes(String(it.value))) + (it.unit ? " " + it.unit : "");
    const note = localTimes(it.note);
    const long = note && note.length > 64 && !it.full;
    return [it.at_utc ? fmtMoment(it.at_utc) : it.label || "", value, { tone: empty ? null : it.tone, note: long ? null : note,
      tip: [long ? note : null, localTimes(it.about)].filter(Boolean).join(" ") || null, scale: it.scale }];
  });
  const id = g.id ? "group-" + slug(g.id) : null;
  return h("div", { class: "panel group", id }, h("div", "ph", h("h3", null, title, info(g.note)), status), values(rows),
    g.chart ? h("p", "to-chart", chartLink(g.chart)) : null);
}

// To a chart of the board on the tab Charts, by its title.
function chartLink(title) {
  const go = (ev) => { ev.preventDefault(); view.part = "board"; goTo("charts", "chart-" + slug(title)); };
  return h("a", { class: "link", href: "#charts", onclick: go }, "Show them in a chart ", h("i", null, "→"));
}

// ---------------------------------------------------------------- a board without an extension: sensors, driver, GPS

// What such a board has to show, for on Overview: it has no tab of its own.
function boardDetails(rt) {
  if (rt.board_page) return [];
  const groups = sx1302Groups(rt);
  if (page.gps || page.gpsError) groups.push(gpsGroup());
  return groups;
}

function sx1302Groups(rt) {
  const hw = rt.hardware || {};
  const bi = rt.board_info || {};
  const groups = [];
  const sensors = [];
  const grouped = [];
  let more = false; // than the temperature of the concentrator, which is among the figures of Overview already
  for (const s of rt.sensors || []) {
    more = more || !s.ok || s.type !== "concentrator_temperature";
    if (s.type === "concentrator_temperature") {
      const t = (s.data || {}).die_temperature_c;
      sensors.push({ label: "Concentrator (" + (bi.concentrator || "SX1302") + ")", value: s.ok && isNum(t) ? t.toFixed(1) : null,
        unit: "°C", tone: s.ok ? null : "bad", note: s.ok ? (isNum(s.age_s) ? "read " + fmtDuration(s.age_s) + " ago" : null) : s.error });
      continue;
    }
    if (!s.ok) { sensors.push({ label: s.label, value: s.error, tone: "bad" }); continue; }
    const data = s.data || {};
    if (Object.values(data).some((v) => v && typeof v === "object")) {
      // a group of values (the sensor of a board extension: data.measurements, rows of named values): each value
      // on a row of its own, instead of "[object Object]"
      const items = [];
      const walk = (o) => {
        for (const [k, v] of Object.entries(o)) {
          if (v && typeof v === "object") walk(v);
          else items.push({ label: k, value: typeof v === "boolean" ? (v ? "yes" : "no") : v });
        }
      };
      walk(data);
      grouped.push({ title: s.label, items });
      continue;
    }
    sensors.push({ label: s.label, value: Object.entries(data).map(([k, v]) => fmtSensor(k, v)).join(" · ") });
  }
  if (sensors.length && more) groups.push({ title: "Temperatures and sensors", items: sensors });
  groups.push(...grouped);
  if (hw.pktfwd_running !== undefined) {
    const managed = typeof hw.pktfwd_running === "boolean"; // not when it is started outside oeHoe
    groups.push({ title: "Driver lora_pkt_fwd", note: "The driver of the SX1302: it runs as a process of its own and talks to oeHoe over a local link.", items: [
      managed ? { label: "Process", value: hw.pktfwd_running ? "running" : "stopped", tone: hw.pktfwd_running ? "good" : "bad",
        note: hw.pktfwd_running ? "pid " + hw.pktfwd_pid + ", for " + fmtDuration(hw.pktfwd_uptime_s)
          : isNum(hw.restart_wait_s) ? "restarted too often in the last hour; oeHoe tries again in " + fmtDuration(Math.max(60, hw.restart_wait_s))
            : restartWhy(hw) || null }
        : { label: "Process", value: "started outside oeHoe", note: "oeHoe does not start or restart it" },
      { label: "Link to oeHoe", value: hw.link_up ? "up" : "down", tone: hw.link_up ? "good" : "bad",
        note: isNum(hw.last_pull_data_age_s) ? "last sign of life " + hw.last_pull_data_age_s.toFixed(1) + " s ago" : null },
      isNum(hw.restarts_last_hour) && isNum(hw.restart_total) ? { label: "Restarts", value: hw.restarts_last_hour + " in the last hour, " + hw.restart_total + " in total",
        tone: hw.restarts_last_hour ? "warn" : null } : null,
      managed ? { label: "Last restart", value: restartWhy(hw) ? "because " + restartWhy(hw) : "none since oeHoe started" } : null,
      hw.last_exit_code !== null && hw.last_exit_code !== undefined ? { label: "Last exit code", value: String(hw.last_exit_code) } : null,
      { label: "Build", value: hw.overlay_id ? String(hw.overlay_id).replace(/^oehoe-overlay-/, "") : null },
    ].filter(Boolean) });
  }
  return groups;
}

// ---------------------------------------------------------------- GPS
// The GPS of the board, as OpenHop's own GPS service reports it (GET /api/gps): a short summary, to see that
// the GPS works. Never the position; OpenHop's own GPS page has that.

const GPS_STATES = {
  valid_fix: ["fix", "good"], invalid_fix: ["no fix yet", "warn"], no_data: ["no data from the GPS", "bad"],
  stale: ["no new data from the GPS", "bad"], error: ["error", "bad"], disabled: ["off in OpenHop", "warn"],
};
const GPS_TIME_SYNC = {
  disabled: "off in OpenHop", waiting_for_fix: "waits for a fix", waiting_for_time: "waits for the time from the GPS",
  ready: "ready", in_sync: "in step with the GPS", synced: "set from the GPS", ignored: "the time from the GPS was ignored",
  error: "could not be set",
};
const GPS_REFRESH_MS = 10000;
let gpsNextAt = 0;

async function refreshGps(rt) {
  if (!((rt.board_info || {}).gps && rt.gps !== false)) { page.gps = null; page.gpsError = null; return; }
  if (Date.now() < gpsNextAt) return;
  gpsNextAt = Date.now() + GPS_REFRESH_MS;
  try {
    const res = await api("/api/gps", { timeout: READ_TIMEOUT_MS });
    page.gps = res.data || {};
    page.gpsError = null;
  } catch (err) {
    if (String(err.message) === "not logged in") return;
    page.gps = null;
    page.gpsError = String(err.message || err);
    page.gpsStatus = err.status;
  }
}

function gpsState(g) {
  const state = g.enabled === false ? "disabled" : (g.status || {}).state;
  const [text, tone] = GPS_STATES[state] || [state || "unknown", "warn"];
  const fix = g.fix || {};
  const type = fix.gsa_fix_type_label && fix.gsa_fix_type_label !== "no fix" ? fix.gsa_fix_type_label : null;
  return [state === "valid_fix" && type ? type : text, tone];
}

// The GPS as a figure for the overview, or null without a GPS.
function gpsFigure() {
  if (!page.gps) return null;
  const [text, tone] = gpsState(page.gps);
  const sats = page.gps.satellites || {};
  return { label: "GPS", value: text, tone, note: isNum(sats.used_count) ? sats.used_count + " satellites used" : "" };
}

function gpsGroup() {
  const bi = page.runtime.board_info || {};
  if (!page.gps) {
    return { section: "GPS", title: "GPS" + (bi.gps ? " (" + bi.gps + ")" : ""), items: [
      { label: "State", value: "no GPS status from OpenHop", tone: "warn",
        // only an OpenHop that does not know the request (404) is too old for it
        note: page.gpsStatus === 404 ? "This OpenHop has no GPS status yet (" + page.gpsError + "); a newer OpenHop has it."
          : "OpenHop could not give the GPS status: " + String(page.gpsError).replace(/\.$/, "") + "." }] };
  }
  const g = page.gps;
  const st2 = g.status || {}, fix = g.fix || {}, sats = g.satellites || {}, acc = g.accuracy || {}, ts = g.time_sync || {}, src = g.source || {};
  const [text, tone] = gpsState(g);
  let clock = GPS_TIME_SYNC[ts.state] || ts.state;
  const clockNote = [ts.last_success ? "last at " + fmtMoment(ts.last_success) : null,
    isNum(ts.last_offset_seconds) && ts.state === "synced" ? "it was " + ts.last_offset_seconds + " s off" : null].filter(Boolean).join(", ");
  return { section: "GPS", title: "GPS" + (bi.gps ? " (" + bi.gps + ")" : ""),
    note: "As OpenHop's GPS service reports it. The position is on OpenHop's own GPS page.", items: [
      { label: "State", value: text, tone },
      isNum(sats.used_count) ? { label: "Satellites", value: sats.used_count + " used, " + fmtInt(sats.in_view_count) + " in view",
        note: isNum((sats.snr || {}).max) ? "strongest " + sats.snr.max + " dB-Hz" : null } : null,
      fix.valid && isNum(acc.hdop) ? { label: "HDOP", value: acc.hdop.toFixed(1) } : null,
      isNum(st2.age_seconds) ? { label: "Last data", value: fmtDuration(st2.age_seconds) + " ago" } : null,
      clock ? { label: "Clock of the Pi", value: clock, note: clockNote || null } : null,
      typeof src.advertise_gps_location === "boolean" ? { label: "Position in adverts", value: src.advertise_gps_location ? "yes" : "no" } : null,
      src.device ? { label: "Source", value: src.device + (src.baud_rate ? ", " + src.baud_rate + " baud" : "") } : null,
      st2.last_error ? { label: "Error", value: st2.last_error, tone: "bad" } : null,
    ].filter(Boolean) };
}

// ---------------------------------------------------------------- settings of the board that apply at once
// board_page.settings: groups of fields that the extension changes at once, without a restart of oeHoe. The page
// cannot reach oeHoe itself: it writes the change into config.json ("board_request": {id, group, values}), saved
// without a restart; oeHoe picks it up within a second and reports the outcome in runtime.json (board_request,
// with the same id). The fields are drawn once and then only updated, so that a value being typed is not lost
// on the next refresh. They are shown on the tab Settings, in the part "Applies at once"; the section of this tab
// with the values they change links to them.

const direct = {
  shape: "", settings: null, request: null,
  place: null, // {toc, box}: the part "Applies at once" on the tab Settings, once that tab is built
  status: h("div", "result"), // the lines of the board about all its settings
  groups: new Map(), // group id -> {spec, nodes}
  fields: new Map(), // "group/key" -> {group, spec, nodes}
  edits: new Map(), // "group/key" -> a number typed but not yet applied
  pending: null, // {id, group, keys, at}: the change sent, whose outcome is awaited
  late: null, // {id, group, keys}: a change whose outcome did not come in time; it is still shown when it comes
  results: new Map(), // group id -> {state, lines, at}: the outcome of its last change
  moreOpen: new Set(),
  asking: null, // {name, group, key, value, label, again, at}: a choice that waits for its confirmation
};
const DIRECT_ASK_MS = 15000; // how long a choice waits for its confirmation, as Restart oeHoe does
const DIRECT_WAIT_MS = 30000; // until oeHoe picks a change up
const DIRECT_BUSY_MS = 120000; // while oeHoe says it is busy with it (a save of the board may go first)

// Draws the groups again when their shape changed (also in the part on the tab Settings), and updates their
// values: with every runtime.json read.
function syncDirect(rt) {
  const settings = ((rt || {}).board_page || {}).settings || null;
  direct.settings = settings;
  direct.request = (rt || {}).board_request || null;
  const groups = (settings && settings.groups) || [];
  const shape = JSON.stringify(groups.map((g) => [g.id, g.title, g.more_title,
    (g.fields || []).concat(g.more || []).map((f) => [f.key, f.type, f.unit, (f.options || []).map((o) => o.value)])]));
  if (shape !== direct.shape) {
    direct.groups.clear();
    direct.fields.clear();
    for (const g of groups) buildDirectGroup(g);
    direct.shape = shape;
    fillDirectPart();
  }
  updateDirect();
}

// Beside the title of the section with the values they change: a link to the groups on the tab Settings.
function placeDirect(rt) {
  syncDirect(rt);
  for (const [name, view] of boardView.sections) {
    const mine = [...direct.groups.values()].filter((e) => (e.spec.section || OTHER_SECTION) === name);
    view.links.replaceChildren(...(mine.length ? ["Change", ...mine.flatMap((e, i) => [i ? " · " : "",
      h("a", { class: "link", href: "#settings", onclick: (ev) => { ev.preventDefault(); goTo("settings", "direct-" + e.spec.id); } },
        e.spec.title || e.spec.id)])] : []));
  }
}

function buildDirectGroup(g) {
  const block = h("div", { class: "panel group direct", id: "direct-" + g.id });
  const why = h("p", "hint t-warn");
  const status = h("div", "result");
  block.append(h("div", "ph", h("h3", null, g.title || g.id, info(g.note)), h("span", "kind direct", "applies at once")), why, status);
  const list = h("div", "fields");
  for (const f of g.fields || []) list.append(buildDirectField(g, f));
  block.append(list);
  let more = null;
  if ((g.more || []).length) {
    more = h("details", "more", h("summary", { class: "link", text: g.more_title || "More" }));
    more.open = direct.moreOpen.has(g.id);
    more.addEventListener("toggle", () => (more.open ? direct.moreOpen.add(g.id) : direct.moreOpen.delete(g.id)));
    const list2 = h("div", "fields");
    for (const f of g.more) list2.append(buildDirectField(g, f));
    more.append(list2);
    block.append(more);
  }
  const apply = h("button", { type: "button", class: "button small", onclick: () => applyDirect(g.id) }, "Apply");
  const result = h("div", "result");
  const hasNumbers = (g.fields || []).concat(g.more || []).some((f) => f.type !== "choice" || !f.instant);
  apply.hidden = !hasNumbers;
  block.append(h("div", "action-row", apply, result));
  direct.groups.set(g.id, { spec: g, nodes: { block, why, status, apply, result, more, hasNumbers } });
}

function buildDirectField(g, f) {
  const name = g.id + "/" + f.key;
  const nodes = { buttons: [], input: null, now: h("span", "now"), confirm: null };
  const control = h("div", "controls");
  if (f.type === "choice") {
    // four choices or more do not fit beside each other on a phone: there they stand in two columns
    const seg = h("div", { class: "choice" + ((f.options || []).length > 3 ? " many" : ""), role: "group", "aria-label": f.label || f.key });
    for (const o of f.options || []) {
      // a choice applies at once: the page asks once more first, as with Restart oeHoe
      // the value of now is no choice, unless its field offers it again (again: two boards that share this setting
      // differ, and choosing it once more sets both alike)
      const b = h("button", { type: "button", dataset: { value: o.value }, onclick: () => {
        const spec = (direct.fields.get(name) || {}).spec || f;
        const same = spec.value === o.value;
        askDirect(same && !spec.again ? null : { name, group: g.id, key: f.key, value: o.value, label: o.label || o.value, again: same });
      } }, o.label || o.value);
      seg.append(b);
      nodes.buttons.push(b);
    }
    control.append(seg);
    nodes.confirm = h("div", { class: "confirm", hidden: true, "aria-live": "polite" });
  } else {
    const input = h("input", { type: "number", min: f.min, max: f.max, step: f.step, "aria-label": f.label || f.key });
    input.addEventListener("input", () => {
      const spec = (direct.fields.get(name) || {}).spec || f;
      if (input.value === "" || Number(input.value) === spec.value) direct.edits.delete(name);
      else direct.edits.set(name, input.value);
      updateDirect();
    });
    input.addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); applyDirect(g.id); } });
    nodes.input = input;
    control.append(nodes.now, input);
    if (f.unit) control.append(h("span", "unit", f.unit));
  }
  direct.fields.set(name, { group: g.id, spec: f, nodes });
  const box = h("div", "field", h("div", "name", f.label || f.key, info(f.note)), control, nodes.confirm);
  // Escape takes the question away, from its buttons and from those of the choice
  if (nodes.confirm) box.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && direct.asking && direct.asking.name === name) { ev.preventDefault(); endAsk(false); }
  });
  return box;
}

// The question under a choice that waits for its confirmation. It is drawn anew only when the question changes,
// so that the keyboard keeps its place on its buttons through the refreshes.
function showAsk(field, f, ask, usable) {
  const box = field.nodes.confirm;
  const again = ask && ask.again ? f.again : null; // the value of now once more, with its own question and answer
  const value = ask ? (again ? "again " : "") + String(ask.value) : "";
  if (box.dataset.value !== value) {
    box.dataset.value = value;
    box.replaceChildren(...(ask ? [
      h("span", null, again ? again.ask : f.ask || "Switch the " + String(f.label || f.key).toLowerCase() + " to " + ask.label + "? It applies at once."),
      h("button", { type: "button", class: "button small", onclick: () => endAsk(true) }, again ? again.yes : f.yes || "Switch"),
      h("button", { type: "button", class: "button light small", onclick: () => endAsk(false) }, "Cancel"),
    ] : []));
  }
  box.hidden = !ask;
  const go = box.querySelector("button");
  if (go) go.disabled = !usable;
}

// A question waits 15 s, as with Restart oeHoe, and goes away exactly then: a question on the page can always be
// answered. null takes the question away.
function askDirect(ask) {
  if (ask) ask.at = Date.now();
  direct.asking = ask;
  if (ask) setTimeout(() => { if (direct.asking === ask) { direct.asking = null; updateDirect(); } }, DIRECT_ASK_MS);
  updateDirect();
}

// Switch (yes) or Cancel: the focus goes back to the button of the choice, so that the keyboard keeps its place.
function endAsk(yes) {
  const ask = direct.asking;
  direct.asking = null;
  if (!ask) return;
  const field = direct.fields.get(ask.name);
  const back = field && field.nodes.buttons.find((b) => b.dataset.value === String(ask.value));
  if (back) back.focus({ preventScroll: true }); // before the buttons wait for the outcome
  if (yes) sendDirect(ask.group, { [ask.key]: ask.value });
  else updateDirect();
}

// A typed number against the limits of its field: an error text, or "".
function directCheck(spec, text) {
  const v = Number(text);
  if (text === "" || !Number.isFinite(v)) return "not a number";
  if (spec.min !== undefined && v < spec.min) return "at least " + spec.min;
  if (spec.max !== undefined && v > spec.max) return "at most " + spec.max;
  if (spec.step && Math.abs(v / spec.step - Math.round(v / spec.step)) > 1e-9) return "in steps of " + spec.step;
  return "";
}

function directLines(box, lines) {
  box.replaceChildren(...(lines || []).map((line) => {
    const t = line.at_utc ? fmtMoment(line.at_utc) : ""; // with its date when it is not of today
    const tone = line.tone === "good" || line.tone === "warn" || line.tone === "bad" ? line.tone : "muted";
    return h("div", null, st(tone, (t ? t + " " : "") + (line.text || "")));
  }));
}

// The outcome of the change that was sent, once runtime.json has it, and that of a change that came too late.
function resolveDirect() {
  const req = direct.request;
  if (!req || !req.state || req.state === "busy") return;
  const p = direct.pending;
  const change = p && req.id === p.id ? p : direct.late && req.id === direct.late.id ? direct.late : null;
  if (!change) return;
  direct.results.set(change.group, { state: req.state, lines: req.lines || [], at: req.finished_utc });
  // what was typed is the value now: its field no longer reads as "not applied", also when the outcome came late
  if (req.state === "done" || req.state === "partly") for (const key of change.keys || []) direct.edits.delete(change.group + "/" + key);
  if (change === p) direct.pending = null; else direct.late = null;
}

function updateDirect() {
  const settings = direct.settings;
  if (!settings) return;
  resolveDirect();
  directLines(direct.status, settings.status);
  const busy = !!direct.pending;
  if (direct.asking && Date.now() - direct.asking.at >= DIRECT_ASK_MS) direct.asking = null; // not confirmed in time
  for (const g of settings.groups || []) {
    const entry = direct.groups.get(g.id);
    if (!entry) continue;
    entry.spec = g;
    const n = entry.nodes;
    const usable = !!g.available && !busy;
    n.why.textContent = g.available ? "" : (g.why || "Cannot be changed now.");
    n.why.hidden = !!g.available;
    directLines(n.status, g.status);
    let edits = 0, invalid = false;
    for (const f of (g.fields || []).concat(g.more || [])) {
      const field = direct.fields.get(g.id + "/" + f.key);
      if (!field) continue;
      field.spec = f;
      const fn = field.nodes;
      if (f.type === "choice") {
        // asked for, and not yet the value now; the value of now once more only while its field still offers that
        const mine = direct.asking && direct.asking.name === g.id + "/" + f.key ? direct.asking : null;
        const ask = mine && (mine.again ? !!f.again && mine.value === f.value : mine.value !== f.value) ? mine : null;
        for (const b of fn.buttons) {
          b.setAttribute("aria-pressed", b.dataset.value === f.value ? "true" : "false");
          b.classList.toggle("asking", !!ask && b.dataset.value === String(ask.value));
          b.disabled = !usable;
        }
        if (fn.confirm) showAsk(field, f, ask, usable);
        continue;
      }
      const typed = direct.edits.get(g.id + "/" + f.key);
      if (typed === undefined && document.activeElement !== fn.input) fn.input.value = f.value === null || f.value === undefined ? "" : String(f.value);
      fn.input.disabled = !usable;
      const problem = typed === undefined ? "" : directCheck(f, typed);
      fn.input.classList.toggle("error", !!problem);
      fn.now.textContent = typed === undefined ? "" : problem || "now " + f.value + (f.unit ? " " + f.unit : "");
      fn.now.className = "now" + (problem ? " t-bad" : "");
      if (typed !== undefined) { edits += 1; if (problem) invalid = true; }
    }
    n.apply.disabled = !usable || !edits || invalid;
    n.apply.hidden = !n.hasNumbers || !edits; // only once a number has been typed
    const result = direct.pending && direct.pending.group === g.id ? { lines: [{ text: "Applying…" }] } : direct.results.get(g.id);
    directLines(n.result, result ? result.lines : []);
  }
}

function applyDirect(group) {
  const entry = direct.groups.get(group);
  if (!entry || direct.pending || !entry.spec.available) return;
  const vals = {};
  for (const f of (entry.spec.fields || []).concat(entry.spec.more || [])) {
    const typed = direct.edits.get(group + "/" + f.key);
    if (typed === undefined) continue;
    if (directCheck(f, typed)) return;
    vals[f.key] = Number(typed);
  }
  if (Object.keys(vals).length) sendDirect(group, vals);
}

async function sendDirect(group, vals) {
  if (direct.pending) return;
  const id = Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  direct.pending = { id, group, keys: Object.keys(vals), at: Date.now() };
  direct.results.delete(group);
  updateDirect();
  try {
    const res = await api("/api/plugins/settings?id=" + ID);
    if (!res.exists || !res.saved || typeof res.saved !== "object") {
      throw new Error("oeHoe has no saved settings yet: save them once on the tab Settings");
    }
    const cfg = Object.assign({}, res.saved, { board_request: { id, group, values: vals } });
    await api("/api/plugins/settings", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: ID, config: cfg, restart: false }) });
  } catch (err) {
    if (direct.pending && direct.pending.id === id) direct.pending = null;
    direct.results.set(group, { state: "failed", lines: [{ text: "Not sent: " + (err.message || err) + ".", tone: "bad" }] });
    updateDirect();
    return;
  }
  waitForDirect(id);
}

// Reads runtime.json every second until oeHoe reports the outcome: at most 30 s until oeHoe picks the change up,
// and 2 minutes while it says it is busy with it. After that the page is free again; a late outcome still shows.
function waitForDirect(id) {
  const step = async () => {
    if (!direct.pending || direct.pending.id !== id) return;
    await refreshStatus();
    // the tab Settings and that of the board pass the new runtime.json on themselves; the others do not draw these groups
    if (page.tab !== "settings" && page.tab !== "board") syncDirect(page.runtime);
    const q = direct.pending;
    if (!q || q.id !== id) return;
    const req = (page.runtime || {}).board_request || null;
    const busy = !!req && req.id === id && req.state === "busy";
    if (Date.now() - q.at > (busy ? DIRECT_BUSY_MS : DIRECT_WAIT_MS)) {
      direct.pending = null;
      direct.late = { id: q.id, group: q.group, keys: q.keys };
      direct.results.set(q.group, { state: busy ? "busy" : "failed", lines: [busy
        ? { text: "oeHoe is still busy with this change; its outcome shows here when it is done.", tone: "warn" }
        : { text: "oeHoe did not pick up this change within 30 s; its outcome shows here if it still comes. Look at the log, or try again.", tone: "bad" }] });
      updateDirect();
      return;
    }
    setTimeout(step, 1000);
  };
  setTimeout(step, 1000);
}
