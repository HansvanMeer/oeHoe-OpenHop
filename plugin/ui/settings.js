// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page, tab Settings, in two parts: what applies at once (the settings of the board, through its
// extension) and what is saved with a restart of oeHoe (config.json). A bar at the bottom says whether there
// are changes that are not saved yet. The same settings are in OpenHop: Plugins, Config at oeHoe.
"use strict";

const BANDWIDTHS = {
  sx1261: [62500, 125000, 250000, 500000], multisf: [125000], lora_std: [125000, 250000, 500000], radio_b: [62500, 125000, 250000, 500000],
};
const DEFAULT_SLOTS = [
  { channel: "A", receiver: "multisf" }, { channel: "B", receiver: "multisf" }, { channel: "C", receiver: "multisf" },
  { channel: "D", receiver: "multisf" }, { channel: "E", receiver: "sx1261" }, { channel: "F", receiver: "lora_std" },
];
const CHANNEL_E = { mirror: "Mirror of channel G", spectrum: "Spectrum of the band", standby: "Standby" }; // while it is off
// The number fields, each with its key in setting_limits (runtime.json): the table that oeHoe itself checks with.
const NUMBER_LIMITS = {
  tx_queue_size: "tx.queue_size", tx_ttl_s: "tx.ttl_s", tx_max_retries: "tx.max_retries", tx_deadline_s: "tx.deadline_s",
  sensor_interval: "sensors.poll_interval_s", api_port: "api.port", port: "modems.port",
  energy_threshold: "modems.energy_threshold", rssi_offset_db: "modems.rssi_offset_db",
  custom_min: "backend.options.region_tx_freq_min", custom_max: "backend.options.region_tx_freq_max",
  rf_center_mhz: "backend.options.rf_center_hz",
};
const MHZ_FIELDS = ["custom_min", "custom_max", "rf_center_mhz"]; // typed in MHz, kept in Hz
const NEW_PLACE = 1000; // the place of a channel that config.json does not have: from here on, after the ones it has
const PARTS = [ // the parts that are saved with a restart, in this order: [id, title]
  ["set-board", "Board and region"], ["set-channels", "Channels"], ["set-openhop", "OpenHop"], ["set-tx", "Transmitting"],
  ["set-framelog", "Frame log"], ["set-advanced", "Advanced"],
];

let presets = null; // OpenHop's radio presets (GET /api/radio_presets)
let unplacedModems = []; // modems in config.json that fit no channel of this board: kept as they are
let foreignModems = []; // modems for a receiver this board does not have: left out when saving
let modemPlace = new Map(); // of those modems: their place in config.json
let ownChoice = {}; // what the user chose himself: {region, receive_only, channel_e}, also while he looks at another board
const form = () => $("#settings-form");
// busy: a save is on its way; note: why the last click did nothing; result: how the last save went {at, tone, text, stays};
// before, uptime: of the status of oeHoe at the last save (updated, uptime_s); basis: what the form was drawn from.
const sview = { built: false, baseline: "", dirty: false, confirm: false, errors: null, failed: null, busy: false,
  loading: false, undo: false, note: null, result: null, before: null, uptime: null, basis: "", shown: "" };

// The last status of oeHoe. What it says of the boards stays known when a later status does not say it (it leaves
// board_info out when it cannot use the settings).
const FORM_BASIS = ["boards", "regions", "receiver_caps", "max_active_modems", "setting_limits", "board_info"];
const lastKnown = {};
function rtNow() {
  const rt = page.runtime || {};
  for (const k of FORM_BASIS) if (rt[k]) lastKnown[k] = rt[k];
  return Object.assign({}, rt, lastKnown);
}
const formBasis = () => { const rt = rtNow(); return JSON.stringify(FORM_BASIS.map((k) => rt[k])); };
const boardsKnown = () => (rtNow().boards || []).length > 0;
// oeHoe stands still because of the settings that are saved: not of those before the last save.
const settingsRefused = () => (page.runtime || {}).state === "config_error" && page.runtime.updated !== sview.before;
// oeHoe has started since the last save, also when OpenHop did not do it.
const startedSinceSave = () => { const up = (page.runtime || {}).uptime_s; return isNum(up) && !(up >= sview.uptime); };
const bandwidthsOf = (receiver) => ((caps().receivers || {})[receiver] || {}).bandwidths_hz || BANDWIDTHS[receiver] || [125000];
const boardById = (id) => (rtNow().boards || []).find((b) => b.id === id) || null;
const thisBoard = (id) => { const bi = rtNow().board_info || {}; return bi.id === id ? bi : {}; };
// The chip of the side radio (channel E) on a board: an SX1261 or an SX1262.
const sideRadioOf = (id) => (boardById(id) || {}).side_radio || thisBoard(id).side_radio || "SX1261";
// A receiver in words. Its name in config.json only when no board knows it: then the user has to find it there.
function receiverText(receiver, side) {
  if (receiver === "sx1261") return side + " side radio";
  const named = (rtNow().boards || []).flatMap((b) => b.slots || []).find((s) => s.receiver === receiver && s.label);
  return RECEIVER_WORDS[receiver] || (named ? upFirst(named.label) : receiver || "?");
}
// OpenHop repeats between at most this many radios; the plugin reports the limit in runtime.json.
const maxActive = () => rtNow().max_active_modems || 2;
// The channels that are on, a kept modem that is on included: it counts for OpenHop too.
const modemsOn = () => $$("#slots input[name=enabled]").filter((b) => b.checked).length + unplacedModems.filter((m) => m.enabled !== false).length;
const regionByCode = (code) => (rtNow().regions || []).find((r) => r.code === code) || null;
const boardBackend = (id) => (boardById(id) || {}).backend || thisBoard(id).backend || "sx1302";
// A switch that is not true or false, as oeHoe reads it: what is empty, 0 or null is off, also an empty list or group.
const asSwitch = (v) => (v && typeof v === "object" ? (Array.isArray(v) ? v.length : Object.keys(v).length) > 0 : !!v);
const boardReceivesOnly = (id) => { const b = boardById(id); return b ? !!b.receive_only : !!thisBoard(id).receive_only; };
const boardFirstReceiver = (id) => { const b = boardById(id); return b ? b.first_receiver || null : thisBoard(id).first_receiver || null; };
function boardSlots(id) {
  const own = (boardById(id) || {}).slots;
  return ((own && own.length ? own : null) || thisBoard(id).slots || DEFAULT_SLOTS).slice().sort((a, b) => String(a.channel).localeCompare(String(b.channel)));
}
// Whether oeHoe takes a modem for this receiver on this board, also without a channel for it in the table: a
// receiver of one of its channels, or on a board with an SX1302 any receiver of the SX1302. oeHoe refuses a
// config.json with any other receiver, a modem that is off included.
const SX1302_RECEIVERS = ["sx1261", "multisf", "lora_std", "radio_b"];
const boardAccepts = (id, receiver) => boardSlots(id).some((s) => s.receiver === receiver) ||
  (boardBackend(id) === "sx1302" && SX1302_RECEIVERS.includes(receiver));
function modemHost(cfg) {
  const listen = (cfg || page.settings || {}).listen;
  return !listen || listen === "0.0.0.0" || listen === "::" ? "127.0.0.1" : listen;
}
// What differs from channel to channel: the bandwidths and spreading factors its receiver takes ("125 kHz only · SF5–12").
function capsText(receiver) {
  const rows = channelLimits(receiver, null, caps()) || [];
  return ["bandwidth", "sf"].map((key) => (rows.find((row) => row.key === key) || {}).can).filter(Boolean).join(" · ");
}
// What is the same for every channel of the board, said once below the table: its band, the TX power it sends, and so on.
function everyChannelText(boardId) {
  const board = boardById(boardId);
  const all = boardSlots(boardId).map((slot) => channelLimits(slot.receiver, board, caps())).filter(Boolean);
  if (!all.length) return "";
  const same = all[0].filter((row) => row.key !== "bandwidth" && row.key !== "sf"
    && all.every((rows) => (rows.find((other) => other.key === row.key) || {}).can === row.can));
  const lower = (label) => (/^[A-Z]{2}/.test(label) ? label : label.charAt(0).toLowerCase() + label.slice(1)); // "TX power" stays
  return same.length ? "Every channel of this board: " + same.map((row) => lower(row.label) + " " + row.can).join(" · ") + "." : "";
}
// What a number field may be: {min, max, whole}, in the unit of the field; empty when oeHoe has not said it.
function limitsOf(name) {
  const lim = (rtNow().setting_limits || {})[NUMBER_LIMITS[name]] || {};
  return MHZ_FIELDS.includes(name) && isNum(lim.min) ? { min: lim.min / 1e6, max: lim.max / 1e6 } : lim;
}

// ---------------------------------------------------------------- building blocks

