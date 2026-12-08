// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// The page of the oeHoe plugin in OpenHop. It is served by OpenHop at
// /plugins/oehoe/ and talks only to OpenHop's own plugin API, with the login of
// the OpenHop dashboard (same origin): the status comes from runtime.json,
// which oeHoe rewrites every few seconds; the settings are config.json.
// Only what OpenHop itself cannot show or set is here.
"use strict";

const ID = "oehoe";
const TOKEN_KEY = "pymc_jwt_token"; // where the OpenHop dashboard keeps its login
const RECEIVERS = {
  sx1261: "SX1261 side radio",
  multisf: "SX1302 multi-SF chain",
  lora_std: "SX1302 LoRa standard chain",
  radio_b: "Radio B (second SX1250), experimental",
};
const LABELS = {
  received: "received", delivered: "to OpenHop", crc_errors: "CRC errors", duplicate_dropped: "duplicates",
  undelivered: "not delivered", noise_floor_estimate: "noise estimate (dBm)", sent: "sent", dropped_ttl: "dropped: too old",
  dropped_overflow: "dropped: queue full", dropped_deadline: "dropped: too late", dropped_hw: "dropped by the hardware",
  retries: "retries", blocked_lbt: "blocked: energy threshold",
  cad_requests: "CAD requests", cad_clear: "CAD clear", cad_busy: "CAD busy", cad_failed: "CAD failed",
  cad_late: "CAD late (own transmitter busy)", cad_skipped: "CAD skipped", enqueued: "queued",
  priority_sent: "sent first (ACK)", errors: "errors", airtime_ms_total: "airtime (ms)", last_tx_at: "last sent",
  last_cad_at: "last CAD",
};

let settings = null; // the last config.json read
let runtime = {}; // the last runtime.json read
const openDetails = new Set();

const $ = (sel) => document.querySelector(sel);

// OpenHop's theme (cookie openhop_theme, set by its dashboard): only "light" is light, every other theme is
// dark; data-theme picks the colours of that theme (openhop-theme.css).
(function applyOpenHopTheme() {
  const m = document.cookie.match(/(?:^|;\s*)openhop_theme=([^;]+)/);
  const id = m ? decodeURIComponent(m[1]) : null;
  const dark = id ? id !== "light" : !(window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches);
  document.documentElement.classList.toggle("dark", dark);
  document.documentElement.dataset.theme = id || (dark ? "dark" : "light");
})();

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

async function api(path, options = {}) {
  const token = localStorage.getItem(TOKEN_KEY);
  if (!token) {
    $("#login").hidden = false;
    throw new Error("not logged in");
  }
  const headers = Object.assign({ Authorization: "Bearer " + token }, options.headers || {});
  const res = await fetch(path, Object.assign({}, options, { headers }));
  if (res.status === 401) {
    $("#login").hidden = false;
    throw new Error("not logged in");
  }
  const body = await res.json().catch(() => ({}));
  if (!res.ok || body.success === false) throw new Error(body.error || res.status + " " + res.statusText);
  $("#login").hidden = true;
  return body;
}

function showError(err) {
  const box = $("#error");
  if (!err || String(err.message) === "not logged in") { box.hidden = true; return; }
  box.textContent = String(err.message || err);
  box.hidden = false;
}

// ---------------------------------------------------------------- formatting

const STATES = {
  running: ["running", "good"],
  starting: ["starting", "warn"],
  stopped: ["stopped", "warn"],
  config_error: ["error in the settings", "bad"],
  setup_needed: ["the Pi needs a setting", "bad"],
  start_failed: ["could not start", "bad"],
  restored: ["OpenHop's own radios restored", "warn"],
  restore_failed: ["OpenHop's own radios not restored", "bad"],
};

