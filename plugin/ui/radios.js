// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page, tab Radios: the channels with all their counters, the frequency plan, the radios behind
// the channels as the hardware reports them, the nodes they hear directly, and the spectrum a radio measures between
// its packets.
"use strict";

const LABELS = {
  received: "received", delivered: "to OpenHop", crc_errors: "CRC errors", header_errors: "header errors",
  duplicate_dropped: "duplicates", undelivered: "not delivered", noise_floor_estimate: "noise estimate (dBm)",
  rearms: "receiver set up again", last_frame_at: "last frame",
  sent: "sent", enqueued: "queued", dropped_ttl: "dropped: too old", dropped_overflow: "dropped: queue full",
  dropped_deadline: "dropped: too late", dropped_hw: "dropped by the hardware", retries: "retries",
  blocked_lbt: "waited for a clear channel", blocked_limit: "held back by a limit", errors: "errors",
  priority_sent: "sent first (ACK)", airtime_ms_total: "airtime", last_tx_at: "last sent",
  overhead_ms: "last packet took, beyond its airtime",
  cad_requests: "checks", cad_clear: "clear", cad_busy: "busy", cad_failed: "failed",
  cad_late: "late (own transmitter busy)", cad_skipped: "skipped", last_cad_at: "last check",
};
const RX_KEYS = ["received", "delivered", "crc_errors", "header_errors", "duplicate_dropped", "undelivered", "rearms",
  "noise_floor_estimate", "last_frame_at"];
const TX_KEYS = ["enqueued", "sent", "priority_sent", "retries", "dropped_ttl", "dropped_overflow", "dropped_deadline",
  "dropped_hw", "blocked_limit", "errors", "airtime_ms_total", "overhead_ms", "last_tx_at"];
const CAD_KEYS = ["cad_requests", "cad_clear", "cad_busy", "cad_failed", "cad_late", "cad_skipped", "blocked_lbt", "last_cad_at"];
const openDetails = new Set(); // the channels whose counters are open: they stay open on a redraw
const openedForRefusal = new Set(); // the channels that were opened once because OpenHop asks for what they cannot do
let rulesOpen = false; // "How the channels fit together" under the plan: it too stays open on a redraw
let allNodes = false; // the whole table of the nodes, not only its first rows: it too stays open on a redraw

const caps = () => (page.runtime || {}).receiver_caps || {};

function fmtCounter(key, v) {
  if (v === null || v === undefined) return undefined;
  if (key.endsWith("_at")) return isNum(v) && v > 1e9 ? fmtClock(v) + " (" + fmtAgo(v) + ")" : "–";
  if (key === "airtime_ms_total") return isNum(v) ? fmtDuration(v / 1000) : "–";
  if (key === "overhead_ms") return isNum(v) ? fmtInt(v) + " ms" : "–"; // measured: the check before it, and the driver
  if (key === "noise_floor_estimate") return fmtNum(v, 1);
  return isNum(v) ? fmtInt(v) : String(v);
}

function renderRadios(rt) {
  const box = $("#tab-radios");
  const modems = rt.modems || [];
  const max = rt.max_active_modems || 2;
  const parts = [pageHead("Radios", "Channels and radios", null, !reports(rt) ? null
    : h("div", "meta", h("div", null, "Up to ", h("b", null, String(max)), " channels at a time"),
      h("div", null, "Each channel is a radio in OpenHop")))];

  const chans = section("Channels", "In OpenHop", "Click a channel for its counters, and for what OpenHop can set on it.", true);
  chans.append(channelTable(modems, rt));
  parts.push(chans);

  let bar = null;
  if (modems.some((m) => m.frequency_hz && m.bandwidth_hz)) {
    const plan = section("Frequency plan", "Where the channels are", ownRadios(rt).length ? "Each radio on its own row, across the band of the board."
      : (rt.hardware || {}).rf_center_hz ? "With the RF centre of the SX1302." : null);
    const panel = h("div", "panel");
    bar = h("div", "freqbar"); // drawn below, once it has its place on the page
    panel.append(bar);
    const rules = planRules(rt);
    if (rules.length) {
      const d = h("details", null, h("summary", { class: "link", text: "How the channels fit together", style: "margin-top:14px" }));
      d.open = rulesOpen;
      d.addEventListener("toggle", () => { rulesOpen = d.open; });
      const ul = h("ul", "rule-list");
      for (const t of rules) ul.append(h("li", null, t));
      d.append(ul);
      panel.append(d);
    }
    plan.append(panel);
    parts.push(plan);
  }

  const hw = section("Hardware", "The radios behind the channels", "As the radios and their driver report them.");
  hw.append(radioPanels(rt));
  const note = (rt.board_page || {}).radios_note; // what the board says about the levels of its radios
  if (note && note.text) hw.append(h("p", "hint" + (note.tone === "warn" || note.tone === "bad" ? " t-" + note.tone : ""), note.text));
  parts.push(hw);

  const heard = nodesSection(rt);
  if (heard) parts.push(heard);

  const spec = (rt.board_page || {}).spectrum || rt.spectrum; // of the board, or of the side radio of an SX1302 board
  const sec = spec ? spectrumSection(spec) : null;
  if (sec) parts.push(sec);
  else if (radioSpectrum) { if (radioSpectrum.chart) radioSpectrum.chart.destroy(); radioSpectrum = null; }
  box.replaceChildren(...parts);
  if (bar) renderFreqBar(bar, rt); // now that it has its place: the drawing is made no wider than that (planWidth)
  if (spec && radioSpectrum && !radioSpectrum.chart) drawSpectrum(spec);
}

// ---------------------------------------------------------------- the table of channels

function channelTable(modems, rt) {
  const wrap = h("div", "table-box");
  const table = h("table", "table channel-table");
  const head = ["", "Channel", "Name", "Frequency", "Received", "CRC errors", "Transmitted", "Channel busy", "Last RSSI / SNR", "OpenHop"];
  const nums = new Set([4, 5, 6, 7, 8]);
  table.append(h("thead", null, h("tr", null, head.map((t, i) => h("th", nums.has(i) ? "number" : null, t)))));
  const body = h("tbody");
  for (const m of modems) {
    // A channel whose settings are refused opens once by itself: what it can do is the answer to the refusal.
    if (!m.refused) openedForRefusal.delete(m.id);
    else if (!openedForRefusal.has(m.id)) { openedForRefusal.add(m.id); openDetails.add(m.id); }
    const open = openDetails.has(m.id);
    const good = isNum((m.rx_detail || {}).received) ? m.rx_detail.received : m.rx;
    const share = pctText(m.crc_errors, (good || 0) + (m.crc_errors || 0));
    const radio = ((rt.hardware || {}).radios || []).find((r) => r.receiver === m.receiver);
    const tr = h("tr", "clickable" + (open ? " open" : ""),
      h("td", null, h("button", { type: "button", class: "caret-button", "aria-expanded": open ? "true" : "false",
        "aria-label": "The counters of " + m.id, dataset: { channel: m.id } }, h("span", { class: "caret", "aria-hidden": "true" }))),
      h("td", null, h("span", "letter", m.channel || "?")),
      h("td", null, h("b", { style: "font-weight:500", text: m.id }), h("span", "small", radio ? radio.label : receiverName(m.receiver, rt))),
      // a value stays with its unit ("62.5 kHz", "CR 4/5"): in a narrow column the line breaks only between the values
      h("td", "mono", fmtMHz(m.frequency_hz), h("span", "small", [fmtKHz(m.bandwidth_hz), m.spreading_factor ? "SF" + m.spreading_factor : "–",
        m.coding_rate ? "CR 4/" + m.coding_rate : "–"].map((value) => value.replace(/ /g, "\u00a0")).join(" · "))),
      // on a phone the row is a block and the head of the table is out of sight: each value says what it is (label)
      h("td", { class: "number", dataset: { label: "Received" } }, fmtInt(m.rx),
        isNum(m.silent_s) ? h("span", "small", "nothing for " + fmtDuration(m.silent_s)) : null),
      h("td", { class: "number", dataset: { label: "CRC errors" } }, fmtInt(m.crc_errors),
        share !== null && m.crc_errors ? h("span", "small", share + " % of the frames") : null),
      h("td", { class: "number", dataset: { label: "Transmitted" }, title: noTx(m, rt) ? upFirst(noTx(m, rt)) : null },
        noTx(m, rt) ? "off" : fmtInt(m.tx),
        m.tx_refused ? h("span", "small", m.tx_refused + " refused") : null),
      h("td", { class: "number", dataset: { label: "Channel busy" } }, m.cad_requests ? pctText(m.cad_busy, m.cad_requests) + " %" : "–",
        m.cad_requests ? h("span", "small", "of " + count(m.cad_requests, "check")) : null),
      h("td", { class: "number", dataset: { label: "Last RSSI / SNR" } }, isNum(m.last_rssi_dbm) ? fmtNum(Number(fmtRounded(m.last_rssi_dbm, 1))) + " dBm" : "–",
        isNum(m.last_snr_db) ? h("span", "small", "SNR " + fmtNum(Number(fmtRounded(m.last_snr_db, 2))) + " dB") : null),
      h("td", { dataset: { label: "OpenHop" } }, m.refused ? st("bad", "refused") : m.connected ? st("good", "connected") : st("warn", "waiting")));
    tr.addEventListener("click", (ev) => { // anywhere on the row; the button is there for a keyboard and a screen reader
      const byButton = ev.target.closest && ev.target.closest(".caret-button");
      if (openDetails.has(m.id)) openDetails.delete(m.id); else openDetails.add(m.id);
      renderRadios(page.runtime);
      const again = byButton && [...document.querySelectorAll(".caret-button")].find((b) => b.dataset.channel === m.id);
      if (again) again.focus({ preventScroll: true });
    });
    body.append(tr);
    if (open) body.append(h("tr", "detail", h("td", { colspan: head.length }, channelDetails(m, rt))));
  }
  if (!modems.length) body.append(h("tr", null, h("td", { colspan: head.length, class: "t-muted", text: reports(rt) ? "No channel is on." : noReport(rt) })));
  table.append(body);
  wrap.append(table);
  return wrap;
}