function input(name, opts = {}) {
  const lim = limitsOf(name);
  const node = h("input", { type: opts.type || "number", name, min: lim.min, max: lim.max, step: opts.step,
    placeholder: opts.placeholder, autocomplete: opts.type === "password" ? "off" : null, "aria-label": opts.label });
  if (opts.value !== undefined && opts.value !== null) node.value = opts.value;
  return node;
}
const toggle = (name, label) => h("input", { type: "checkbox", class: "switch", name, "aria-label": label });
function selectBox(name, options, label) {
  return h("select", { name, id: name, "aria-label": label }, options.map(([value, text]) => h("option", { value }, text)));
}
// A row of a form: its name (with an explanation behind an (i) and a short note under it) and its controls.
function row(label, controls, opts = {}) {
  return h("div", { class: "field" + (opts.wide ? " wide" : ""), id: opts.id },
    h("div", "name", h("span", null, label), info(opts.tip), opts.note ? h("small", { id: opts.noteId }, opts.note) : opts.noteId ? h("small", { id: opts.noteId }) : null),
    h("div", "controls", controls, opts.unit ? h("span", "unit", opts.unit) : null));
}
function part(id, title, sub, ...kids) {
  return h("div", { class: "panel group part", id }, h("div", "ph", h("div", null, h("h3", null, title), sub ? h("p", "sub", sub) : null)), ...kids);
}

// ---------------------------------------------------------------- the tab

async function loadSettings() {
  const box = $("#tab-settings");
  RENDER.settings = renderSettings; // from now on with every status of oeHoe
  if (keepsForm()) { syncDirect(page.runtime); scrollToAnchor(); return; } // keep what is being changed
  if (sview.loading) return;
  if (!boardsKnown()) { showWaiting(box); return; } // renderSettings goes on when oeHoe has reported
  sview.loading = true;
  try {
    const res = await api("/api/plugins/settings?id=" + ID);
    if (presets === null) {
      presets = [];
      api("/api/radio_presets").then((p) => { presets = p.presets || []; }).catch(() => {});
    }
    if (!keepsForm()) { // a change made while this was loading stays
      page.settings = res.config || res.defaults || {};
      buildSettings(box, page.settings);
    }
  } catch (err) {
    showNotLoaded(box, err); // said on this tab itself: no line in the red bar as well
  }
  sview.loading = sview.undo = false;
  scrollToAnchor();
}

const tocLink = (id, text) => h("li", null, h("a", { href: "#settings", onclick: (e) => { e.preventDefault(); scrollToId(id); } }, text));

// With every status of oeHoe while this tab is open. The form is drawn when oeHoe has reported, and drawn again when it
// reports other boards, regions or limits than the form was made with; never while something is being changed.
function renderSettings(rt) {
  syncDirect(rt);
  showFrameLogState(rt);
  showPi(rt);
  if (!boardsKnown() || sview.loading) return;
  if (!keepsForm() && (!sview.built || sview.basis !== formBasis())) loadSettings();
  else updateSaveBar();
}
const keepsForm = () => sview.built && !sview.undo && (sview.dirty || sview.busy);

const settingsHead = () => pageHead("Settings", "Settings", null,
  h("div", "meta", h("div", null, "Also in OpenHop:"), h("div", null, "Plugins, Config at oeHoe")));

// Without a status of oeHoe the page does not know the boards, their channels and the regions: no form then, because one
// made from a guess would show other settings than the ones that are saved.
function showWaiting(box) {
  box.replaceChildren(settingsHead(), h("p", "empty-panel", "Waiting for oeHoe: the settings show as soon as it has reported " +
    "its boards and regions, a few seconds after a start. Does it take longer? See in OpenHop, under Plugins, whether it runs."));
}

// OpenHop did not give the settings: a form that is there stays, with what was changed in it.
function showNotLoaded(box, err) {
  const why = String(err.message) === "not logged in" ? "You are not logged in to OpenHop."
    : "OpenHop does not give the settings: " + (err.message || err) + ".";
  if (sview.built) {
    sview.note = why + " This page shows what it had.";
    if (!sview.dirty) sview.basis = ""; // renderSettings tries again
    updateSaveBar();
    return;
  }
  const rt = page.runtime || {};
  const next = rt.state === "config_error" && rt.hint ? rt.hint : "The page tries again every few seconds.";
  box.replaceChildren(settingsHead(), h("p", "empty-panel", why + " " + next));
}

// What was set on the Pi itself, once, on its command line: whether each of it is active now (runtime.json, pi). Nothing
// to change here; what is not active is on the Overview too, with the command that puts it right.
function piPart(rt) {
  const items = (rt || {}).pi || [];
  if (!items.length) return [];
  const off = items.filter((it) => it.tone !== "good").length;
  return [h("div", { class: "part-head" }, h("div", null, h("span", "kind", "Set once, on the Pi"),
    h("p", null, "What the hardware needs from the Pi itself. oeHoe looks every minute whether it is still active."))),
  h("h3", null, "This Pi"),
  h("p", "pi-state", st(off ? "warn" : "good", off ? off + " of " + items.length + (off === 1 ? " needs" : " need") + " attention" : "All " + items.length + " in order"),
    off ? h("a", { class: "link", href: "#overview", onclick: (ev) => { ev.preventDefault(); goTo("overview"); } }, "What to do ", h("i", null, "→")) : null),
  h("ul", "checks pi", items.map((it) => h("li", null, icon(it.tone), h("div", "name", it.label), h("div", "value", it.value),
    h("div", "words", upFirst(it.note) + "."))))];
}
function showPi(rt) {
  const box = $("#set-pi"), shown = JSON.stringify(rt.pi || []);
  if (!box || sview.pi === shown) return;
  sview.pi = shown;
  box.replaceChildren(...piPart(rt));
}

function buildSettings(box, cfg) {
  const toc = h("nav", { class: "contents-list", "aria-label": "On this page" });
  direct.place = { toc: h("div"), box: h("div") }; // the part "Applies at once": filled by fillDirectPart
  // The board and its region first, then the channels and the rest that is saved with a restart; what applies at
  // once (the settings the boards keep themselves) after it.
  toc.append(label("Saved with a restart"), h("ul", null, PARTS.map(([id, title]) => tocLink(id, title))), direct.place.toc);
  if (((rtNow() || {}).pi || []).length) toc.append(label("Not in oeHoe"), h("ul", null, tocLink("set-pi", "This Pi")));
  const content = h("div", "contents");
  syncDirect(rtNow());
  fillDirectPart();
  const f = h("form", { id: "settings-form", novalidate: true });
  f.append(h("div", { class: "part-head", id: "part-restart" },
    h("div", null, h("span", "kind restart", "Saved with a restart"), h("p", null, "oeHoe restarts after saving: about 15 s without reception."))));
  f.append(boardPart(), channelsPart(), openhopPart(), txPart(), frameLogPart(), advancedPart());
  f.append(saveBar());
  f.addEventListener("submit", (e) => { e.preventDefault(); saveSettings(); });
  f.addEventListener("input", () => { sview.note = null; formChanged(false); });
  f.addEventListener("change", () => { updateChannelE(); formChanged(true); });
  content.append(f, direct.place.box, h("div", { id: "set-pi" }, piPart(rtNow())));
  sview.pi = null; // drawn again with the next status
  box.replaceChildren(settingsHead(), h("div", "settings", toc, content));
  fillSettings(cfg);
  // what config.json holds: a modem left out because the board lacks its receiver is a change to save
  Object.assign(sview, { built: true, baseline: formState(foreignModems), basis: formBasis(), shown: "",
    confirm: false, errors: null, failed: null, note: null });
  formChanged(true);
}

// After a change: what is wrong now next to the fields, and the save bar. While the user types in a field (all: false) only
// what is right again goes away; what is wrong shows when he leaves it.
function formChanged(all) {
  const problems = problemsOf(readSettings());
  showProblems(problems, all || !!sview.errors);
  if (sview.errors) sview.errors = problems.length ? problems.map((p) => p.text) : null; // until it is right
  updateSaveBar();
}

// The part "Applies at once" and its entries in the list of contents, filled anew whenever the groups of the
// board change shape (syncDirect): also while this tab is open, after a restart of oeHoe for example.
function fillDirectPart() {
  const place = direct.place;
  if (!place) return;
  const list = [...direct.groups.values()];
  place.box.hidden = !list.length;
  if (!list.length) { place.toc.replaceChildren(); place.box.replaceChildren(); return; }
  place.toc.replaceChildren(label("Applies at once"), h("ul", null, list.map((e) => tocLink("direct-" + e.spec.id, e.spec.title || e.spec.id))));
  place.box.replaceChildren(h("div", { class: "part-head", id: "part-direct" },
    h("div", null, h("span", "kind direct", "Applies at once"), h("p", null, "A change takes effect within seconds, without a restart of oeHoe. The boards keep these settings themselves."))),
  direct.status, h("div", "grid two", list.map((e) => e.nodes.block)));
}

function boardPart() {
  return part("set-board", "Board and region", null,
    row("Board", selectBox("board", [], "Board"), { noteId: "board-info" }),
    row("Region", selectBox("region", [], "Region"), { noteId: "region-info", tip: "The TX frequency limits of the region. The rules of the region (duty cycle and power) are set in OpenHop." }),
    h("div", { id: "custom-bounds", hidden: true },
      row("Lowest TX frequency", input("custom_min", { step: "0.001", label: "Lowest TX frequency" }), { unit: "MHz" }),
      row("Highest TX frequency", input("custom_max", { step: "0.001", label: "Highest TX frequency" }), { unit: "MHz", note: "Your own limits; you are responsible for them." })),
    row("Sensors in OpenHop", toggle("sensors", "Sensors in OpenHop"), { note: "Show the sensors of the board on OpenHop's sensor page." }),
    h("div", { id: "gps-row", hidden: true }, row("GPS in OpenHop", toggle("gps", "GPS in OpenHop"), { note: "Location and clock from the GPS of the board." })));
}