const isNum = (v) => typeof v === "number" && isFinite(v);
// "1 packet", "2 packets": a count with its noun, singular for exactly one.
const count = (n, one, many) => n + " " + (n === 1 ? one : many || one + "s");
function fmtMHz(hz) { return hz ? (hz / 1e6).toFixed(3) + " MHz" : "–"; }
function fmtKHz(hz) { return hz ? hz / 1000 + " kHz" : "–"; }
function fmtNum(v, unit) { return v === null || v === undefined ? "–" : v + (unit ? " " + unit : ""); }
function fmtDuration(s) {
  if (!isNum(s)) return "–";
  if (s < 120) return Math.round(s) + " s";
  if (s < 7200) return Math.round(s / 60) + " min";
  if (s < 172800) return (s / 3600).toFixed(1) + " h";
  return (s / 86400).toFixed(1) + " days";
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

function kv(container, pairs) {
  for (const [k, v] of pairs) {
    if (v === undefined) continue;
    container.append(el("span", k, "muted"), el("span", v === null ? "–" : v));
  }
}

// ---------------------------------------------------------------- status

function renderState(rt) {
  $("#board-name").textContent = rt.board || "OpenHop plugin";
  $("#version").textContent = rt.version ? "oeHoe " + rt.version : "";
  const [label, cls] = STATES[rt.state] || [rt.state || "unknown", "warn"];
  const state = $("#state");
  state.replaceChildren();
  const head = el("div");
  head.append(el("span", label, "badge " + cls));
  state.append(head);
  const box = el("div", null, "kv");
  const oh = rt.openhop || {};
  let ohText;
  if (oh.config) {
    ohText = { auto: "managed by oeHoe", off: "not touched", restore: oh.error ? "not restored" : "restored" }[oh.config] || oh.config;
    if (oh.changed) ohText += "; changed, OpenHop restart " + (oh.restart || "?");
    if (oh.error) ohText += " (" + oh.error + ")";
  }
  kv(box, [
    ["Message", rt.error || undefined],
    ["Running for", rt.uptime_s === undefined ? undefined : fmtDuration(rt.uptime_s)],
    // the temperature only when no sensor of the board shows it already (Sensors of the board)
    ["Concentrator", isNum(rt.temperature_c) && !(rt.sensors || []).some((x) => x.ok && x.type === "concentrator_temperature")
      ? rt.temperature_c.toFixed(1) + " °C" : undefined],
    ["Region", rt.region || undefined],
    ["Radios in OpenHop", ohText],
    ["Updated", rt.updated ? new Date(rt.updated).toLocaleTimeString() : undefined],
  ]);
  state.append(box);

  const problems = $("#problems");
  problems.replaceChildren();
  problems.hidden = !(rt.problems && rt.problems.length);
  if (!problems.hidden) {
    problems.append(el("h2", "What the Pi still needs"));
    for (const p of rt.problems) {
      const div = el("div");
      div.append(el("div", p.problem));
      const fix = el("div", null, "muted");
      fix.append("Fix: ", el("code", p.fix));
      div.append(fix);
      problems.append(div);
    }
  }
  // Notes that do not stop the radio: what the GPS of the board still needs (a command, once),
  // an RF centre of the SX1302 too close to channel E or G (a setting to change), and channel G
  // without the diagnosis lines of radio B (an old lora_pkt_fwd, or radio B not free).
  const notices = $("#notices");
  notices.replaceChildren();
  notices.hidden = !(rt.notices && rt.notices.length);
  const GROUPS = {
    gps: { title: "GPS setup", prefix: "Once: ", code: true },
    rf: { title: "RF centre too close to E or G", prefix: "Fix: ", code: false },
    radio_b: { title: "Channel G receives nothing", prefix: "Fix: ", code: false },
  };
  for (const [group, g] of Object.entries(GROUPS)) {
    const items = (rt.notices || []).filter((p) => (p.group || "gps") === group);
    if (!items.length) continue;
    notices.append(el("h2", g.title));
    for (const p of items) {
      const div = el("div");
      div.append(el("div", p.problem));
      const fix = el("div", null, "muted");
      fix.append(g.prefix, g.code ? el("code", p.fix) : p.fix);
      div.append(fix);
      notices.append(div);
    }
  }
}

// ---------------------------------------------------------------- GPS

// The GPS of the board, as OpenHop's own GPS service reports it (GET /api/gps): a short
// summary, to see that the GPS works after the setup. Never the position; OpenHop's own
// GPS page (/gps) has that and all details.
const GPS_STATES = {
  valid_fix: ["fix", "good"],
  invalid_fix: ["no fix yet", "warn"],
  no_data: ["no data from the GPS", "bad"],
  stale: ["no new data from the GPS", "bad"],
  error: ["error", "bad"],
  disabled: ["off in OpenHop", "warn"],
};
const GPS_TIME_SYNC = {
  disabled: "off in OpenHop (gps.time_sync_enabled)",
  waiting_for_fix: "waits for a fix",
  waiting_for_time: "waits for the time from the GPS",
  ready: "ready",
  in_sync: "in step with the GPS",
  synced: "set from the GPS",
  ignored: "the time from the GPS was ignored",
  error: "could not be set",
};
const GPS_REFRESH_MS = 10000;
let gpsNextAt = 0;

async function refreshGps(rt) {
  const card = $("#gps");
  card.hidden = !((rt.board_info || {}).gps && rt.gps !== false);
  if (card.hidden || Date.now() < gpsNextAt) return;
  gpsNextAt = Date.now() + GPS_REFRESH_MS;
  const box = $("#gps-status");
  try {
    const res = await api("/api/gps");
    renderGps(res.data || {});
    $("#gps-link").hidden = false;
  } catch (err) {
    if (String(err.message) === "not logged in") return;
    $("#gps-link").hidden = true; // that OpenHop has no GPS page either
    box.replaceChildren(el("span", "No GPS status from OpenHop (" + err.message + "); a newer OpenHop has it.", "muted"));
  }
}

function fmtUtc(iso) {
  const d = iso ? new Date(iso) : null;
  return d && !isNaN(d) ? d.toISOString().replace("T", " ").replace(/\.\d+Z$/, " UTC") : null;
}

function renderGps(g) {
  const box = $("#gps-status");
  box.replaceChildren();
  const st = g.status || {};
  const fix = g.fix || {};
  const sats = g.satellites || {};
  const snr = sats.snr || {};
  const acc = g.accuracy || {};
  const ts = g.time_sync || {};
  const src = g.source || {};
  const state = g.enabled === false ? "disabled" : st.state;
  const [label, cls] = GPS_STATES[state] || [state || "unknown", "warn"];
  const fixType = fix.gsa_fix_type_label && fix.gsa_fix_type_label !== "no fix" ? fix.gsa_fix_type_label : null;
  const head = el("div");
  head.append(el("span", state === "valid_fix" && fixType ? fixType : label, "badge " + cls));
  box.append(head);
  let clock = GPS_TIME_SYNC[ts.state] || ts.state;
  if (clock && ts.last_success) clock += ", last at " + new Date(ts.last_success).toLocaleTimeString();
  if (clock && isNum(ts.last_offset_seconds) && ts.state === "synced") clock += " (it was " + ts.last_offset_seconds + " s off)";
  const kvBox = el("div", null, "kv");
  kv(kvBox, [
    ["Satellites", isNum(sats.used_count) ? sats.used_count + " used, " + fmtNum(sats.in_view_count) + " in view" : undefined],
    ["Strongest signal", isNum(snr.max) ? snr.max + " dB-Hz" : (isNum(sats.in_view_count) ? null : undefined)],
    ["HDOP", fix.valid && isNum(acc.hdop) ? acc.hdop.toFixed(1) : undefined],
    ["Time from the GPS", fmtUtc((g.time || {}).datetime_utc) || undefined],
    ["Last data", isNum(st.age_seconds) ? fmtDuration(st.age_seconds) + " ago" : undefined],
    ["Clock of the Pi", clock || undefined],
    ["Position in adverts", typeof src.advertise_gps_location === "boolean" ? (src.advertise_gps_location ? "yes" : "no") : undefined],
    ["Source", src.device ? src.device + (src.baud_rate ? ", " + src.baud_rate + " baud" : "") : undefined],
    ["Error", st.last_error || undefined],
  ]);
  box.append(kvBox);
}

function fmtValue(key, v) {
  if (isNum(v) && key.endsWith("_at") && v > 1e9) return new Date(v * 1000).toLocaleTimeString();
  if (isNum(v) && !Number.isInteger(v)) return v.toFixed(1);
  return v;
}

function pairs(container, list) {
  for (const [k, v] of list) {
    if (v === undefined) continue;
    const cell = el("div", null, "pair");
    cell.append(el("span", k, "muted"), el("span", v === null ? "–" : v));
    container.append(cell);
  }
}

function modemDetails(m) {
  const tr = el("tr", null, "details");
  const td = el("td");
  td.colSpan = 14;
  const box = el("div", null, "pairs");
  const extra = [
    ["Preamble (symbols)", m.preamble_length],
    ["RX boost", m.rx_boost === null || m.rx_boost === undefined ? null : (m.rx_boost ? "on" : "off")],
    ["CAD", m.cad_enabled ? "on" : "off"],
    ["Energy threshold", m.energy_threshold_dbm === null || m.energy_threshold_dbm === undefined ? "off" : m.energy_threshold_dbm + " dBm"],
    ["OpenHop change pending", m.change_waiting ? "yes" : "no"],
    ["Refused setting", m.refused ? refusedText(m) : undefined],
  ];
  pairs(box, extra);
  for (const [group, data] of [["RX", m.rx_detail || {}], ["TX", m.tx_detail || {}]]) {
    for (const [k, v] of Object.entries(data)) {
      if (typeof v === "object" && v !== null) {
        pairs(box, [[group + " SNR " + k.replace("snr_bands_", "").replace("_", " "),
          Object.entries(v).map(([band, n]) => band + ": " + n).join(", ")]]);
      } else if (k !== "last_rssi" && k !== "last_snr") {
        pairs(box, [[group + " " + (LABELS[k] || k.replace(/_/g, " ")), fmtValue(k, v)]]);
      }
    }
  }
  td.append(box);
  tr.append(td);
  return tr;
}

// CRC errors, with their share of all received packets: those with a good CRC (rx_detail.received; the
// column RX only counts what went to OpenHop) plus those with a CRC error.
function crcCell(m) {
  const td = el("td", m.crc_errors === undefined ? "–" : m.crc_errors);
  const good = isNum((m.rx_detail || {}).received) ? m.rx_detail.received : m.rx;
  if (isNum(good) && isNum(m.crc_errors) && m.crc_errors > 0) {
    td.append(" ", el("span", "(" + Math.round(100 * m.crc_errors / (good + m.crc_errors)) + " %)", "pct"));
  }
  return td;
}

function renderModems(rt) {
  $("#receive-only").hidden = !rt.receive_only;
  const fl = rt.frame_log || {};
  $("#frame-log-status").hidden = !fl.enabled;
  if (fl.enabled) {
    $("#frame-log-status").textContent = "Frame log: " + count(fl.frames, "frame") + ", " +
      count(fl.crc_errors, "CRC error") + ", " + (fl.bytes / 1e6).toFixed(1) + " MB in " + fl.path +
      (fl.full ? " (full, stopped)" : "") + ".";
  }
  const body = $("#modems tbody");
  body.replaceChildren();
  for (const m of rt.modems || []) {
    const tr = el("tr", null, "modem-row");
    const conn = el("td");
    conn.append(el("span", m.connected ? "connected" : m.refused ? "settings refused" : "not connected",
      "badge " + (m.connected ? "good" : "bad")));
    const rssi = isNum(m.last_rssi_dbm) ? m.last_rssi_dbm + " dBm / " + m.last_snr_db + " dB" : "–";
    const address = el("td");
    address.append(el("code", m.address || "127.0.0.1:" + m.port));
    tr.append(el("td", m.channel || "–"), el("td", (openDetails.has(m.id) ? "▾ " : "▸ ") + m.id), el("td", m.receiver),
      address, conn,
      el("td", fmtMHz(m.frequency_hz)), el("td", fmtKHz(m.bandwidth_hz)),
      el("td", m.spreading_factor ? "SF" + m.spreading_factor : "–"), el("td", m.rx), crcCell(m),
      el("td", m.tx_refused ? m.tx + " (" + m.tx_refused + " refused)" : m.tx),
      el("td", m.cad_busy + " of " + m.cad_requests), el("td", rssi),
      el("td", fmtNum(m.noise_floor_dbm, "dBm")));
    tr.addEventListener("click", () => {
      if (openDetails.has(m.id)) openDetails.delete(m.id); else openDetails.add(m.id);
      renderModems(runtime);
    });
    body.append(tr);
    if (openDetails.has(m.id)) body.append(modemDetails(m));
  }
  if (!(rt.modems || []).length) {
    const tr = el("tr");
    const td = el("td", "No modems running.", "muted");
    td.colSpan = 14;
    tr.append(td);
    body.append(tr);
  }
}

function renderHardware(rt) {
  const box = $("#hardware");
  box.replaceChildren();
  const h = rt.hardware || {};
  const bi = rt.board_info || {};
  kv(box, [
    ["Chips", bi.concentrator ? bi.concentrator + (bi.side_radio ? " + " + bi.side_radio : "") : undefined],
    ["lora_pkt_fwd", h.pktfwd_running === undefined ? undefined
      : (h.pktfwd_running ? "running, pid " + h.pktfwd_pid + ", for " + fmtDuration(h.pktfwd_uptime_s) : "not running") +
        (h.overlay_id ? " · build " + String(h.overlay_id).replace(/^oehoe-overlay-/, "") : "")],
    ["Link", h.link_up === undefined ? undefined
      : (h.link_up ? "up (keep-alive " + fmtNum(h.last_pull_data_age_s, "s") + " ago)" : "down")],
    ["Restarts", h.restart_total === undefined ? undefined
      : h.restarts_last_hour + " in the last hour, " + h.restart_total + " in total"],
    ["Last restart reason", h.last_restart_reason || undefined],
    ["RF centre", h.rf_center_hz ? fmtMHz(h.rf_center_hz) + centreDistances(rt) : undefined],
    ["Channel E (" + (bi.side_radio || "SX1261") + ")",
      (rt.modems || []).some((m) => m.receiver === "sx1261") && h.sx1261 ? sideRadioText(h.sx1261) : undefined],
    ["Channel G (radio B)", (rt.modems || []).some((m) => m.receiver === "radio_b") ? radioBText(h) : undefined],
    ["Late TX acks", h.late_tx_acks],
    ["Packets on no channel", h.rx_unmatched],
    ["Packets with another SF", h.rx_sf_mismatch],
  ]);
  if (!box.childElementCount) box.append(el("span", "No hardware data yet.", "muted"));
}

// How far the RF centre is from channel E and G (it must stay at least min_distance_hz away).
function centreDistances(rt) {
  const c = (rt.hardware || {}).rf_center_hz;
  const rc = caps().rf_center;
  if (!c || !rc) return "";
  const parts = (rt.modems || []).filter((m) => rc.keep_away_from.includes(m.receiver) && m.frequency_hz)
    .map((m) => Math.round(Math.abs(m.frequency_hz - c) / 1000) + " kHz from " + m.channel);
  return parts.length ? " · " + parts.join(", ") + " (min. " + rc.min_distance_hz / 1000 + " kHz)" : "";
}

const chipMode = (mode) => mode === 5 ? "receiving" : "chip mode " + mode; // 5: RX (SX126x GetStatus)

// The last diagnosis line of the SX1261 (about every 10 s).
function sideRadioText(d) {
  const gain = { "0x96": "boosted gain", "0x94": "normal gain" }[d.rx_gain] || (d.rx_gain ? "gain " + d.rx_gain : null);
  return [chipMode(d.mode), isNum(d.rssi_inst) ? "RSSI " + d.rssi_inst + " dBm" : null, gain].filter(Boolean).join(" · ");
}

// The last diagnosis line of radio B (about every 10 s), or why there is none.
function radioBText(h) {
  if (h.radio_b_silent_s) return "no status for " + h.radio_b_silent_s + " s: receives nothing";
  const d = h.radio_b;
  if (!d) return "no status yet";
  const gain = d.gain === "0x0A" ? "own gain" : d.gain ? "gain " + d.gain : null;
  return [chipMode(d.mode), gain, isNum(d.rssi_inst) ? "RSSI " + d.rssi_inst + " dBm" : null,
    count(d.packets, "packet") + ", " + count(d.crc_errors, "CRC error") + ", " + count(d.header_errors, "header error"),
    d.stalls ? "restarted " + (d.stalls === 1 ? "once" : d.stalls + " times") : "no restarts"].filter(Boolean).join(" · ");
}

// A setting from OpenHop that this hardware cannot do, with what OpenHop asked for and why.
function refusedReasons(m) {
  return (m.refused.reasons || [m.refused.reason]).map((x) => String(x).replace(/^channel '[^']*': /, ""));
}

function refusedText(m) {
  const r = m.refused;
  return (r.request ? "OpenHop asks for " + r.request + "; " : "") + "refused: " + refusedReasons(m).join("; ");
}

function renderRefused(rt) {
  const box = $("#refused");
  const bad = (rt.modems || []).filter((m) => m.refused);
  box.replaceChildren();
  box.hidden = !bad.length;
  if (!bad.length) return;
  box.append(el("h2", "Settings this hardware cannot do"));
  for (const m of bad) {
    const r = m.refused;
    box.append(el("div", "'" + m.id + "'" + (m.channel ? " (channel " + m.channel + ")" : "") +
      (r.request ? ": OpenHop asks for " + r.request + ":" : ": refused:")));
    const ul = el("ul");
    for (const reason of refusedReasons(m)) ul.append(el("li", reason));
    box.append(ul);
  }
  box.append(el("div", "Change it in OpenHop (Configuration, Radio Hardware). Until then OpenHop cannot use this radio.", "muted"));
}

function renderStatus(rt) {
  runtime = rt;
  renderState(rt);
  renderRefused(rt);
  renderModems(rt);
  renderFreqBar($("#freqbar-status"), rt);
  renderHardware(rt);
  refreshGps(rt);
  const sensors = $("#sensors");
  sensors.replaceChildren();
  for (const s of rt.sensors || []) {
    const values = s.ok ? Object.entries(s.data || {}).map(([k, v]) => fmtSensor(k, v)).join(", ") : s.error;
    const line = el("div");
    line.append(el("strong", s.label + ": "), el("span", values, s.ok ? "" : "bad"));
    sensors.append(line);
  }
  if (!(rt.sensors || []).length) sensors.append(el("span", "None on this board.", "muted"));
  const events = $("#events");
  events.replaceChildren();
  for (const e of (rt.events || []).slice().reverse()) events.append(eventLine(e));
}

// An event on one line: its severity as a badge, the detail up to "; last state" or 160 characters,
// and all of it on hover.
function eventLine(e) {
  const detail = String(e.detail || "");
  let short = detail.split("; last state")[0];
  if (short.length > 160) short = short.slice(0, 157) + "…";
  const li = el("li");
  li.append(el("span", e.severity, "badge " + ({ error: "bad", warning: "warn" }[e.severity] || "")), " ",
    el("span", e.kind + (short ? ": " + short : "")));
  if (short !== detail) li.title = detail;
  return li;
}

async function refreshStatus() {
  try {
    const res = await api("/api/plugins/runtime?id=" + ID);
    renderStatus(res.exists && res.runtime ? res.runtime : { state: "starting", error: "oeHoe has not reported yet" });
    showError(null);
  } catch (err) { showError(err); }
}

async function restartPlugin() {
  if (!confirm("Restart oeHoe? Reception stops for about 15 s.")) return;
  try {
    await api("/api/plugins/restart", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: ID }),
    });
    $("#restart-note").textContent = "Restarting…";
    showError(null);
  } catch (err) { showError(err); }
}

