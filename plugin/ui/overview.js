// SPDX-FileCopyrightText: 2026 Hans van Meer
// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// oeHoe plugin page, tab Overview: in one look whether all is well, what needs attention, what each channel
// receives, and the board at a glance. The details are on the other tabs; those of a board without a tab of its own are
// here.
"use strict";

const STATES = {
  running: ["Running", "good"],
  starting: ["Starting", "warn"],
  stopped: ["Stopped", "warn"],
  config_error: ["Error in the settings", "bad"],
  setup_needed: ["The Pi needs a setting", "bad"],
  start_failed: ["Could not start", "bad"],
  restored: ["OpenHop's own radios restored", "warn"],
  restore_failed: ["OpenHop's own radios not restored", "bad"],
};
// What OpenHop says of the plugin (GET /api/plugins/oehoe: state), when oeHoe no longer writes its own state.
const pluginSaid = () => String(((page.link || {}).plugin || {}).state || "").toUpperCase();
// The state when what the page shows is not of now (page.link): that comes before anything oeHoe last wrote.
function linkState() {
  const link = page.link;
  if (!link) return null;
  if (link.kind === "offline") return ["No connection with OpenHop", "bad"];
  if (link.kind === "login") return ["Not logged in to OpenHop", "warn"];
  return { DISABLED: ["oeHoe is switched off in OpenHop", "warn"], STOPPED: ["oeHoe is stopped", "bad"],
    FAILED: ["oeHoe has stopped", "bad"], STARTING: ["oeHoe is starting", "warn"], STOPPING: ["oeHoe is stopping", "warn"],
  }[pluginSaid()] || ["oeHoe does not report its state", "bad"];
}
// The same, as something that needs attention: what happened and what to do.
function linkItem(rt) {
  const link = page.link;
  if (!link) return null;
  const from = rt.updated ? "What this page shows is from " + fmtMoment(rt.updated) + ". " : "";
  if (link.kind === "offline") {
    return { tone: "bad", what: "This page gets no answer from OpenHop",
      text: from + "It keeps trying. If this stays, look whether the Pi can be reached and whether OpenHop runs."
        + (link.error ? " (The answer was: " + link.error + ".)" : "") };
  }
  if (link.kind === "login") {
    return { tone: "warn", what: "Your login of OpenHop has ended", text: from + "Log in to OpenHop in another tab, then reload this page." };
  }
  const code = (link.plugin || {}).last_exit_code;
  const ended = isNum(code) && code !== 0 ? "It ended with exit code " + code + ". " : "";
  const said = pluginSaid();
  if (said === "DISABLED") {
    return { tone: "warn", what: "oeHoe is switched off in OpenHop: nothing is received or sent",
      text: from + "Switch it on in OpenHop: Plugins, then Enable at oeHoe." };
  }
  if (said === "STOPPED") {
    return { tone: "bad", what: "oeHoe is stopped: nothing is received or sent", text: from + ended + "Choose Start oeHoe above.",
      link: ["log", "Log"] };
  }
  if (said === "FAILED") {
    return { tone: "bad", what: "oeHoe kept stopping, and OpenHop gave up starting it: nothing is received or sent",
      text: from + ended + "The log says why. Then choose Start oeHoe above.", link: ["log", "Log"] };
  }
  if (said === "STARTING" || said === "STOPPING") return { tone: "warn", what: "oeHoe is " + said.toLowerCase(), text: from };
  if (said === "RUNNING") {
    return { tone: "bad", what: "oeHoe runs, but no longer writes its state",
      text: from + "The log may say why, for example an SD card that is full. Choose Restart oeHoe above.", link: ["log", "Log"] };
  }
  return { tone: "bad", what: "oeHoe no longer writes its state", text: from + "Look under Plugins in OpenHop whether it runs.",
    link: ["log", "Log"] };
}
const stateOf = (rt) => linkState() || STATES[rt.state] || [rt.state || "Unknown", "warn"];
// Only an oeHoe that runs reports its hardware and its channels. Without them (not logged in, starting, a setting that
// is missing) every tab says that there is no data, and nothing that reads as a state.
const reports = (rt) => !!rt.hardware;
const NO_REPORT = "No data from oeHoe.";
// What a tab says then. After "Restore OpenHop's own radios" there is nothing to report, and that is what was asked
// for: the tab says so, and how to get the hardware back. short: for a second place on the same tab.
const notUsed = (rt) => rt.state === "restored" && !page.link;
const noReport = (rt, short) => (!notUsed(rt) ? NO_REPORT : short ? "Not in use."
  : "Not in use: oeHoe gave OpenHop its own radio settings back. To use this hardware again, set \"Radios in OpenHop\" under Settings to \"Managed by oeHoe\".");

const NOTICE_GROUPS = {
  gps: { title: "The GPS needs a setup" },
  rf: { title: "The RF centre is too close to channel E or G" },
  radio_b: { title: "Channel G receives nothing" },
  spi: { title: "An old SPI setting is still on this Pi" },
  pi: { title: "A setting of this Pi is not active" },
};

// Problems and notices of the plugin, those with the same remedy together: one command, asked for once. A remedy is a
// command for the Pi ("sudo ..."), alone in its box so that it can be copied as it is, or a sentence.
function remedyItems(list, tone, prefix, titleOf) {
  const same = new Map();
  for (const p of list || []) {
    const key = JSON.stringify([titleOf(p), p.fix, p.then || ""]);
    same.set(key, [...(same.get(key) || []), p]);
  }
  return [...same.values()].map((ps) => {
    const { fix, then } = ps[0];
    const title = titleOf(ps[0]);
    const command = /^sudo /.test(fix || "");
    return {
      tone,
      what: ps.length > 1 ? title || "The Pi is not ready for this board yet" : (title ? title + ": " : "") + ps[0].problem,
      lines: ps.length > 1 ? ps.map((p) => p.problem) : [],
      how: prefix, code: command ? fix : null, then: then ? ", " + then + "." : "", text: command ? null : fix,
    };
  });
}