function channelsPart() {
  const table = h("table", { class: "table slot-table", id: "slots" },
    h("thead", null, h("tr", null, ["Channel", "Receiver", "On", "Name in OpenHop", "Port", "Address", ""].map((t) => h("th", null, t)))), h("tbody"));
  return part("set-channels", "Channels", "Each channel that is on becomes a radio in OpenHop. Set its frequency, bandwidth, SF, CR, TX power and preamble there. "
      + "OpenHop takes any value, and oeHoe refuses what a channel cannot do: what it can do is under each receiver and below the table.",
    h("p", { class: "hint", id: "modem-limit" }),
    h("div", "table-box", table),
    h("p", { class: "hint", id: "every-channel" }),
    row("Channel E when it is off", selectBox("channel_e", [], "Channel E when it is off"), { id: "set-channel-e", noteId: "channel-e-note",
      tip: "Mirror: channel E receives channel G too, and what G missed still goes to OpenHop, each packet once. When a stronger packet comes in over " +
        "the one it receives, channel E takes the stronger one; channel G holds on to the first. Spectrum: it measures the level across the band, " +
        "for the chart on Radios. Standby: it waits. In all three it still does the check before a packet (CAD)." }),
    h("p", { class: "hint", id: "openhop-howto" }),
    h("p", { class: "hint", id: "other-modems" }),
    h("div", { id: "plan-rules" }));
}

function openhopPart() {
  return part("set-openhop", "OpenHop", null,
    row("Radios in OpenHop", selectBox("openhop_config", [["auto", "Managed by oeHoe"], ["off", "Not touched"], ["restore", "Restore OpenHop's own radios"]], "Radios in OpenHop"),
      { tip: "Managed: oeHoe adds a radio to OpenHop for each channel that is on. Restore: puts OpenHop's own radios back, before uninstalling oeHoe." }));
}

function txPart() {
  return part("set-tx", "Transmitting", "oeHoe transmits at the power set in OpenHop; the duty cycle is set there too, per radio.",
    row("Receive only", toggle("receive_only", "Receive only"), { note: "Refuse every transmission (each one is logged). Also set OpenHop's mode to no_tx.", noteId: null }),
    h("p", { class: "hint", id: "power-table" }),
    h("p", { class: "hint", id: "tx-caps" }));
}

function frameLogPart() {
  return part("set-framelog", "Frame log", null,
    row("Frame log", toggle("frame_log", "Frame log"), { noteId: "frame-log-path", tip: "A CSV line for every received frame, CRC errors included: to compare nodes frame by frame." }),
    h("p", { class: "hint", id: "frame-log-state" }),
    row("Download", [
      h("select", { id: "frame-log-period", "aria-label": "Period to download" },
        ...PERIODS.map(([hours, text]) => h("option", { value: hours, selected: hours === 24 }, text))),
      h("button", { type: "button", class: "button light small", id: "frame-log-get", onclick: askDownload }, "Download"),
    ], { id: "frame-log-download", note: "A zip file with a CSV for a spreadsheet, and what its columns mean.", noteId: null }),
    h("p", { class: "hint", id: "frame-log-files", role: "status", hidden: true }));
}

// ---------------------------------------------------------------- the download of the frame log
// The page cannot reach oeHoe itself: it writes what it wants into config.json (frame_log_download: {id, hours}), saved
// without a restart. oeHoe makes the zip files next to this page, under a name nobody can guess, and tells that name in
// runtime.json (frame_log_download.last). They are gone again after ten minutes.
const PERIODS = [[1, "Last hour"], [24, "Last 24 hours"], [168, "Last 7 days"], [0, "Everything"]];
const DOWNLOAD_WAIT_MS = 30000;
const DOWNLOAD_OTHER_MS = 8000;
// The download this page waits on (id, since at; before: whose was there then), the last one it asked for (own), what went wrong (note, and what oeHoe
// said then: seen), and whether a file is being fetched.
const fetched = { id: null, at: 0, before: null, own: null, note: null, seen: null, saving: false };

// What to say under the button: { tone, text, files: [{ name, label, as }] }, or null. own: the last this page asked for.
function downloadState(last, waiting, own) {
  if (waiting && (!last || last.id !== waiting)) return { text: "Asking oeHoe…", files: [] };
  if (!last) return null;
  if (last.state === "busy") return { text: "Preparing the file. This can take a minute or two for a big log…", files: [] };
  if (last.state === "failed") return { tone: "bad", text: "No download: " + last.error + ".", files: [] };
  const period = (PERIODS.find(([hours]) => hours === last.hours) || [0, "Chosen period"])[1];
  if (last.state === "empty") return { text: period + ": nothing was received.", files: [] };
  if (last.state === "gone" && last.id === own) {
    return { text: "The download was ready until " + fmtClock(last.until).slice(0, 5) + ". Ask for it again if you still need it.", files: [] };
  }
  if (last.state !== "ready") return null; // over its time
  const day = new Date(last.last_ms).toISOString().slice(0, 10);
  const many = last.files.length > 1;
  return { text: period + ": " + count(last.lines, "line") + ", ready until " + fmtClock(last.until).slice(0, 5) + ":",
    files: last.files.map((f, i) => ({ name: f.name, bytes: f.bytes, label: (many ? "Part " + (i + 1) : "Save again") + " (" + fmtSize(f.bytes) + ")",
      as: "oehoe-frame-log-" + day + (many ? "-part-" + (i + 1) : "") + ".zip" })) };
}

function showDownload(rt) {
  const box = $("#frame-log-download");
  if (!box) return;
  const d = (rt || {}).frame_log_download;
  box.hidden = !d || (rt || {}).state !== "running"; // no log on the Pi, or an oeHoe that cannot make one now
  const el = $("#frame-log-files");
  if (box.hidden) { el.hidden = true; delete el.dataset.shown; return; }
  const last = d.last || null;
  if (fetched.note && fetched.seen !== downloadSeen(rt)) fetched.note = null; // oeHoe has something newer to say
  const state = fetched.note ? { tone: "bad", text: fetched.note, files: [] } : downloadState(last, fetched.id, fetched.own);
  $("#frame-log-get").disabled = !!fetched.id || (!!last && last.state === "busy");
  const key = JSON.stringify(state);
  if (el.dataset.shown !== key) { // else keep the button that has the focus
    el.dataset.shown = key;
    el.hidden = !state;
    el.className = "hint" + (state && state.tone ? " t-" + state.tone : "");
    el.replaceChildren(...(state ? [state.text, ...state.files.flatMap((f) => [" ",
      h("button", { type: "button", class: "button light small", onclick: () => saveDownload(f) }, f.label)])] : []));
  }
  for (const b of el.querySelectorAll("button")) b.disabled = fetched.saving;
}

const downloadSeen = (rt) => JSON.stringify(((rt || {}).frame_log_download || {}).last || null);
const downloadWrong = (note) => Object.assign(fetched, { note, seen: downloadSeen(rtNow()) });

async function askDownload() {
  if (fetched.id) return;
  const id = Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  Object.assign(fetched, { id, own: id, at: Date.now(), before: (JSON.parse(downloadSeen(rtNow())) || {}).id, note: null });
  showDownload(rtNow());
  try {
    const res = await api("/api/plugins/settings?id=" + ID);
    if (!res.exists || !res.saved || typeof res.saved !== "object") throw new Error("oeHoe has no saved settings yet");
    const cfg = Object.assign({}, res.saved, { frame_log_download: { id, hours: Number($("#frame-log-period").value) } });
    await api("/api/plugins/settings", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: ID, config: cfg, restart: false }) });
  } catch (err) {
    fetched.id = null;
    downloadWrong("Not asked: " + (err.message || err) + ".");
    showDownload(rtNow());
    return;
  }
  setTimeout(() => waitForDownload(id), 1000);
}

async function waitForDownload(id) {
  try { await refreshStatus(); } catch (err) { console.error(err); } // the button may not stay off for it
  const last = ((page.runtime || {}).frame_log_download || {}).last;
  const mine = !!last && last.id === id;
  const other = !mine && !!last && last.id !== fetched.before; // another window asked too: one of the two requests can be lost
  if (other && last.state === "busy") fetched.at = Date.now();
  if (!mine && Date.now() - fetched.at > (other ? DOWNLOAD_OTHER_MS : DOWNLOAD_WAIT_MS)) {
    fetched.id = null;
    downloadWrong(other ? "Another window asked for a download at the same moment. Ask again."
      : "oeHoe did not answer within 30 s. Try again, or look at the log.");
  } else if (!mine || last.state === "busy") {
    setTimeout(() => waitForDownload(id), 1000);
    return;
  } else {
    fetched.id = null;
    const state = downloadState(last, null, id);
    if (state && state.files.length === 1) saveDownload(state.files[0]); // several: the user saves them one by one
  }
  showDownload(rtNow());
}