// ---------------------------------------------------------------- settings

function field(label, name, value, opts = {}) {
  const wrap = el("label");
  wrap.append(el("span", label));
  const input = el("input");
  input.name = name;
  input.type = opts.type || "number";
  if (opts.step) input.step = opts.step;
  if (opts.placeholder !== undefined) input.placeholder = opts.placeholder;
  if (input.type === "password") input.autocomplete = "off";
  input.value = value === undefined || value === null ? "" : value;
  wrap.append(input);
  return wrap;
}

const BANDWIDTHS = {
  sx1261: [62500, 125000, 250000, 500000], multisf: [125000], lora_std: [125000, 250000, 500000],
  radio_b: [62500, 125000, 250000, 500000],
};
let presets = null; // OpenHop's radio presets (GET /api/radio_presets)

const boardById = (id) => ((runtime || {}).boards || []).find((b) => b.id === id) || null;
// The chip of the side radio (channel E) on a board: an SX1261 or an SX1262.
function sideRadioOf(boardId) {
  const info = (runtime || {}).board_info || {};
  return (boardById(boardId) || {}).side_radio || (info.id === boardId ? info.side_radio : null) || "SX1261";
}
function receiverLabel(receiver, sideRadio) {
  return receiver === "sx1261" ? sideRadio + " side radio" : RECEIVERS[receiver] || "";
}
// OpenHop repeats between at most this many radios; the plugin reports the limit in runtime.json.
const maxActive = () => (runtime || {}).max_active_modems || 2;
const modemsOn = () => [...document.querySelectorAll("#radio-slots input[name=enabled]")].filter((b) => b.checked).length;
// The TX power is set in OpenHop; the board can send what is in its TX gain table.
const powerSteps = (p) => p.every((v, i) => i === 0 || v === p[i - 1] + 1) ? p[0] + "-" + p[p.length - 1] : p.join(", ");
const regionByCode = (code) => ((runtime || {}).regions || []).find((r) => r.code === code) || null;