// A setting from OpenHop that this hardware cannot do, with what OpenHop asked for and why.
function refusedReasons(m) {
  return (m.refused.reasons || [m.refused.reason]).map((x) => String(x).replace(/^channel '[^']*': /, ""));
}
function refusedText(m) {
  const r = m.refused;
  return (r.request ? "OpenHop asks for " + r.request + "; " : "") + "refused: " + refusedReasons(m).join("; ");
}

// What a refused setting means for the channel. A change while OpenHop is connected leaves it on its old settings. After a
// restart of OpenHop it is refused again at the start: OpenHop then closes the connection and does not use the channel.
function afterRefusal(m, kept) {
  return m.connected ? "The channel keeps " + kept + "."
    : "OpenHop does not use this channel until you change it: it receives and sends nothing.";
}

// Why a channel sends nothing, in a few words, or null when it transmits: the switch "Receive only", transmitting switched
// off for this channel in the settings file (tx: false), or settings that the board receives but cannot send (tx_problem).
function noTx(m, rt) {
  if (rt.receive_only) return "receive only";
  if (m.tx_problem) return "cannot send these settings";
  return m.transmits === false ? "switched off for this channel" : null;
}

// The settings that a channel works with now, in one line.
function channelSetup(m, rt, between = ", ") {
  return [fmtMHz(m.frequency_hz), fmtKHz(m.bandwidth_hz), m.spreading_factor ? "SF" + m.spreading_factor : null,
    m.coding_rate ? "CR 4/" + m.coding_rate : null, isNum(m.tx_power_dbm) && !noTx(m, rt) ? m.tx_power_dbm + " dBm" : null]
    .filter(Boolean).join(between);
}

// What OpenHop does with its radios. oeHoe writes them into OpenHop's configuration when it starts, and OpenHop reads
// that at its own restart. With two radios OpenHop sends on one of them ("default") or on both ("bridge"): oeHoe sets
// that at its start by the channels as they were then, so a channel that changed in OpenHop since may ask for the other.
function openhopItems(rt) {
  const oh = rt.openhop || {};
  const items = [];
  if (oh.error) items.push({ tone: "bad", what: "Radios in OpenHop: " + oh.error });
  if (String(oh.restart || "").startsWith("failed")) {
    items.push({ tone: "bad", what: "OpenHop was not restarted: it still works with the radio settings it had",
      lines: ["oeHoe asked for the restart and got: " + String(oh.restart).replace(/^failed:?\s*/, "") + "."],
      how: "On the Pi: ", code: "sudo systemctl restart openhop-repeater",
      then: " This notice goes when OpenHop has restarted." });
  }
  const f = oh.fabric, ms = rt.modems || [];
  if (f && !f.fixed && ms.length === 2 && ms.every((m) => m.connected && !m.refused)) {
    const same = ["frequency_hz", "bandwidth_hz", "spreading_factor"].every((k) => ms[0][k] === ms[1][k]);
    const names = "Channels " + ms.map((m) => m.channel || m.id).join(" and ");
    if (f.one_channel && f.by_oehoe && !same) {
      items.push({ tone: "warn", what: names + " are no longer the same, but OpenHop still sends on one of them only",
        text: "oeHoe chose that when both had the same settings. Restart oeHoe (the button above): it then lets OpenHop repeat on both, and restarts OpenHop for that (about a minute)." });
    } else if (!f.one_channel && f.tx_mode === "bridge" && same) {
      items.push({ tone: "warn", what: names + " have the same settings now: OpenHop sends every repeat twice",
        text: "Restart oeHoe (the button above): it then lets OpenHop send on one of the two, and restarts OpenHop for that (about a minute)." });
    }
  }
  return items;
}

// Everything that needs attention, most serious first: [{tone, what, lines, how, code, then, text, link: [tab, text, id]}].
// A board with an overall state says itself what is wrong (its findings); of another one the values are looked at here.
function attentionItems(rt) {
  const items = [];
  if (linkItem(rt)) items.push(linkItem(rt));
  // What the state is about, in the colour of that state (a restore that was asked for is no error).
  if (rt.error) items.push({ tone: stateOf(rt)[1] === "good" ? "warn" : stateOf(rt)[1], what: errorText(rt.error), text: rt.hint || "" });
  items.push(...remedyItems(rt.problems, "bad", "On the Pi: ", () => ""));
  // What oeHoe read in another way than the settings say: a value that cannot work, or one that an older version took.
  // oeHoe runs with the nearest value that works and says here which, until the setting is put right.
  const read = (rt.notices || []).filter((p) => p.group === "settings");
  if (read.length) {
    items.push({ tone: "warn", what: read.length === 1 ? "A setting is not used as it is written"
      : read.length + " settings are not used as they are written",
      lines: read.map((p) => p.problem + "."), text: read[0].fix, link: ["settings", "Settings"] });
  }
  // A radio that anyone on the network can use as OpenHop: said as it is, with the way to the tokens.
  for (const p of (rt.notices || []).filter((n) => n.group === "network")) {
    items.push({ tone: "warn", what: p.problem, text: p.fix, link: ["settings", "Settings"] });
  }
  items.push(...remedyItems((rt.notices || []).filter((p) => !["settings", "network"].includes(p.group)), "warn", "Once, on the Pi: ",
    (p) => (NOTICE_GROUPS[p.group || "gps"] || { title: "Note" }).title));
  const failed = rt.change_failed && rt.change_failed.attempts ? rt.change_failed : null;
  for (const m of rt.modems || []) {
    const name = "Channel " + (m.channel || "?") + " (" + m.id + ")";
    if (failed && m.change_waiting) {
      // For as long as it is so: the radio is on the old settings while OpenHop shows the new ones.
      items.push({ tone: "bad", what: name + ": the new settings from OpenHop could not be applied",
        text: upFirst(String(failed.reason || "the radio did not take them")).replace(/\.$/, "") + ". oeHoe tried " + count(failed.attempts, "time")
          + " and tries again every " + fmtDuration(failed.retry_s) + ". Until it works the channel keeps " + channelSetup(m, rt)
          + ", while OpenHop shows the new settings.",
        link: ["log", "Log"] });
    }
    if (m.refused) {
      items.push({ tone: "bad", what: name + ": OpenHop asks for a setting this hardware cannot do",
        text: refusedReasons(m).join("; ") + ". " + afterRefusal(m, channelSetup(m, rt))
          + " Change it in OpenHop (Configuration, Radio Hardware). What this channel can do is under Radios, at the channel.",
        link: ["radios", "Radios"] });
    } else if (!m.connected && m.unauthorized) {
      // oeHoe refuses the connections of OpenHop for the token: that stays so until one of the two is changed.
      items.push({ tone: "bad", what: name + " is not connected: OpenHop comes "
          + (m.unauthorized.why === "wrong token" ? "with another token than this channel has" : "without the token of this channel"),
        text: "oeHoe refused " + count(m.unauthorized.count, "connection") + ". Set the same token for this radio in OpenHop "
          + "(Configuration, Radio Hardware), or take the token off this channel under More on the Settings tab.",
        link: ["settings", "Settings"] });
    } else if (m.connected && m.unauthorized) {
      // OpenHop is connected with the token, so this is something else: a second OpenHop, or someone who tries tokens.
      const age = m.unauthorized.age_s;
      items.push({ tone: "warn", what: name + ": something else tried to connect, and was refused",
        text: "OpenHop is connected with the token. Since then oeHoe refused " + count(m.unauthorized.count, "other connection")
          + ", the last one " + (m.unauthorized.why === "wrong token" ? "with another token" : "without the token")
          + (isNum(age) ? ", " + (age < 2 ? "just now" : fmtDuration(age) + " ago") : "")
          + ". That is a second program on port " + m.port + ": a second OpenHop with other settings, or someone who tries tokens. "
          + "A long random token (16 characters or more) cannot be guessed.",
        link: ["log", "Log"] });
    } else if (!m.connected) {
      items.push({ tone: "warn", what: name + " is not connected to OpenHop",
        text: "OpenHop is not connected to " + (m.address || "127.0.0.1:" + m.port) + " now. After a restart of OpenHop or of oeHoe "
          + "that takes up to a minute. If it stays, look at the radio in OpenHop (Configuration, Radio Hardware)." });
    }
    if (m.tx_problem && !rt.receive_only) {
      // Settings that the board receives but cannot send: the channel works as a receiver, and OpenHop's packets are refused.
      items.push({ tone: "warn", what: name + " receives, but does not transmit",
        text: upFirst(String(m.tx_problem)).replace(/\.$/, "") + ". oeHoe refuses the packets of OpenHop for this channel"
          + (m.tx_refused ? " (" + fmtInt(m.tx_refused) + " so far)" : "") + ". To transmit on it, choose other settings for this "
          + "radio in OpenHop (Configuration, Radio Hardware).",
        link: ["radios", "Radios"] });
    }
  }
  const hw = rt.hardware || {};
  const why = restartWhy(hw);
  const managed = typeof hw.pktfwd_running === "boolean"; // not when it is started outside oeHoe
  // The limit of an hour holds a restart back: then say when oeHoe tries again.
  const held = isNum(hw.restart_wait_s)
    ? "oeHoe restarted it as often as it does by itself in one hour, and tries again in " + fmtDuration(Math.max(60, hw.restart_wait_s))
      + ". If this goes on, check the LoRa module and its power supply."
    : null;
  if (hw.pktfwd_running === false) { // also for a few seconds between a stop and its restart
    const again = hw.restart_limit_per_hour === 0 ? "oeHoe does not start it again by itself (restart_limit_per_hour is 0): use Restart oeHoe above."
      : "oeHoe starts it again.";
    items.push({ tone: "bad", what: "lora_pkt_fwd is not running: nothing is received or sent",
      text: held || (why ? upFirst(why) + ". " : "") + again, link: ["log", "Log"] });
  } else if (hw.link_up === false) {
    items.push({ tone: "bad", what: "lora_pkt_fwd does not answer: nothing is received or sent",
      text: (isNum(hw.last_pull_data_age_s) ? "Its last sign of life was " + fmtDuration(hw.last_pull_data_age_s) + " ago. " : "It gave no sign of life yet. ")
        + (held || (managed ? "oeHoe restarts it if this goes on." : "It is started outside oeHoe: restart it there.")),
      link: ["log", "Log"] });
  }
  if (hw.restarts_last_hour && !held) { // the restarts after a fault, so the reason of the last of those
    const fault = hw.last_fault_why || why;
    items.push({ tone: "warn", what: "lora_pkt_fwd restarted " + count(hw.restarts_last_hour, "time") + " in the last hour",
      text: fault ? "The last time because " + fault + "." : "", link: ["log", "Log"] });
  }
  const health = healthOf(rt);
  for (const r of (!health && hw.radios) || []) {
    if (r.state === "error") items.push({ tone: "bad", what: "Radio " + r.channel + ": " + (r.error || "error"), link: ["radios", "Radios"] });
    else if (r.stuck) items.push({ tone: "warn", what: "Radio " + r.channel + " seems stuck", text: "oeHoe sets it up again.", link: ["radios", "Radios"] });
    if ((r.device_errors || []).length) {
      items.push({ tone: "warn", what: "Radio " + r.channel + " reports device errors: " + r.device_errors.join(", "), link: ["radios", "Radios"] });
    }
  }
  const bp = rt.board_page;
  const tabName = (bp && bp.title) || "Board"; // of the board
  if (bp && bp.summary && (bp.summary.tone === "warn" || bp.summary.tone === "bad")) {
    items.push({ tone: bp.summary.tone, what: tabName + ": " + bp.summary.text,
      text: bp.summary.detail && bp.summary.detail !== "no reasons" ? bp.summary.detail : "", link: ["board", tabName] });
  }
  for (const c of (health && health.checks) || []) {
    for (const f of c.findings || []) {
      items.push(Object.assign({ tone: f.tone, what: c.label + " · " + f.text, link: ["board", tabName, "check-" + c.id] }, helpFor(f)));
    }
  }
  const whole = healthAlarm(rt);
  if (whole && !(whole.checks || []).some((c) => (c.findings || []).length)) { // about all checks together: they stopped
    items.push({ tone: whole.tone, what: whole.detail || whole.text, link: ["log", "Log"] });
  }
  for (const g of (!health && bp && bp.groups) || []) {
    for (const it of g.items || []) {
      if (it.tone !== "bad" && !it.attention) continue;
      items.push({ tone: it.tone, what: g.title + ": " + it.label + " " + (it.value ?? ""), text: it.note || "", link: ["board", tabName] });
    }
  }
  for (const line of ((!health && bp && bp.settings && bp.settings.status) || [])) {
    if (line.tone === "warn" || line.tone === "bad") items.push({ tone: line.tone, what: line.text, link: ["settings", "Settings"] });
  }
  // The frame log is switched on and is not written: it could not be opened, it is full, or the last lines were lost.
  const fl = rt.frame_log || {};
  const said = new Set(); // the kinds of events that a line above already tells
  if (fl.error) {
    items.push({ tone: "warn", what: "The frame log is not written", text: fl.error + ".", link: ["settings", "Settings"] });
    said.add("frame_log_failed");
  } else if (fl.full) {
    items.push({ tone: "warn", what: "The frame log is full and has stopped", text: "Move or remove the file on the Pi, then restart oeHoe.",
      link: ["settings", "Settings"] });
  } else if (fl.lost_now) {
    items.push({ tone: "warn", what: "The frame log is not written now", link: ["settings", "Settings"],
      text: (fl.lost_why ? fl.lost_why + ": " : "") + lastLost(fl.lost_now) + "." });
  }
  items.push(...openhopItems(rt));
  const hour = Date.now() / 1000 - 3600;
  const recent = (rt.events || []).filter((e) => (e.severity === "error" || e.severity === "warning") && isNum(e.at) && e.at > hour
    && !said.has(e.kind));
  if (recent.length) {
    const errors = recent.filter((e) => e.severity === "error").length;
    const last = recent.reduce((a, b) => (b.at >= a.at ? b : a));
    items.push({ tone: errors ? "bad" : "warn", link: ["log", "Log"],
      what: (errors ? count(errors, "error") : count(recent.length, "warning")) + " in the last hour",
      text: kindWords(last.kind) + ": " + eventShort(last.detail) + (repeats(last) ? " (" + repeats(last) + ")" : "") });
  }
  const order = { bad: 0, warn: 1, info: 2, muted: 3, good: 4 };
  return items.sort((a, b) => order[a.tone] - order[b.tone]);
}

// "the last line was lost", "the last 7 lines were lost": of a frame log that cannot be written at this moment.
const lastLost = (n) => (n === 1 ? "the last line was lost" : "the last " + fmtInt(n) + " lines were lost");

function renderOverview(rt) {
  const box = $("#tab-overview");
  const [name, detail] = boardName(rt.board);
  const up = !page.link && rt.uptime_s !== undefined; // not of a state that is not of now
  const meta = h("div", "meta",
    h("div", null, "oeHoe ", h("b", null, rt.version || "–")),
    h("div", null, rt.region ? "Region " : null, rt.region ? h("b", null, rt.region) : null,
      up ? " · up " : null, up ? h("b", null, fmtDuration(rt.uptime_s)) : null));
  const parts = [pageHead("Overview", name, detail, meta)];

  // the state in one look
  const items = attentionItems(rt);
  const [stateText, stateTone] = stateOf(rt);
  const worst = items.length ? items[0].tone : stateTone;
  const tone = stateTone !== "good" ? stateTone : worst === "bad" || worst === "warn" ? worst : "good";
  const health = healthOf(rt), alarm = healthAlarm(rt);
  const title = stateTone !== "good" ? stateText
    : alarm && alarm.tone === tone ? alarm.text
      : items.length ? stateText + " · " + (items.length === 1 ? "one thing needs" : items.length + " things need") + " attention"
        : health && health.tone !== "good" ? stateText + " · " + health.text.toLowerCase() : stateText + ", all good";
  const modems = rt.modems || [];
  const on = modems.filter((m) => m.connected).length;
  const sends = ((health || {}).checks || []).find((c) => c.id === "transmitter");
  const facts = [
    !reports(rt) ? (notUsed(rt) ? "the hardware is not used" : "no data from oeHoe")
      : modems.length ? (on === modems.length ? count(on, "channel") + " in OpenHop" : on + " of " + count(modems.length, "channel") + " connected") : "no channels",
    !reports(rt) ? null : rt.receive_only ? "receive only" : sends && sends.tone === "bad" ? null
      : modems.length && modems.every((m) => noTx(m, rt)) ? "not transmitting" : "transmitting",
    rt.updated ? (page.link ? "as of " + fmtMoment(rt.updated) : "updated " + fmtClock(rt.updated)) : null,
  ].filter(Boolean).join(" · ");
  parts.push(h("div", "state", turning("state", tone, true), h("div", "text", h("h2", null, title), h("p", null, facts)),
    h("div", "actions", restartControls())));
  if (health) parts.push(checksLine(health));
  if (items.length) {
    const ul = h("ul", "attention");
    for (const it of items) {
      const [tab, text, id] = it.link || [];
      ul.append(h("li", null, icon(it.tone), h("div", "what", it.what),
        tab ? h("a", { class: "goto link", href: "#" + tab, onclick: id ? (ev) => { ev.preventDefault(); goTo(tab, id); } : null },
          text + " ", h("i", null, "→")) : h("span"),
        ...(it.lines || []).map((line) => h("div", "howto", line)), howto(it)));
    }
    parts.push(ul);
  }

  // the channels
  const chans = section("Channels", "What each channel receives", "Since oeHoe's last start; RSSI and noise floor at the antenna connector.");
  const grid = h("div", modems.length > 1 ? "grid two" : "stack");
  for (const m of modems.slice().sort((a, b) => String(a.channel).localeCompare(String(b.channel)))) grid.append(channelPanel(m, rt)); // channel A before B
  if (!modems.length) grid.append(h("p", "empty-panel", reports(rt) ? "No channel is on. Switch one on under Settings." : noReport(rt)));
  chans.append(grid);
  parts.push(chans);

  // the board at a glance, with a link to its own tab, or else with its details
  const boardFigures = boardOverview(rt);
  const boardGroups = boardDetails(rt);
  if (boardFigures.length || boardGroups.length) {
    const own = rt.board_page ? rt.board_page.title || "Board" : null;
    const sec = section(own || "Board", "At a glance", own ? tabLink("board", own + " details") : null);
    const row = h("div", "figures glance" + (boardFigures.length % 5 ? "" : " five")); // ten stand in two rows of five
    for (const f of boardFigures) row.append(figure(f.label, f.value, Object.assign({ key: "board:" + f.label, seg: 30 }, f)));
    if (boardFigures.length) sec.append(row);
    if (boardGroups.length) sec.append(h("div", "grid cols details", columns(boardGroups.map(groupPanel))));
    parts.push(sec);
  }

  // the last events
  const events = (rt.events || []).slice().sort((a, b) => (b.at || 0) - (a.at || 0)).slice(0, 5);
  if (events.length) {
    const sec = section("Events", "Recently", tabLink("log", "All events and the log"));
    sec.append(eventList(events));
    parts.push(sec);
  }
  box.replaceChildren(...parts);
}

// What the overall state of a board comes from, in one line: each check with its sign, and a link to it.
function checksLine(health) {
  return h("div", "checks-line", (health.checks || []).map((c) => h("a", { class: toneOf(c.tone), href: "#board",
    onclick: (ev) => { ev.preventDefault(); goTo("board", "check-" + c.id); } }, turning("check:" + c.id, c.tone), h("span", { text: c.label }))));
}

// A status sign that turns one corner of its decagon, once, when its state is another than at the last drawing (motion.js).
function turning(key, tone, big) {
  const sign = icon(tone, big);
  if (motion.turned(key, toneOf(tone))) sign.classList.add("turn");
  return sign;
}

// The live part of a channel (motion.js): the strip of what was on the air, by the clock, and the level of each frame.
// Only with an oeHoe that gives the moments of its frames (recent in runtime.json).
function channelLive(m, rt, radio, second) {
  const recent = rt.recent;
  const index = (rt.modems || []).indexOf(m);
  if (!recent || !Array.isArray(recent.entries) || index < 0) return null;
  const [first, mirror] = !second ? ["Received", null]
    : second.side ? ["Channel " + m.channel, "Channel E"] : ["Radio " + (radio ? radio.channel : "B"), "Radio " + second.channel];
  const sends = !noTx(m, rt);
  const lanes = [{ kind: "first", label: first }];
  if (mirror) lanes.push({ kind: "second", label: mirror });
  lanes.sort((a, b) => a.label.localeCompare(b.label)); // radio A before radio B, whichever has the channel
  if (sends) lanes.push({ kind: "sent", label: "Sent" });
  // The two drawings in words, for who cannot see them: what the list of oeHoe holds for this channel now.
  const col = {};
  (recent.fields || []).forEach((name, i) => { col[name] = i; });
  const mine = recent.entries.filter((e) => e[col.modem] === index);
  const by = (second) => mine.filter((e) => !!e[col.second] === second);
  const of = (list, kind) => list.filter((e) => e[col.kind] === kind).length;
  const alone = (second) => by(second).filter((e) => e[col.kind] === "frame" && e[col.other] === 0).length; // the other one missed these
  const only = alone(true), onlyFirst = mirror ? alone(false) : 0;
  const span = fmtDuration(isNum(recent.covers_s) ? recent.covers_s : recent.keep_s);
  const errors = of(by(false), "crc"), errors2 = of(by(true), "crc");
  const air = motion.live("air:" + m.id, "overview", airPiece);
  air.set({ modem: index, lanes, names: (rt.modems || []).map((x) => x.id), words: "On the air in the last " + span + ": " + count(of(by(false), "frame") + only, "frame") + " received"
    + (onlyFirst ? ", " + onlyFirst + " of them only by " + first : "") + (mirror && only ? ", " + only + " of them only by " + mirror : "")
    + "; " + (mirror ? count(errors, "CRC error") + " at " + first + " and " + errors2 + " at " + mirror : count(errors, "CRC error"))
    + (sends ? "; " + count(of(mine, "sent"), "packet") + " sent" : "") + "." });
  const lastOf = (second) => by(second).filter((e) => (e[col.kind] === "frame" || e[col.kind] === "crc") && isNum(e[col.rssi_dbm])).pop();
  const dbm = (e) => minus(fmtRounded(e[col.rssi_dbm], 1)) + " dBm";
  const names = lanes.filter((l) => l.kind !== "sent").map((l) => [l.label, l.kind === "second"]);
  const last = names.map(([name, second]) => [name, lastOf(second)]).filter(([, e]) => e);
  // The last frame and the noise floor of each receiver: a radio of its own reports them itself, for the channel of an
  // SX1302 board oeHoe knows them of the channel.
  const own = (r, m) => ({ noise: r && isNum(r.noise_floor_connector_dbm) ? r.noise_floor_connector_dbm : m ? m.noise_floor_dbm : null,
    rssi: r && isNum(r.last_rssi_connector_dbm) ? r.last_rssi_connector_dbm : m ? m.last_rssi_dbm : null,
    snr: r && isNum(r.last_rssi_connector_dbm) ? r.last_snr_db : m ? m.last_snr_db : null });
  // the three scales under the strip; why a receiver has no noise floor (an SX1302 board measures it before it sends, or
  // takes it from weak frames)
  const rows = lanes.filter((l) => l.kind !== "sent").map((l) => {
    const apart = l.kind === "second" && second.side;
    return Object.assign({ kind: l.kind, label: l.label }, l.kind === "second" ? own(apart ? null : second, null) : own(radio, m),
      { why: apart ? ["not measured apart for " + l.label.replace(/^C/, "c"), "not measured apart"] : radio ? ["not measured yet"]
        : ["not known yet: comes with the first weak frame" + (sends ? " or transmission" : ""), "comes with a weak frame", "not known yet"] });
  });
  const dbs = (e) => minus(fmtRounded(e[col.snr_db], 2)) + " dB";
  const each = (say) => last.map(([name, e]) => say(e) + (mirror ? " at " + name : "")).join(" and ");
  const known = rows.filter((r) => isNum(r.noise)).map((r) => minus(fmtRounded(r.noise, 1)) + " dBm" + (mirror ? " at " + r.label : ""));
  const none = "none in the last " + span + ".";
  const scale = (what, words) => {
    const p = motion.live(what + ":" + m.id, "overview", () => scalePiece(what));
    p.set({ modem: index, rows, words });
    return p.node;
  };
  const mark = (kind, text) => h("span", null, h("i", "mark " + kind), text);
  const others = sends && (rt.modems || []).some((x) => x !== m && !noTx(x, rt));
  const legend = h("div", "legend", mark("", "received"), mark("crc", "CRC error"), mark("header", "header error"),
    sends ? mark("sent", "sent") : null, others ? mark("elsewhere", "sent on another channel") : null,
    mirror ? mark("only", "only " + names[0][0] + " or only " + names[1][0] + " had it") : null);
  const size = (kind, text) => h("span", null, h("i", { class: "size " + kind, "aria-hidden": "true" }, h("i"), h("i")), text);
  const about = "Each bar is one frame, at the moment it came in. The taller the bar, the better its SNR: how far the frame stood out of the "
    + "noise. The wider the bar, the longer the frame was on the air. Point at a bar to read what it was: the strip stands still until "
    + "you leave it. "
    + (sends ? "Every channel shows what it sends itself" + (others ? ", and as an open bar what goes out on another channel: the board has one "
      + "antenna, so it receives nothing on any channel while it sends. " : ". ") : "")
    + "The strip runs about 7 s behind the radio, because this page reads oeHoe every 5 s; when no reading comes it stands still and "
    + "says for how long.";
  const aboutRssi = "How strong each frame came in, at the antenna connector: every frame leaves a tick at its RSSI that fades in two minutes, "
    + "and the pointer goes there while the frame comes in. The shaded part is noise, up to the noise floor. The number is of the last "
    + "frame, also one with a CRC error.";
  const aboutSnr = "How far each frame stood out of the noise. LoRa can receive a frame that is weaker than the noise: its SNR is negative then, "
    + "in the shaded part. The number is of the last frame, also one with a CRC error.";
  const aboutNoise = "The level at the antenna connector when nobody sends; the lower, the weaker the frames that can be received. Every tick is "
    + "a value of the last two minutes: ticks close together mean that the noise is steady.";
  const head = (name, tip) => h("div", "air-head second", h("div", "f-label", name, info(tip)));
  return h("div", "live-box", h("div", "air-head", h("div", "f-label", "On the air", info(about)), legend), air.node,
    h("div", "sizes", size("tall", "taller = better SNR"), size("wide", "wider = longer on the air")),
    head("Signal strength (RSSI)", aboutRssi),
    scale("rssi", "How strong the frames came in, at the antenna connector: " + (last.length ? "the last one at " + each(dbm) + "." : none)),
    head("Signal to noise (SNR)", aboutSnr),
    scale("snr", "How far the frames stood out of the noise: " + (last.length ? "the last one by " + each(dbs) + "." : none)),
    head("Noise floor", aboutNoise),
    scale("noise", "The noise floor at the antenna connector: " + (known.length ? known.join(" and ") + "." : "not known.")));
}

// One channel: what it is, whether OpenHop uses it, and what it receives and sends.
function channelPanel(m, rt) {
  const radio = ((rt.hardware || {}).radios || []).find((r) => r.receiver === m.receiver);
  const second = mirrorsOf(rt).find((r) => r.second_receiver_of === m.id);
  const rxd = m.rx_detail || {};
  const txd = m.tx_detail || {};
  const status = m.refused ? st("bad", "settings refused") : m.connected ? st("good", "in OpenHop") : st("warn", "not connected");
  const chip = radio ? radio.label.replace(/^radio/, "Radio") : receiverName(m.receiver, rt);
  // A channel that hears nothing while another one does: said for as long as it lasts, and calmly, as nobody may send here.
  const quiet = isNum(m.silent_s) ? h("span", "st muted", h("span", { text: "nothing heard for " + fmtDuration(m.silent_s) }),
    info("No frame at all, not even one with a CRC error, while another channel did receive. Either nobody sends with the "
      + "settings of this channel, or its receiver is deaf. If you expect traffic here, compare the settings of this radio "
      + "in OpenHop with those of the other nodes.")) : null;
  const panel = h("div", "panel channel",
    h("div", "ph", h("div", null, label("Channel " + (m.channel || "?") + " · " + chip), h("h3", { text: m.id, style: "margin-top:8px" }),
      h("div", "params", channelSetup(m, rt, " · "))), h("div", "ph-side", status, quiet)));
  const liveBox = channelLive(m, rt, radio, second);
  if (liveBox) panel.append(liveBox);
  const key = (name) => "channel:" + m.id + ":" + name; // each figure by its name, from one drawing to the next (motion.js)
  const good = isNum(rxd.received) ? rxd.received : m.rx;
  const crcShare = pctText(m.crc_errors, (good || 0) + (m.crc_errors || 0));
  const n = (v) => (isNum(v) ? fmtInt(v).replace(/,/g, "") : null); // as an instrument shows it
  const ago = fmtAgo(rxd.last_frame_at);
  const sentNote = txd.blocked_lbt ? count(txd.blocked_lbt, "wait", "waits") + " for a clear channel" : "packets sent";
  const off = noTx(m, rt);
  const figures = [
    figure("Received", n(m.rx), { seg: 30, note: "frames to OpenHop" + (ago ? ", the last one " + ago : ""), key: key("received") }),
    figure("CRC errors", crcShare, { seg: 30, unit: "%", note: count(m.crc_errors || 0, "frame") + " lost", key: key("crc") }),
    ...mirrorFigures(m, radio, second, n, key),
    figure("Transmitted", off ? "OFF" : n(m.tx), { seg: 30, note: off || sentNote, key: key("sent") }),
    figure("Channel busy", m.cad_requests ? pctText(m.cad_busy, m.cad_requests) : null, { seg: 30, unit: "%", key: key("busy"),
      note: m.cad_requests ? fmtInt(m.cad_busy) + " of " + count(m.cad_requests, "check") + " before sending (CAD)" : "no checks before sending (CAD) yet" }),
    figure("Header errors", n(rxd.header_errors), { seg: 30, note: "frames without a valid header", key: key("header") }),
    figure("Duplicates", n(rxd.duplicate_dropped), { seg: 30, note: "dropped before OpenHop", key: key("double") }),
  ];
  panel.append(h("div", "figures" + (figures.length === 6 ? " six" : ""), figures));
  return panel;
}

// What the two receivers of a mirrored channel had apart from each other: one figure for each, in the order of the strip.
function mirrorFigures(m, radio, second, n, key) {
  const c = second && second.copies;
  if (!c) return [];
  const [who, first] = second.side ? ["channel E", "channel " + m.channel] : ["radio " + second.channel, "radio " + (radio ? radio.channel : "B")];
  return [
    [who, n(c.only_second || 0), first + " missed these" + (c.while_busy ? ", " + fmtInt(c.while_busy) + " while busy with another frame" : "")],
    [first, n(c.only_first || 0), who + " missed these; " + fmtInt(c.both || 0) + " came in on both"],
  ].sort((a, b) => a[0].localeCompare(b[0])).map(([name, value, note]) => figure("Only " + name + " had it", value,
    { seg: 30, note: note[0].toUpperCase() + note.slice(1), key: key("only " + name) }));
}

function receiverName(receiver, rt) {
  if (receiver === "sx1261") return ((rt.board_info || {}).side_radio || "SX1261") + " side radio";
  return RECEIVER_WORDS[receiver] || receiver;
}

// The board at a glance: what the board's extension picks (board_page.overview), else what oeHoe knows
// of an SX1302 board itself.
function boardOverview(rt) {
  const bp = rt.board_page;
  if (bp && Array.isArray(bp.overview) && bp.overview.length) {
    return bp.overview.map((f) => ({ label: f.label, value: isNum(f.value) ? minus(String(f.value)) : f.value, unit: f.unit,
      note: f.note, tone: f.tone, about: f.about }));
  }
  const hw = rt.hardware || {};
  const out = [];
  const temp = (rt.sensors || []).find((s) => s.ok && s.type === "concentrator_temperature");
  const t = temp ? (temp.data || {}).die_temperature_c : rt.temperature_c;
  if (isNum(t)) out.push({ label: "Concentrator", value: t.toFixed(1), unit: "°C", note: "temperature of the SX1302" });
  // The program that drives the LoRa module: whether it runs and answers, in one figure. (Started outside oeHoe, it
  // only says whether it answers.)
  const managed = typeof hw.pktfwd_running === "boolean";
  const sign = isNum(hw.last_pull_data_age_s) ? "its last sign of life was " + fmtDuration(hw.last_pull_data_age_s) + " ago" : "no sign of life yet";
  if (managed && !hw.pktfwd_running) {
    out.push({ label: "Module driver", value: "stopped", tone: "bad", note: ["lora_pkt_fwd", restartWhy(hw)].filter(Boolean).join(": ") });
  } else if (hw.link_up === false) {
    out.push({ label: "Module driver", value: "silent", tone: "bad", note: "lora_pkt_fwd " + (managed ? "runs, but " : "") + sign });
  } else if (managed) {
    out.push({ label: "Module driver", value: "running", tone: "good",
      note: "lora_pkt_fwd" + (hw.link_up ? " answers" : "") + (isNum(hw.pktfwd_uptime_s) ? ", up " + fmtDuration(hw.pktfwd_uptime_s) : "") });
  } else if (hw.link_up) {
    out.push({ label: "Module driver", value: "answers", tone: "good", note: "lora_pkt_fwd, started outside oeHoe" });
  }
  const gps = gpsFigure();
  if (gps) out.push(gps);
  return out;
}

// Events, newest first: the time, a sign, the kind and the first part of the detail; all of it on a click. Something
// that happened again within ten minutes is on the line of the time before (oeHoe counts those): the line says how
// often and since when, and shows the last one. When an event is not of today, every time carries its date.
const fullEvents = new Set(); // the events shown in full: they stay so on a redraw
// The kind of an event as words: "pktfwd_started" reads as "Driver started". Chips and abbreviations in capitals, and the
// driver by what it is; the name of the code is in the tooltip, for a search in the log.
const KIND_WORDS = { pktfwd: "driver", rx: "RX", tx: "TX", cad: "CAD", lbt: "LBT", gpio: "GPIO", rssi: "RSSI", agc: "AGC", gps: "GPS",
  spi: "SPI", toa: "airtime", ack: "answer", b: "B" };
const kindWords = (kind) => upFirst(String(kind || "").split("_")
  .map((w) => KIND_WORDS[w] || (/^sx\d/.test(w) ? "SX" + w.slice(2) : w)).join(" "));
// What happened, without what follows it for a search: the state of a radio at that moment, or the line of the driver
// that oeHoe made the event from. "Show all" gives the rest.
const eventShort = (detail) => String(detail || "").split("; last state")[0].split("; lora_pkt_fwd wrote: ")[0];
const repeats = (e) => (isNum(e.count) && e.count > 1 ? fmtInt(e.count) + " times since " + fmtMoment(e.first_at) : "");
// How many of the events since the start the list shows ("101 of 301 since oeHoe started"); totals: per severity.
function eventsNote(events, totals) {
  const listed = events.reduce((n, e) => n + (isNum(e.count) ? e.count : 1), 0);
  const all = Object.values(totals || {}).reduce((n, v) => n + (isNum(v) ? v : 0), 0);
  if (!listed) return null;
  return all > listed ? fmtInt(listed) + " of " + fmtInt(all) + " since oeHoe started" : count(listed, "event") + " since oeHoe started";
}
function eventList(events) {
  const today = new Date().toDateString();
  const dated = events.some((e) => isNum(e.at) && new Date(e.at * 1000).toDateString() !== today);
  const ul = h("ul", "events" + (dated ? " dated" : ""));
  for (const e of events) {
    const detail = String(e.detail || "");
    const key = [e.at, e.kind, detail].join("|");
    let short = eventShort(detail);
    if (short.length > 180) short = short.slice(0, 177) + "…";
    if (fullEvents.has(key)) short = detail;
    const tone = { error: "bad", warning: "warn" }[e.severity] || "muted";
    const rest = short ? h("span", "rest", " " + short) : null;
    const text = h("div", null, h("span", { class: "kind-name", title: "In the log: " + e.kind }, kindWords(e.kind)),
      repeats(e) ? h("span", "times", " " + repeats(e)) : null, rest);
    if (short !== detail) { // a long one is cut off, with a button for the rest
      const more = h("button", { type: "button", class: "link more", onclick: () => {
        fullEvents.add(key);
        rest.textContent = " " + detail;
        more.remove();
      } }, "Show all");
      text.append(" ", more);
    }
    ul.append(h("li", null, h("time", null, isNum(e.at) ? fmtMoment(e.at) : ""), icon(tone), text));
  }
  return ul;
}

// Restarting oeHoe asks once more on the page itself, and then says that it restarts.
const restartState = { asking: 0, sending: false, sent: 0, error: null };
function restartControls() {
  // After a press the focus goes to what took the place of the button, so a keyboard goes on where the mouse would.
  const redraw = (focus) => {
    renderOverview(page.runtime);
    const next = focus && document.querySelector("#tab-overview " + focus);
    if (next) next.focus({ preventScroll: true });
  };
  const link = page.link || {};
  // Without OpenHop nothing can be asked, and a plugin that is switched off is switched on in OpenHop itself.
  if (link.kind === "offline" || link.kind === "login" || pluginSaid() === "DISABLED") return null;
  const down = ["STOPPED", "FAILED"].includes(pluginSaid()); // oeHoe does not run: the same request starts it
  const said = (text) => h("span", { role: "status" }, st("info", text));
  if (restartState.sending) return said("Asking OpenHop to " + (down ? "start" : "restart") + " oeHoe…"); // no button: no second request
  if (restartState.sent && Date.now() - restartState.sent < 30000) return said("oeHoe " + (down ? "starts" : "restarts") + "; this page follows it.");
  if (restartState.asking && Date.now() - restartState.asking < 15000) {
    const question = down ? "Start oeHoe?" : "Restart oeHoe? Reception stops for about 15 s.";
    // A key that is held down, or pressed twice, does not answer the question it has just asked.
    const yes = () => { if (Date.now() - restartState.asking > 400) restartPlugin(); };
    return h("div", { class: "confirm", role: "group", "aria-label": question }, h("span", null, question),
      h("button", { type: "button", class: "button small", onclick: yes }, down ? "Start" : "Restart"),
      h("button", { type: "button", class: "button light small", onclick: () => { restartState.asking = 0; redraw(".restart"); } }, "Cancel"));
  }
  const button = h("button", { type: "button", class: "button light restart",
    onclick: () => { restartState.asking = Date.now(); restartState.error = null; redraw(".confirm .button"); } },
  down ? "Start oeHoe" : "Restart oeHoe");
  // What went wrong stays next to the button until the next try (the red bar is for the whole page).
  if (restartState.error) return h("div", "confirm", st("bad", "OpenHop did not " + (down ? "start" : "restart") + " oeHoe: " + restartState.error), button);
  return button;
}

async function restartPlugin() {
  if (restartState.sending) return; // a second press while the first request is on its way
  restartState.asking = 0;
  restartState.sending = true;
  restartState.error = null;
  renderOverview(page.runtime);
  try {
    await api("/api/plugins/restart", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: ID }) });
    restartState.sent = Date.now();
  } catch (err) {
    restartState.error = String(err.message || err);
  }
  restartState.sending = false;
  renderOverview(page.runtime);
}