// Fetched first and saved from memory: for a file that is gone OpenHop answers with this page instead, and that must
// not end up on somebody's disk as a zip file. One at a time: OpenHop holds a whole file in its memory while it sends it.
async function saveDownload(file) {
  if (fetched.saving) return;
  Object.assign(fetched, { note: null, saving: true });
  showDownload(rtNow());
  try {
    const res = await fetch(file.name, { cache: "no-store" });
    const blob = await res.blob();
    if (!res.ok || blob.size !== file.bytes) throw new Error("this file is gone. Ask for it again");
    const a = h("a", { href: URL.createObjectURL(blob), download: file.as });
    document.body.append(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 10000);
  } catch (err) {
    downloadWrong("Not saved: " + (err.message || err) + ".");
  }
  fetched.saving = false;
  showDownload(rtNow());
}

// What oeHoe says of its frame log at this moment, for under the switch: how big the file is and where it stops, that it
// is full, that lines are lost, or why there is none. Null when the frame log is off. path: the file on the Pi, when
// oeHoe has one open.
function frameLogState(fl) {
  if (!fl) return null;
  if (fl.error) return { tone: "warn", path: null, text: "Not written: " + fl.error + ". Check that disk or folder, then restart oeHoe." };
  if (!fl.enabled) return null;
  const path = fl.path || null;
  const limit = isNum(fl.max_bytes) ? fmtSize(fl.max_bytes) : null;
  if (fl.full) {
    return { tone: "warn", path, text: "Full: the file reached " + (limit || "its limit") + " and the frame log stopped. " +
      "Move or remove the file on the Pi, then restart oeHoe." };
  }
  if (fl.lost_now) {
    return { tone: "warn", path, text: "Not written now" + (fl.lost_why ? " (" + fl.lost_why + ")" : "") + ": " + lastLost(fl.lost_now) +
      (fl.lost > fl.lost_now ? ", " + fmtInt(fl.lost) + " since oeHoe started" : "") + ". Check that disk, or switch the frame log off." };
  }
  return { tone: null, path, text: "Now " + fmtSize(fl.bytes) + (limit ? "; the frame log stops at " + limit : "") + "." +
    (fl.lost ? " " + count(fl.lost, "line was", "lines were") + " lost since oeHoe started: the file could not be written for a while." : "") };
}
// The line under the switch, with every status of oeHoe: empty when the frame log is off.
function showFrameLogState(rt) {
  showDownload(rt);
  const el = $("#frame-log-state");
  if (!el) return;
  const state = frameLogState((rt || {}).frame_log);
  el.className = "hint" + (state && state.tone ? " t-" + state.tone : "");
  el.hidden = !state;
  el.replaceChildren(...(state ? [state.text, state.path ? h("span", "where", " On the Pi: ", h("code", null, state.path)) : null] : []).filter(Boolean));
}

function advancedPart() {
  const box = h("details", { class: "panel group part folded", id: "set-advanced" },
    h("summary", null, h("h3", null, "Advanced"), h("span", { class: "sub", id: "advanced-sub" })),
    row("Transmit queue per channel", input("tx_queue_size", { label: "Transmit queue per channel" }), { unit: "packets",
      tip: "How many packets of a channel may wait for the transmitter: there is one, for all channels together. When the queue is full " +
        "the oldest waiting packet is dropped, and OpenHop is told. Default 15." }),
    row("Packet lifetime in the queue", input("tx_ttl_s", { step: 1, label: "Packet lifetime" }), { unit: "s",
      tip: "A packet that waited longer than this is dropped instead of sent. The deadline per transmission also counts, and is usually " +
        "the shorter one: this setting only matters when it is below that. Default 60 s." }),
    row("Retries after a drop", input("tx_max_retries", { label: "Retries" }), {
      tip: "How often oeHoe tries again when the radio did not take a packet. It does so at once, within the deadline. 0: never. Default 2." }),
    row("Deadline per transmission", input("tx_deadline_s", { step: 0.5, label: "Deadline" }), { unit: "s",
      tip: "A packet must begin within this time after OpenHop gave it; later it is dropped, and OpenHop is told. OpenHop waits 10 s for " +
        "that answer, so keep it below 10 s. Default 9 s." }),
    row("Sensor interval", input("sensor_interval", { step: 1, label: "Sensor interval" }), { unit: "s",
      tip: "How often oeHoe reads the sensors of the board, such as its temperature, for this page and for OpenHop. A board " +
        "with a tab of its own reads the values of that tab every second. Default 30 s." }),
    row("HTTP port for OpenHop's sensors", input("api_port", { label: "HTTP port" }), {
      tip: "The port on this Pi where OpenHop reads the sensors of oeHoe. Change it only when another program already uses it. Default 5065." }),
    h("div", { id: "rf-centre-row", hidden: true }, row("RF centre", input("rf_center_mhz", { step: "0.001", label: "RF centre" }), { unit: "MHz",
      note: "Empty: oeHoe picks it.", tip: "The centre of the radio that channels A to D and F share." })));
  return box;
}

// The buttons are made once and then only switched on or off: leaving a changed field fires "change" on the
// mousedown of a button, and a button made anew at that moment would lose the click.
function saveBar() {
  return h("div", { class: "save-bar", id: "savebar" },
    h("div", { class: "what", id: "savebar-text", role: "status" }),
    h("div", { class: "actions" },
      h("button", { type: "button", class: "button light", id: "savebar-undo",
        onclick: () => { sview.undo = true; loadSettings(); } }, "Undo"),
      h("button", { type: "submit", class: "button", id: "savebar-save" }, "Save and restart"),
      h("button", { type: "button", class: "button light", id: "savebar-cancel", hidden: true,
        onclick: () => { sview.confirm = false; updateSaveBar(); } }, "Cancel"),
      h("button", { type: "button", class: "button", id: "savebar-restore", hidden: true,
        onclick: () => saveSettings(true) }, "Restore and restart")));
}

function updateSaveBar() {
  const bar = $("#savebar");
  if (!bar) return;
  sview.dirty = formState() !== sview.baseline;
  const [undo, save, cancel, restore] = ["undo", "save", "cancel", "restore"].map((n) => $("#savebar-" + n));
  undo.hidden = save.hidden = sview.confirm;
  cancel.hidden = restore.hidden = !sview.confirm;
  undo.disabled = sview.busy || !sview.dirty;
  save.disabled = sview.busy || !(sview.dirty || settingsRefused()); // what this page shows can be right where the file is not
  if (!sview.dirty && !settingsRefused()) sview.failed = sview.errors = null;
  const [tone, strong, rest] = saveBarText();
  bar.classList.toggle("dirty", sview.dirty);
  bar.classList.toggle("refused", tone === "bad");
  const shown = JSON.stringify([tone, strong, rest]);
  if (shown === sview.shown) return; // drawn anew only when it says something else: a screen reader reads it aloud
  sview.shown = shown;
  $("#savebar-text").replaceChildren(...(tone ? [icon(tone), " "] : []), h("b", null, strong), rest);
}

// What the save bar says: [the tone of its sign or null, the words that stand out, the rest]. The first that holds.
function saveBarText() {
  if (sview.confirm) return ["warn", "Restore OpenHop's own radios?", " oeHoe stops using the hardware."];
  if (sview.busy) return [null, "Saving…", " Then oeHoe restarts."];
  if (sview.note) return ["warn", "", sview.note]; // about the last click: until the next one
  if (sview.errors) return ["bad", "Not saved: ", sview.errors.join(" ")];
  if (sview.failed) return ["bad", "Not saved: ", sview.failed];
  if (sview.dirty) return [null, "Changes not saved yet", " · saving restarts oeHoe (about 15 s)"];
  if (settingsRefused()) {
    return ["bad", "oeHoe cannot use the saved settings: ", (page.runtime.error || "see Overview") + ". Put it right here " +
      "if it is on this page, then choose Save and restart: that writes all settings anew. A setting that is not on this " +
      "page: in OpenHop, Plugins, Config at oeHoe."];
  }
  const last = sview.result;
  if (last && (last.stays ? !startedSinceSave() : Date.now() - last.at < 20000)) return [last.tone, "", last.text];
  return [null, "No changes", " · settings as saved"];
}

// ---------------------------------------------------------------- the channels of the board