function channelDetails(m, rt) {
  const bi = rt.board_info || {};
  const block = (title, rows, below) => {
    const list = values(rows);
    return list.childElementCount ? h("div", null, h("h4", null, title), list, below) : null;
  };
  const rx = m.rx_detail || {}, tx = m.tx_detail || {};
  const openhop = openhopSettings(m, rt);
  // What oeHoe itself keeps for this channel. Without the table of OpenHop's fields (oeHoe has not said what this
  // receiver can do) the fields of OpenHop that the status carries are here too, as before.
  const own = block(openhop ? "Set in oeHoe" : "Settings", [
    ["TX power", openhop || !isNum(m.tx_power_dbm) ? undefined : m.tx_power_dbm + " dBm", { note: bi.tx_power_note || null }],
    ["Preamble", openhop || !isNum(m.preamble_length) ? undefined : m.preamble_length + " symbols"],
    ["RX boost", openhop || m.rx_boost === null || m.rx_boost === undefined ? undefined : m.rx_boost ? "on" : "off"],
    ["Check before sending (CAD)", m.cad_enabled ? "on" : "off"],
    ["Energy threshold", isNum(m.energy_threshold_dbm) ? fmtNum(m.energy_threshold_dbm, undefined, "dBm") : "off"],
    ["Change from OpenHop pending", openhop ? undefined : m.change_waiting ? "yes" : "no"],
    ["Refused", m.refused && !openhop ? refusedText(m) : undefined, { tone: "bad" }],
  ], openhop ? h("p", "hint", tabLink("settings", "More at the channel, on Settings")) : null);
  return h("div", "channel-details",
    h("div", "detail-top", openhop, own),
    h("div", "detail-grid",
      block("Receive", RX_KEYS.map((k) => [LABELS[k], fmtCounter(k, rx[k])])),
      block("Transmit", TX_KEYS.map((k) => [LABELS[k], fmtCounter(k, tx[k])])),
      block("Check before sending (CAD)", CAD_KEYS.map((k) => [LABELS[k], fmtCounter(k, tx[k])]))));
}

// What OpenHop has set for a channel, next to what the channel can do: one row per field of OpenHop's radio screen.
// OpenHop knows no limits of a radio of oeHoe and takes any value, so this is where a user sees them before a refusal.
// null when oeHoe has not said what the receiver of this channel can do.
function openhopSettings(m, rt) {
  const board = (rt.boards || []).find((b) => b.id === rt.board_id) || null;
  const limits = channelLimits(m.receiver, board, caps(), m.bandwidth_hz);
  if (!limits) return null;
  const boost = m.rx_boost === null || m.rx_boost === undefined ? "–" : m.rx_boost ? "on" : "off";
  const now = {
    frequency: fmtMHz(m.frequency_hz), bandwidth: fmtKHz(m.bandwidth_hz), sf: m.spreading_factor ? "SF" + m.spreading_factor : "–",
    coding_rate: m.coding_rate ? "4/" + m.coding_rate : "–", tx_power: isNum(m.tx_power_dbm) ? m.tx_power_dbm + " dBm" : "–",
    preamble: isNum(m.preamble_length) ? m.preamble_length + " symbols" : "–", sync_word: isNum(m.sync_word) ? hexWord(m.sync_word) : "–",
    rx_boost: boost,
  };
  // What a value that is set means now, where that is not plain: a power that is not used, settings that are not sent.
  const remark = {};
  const steps = board && Array.isArray(board.tx_powers_dbm) ? board.tx_powers_dbm : [];
  if (rt.receive_only && steps.length && isNum(m.tx_power_dbm)) {
    remark.tx_power = ["", "not used: Receive only is on" + (steps.includes(m.tx_power_dbm) ? ""
      : "; set " + powerSteps(steps) + " dBm before you switch it off")];
  }
  if (m.tx_problem && !rt.receive_only) remark.sf = [" t-warn", "receives, does not transmit: " + m.tx_problem];
  const body = h("tbody", null, limits.map((row) => h("tr", null,
    h("td", null, row.label),
    h("td", { class: "mono", dataset: { label: "Now" } }, now[row.key],
      remark[row.key] ? h("span", "small" + remark[row.key][0], remark[row.key][1]) : null),
    h("td", { dataset: { label: "Can be" } }, row.can, row.more ? h("span", "small", row.more) : null))));
  return h("div", null,
    h("h4", null, "Set in OpenHop"),
    m.refused ? h("p", "hint t-bad", upFirst(refusedText(m)) + ". " + afterRefusal(m, "what is under Now")) : null,
    m.change_waiting && !m.refused ? h("p", "hint", "oeHoe is applying new settings from OpenHop: Now still shows the old ones.") : null,
    h("table", "limits", h("thead", null, h("tr", null, ["Field", "Now", "This channel can do"].map((t) => h("th", null, t)))), body),
    h("p", "hint", "Change these in OpenHop: Configuration, Radio Hardware. OpenHop takes any value; oeHoe refuses what the channel "
      + "cannot do. OpenHop does not use a channel that it starts with a refused setting."));
}

// ---------------------------------------------------------------- the radios

// What an SX126x says it does (GetStatus, chip mode) and what went wrong in it (GetDeviceErrors), in words.
const CHIP_MODES = { 2: "standby", 3: "standby, crystal on", 4: "tuning", 6: "transmitting" };
const chipMode = (mode) => (mode === 5 ? "receiving" : "not receiving: " + (CHIP_MODES[mode] || "chip mode " + mode));
const CHIP_FAULTS = [[0x001, "the 64 kHz clock was not calibrated"], [0x002, "the 13 MHz clock was not calibrated"],
  [0x004, "the PLL was not calibrated"], [0x008, "the ADC was not calibrated"], [0x010, "the image was not calibrated"],
  [0x020, "the crystal did not start"], [0x040, "the PLL did not lock"], [0x100, "the transmitter did not ramp up"]];
function chipFaults(code) {
  const n = parseInt(code, 16);
  if (!n) return null; // 0x0000, or not a number
  const words = CHIP_FAULTS.filter(([bit]) => n & bit).map(([, text]) => text);
  return (words.length ? words.join(", ") + " " : "") + "(code " + code + ")";
}
// The RX gain register of an SX126x (0x08AC) as the chip reports it.
const rxGainText = (g) => ({ "0x96": "boosted gain", "0x94": "normal gain" }[g] || (g ? "gain " + g : null));

function radioPanels(rt) {
  if (!reports(rt)) return h("p", "empty-panel", noReport(rt, true));
  const hw = rt.hardware;
  const panels = [];
  if (Array.isArray(hw.radios)) {
    const all = hw.radios.concat(restingRadios(rt)).sort((a, b) => String(a.channel).localeCompare(String(b.channel)));
    for (const r of all) panels.push(r.resting ? restingPanel(r) : ownRadioPanel(r, rt));
  } else {
    panels.push(concentratorPanel(rt));
    const modems = rt.modems || [];
    if (hw.side_radio || hw.sx1261 || modems.some((m) => m.receiver === "sx1261")) panels.push(sideRadioPanel(rt));
    if (modems.some((m) => m.receiver === "radio_b")) panels.push(radioBPanel(rt));
  }
  if (!panels.length) return h("p", "empty-panel", "No hardware data yet.");
  return h("div", "grid cols", columns(panels));
}

function panel(kicker, title, status, rows, extra) {
  const box = h("div", "panel group", h("div", "ph", h("div", null, label(kicker), h("h3", { text: title, style: "margin-top:8px" })), status));
  box.append(values(rows));
  if (extra) box.append(extra);
  return box;
}

// The radios that receive the channel of another one too (a mirror): of a board that reports its radios itself, or the
// side radio of an SX1302 board while channel E is off.
function mirrorsOf(rt) {
  const hw = rt.hardware || {};
  const all = (hw.radios || []).concat(hw.side_radio ? Object.assign({ channel: "E", side: true }, hw.side_radio) : []);
  return all.filter((r) => r.second_receiver_of);
}

// The rows of such a radio: what only it had, and how often it let go of a weaker frame for a stronger one. other: the
// radio whose channel it receives, as the text calls it.
function mirrorRows(r, other, rt) {
  if (!r.second_receiver_of) return [];
  const c = r.copies || {};
  const of = (rt.modems || []).find((m) => m.id === r.second_receiver_of) || {};
  return [
    ["Mirror of", (of.channel ? of.channel + " · " : "") + r.second_receiver_of,
      { note: count(c.only_second || 0, "frame") + " " + other + " missed" +
          (c.while_busy ? ", " + fmtInt(c.while_busy) + " of them while it was busy with another one" : "") +
          " · " + fmtInt(c.both || 0) + " on both · " + fmtInt(c.only_first || 0) + " only on " + other,
        tip: "A radio receives one frame at a time: it holds on to the one it began with, and misses what comes in meanwhile." }],
    r.follow_stronger ? ["Stronger frames", "let go of a weaker one " + count(r.follow_jumps || 0, "time"),
      { note: "the stronger one came in whole " + count(r.follow_frames || 0, "time") +
          (r.follow_held ? " · held on " + count(r.follow_held, "time") + ", as letting go gave nothing for a while" : ""),
        tip: "When a stronger frame comes over the one this radio receives, it lets go of the first and takes the stronger one. " +
          upFirst(other) + " holds on to the first." }] : null,
  ];
}

// The row of a radio that measures the level across a band (core/spectrum.py: brief).
const spectrumRow = (sp) => ["Spectrum", sp.from_hz / 1e6 + "–" + sp.to_hz / 1e6 + " MHz",
  { note: "steps of " + sp.step_hz / 1000 + " kHz, " + fmtInt(sp.sweeps) + " sweeps" +
      (isNum(sp.sweep_s) ? " of " + fmtNum(sp.sweep_s, 1, "s") : "") +
      (sp.stopped_s ? "; none for " + fmtDuration(sp.stopped_s) : ""), tone: sp.stopped_s ? "warn" : null }];