// Every channel of the board as a row: switch it on, name it, give it a port; OpenHop
// sets frequency, bandwidth, SF, CR, TX power and preamble per radio.
const DEFAULT_SLOTS = [
  { channel: "A", receiver: "multisf" }, { channel: "B", receiver: "multisf" }, { channel: "C", receiver: "multisf" },
  { channel: "D", receiver: "multisf" }, { channel: "E", receiver: "sx1261" }, { channel: "F", receiver: "lora_std" },
];
let unplacedModems = []; // modems in config.json that fit no channel of this board: kept as they are

function boardSlots(boardId) {
  const fromBoard = (boardById(boardId) || {}).slots;
  const info = (runtime || {}).board_info || {};
  return (fromBoard && fromBoard.length ? fromBoard : null) || (info.id === boardId && info.slots) || DEFAULT_SLOTS;
}

function modemHost(cfg) {
  const listen = (cfg || settings || {}).listen;
  return !listen || listen === "0.0.0.0" || listen === "::" ? "127.0.0.1" : listen;
}

// Start values for a channel that is switched on for the first time: only until OpenHop
// sets the radio. The first OpenHop preset that fits the region, the board and the receiver.
function startValues(receiver) {
  const code = $("#region").value;
  const r = regionByCode(code) || {};
  const range = (boardById($("#board").value) || {}).frequency_range_hz || null;
  const form = $("#settings-form");
  const lo = code === "CUSTOM" ? Number(form.custom_min.value) * 1e6 : r.tx_freq_min_hz;
  const hi = code === "CUSTOM" ? Number(form.custom_max.value) * 1e6 : r.tx_freq_max_hz;
  const bws = BANDWIDTHS[receiver] || [125000];
  const fits = (f, bw) => (!lo || !hi || (f - bw / 2 >= lo && f + bw / 2 <= hi)) && (!range || (f >= range[0] && f <= range[1]));
  for (const p of presets || []) {
    const f = Math.round(parseFloat(p.frequency) * 1e6);
    const bw = Math.round(parseFloat(p.bandwidth) * 1000);
    if (bws.includes(bw) && fits(f, bw)) {
      return { frequency: f, bandwidth: bw, spreading_factor: parseInt(p.spreading_factor, 10),
        coding_rate: parseInt(p.coding_rate, 10), tx_power: 14 };
    }
  }
  const bw = receiver === "sx1261" || receiver === "radio_b" ? 62500 : receiver === "lora_std" ? 250000 : 125000;
  const f = (code !== "CUSTOM" && r.default_center_hz) || (lo && hi ? Math.round((lo + hi) / 2) : null) ||
    (range ? Math.round((range[0] + range[1]) / 2) : 869525000);
  return { frequency: f, bandwidth: bw, spreading_factor: receiver === "lora_std" ? 11 : 8,
    coding_rate: receiver === "sx1261" || receiver === "radio_b" ? 8 : 5, tx_power: 14 };
}