// Start values for a channel that is switched on for the first time: only until OpenHop sets the radio. The
// first OpenHop preset that fits the region, the board and the receiver.
function startValues(receiver) {
  const f = form();
  const code = f.region.value;
  const r = regionByCode(code) || {};
  const range = (boardById(f.board.value) || {}).frequency_range_hz || null;
  const [lo, hi] = txLimits();
  const bws = bandwidthsOf(receiver);
  // the whole channel within the region and within the band of the board
  const fits = (fr, bw) => (!lo || !hi || (fr - bw / 2 >= lo && fr + bw / 2 <= hi)) &&
    (!range || (fr - bw / 2 >= range[0] && fr + bw / 2 <= range[1]));
  for (const p of presets || []) {
    const fr = Math.round(parseFloat(p.frequency) * 1e6);
    const bw = Math.round(parseFloat(p.bandwidth) * 1000);
    if (bws.includes(bw) && fits(fr, bw)) {
      return { frequency: fr, bandwidth: bw, spreading_factor: parseInt(p.spreading_factor, 10), coding_rate: parseInt(p.coding_rate, 10), tx_power: 14 };
    }
  }
  const narrow = receiver === "sx1261" || receiver === "radio_b" || (!(receiver in BANDWIDTHS) && bws.includes(62500));
  const bw = narrow ? 62500 : receiver === "lora_std" ? 250000 : 125000;
  let fr = (code !== "CUSTOM" && r.default_center_hz) || (lo && hi ? Math.round((lo + hi) / 2) : null) || (range ? Math.round((range[0] + range[1]) / 2) : 869525000);
  if (range && !fits(fr, bw)) fr = Math.round((range[0] + range[1]) / 2); // the band of the board comes first
  if (lo && hi && (fr < lo || fr > hi)) { // and then the limits: the middle of what they leave of that band
    const from = Math.max(lo, range ? range[0] + bw / 2 : lo), to = Math.min(hi, range ? range[1] - bw / 2 : hi);
    if (from <= to) fr = Math.round((from + to) / 2);
  }
  return { frequency: fr, bandwidth: bw, spreading_factor: receiver === "lora_std" ? 11 : 8, coding_rate: narrow ? 8 : 5, tx_power: 14 };
}

function startFits(m) {
  const range = (boardById(form().board.value) || {}).frequency_range_hz || null;
  const [lo, hi] = txLimits();
  return bandwidthsOf(m.receiver).includes(m.bandwidth) && isNum(m.frequency) &&
    (!range || (m.frequency - m.bandwidth / 2 >= range[0] && m.frequency + m.bandwidth / 2 <= range[1])) &&
    (!lo || !hi || (m.frequency >= lo && m.frequency <= hi));
}

// The TX limits in Hz of the region in the form, those typed for CUSTOM included; 0 when there is none.
function txLimits() {
  const f = form();
  const r = regionByCode(f.region.value) || {};
  return f.region.value === "CUSTOM" ? [f.custom_min, f.custom_max].map((node) => Math.round(Number(node.value) * 1e6) || 0)
    : [r.tx_freq_min_hz || 0, r.tx_freq_max_hz || 0];
}

function freePort(except) {
  const used = $$("#slots input[name=port]").filter((i) => i !== except && i.value !== "").map((i) => Number(i.value))
    .concat(unplacedModems.map((m) => Number(m.port)));
  const apiPort = Number(form().api_port.value || 5065);
  let port = 5055;
  while (used.includes(port) || port === apiPort) port++;
  return port;
}

const slotList = () => $$("#slots tbody tr.slot");
const slotOn = (tr) => tr.querySelector("input[name=enabled]").checked;
const slotNew = (tr) => Number(tr.dataset.order) >= NEW_PLACE;
// The channels that are on, for a message: "E", and a kept modem without a channel by its name.
const namesOn = () => slotList().filter(slotOn).map((tr) => tr.dataset.channel)
  .concat(unplacedModems.filter((m) => m.enabled !== false).map((m) => m.id));

function slotRows(slot, m, host, order, side) {
  // the saved values of the channel, without its token: that stays in its own field only (readSettings reads it there)
  const extra = m ? JSON.stringify(Object.assign({}, m, { token: undefined })) : "";
  const tr = h("tr", { class: "slot", dataset: { order: String(order), channel: slot.channel, receiver: slot.receiver, extra } });
  const on = toggle("enabled", "Channel " + slot.channel + " on");
  on.checked = !!m && m.enabled !== false;
  const id = input("id", { type: "text", placeholder: "–", label: "Name in OpenHop", value: m ? m.id || "" : "" });
  const port = input("port", { placeholder: "–", label: "Port", value: m && m.port ? m.port : "" });
  const address = h("td", "mono");
  const live = (rtNow().modems || []).find((x) => m && x.id === m.id);
  const showAddress = () => {
    tr.classList.toggle("unused", !slotInUse(tr)); // on a phone such a channel shows its switch only
    address.replaceChildren(on.checked && port.value ? host + ":" + port.value : h("span", "t-muted", "–"));
    if (on.checked && live && live.refused) address.append(h("div", "small t-bad", refusedText(live)));
  };
  const filled = new Map(); // what was filled in here for a channel that is switched on for the first time
  const fill = (node, value) => { if (!node.value) { node.value = value; filled.set(node, node.value); } };
  on.addEventListener("change", () => {
    if (on.checked && modemsOn() > maxActive()) {
      on.checked = false;
      sview.note = "Channel " + slot.channel + " stays off: at most " + maxActive() + " channels at a time, and " +
        namesOn().join(" and ") + " are on. Switch one of them off first.";
      return; // the save bar, always in view, says it
    }
    if (on.checked) {
      const ids = $$("#slots input[name=id]").map((i) => i.value).concat(unplacedModems.map((x) => x.id));
      let name = "oeHoe-" + slot.channel.toLowerCase();
      while (ids.includes(name)) name += "x";
      fill(id, name);
      fill(port, freePort(port));
      if (!tr.dataset.extra) tr.dataset.extra = JSON.stringify(Object.assign({ cad: true }, startValues(slot.receiver)));
    } else if (slotNew(tr)) { // only tried, never saved: as if it was never on
      tr.dataset.extra = "";
      for (const [node, value] of filled) if (node.value === value) node.value = "";
      filled.clear();
    }
    showAddress();
  });
  port.addEventListener("input", showAddress);
  const more = h("button", { type: "button", class: "button light small" }, "More");
  tr.append(h("td", null, h("span", "letter", slot.channel)),
    h("td", null, h("span", "receiver", slot.label ? upFirst(slot.label) : receiverText(slot.receiver, side)),
      h("span", "small caps", capsText(slot.receiver))),
    h("td", null, on), h("td", { dataset: { label: "Name in OpenHop" } }, id), h("td", { dataset: { label: "Port" } }, port),
    address, h("td", null, more));
  showAddress();

  const adv = h("tr", { class: "detail", hidden: true });
  const cad = toggle("cad", "Check before sending");
  cad.checked = !m || m.cad === undefined || asSwitch(m.cad); // as oeHoe reads it: what is empty, 0 or null is off
  adv.append(h("td", { colspan: 7 }, h("div", "detail-fields",
    row("Check before sending (CAD)", cad, { tip: "Before each packet OpenHop asks whether the channel is free. oeHoe then listens " +
      "briefly for a LoRa signal (CAD), and OpenHop waits when there is one. Off: OpenHop sends without asking." }),
    row("Energy threshold", input("energy_threshold", { placeholder: "off", label: "Energy threshold", value: m ? m.energy_threshold : undefined }), { unit: "dBm", note: "Empty: off." }),
    row("RSSI correction", input("rssi_offset_db", { step: "0.1", placeholder: "board", label: "RSSI correction", value: m ? m.rssi_offset_db : undefined }), { unit: "dB", note: "Empty: the value of the board." }),
    row("Token", input("token", { type: "password", placeholder: "none", label: "Token", value: m ? m.token : undefined }), { note: "Only if OpenHop runs on another computer." }))));
  more.addEventListener("click", () => { adv.hidden = !adv.hidden; more.textContent = adv.hidden ? "More" : "Less"; });
  return [tr, adv];
}

// cfg: {board, listen, modems}; places: the place of each of those modems in config.json (NEW_PLACE and up: not in it).
function renderSlots(cfg, places) {
  const slots = boardSlots(cfg.board);
  const taken = new Map();
  const rest = [];
  for (const m of cfg.modems) {
    const letter = String(m.channel || "").toUpperCase();
    const slot = slots.find((s) => s.channel === letter && s.receiver === m.receiver);
    if (slot && !taken.has(letter)) taken.set(letter, m); else rest.push(m);
  }
  unplacedModems = [];
  foreignModems = [];
  for (const m of rest) {
    const slot = slots.find((s) => s.receiver === m.receiver && !taken.has(s.channel));
    if (slot) taken.set(slot.channel, m);
    else if (boardAccepts(cfg.board, m.receiver)) unplacedModems.push(m);
    else foreignModems.push(m);
  }
  const host = modemHost(cfg);
  modemPlace = places;
  $("#slots tbody").replaceChildren(...slots.flatMap((slot, i) => {
    const m = taken.get(slot.channel);
    return slotRows(slot, m, host, m ? places.get(m) : NEW_PLACE + i, sideRadioOf(cfg.board));
  }));
  showOtherModems();
  $("#modem-limit").textContent = "At most " + maxActive() + " channels at a time: OpenHop repeats between at most " + maxActive() + " radios.";
  $("#every-channel").textContent = everyChannelText(cfg.board);
  $("#every-channel").hidden = !$("#every-channel").textContent;
  const rules = planRules(rtNow());
  const box = $("#plan-rules");
  box.replaceChildren();
  if (rules.length) {
    box.append(h("details", null, h("summary", { class: "link" }, "How the channels fit together"), h("ul", "rule-list", rules.map((t) => h("li", null, t))),
      h("p", "hint", tabLink("radios", "The frequency plan on Radios"))));
  }
  const tx = boardBackend(cfg.board) === "sx1302" ? caps().tx : null;
  $("#tx-caps").textContent = tx ? "All channels transmit through the SX1302: SF" + tx.sf[0] + "–" + tx.sf[1] + ", at 62.5 kHz SF" + tx.sf_62k5[0] + "–" + tx.sf_62k5[1]
    + " for now. A channel at 62.5 kHz with a higher SF receives, and does not transmit." : "";
  $("#tx-caps").hidden = !tx;
  fillChannelE({ board: cfg.board, backend: { options: { channel_e: ownChoice.channel_e } } });
  updateHowto();
}