// The states in which such a radio has a channel to receive, and those in which it does what it is set to.
const RECEIVING_STATES = ["receiving", "mirror"];
const READY_STATES = RECEIVING_STATES.concat(["transmit only", "spectrum"]);

// The sign at the top of such a radio: OK only while it does what it is set to. A radio that is still starting, or that
// was stopped, is neither OK nor a fault.
const radioTone = (r) => (r.state === "error" || (r.device_errors || []).length ? "bad" : r.stuck === true || r.state === "no power" ? "warn"
  : READY_STATES.includes(r.state) ? "good" : "muted");
function radioBadge(r) {
  const tone = radioTone(r);
  return st(tone, tone === "good" ? "OK" : tone === "warn" ? "attention" : tone === "bad" ? "fault" : r.state === "starting" ? "not running yet" : "not running");
}

// Whether the receiver of such a radio hangs (stuck): true while it is set up again, false while it receives as it
// should, and nothing while that cannot be known: it does not receive, or its normal noise floor is still being
// learned. Green only for what is known.
function watchRow(r) {
  const known = r.stuck === true || r.stuck === false;
  const receives = RECEIVING_STATES.includes(r.state);
  const value = r.stuck === true ? "stuck, being set up again" : r.stuck === false ? "receiving normally"
    : receives ? "not known yet" : READY_STATES.includes(r.state) ? "not in use" : "not known now";
  const why = known ? null : receives ? "oeHoe is still learning the normal noise floor of this radio" : "this radio does not receive now";
  return ["Watch", value, { tone: r.stuck === true ? "warn" : r.stuck === false ? "good" : null,
    note: [why, r.restarts ? "set up again " + count(r.restarts, "time") : null,
      r.stuck_steps ? count(r.stuck_steps, "step") + " against a hanging receiver" : null,
      isNum(r.preambles_without_frame) ? fmtInt(r.preambles_without_frame) + " preambles without a frame" : null].filter(Boolean).join(" · ") || null,
    tip: "oeHoe compares the noise floor with the normal floor of this radio; a receiver that hangs is set up again, step by step." }];
}

// One radio of a board that reports its radios itself (hardware.radios). The levels come first at the antenna
// connector, as OpenHop gets them (with the gain of the board taken off), and at the radio after it.
function ownRadioPanel(r, rt) {
  const floorConn = r.noise_floor_connector_dbm;
  const lastConn = r.last_rssi_connector_dbm;
  const last = r.last_tx || null;
  const hang = r.last_stuck || null;
  const antenna = (rt.board_page || {}).antenna || null; // only a board that measures its antenna gives it
  const power = (rt.board_page || {}).power || null; // and what its last packet had, at the antenna and out of its amplifier
  const modem = (rt.modems || []).find((m) => m.receiver === r.receiver);
  const median = isNum(r.noise_median_dbm) ? ", median " + fmtNum(r.noise_median_dbm, 1, "dBm") : "";
  const snr = isNum(r.last_snr_db) ? " · SNR " + fmtNum(r.last_snr_db, 2, "dB") : "";
  const rows = [
    ["Channel", r.modem ? r.modem + (modem ? " · " + fmtMHz(modem.frequency_hz) : "") : r.second_receiver_of ? "none of its own" : "none"],
    ["Noise floor", isNum(floorConn) ? fmtNum(floorConn, 1, "dBm") : isNum(r.noise_floor_dbm) ? fmtNum(r.noise_floor_dbm, 1, "dBm") : null,
      { note: isNum(floorConn) ? "at the antenna connector; at the radio " + fmtNum(r.noise_floor_dbm, 1, "dBm") + median : isNum(r.noise_floor_dbm) ? "at the radio" + median : null,
        tip: "The noise floor is the quiet floor (20th percentile) of the level between frames; a median above it means interference." }],
    ["Last frame", isNum(lastConn) ? fmtNum(lastConn, 1, "dBm") + snr : isNum(r.last_rssi_dbm) ? fmtNum(r.last_rssi_dbm, 1, "dBm") + snr : null,
      { note: [isNum(lastConn) ? "at the antenna connector; at the radio " + fmtNum(r.last_rssi_dbm, 1, "dBm") : isNum(r.last_rssi_dbm) ? "at the radio" : null,
        fmtAgo(r.last_frame_utc)].filter(Boolean).join(", ") || null,
        tip: "The last frame this radio received, also one with a CRC error. The SNR is a ratio of signal and noise, which the board raises alike: the same at the radio and at the connector." }],
    ...headerRows(rt, r.receiver, modem),
    ["Frames", fmtInt(r.frames) + " · " + fmtInt(r.crc_errors) + " CRC · " + fmtInt(r.header_errors) + " header",
      { note: isNum(r.chip_frames) ? "the chip itself: " + fmtInt(r.chip_frames) + " · " + fmtInt(r.chip_crc_errors) + " · " + fmtInt(r.chip_header_errors) : null }],
    ["Chip", [r.chip_mode === "RX" ? "RX" : r.chip_mode ? "mode " + r.chip_mode : null, rxGainText(r.rx_gain)].filter(Boolean).join(" · ") || undefined],
    ["Regulator", r.regulator || undefined, { tip: "What the radio runs on: its LDO, or its DC-DC converter with the coil on the board." }],
    watchRow(r),
    hang ? ["Last hang", "step " + hang.step_number + ": " + hang.step, { tone: hang.outcome ? null : "warn",
      note: [fmtAgo(hang.utc), isNum(hang.noise_dbm) ? "noise " + fmtNum(hang.noise_dbm, 1, "dBm") + " at the radio" + (isNum(hang.normal_dbm) ? ", normal " + fmtNum(hang.normal_dbm, 1, "dBm") : "") : null,
        hang.outcome ? "outcome: " + hang.outcome : "no outcome yet", (hang.errors || []).length ? "device errors: " + hang.errors.join(", ") : null].filter(Boolean).join(" · ") }] : null,
    r.transmitter ? ["Transmitter", fmtInt(r.tx_sent) + " sent · " + fmtInt(r.tx_blocked) + " waited · " + fmtInt(r.tx_errors) + " errors",
      { note: last ? "last: " + last.tx_power_dbm + " dBm asked at the antenna (chip " + last.level_dbm + " dBm), " + last.bytes + " bytes, " +
          Math.round(last.airtime_ms) + " ms, " + fmtAgo(last.utc) : null }] : null,
    r.transmitter && power ? ["Power", powerText(power), { note: powerNote(power),
      tip: "What the last packet really had. The board measures the power at the antenna; what the amplifier gave is calculated " +
        "from that. The ± is how far these numbers can be off. The reading in mV is that of a second meter." }] : null,
    r.transmitter ? ["Checks (CAD)", cadText(r.last_cad), { note: cadNote(r) || null,
      tip: "Before a packet the transmitter checks whether the channel is free (channel activity detection): it listens " +
        "for a number of symbols of a preamble, with the thresholds detPeak and detMin, from OpenHop or else the " +
        "default of oeHoe. The duration runs from the command to the end of the check, as oeHoe saw it." }] : null,
    r.transmitter && antenna ? ["Antenna", "VSWR " + antenna.shown + ", " + antenna.word, { tone: antenna.tone || null,
      note: antennaNote(antenna) || null,
      tip: "What the RF board measures at every packet from +10 dBm: how much of the power comes back from the antenna, the " +
        "cable and the connectors together. oeHoe learns by itself what is normal, and warns when that changes. The meter " +
        "has an error of its own: the real VSWR is " + antennaBand(antenna) + "." }] : null,
    ...mirrorRows(r, "the other radio", rt),
    r.spectrum && r.state === "spectrum" ? spectrumRow(r.spectrum) : null,
    r.error ? ["Error", r.error, { tone: "bad" }] : null,
    (r.device_errors || []).length ? ["Device errors", r.device_errors.join(", "), { tone: "bad" }] : null,
  ];
  return panel(radioKicker(r), r.state.charAt(0).toUpperCase() + r.state.slice(1), radioBadge(r), rows,
    directLinks(rt, [[CORRECTION_GROUP, "Frequency correction", r.receiver], r.transmitter ? [ANTENNA_GROUP, "Antenna"] : null]));
}

const radioKicker = (r) => "Radio " + r.channel;

// A radio of the board that does not run now (restingRadios): it reports nothing, so only what it does and why.
function restingPanel(r) {
  return panel(radioKicker(r), r.standby ? "Standby" : "Not running", st(r.modem ? "bad" : "muted", "not running"), [
    ["Channel", r.modem || (r.standby ? "none of its own" : "none")],
    ["Why", r.why || undefined],
  ]);
}

// The last check of the channel (CAD) of a transmitter: its outcome and how many symbols it listened for.
function cadText(c) {
  if (!c) return "none yet";
  return c.outcome + (isNum(c.symbols) ? " · " + c.symbols + " symbols" : "");
}

// Its thresholds and where they come from, when it ran and how long it took, the durations of the last checks, and
// the checks that needed no CAD because a frame came in.
function cadNote(r) {
  const c = r.last_cad || null;
  const d = r.cad_duration_ms || null;
  return [
    c && isNum(c.det_peak) ? ({ OpenHop: "settings from OpenHop: ", oeHoe: "default settings of oeHoe: " }[c.settings_from] || "") +
      "detPeak " + c.det_peak + ", detMin " + c.det_min : null,
    c ? "last " + fmtNum(c.duration_ms, 1, "ms") + ", " + fmtAgo(c.utc) : null,
    d && d.count > 1 ? "mean " + fmtNum(d.mean, 1, "ms") + ", longest " + fmtNum(d.max, 1, "ms") + " of the last " + fmtInt(d.count) : null,
    isNum(r.cads) && r.cads ? fmtInt(r.cads) + " checks, " + fmtInt(r.cad_busy) + " busy" : null,
    r.busy_by_frame ? fmtInt(r.busy_by_frame) + " busy without a check: a frame came in" : null,
  ].filter(Boolean).join(" · ");
}

