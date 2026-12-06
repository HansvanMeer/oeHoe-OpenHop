// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page, tab Charts: per radio what OpenHop itself only shows for the
// whole node (the SNR and RSSI of received packets, and CRC errors next to weak packets),
// read from OpenHop's own records through its API with the dashboard login; oeHoe stores
// nothing for this. CRC errors, noise floor, LBT and RX/TX per radio are in OpenHop already
// (Statistics, RF Health Correlation), so they are not repeated here. The charts use
// Chart.js with the options OpenHop uses for its own charts.
// Uses $, el, api, isNum, showError and runtime from app.js, and Chart from chart.umd.min.js.
"use strict";

// SNR bands of 2.5 dB from -20 to +10 dB, the same as oeHoe's counters (core/rx_pipeline.py).
const SNR_LOW = -20;
const SNR_HIGH = 10;
const SNR_STEP = 2.5;
const SNR_WEAK = -7.5; // below this, SF7 cannot decode any more
const SNR_LABELS = ["<" + SNR_LOW]
  .concat(Array.from({ length: (SNR_HIGH - SNR_LOW) / SNR_STEP },
    (_, i) => (SNR_LOW + i * SNR_STEP) + ".." + (SNR_LOW + (i + 1) * SNR_STEP)))
  .concat([">=" + SNR_HIGH]);
const BUCKET_S = { 1: 120, 6: 600, 24: 1800 }; // 30, 36 and 48 buckets

let chartData = null; // the last records read from OpenHop
const openCharts = []; // Chart.js instances, destroyed before drawing again

function snrBand(snr) {
  if (snr < SNR_LOW) return 0;
  if (snr >= SNR_HIGH) return SNR_LABELS.length - 1;
  return 1 + Math.floor((snr - SNR_LOW) / SNR_STEP);
}

function lowerEdge(label) {
  return label.includes("..") ? label.split("..")[0] : label;
}

async function loadCharts() {
  const hours = Number($("#chart-hours").value);
  const end = Date.now() / 1000;
  const start = end - hours * 3600;
  $("#chart-note").textContent = "Reading from OpenHop…";
  try {
    const [pk, crc, rt] = await Promise.all([
      api("/api/filtered_packets?start_timestamp=" + Math.floor(start) + "&end_timestamp=" + Math.ceil(end) + "&limit=200000"),
      api("/api/crc_error_history?hours=" + hours + "&limit=200000"),
      api("/api/plugins/runtime?id=" + ID).catch(() => ({})),
    ]);
    const history = (body) => (Array.isArray(body.data) ? body.data : ((body.data || {}).history || []));
    chartData = {
      hours, start, end,
      packets: Array.isArray(pk.data) ? pk.data : [],
      crc: history(crc),
      runtime: (rt || {}).runtime || runtime || {},
    };
    fillChartRadios();
    renderCharts();
    $("#chart-note").textContent = chartData.packets.length + (chartData.packets.length === 1 ? " packet" : " packets") + " read";
    showError(null);
  } catch (err) {
    $("#chart-note").textContent = "";
    showError(err);
  }
}

// The radio a record belongs to. Before a node had two radios, OpenHop wrote no radio name;
// those records count for the default radio (oeHoe's first modem, OpenHop's default radio).
function radioOf(id) {
  if (id) return id;
  const first = (chartData.runtime.modems || [])[0];
  return first ? first.id : null;
}

function fillChartRadios() {
  const sel = $("#chart-radio");
  const before = sel.value;
  const ids = new Set();
  for (const m of chartData.runtime.modems || []) ids.add(m.id);
  for (const p of chartData.packets) if (p.rx_radio_id) ids.add(p.rx_radio_id);
  sel.replaceChildren();
  for (const id of ids) {
    const o = el("option", id);
    o.value = id;
    sel.append(o);
  }
  if (ids.has(before)) sel.value = before;
}