// What the side radio does while channel E is off (backend.options.channel_e): only on a board with an SX1302 and a side
// radio. A mirror receives channel G, so a board without that channel does not offer it.
const offersChannelE = (boardId) => !!caps().channel_e && boardBackend(boardId) === "sx1302" && boardSlots(boardId).some((s) => s.receiver === "sx1261");
const channelEModes = (boardId) => caps().channel_e.modes.filter((m) => m !== "mirror" || boardSlots(boardId).some((s) => s.receiver === "radio_b"));
const channelEDefault = (boardId) => (channelEModes(boardId).includes(caps().channel_e.default) ? caps().channel_e.default : "standby");
function fillChannelE(cfg) {
  const here = offersChannelE(cfg.board);
  $("#set-channel-e").hidden = !here;
  if (!here) return;
  const modes = channelEModes(cfg.board);
  const wanted = ((cfg.backend || {}).options || {}).channel_e || channelEDefault(cfg.board);
  const box = form().channel_e;
  box.replaceChildren(...modes.map((m) => h("option", { value: m }, CHANNEL_E[m] || m)));
  box.value = modes.includes(wanted) ? wanted : "standby";
  updateChannelE();
}

function updateChannelE() {
  if ($("#set-channel-e").hidden) return;
  const on = (receiver) => $$("#slots tbody tr.slot").some((tr) => tr.dataset.receiver === receiver && tr.querySelector("input[name=enabled]").checked);
  $("#channel-e-note").textContent = on("sx1261") ? "Channel E is on now, and receives its own channel."
    : { mirror: on("radio_b") ? "Receives channel G too, and takes the stronger of two packets at once." : "A mirror needs channel G. Until that is on, channel E waits.",
      spectrum: "Measures the level across the band, for the chart on Radios.", standby: "Only does the check before a packet." }[form().channel_e.value] || "";
}

// The modems in config.json that the table cannot show: kept as they are, or left out when saving because the
// board does not have their receiver (oeHoe would refuse the whole config.json).
function showOtherModems() {
  const side = sideRadioOf(form().board.value);
  const name = (m) => (m.id || "?") + " (" + receiverText(m.receiver, side) + (m.enabled !== false ? ", on" : "") + ")";
  const lines = [];
  if (unplacedModems.length) lines.push("Kept, but no channel for it on this board: " + unplacedModems.map(name).join(", ") + ".");
  if (foreignModems.length) lines.push("Left out when saving, because this board has no receiver for it: " + foreignModems.map(name).join(", ") + ".");
  const box = $("#other-modems");
  box.textContent = lines.join(" ");
  box.hidden = !lines.length;
}

function updateHowto() {
  const mode = form().openhop_config.value;
  $("#openhop-howto").textContent = mode === "auto"
    ? "oeHoe adds these radios to OpenHop under these names; renaming one here renames it there (OpenHop restarts)."
    : mode === "restore" ? "OpenHop gets its own radios back, and these channels are not used any more."
      : "Add a radio of type modem_tcp in OpenHop for each channel that is on, with the address shown.";
}

// A board that only receives: "Receive only" stays on, and the TX power is not used.
function applyBoardTx(boardId, cfg) {
  const f = form();
  const only = boardReceivesOnly(boardId);
  f.receive_only.disabled = only;
  f.receive_only.checked = only || !!(cfg || {}).receive_only;
  const b = boardById(boardId) || {};
  const powers = b.tx_powers_dbm || [];
  $("#power-table").textContent = only ? "This board only receives with oeHoe for now: transmitting is not built for it yet."
    : powers.length ? "This board sends " + powerSteps(powers) + " dBm" + (b.tx_power_note ? " (" + b.tx_power_note + ")" : "") + "." : "";
  $("#power-table").hidden = !$("#power-table").textContent;
  const centre = boardBackend(boardId) === "sx1302"; // the RF centre is that of an SX1302
  $("#rf-centre-row").hidden = !centre;
  $("#advanced-sub").textContent = "queue, sensors, ports" + (centre ? ", RF centre" : "");
}

function setVal(name, value, fallback) {
  const node = form().elements[name];
  node.value = value === undefined || value === null ? "" : value;
  if (fallback !== undefined) node.placeholder = fallback;
}

// The regions that oeHoe takes for a board: only those of the board, and CUSTOM unless the board names its regions without it.
function regionsOf(boardId) {
  const board = boardById(boardId);
  const all = (rtNow().regions || []).map((r) => r.code).filter((c) => c !== "CUSTOM");
  const custom = board && board.custom_region === false ? [] : ["CUSTOM"];
  return [...new Set([...(board && board.regions && board.regions.length ? board.regions : all), ...custom])];
}

// The region in config.json as oeHoe reads it: without one, the region of the board.
const savedRegion = () => String(page.settings.region || (boardById(page.settings.board) || {}).default_region || "EU868")
  .trim().toUpperCase();

// The region to show for a board: the one the user chose, if the board has it; else the saved one, on its own board also
// when that board cannot use it; else the region the board is made for.
function regionFor(boardId) {
  const codes = regionsOf(boardId);
  if (codes.includes(ownChoice.region)) return ownChoice.region;
  if (boardId === page.settings.board || codes.includes(savedRegion())) return savedRegion();
  return (boardById(boardId) || {}).default_region || codes[0];
}

function fillRegions(boardId, selected) {
  const sel = $("#region");
  const codes = regionsOf(boardId);
  const option = (c, more) => h("option", { value: c }, ((regionByCode(c) || {}).display_name || c) + more);
  sel.replaceChildren(...codes.map((c) => option(c, "")));
  // A saved region that this board cannot use stays on the screen, marked as wrong: it is why oeHoe does not start.
  if (!codes.includes(selected)) sel.append(option(selected, " – not for this board"));
  sel.value = selected;
  updateRegionInfo();
}

function updateRegionInfo() {
  const code = $("#region").value;
  const r = regionByCode(code) || {};
  const boardId = ($("#board") || {}).value;
  const wrong = !regionsOf(boardId).includes(code);
  // the band of the board, where it is narrower than the region: a channel must lie within it
  const rng = (boardById(boardId) || {}).frequency_range_hz;
  const own = Array.isArray(rng) && rng.length === 2 && r.tx_freq_min_hz && (rng[0] > r.tx_freq_min_hz || rng[1] < r.tx_freq_max_hz)
    ? "; channels on this board: " + (rng[0] / 1e6).toFixed(1) + "–" + (rng[1] / 1e6).toFixed(1) + " MHz" : "";
  $("#custom-bounds").hidden = code !== "CUSTOM";
  $("#region-info").classList.toggle("t-bad", wrong);
  $("#region-info").textContent = wrong ? "oeHoe does not start with this region on this board: choose another one."
    : code === "CUSTOM" ? "Your own TX frequency limits."
      : (r.description || "") + (r.tx_freq_min_mhz ? " (TX " + r.tx_freq_min_mhz + "–" + r.tx_freq_max_mhz + " MHz)" : "") + own;
}

// Whether oeHoe has this board: one of its list, the one it runs with, or a file of the user's own.
const boardKnown = (id) => !!boardById(id) || !!thisBoard(id).id || /\.ya?ml$/.test(id || "");

function boardInfoText(boardId) {
  if (!boardKnown(boardId)) return "oeHoe does not have this board: choose another one.";
  const b = boardById(boardId) || thisBoard(boardId);
  const bi = rtNow().board_info || {};
  if (bi.id !== boardId) return "Applies after saving.";
  return [b.concentrator ? b.concentrator + (b.side_radio ? " + " + b.side_radio : "") : null,
    (bi.sensors || []).length ? "sensors: " + bi.sensors.map((s) => s.label).join(", ") : null].filter(Boolean).join(" · ");
}