// The power of the last packet of the transmitter (board_page.power): measured at the antenna, and out of the amplifier.
const powerText = (p) => fmtNum(p.sma_dbm, 1, "dBm") + " at the antenna · " + fmtNum(p.tx_amplifier_dbm, 1, "dBm") + " out of the amplifier";
function powerNote(p) {
  const at = typeof p.measured_utc === "number" ? p.measured_utc : Date.parse(p.measured_utc) / 1000;
  return [
    isNum(p.margin_db) ? "both ±" + p.margin_db + " dB" : null,
    isNum(p.tx_amplifier_level_mv) ? "second meter " + fmtInt(p.tx_amplifier_level_mv) + " mV" : null,
    p.measured_utc ? "last packet, " + fmtAgo(at) : "last packet, before oeHoe started",
  ].filter(Boolean).join(" · ");
}

// The antenna of a board that measures it (board_page.antenna): what the board says of it, what to do about it, and when
// that was measured.
function antennaNote(a) {
  const at = typeof a.measured_utc === "number" ? a.measured_utc : Date.parse(a.measured_utc) / 1000;
  return [a.text, a.todo, a.measured_utc ? "last packet, " + fmtAgo(at) : "last packet, before oeHoe started"].filter(Boolean).join(" · ");
}

// The band in which the real VSWR lies: "between 1.0 and 2.3", or "1.9 or more".
const antennaBand = (a) => (!isNum(a.vswr_low) ? "not known" : a.vswr_high_open || !isNum(a.vswr_high) ? a.vswr_low.toFixed(1) + " or more"
  : "between " + a.vswr_low.toFixed(1) + " and " + a.vswr_high.toFixed(1));

// ---------------------------------------------------------------- what the frames say of the nodes that sent them

// A difference in Hz: +1,240, −310, 0 (|| 0: no −0).
const signed = (hz) => (hz > 0 ? "+" : "") + minus(fmtInt(Math.round(hz) || 0));

// Whether the frequency of a receiver can be corrected: its extension offers a field for it (board_page.settings).
const CORRECTION_GROUP = "frequency"; // FREQUENCY_GROUP of the extension
const correctable = (rt, receiver) => (((rt.board_page || {}).settings || {}).groups || [])
  .some((g) => g.id === CORRECTION_GROUP && (g.fields || []).some((f) => f.key === receiver));

// The links under the panel of a radio to the groups of settings that belong to it: [group, name, the field it needs],
// those that the board has.
const ANTENNA_GROUP = "antenna"; // ANTENNA_GROUP of the extension
function directLinks(rt, links) {
  const groups = ((rt.board_page || {}).settings || {}).groups || [];
  const mine = links.filter((l) => l && groups.some((g) => g.id === l[0] && (!l[2] || (g.fields || []).some((f) => f.key === l[2]))));
  if (!mine.length) return null;
  const go = (group) => (ev) => { ev.preventDefault(); goTo("settings", "direct-" + group); };
  return h("p", "to-settings", "Change: ", ...mine.flatMap(([group, name], i) => [i ? " · " : "",
    h("a", { class: "link", href: "#settings", onclick: go(group) }, name)]), " ", h("span", "kind direct", "applies at once"));
}

// The two rows of a receiver: how far its frequency is from the middle of the nodes it hears directly, and the coding
// rates they use. Nothing for a receiver that does not measure them; channel E and G only tell the coding rate.
function headerRows(rt, receiver, modem) {
  const seen = ((rt.nodes || {}).receivers || {})[receiver];
  if (!seen) return [];
  const m = seen.middle || null;
  const settable = correctable(rt, receiver);
  const room = seen.tolerance_hz ? "no loss up to " + fmtNum(seen.tolerance_hz / 1000, 1, "kHz") : null;
  const correction = settable ? (seen.correction_hz ? "with a correction of " + signed(seen.correction_hz) + " Hz" : "without a correction") : null;
  const rates = Object.entries(seen.coding_rates || {});
  const total = rates.reduce((sum, [, n]) => sum + n, 0);
  return [
    // offset_hz is the nodes minus this radio, so the radio itself is as far to the other side
    seen.offsets === 0 ? null : ["Frequency", m ? signed(-m.offset_hz) + " Hz from the middle of " + count(m.nodes, "node") : null,
      { note: [m ? "most likely " + signed(-m.high_hz) + " to " + signed(-m.low_hz) + " Hz" : "not known yet: it takes five frames each of five nodes heard directly",
        correction, room].filter(Boolean).join(" · "), tone: m && seen.tolerance_hz && Math.abs(m.offset_hz) > seen.tolerance_hz / 2 ? "warn" : null,
        tip: "Every frame tells how far its sender is from the frequency of this radio. One sender does not tell which of the two is off, " +
          "as each node has a crystal of its own; the middle of all nodes heard directly does." +
          (settable ? " The correction is on the tab Settings, and applies at once." : "") }],
    ["Coding rate", total ? rates.map(([rate, n]) => "4/" + rate + " " + share(n, total)).join(" · ") : undefined,
      { note: "of " + count(total, "frame") + (modem && modem.coding_rate ? " received; this channel transmits with 4/" + modem.coding_rate : " received"),
        tip: "Each node chooses the coding rate of its own frames, and this radio receives them all. A higher one repairs more errors and " +
          "takes more airtime: 4/8 up to 60 % more than 4/5." }],
  ];
}

// A share that never rounds to all or nothing while it is not: 99.7 % stays above 99, 0.2 % is "<1 %".
function share(n, total) {
  const p = (100 * n) / total;
  return n === total ? "100 %" : p < 1 ? "<1 %" : p > 99 ? ">99 %" : Math.round(p) + " %";
}

// The names of the nodes, from the adverts OpenHop keeps: only in the browser, never in what oeHoe reports. Asked when
// the table is drawn, and again after ten minutes.
const nodeNames = { at: 0, list: [] };
function loadNodeNames() {
  if (Date.now() - nodeNames.at < 600000) return;
  nodeNames.at = Date.now();
  Promise.all(["Repeater", "Room Server"].map((type) =>
    api("/api/adverts_by_contact_type?limit=2000&contact_type=" + encodeURIComponent(type)).then((a) => a.data || []).catch(() => [])))
    .then((lists) => {
      nodeNames.list = lists.flat().filter((a) => a && a.pubkey && a.node_name);
      if (nodeNames.list.length && (page.tab === "radios" || (page.tab === "charts" && view.part === "reception"))) renderTab();
    });
}

// The name of a node by the first bytes of its public key: when one known node begins with them, or one of those that
// OpenHop heard without a hop in between.
function nodeName(key) {
  const same = nodeNames.list.filter((a) => String(a.pubkey).toLowerCase().startsWith(key));
  const near = same.filter((a) => a.zero_hop);
  const one = same.length === 1 ? same[0] : near.length === 1 ? near[0] : null;
  return one ? one.node_name : null;
}

const NODES_SHOWN = 12;
function nodesSection(rt) {
  const doc = rt.nodes || {};
  const nodes = doc.nodes || [];
  if (!nodes.length) return null;
  loadNodeNames();
  const letters = new Map(((rt.hardware || {}).radios || []).map((r) => [r.receiver, r.channel]));
  const receivers = Object.keys(doc.receivers || {}).filter((r) => nodes.some((n) => isNum(((n.heard || {})[r] || {}).offset_hz)))
    .sort((a, b) => String(letters.get(a) || a).localeCompare(String(letters.get(b) || b)));
  const live = !!(rt.recent && Array.isArray(rt.recent.entries)); // an oeHoe that gives the moments of its frames (motion.js)
  const sec = section("Nodes", "Heard directly", "Since oeHoe started (24 hours at most), the most heard first" +
    (receivers.length ? ": the frequency of each node beside that of the radio, and its coding rate." : ", with the coding rate of each node.") +
    (live && motion.can && motion.wanted() ? " The mark before a node shows while a frame of it comes in." : ""));
  const table = h("table", "table node-table" + (live ? " heard" : ""));
  const head = [["Node"], ["Frames", "number"], ["Coding rate", "number"],
    ...receivers.map((r) => [letters.has(r) ? "At radio " + letters.get(r) : "Frequency", "number"]), ["Last heard", "number"]];
  table.append(h("thead", null, h("tr", null, head.map(([t, cls]) => h("th", cls || null, t)))));
  const body = h("tbody");
  for (const n of allNodes ? nodes : nodes.slice(0, NODES_SHOWN)) {
    const name = nodeName(n.node);
    body.append(h("tr", { dataset: { node: n.node } },
      h("td", null, h("b", { style: "font-weight:500", text: name || n.node }), name ? h("span", "small mono", n.node) : null),
      h("td", { class: "number", dataset: { label: "Frames" } }, fmtInt(n.frames)),
      h("td", { class: "number", dataset: { label: "Coding rate" } }, n.coding_rate ? "4/" + n.coding_rate : "–"),
      receivers.map((r) => {
        const at = (n.heard || {})[r] || {};
        const far = isNum(at.offset_hz) && Math.abs(at.offset_hz) > 0.8 * (doc.receivers[r].tolerance_hz || Infinity);
        return h("td", { class: "number" + (far ? " t-warn" : ""), dataset: { label: letters.has(r) ? "At radio " + letters.get(r) : "Frequency" } },
          isNum(at.offset_hz) ? signed(at.offset_hz) + " Hz" : "–");
      }),
      h("td", { class: "number", dataset: { label: "Last heard" } }, fmtAgo(n.last_utc) || "–")));
  }
  table.append(body);
  const tableBox = h("div", "table-box" + (live ? " spots-box" : ""), table);
  if (live) {
    // In front of each node a spot that shows while that node is on the air (motion.js). A path holds short hashes:
    // oeHoe tells for each one which node of this list it belongs to (node_keys), and none when two nodes begin with it.
    const keys = rt.recent.node_keys || {};
    const layer = motion.live("nodes", "radios", spotsPiece);
    tableBox.append(layer.node);
    layer.set({ place: () => {
      const top = layer.canvas.getBoundingClientRect().top;
      const at = new Map();
      for (const tr of $$("tbody tr", table)) {
        const name = $("b", tr);
        if (!name) continue;
        const r = name.getBoundingClientRect();
        if (r.height) at.set(tr.dataset.node, [[9, r.top - top + r.height / 2]]);
      }
      return at.size ? (e) => (e.kind === "frame" && e.node ? at.get(keys[e.node]) : null) : null;
    } });
  }
  sec.append(tableBox);
  if (nodes.length > NODES_SHOWN) {
    sec.append(h("button", { class: "link", type: "button", style: "margin-top:12px",
      onclick: () => { allNodes = !allNodes; renderTab(); } }, allNodes ? "Show fewer nodes" : "Show all " + nodes.length + " nodes"));
  }
  if (isNum(doc.count) && doc.count > nodes.length) sec.append(h("p", "hint", "And " + count(doc.count - nodes.length, "node") + " heard less often."));
  return sec;
}