function bucketize(data, radio) {
  const size = BUCKET_S[data.hours] || 600;
  const n = Math.ceil((data.end - data.start) / size);
  const idx = (ts) => Math.min(n - 1, Math.max(0, Math.floor((ts - data.start) / size)));
  const zeros = () => new Array(n).fill(0);
  const b = {
    n, size,
    labels: Array.from({ length: n }, (_, i) => new Date((data.start + i * size) * 1000)
      .toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })),
    rx: zeros(), weak: zeros(), crc: zeros(), rssiSum: zeros(), snrSum: zeros(),
    heat: SNR_LABELS.map(() => zeros()),
  };
  for (const p of data.packets) {
    if (!isNum(p.timestamp) || p.timestamp < data.start || radioOf(p.rx_radio_id) !== radio) continue;
    const i = idx(p.timestamp);
    b.rx[i] += 1;
    if (isNum(p.snr)) {
      b.heat[snrBand(p.snr)][i] += 1;
      b.snrSum[i] += p.snr;
      if (p.snr < SNR_WEAK) b.weak[i] += 1;
    }
    if (isNum(p.rssi)) b.rssiSum[i] += p.rssi;
  }
  for (const r of data.crc) {
    if (radioOf(r.radio_id) === radio && isNum(r.timestamp) && r.timestamp >= data.start) {
      b.crc[idx(r.timestamp)] += Number(r.count) || 0;
    }
  }
  const avg = (sum) => sum.map((s, i) => (b.rx[i] ? Math.round(10 * s / b.rx[i]) / 10 : null));
  b.rssi = avg(b.rssiSum);
  b.snr = avg(b.snrSum);
  return b;
}

function renderCharts() {
  for (const c of openCharts.splice(0)) c.destroy();
  const box = $("#charts");
  box.replaceChildren();
  if (!chartData) return;
  const radio = $("#chart-radio").value;
  if (!radio) {
    box.append(el("div", "No radio found in OpenHop's records for this period.", "card muted"));
    return;
  }
  const b = bucketize(chartData, radio);
  const sum = (a) => a.reduce((s, v) => s + v, 0);
  const per = b.size >= 3600 ? b.size / 3600 + " h" : b.size / 60 + " min";
  const c = colors();

  box.append(heatCard(radio, b, per));

  chartCard(box, "CRC errors and weak packets", radio + ", per " + per + ". Weak: a good CRC but an SNR below " +
    SNR_WEAK + " dB. Many CRC errors without weak packets point to collisions or interference.", {
    type: "bar",
    data: {
      labels: b.labels,
      datasets: [
        lineSet("Weak packets", b.weak, c.amber, "y"),
        { type: "bar", label: "CRC errors", data: b.crc, yAxisID: "y", borderWidth: 0, backgroundColor: c.red,
          barPercentage: 0.9, categoryPercentage: 1 },
      ],
    },
    options: options(c, { y: axis(c, "Count", "left", { beginAtZero: true }) }),
  });

  chartCard(box, "RSSI and SNR of received packets", radio + ", average per " + per + "; " + sum(b.rx) + " packets", {
    type: "line",
    data: {
      labels: b.labels,
      datasets: [lineSet("RSSI (dBm)", b.rssi, c.primary, "yRssi"), lineSet("SNR (dB)", b.snr, c.teal, "ySnr")],
    },
    options: options(c, {
      yRssi: axis(c, "RSSI (dBm)", "left"),
      ySnr: axis(c, "SNR (dB)", "right", { grid: { drawOnChartArea: false } }),
    }),
  });

  bandsCard(box, radio, c);
}

// ---------------------------------------------------------------- Chart.js, as OpenHop draws

// The colours of the page (OpenHop's theme tokens, style.css).
function colors() {
  if (window.Chart) Chart.defaults.font.family = getComputedStyle(document.body).fontFamily; // Inter, as OpenHop
  const s = getComputedStyle(document.documentElement);
  const v = (name) => s.getPropertyValue(name).trim();
  return {
    grid: v("--border"), ticks: v("--fg2"), text: v("--fg"), tooltipBg: v("--card2"),
    primary: v("--accent"), teal: v("--teal"), green: v("--good"), amber: v("--warn"), red: v("--bad"),
  };
}

function lineSet(label, data, color, yAxisID) {
  return { type: "line", label, data, yAxisID, borderColor: color, backgroundColor: color, borderWidth: 2,
    tension: 0.25, pointRadius: 0, pointHoverRadius: 3, spanGaps: true };
}

function axis(c, title, position, extra = {}) {
  return Object.assign({
    type: "linear", position,
    title: { display: true, text: title, color: c.ticks },
    grid: { color: c.grid },
    ticks: { color: c.ticks },
  }, extra);
}