function fillSettings(cfg) {
  const f = form();
  const board = $("#board");
  const boards = rtNow().boards || [];
  board.replaceChildren(...boards.map((b) => h("option", { value: b.id }, b.name)));
  if (!boards.find((b) => b.id === cfg.board)) board.append(h("option", { value: cfg.board }, cfg.board));
  board.value = cfg.board;
  const options = (cfg.backend || {}).options || {};
  ownChoice = { region: null, receive_only: !!cfg.receive_only, channel_e: options.channel_e };
  board.onchange = () => showBoard(board.value, readChannels() // and the others, back in the table on a board with their receiver
    .concat(unplacedModems.concat(foreignModems).map((m) => [modemPlace.get(m), m])));
  $("#region").onchange = () => { ownChoice.region = $("#region").value; updateRegionInfo(); };
  f.receive_only.onchange = () => { ownChoice.receive_only = f.receive_only.checked; };
  f.channel_e.onchange = () => { ownChoice.channel_e = f.channel_e.value; };
  setVal("custom_min", options.region_tx_freq_min ? options.region_tx_freq_min / 1e6 : "");
  setVal("custom_max", options.region_tx_freq_max ? options.region_tx_freq_max / 1e6 : "");
  f.sensors.checked = !cfg.sensors || cfg.sensors.enabled === undefined || asSwitch(cfg.sensors.enabled); // as oeHoe reads it
  f.openhop_config.value = (cfg.plugin || {}).openhop_config || "auto";
  f.openhop_config.onchange = updateHowto;
  f.gps.checked = cfg.gps !== false;
  f.frame_log.checked = !!cfg.frame_log && cfg.frame_log.enabled === true; // only true switches the frame log on
  $("#frame-log-path").textContent = "File: " + ((cfg.frame_log && cfg.frame_log.path) || "frames.csv") + " in the data folder of the plugin.";
  showFrameLogState(rtNow());
  const tx = cfg.tx || {};
  setVal("tx_queue_size", tx.queue_size, "15");
  setVal("tx_ttl_s", tx.ttl_s, "60");
  setVal("tx_max_retries", tx.max_retries, "2");
  setVal("tx_deadline_s", tx.deadline_s, "9");
  setVal("sensor_interval", (cfg.sensors || {}).poll_interval_s, "30");
  setVal("api_port", (cfg.api || {}).port, "5065");
  setVal("rf_center_mhz", options.rf_center_hz ? options.rf_center_hz / 1e6 : "", "automatic");
  const modems = Array.isArray(cfg.modems) ? cfg.modems.filter((m) => m && typeof m === "object") : [];
  showBoard(cfg.board, modems.map((m, i) => [i, m]));
}

// The part of the form that follows from the board, with these modems: [place in config.json, modem]. Back on a board the
// form is as it was there: what the user chose is kept (ownChoice), what another board needs instead is not.
function showBoard(boardId, modems) {
  const b = boardById(boardId);
  $("#board-info").classList.toggle("t-bad", !boardKnown(boardId));
  $("#board-info").textContent = boardInfoText(boardId);
  $("#gps-row").hidden = !(b && b.gps);
  fillRegions(boardId, regionFor(boardId));
  applyBoardTx(boardId, ownChoice);
  modems.sort((x, y) => x[0] - y[0]);
  renderSlots({ board: boardId, listen: page.settings.listen, modems: modems.map(([, m]) => m) },
    new Map(modems.map(([place, m]) => [m, place])));
}

function numberOrDelete(obj, key, raw) {
  if (raw === "" || raw === undefined) delete obj[key];
  else obj[key] = Number(raw);
}

// The form as config.json. raw: with the start values of the channels as they were, also those that do not fit (see below).
function readSettings(raw) {
  const f = form();
  const cfg = JSON.parse(JSON.stringify(page.settings || {}));
  delete cfg.board_request; // a change that applies at once, not a setting (written by the part "Applies at once")
  delete cfg.frame_log_download; // a download that was asked for, not a setting
  cfg.board = f.board.value;
  cfg.region = f.region.value;
  delete cfg.antenna_gain_dbi; // no power limit any more, so no antenna gain
  cfg.sensors = Object.assign({}, cfg.sensors, { enabled: f.sensors.checked });
  numberOrDelete(cfg.sensors, "poll_interval_s", f.sensor_interval.value);
  cfg.plugin = Object.assign({}, cfg.plugin, { openhop_config: f.openhop_config.value });
  delete cfg.duty_cycle; // the duty cycle is set in OpenHop
  cfg.tx = Object.assign({}, cfg.tx);
  numberOrDelete(cfg.tx, "queue_size", f.tx_queue_size.value);
  numberOrDelete(cfg.tx, "ttl_s", f.tx_ttl_s.value);
  numberOrDelete(cfg.tx, "max_retries", f.tx_max_retries.value);
  numberOrDelete(cfg.tx, "deadline_s", f.tx_deadline_s.value);
  cfg.api = Object.assign({}, cfg.api);
  numberOrDelete(cfg.api, "port", f.api_port.value);
  // The backend of the chosen board (a board without an SX1302 has a backend of its own); "sim" stays.
  cfg.backend = Object.assign({}, cfg.backend);
  if (cfg.backend.type !== "sim") cfg.backend.type = boardBackend(cfg.board);
  const o = (cfg.backend.options = Object.assign({}, cfg.backend.options));
  delete o.cad_reset_after_tx; // a trial option of earlier versions, gone
  if (f.receive_only.checked || boardReceivesOnly(cfg.board)) cfg.receive_only = true; else delete cfg.receive_only;
  if (f.gps.checked) delete cfg.gps; else cfg.gps = false;
  cfg.frame_log = Object.assign({}, cfg.frame_log, { enabled: f.frame_log.checked });
  const mhz = (v) => (v === "" ? undefined : Math.round(Number(v) * 1e6));
  if (cfg.region === "CUSTOM" && f.custom_min.value !== "" && f.custom_max.value !== "") {
    o.region_tx_freq_min = mhz(f.custom_min.value);
    o.region_tx_freq_max = mhz(f.custom_max.value);
  } else {
    delete o.region_tx_freq_min;
    delete o.region_tx_freq_max;
  }
  if (f.rf_center_mhz.value !== "" && boardBackend(cfg.board) === "sx1302") o.rf_center_hz = mhz(f.rf_center_mhz.value); else delete o.rf_center_hz;
  if (offersChannelE(cfg.board) && f.channel_e.value !== channelEDefault(cfg.board)) o.channel_e = f.channel_e.value;
  else if (caps().channel_e) delete o.channel_e; // the default, or a board that has nothing to choose here
  const entries = readChannels();
  // Start values only matter until OpenHop sets the radio; keep them within the board and the region.
  if (!raw) for (const [, m] of entries) if (!startFits(m)) Object.assign(m, startValues(m.receiver));
  // Configured channels keep their order; channels switched on now come after them.
  cfg.modems = entries.sort((a, b) => a[0] - b[0]).map((e) => e[1]);
  for (const m of unplacedModems) cfg.modems.push(m);
  return cfg;
}

// The channels in the table that are set up: [place in config.json, modem]. Not one that was never configured and is off.
const slotInUse = (tr) => !!tr.dataset.extra || slotOn(tr);
function readChannels() {
  return slotList().filter(slotInUse).map((tr) => {
    const on = slotOn(tr);
    const m = Object.assign({}, tr.dataset.extra ? JSON.parse(tr.dataset.extra) : startValues(tr.dataset.receiver));
    m.channel = tr.dataset.channel;
    m.receiver = tr.dataset.receiver;
    delete m.rx_boost; // set in OpenHop; 'board default' there is the board profile's value
    m.id = tr.querySelector("input[name=id]").value.trim();
    const port = tr.querySelector("input[name=port]").value;
    m.port = port === "" ? undefined : Number(port);
    if (on) delete m.enabled; else m.enabled = false;
    for (const i of tr.nextElementSibling.querySelectorAll("input, select")) {
      if (i.name === "cad") m.cad = i.checked;
      else if (i.name === "token") { if (i.value.trim() === "") delete m.token; else m.token = i.value.trim(); }
      else numberOrDelete(m, i.name, i.value);
    }
    return [Number(tr.dataset.order), m];
  });
}

// The form in one text, to see whether something was changed; the same whatever the order of the keys. A text in a number
// field, that the browser gives as empty, is a change too. more: modems that are in config.json and not in the form.
function formState(more) {
  const sorted = (v) => (Array.isArray(v) ? v.map(sorted) : v && typeof v === "object"
    ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, sorted(v[k])])) : v);
  const cfg = readSettings(true);
  cfg.modems = cfg.modems.concat(more || []);
  const noNumber = $$("input[type=number]", form()).some((i) => i.validity && i.validity.badInput);
  return JSON.stringify(sorted(cfg)) + (noNumber ? " no number" : "");
}

// ---------------------------------------------------------------- what is wrong in the form

// Why a number field cannot be saved, or null. Empty is fine: oeHoe then uses its own value.
function numberProblem(node) {
  if (node.validity && node.validity.badInput) return "not a number"; // the browser gives such a text as empty
  if (node.value === "") return null;
  const n = Number(node.value);
  const { min, max, whole } = limitsOf(node.name);
  const say = (v) => String(v).replace("-", "−");
  if (!Number.isFinite(n)) return "not a number";
  if (isNum(min) && isNum(max) && (n < min || n > max)) return "from " + say(min) + " to " + say(max);
  if (isNum(min) && n < min) return "at least " + say(min);
  return whole && !Number.isInteger(n) ? "a whole number" : null;
}

