// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page, tab Log: the last events since oeHoe started, and the end of its log (OpenHop's
// plugin log, GET /api/plugins/logs), with a filter, a search and following along.
"use strict";

const LOG_TAIL = 300;
const LOG_LEVELS = { all: "All", warn: "Warnings and errors", error: "Errors" };
const logView = { level: "all", query: "", follow: false, lines: [], timer: 0, built: false };

async function loadLog() {
  const box = $("#tab-log");
  const rt = page.runtime || {};
  const events = (rt.events || []).slice().sort((a, b) => (b.at || 0) - (a.at || 0));
  const search = h("input", { type: "search", placeholder: "Search the log", "aria-label": "Search the log", value: logView.query });
  search.addEventListener("input", () => { logView.query = search.value; drawLog(); });
  const follow = h("input", { type: "checkbox", class: "switch", "aria-label": "Follow" });
  follow.checked = logView.follow;
  follow.addEventListener("change", () => { logView.follow = follow.checked; followLog(); });
  const levels = h("div", { class: "choice", role: "group", id: "log-levels", "aria-label": "Lines to show" });
  const drawLevels = () => levels.replaceChildren(...Object.entries(LOG_LEVELS).map(([k, t]) =>
    h("button", { type: "button", "aria-pressed": String(k === logView.level), onclick: () => { logView.level = k; drawLevels(); drawLog(); } }, t)));
  drawLevels();
  const pre = h("pre", { class: "log", id: "log", tabindex: "0" });
  const evSec = section("Events", "The last events", eventsNote(events, rt.hw_events), true);
  evSec.append(events.length ? eventList(events) : h("p", "empty-panel", "No events since oeHoe started."));
  const logSec = section("Log", "The end of oeHoe's log", h("div", { class: "sub", id: "log-note" }));
  logSec.append(h("div", "log-bar", search, levels,
    h("label", null, follow, "Follow"),
    h("button", { type: "button", class: "button light small", onclick: () => fetchLog() }, "Reload"),
    h("button", { type: "button", class: "button light small", onclick: downloadLog }, "Download")), pre);
  box.replaceChildren(pageHead("Log", "Events and log", null, h("div", "meta", h("div", null, "oeHoe " + (rt.version || "")), h("div", null, "the last " + LOG_TAIL + " lines"))),
    evSec, logSec);
  await fetchLog();
  followLog();
}

async function fetchLog() {
  try {
    const res = await api("/api/plugins/logs?id=" + ID + "&tail=" + LOG_TAIL);
    logView.lines = res.lines || [];
    showError(null, "log");
  } catch (err) {
    showError(new Error("Could not read the log: " + String(err.message || err)), "log", fetchLog);
    return;
  }
  drawLog();
}

// The level of a line: "2026-12-20 22:04:07,123 WARNING oehoe.core: ..." (the format of oeHoe's log).
const levelOf = (line) => { const m = line.match(/^\S+ \S+ (DEBUG|INFO|WARNING|ERROR|CRITICAL) /); return m ? m[1] : null; };

// The lines to show, each with its level: [[line, level], ...]. A line without a level (the lines of a traceback
// under an error) belongs to the last line that had one, for the filter and for its colour.
function logRows(lines, level, query) {
  const q = query.trim().toLowerCase();
  let last = null;
  return lines.map((line) => [line, (last = levelOf(line) || last)]).filter(([line, lvl]) => {
    if (level === "warn" && !(lvl === "WARNING" || lvl === "ERROR" || lvl === "CRITICAL")) return false;
    if (level === "error" && !(lvl === "ERROR" || lvl === "CRITICAL")) return false;
    return !q || line.toLowerCase().includes(q);
  });
}

function drawLog() {
  const pre = $("#log");
  if (!pre) return;
  const atEnd = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
  const q = logView.query.trim().toLowerCase();
  const shown = logRows(logView.lines, logView.level, logView.query);
  pre.replaceChildren(...shown.map(([line, lvl]) => {
    const node = h("span", lvl === "WARNING" ? "r-warn" : lvl === "ERROR" || lvl === "CRITICAL" ? "r-bad" : null);
    if (q) {
      let rest = line;
      let i;
      while ((i = rest.toLowerCase().indexOf(q)) >= 0) {
        node.append(rest.slice(0, i), h("mark", null, rest.slice(i, i + q.length)));
        rest = rest.slice(i + q.length);
      }
      node.append(rest);
    } else node.append(line);
    return [node, "\n"];
  }).flat());
  if (!shown.length) pre.append(h("span", "t-muted", logView.lines.length ? "No line matches." : "The log is empty."));
  const note = $("#log-note");
  if (note) note.textContent = shown.length === logView.lines.length ? count(logView.lines.length, "line") : shown.length + " of " + count(logView.lines.length, "line");
  if (atEnd || logView.follow) pre.scrollTop = pre.scrollHeight;
}

function followLog() {
  clearInterval(logView.timer);
  if (logView.follow) logView.timer = setInterval(() => { if (page.tab === "log") fetchLog(); else clearInterval(logView.timer); }, 5000);
}

function downloadLog() {
  const blob = new Blob([logView.lines.join("\n") + "\n"], { type: "text/plain" });
  const a = h("a", { href: URL.createObjectURL(blob), download: "oehoe-log.txt" });
  document.body.append(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}