function startFits(m) {
  const sv = startValues(m.receiver); // same rules; a stored value that breaks them is replaced
  const range = (boardById($("#board").value) || {}).frequency_range_hz || null;
  const r = regionByCode($("#region").value) || {};
  const ok = (BANDWIDTHS[m.receiver] || []).includes(m.bandwidth) && isNum(m.frequency) &&
    (!range || (m.frequency >= range[0] && m.frequency <= range[1])) &&
    (!r.tx_freq_min_hz || (m.frequency >= r.tx_freq_min_hz && m.frequency <= r.tx_freq_max_hz));
  return ok || !sv;
}

function freePort(except) {
  const used = [...document.querySelectorAll("#radio-slots input[name=port]")]
    .filter((i) => i !== except && i.value !== "").map((i) => Number(i.value));
  const apiPort = Number($("#settings-form").api_port.value || 5065);
  let port = 5055;
  while (used.includes(port) || port === apiPort) port++;
  return port;
}

// Bandwidths and spreading factors per receiver, from the backend (runtime.json: receiver_caps).
const caps = () => (runtime || {}).receiver_caps || {};
function capsText(receiver) {
  const c = (caps().receivers || {})[receiver];
  if (!c) return "";
  let s = c.bandwidths_hz.map((b) => b / 1000).join("/") + " kHz · SF" + c.sf[0] + "–" + c.sf[1];
  if (c.all_sf_at_once) s += ", all at once";
  if (c.cad_min_sf) s += " · CAD from SF" + c.cad_min_sf;
  if (c.rx_boost) s += " · RX boost";
  return s;
}

function slotRows(slot, m, host, order, sideRadio) {
  const tr = el("tr", null, "slot");
  tr.dataset.order = String(order); // config order: the first modem stays OpenHop's first radio
  tr.dataset.channel = slot.channel;
  tr.dataset.receiver = slot.receiver;
  tr.dataset.extra = m ? JSON.stringify(m) : "";
  const on = el("input");
  on.type = "checkbox"; on.name = "enabled"; on.checked = !!m && m.enabled !== false;
  const id = el("input");
  id.type = "text"; id.name = "id"; id.value = m ? m.id || "" : ""; id.placeholder = "–";
  const port = el("input");
  port.type = "number"; port.name = "port"; port.min = 1; port.max = 65535; port.value = m && m.port ? m.port : "";
  port.placeholder = "–";
  const address = el("td", null, "address");
  // A setting from OpenHop that this channel cannot do, right under its address
  const live = ((runtime || {}).modems || []).find((x) => m && x.id === m.id);
  const showAddress = () => {
    address.replaceChildren(on.checked && port.value ? el("code", host + ":" + port.value) : el("span", "–", "muted"));
    if (on.checked && live && live.refused) address.append(el("div", refusedText(live), "refused-line"));
  };
  on.addEventListener("change", () => {
    if (on.checked && modemsOn() > maxActive()) {
      on.checked = false;
      const note = $("#modem-limit");
      note.classList.add("bad");
      setTimeout(() => note.classList.remove("bad"), 2500);
      return;
    }
    if (on.checked) {
      if (!id.value) {
        const ids = [...document.querySelectorAll("#radio-slots input[name=id]")].map((i) => i.value);
        let name = "oeHoe-" + slot.channel.toLowerCase();
        while (ids.includes(name)) name += "x";
        id.value = name;
      }
      if (!port.value) port.value = freePort(port);
      if (!tr.dataset.extra) tr.dataset.extra = JSON.stringify(Object.assign({ cad: true }, startValues(slot.receiver)));
    }
    showAddress();
  });
  port.addEventListener("input", showAddress);
  const advBtn = el("button", "Advanced");
  advBtn.type = "button";
  const cell = (child) => { const td = el("td"); td.append(child); return td; };
  const recv = el("td");
  recv.append(el("div", slot.receiver), el("div", receiverLabel(slot.receiver, sideRadio), "muted small"),
    el("div", capsText(slot.receiver), "muted small"));
  tr.append(el("td", slot.channel), recv, cell(on), cell(id), cell(port), address, cell(advBtn));
  showAddress();

  const adv = el("tr", null, "details slot-advanced");
  adv.hidden = true;
  const td = el("td");
  td.colSpan = 7;
  const grid = el("div", null, "grid");
  const cad = el("label");
  const cadBox = el("input");
  cadBox.type = "checkbox"; cadBox.name = "cad"; cadBox.checked = !m || m.cad !== false;
  cad.append(cadBox, " CAD before transmitting (on the SX1261; also sets LBT in OpenHop)");
  grid.append(cad,
    field("Energy threshold (dBm; empty: off)", "energy_threshold", m ? m.energy_threshold : undefined, { placeholder: "off" }),
    field("RSSI correction (dB)", "rssi_offset_db", m ? m.rssi_offset_db : undefined, { step: "0.1", placeholder: "board value" }));
  grid.append(field("Token (only if OpenHop runs elsewhere)", "token", m ? m.token : undefined, { type: "password", placeholder: "none" }));
  td.append(grid);
  adv.append(td);
  advBtn.addEventListener("click", () => { adv.hidden = !adv.hidden; });
  return [tr, adv];
}