// Why oeHoe would refuse this RF centre (Hz), or null: too far from a channel of A to D and F, or too close to E or G. What
// counts is the frequency a channel has now (OpenHop sets it), and of a channel that was never saved its start value. Of any
// other channel that is on it is not known here.
function centreProblem(cfg, centre) {
  const { shared_radio: shared, rf_center: side } = caps();
  if (!shared || !side) return null;
  const mhz = (hz) => +(hz / 1e6).toFixed(4) + " MHz";
  const range = (boardById(cfg.board) || {}).frequency_range_hz;
  const reach = Math.max(...Object.values(shared.max_offset_hz));
  if (range && (centre < range[0] - reach || centre > range[1] + reach)) {
    return "in the band of this board, " + mhz(range[0]) + " to " + mhz(range[1]);
  }
  const live = (rtNow().board_info || {}).id === cfg.board ? (page.runtime || {}).modems || [] : [];
  for (const tr of slotList().filter(slotOn)) {
    const { channel, receiver } = tr.dataset;
    const now = live.find((m) => m.channel === channel && m.receiver === receiver);
    const start = slotNew(tr) && tr.dataset.extra ? JSON.parse(tr.dataset.extra) : {};
    const [hz, bw] = now ? [now.frequency_hz, now.bandwidth_hz] : [start.frequency, start.bandwidth];
    if (!isNum(hz)) continue;
    const most = shared.max_offset_hz[bw], away = Math.abs(centre - hz);
    const where = "channel " + channel + " (" + mhz(hz) + ")";
    if (shared.receivers.includes(receiver) && isNum(most) && away > most) return "at most " + most / 1000 + " kHz from " + where;
    if (side.keep_away_from.includes(receiver) && away < side.min_distance_hz) {
      return "at least " + side.min_distance_hz / 1000 + " kHz from " + where;
    }
  }
  return null;
}

// What oeHoe would refuse, or what would keep it from working: [{node, short, text}], in the order of the page. short comes next
// to the field (node), text in the save bar. oeHoe checks it once more itself (oehoe/core/config.py): it has the last word.
function problemsOf(cfg) {
  const f = form();
  const out = [];
  const add = (node, name, short, text) => out.push({ node, short, text: text || name + ": " + short + "." });
  const nameOf = (node) => { // as it stands on the page; in the table of the channels as the screen reader says it
    const field = node.closest(".field");
    return field ? field.querySelector(".name span").textContent : node.getAttribute("aria-label");
  };
  const numbers = (root, where) => {
    for (const node of $$("input[type=number]", root)) {
      const short = node.closest("#rf-centre-row[hidden]") ? null : numberProblem(node); // hidden: not saved for this board
      if (short) add(node, where + nameOf(node), short);
    }
  };
  if (!boardKnown(cfg.board)) add(f.board, "Board", null, "Board: oeHoe does not have this board. Choose another one.");
  if (!regionsOf(cfg.board).includes(cfg.region)) {
    add(f.region, "Region", null, "Region: " + cfg.region + " is not for this board. Choose another one.");
  }
  if (cfg.region === "CUSTOM") {
    const bounds = [f.custom_min, f.custom_max];
    for (const node of bounds) if (node.value === "") add(node, nameOf(node), "fill in a frequency");
    numbers($("#custom-bounds"), "");
    const [lo, hi] = txLimits();
    if (!out.length && lo >= hi) add(f.custom_max, nameOf(f.custom_max), "higher than the lowest one");
    const outside = out.length ? null : cfg.modems.find((m) => m.enabled !== false && !startFits(m));
    const which = outside ? "channel " + (outside.channel || outside.id) + " does not fit between " : "";
    if (outside) add(f.custom_max, "", which + "these", "Custom region: " + which + "the lowest and the highest TX frequency.");
  }
  const ids = new Set(unplacedModems.map((m) => m.id));
  const ports = new Map(unplacedModems.map((m) => [m.port, m.id]));
  const apiPort = (cfg.api || {}).enabled === false ? null : (cfg.api || {}).port || 5065; // the port of oeHoe's own HTTP server
  for (const tr of slotList().filter(slotInUse)) {
    const [id, port] = ["id", "port"].map((name) => tr.querySelector("input[name=" + name + "]"));
    const own = id.value.trim(), nr = Number(port.value);
    const name = "Channel " + tr.dataset.channel + (own ? " (" + own + ")" : "");
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(own)) {
      add(id, name, "letters, digits, '.', '_' or '-'", name + ": use letters, digits, '.', '_' or '-' in the name.");
    } else if (ids.has(own)) add(id, name, "already used", name + ": the name is already used.");
    ids.add(own);
    const before = out.length;
    numbers(tr, name + ", ");
    if (port.value === "" && out.length === before) add(port, name + ", port", "from 1 to 65535");
    else if (ports.has(nr)) add(port, name, "used twice", name + ": port " + nr + " is also used by " + ports.get(nr) + ".");
    else if (nr === apiPort) add(port, name, "oeHoe's HTTP port", name + ": port " + nr + " is oeHoe's HTTP port.");
    ports.set(nr, name);
    // What is under "More" counts for a channel that is on: of one that is off oeHoe reads the name and the port only,
    // and an old value there must not stand in the way of saving something else.
    if (slotOn(tr)) numbers(tr.nextElementSibling, name + ", ");
  }
  const active = cfg.modems.filter((m) => m.enabled !== false);
  if (!active.length) add(null, "", null, "Switch at least one channel on.");
  // a board that puts one receiver first uses it first: the others are for a second channel
  const first = boardFirstReceiver(cfg.board);
  if (first && active.length && !active.some((m) => m.receiver === first)) {
    const slot = boardSlots(cfg.board).find((s) => s.receiver === first) || {};
    add(null, "", null, "Channel " + (active[0].channel || "?") + " is for a second channel: switch on channel " +
      (slot.channel || "?") + " first.");
  }
  if (active.length > maxActive()) {
    add(null, "", null, active.length + " channels are on; at most " + maxActive() + " at a time.");
  }
  if (!f.openhop_config.value) add(f.openhop_config, "Radios in OpenHop", "choose one");
  numbers($("#set-advanced"), "");
  const centre = ((cfg.backend || {}).options || {}).rf_center_hz;
  const why = centre && !out.some((p) => p.node === f.rf_center_mhz) ? centreProblem(cfg, centre) : null;
  if (why) add(f.rf_center_mhz, "RF centre", why);
  return out;
}

// Marks the fields that are wrong and says next to each what it may be. all: every one of them; else only those that were
// marked already, so that nobody is corrected while he is still typing.
function showProblems(problems, all) {
  const f = form();
  const marked = new Set($$("[aria-invalid]", f));
  for (const node of marked) { node.classList.remove("error"); node.removeAttribute("aria-invalid"); }
  for (const text of $$(".field-error", f)) text.remove();
  for (const { node, short } of problems) {
    if (!node || !(all || marked.has(node))) continue;
    node.classList.add("error");
    node.setAttribute("aria-invalid", "true");
    const controls = node.closest(".controls");
    if (!short) continue; // said under the field already
    if (controls) controls.prepend(h("span", "now t-bad field-error", short));
    else node.after(h("span", "small t-bad field-error", short)); // in the table
  }
}

// To the first field that is wrong; what is folded away around it opens.
function goToProblem(problems) {
  const { node } = problems.find((p) => p.node) || {};
  if (!node) return;
  const folded = node.closest("details"), detail = node.closest("tr.detail");
  if (folded) folded.open = true;
  if (detail && detail.hidden) $("button", detail.previousElementSibling).click(); // More
  node.focus({ preventScroll: true });
  node.scrollIntoView({ behavior: motion.wanted() ? "smooth" : "auto", block: "center" });
}

// ---------------------------------------------------------------- saving

async function saveSettings(confirmed) {
  if (sview.busy) return; // a second click: the first one is still being saved
  const cfg = readSettings();
  const problems = problemsOf(cfg);
  sview.note = null;
  sview.errors = problems.length ? problems.map((p) => p.text) : null; // shown in the save bar, which stays in view
  showProblems(problems, true);
  if (sview.errors) { sview.confirm = false; updateSaveBar(); goToProblem(problems); return; }
  if (cfg.plugin.openhop_config === "restore" && !confirmed) { sview.confirm = true; updateSaveBar(); return; }
  const { updated, uptime_s } = page.runtime || {}; // of now: oeHoe may start again, and report, before OpenHop answers
  Object.assign(sview, { confirm: false, failed: null, busy: true });
  const sent = formState(); // a change made while this is on its way is not in it, and stays a change
  updateSaveBar();
  const saved = (tone, text, stays) => {
    page.settings = cfg;
    foreignModems = []; // left out now
    showOtherModems();
    for (const tr of slotList()) { // a channel that was new has its place in config.json now
      const place = cfg.modems.findIndex((m) => m.channel === tr.dataset.channel && m.receiver === tr.dataset.receiver);
      if (place >= 0) tr.dataset.order = String(place);
    }
    modemPlace = new Map(unplacedModems.map((m) => [m, cfg.modems.indexOf(m)]));
    Object.assign(sview, { baseline: sent, before: updated, uptime: uptime_s, result: { at: Date.now(), tone, text, stays } });
  };
  try {
    const answer = await api("/api/plugins/settings", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: ID, config: cfg, restart: true }) });
    if (answer.restarted !== false) saved("good", "Saved. oeHoe restarts (about 15 s).");
    else saved("warn", "Saved. oeHoe is switched off: switch it on in OpenHop, under Plugins, to use these settings.", true);
  } catch (err) { // said in the save bar, which stays in view: no line in the red bar as well
    const why = String(err.message || err);
    const half = why.match(/^config saved but restart failed:? *(.*)$/); // OpenHop wrote them, but could not restart oeHoe
    if (half) saved("warn", "Saved, but oeHoe did not restart (" + half[1] + "). Restart it in OpenHop, under Plugins.", true);
    else sview.failed = why === "not logged in" ? "not logged in to OpenHop. Log in on its dashboard, then save again." : why;
  }
  sview.busy = false;
  updateSaveBar();
}