function concentratorPanel(rt) {
  const hw = rt.hardware || {};
  const bi = rt.board_info || {};
  const ok = hw.pktfwd_running !== false && hw.link_up !== false;
  return panel("Channels A–D, F · " + (bi.concentrator || "SX1302"), "Concentrator", st(ok ? "good" : "bad", ok ? "receiving" : "driver stopped"), [
    ["Chips", bi.concentrator ? bi.concentrator + (bi.side_radio ? " + " + bi.side_radio : "") : undefined],
    ["RF centre", hw.rf_center_hz ? fmtMHz(hw.rf_center_hz) : undefined, { note: centreDistances(rt) || null,
      tip: "The channels A to D and F share one radio and must fit around its RF centre. oeHoe picks the centre." }],
    ...headerRows(rt, "sx1302", null),
    ["Late TX acks", isNum(hw.late_tx_acks) ? fmtInt(hw.late_tx_acks) : undefined],
    ["Packets on no channel", isNum(hw.rx_unmatched) ? fmtInt(hw.rx_unmatched) : undefined],
    ["Packets with another SF", isNum(hw.rx_sf_mismatch) ? fmtInt(hw.rx_sf_mismatch) : undefined],
  ]);
}

// What the side radio of an SX1302 board does (hardware.side_radio): it receives channel E. While that is off it receives
// channel G too (a mirror), measures the level across the band, or waits; it always does the check before a packet (CAD).
function sideRadioPanel(rt) {
  const hw = rt.hardware || {};
  const side = hw.side_radio || { mode: "channel" };
  const kicker = "Channel E · " + ((rt.board_info || {}).side_radio || "SX1261");
  const change = side.mode === "channel" ? null : h("p", "to-settings", "Change: ",
    h("a", { class: "link", href: "#settings", onclick: (ev) => { ev.preventDefault(); goTo("settings", "set-channel-e"); } }, "Channel E when it is off"),
    " ", h("span", "kind restart", "with a restart"));
  if (side.mode === "spectrum") {
    const sp = side.spectrum || {};
    return panel(kicker, "Side radio", sp.stopped_s ? st("warn", "spectrum: stopped") : st(sp.sweeps ? "good" : "muted", sp.sweeps ? "spectrum" : "spectrum: no sweep yet"),
      [["Channel", "off"], sp.from_hz ? spectrumRow(sp) : null], change);
  }
  if (side.mode === "standby") {
    return panel(kicker, "Side radio", st("muted", "standby"), [["Channel", "off"],
      ["Does", "only the check before a packet (CAD)"],
      side.why ? ["Why", "set to " + side.wanted + ", but " + side.why] : null], change);
  }
  const mirror = side.mode === "mirror";
  const modem = (rt.modems || []).find((m) => (mirror ? m.id === side.second_receiver_of : m.receiver === "sx1261"));
  const d = hw.sx1261 || null; // what the chip said last, about every 10 s
  const faults = d ? chipFaults(d.errors) : null;
  return panel(kicker, "Side radio", !d ? st("muted", "no status yet") : st(d.mode === 5 ? "good" : "warn", d.mode === 5 ? (mirror ? "mirror" : "receiving") : "check"), [
    ...mirrorRows(side, "channel G", rt),
    mirror ? ["Last frame", isNum(side.last_rssi_dbm) ? fmtNum(side.last_rssi_dbm, 1, "dBm") + (isNum(side.last_snr_db) ? " · SNR " + fmtNum(side.last_snr_db, 2, "dB") : "") : null,
      { note: ["at the antenna connector", fmtAgo(side.last_frame_utc)].filter(Boolean).join(", ") }] : null,
    mirror ? ["Frames", fmtInt(side.frames) + " · " + fmtInt(side.crc_errors) + " CRC",
      { note: side.rearms ? "set up again " + count(side.rearms, "time") + ", as it missed what channel G had" : null }] : null,
    ...headerRows(rt, "sx1261", modem),
    ["State", d && isNum(d.mode) ? chipMode(d.mode) : null],
    ["Level now", d && isNum(d.rssi_inst) ? fmtNum(d.rssi_inst, undefined, "dBm") : null, { note: "at the chip" }],
    ["Gain", d ? rxGainText(d.rx_gain) : undefined],
    ["Faults", d ? faults || "none" : undefined, { tone: faults ? "bad" : "good" }],
  ], change);
}

function radioBPanel(rt) {
  const hw = rt.hardware || {};
  const d = hw.radio_b;
  const silent = hw.radio_b_silent_s;
  return panel("Channel G · SX1250", "Radio B", st(silent ? "bad" : d ? "good" : "muted", silent ? "silent" : d ? "receiving" : "no status yet"), [
    ["State", silent ? "no status for " + silent + " s: receives nothing" : d ? chipMode(d.mode) : null, { tone: silent ? "bad" : null }],
    ["Gain", d ? (d.gain === "0x0A" ? "own gain" : d.gain ? "gain " + d.gain : null) : undefined],
    ["Level now", d && isNum(d.rssi_inst) ? fmtNum(d.rssi_inst, undefined, "dBm") : undefined],
    ["Frames", d ? fmtInt(d.packets) + " · " + fmtInt(d.crc_errors) + " CRC · " + fmtInt(d.header_errors) + " header" : undefined],
    ...headerRows(rt, "radio_b", (rt.modems || []).find((m) => m.receiver === "radio_b")),
    ["Restarts", d ? ([d.stalls ? "restarted " + count(d.stalls, "time") : "",
      d.resets ? "reset itself " + count(d.resets, "time") + ", and was set up again" : ""].filter(Boolean).join(" · ") || "none") : undefined],
  ], h("p", "hint", "While G is on, the other channels use a fixed gain: a very strong signal close by can overload them."));
}

// How far the RF centre is from channel E and G (it must stay at least min_distance_hz away).
function centreDistances(rt) {
  const c = (rt.hardware || {}).rf_center_hz;
  const rc = caps().rf_center;
  if (!c || !rc) return "";
  const parts = (rt.modems || []).filter((m) => rc.keep_away_from.includes(m.receiver) && m.frequency_hz)
    .map((m) => Math.round(Math.abs(m.frequency_hz - c) / 1000) + " kHz from " + m.channel);
  return parts.length ? parts.join(", ") + " (at least " + rc.min_distance_hz / 1000 + " kHz)" : "";
}

// The rules of the plan: for a board with a radio per channel, or for one whose channels share one radio.
function planRules(rt) {
  const shared = caps().shared_radio;
  const bi = rt.board_info || {};
  if (ownRadios(rt).length) return laneRules(rt);
  if (!shared || (bi.backend && bi.backend !== "sx1302")) return [];
  const slots = (bi.slots || []).filter((s) => shared.receivers.includes(s.receiver)).map((s) => s.channel);
  if (slots.length < 2) return [];
  const off = shared.max_offset_hz;
  const list = slots.slice(0, -1).join(", ") + " and " + slots[slots.length - 1];
  const rc = caps().rf_center;
  const out = [
    list + " share one radio and must fit around its RF centre: 125 kHz up to " + off["125000"] / 1000 + " kHz away, 250 kHz " +
      off["250000"] / 1000 + " kHz, 500 kHz " + off["500000"] / 1000 + " kHz. The multi-SF channels are 125 kHz only.",
    "E and G can use any frequency.",
  ];
  if (mirrorsOf(rt).length) out.push("Channel E mirrors channel G: a frame goes to OpenHop once, the copy of E only when G missed it.");
  if (rc) {
    out.push("oeHoe picks the RF centre, at least " + rc.min_distance_hz / 1000 + " kHz from E and G, or they go deaf. A plan " +
      "that leaves no room for it is refused; set the centre by hand under Settings, Advanced.");
  }
  if ((bi.slots || []).some((s) => s.receiver === "radio_b")) {
    out.push("While G is on, the other channels use a fixed gain: a very strong signal close by can overload them.");
  }
  return out;
}

// ---------------------------------------------------------------- frequency bar
// The channels that are on (frequencies from OpenHop), the RF centre, the range around it in which the 125 kHz
// channels of the SX1302 fit, and the ranges where the centre may not be: within min_distance_hz of E and G.

