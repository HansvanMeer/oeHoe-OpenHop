// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page, tab Charts. Reception: per radio what OpenHop itself only shows for the whole node (the SNR
// and RSSI of received packets, CRC errors next to weak packets), read from OpenHop's own records through its
// API; oeHoe stores nothing for this. Traffic: what went over each channel, which oeHoe itself counts and keeps
// (runtime.json, traffic). Board: the history that the extension of the board keeps itself. Both also over a restart. One measure per chart, never two axes; the colours of the series in a fixed order.
"use strict";

// SNR bands of 2.5 dB from -20 to +10 dB, the same as oeHoe's counters (core/rx_pipeline.py).
const SNR_LOW = -20;
const SNR_HIGH = 10;
const SNR_STEP = 2.5;
const SNR_WEAK = -7.5; // below this, SF7 cannot decode any more
// The lowest SNR at which LoRa still decodes: -7.5 dB at SF7, 2.5 dB lower for each step up of the SF (SF5 to SF12).
// OpenHop keeps no SF per packet, so the SF the channel has now counts for the whole period. A radio that is not one of
// oeHoe's channels now (switched off, but with packets in the period) has no SF here: SF7 then, and the page says so.
const sfKnown = (radio) => { const sf = ((page.runtime.modems || []).find((m) => m.id === radio) || {}).spreading_factor; return isNum(sf) && sf >= 5 && sf <= 12 ? sf : null; };
const sfOf = (radio) => sfKnown(radio) || 7;
const snrLimit = (sf) => SNR_WEAK - 2.5 * (sf - 7);
const limitText = (radio) => "the limit of SF" + sfOf(radio) + (sfKnown(radio) ? ", the SF of this channel" : "; the SF of this radio is not known now");
const SNR_LABELS = ["<" + SNR_LOW]
  .concat(Array.from({ length: (SNR_HIGH - SNR_LOW) / SNR_STEP }, (_, i) => (SNR_LOW + i * SNR_STEP) + ".." + (SNR_LOW + (i + 1) * SNR_STEP)))
  .concat([">=" + SNR_HIGH]);
const BUCKET_S = { 1: 120, 6: 600, 24: 1800 }; // 30, 36 and 48 buckets

const view = { part: "reception", hours: 6, radio: null, period: null, data: null, turn: 0 }; // period: of traffic and board
// What OpenHop gave for a period is drawn again for this long: another radio or another theme does not ask OpenHop for
// all packets of the period once more.
const CHART_DATA_S = 60;
const openCharts = []; // Chart.js instances of the tab, destroyed before drawing again

const snrBand = (snr) => (snr < SNR_LOW ? 0 : snr >= SNR_HIGH ? SNR_LABELS.length - 1 : 1 + Math.floor((snr - SNR_LOW) / SNR_STEP));
// The name of a band on an axis: its lower edge, and "< −20" for all that is below the lowest one.
const lowerEdge = (l) => (l.includes("..") ? l.split("..")[0] : l.replace(">=", "≥ ").replace("<-", "< −"));

async function loadCharts() {
  const box = $("#tab-charts");
  const has = { reception: true, traffic: !!(page.runtime.traffic || {}).file,
    board: !!((page.runtime.board_page || {}).history || []).length };
  if (!has[view.part]) view.part = "reception";
  const bar = h("div", "chart-bar");
  const own = view.part !== "reception";
  const parts = [pageHead("Charts", { reception: "Reception per radio", traffic: "Traffic per channel", board: "History of the board" }[view.part], null,
    h("div", "meta", own ? [h("div", null, "Kept by oeHoe on this node,"), h("div", null, "also over a restart")]
      : [h("div", null, "From OpenHop's own records"), h("div", null, "oeHoe stores nothing for this")])), bar];
  const kinds = Object.keys(has).filter((k) => has[k]);
  if (kinds.length > 1) {
    bar.append(choice(kinds, view.part, (v) => { view.part = v; loadCharts(); },
      { reception: "Reception", traffic: "Traffic", board: (page.runtime.board_page || {}).title || "Board" }));
  }
  const body = h("div");
  parts.push(body);
  for (const c of openCharts.splice(0)) c.destroy();
  box.replaceChildren(...parts);
  const turn = ++view.turn; // a choice made while this one still reads draws; this one then stops
  if (view.part === "board") { drawBoardHistory(bar, body); return; }
  if (view.part === "traffic") {
    try {
      const traffic = await readTraffic();
      if (turn === view.turn) drawTraffic(traffic, bar, body);
      if (turn === view.turn) showError(null, "charts");
    } catch (err) {
      if (turn === view.turn) showError(new Error("Could not read the traffic: " + String(err.message || err)), "charts", loadCharts);
    }
    return;
  }

  bar.append(barItem("Period", choice([1, 6, 24], view.hours, (v) => { view.hours = v; loadCharts(); }, { 1: "1 h", 6: "6 h", 24: "24 h" }, "Period")));
  const note = h("span", "remark");
  bar.append(note);
  const had = view.data;
  if (!had || had.hours !== view.hours || Date.now() / 1000 - had.end > CHART_DATA_S) {
    note.textContent = "Reading from OpenHop…";
    const end = Date.now() / 1000;
    const start = end - view.hours * 3600;
    try {
      const [pk, crc] = await Promise.all([
        api("/api/filtered_packets?start_timestamp=" + Math.floor(start) + "&end_timestamp=" + Math.ceil(end) + "&limit=200000"),
        api("/api/crc_error_history?hours=" + view.hours + "&limit=200000"),
      ]);
      if (turn !== view.turn) return;
      const history = (b) => (Array.isArray(b.data) ? b.data : ((b.data || {}).history || []));
      view.data = { hours: view.hours, start, end, packets: Array.isArray(pk.data) ? pk.data : [], crc: history(crc) };
      showError(null, "charts");
    } catch (err) {
      if (turn !== view.turn) return;
      note.textContent = "";
      showError(new Error("Could not read the packets for the charts from OpenHop: " + String(err.message || err)), "charts", loadCharts);
      return;
    }
  }
  const radios = chartRadios();
  // Without a choice of the user the tab opens on the first radio that has something to show in this period.
  if (!radios.includes(view.radio)) view.radio = radios.find(heardSomething) || radios[0] || null;
  if (radios.length) {
    bar.insertBefore(barItem("Radio", choice(radios, view.radio, (v) => { view.radio = v; loadCharts(); }, {}, "Radio")), note);
  }
  note.textContent = count(view.data.packets.length, "packet") + " read";
  if (!view.radio) {
    body.append(h("p", "empty-panel", "No radio found in OpenHop's records for this period."));
    return;
  }
  drawReception(body);
}