function renderSlots(cfg) {
  const slots = boardSlots(cfg.board);
  const taken = new Map();
  const rest = [];
  for (const m of cfg.modems || []) {
    const letter = String(m.channel || "").toUpperCase();
    const slot = slots.find((s) => s.channel === letter && s.receiver === m.receiver);
    if (slot && !taken.has(letter)) taken.set(letter, m); else rest.push(m);
  }
  unplacedModems = [];
  for (const m of rest) {
    const slot = slots.find((s) => s.receiver === m.receiver && !taken.has(s.channel));
    if (slot) taken.set(slot.channel, m); else unplacedModems.push(m);
  }
  const body = $("#radio-slots tbody");
  body.replaceChildren();
  const host = modemHost(cfg);
  const orderOf = new Map((cfg.modems || []).map((m, i) => [m, i]));
  slots.forEach((slot, i) => {
    const m = taken.get(slot.channel);
    body.append(...slotRows(slot, m, host, m && orderOf.has(m) ? orderOf.get(m) : 1000 + i, sideRadioOf(cfg.board)));
  });
  $("#other-modems").textContent = unplacedModems.length
    ? "Kept, but no channel for it on this board: " + unplacedModems.map((m) => m.id + " (" + m.receiver + ")").join(", ")
    : "";
  $("#modem-limit").textContent = "At most " + maxActive() + " channels at a time: OpenHop bridges " + maxActive() + " radios.";
  const shared = caps().shared_radio;
  const sharedSlots = shared ? slots.filter((s) => shared.receivers.includes(s.receiver)).map((s) => s.channel) : [];
  const sharedBox = $("#shared-radio");
  sharedBox.replaceChildren();
  if (sharedSlots.length > 1) {
    const off = shared.max_offset_hz;
    const center = ((runtime || {}).hardware || {}).rf_center_hz;
    const list = sharedSlots.slice(0, -1).join(", ") + " and " + sharedSlots[sharedSlots.length - 1];
    const items = [
      list + " share one radio and must fit around its RF centre: 125 kHz up to " + off["125000"] / 1000 +
        " kHz away, 250 kHz " + off["250000"] / 1000 + " kHz, 500 kHz " + off["500000"] / 1000 + " kHz. " +
        "The multi-SF channels are 125 kHz only.",
      "E and G can use any frequency.",
      ...rfCenterRule(center),
      slots.some((s) => s.receiver === "radio_b")
        ? "While G is on, the other channels use a fixed gain: a very strong signal close by can overload them."
        : null,
    ].filter(Boolean);
    const ul = el("ul", null, "rules");
    for (const t of items) ul.append(el("li", t));
    sharedBox.append(ul);
  }
  renderFreqBar($("#freqbar-settings"), runtime || {});
  const tx = caps().tx;
  $("#tx-caps").textContent = tx
    ? "All channels transmit through the SX1302: SF" + tx.sf[0] + "–" + tx.sf[1] + ", at 62.5 kHz SF" +
      tx.sf_62k5[0] + "–" + tx.sf_62k5[1] + " for now."
    : "";
  updateHowto();
}

// The range the RF centre may not have: within min_distance_hz of channel E and G, where the radios
// of the SX1302 make the side radio deaf. With the frequencies OpenHop set (runtime.json).
function rfCenterRule(center) {
  const rc = caps().rf_center;
  if (!rc) return [];
  const km = rc.min_distance_hz / 1000;
  const zones = ((runtime || {}).modems || [])
    .filter((m) => rc.keep_away_from.includes(m.receiver) && m.frequency_hz)
    .map((m) => "between " + ((m.frequency_hz - rc.min_distance_hz) / 1e6).toFixed(3) + " and " +
      ((m.frequency_hz + rc.min_distance_hz) / 1e6).toFixed(3) + " MHz (" + m.channel + ")");
  return [
    "oeHoe picks the RF centre" + (center ? " (now " + (center / 1e6).toFixed(3) + " MHz)" : "") + ", at least " + km +
      " kHz from E and G, or they go deaf" + (zones.length ? ": never " + zones.join(" or ") : "") +
      ". This limits only the centre; a plan that leaves no room for it is refused. Set it by hand under Advanced.",
  ];
}

// ---------------------------------------------------------------- frequency bar

const SVG_NS = "http://www.w3.org/2000/svg";
function svgEl(tag, attrs, text) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
  if (text !== undefined) node.textContent = text;
  return node;
}

// The channels that are on (frequencies from OpenHop), the RF centre, the range around it in which the
// 125 kHz channels of the SX1302 fit, and the ranges where the centre may not be: within
// min_distance_hz of channel E and G.
function renderFreqBar(box, rt) {
  const modems = (rt.modems || []).filter((m) => m.frequency_hz && m.bandwidth_hz);
  box.replaceChildren();
  box.hidden = !modems.length;
  if (!modems.length) return;
  const c = caps();
  const rc = c.rf_center;
  const centre = (rt.hardware || {}).rf_center_hz;
  const isSide = (m) => (rc ? rc.keep_away_from : ["sx1261", "radio_b"]).includes(m.receiver);
  const zones = [];  // within min_distance_hz of E or G, overlapping ranges joined
  for (const [a, b] of (rc ? modems.filter(isSide).map((m) => [m.frequency_hz - rc.min_distance_hz, m.frequency_hz + rc.min_distance_hz]) : [])
    .sort((p, q) => p[0] - q[0])) {
    const last = zones[zones.length - 1];
    if (last && a <= last[1]) last[1] = Math.max(last[1], b); else zones.push([a, b]);
  }
  const ifHalf = centre && c.shared_radio ? c.shared_radio.max_offset_hz["125000"] : 0;
  const edges = modems.flatMap((m) => [m.frequency_hz - m.bandwidth_hz / 2, m.frequency_hz + m.bandwidth_hz / 2])
    .concat(zones.flat(), centre ? [centre - ifHalf, centre + ifHalf] : []);
  let lo = Math.min(...edges), hi = Math.max(...edges);
  const margin = Math.max(40e3, (hi - lo) * 0.04);
  lo -= margin; hi += margin;
  const W = 1000, H = 96, AXIS = 76;
  const x = (f) => ((f - lo) / (hi - lo)) * W;
  const svg = svgEl("svg", { viewBox: "0 0 " + W + " " + H, role: "img",
    "aria-label": "Channels, RF centre and the ranges where the RF centre may not be" });
  if (centre && ifHalf) {
    svg.append(svgEl("rect", { class: "if-range", x: x(centre - ifHalf), y: 20, width: x(centre + ifHalf) - x(centre - ifHalf), height: 34, rx: 4 }));
  }
  for (const [a, b] of zones) {
    svg.append(svgEl("rect", { class: "zone", x: x(a), y: 58, width: x(b) - x(a), height: 12, rx: 2 }));
    if (x(b) - x(a) > 70) svg.append(svgEl("text", { class: "note", x: (x(a) + x(b)) / 2, y: 67.5, "text-anchor": "middle" }, "no RF centre"));
  }
  for (const m of modems) {
    const a = x(m.frequency_hz - m.bandwidth_hz / 2), w = Math.max(3, x(m.frequency_hz + m.bandwidth_hz / 2) - a);
    svg.append(svgEl("rect", { class: "chan" + (isSide(m) ? " side" : ""), x: a, y: 26, width: w, height: 22, rx: 3 }));
    svg.append(svgEl("text", { class: "chan-label", x: a + w / 2, y: w >= 14 ? 41.5 : 21 }, m.channel || "?"));
  }
  if (centre) {
    svg.append(svgEl("line", { class: "centre", x1: x(centre), y1: 14, x2: x(centre), y2: AXIS }));
    svg.append(svgEl("text", { class: "centre-label", x: Math.min(W - 70, Math.max(70, x(centre))), y: 10 },
      "RF centre " + (centre / 1e6).toFixed(3)));
  }
  svg.append(svgEl("line", { class: "axis", x1: 0, y1: AXIS, x2: W, y2: AXIS }));
  const step = [50e3, 100e3, 200e3, 250e3, 500e3, 1e6].find((s) => (hi - lo) / s <= 9) || 2e6;
  const decimals = step % 1e6 === 0 ? 0 : step % 100e3 === 0 ? 1 : 2;
  for (let f = Math.ceil(lo / step) * step; f <= hi; f += step) {
    svg.append(svgEl("line", { class: "tick", x1: x(f), y1: AXIS, x2: x(f), y2: AXIS + 5 }));
    svg.append(svgEl("text", { class: "tick-label", x: x(f), y: AXIS + 17 }, (f / 1e6).toFixed(decimals)));
  }
  box.append(svg);
  const legend = el("div", null, "legend");
  legend.append(el("span", "SX1302 channel (A–D, F)", "l-chan"), el("span", "side radio (E, G)", "l-side"));
  if (centre && ifHalf) legend.append(el("span", "room for 125 kHz channels", "l-if"));
  if (zones.length) legend.append(el("span", "no RF centre (within " + rc.min_distance_hz / 1000 + " kHz of E or G)", "l-zone"));
  if (centre) legend.append(el("span", "RF centre", "l-centre"));
  box.append(legend);
}