function options(c, yScales) {
  return {
    responsive: true,
    maintainAspectRatio: false,
    animation: false,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { position: "top", labels: { color: c.ticks } },
      tooltip: { backgroundColor: c.tooltipBg, titleColor: c.text, bodyColor: c.text, borderColor: c.grid, borderWidth: 1 },
    },
    scales: Object.assign({
      x: { grid: { color: c.grid }, ticks: { color: c.ticks, maxTicksLimit: 8, maxRotation: 0 } },
    }, yScales),
  };
}

function chartCard(box, title, note, config) {
  const card = el("div", null, "card chart");
  const holder = el("div", null, "chart-box");
  const canvas = el("canvas");
  holder.append(canvas);
  card.append(el("h2", title), el("div", note, "muted small"), holder);
  box.append(card);
  openCharts.push(new Chart(canvas, config));
  return card;
}

// ---------------------------------------------------------------- heat map, as OpenHop's LBT heat map

function heatCard(radio, b, per) {
  const card = el("div", null, "card chart");
  const max = Math.max(0, ...b.heat.flat());
  card.append(el("h2", "SNR of received packets per 2.5 dB band"),
    el("div", radio + ", per " + per + "; " + b.rx.reduce((s, v) => s + v, 0) + " packets with a valid CRC. Rows are " +
      "2.5 dB bands (lower edge); darker means more packets.", "muted small"));
  const grid = el("div", null, "heat-grid");
  grid.style.gridTemplateColumns = "52px repeat(" + b.n + ", minmax(0, 1fr))";
  for (let r = SNR_LABELS.length - 1; r >= 0; r--) { // highest SNR on top
    grid.append(el("div", lowerEdge(SNR_LABELS[r]) + " dB", "heat-label"));
    for (let i = 0; i < b.n; i++) {
      const v = b.heat[r][i];
      const cell = el("div", null, "heat-cell" + (v ? " on" : ""));
      if (v) cell.style.opacity = (0.15 + 0.85 * v / max).toFixed(3);
      cell.title = b.labels[i] + ", SNR " + SNR_LABELS[r] + " dB: " + v + (v === 1 ? " packet" : " packets");
      grid.append(cell);
    }
  }
  grid.append(el("div"));
  const step = Math.max(1, Math.ceil(b.n / 8));
  for (let i = 0; i < b.n; i++) grid.append(el("div", i % step === 0 ? b.labels[i] : "", "heat-time"));
  const scale = el("div", null, "heat-scale");
  scale.append(el("span", "fewer"), el("span", null, "bar"), el("span", "more (most: " + max + (max === 1 ? " packet)" : " packets)")));
  card.append(grid, scale);
  return card;
}

// ---------------------------------------------------------------- oeHoe's own counters

// Good packets and CRC errors per SNR band since oeHoe's last start. OpenHop does not
// know the SNR of a CRC error: such a frame never reaches it. Not stored, no time line.
function bandsCard(box, radio, c) {
  const m = (chartData.runtime.modems || []).find((x) => x.id === radio);
  const rx = (m && m.rx_detail) || {};
  const ok = rx.snr_bands_ok;
  const bad = rx.snr_bands_crc_error;
  const title = "Good packets and CRC errors per SNR band";
  if (!ok || !bad) {
    const card = el("div", null, "card chart");
    card.append(el("h2", title), el("div", "No oeHoe counters for '" + radio + "' (not one of its modems now).", "muted"));
    box.append(card);
    return;
  }
  const labels = SNR_LABELS.filter((l) => l in ok || l in bad);
  const okv = labels.map((l) => ok[l] || 0);
  const badv = labels.map((l) => bad[l] || 0);
  const share = labels.map((l, i) => (okv[i] + badv[i] ? Math.round(1000 * badv[i] / (okv[i] + badv[i])) / 10 : null));
  chartCard(box, title, radio + ", since oeHoe's last start (lower edge of each band). OpenHop never sees a CRC error.", {
    type: "bar",
    data: {
      labels: labels.map((l) => lowerEdge(l) + " dB"),
      datasets: [
        lineSet("CRC errors (% of the band)", share, c.amber, "yShare"),
        { type: "bar", label: "Good packets", data: okv, yAxisID: "y", borderWidth: 0, backgroundColor: c.green },
        { type: "bar", label: "CRC errors", data: badv, yAxisID: "y", borderWidth: 0, backgroundColor: c.red },
      ],
    },
    options: options(c, {
      y: axis(c, "Frames", "left", { beginAtZero: true }),
      yShare: axis(c, "CRC errors (%)", "right", { beginAtZero: true, max: 100, grid: { drawOnChartArea: false } }),
    }),
  });
}