// A row of buttons of which one is on, as the house style draws a choice. name: what the choice is of, for a screen reader.
function choice(options, current, onPick, labels = {}, name = null) {
  const box = h("div", { class: "choice", role: "group", "aria-label": name });
  for (const o of options) {
    box.append(h("button", { type: "button", "aria-pressed": String(o === current), onclick: () => { if (o !== current) onPick(o); } },
      labels[o] || String(o)));
  }
  return box;
}

// A choice in the bar above the charts, with its name before it. Not a label: that would pass a click on its name, or
// beside a button, on to its first button.
const barItem = (name, control) => h("div", "bar-item", h("span", null, name), control);

// The radio a record belongs to. Before a node had two radios, OpenHop wrote no radio name; those records
// count for the default radio (oeHoe's first modem, OpenHop's default radio).
function radioOf(id) {
  if (id) return id;
  const first = (page.runtime.modems || [])[0];
  return first ? first.id : null;
}

// Whether OpenHop's records of the period hold a packet or a CRC error of this radio.
const heardSomething = (radio) => view.data.packets.some((p) => radioOf(p.rx_radio_id) === radio)
  || view.data.crc.some((r) => radioOf(r.radio_id) === radio && Number(r.count) > 0);

function chartRadios() {
  const ids = new Set((page.runtime.modems || []).map((m) => m.id));
  for (const p of view.data.packets) if (p.rx_radio_id) ids.add(p.rx_radio_id);
  return [...ids];
}