function updateHowto() {
  const mode = $("#settings-form").openhop_config.value;
  $("#openhop-howto").textContent = mode === "auto"
    ? "oeHoe adds these radios to OpenHop under these names; renaming one here renames it there (OpenHop restarts)."
    : "Add a radio of type modem_tcp in OpenHop for each channel that is on, with the address shown.";
}

function setVal(form, name, value, fallback) {
  const input = form.elements[name];
  input.value = value === undefined || value === null ? "" : value;
  if (fallback !== undefined) input.placeholder = fallback;
}

function fillRegions(boardId, selected) {
  const sel = $("#region");
  sel.replaceChildren();
  const board = boardById(boardId);
  const all = ((runtime || {}).regions || []).map((r) => r.code).filter((c) => c !== "CUSTOM");
  const codes = [...new Set([...(board && board.regions && board.regions.length ? board.regions : all), "CUSTOM"])];
  for (const c of codes) {
    const r = regionByCode(c);
    const o = el("option", r ? r.display_name : c);
    o.value = c;
    sel.append(o);
  }
  sel.value = codes.includes(selected) ? selected : codes[0];
  updateRegionInfo();
}

function updateRegionInfo() {
  const code = $("#region").value;
  const r = regionByCode(code) || {};
  $("#custom-bounds").hidden = code !== "CUSTOM";
  $("#region-info").textContent = code === "CUSTOM"
    ? "Your own TX frequency limits; you are responsible for them."
    : (r.description || "") + (r.tx_freq_min_mhz ? " (TX " + r.tx_freq_min_mhz + "–" + r.tx_freq_max_mhz + " MHz)" : "");
  $("#duty-hint").textContent = code === "CUSTOM" ? "" : "The rules of the region are under Board.";
}

function fillSettings(cfg, rt) {
  runtime = Object.assign({}, runtime, rt || {});
  const form = $("#settings-form");
  const info = (rt || {}).board_info || {};
  const board = $("#board");
  board.replaceChildren();
  const boards = (rt || {}).boards || [];
  for (const b of boards) {
    const o = el("option", b.name + " (" + b.id + ")");
    o.value = b.id;
    board.append(o);
  }
  if (!boards.find((b) => b.id === cfg.board)) {
    const o = el("option", cfg.board);
    o.value = cfg.board;
    board.append(o);
  }
  board.value = cfg.board;
  board.onchange = () => {
    const b = boardById(board.value);
    $("#board-info").textContent = "Applies after saving.";
    $("#gps-row").hidden = !(b && b.gps);
    fillRegions(board.value, b && b.default_region);
    updateRegionInfo();
    renderSlots(Object.assign({}, readSettings(), { board: board.value }));
  };
  $("#board-info").textContent = info.concentrator
    ? info.concentrator + (info.side_radio ? " + " + info.side_radio : "") +
      (info.sensors && info.sensors.length ? " · sensors: " + info.sensors.map((s) => s.label).join(", ") : "")
    : "";
  const options = (cfg.backend || {}).options || {};
  fillRegions(cfg.board, cfg.region || (boardById(cfg.board) || {}).default_region || "EU868");
  $("#region").onchange = () => updateRegionInfo();
  setVal(form, "custom_min", options.region_tx_freq_min ? options.region_tx_freq_min / 1e6 : "");
  setVal(form, "custom_max", options.region_tx_freq_max ? options.region_tx_freq_max / 1e6 : "");
  form.sensors.checked = !cfg.sensors || cfg.sensors.enabled !== false;
  form.openhop_config.value = (cfg.plugin || {}).openhop_config || "auto";
  form.openhop_config.onchange = updateHowto;
  const powers = (boardById(cfg.board) || {}).tx_powers_dbm || [];
  $("#power-table").textContent = powers.length ? "This board sends " + powerSteps(powers) + " dBm." : "";
  form.receive_only.checked = !!cfg.receive_only;
  form.gps.checked = cfg.gps !== false;
  $("#gps-row").hidden = !(boardById(cfg.board) || {}).gps;
  form.frame_log.checked = !!(cfg.frame_log && cfg.frame_log.enabled);
  $("#frame-log-path").textContent = (cfg.frame_log && cfg.frame_log.path) || "frames.csv";
  const tx = cfg.tx || {};
  setVal(form, "tx_queue_size", tx.queue_size, "15");
  setVal(form, "tx_ttl_s", tx.ttl_s, "60");
  setVal(form, "tx_max_retries", tx.max_retries, "2");
  setVal(form, "tx_deadline_s", tx.deadline_s, "9");
  setVal(form, "sensor_interval", (cfg.sensors || {}).poll_interval_s, "30");
  setVal(form, "api_port", (cfg.api || {}).port, "5065");
  setVal(form, "rf_center_mhz", options.rf_center_hz ? options.rf_center_hz / 1e6 : "", "automatic");
  renderSlots(cfg);
}

async function loadSettings() {
  try {
    const [res, rt] = await Promise.all([
      api("/api/plugins/settings?id=" + ID),
      api("/api/plugins/runtime?id=" + ID).catch(() => ({})),
    ]);
    if (presets === null) {
      presets = [];
      api("/api/radio_presets").then((p) => { presets = p.presets || []; }).catch(() => {});
    }
    settings = res.config || res.defaults || {};
    fillSettings(settings, (rt || {}).runtime || runtime);
    showError(null);
  } catch (err) { showError(err); }
}

function numberOrDelete(obj, key, raw) {
  if (raw === "" || raw === undefined) delete obj[key];
  else obj[key] = Number(raw);
}