function renderFreqBar(box, rt) {
  const modems = (rt.modems || []).filter((m) => m.frequency_hz && m.bandwidth_hz);
  box.replaceChildren();
  if (!modems.length) return;
  if (ownRadios(rt).length && renderRadioLanes(box, rt)) return;
  const c = caps();
  const rc = c.rf_center;
  const centre = (rt.hardware || {}).rf_center_hz;
  const backend = (rt.board_info || {}).backend || "sx1302";
  const isSide = (m) => backend === "sx1302" && (rc ? rc.keep_away_from : ["sx1261", "radio_b"]).includes(m.receiver);
  const zones = [];
  for (const [a, b] of (rc && backend === "sx1302" ? modems.filter(isSide).map((m) => [m.frequency_hz - rc.min_distance_hz, m.frequency_hz + rc.min_distance_hz]) : [])
    .sort((p, q) => p[0] - q[0])) {
    const last = zones[zones.length - 1];
    if (last && a <= last[1]) last[1] = Math.max(last[1], b); else zones.push([a, b]);
  }
  const ifHalf = centre && c.shared_radio ? c.shared_radio.max_offset_hz["125000"] : 0;
  const edges = modems.flatMap((m) => [m.frequency_hz - m.bandwidth_hz / 2, m.frequency_hz + m.bandwidth_hz / 2])
    .concat(zones.flat(), centre ? [centre - ifHalf, centre + ifHalf] : []);
  let lo = Math.min(...edges), hi = Math.max(...edges);
  const margin = Math.max(40e3, (hi - lo) * 0.05);
  lo -= margin; hi += margin;
  const W = planWidth(box), H = 92, AXIS = 72, PR = W - UNIT_ROOM;
  const x = (f) => ((f - lo) / (hi - lo)) * PR;
  const s = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": "Channels, RF centre and the ranges where the RF centre may not be" });
  if (centre && ifHalf) s.append(svg("rect", { class: "if-range", x: x(centre - ifHalf), y: 18, width: x(centre + ifHalf) - x(centre - ifHalf), height: 34, rx: 3 }));
  for (const [a, b] of zones) {
    s.append(svg("rect", { class: "zone", x: x(a), y: 56, width: x(b) - x(a), height: 11, rx: 2 }));
    if (x(b) - x(a) > 80) s.append(svg("text", { class: "note", x: (x(a) + x(b)) / 2, y: 64.5, "text-anchor": "middle" }, "no RF centre"));
  }
  // Radios on the same channel (a board with two receivers on one frequency) share one bar and one label.
  const bars = [];
  for (const m of modems) {
    const same = bars.find((b) => b.frequency_hz === m.frequency_hz && b.bandwidth_hz === m.bandwidth_hz);
    if (same) same.channels.push(m.channel || "?");
    else bars.push({ frequency_hz: m.frequency_hz, bandwidth_hz: m.bandwidth_hz, side: isSide(m), channels: [m.channel || "?"] });
  }
  // A radio of the board that receives the channel of another radio along (a mirror) is named on its bar.
  for (const r of mirrorsOf(rt)) {
    const m = modems.find((x) => x.id === r.second_receiver_of);
    const b = m && bars.find((x) => x.frequency_hz === m.frequency_hz);
    if (b && !b.channels.includes(r.channel)) b.channels.push(r.channel);
  }
  // With an oeHoe that gives the moments of its frames, a spot shows in the bar while its channel is on the air
  // (planSpots). It stands before the name when the name is in the bar, as before the name of a node in the list;
  // with the name above the bar it has the bar to itself. Never on the line of the RF centre.
  const live = !!(rt.recent && Array.isArray(rt.recent.entries));
  const LAMP = live ? 14 : 0; // the room the spot takes before the name: its own width and a gap
  for (const b of bars) {
    const a = x(b.frequency_hz - b.bandwidth_hz / 2), w = Math.max(3, x(b.frequency_hz + b.bandwidth_hz / 2) - a);
    const text = b.channels.join(", ");
    const tw = 8 * text.length + LAMP; // about the width of the letters, with the spot before them
    s.append(svg("rect", { class: "chan" + (b.side ? " side" : ""), x: a, y: 24, width: w, height: 22, rx: 3 }));
    // The name inside the bar when it fits, else above it; never under the line of the RF centre.
    let lx = a + w / 2, ly = w >= Math.max(16, tw + 8) ? 39.5 : 19, style = null;
    const xc = centre ? x(centre) : null;
    const left = xc === null ? 0 : xc - a, right = xc === null ? 0 : a + w - xc; // the room in the bar on each side of the line
    const widest = left >= right ? a + left / 2 : xc + right / 2; // the middle of the wider side
    if (xc !== null && Math.abs(xc - lx) < tw / 2 + 3) {
      if (ly > 30 && Math.max(left, right) >= tw + 6) lx = widest;
      else { ly = 19; lx = xc - 5; style = "text-anchor:end"; }
    }
    const inside = ly > 30;
    s.append(svg("text", Object.assign({ class: "chan-label", x: inside ? lx + LAMP / 2 : lx, y: ly }, style ? { style } : {}), text));
    const mid = a + w / 2;
    // before the name: at the left end of the name and its spot together (the spot is 8.4 wide); else the middle of
    // the bar, or of its wider side when the line of the RF centre runs through that middle
    b.spot = inside ? lx - tw / 2 + 4.2 : xc !== null && Math.abs(xc - mid) < 7 && Math.max(left, right) >= 14 ? widest : mid;
  }
  const spots = [];
  modems.forEach((m) => {
    const b = bars.find((bar) => bar.frequency_hz === m.frequency_hz && bar.bandwidth_hz === m.bandwidth_hz);
    for (const kind of ["first", "second", "sent"]) spots.push({ modem: (rt.modems || []).indexOf(m), kind, x: b.spot, y: 35 });
  });
  if (centre) {
    s.append(svg("line", { class: "centre", x1: x(centre), y1: 12, x2: x(centre), y2: AXIS }));
    s.append(svg("text", { class: "centre-label", x: Math.min(PR - 70, Math.max(70, x(centre))), y: 8 }, "RF centre " + (centre / 1e6).toFixed(3)));
  }
  freqAxis(s, x, lo, hi, 0, PR, AXIS);
  box.append(planSpots(s, W, spots, rt));
  const legend = h("div", "legend");
  const key = (cls, text, style) => h("span", null, h("i", { style }), text);
  if (backend === "sx1302") {
    legend.append(key("", "SX1302 channel (A–D, F)", "background:color-mix(in srgb,var(--s1) 26%,var(--surface));border-color:var(--s1)"),
      key("", "channel on a radio of its own (E, G)", "background:color-mix(in srgb,var(--s2) 26%,var(--surface));border-color:var(--s2)"));
  } else {
    const chans = [...new Set(bars.flatMap((b) => b.channels))];
    legend.append(key("", (chans.length === 1 ? "channel of radio " : "channel of radios ") + chans.join(", "),
      "background:color-mix(in srgb,var(--s1) 26%,var(--surface));border-color:var(--s1)"));
  }
  if (centre && ifHalf) legend.append(key("", "room for 125 kHz channels", "background:var(--accent-soft);border:1px dashed var(--accent)"));
  if (zones.length) legend.append(key("", "no RF centre (within " + rc.min_distance_hz / 1000 + " kHz of E or G)", "background:var(--bad-soft);border-color:var(--bad-line)"));
  if (centre) legend.append(key("", "RF centre", "width:2px;border:0;background:var(--fg);border-radius:0"));
  legend.append(...spotKeys(rt, spots, modems.some((m) => !noTx(m, rt))));
  box.append(legend);
}

// The plan with a layer over it that shows where a frame is heard and where a packet goes out, at their moment
// (motion.js); the plan alone with an oeHoe that does not give those moments. spots: [{modem, kind, x, y}] in the units
// of the drawing, which is W wide; kind: "first" or "second" (the receiver of the channel that heard it), or "sent".
function planSpots(s, W, spots, rt) {
  if (!(rt.recent && Array.isArray(rt.recent.entries)) || !spots.length) return s;
  const layer = motion.live("plan", "radios", spotsPiece);
  layer.set({ place: () => {
    const r = s.getBoundingClientRect(), c = layer.canvas.getBoundingClientRect();
    if (!r.width) return null;
    const k = r.width / W;
    const at = spots.map((sp) => ({ modem: sp.modem, kind: sp.kind, px: [r.left - c.left + sp.x * k, r.top - c.top + sp.y * k] }));
    const kindOf = (e) => (e.kind === "sent" ? "sent" : e.kind === "header" ? null : e.second ? "second" : "first");
    return (e) => at.filter((sp) => sp.modem === e.modem && sp.kind === kindOf(e)).map((sp) => sp.px);
  } });
  return h("div", "spots-box", s, layer.node);
}

// What the spots over the plan say, for its legend: each shape with its words (the shapes: motion.js). Only where the
// spots show: a plan with a place for them (planSpots), on a page that may move.
function spotKeys(rt, spots, sends) {
  if (!(rt.recent && Array.isArray(rt.recent.entries)) || !spots.length || !motion.can || !motion.wanted()) return [];
  const key = (kind, text) => h("span", null, spotSign(kind), text);
  return [key("frame", "a frame comes in"), key("crc", "a frame with a CRC error"), sends ? key("sent", "a packet goes out") : null,
    h("span", "how", "shown while it is on the air")].filter(Boolean);
}