function bucketize(data, radio, weakBelow = SNR_WEAK) {
  const size = BUCKET_S[data.hours] || 600;
  const n = Math.ceil((data.end - data.start) / size);
  const idx = (ts) => Math.min(n - 1, Math.max(0, Math.floor((ts - data.start) / size)));
  const zeros = () => new Array(n).fill(0);
  const b = {
    n, size, labels: Array.from({ length: n }, (_, i) => new Date((data.start + i * size) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" })),
    rx: zeros(), weak: zeros(), crc: zeros(), rssiSum: zeros(), snrSum: zeros(), snrs: [], heat: SNR_LABELS.map(() => zeros()),
  };
  for (const p of data.packets) {
    if (!isNum(p.timestamp) || p.timestamp < data.start || radioOf(p.rx_radio_id) !== radio) continue;
    const i = idx(p.timestamp);
    b.rx[i] += 1;
    if (isNum(p.snr)) {
      b.heat[snrBand(p.snr)][i] += 1;
      b.snrSum[i] += p.snr;
      b.snrs.push(p.snr);
      if (p.snr < weakBelow) b.weak[i] += 1;
    }
    if (isNum(p.rssi)) b.rssiSum[i] += p.rssi;
  }
  for (const r of data.crc) {
    if (radioOf(r.radio_id) === radio && isNum(r.timestamp) && r.timestamp >= data.start) b.crc[idx(r.timestamp)] += Number(r.count) || 0;
  }
  const avg = (sum) => sum.map((s, i) => (b.rx[i] ? Math.round((10 * s) / b.rx[i]) / 10 : null));
  b.rssi = avg(b.rssiSum);
  b.snr = avg(b.snrSum);
  return b;
}

function drawReception(body) {
  const sf = sfOf(view.radio), limit = snrLimit(sf);
  const b = bucketize(view.data, view.radio, limit);
  const sum = (a) => a.reduce((s, v) => s + v, 0);
  const per = b.size >= 3600 ? b.size / 3600 + " h" : b.size / 60 + " min";
  const c = chartColors();
  const rx = sum(b.rx), crc = sum(b.crc), weak = sum(b.weak);
  const sorted = b.snrs.slice().sort((x, y) => x - y);
  const median = sorted.length ? sorted[Math.floor(sorted.length / 2)] : null;
  body.append(h("div", "figures",
    figure("Packets", fmtInt(rx), { seg: 30, note: "with a good CRC, " + view.radio }),
    figure("CRC errors", fmtInt(crc), { seg: 30, note: rx + crc ? pct(crc, rx + crc) + " % of all frames" : "" }),
    figure("Weak packets", fmtInt(weak), { seg: 30, note: "SNR below " + minus(limit) + " dB, the limit of SF" + sf }),
    figure("Median SNR", isNum(median) ? minus(median.toFixed(1)) : null, { unit: "dB", seg: 30, note: "of the packets" })));

  // A period without a packet has nothing to draw: axes without a line say less than a sentence.
  const period = "in the last " + view.data.hours + " h";
  if (!rx) {
    body.append(h("p", "empty-panel", crc ? "No packets with a good CRC on " + view.radio + " " + period + ": there is no SNR or level to show."
      : "No packets and no CRC errors on " + view.radio + " " + period + ", in OpenHop's records."));
  } else {
    const s1 = section(null, "SNR of the packets over time", "Per " + per + ", rows of 2.5 dB; darker means more packets.");
    s1.append(heatPanel(b));
    body.append(s1);
  }
  if (rx) nodesHeard(body, b);
  if (rx || crc) receptionCounts(body, b, per, c);
  if (rx) receptionLevels(body, b, per, c, sf, limit);

  const s4 = section(null, "Good packets and CRC errors per SNR band", "oeHoe's own counters: OpenHop never sees a CRC error.");
  body.append(s4);
  bandsPanel(s4, c);
}

// ---------------------------------------------------------------- which nodes were heard, and when

const NODE_ROWS = 12;
// The node that transmitted a packet, as OpenHop has it: by its own field, the last hop in the path of a flood packet, or
// the node itself for an advert that nobody passed on. Another packet without a hop does not say who sent it.
function heardNode(p) {
  if (p.upstream_hash) return String(p.upstream_hash).toLowerCase();
  let path = p.original_path; // OpenHop keeps it as a text
  try { if (typeof path === "string") path = JSON.parse(path); } catch { path = null; }
  const hops = Array.isArray(path) ? path : [];
  if (p.type === 4 && !hops.length && p.payload) return String(p.payload).slice(0, 6).toLowerCase(); // an advert begins with the key of its node
  if ((p.route !== 0 && p.route !== 1) || !hops.length) return null;
  return String(hops[hops.length - 1]).toLowerCase();
}

// Per node how many packets of it came in, per period. A path holds the first 1 to 3 bytes of the key of a node: a short
// one counts for the longer one that begins with it, when there is only one.
function heardNodes(data, radio, b) {
  const found = new Map();
  for (const p of data.packets) {
    if (!isNum(p.timestamp) || p.timestamp < data.start || radioOf(p.rx_radio_id) !== radio) continue;
    const node = heardNode(p);
    if (!node) continue;
    if (!found.has(node)) found.set(node, []);
    found.get(node).push(p);
  }
  for (const key of [...found.keys()].sort((x, y) => x.length - y.length)) {
    const longer = [...found.keys()].filter((k) => k.length > key.length && k.startsWith(key));
    const last = longer.filter((k) => !longer.some((l) => l !== k && l.startsWith(k)));
    if (last.length === 1) { found.get(last[0]).push(...found.get(key)); found.delete(key); }
  }
  return [...found].map(([node, packets]) => {
    const cells = new Array(b.n).fill(0), snrs = packets.map((p) => p.snr).filter(isNum).sort((x, y) => x - y);
    for (const p of packets) cells[Math.min(b.n - 1, Math.floor((p.timestamp - data.start) / b.size))] += 1;
    return { node, cells, total: packets.length, snr: snrs.length ? snrs[Math.floor(snrs.length / 2)] : null };
  }).sort((x, y) => y.total - x.total);
}

function nodesHeard(body, b) {
  const nodes = heardNodes(view.data, view.radio, b);
  if (!nodes.length) return;
  loadNodeNames();
  const s = section(null, "Nodes heard over time", "The node that transmitted each packet, the most heard first. A gap in a row: it was not heard then.");
  const card = h("div", "panel");
  const shown = nodes.slice(0, NODE_ROWS), max = Math.max(...shown.flatMap((n) => n.cells));
  const grid = h("div", { class: "heat nodes", style: "grid-template-columns: minmax(64px, 170px) repeat(" + b.n + ", minmax(0, 1fr)) auto auto" });
  const step = (v) => (v ? Math.min(5, 1 + Math.floor((5 * (v - 1)) / Math.max(1, max))) : 0);
  grid.append(h("div", "hh", "Node"), h("div", { class: "hh", style: "grid-column: span " + b.n }), h("div", "hh", "Packets"), h("div", "hh", "SNR"));
  for (const n of shown) {
    const name = nodeName(n.node) || n.node;
    grid.append(h("div", { class: "hl", title: name === n.node ? null : n.node }, name));
    n.cells.forEach((v, i) => grid.append(h("div", { class: "hc s" + step(v), "data-tip": name + ", " + b.labels[i] + ": " + count(v, "packet") })));
    grid.append(h("div", "hn", fmtInt(n.total)), h("div", "hn", isNum(n.snr) ? minus(n.snr.toFixed(1)) + " dB" : "–"));
  }
  grid.append(h("div"));
  const every = Math.max(1, Math.ceil(b.n / 8));
  for (let i = 0; i < b.n; i++) grid.append(h("div", "ht", i % every === 0 ? b.labels[i] : ""));
  grid.append(h("div"), h("div"));
  card.append(grid, h("div", "scale", "fewer", ...[1, 2, 3, 4, 5].map((k) => h("i", "hc s" + k)), "more · the SNR is the median"));
  s.append(card);
  if (nodes.length > NODE_ROWS) s.append(h("p", "hint", "And " + count(nodes.length - NODE_ROWS, "node") + " heard less often."));
  body.append(s);
}

function receptionCounts(body, b, per, c) {
  const s2 = section(null, "CRC errors next to weak packets", "Many CRC errors without weak packets point to collisions or interference.");
  const p2 = chartPanel("CRC errors and weak packets", "Count per " + per);
  s2.append(p2.card);
  body.append(s2);
  draw(p2, {
    type: "bar",
    data: { labels: b.labels, datasets: [
      Object.assign(barSet("CRC errors", b.crc, c.crc), { order: 2 }),
      Object.assign(lineSet("Weak packets", b.weak, c.series[0]), { order: 1 }),
    ] },
    options: chartOptions(c, "count", { beginAtZero: true }),
  });
}

function receptionLevels(body, b, per, c, sf, limit) {
  const s3 = section(null, "Level and SNR of the packets", "Average per " + per + " of the packets with a good CRC.");
  const grid = h("div", "grid two");
  const p3 = chartPanel("RSSI", "dBm at the antenna connector");
  const p4 = chartPanel("SNR", "dB; the dashed line is " + limitText(view.radio));
  grid.append(p3.card, p4.card);
  s3.append(grid);
  body.append(s3);
  draw(p3, { type: "line", data: { labels: b.labels, datasets: [lineSet("RSSI", b.rssi, c.series[0])] }, options: chartOptions(c, "dBm") });
  const o4 = chartOptions(c, "dB", { suggestedMin: limit - 1 }); // the limit always in view
  o4.plugins.oehoeRefLine = { y: limit, label: "SF" + sf + " limit " + minus(limit) + " dB" };
  draw(p4, { type: "line", data: { labels: b.labels, datasets: [lineSet("SNR", b.snr, c.series[0])] }, options: o4, plugins: [refLine] });
}

// ---------------------------------------------------------------- heat map: the SNR of the packets over time

function heatPanel(b) {
  const card = h("div", "panel");
  const max = Math.max(0, ...b.heat.flat());
  const grid = h("div", { class: "heat", style: "grid-template-columns: 58px repeat(" + b.n + ", minmax(0, 1fr))" });
  const step = (v) => (v ? Math.min(5, 1 + Math.floor((5 * (v - 1)) / Math.max(1, max))) : 0);
  for (let r = SNR_LABELS.length - 1; r >= 0; r--) { // highest SNR on top
    grid.append(h("div", "hl", minus(lowerEdge(SNR_LABELS[r])) + " dB"));
    for (let i = 0; i < b.n; i++) {
      const v = b.heat[r][i];
      grid.append(h("div", { class: "hc s" + step(v), "data-tip": b.labels[i] + ", SNR " + SNR_LABELS[r].replace("..", " to ") + " dB: " + count(v, "packet") }));
    }
  }
  grid.append(h("div"));
  const every = Math.max(1, Math.ceil(b.n / 8));
  for (let i = 0; i < b.n; i++) grid.append(h("div", "ht", i % every === 0 ? b.labels[i] : ""));
  const scale = h("div", "scale", "fewer", ...[1, 2, 3, 4, 5].map((s) => h("i", "hc s" + s)), "more · the most in one cell: " + count(max, "packet"));
  card.append(grid, scale);
  return card;
}

// ---------------------------------------------------------------- oeHoe's own counters per SNR band

function bandsPanel(box, c) {
  const m = (page.runtime.modems || []).find((x) => x.id === view.radio);
  const rx = (m && m.rx_detail) || {};
  const ok = rx.snr_bands_ok, bad = rx.snr_bands_crc_error;
  if (!ok || !bad) {
    box.append(h("p", "empty-panel", "No oeHoe counters for " + view.radio + ": it is not one of oeHoe's channels now."));
    return;
  }
  const labels = SNR_LABELS.filter((l) => l in ok || l in bad);
  const okv = labels.map((l) => ok[l] || 0);
  const badv = labels.map((l) => bad[l] || 0);
  if (!okv.concat(badv).some(Boolean)) {
    box.append(h("p", "empty-panel", "No frames on " + view.radio + " since oeHoe started."));
    return;
  }
  const p = chartPanel("Frames per SNR band", "Lower edge of each band; the share of CRC errors is in the tooltip");
  box.append(p.card);
  const o = chartOptions(c, "frames", { beginAtZero: true });
  o.plugins.tooltip.callbacks.footer = (items) => {
    const i = items[0].dataIndex;
    const all = okv[i] + badv[i];
    return all ? "CRC errors: " + ((100 * badv[i]) / all).toFixed(1) + " % of the band" : "";
  };
  draw(p, { type: "bar", data: { labels: labels.map((l) => minus(lowerEdge(l)) + " dB"),
    datasets: [barSet("Good packets", okv, c.received), barSet("CRC errors", badv, c.crc)] }, options: o });
}

// ---------------------------------------------------------------- the history of the board

// The values of a series: a comma-separated text (empty: no value in that period), or a list.
function boardSeries(raw) {
  if (Array.isArray(raw)) return raw.map((v) => (typeof v === "number" ? v : null));
  if (typeof raw !== "string" || raw === "") return [];
  return raw.split(",").map((v) => (v === "" ? null : Number(v)));
}

// The axis is always as long as the whole history: a series that goes back less far (oeHoe was installed an hour ago)
// is empty before its first value, and its last value stays at the right, where now is.
const padSeries = (list, n) => (list.length < n ? new Array(n - list.length).fill(null).concat(list) : list);

// The labels of the time axis of a history: only round times (every 3 h of a day, every quarter of two hours), as many
// as fit beside each other. starts: when each period begins, in seconds since 1970.
const TIME_STEPS_MIN = [5, 10, 15, 30, 60, 120, 180, 360, 720, 1440];
function roundTime(starts, stepS, width) {
  const most = Math.max(2, Math.min(8, Math.floor((width - 50) / 52)));
  const every = TIME_STEPS_MIN.find((m) => (starts.length * stepS) / 60 / m <= most) || 1440;
  return (i) => { const d = new Date(starts[i] * 1000); return (d.getHours() * 60 + d.getMinutes()) % every < stepS / 60; };
}
function historyAxis(c, starts, stepS) {
  return Object.assign(axisX(c), { ticks: Object.assign(axisX(c).ticks, { autoSkip: false, callback(value, i) {
    return roundTime(starts, stepS, this.chart.width)(i) ? this.getLabelForValue(value).split(",")[0] : null; // a day alone
  } }) });
}

// The step of the last decimal of a series as the board writes it: 0.1 for "18.3,18.2", 1 for "0,0"; 0 without values.
function boardStep(raw) {
  const texts = Array.isArray(raw) ? raw.filter(isNum).map(String) : typeof raw === "string" ? raw.split(",").filter(Boolean) : [];
  return texts.length ? 10 ** -Math.max(...texts.map((t) => (t.split(".")[1] || "").length)) : 0;
}

// The y axis of a chart of the board, for all its values and the coarsest step of its series. A flat series of a
// quantity that is never negative (a fan that stands still, an attenuator at 0 dB) is drawn from 0, not around its
// value. A series that moves by a few steps only (a return loss of 18.2 to 18.4 dB) is drawn over at least twenty
// steps, so that one step of the measurement does not look like a change. A quantity that is never negative and
// reaches 0 (a share of frames) gets no negative values on its axis.
function boardScale(all, step) {
  if (!all.length) return {};
  const lo = Math.min(...all), hi = Math.max(...all);
  if (lo >= 0 && hi - lo < 1e-9) return { min: 0, suggestedMax: Math.max(1, hi * 1.25), grace: 0, ticks: { precision: 0 } };
  if (step > 0 && hi - lo < 20 * step) {
    const min = lo >= 0 ? Math.max(0, (lo + hi) / 2 - 10 * step) : (lo + hi) / 2 - 10 * step;
    return min === 0 ? { min: 0, suggestedMax: 20 * step } : { suggestedMin: min, suggestedMax: min + 20 * step };
  }
  return lo >= 0 && lo < 0.05 * (hi - lo) ? { min: 0 } : {};
}

const stepWords = (hist) => (hist.step_s === 60 ? "minute" : hist.step_s < 3600 ? hist.step_s / 60 + " min" : hist.step_s / 3600 + " h");

// The choice of the period of a history, and the history of it. Traffic and board share the choice.
function historyPeriod(bar, list) {
  const names = list.map((x) => x.label);
  if (!names.includes(view.period)) view.period = names[0];
  bar.append(barItem("Period", choice(names, view.period, (v) => { view.period = v; loadCharts(); }, {}, "Period")));
  return list.find((x) => x.label === view.period);
}

// When each period of a history begins, and how the axis and the tooltip name it: over more than two days with the day.
function historyTimes(hist, series) {
  const n = Math.max(hist.length || 0, ...series.map((v) => v.length));
  const starts = Array.from({ length: n }, (_, i) => hist.end - (n - i) * hist.step_s);
  const time = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  const days = n * hist.step_s > 2 * 86400;
  const times = starts.map((t) => { const d = new Date(t * 1000); return (days ? d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric" }) + ", " : "") + time(d); });
  return { n, starts, times };
}

// Since when there are values, when that is not the whole period: else the empty part looks like a fault.
function keptSince(body, starts, series) {
  const first = Math.min(...series.map((list) => list.findIndex(isNum)).filter((i) => i >= 0));
  if (first > 0 && first < starts.length) {
    body.append(h("p", "hint kept", "The values begin at " + fmtMoment(new Date(starts[first] * 1000).toISOString()) + "; before that oeHoe did not keep them yet, or did not run."));
  }
}

// The charts of a section, two beside each other; the last one takes the whole width when it is alone in its row.
function fillRows(grid) {
  const cards = [...grid.children];
  let half = null;
  for (const card of cards) {
    if (card.classList.contains("wide")) { if (half) half.classList.add("wide"); half = null; } else half = half ? null : card;
  }
  if (half) half.classList.add("wide");
}

// The traffic of the channels is in a file of its own, which oeHoe writes once a minute: read again when there is a new one.
const trafficRead = { of: null, doc: null };
async function readTraffic() {
  const { file, number } = page.runtime.traffic, of = file + "?" + number;
  if (trafficRead.of !== of) {
    const res = await fetch(of, { cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    trafficRead.doc = await res.json();
    trafficRead.of = of;
  }
  return trafficRead.doc;
}

// What a period of the traffic of a channel says: its values as numbers, and the sums over the whole period.
function drawTraffic(traffic, bar, body) {
  const hist = historyPeriod(bar, traffic.periods);
  const radios = Object.keys(hist.modems);
  const heard = (id) => /[1-9]/.test(["ok", "crc", "sent"].map((k) => hist.modems[id][k]).join());
  if (!radios.includes(view.radio)) view.radio = radios.find(heard) || radios[0] || null;
  if (radios.length) bar.append(barItem("Radio", choice(radios, view.radio, (v) => { view.radio = v; loadCharts(); }, {}, "Radio")));
  bar.append(h("span", "remark", "Per " + stepWords(hist)));
  const raw = Object.fromEntries(Object.entries(hist.modems[view.radio] || {}).map(([k, v]) => [k, boardSeries(v)]));
  if (!Object.values(raw).some((v) => v.some(isNum)) || !window.Chart) { body.append(h("p", "empty-panel", "Nothing counted yet in this period.")); return; }
  const { n, starts, times } = historyTimes(hist, Object.values(raw));
  const v = Object.fromEntries(Object.entries(raw).map(([k, list]) => [k, padSeries(list, n)]));
  const sum = (k) => v[k].reduce((s, x) => s + (x || 0), 0);
  const mean = (k) => { const l = v[k].filter(isNum); return l.length ? l.reduce((s, x) => s + x, 0) / l.length : null; };
  const c = chartColors(), per = stepWords(hist), looks = sum("busy") + sum("clear");
  const saved = sum("saved"), lost = Math.max(0, sum("crc") - saved), all = sum("ok") + lost; // saved: the second receiver had it
  const busy = v.rx_pct.map((x, i) => (isNum(x) && isNum(v.tx_pct[i]) ? x + v.tx_pct[i] : null)).filter(isNum);
  const p1 = (x) => (isNum(x) ? x.toFixed(1) : null);
  body.append(h("div", "figures",
    figure("On the air", busy.length ? p1(mean("rx_pct") + mean("tx_pct")) : null, { unit: "%", seg: 30,
      note: busy.length ? "of the time, at least; the busiest " + per + ": " + Math.max(...busy).toFixed(1) + " %" : "oeHoe just started" }),
    figure("Received", fmtInt(sum("ok")), { seg: 30, note: "frames with a good CRC, " + view.radio }),
    figure("Lost", all ? pct(lost, all) : null, { unit: "%", seg: 30, note: count(sum("crc"), "frame") + " with a CRC error"
      + (saved ? "; the mirror saved " + fmtInt(saved) : "") }),
    figure("Sent", fmtInt(sum("sent")), { seg: 30, note: "packets" + (busy.length ? ", " + p1(mean("tx_pct")) + " % of the time on the air" : "") }),
    figure("Channel busy", looks ? pct(sum("busy"), looks) : null, { unit: "%", seg: 30, note: looks ? "of " + fmtInt(looks) + " checks before sending" : "no checks before sending" })));
  keptSince(body, starts, Object.values(v));

  const axis = () => historyAxis(c, starts, hist.step_s);
  const stacked = (p, sets, unit, y = {}) => {
    const options = chartOptions(c, unit, Object.assign({ beginAtZero: true, stacked: true, grace: 0 }, y));
    options.scales.x = Object.assign(axis(), { stacked: true });
    draw(p, { type: "bar", data: { labels: times, datasets: sets }, options });
  };
  const line = (p, sets, unit, y = {}) => {
    const options = chartOptions(c, unit, y);
    options.scales.x = axis();
    draw(p, { type: "line", data: { labels: times, datasets: sets }, options });
  };
  const s1 = section(null, "How busy the channel was", "Which share of the time something was on the air, received or sent by this node.");
  const air = chartPanel("Time on the air", "% of the time, per " + per, "What this node could tell: a frame whose header was not valid has no known length, and what it did not notice "
    + "is not in it. So the channel was at least this busy. A frame that both radios of a channel heard counts once.");
  s1.append(air.card);
  body.append(s1);
  stacked(air, [barSet("Received", v.rx_pct, c.received), barSet("Sent by this node", v.tx_pct, c.sent)], "%", { suggestedMax: 5 });

  const s2 = section(null, "What came in and what went out", "Counted per " + per + " by oeHoe itself, also what OpenHop never sees.");
  const grid = h("div", "grid two even");
  const came = chartPanel("Frames that came in", "Count per " + per);
  const went = chartPanel("Packets sent", "Count per " + per);
  const wait = chartPanel("Channel busy before sending", "% of the checks per " + per, "Before each packet the radio listens whether the channel is free (CAD). When it is not, the packet waits.");
  const noise = chartPanel("Noise floor", "dBm at the antenna connector");
  s2.append(grid);
  body.append(s2);
  grid.append(came.card, went.card);
  if (looks) grid.append(wait.card);
  if (v.noise.some(isNum)) grid.append(noise.card);
  fillRows(grid);
  stacked(came, [barSet("Good", v.ok, c.received), barSet("CRC error", v.crc, c.crc), barSet("Header error", v.header, c.header)], "count");
  stacked(went, [barSet("Sent", v.sent, c.sent)], "count", { suggestedMax: 4, ticks: { precision: 0 } });
  if (looks) line(wait, [lineSet("Busy", v.busy.map((x, i) => (x + v.clear[i] ? (100 * x) / (x + v.clear[i]) : null)), c.series[0])], "%", { min: 0, suggestedMax: 100, grace: 0 });
  if (v.noise.some(isNum)) line(noise, [lineSet("Noise floor", v.noise, c.series[0])], "dBm", boardScale(v.noise.filter(isNum), 0.1));
}

function drawBoardHistory(bar, body) {
  const bp = page.runtime.board_page || {};
  const history = bp.history || [];
  const hist = historyPeriod(bar, history);
  if (!hist || !window.Chart) { body.append(h("p", "empty-panel", "No history yet.")); return; }
  const period = stepWords(hist);
  bar.append(h("span", "remark", "Averages per " + period));
  const vals = {};
  for (const [key, raw] of Object.entries(hist.values || {})) vals[key] = boardSeries(raw);
  // The last value of every series is of the period that ends at hist.end; how far they go back differs.
  const { n, starts, times } = historyTimes(hist, Object.values(vals));
  for (const key of Object.keys(vals)) vals[key] = padSeries(vals[key], n);
  const c = chartColors();
  const axis = () => historyAxis(c, starts, hist.step_s);
  keptSince(body, starts, Object.keys(vals).filter((k) => !k.startsWith("strong_")).map((k) => vals[k]));
  // The charts of one section of the tab of the board (spec.section) stand together.
  const grids = new Map(), later = [];
  for (const spec of bp.charts || []) {
    const name = spec.section || "Board";
    if (!grids.has(name)) {
      const sec = section(null, name === "Board" ? "Measured on the board" : SECTION_TITLES[name] || name, null, !grids.size);
      grids.set(name, h("div", "grid two even"));
      sec.append(grids.get(name));
      body.append(sec);
    }
    const grid = grids.get(name);
    const series = spec.series || [];
    const points = spec.type === "points";
    const p = chartPanel(spec.title || "", (spec.unit || "") + (points ? ", the highest level per " + period : ""), spec.note);
    grid.append(p.card);
    if (points) { p.card.classList.add("wide"); later.push(() => drawPoints(p, spec, vals, times, c, axis())); continue; }
    if (spec.type === "bars") {
      later.push(() => {
        const options = chartOptions(c, "count", { beginAtZero: true, stacked: true, grace: 0, suggestedMax: 4, ticks: { precision: 0 } });
        options.scales.x = Object.assign(axis(), { stacked: true });
        draw(p, { type: "bar", data: { labels: times, datasets: series.map((s, i) => barSet(s.label || s.key, vals[s.key] || [], c.series[i])) }, options });
      });
      continue;
    }
    // Series of one group (a radio: its noise floor and its median) share a colour; the second one is dashed. With more
    // series than colours the colours begin again, dashed too.
    const groups = [];
    const datasets = series.map((s, i) => {
      const g = s.group || s.key;
      if (!groups.includes(g)) groups.push(g);
      const first = series.findIndex((x) => (x.group || x.key) === g) === i;
      const at = groups.indexOf(g);
      return lineSet(s.label || s.key, vals[s.key] || [], c.series[at % c.series.length], { dash: first && at < c.series.length ? undefined : [5, 4] });
    });
    const all = datasets.flatMap((d) => d.data).filter(isNum);
    const step = Math.max(0, ...series.map((s) => boardStep((hist.values || {})[s.key])));
    const options = chartOptions(c, spec.unit || "", boardScale(all, step));
    options.scales.x = axis();
    later.push(() => draw(p, { type: "line", data: { labels: times, datasets }, options }));
  }
  for (const grid of grids.values()) fillRows(grid);
  for (const show of later) show(); // now that each card has its width
}

// A chart of points: for each series at most one per period, at its highest level; the tooltip also says how many there
// were (the values "<key>_n"). Every series has a shape of its own next to its colour. spec.lines are the levels that
// matter; spec.from and spec.to are always in view.
const POINT_KINDS = [["circle", 0, 5], ["triangle", 2, 6], ["rectRot", 3, 6]]; // the shape, the colour of the series, the size
function drawPoints(p, spec, vals, times, c, axis) {
  p.card.classList.add("wide");
  p.box.classList.add("high");
  const series = spec.series || [];
  const datasets = series.map((s, i) => {
    const [shape, colour, radius] = POINT_KINDS[i % POINT_KINDS.length];
    // the first series is the usual one: the others lie on top of it
    return { type: "line", label: s.label || s.key, data: vals[s.key] || [], showLine: false, pointStyle: shape, order: i ? 1 : 2,
      borderColor: c.series[colour], backgroundColor: c.series[colour], pointBorderColor: c.surface, pointBorderWidth: 2,
      pointRadius: radius, pointHoverRadius: radius + 2, pointHoverBorderColor: c.surface, pointHoverBorderWidth: 2, pointHitRadius: 8 };
  });
  const o = chartOptions(c, spec.unit || "", { suggestedMin: spec.from, suggestedMax: spec.to, grace: 0 });
  if (axis) o.scales.x = axis;
  const lines = (spec.lines || []).filter((l) => isNum(l.y)).sort((a, b) => b.y - a.y);
  o.plugins.oehoeLevels = { lines };
  if (lines.length) o.layout = { padding: { right: 34 } }; // room for the numbers of the lines
  const level = o.plugins.tooltip.callbacks.label;
  o.plugins.tooltip.filter = (item) => item.parsed.y !== null;
  o.plugins.tooltip.usePointStyle = true;
  o.plugins.tooltip.callbacks.label = (ctx) => {
    const s = series[ctx.datasetIndex], n = (vals[s.key + "_n"] || [])[ctx.dataIndex];
    return level(ctx) + (isNum(n) ? " (" + count(n, s.one || "time") + ")" : "");
  };
  draw(p, { type: "line", data: { labels: times, datasets }, options: o, plugins: [levelLines] });
  for (const l of lines) p.legend.append(h("span", null, h("i", { class: "line dashed", style: "--colour:" + c.fg2 }), l.label));
  if (!datasets.some((d) => d.data.some(isNum))) p.card.append(h("p", "remark", "No points: the detectors saw nothing strong in this period, or they were not read."));
}

// The shape of a series of points, for the legend.
function pointIcon(shape, colour) {
  const node = svg("svg", { viewBox: "0 0 12 12", width: 12, height: 12, "aria-hidden": "true" });
  node.append(shape === "circle" ? svg("circle", { cx: 6, cy: 6, r: 4.5, fill: colour })
    : svg("polygon", { points: shape === "triangle" ? "6,1 11,10.2 1,10.2" : "6,0.8 11.2,6 6,11.2 0.8,6", fill: colour }));
  return node;
}

// ---------------------------------------------------------------- Chart.js in the house style

// The colours and letters of the page (style.css), read again for every drawing: light or night. What a frame was has the
// same colour in every chart as on the timeline of Overview: received blue, CRC error yellow, header error gray, sent ink.
function chartColors() {
  const s = getComputedStyle(document.documentElement);
  const v = (name) => s.getPropertyValue(name).trim();
  const c = { grid: v("--line"), rule: v("--line2"), ticks: v("--muted"), text: v("--fg"), fg2: v("--fg2"), surface: v("--surface"),
    accent: v("--accent"), tipBg: v("--tip-bg"), tipFg: v("--tip-fg"), sans: v("--sans"), mono: v("--mono"),
    received: v("--s1"), header: v("--s2"), crc: v("--s3"), sent: v("--s4"), series: ["--s1", "--s2", "--s3", "--s4"].map(v) };
  if (window.Chart) { Chart.defaults.font.family = c.sans; Chart.defaults.color = c.ticks; }
  return c;
}

function lineSet(label, data, color, opts = {}) {
  return { type: "line", label, data, borderColor: color, backgroundColor: color, borderWidth: 2, borderDash: opts.dash || [],
    tension: 0, pointRadius: loneDot, pointHoverRadius: 4, pointHoverBorderWidth: 2, pointHoverBorderColor: chartColors().surface,
    pointHitRadius: 8, spanGaps: false };
}

// A value without a value on either side draws no line, so it gets a dot: a series with a value now and then (a packet
// every few minutes) would otherwise look empty.
function loneDot(ctx) {
  const d = ctx.dataset.data, i = ctx.dataIndex;
  const has = (j) => { const p = d[j]; return isNum(p !== null && typeof p === "object" ? p.y : p); };
  return has(i) && !has(i - 1) && !has(i + 1) ? 3 : 0;
}

function barSet(label, data, color) {
  return { type: "bar", label, data, backgroundColor: color, borderWidth: 0, borderRadius: { topLeft: 3, topRight: 3 },
    borderSkipped: "bottom", barPercentage: 0.86, categoryPercentage: 0.9 };
}

const tickFont = (c) => ({ family: c.mono, size: 10.5 });
// A value on the y axis: 18.4, not the 18.400000000000002 that adding up the steps of the axis can give.
const tickText = (v) => minus(String(Number(Number(v).toFixed(6))));

function axisX(c) {
  return { grid: { display: false }, border: { color: c.rule }, ticks: { color: c.ticks, font: tickFont(c), maxTicksLimit: 8, maxRotation: 0, autoSkip: true, autoSkipPadding: 12 } };
}

function chartOptions(c, unit, y = {}) {
  const { ticks: ownTicks, ...yRest } = y;
  return {
    responsive: true, maintainAspectRatio: false, animation: false,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { display: false },
      tooltip: {
        backgroundColor: c.tipBg, titleColor: c.tipFg, bodyColor: c.tipFg, footerColor: c.tipFg, cornerRadius: 4, padding: 10,
        titleFont: { family: c.mono, size: 11.5, weight: "600" }, bodyFont: { family: c.sans, size: 12.5 }, footerFont: { family: c.sans, size: 12, weight: "400" },
        boxWidth: 10, boxHeight: 10, boxPadding: 4,
        callbacks: { label: (ctx) => " " + ctx.dataset.label + ": " + (ctx.parsed.y === null ? "–" : minus(String(Number(ctx.parsed.y.toFixed(2))))) + (unit && unit !== "count" && unit !== "frames" ? " " + unit : "") },
      },
    },
    scales: {
      x: axisX(c),
      // grace: a line at the highest or lowest value does not lie on the edge of the chart
      y: Object.assign({ grid: { color: c.grid, drawTicks: false }, border: { display: false }, grace: "6%",
        ticks: Object.assign({ color: c.ticks, font: tickFont(c), padding: 8, callback: tickText }, ownTicks) }, yRest),
    },
  };
}

// A vertical line at the point under the mouse, so that values can be read off.
const crosshair = {
  id: "oehoeCrosshair",
  afterDatasetsDraw(chart) {
    const active = chart.tooltip && chart.tooltip.getActiveElements();
    if (!active || !active.length || chart.config.type === "bar") return;
    const x = active[0].element.x, area = chart.chartArea, ctx = chart.ctx;
    ctx.save();
    ctx.strokeStyle = chartColors().ticks;
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 3]);
    ctx.beginPath(); ctx.moveTo(x, area.top); ctx.lineTo(x, area.bottom); ctx.stroke();
    ctx.restore();
  },
};

// A dashed horizontal line at a value, with its name: options.plugins.oehoeRefLine = {y, label}.
const refLine = {
  id: "oehoeRefLine",
  afterDatasetsDraw(chart, args, opts) {
    if (!opts || !isNum(opts.y)) return;
    const y = chart.scales.y.getPixelForValue(opts.y), area = chart.chartArea, ctx = chart.ctx, c = chartColors();
    if (y < area.top || y > area.bottom) return;
    ctx.save();
    ctx.strokeStyle = c.fg2; ctx.lineWidth = 1; ctx.setLineDash([5, 4]);
    ctx.beginPath(); ctx.moveTo(area.left, y); ctx.lineTo(area.right, y); ctx.stroke();
    ctx.fillStyle = c.fg2; ctx.font = "11px " + c.mono; ctx.textAlign = "right";
    ctx.fillText(opts.label || "", area.right - 4, y - 5);
    ctx.restore();
  },
};

// The levels that matter in a chart of points: dashed lines under the points, each with its number beside the plot, where
// no point can be. Their names are in the legend. options.plugins.oehoeLevels = {lines: [{y, label}]}.
const levelLines = {
  id: "oehoeLevels",
  beforeDatasetsDraw(chart, args, opts) {
    const area = chart.chartArea, ctx = chart.ctx, c = chartColors();
    for (const line of (opts && opts.lines) || []) {
      const y = chart.scales.y.getPixelForValue(line.y);
      if (y < area.top || y > area.bottom) continue;
      ctx.save();
      ctx.strokeStyle = c.fg2; ctx.lineWidth = 1.5; ctx.setLineDash([6, 4]);
      ctx.beginPath(); ctx.moveTo(area.left, y); ctx.lineTo(area.right, y); ctx.stroke();
      ctx.fillStyle = c.fg2; ctx.font = "600 11px " + c.mono; ctx.textAlign = "left"; ctx.textBaseline = "middle";
      ctx.fillText(tickText(line.y), area.right + 6, y);
      ctx.restore();
    }
  },
};

// A chart in a panel: its title, a short line on what it shows, the chart and, for two series or more, a legend.
function chartPanel(title, sub, tip) {
  const canvas = h("canvas");
  const box = h("div", "chart-box", canvas);
  const legend = h("div", "legend");
  const card = h("div", { class: "panel chart", id: "chart-" + slug(title) }, h("div", "ph", h("div", null, h("h3", null, title, info(tip)), sub ? h("p", "sub", sub) : null)),
    box, legend);
  return { card, canvas, legend, box, name: title + (sub ? ", " + sub : "") };
}

// What a screen reader says of a chart: its name and, for a chart over time, the last value of each line.
function chartWords(name, config) {
  const last = (d) => {
    const v = (d.data || []).filter((x) => x !== null && x !== undefined).slice(-1)[0];
    const y = v && typeof v === "object" ? v.y : v;
    return isNum(y) ? (d.label ? d.label + " " : "") + tickText(y) : null;
  };
  const overTime = config.type === "line" && Array.isArray(config.data.labels);
  const said = overTime ? config.data.datasets.map(last).filter(Boolean) : [];
  return (name || "Chart") + (said.length ? ". Last: " + said.join(", ") : "");
}

function draw(p, config) {
  if (!window.Chart) return null;
  config.plugins = (config.plugins || []).concat([crosshair]);
  p.canvas.setAttribute("role", "img");
  p.canvas.setAttribute("aria-label", chartWords(p.name, config));
  const chart = new Chart(p.canvas, config);
  openCharts.push(chart);
  const sets = config.data.datasets;
  p.legend.replaceChildren(...(sets.length > 1 ? sets.map((d) => h("span", null, d.pointStyle ? pointIcon(d.pointStyle, d.backgroundColor) : h("i", { class: d.type === "bar" ? "swatch" : "line" + ((d.borderDash || []).length ? " dashed" : ""),
    style: "--colour:" + (d.type === "bar" ? d.backgroundColor : d.borderColor) }), d.label)) : []));
  return chart;
}