function readSettings() {
  const form = $("#settings-form");
  const cfg = JSON.parse(JSON.stringify(settings || {}));
  cfg.board = form.board.value;
  cfg.region = form.region.value;
  delete cfg.antenna_gain_dbi; // no power limit any more, so no antenna gain
  cfg.sensors = Object.assign({}, cfg.sensors, { enabled: form.sensors.checked });
  numberOrDelete(cfg.sensors, "poll_interval_s", form.sensor_interval.value);
  cfg.plugin = Object.assign({}, cfg.plugin, { openhop_config: form.openhop_config.value });
  delete cfg.duty_cycle; // the duty cycle is set in OpenHop
  cfg.tx = Object.assign({}, cfg.tx);
  numberOrDelete(cfg.tx, "queue_size", form.tx_queue_size.value);
  numberOrDelete(cfg.tx, "ttl_s", form.tx_ttl_s.value);
  numberOrDelete(cfg.tx, "max_retries", form.tx_max_retries.value);
  numberOrDelete(cfg.tx, "deadline_s", form.tx_deadline_s.value);
  cfg.api = Object.assign({}, cfg.api);
  numberOrDelete(cfg.api, "port", form.api_port.value);
  cfg.backend = Object.assign({ type: "sx1302" }, cfg.backend);
  const o = cfg.backend.options = Object.assign({}, cfg.backend.options);
  delete o.cad_reset_after_tx; // a trial option of earlier versions, gone
  if (form.receive_only.checked) cfg.receive_only = true; else delete cfg.receive_only;
  if (form.gps.checked) delete cfg.gps; else cfg.gps = false;
  cfg.frame_log = Object.assign({}, cfg.frame_log, { enabled: form.frame_log.checked });
  const mhz = (v) => (v === "" ? undefined : Math.round(Number(v) * 1e6));
  if (cfg.region === "CUSTOM" && form.custom_min.value !== "" && form.custom_max.value !== "") {
    o.region_tx_freq_min = mhz(form.custom_min.value);
    o.region_tx_freq_max = mhz(form.custom_max.value);
  } else {
    delete o.region_tx_freq_min;
    delete o.region_tx_freq_max;
  }
  if (form.rf_center_mhz.value !== "") o.rf_center_hz = mhz(form.rf_center_mhz.value); else delete o.rf_center_hz;
  const entries = [];
  for (const tr of document.querySelectorAll("#radio-slots tbody tr.slot")) {
    const on = tr.querySelector("input[name=enabled]").checked;
    if (!tr.dataset.extra && !on) continue; // never configured and off
    const m = Object.assign({}, tr.dataset.extra ? JSON.parse(tr.dataset.extra) : startValues(tr.dataset.receiver));
    m.channel = tr.dataset.channel;
    m.receiver = tr.dataset.receiver;
    delete m.rx_boost; // set in OpenHop; 'board default' there is the board profile's value
    m.id = tr.querySelector("input[name=id]").value.trim();
    const port = tr.querySelector("input[name=port]").value;
    m.port = port === "" ? undefined : Number(port);
    if (on) delete m.enabled; else m.enabled = false;
    const adv = tr.nextElementSibling;
    for (const i of adv.querySelectorAll("input, select")) {
      if (i.name === "cad") m.cad = i.checked;
      else if (i.name === "token") { if (i.value.trim() === "") delete m.token; else m.token = i.value.trim(); }
      else numberOrDelete(m, i.name, i.value);
    }
    // Start values only matter until OpenHop sets the radio; keep them within the board and the region.
    if (!startFits(m)) Object.assign(m, startValues(m.receiver));
    entries.push([Number(tr.dataset.order), m]);
  }
  // Configured channels keep their order; channels switched on now come after them.
  cfg.modems = entries.sort((a, b) => a[0] - b[0]).map((e) => e[1]);
  for (const m of unplacedModems) cfg.modems.push(m);
  return cfg;
}

function validate(cfg) {
  const errors = [];
  const ids = new Set();
  const ports = new Map();
  const apiPort = (cfg.api || {}).port || 5065;
  const region = regionByCode(cfg.region) || {};
  const o = (cfg.backend || {}).options || {};
  const txMin = cfg.region === "CUSTOM" ? o.region_tx_freq_min : region.tx_freq_min_hz;
  const txMax = cfg.region === "CUSTOM" ? o.region_tx_freq_max : region.tx_freq_max_hz;
  if (cfg.region === "CUSTOM" && (txMin === undefined || txMax === undefined || txMin >= txMax)) {
    errors.push("CUSTOM region: enter the lowest and highest TX frequency");
  }
  cfg.modems.forEach((m, i) => {
    const name = "channel " + (m.channel || "?") + (m.id ? " ('" + m.id + "')" : "");
    if (!m.id || !/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(m.id)) errors.push(name + ": use letters, digits, '.', '_' or '-' in the name");
    else if (ids.has(m.id)) errors.push(name + ": name already used");
    ids.add(m.id);
    if (!Number.isInteger(m.port) || m.port < 1 || m.port > 65535) errors.push(name + ": port 1 to 65535");
    else if (ports.has(m.port)) errors.push(name + ": port " + m.port + " is also used by " + ports.get(m.port));
    else if (m.port === apiPort) errors.push(name + ": port " + m.port + " is oeHoe's HTTP port");
    ports.set(m.port, name);
  });
  if (!cfg.modems.some((m) => m.enabled !== false)) errors.push("Switch at least one channel on.");
  const on = cfg.modems.filter((m) => m.enabled !== false).length;
  if (on > maxActive()) {
    errors.push(on + " channels are on; at most " + maxActive() + " at a time.");
  }
  return errors;
}

async function saveSettings(ev) {
  ev.preventDefault();
  const cfg = readSettings();
  const errors = validate(cfg);
  const box = $("#form-errors");
  box.replaceChildren();
  box.hidden = !errors.length;
  if (errors.length) {
    for (const e of errors) box.append(el("div", e));
    return;
  }
  if (cfg.plugin.openhop_config === "restore" &&
      !confirm("Restore OpenHop's own radios? oeHoe stops using the hardware.")) return;
  try {
    await api("/api/plugins/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: ID, config: cfg, restart: true }),
    });
    settings = cfg;
    $("#saved").textContent = "Saved. oeHoe restarts (about 15 s).";
    showError(null);
  } catch (err) { showError(err); }
}

// ---------------------------------------------------------------- log

async function loadLog() {
  try {
    const res = await api("/api/plugins/logs?id=" + ID + "&tail=300");
    const pre = $("#log");
    pre.textContent = (res.lines || []).join("\n");
    pre.scrollTop = pre.scrollHeight;
    showError(null);
  } catch (err) { showError(err); }
}

// ---------------------------------------------------------------- tabs

function showTab(name) {
  for (const b of document.querySelectorAll("nav button")) b.classList.toggle("active", b.dataset.tab === name);
  for (const s of document.querySelectorAll("main section")) s.hidden = s.id !== "tab-" + name;
  if (name === "settings") loadSettings();
  if (name === "charts") loadCharts();
  if (name === "log") loadLog();
}

for (const b of document.querySelectorAll("nav button")) b.addEventListener("click", () => showTab(b.dataset.tab));
$("#settings-form").addEventListener("submit", saveSettings);
$("#reload-log").addEventListener("click", loadLog);
$("#chart-reload").addEventListener("click", loadCharts);
$("#chart-hours").addEventListener("change", loadCharts);
$("#chart-radio").addEventListener("change", renderCharts);
$("#restart").addEventListener("click", restartPlugin);

// OpenHop opens this page in a new tab, without its own menu: a way back, unless this page is OpenHop's start page.
$("#back").hidden = !location.pathname.startsWith("/plugins/");

refreshStatus();
setInterval(() => { if (!$("#tab-status").hidden) refreshStatus(); }, 5000);