// The width of a drawing of the channels, in its own units. As wide as the page allows, down to the width of a phone,
// so that the letters keep their size on a narrow screen: the drawing is scaled to its box, and one made for 520 px
// had letters of 6 px on a phone. It is never wider than the place it is drawn in: on a screen of 320 px a drawing of
// 280 wide was still scaled down, and its letters came out just under 10 px, the smallest letter a drawing may have.
// Notes and the labels of the axis leave themselves out where there is no room.
const PLAN_MIN = 200; // narrower than this nothing can be read anyway: the drawing keeps its own width
function planWidth(box) {
  const wide = Math.round(Math.max(280, Math.min(1000, (document.documentElement.clientWidth || 1000) - 110)));
  let room = box && box.clientWidth ? box.clientWidth : 0;
  if (room && typeof getComputedStyle === "function") {
    const style = getComputedStyle(box);
    room -= (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
  }
  room = Math.floor(room);
  return room >= PLAN_MIN && room < wide ? room : wide;
}
const UNIT_ROOM = 34; // to the right of the axis: the unit

// The frequency axis under a plan, from x0 to x1: a tick every fifth of a step, a label at each step, the unit after it.
function freqAxis(s, x, lo, hi, x0, x1, y) {
  s.append(svg("line", { class: "axis", x1: x0, y1: y, x2: x1, y2: y }));
  const most = Math.min(9, Math.max(2, Math.floor((x1 - x0) / 48))); // a label needs about 48 px
  const step = [25e3, 50e3, 100e3, 200e3, 250e3, 500e3, 1e6].find((st2) => (hi - lo) / st2 <= most) || 2e6;
  const decimals = step % 1e6 === 0 ? 0 : step % 100e3 === 0 ? 1 : step % 10e3 === 0 ? 2 : 3;
  for (let f = Math.ceil(lo / (step / 5)) * (step / 5); f <= hi; f += step / 5) {
    const major = Math.abs(f / step - Math.round(f / step)) < 1e-6;
    s.append(svg("line", { class: "tick" + (major ? " large" : ""), x1: x(f), y1: y, x2: x(f), y2: y + (major ? 7 : 4) }));
    const text = (f / 1e6).toFixed(decimals);
    // a label that would run into the unit is left out (its tick stays)
    if (major && x(f) + (text.length * NOTE_CHAR) / 2 <= x1 + 4) s.append(svg("text", { class: "tick-label", x: x(f), y: y + 19 }, text));
  }
  s.append(svg("text", { class: "tick-label unit", x: x1 + UNIT_ROOM, y: y + 19 }, "MHz"));
}

// ---------------------------------------------------------------- a radio per channel
// A board whose radios each receive a channel of their own (the backend sx126x: the stack) reports them in
// hardware.radios. Its plan has a row per radio, across the band of the board: the channel the radio receives,
// the channel of another radio it receives along as its mirror, the spectrum it measures, and where it transmits.

const ownRadios = (rt) => (((rt.board_info || {}).backend || "sx1302") === "sx1302" ? [] : (rt.hardware || {}).radios || []);
const radioName = (r) => String(r.label || "radio " + r.channel).replace(/\s*\(.*\)\s*$/, "");
const mhz3 = (hz) => (hz / 1e6).toFixed(3);
const chanEdges = (m) => [m.frequency_hz - m.bandwidth_hz / 2, m.frequency_hz + m.bandwidth_hz / 2];
const NOTE_CHAR = 6.7; // the width of a letter of a note (11 px, oeHoe Mono)

// The band of the board: where a channel may lie (frequency_range_hz of the board profile).
function boardBand(rt) {
  const b = (rt.boards || []).find((x) => x.id === rt.board_id) || {};
  const r = b.frequency_range_hz;
  return Array.isArray(r) && r.length === 2 && r[1] > r[0] ? [Number(r[0]), Number(r[1])] : null;
}

// The radios of the board that do not run now, while others do: a radio without a channel that does not transmit,
// or the transmitter without a channel of its own while nothing may transmit and it is set to standby between its
// packets (hardware.idle). They report nothing themselves; the page names them, with why.
function restingRadios(rt) {
  const running = ownRadios(rt);
  if (!running.length) return [];
  const idle = (rt.hardware || {}).idle || {};
  return ((rt.board_info || {}).slots || []).filter((s) => !running.some((r) => r.receiver === s.receiver)).map((s) => {
    const m = (rt.modems || []).find((x) => x.receiver === s.receiver);
    const standby = !m && idle.radio === s.channel && idle.mode === "off" && !idle.now && !idle.own_channel;
    return { channel: s.channel, receiver: s.receiver, label: s.label, state: "not running", resting: true, standby,
      modem: m ? m.id : null,
      note: standby ? "standby: does not run while nothing may transmit" : m ? "does not run now" : "no channel: does not run",
      why: standby ? "nothing may transmit; set to standby" : m ? null : "no channel, and it does not transmit" };
  });
}

// What each radio does, in the order of their letters: radio A before radio B, whichever has the channel.
function radioRows(rt) {
  const modems = (rt.modems || []).filter((m) => m.frequency_hz && m.bandwidth_hz);
  const byId = (id) => modems.find((m) => m.id === id) || null;
  return ownRadios(rt).concat(restingRadios(rt)).sort((a, b) => String(a.channel).localeCompare(String(b.channel))).map((r) => {
    const own = r.modem ? byId(r.modem) : null;
    const along = !own && r.second_receiver_of ? byId(r.second_receiver_of) : null;
    const sp = r.spectrum || {};
    const sweep = !own && !along && r.state === "spectrum" && sp.from_hz && sp.to_hz ? [sp.from_hz, sp.to_hz] : null;
    return { r, own, along, sweep, tx: r.transmitter ? modems.filter((m) => !noTx(m, rt)) : [] };
  });
}

function renderRadioLanes(box, rt) {
  const rows = radioRows(rt);
  const band = boardBand(rt);
  const edges = rows.flatMap((w) => [w.own, w.along, ...w.tx].filter(Boolean).flatMap(chanEdges).concat(w.sweep || [])).concat(band || []);
  if (!rows.length || !edges.length) return false;
  let lo = Math.min(...edges), hi = Math.max(...edges);
  const margin = band ? (hi - lo) * 0.08 : Math.max(40e3, (hi - lo) * 0.05);
  lo -= margin; hi += margin;
  const W = planWidth(box), PL = 74, PR = W - UNIT_ROOM, LANE = 46, TOP = 26;
  const AXIS = TOP + rows.length * LANE, H = AXIS + 26;
  const x = (f) => PL + ((f - lo) / (hi - lo)) * (PR - PL);
  const titled = (node, text) => { node.append(svg("title", null, text)); return node; };
  const s = svg("svg", { viewBox: "0 0 " + W + " " + H, role: "img",
    "aria-label": "What each radio receives and where it transmits, across the band of the board" });
  const bandText = band ? (band[0] / 1e6).toFixed(1) + "–" + (band[1] / 1e6).toFixed(1) + " MHz" : "";
  if (band) {
    // outside the band of the board: hatched, oeHoe refuses a channel there
    const pat = svg("pattern", { id: "oehoe-outside", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" });
    pat.append(svg("line", { class: "hatch", x1: 0, y1: 0, x2: 0, y2: 6 }));
    const defs = svg("defs");
    defs.append(pat);
    s.append(defs);
    const why = "Outside the band of the board (" + bandText + "): oeHoe refuses a channel here";
    for (const [a, b] of [[lo, band[0]], [band[1], hi]]) {
      if (x(b) - x(a) < 1) continue;
      s.append(titled(svg("rect", { class: "outside", fill: "url(#oehoe-outside)", x: x(a), y: TOP - 4, width: x(b) - x(a), height: AXIS - TOP + 4 }), why));
    }
    for (const f of band) s.append(svg("line", { class: "band-edge", x1: x(f), y1: TOP - 4, x2: x(f), y2: AXIS }));
  }
  // each channel as a column through the rows, with its frequency on top: whose bars stand in one column share a channel
  const heads = [];
  for (const m of rows.map((w) => w.own || w.along).filter((c, i, all) => c && all.indexOf(c) === i)) {
    const [fa, fb] = chanEdges(m), a = x(fa), wd = Math.max(3, x(fb) - a), text = mhz3(m.frequency_hz) + " MHz";
    s.append(svg("rect", { class: "column", x: a, y: TOP - 4, width: wd, height: AXIS - TOP + 4 }));
    const half = (text.length * NOTE_CHAR) / 2, at = Math.min(Math.max(a + wd / 2, PL + half), PR - half);
    if (heads.some((h2) => Math.abs(h2 - at) < 2 * half + 8)) continue; // two channels close together: the first one's
    heads.push(at);
    s.append(svg("text", { class: "column-label", x: at, y: 12, "text-anchor": "middle" }, text));
  }
  const notes = [];
  const spots = []; // where each radio hears its channel and where a packet goes out (planSpots)
  const place = (m) => (rt.modems || []).indexOf(m);
  rows.forEach((w, i) => {
    const r = w.r, y0 = TOP + i * LANE, mid = y0 + 15;
    s.append(svg("line", { class: "lane-line", x1: PL, y1: mid, x2: PR, y2: mid }));
    s.append(titled(svg("text", { class: "lane-label", x: 0, y: mid + 4 }, radioName(r)), r.label + ": " + r.state));
    const trouble = ["error", "no power", "starting", "off", "not running"].includes(r.state) ? " · " + r.state : "";
    const sends = w.tx.length ? " + transmitter" : "";
    const between = w.tx.length ? " between its packets" : ""; // with receive only on, it sends none
    let spot = null, texts = null;
    if (w.sweep) {
      const a = x(w.sweep[0]), b = x(w.sweep[1]);
      s.append(titled(svg("rect", { class: "sweep", x: a, y: y0 + 5, width: Math.max(3, b - a), height: 20, rx: 3 }),
        radioName(r) + " measures the level from " + mhz3(w.sweep[0]) + " to " + mhz3(w.sweep[1]) + " MHz" + between));
      notes.push({ inside: [a, b], y: mid + 4, texts: ["measures the spectrum" + between + sends + trouble, "spectrum" + sends, "spectrum"],
        tone: trouble && r.state !== "starting" ? " bad" : "" });
    }
    const m = w.own || w.along;
    if (m) {
      const [fa, fb] = chanEdges(m);
      const a = x(fa), wd = Math.max(3, x(fb) - a);
      const what = m.id + " (channel " + m.channel + "): " + mhz3(m.frequency_hz) + " MHz, " + fmtKHz(m.bandwidth_hz) +
        (m.spreading_factor ? ", SF" + m.spreading_factor : "") + (m.coding_rate ? ", CR 4/" + m.coding_rate : "") +
        "; from " + mhz3(fa) + " to " + mhz3(fb) + " MHz";
      s.append(titled(svg("rect", { class: "chan" + (w.along ? " along" : ""), x: a, y: y0 + 5, width: wd, height: 20, rx: 3 }),
        w.own ? radioName(r) + " receives " + what : radioName(r) + " receives " + what + " along: a frame goes to OpenHop once, this copy only when the radio of the channel missed it"));
      spot = [a, a + wd];
      spots.push({ modem: place(m), kind: w.own ? "first" : "second", x: a + wd / 2, y: mid });
      texts = w.own
        ? [[m.channel, m.id, mhz3(m.frequency_hz) + " MHz", fmtKHz(m.bandwidth_hz), m.spreading_factor ? "SF" + m.spreading_factor : null].filter(Boolean).join(" · ") + sends + trouble,
          [m.channel, m.id, mhz3(m.frequency_hz) + " MHz"].join(" · ") + sends + trouble, m.channel + " · " + mhz3(m.frequency_hz), m.channel]
        : ["mirror of channel " + m.channel + " (" + m.id + ")" + sends + trouble, "mirror of " + m.channel + sends + trouble,
          "mirror of " + m.channel, m.channel];
    }
    for (const t of w.tx) {
      const [fa, fb] = chanEdges(t);
      const a = x(fa), wd = Math.max(3, x(fb) - a);
      s.append(titled(svg("rect", { class: "tx", x: a, y: y0 + 28, width: wd, height: 8, rx: 2 }),
        radioName(r) + " transmits " + t.id + " (channel " + t.channel + ") on " + mhz3(t.frequency_hz) + " MHz"));
      spots.push({ modem: place(t), kind: "sent", x: a + wd / 2, y: y0 + 32 });
      if (!spot && !w.sweep) {
        spot = [a, a + wd];
        texts = ["transmitter" + (r.state === "transmit only" ? "; standby between its packets" : trouble), "transmitter"];
      }
    }
    const tone = trouble && r.state !== "starting" ? " bad" : "";
    // a row without a bar gets its note in the band of the board, clear of the hatching outside it
    if (spot) notes.push({ spot, y: mid + 4, texts, tone });
    else if (!w.sweep) notes.push({ at: (band ? Math.max(PL, x(band[0])) : PL) + 8, y: mid + 4,
      texts: [r.resting ? r.note : r.state && r.state !== "receiving" ? r.state : "no channel"] });
  });
  // the notes last, over everything: beside their bar where there is room for them
  for (const n of notes) {
    const fit = (room) => n.texts.find((t) => t.length * NOTE_CHAR <= room);
    if (n.inside) {
      const t = fit(n.inside[1] - n.inside[0] - 12);
      if (t) s.append(svg("text", { class: "lane-note" + (n.tone || ""), x: (n.inside[0] + n.inside[1]) / 2, y: n.y, "text-anchor": "middle" }, t));
    } else if (n.spot) {
      const right = PR - n.spot[1] - 8, left = n.spot[0] - 8 - PL, full = n.texts[0].length * NOTE_CHAR;
      const onRight = full <= right || (full > left && right >= left);
      const t = fit(onRight ? right : left);
      if (t) s.append(svg("text", { class: "lane-note" + (n.tone || ""), x: onRight ? n.spot[1] + 8 : n.spot[0] - 8, y: n.y, "text-anchor": onRight ? "start" : "end" }, t));
    } else {
      s.append(svg("text", { class: "lane-note muted", x: n.at, y: n.y, "text-anchor": "start" }, n.texts[0]));
    }
  }
  freqAxis(s, x, lo, hi, PL, PR, AXIS);
  box.append(planSpots(s, W, spots, rt));
  const legend = h("div", "legend");
  const key = (text, style) => legend.append(h("span", null, h("i", { style }), text));
  if (rows.some((w) => w.own)) key("receives its own channel", "background:color-mix(in srgb,var(--s1) 26%,var(--surface));border-color:var(--s1)");
  if (rows.some((w) => w.along)) key("mirror: receives the channel of the other radio too", "background:color-mix(in srgb,var(--s1) 10%,var(--surface));border:1px dashed var(--s1)");
  if (rows.some((w) => w.tx.length)) key("transmitter: sends for every channel", "background:var(--fg2);border-color:var(--fg2);height:8px");
  if (rows.some((w) => w.sweep)) key("measures the spectrum", "background:color-mix(in srgb,var(--s2) 14%,var(--surface));border:1px dashed var(--s2)");
  if (band) key("outside the band of the board (" + bandText + ")", "background:repeating-linear-gradient(45deg,var(--line2) 0 1px,transparent 1px 4px);border-color:var(--line2)");
  legend.append(...spotKeys(rt, spots, rows.some((w) => w.tx.length)));
  box.append(legend);
  return true;
}

// The rules of a plan with a radio per channel, from what the board and its radios report.
function laneRules(rt) {
  const band = boardBand(rt);
  const out = [];
  if (band) {
    out.push("A channel lies wholly within " + (band[0] / 1e6).toFixed(1) + "–" + (band[1] / 1e6).toFixed(1) + " MHz, the band of the board: " +
      "its frequency plus and minus half its bandwidth. oeHoe refuses any other channel.");
  }
  const tx = ownRadios(rt).find((r) => r.transmitter);
  const standby = restingRadios(rt).find((r) => r.standby);
  if (tx) out.push(rt.receive_only ? "Receive only is on: no radio transmits." : upFirst(radioName(tx)) + " transmits for every channel.");
  else if (standby) out.push("Nothing may transmit, and " + radioName(standby) + " is set to standby between its packets: it does not run now.");
  if (ownRadios(rt).some((r) => r.second_receiver_of)) {
    out.push("A mirror receives the channel of another radio along: a frame goes to OpenHop once, the copy of the mirror only when the radio of the channel missed it.");
  }
  return out;
}

// ---------------------------------------------------------------- the spectrum of a radio
// page.spectrum: the level per frequency step, measured by a radio between its packets, as lines over the
// frequency, with the channels of the plan as shaded bands behind them. Drawn once, then only updated.

let radioSpectrum = null; // {key, sec, canvas, title, chart}: drawn once, then only updated

const spectrumKey = (spec) => (spec.series || []).map((x) => x.key).join(",") + "|" + (spec.frequencies_mhz || []).length + "|" + spec.from_mhz + "|" + spec.to_mhz;
const spectrumPoints = (spec, vals) => (spec.frequencies_mhz || []).map((xv, i) => ({ x: xv, y: typeof (vals || [])[i] === "number" ? vals[i] : null }));
const SPECTRUM_ORDER = { max: 0, median: 1, floor: 2, now: 3 };
const spectrumSeries = (spec) => (spec.series || []).slice().sort((a, b) => (SPECTRUM_ORDER[a.key] ?? 9) - (SPECTRUM_ORDER[b.key] ?? 9));

function spectrumSection(spec) {
  const key = spectrumKey(spec);
  if (radioSpectrum && radioSpectrum.key === key) {
    if (radioSpectrum.chart) {
      spectrumSeries(spec).forEach((x, i) => { radioSpectrum.chart.data.datasets[i].data = spectrumPoints(spec, x.values); });
      radioSpectrum.chart.$channels = spec.channels || [];
      radioSpectrum.chart.update("none");
    }
    radioSpectrum.title.textContent = spec.title || "Spectrum";
    return radioSpectrum.sec;
  }
  if (radioSpectrum && radioSpectrum.chart) radioSpectrum.chart.destroy();
  const sec = section("Spectrum", null, null);
  const title = h("h3", null, spec.title || "Spectrum");
  const canvas = h("canvas");
  const legend = h("div", "legend");
  sec.append(h("div", "panel chart",
    h("div", "ph", h("div", null, title, h("p", "sub", (spec.unit || "dBm") + "; the channels of the plan are shaded")), info(spec.note)),
    h("div", { class: "chart-box high" }, canvas), legend));
  radioSpectrum = { key, sec, canvas, legend, title, chart: null };
  return sec;
}

// The channels of the plan as shaded bands behind the lines, with their name at the top.
const channelBands = {
  id: "oehoeChannelBands",
  // the bands behind the lines
  beforeDatasetsDraw(chart) {
    const x = chart.scales.x, area = chart.chartArea, ctx = chart.ctx, c = chartColors();
    ctx.save();
    for (const ch of chart.$channels || []) {
      const left = Math.max(area.left, x.getPixelForValue(ch.from_mhz));
      const right = Math.min(area.right, x.getPixelForValue(ch.to_mhz));
      if (right < left) continue;
      ctx.globalAlpha = 0.13;
      ctx.fillStyle = c.accent;
      ctx.fillRect(left, area.top, Math.max(3, right - left), area.bottom - area.top);
    }
    ctx.restore();
  },
  // their names over the lines, on a border of the background, so that a line through them does not hide them
  afterDatasetsDraw(chart) {
    const x = chart.scales.x, area = chart.chartArea, ctx = chart.ctx, c = chartColors();
    ctx.save();
    ctx.font = "600 11px " + c.mono;
    ctx.lineJoin = "round";
    for (const ch of chart.$channels || []) {
      const left = Math.max(area.left, x.getPixelForValue(ch.from_mhz));
      if (Math.min(area.right, x.getPixelForValue(ch.to_mhz)) < left) continue;
      const at = Math.min(left + 4, area.right - ctx.measureText(ch.label).width - 2);
      ctx.lineWidth = 4;
      ctx.strokeStyle = c.surface;
      ctx.strokeText(ch.label, at, area.top + 12);
      ctx.fillStyle = c.fg2;
      ctx.fillText(ch.label, at, area.top + 12);
    }
    ctx.restore();
  },
};

function drawSpectrum(spec) {
  if (!window.Chart) return;
  const c = chartColors();
  const datasets = spectrumSeries(spec).map((x, i) => lineSet(x.label || x.key, spectrumPoints(spec, x.values), c.series[i], { dash: x.key === "now" ? [4, 3] : undefined }));
  const opts = chartOptions(c, spec.unit || "dBm");
  opts.scales.x = Object.assign(axisX(c), { type: "linear", min: spec.from_mhz, max: spec.to_mhz,
    title: { display: true, text: "MHz", color: c.ticks, font: tickFont(c) } });
  opts.scales.x.ticks.callback = (v) => Number(v).toFixed(2);
  opts.interaction = { mode: "nearest", axis: "x", intersect: false };
  opts.plugins.tooltip.callbacks.title = (items) => (items.length ? items[0].parsed.x.toFixed(3) + " MHz" : "");
  const p = { canvas: radioSpectrum.canvas, legend: radioSpectrum.legend,
    name: (spec.title || "Spectrum") + ", " + (spec.unit || "dBm") + " per frequency, " + fmtNum(spec.from_mhz) + " to " + fmtNum(spec.to_mhz) + " MHz" };
  const chart = draw(p, { type: "line", data: { datasets }, options: opts, plugins: [channelBands] });
  openCharts.splice(openCharts.indexOf(chart), 1); // not one of the tab Charts
  chart.$channels = spec.channels || [];
  chart.update("none"); // the first drawing came before the channels: draw them now, not only at the next refresh
  radioSpectrum.chart = chart;
}
