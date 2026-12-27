# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import dataclasses
import math
from typing import Any, Optional

from . import antenna, compare, english, lora_rf
from .health import ANTENNA, CONTROLLERS, COOLING, INTERFERENCE, POWER, RANK, RECEIVERS, TRANSMITTER, Finding

GROUP_CHECK = {
    "tx": TRANSMITTER, "tx_path": TRANSMITTER, "strong": INTERFERENCE, "strong_events": INTERFERENCE, "rx_chain": RECEIVERS,
    "rails": POWER, "charger": POWER, "signals": POWER, "temperatures": COOLING, "fan": COOLING, "rf_board": CONTROLLERS,
    "rf_settings": CONTROLLERS, "rf_details": CONTROLLERS, "service_pwr": CONTROLLERS, "service_rf": CONTROLLERS, "meshcore": CONTROLLERS,
}

GROUP_SOURCE = {
    "rails": "pwr", "charger": "pwr", "signals": "pwr", "temperatures": "pwr", "fan": "pwr", "service_pwr": "pwr",
    "strong": "rf", "service_rf": "rf", "tx_path": "controller", "rx_chain": "controller", "rf_board": "controller", "rf_settings": "controller",
    "rf_details": "rf",
}

AIR = "Give the stack more air, and look at the fan."
FAN = "Look whether something blocks the fan, and at its plug."
CHARGER = "Look at the charger and its cable: the board asks for 15 V over USB PD."
USB = "Take USB devices off the Pi, or give them a supply of their own."
NEW_VERSION = "Look for a new version of oeHoe."
ONCE = "If this stays, switch the stack off and on once."
THE_LOG = "The log says why (tab Log)."
RAIL_WORDS = {"15V": "The 15 V input", "5V_PI": "The 5 V supply of the Pi", "5V_RF": "The 5 V supply of the RF board"}
FAULTS = {
    0: (COOLING, "pa_hot", "bad", "The transmit amplifier is too hot: the controller switched it off, and nothing is transmitted", AIR),
    1: (TRANSMITTER, "too_long", "bad", "A transmission lasted longer than the controller allows, so it switched the transmit "
                                        "amplifier off", "If this stays, restart oeHoe."),
    2: (ANTENNA, "antenna", "bad", "The RF board reports the antenna as bad: too much of the power comes back", antenna.LOOK),
    3: (INTERFERENCE, "receiver_overload", "warn", "A signal is so strong that it overloads the receiver: weak messages "
        "get lost then", "Move the antenna away from other transmitters and from the Pi, or put a band filter (cavity filter) in "
                         "its cable."),
    4: (INTERFERENCE, "interference", "warn", "A strong signal stays, and no radio receives a message from it",
        "Look for a transmitter close to the antenna. If it is still there with a 50 Ω load instead of the antenna, it comes from "
        "the board itself."),
    5: (POWER, "rf_supply", "bad", "The 3.3 V supply on the RF board is not good, so the controller keeps the transmit amplifier off",
        "Switch the stack off and on once. If it comes back, the RF board needs a repair."),
    6: (CONTROLLERS, "controller_settings", "warn", "The controller lost its settings and runs with the default ones",
        "Look at the receive attenuator and the LEDs under Settings, and set what you want there: oeHoe then saves it on the "
        "controller again."),
    7: (CONTROLLERS, "controller_calibration", "warn",
        "The controller lost the calibration of this board: the powers and levels it measures can be off",
        "The stack keeps working. Write the calibration again with lora_rf on the Pi."),
    8: (COOLING, "temp_tx_amplifier", "bad",
        "The temperature of the transmit amplifier cannot be read, so the controller keeps it off: nothing is transmitted",
        "If a restart of the stack does not help, the RF board needs a repair."),
    9: (CONTROLLERS, "controller_board", "bad", "The firmware of the controller is not the one for this board, so it keeps the transmit "
                                           "amplifier off", "Put the firmware for this board on it with the update of lora_rf."),
}

OLD_S = 3600.0
TOO_OLD_S = 24 * 3600.0
RADIO_WORKS = ("receiving", "mirror", "spectrum", "transmit only")
HANGS, TX_ERRORS, HELD_BACK, BUS_ERRORS, RESTARTS = 3, 3, 3, 10, 3
WATCHDOG = 3
AS_GOOD_DB = 0.5
AGAIN = "Restart oeHoe. If it stays, the receive path of radio {} on the RF board may be damaged."
SILENT = f"{antenna.LOOK} Are they fine, and are the nodes around on the air? Then restart oeHoe."
SEE_OTHERS = "The other findings say why."


@dataclasses.dataclass
class Snapshot:
    now: float
    runs_s: float = 0.0
    radios: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    radios_known: bool = True
    reads: bool = True
    pwr: Optional[dict[str, Any]] = None
    rf: Optional[dict[str, Any]] = None
    transmits: bool = False
    tx_off: str = ""
    tx_stopped: Optional[tuple[str, str]] = None
    asked_dbm: Optional[float] = None
    antenna: Optional[dict[str, Any]] = None
    antenna_age_s: Optional[float] = None
    sent: Optional[dict[str, Any]] = None
    sent_age_s: Optional[float] = None
    fan: str = ""
    warmest: Optional[tuple[str, float]] = None
    noise_dbm: Optional[float] = None
    apart: Optional[tuple[float, int, float]] = None
    missed: Optional[dict[str, Any]] = None
    misses: Optional[str] = None
    power_off_db: Optional[float] = None
    power_known: bool = True
    quiet: Optional[tuple[float, float]] = None
    quiet_known: bool = True
    hangs: dict[str, int] = dataclasses.field(default_factory=dict)
    tx_errors: int = 0
    tx_errors_why: str = ""
    held_back: int = 0
    held_back_why: str = ""
    bus_errors: int = 0
    restarts: int = 0


def _num(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def dbm(value: float) -> str:
    return f"{value:.1f} dBm".replace("-", "−")


def _count(n: int, one: str) -> str:
    return f"{n:,} {one}{'' if n == 1 else 's'}"


def _and(names: list[str]) -> str:
    return " and ".join(part for part in (", ".join(names[:-1]), names[-1] if names else "") if part)


def silent(s: Snapshot) -> set[str]:
    return {source for source, quiet in (
        ("pwr", s.pwr is None), ("rf", s.rf is None), ("controller", not lora_rf.records(s.rf)), ("antenna", s.antenna is None),
        ("apart", s.apart is None), ("missed", s.missed is None), ("sent", not s.transmits or not s.power_known),
        ("quiet", not s.quiet_known)) if quiet}


def rows(s: Snapshot) -> dict[str, dict[str, Any]]:
    return {ANTENNA: _antenna(s), TRANSMITTER: _transmitter(s), RECEIVERS: _receivers(s), INTERFERENCE: _interference(s),
            POWER: _power(s), COOLING: _cooling(s), CONTROLLERS: _controllers(s)}


def age_text(seconds: Optional[float], runs_s: float) -> str:
    if seconds is None:
        return "measured before oeHoe started" + (f", more than {english.duration(runs_s)} ago" if runs_s > OLD_S else "")
    return f"measured {english.duration(seconds)} ago" if seconds > OLD_S else ""


def older(seconds: Optional[float], runs_s: float, than_s: float = TOO_OLD_S) -> bool:
    return (runs_s if seconds is None else seconds) > than_s


def _antenna(s: Snapshot) -> dict[str, Any]:
    e = s.antenna
    if e is None:
        why = (f"measured at every packet of radio A with at least +{antenna.MIN_FORWARD_DBM:g} dBm; none was sent yet" if s.transmits
               else "the board can only measure it when radio A transmits, and transmitting is off")
        return {"value": "not measured", "note": why, "tone": "muted", "group": "tx_path"}
    note = "; ".join(part for part in (e["text"], age_text(s.antenna_age_s, s.runs_s)) if part)
    return {"value": f"VSWR {e['shown']}", "note": note, "tone": "muted" if older(s.antenna_age_s, s.runs_s) else "good",
            "group": "tx_path"}


def _transmitter(s: Snapshot) -> dict[str, Any]:
    if not s.transmits:
        return {"value": "off", "note": s.tx_off, "tone": "muted", "group": "tx"}
    if s.tx_stopped is not None:
        return {"value": "stopped", "note": s.tx_stopped[1], "tone": "muted", "group": "tx"}
    asked = "" if s.asked_dbm is None else f"{s.asked_dbm:g} dBm is asked"
    if s.sent is None:
        return {"value": "no packet yet", "note": asked, "tone": "muted", "group": "tx"}
    measured = f"measured at the antenna connector at the last packet, ±{s.sent['margin_db']:g} dB"
    note = "; ".join(part for part in (age_text(s.sent_age_s, s.runs_s) or measured, asked) if part)
    return {"value": f"{s.sent['sma_dbm']:g} dBm", "note": note, "tone": "muted" if older(s.sent_age_s, s.runs_s) else "good",
            "group": "tx_path"}


def _should_receive(radio: dict[str, Any]) -> bool:
    return bool(radio.get("receives") or radio.get("second_receiver_of") or radio.get("idle") == "receiver")


def _receivers(s: Snapshot) -> dict[str, Any]:
    if not s.radios_known:
        return {"value": "not known", "note": "the state of the radios cannot be read now", "tone": "muted", "tab": "radios"}
    wanted = [r for r in s.radios if _should_receive(r)]
    if not wanted:
        return {"value": "none on", "note": "no channel is on (Settings, Radios)", "tone": "muted", "tab": "radios"}
    good = [r for r in wanted if r.get("state") in ("receiving", "mirror") and not r.get("stuck")]
    others = [{"spectrum": f"radio {r.get('channel')} measures the spectrum"}.get(
        str(r.get("state")), f"radio {r.get('channel')} only transmits") for r in s.radios if not _should_receive(r)]
    parts = list(others)
    if s.apart is not None:
        difference, _, ago = s.apart
        said = (f"radio A and B hear equally well ({abs(difference):.1f} dB apart)" if abs(difference) < AS_GOOD_DB else
                f"radio {'A' if difference > 0 else 'B'} hears {abs(difference):.1f} dB better")
        parts.append(said if ago <= OLD_S else f"{said}, by messages of up to {english.duration(ago)} ago")
    if s.missed is not None:
        parts.append(f"in the last {_period(s.missed)} radio A missed {_share(s.missed['A'])} that radio B had, and radio B "
                     f"{_share(s.missed['B'])} that radio A had")
    return {"value": f"{len(good)} of {len(wanted)} receive{'s' if len(good) == 1 else ''}", "note": "; ".join(parts),
            "tone": "good", "tab": "radios"}


def _share(of_one: float) -> str:
    return f"{100.0 * of_one:.0f}\u00a0%"


def _period(missed: dict[str, Any]) -> str:
    minutes = max(1, round(missed["period_s"] / 60))
    if minutes < 120 and minutes != 60:
        return f"{minutes} min"
    hours = round(minutes / 60)
    return "hour" if hours == 1 else f"{hours} hours"


def _interference(s: Snapshot) -> dict[str, Any]:
    watched = _num(lora_rf.record(s.rf, lora_rf.STATUS).get("faults_now")) is not None
    if s.noise_dbm is None and not watched:
        return {"value": "not measured",
                "note": "neither the noise floor of the radios nor the detectors of the controller are known now",
                "tone": "muted", "group": "strong"}
    return {"value": None if s.noise_dbm is None else dbm(s.noise_dbm),
            "note": ("" if s.noise_dbm is None else "the noise floor at the antenna connector; ")
            + ("nothing overloads the receivers, and no strong signal stays" if watched else
               "whether something overloads the receivers is not known: the detectors of the controller are not read"),
            "tone": "good" if watched else "muted", "group": "strong"}


def _power(s: Snapshot) -> dict[str, Any]:
    rails = _dict(_dict(s.pwr).get("rails"))
    volts = {rail: _num(_dict(rails.get(rail)).get("voltage_v")) for rail in ("15V", "5V_PI", "5V_RF")}
    amps = _num(_dict(rails.get("15V")).get("current_a"))
    if volts["15V"] is None:
        return {"value": "not measured", "note": "lora-pwr gives no reading of the supply now", "tone": "muted", "group": "rails"}
    fives = _and([f"{volts[rail]:.2f} V for {name}" for rail, name in (("5V_PI", "the Pi"), ("5V_RF", "the RF board"))
                  if volts[rail] is not None])
    note = "; ".join(part for part in ("" if amps is None else f"{volts['15V'] * amps:.1f} W from the charger", fives) if part)
    return {"value": f"{volts['15V']:.2f} V", "note": note, "tone": "good", "group": "rails"}


def _cooling(s: Snapshot) -> dict[str, Any]:
    if s.warmest is None:
        return {"value": "not measured", "note": "lora-pwr gives no temperature now", "tone": "muted", "group": "temperatures"}
    name, celsius = s.warmest
    return {"value": f"{celsius:.1f} °C", "note": "; ".join(part for part in (f"{name}, the warmest", s.fan) if part), "tone": "good",
            "group": "temperatures"}


def _controllers(s: Snapshot) -> dict[str, Any]:
    answers = [s.pwr is not None, s.rf is not None, _dict(_dict(s.rf).get("controller")).get("read") is True]
    return {"value": f"{sum(answers)} of {len(answers)} answer{'s' if sum(answers) == 1 else ''}",
            "note": "the power board (lora-pwr), the link to the RF board (lora-rf), and the controller on it", "tone": "good",
            "group": "rf_board"}


def findings(s: Snapshot) -> list[Finding]:
    return [*_not_measured(s), *_radio_findings(s), *_comparisons(s), *_sending(s), *_controller(s)]


def antenna_findings(s: Snapshot) -> list[Finding]:
    e = s.antenna
    if e is None or e["tone"] not in RANK:
        return []
    return [Finding(ANTENNA, "antenna", e["tone"], f"VSWR {e['shown']}: {e['text']}", e["todo"], "antenna")]


def _not_measured(s: Snapshot) -> list[Finding]:
    out = []
    if not s.reads:
        out.append(Finding(CONTROLLERS, "reads", "warn", "oeHoe cannot follow all values of the boards, because of an error of its "
                                                         "own", THE_LOG))
    if not s.radios_known:
        out.append(Finding(RECEIVERS, "radios_known", "warn", "oeHoe cannot read the state of its radios", THE_LOG))
    if s.pwr is not None:
        rails = _dict(s.pwr.get("rails"))
        blind = [words[0].lower() + words[1:] for rail, words in RAIL_WORDS.items()
                 if _num(_dict(rails.get(rail)).get("voltage_v")) is None]
        if not isinstance(s.pwr.get("pg_5v"), bool):
            blind.append("the signals RF_EN and PG_5V")
        if blind:
            out.append(Finding(POWER, "power_known", "warn", f"The power board does not measure everything: {_and(blind)} cannot be "
                                                             "read", ONCE, "pwr"))
        if s.warmest is None:
            out.append(Finding(COOLING, "no_temperature", "warn", "No temperature can be read, so nobody watches the heat", ONCE, "pwr"))
    return out


def _radio_findings(s: Snapshot) -> list[Finding]:
    out = []
    dark = [str(r.get("channel")) for r in s.radios if r.get("state") == "no power"]
    if dark:
        out.append(Finding(RECEIVERS, "no_power", "bad", f"Radio {_and(dark)} {'have' if len(dark) > 1 else 'has'} no power: the RF "
                                                         "board is switched off", "See Power supply and Cooling for the reason."))
    for radio in s.radios:
        letter, state = str(radio.get("channel")), radio.get("state")
        if state == "error":
            out.append(Finding(RECEIVERS, f"radio_{letter}", "bad", f"Radio {letter} does not work: {radio.get('error') or 'error'}",
                               "oeHoe sets it up again every 30 s. If that does not help, switch the stack off and on once."))
        elif state not in (*RADIO_WORKS, "no power"):
            out.append(Finding(RECEIVERS, f"radio_{letter}", "warn", f"Radio {letter} does not run yet ({state})", ""))
        if radio.get("stuck"):
            out.append(Finding(RECEIVERS, f"stuck_{letter}", "bad", f"The receiver of radio {letter} hangs: it hears nothing",
                               "oeHoe sets it up again by itself. If it stays, restart oeHoe."))
        errors = [str(error) for error in radio.get("device_errors") or []]
        if errors:
            out.append(Finding(RECEIVERS, f"device_{letter}", "warn", f"The chip of radio {letter} reports an error: {_and(errors)}",
                               "Restart oeHoe. If it stays, switch the stack off and on once."))
        hangs = s.hangs.get(letter, 0)
        if hangs >= HANGS:
            out.append(Finding(RECEIVERS, f"hangs_{letter}", "warn", f"The receiver of radio {letter} hung {hangs} times in the last "
                               "hour; each time oeHoe set it up again", "A strong transmitter close by can be the cause: look at Strong "
                                                                        "signals."))
    return out


def _comparisons(s: Snapshot) -> list[Finding]:
    out = []
    if s.apart is not None and abs(s.apart[0]) >= compare.SameMessages.WEAKER_DB:
        weak, strong = ("B", "A") if s.apart[0] > 0 else ("A", "B")
        out.append(Finding(RECEIVERS, f"weaker_{weak}", "warn", f"Radio {weak} hears the same messages {abs(s.apart[0]):.1f} dB weaker "
                           f"than radio {strong}, over the last {s.apart[1]}", AGAIN.format(weak), "apart"))
    if s.misses and s.missed is not None:
        other = "B" if s.misses == "A" else "A"
        out.append(Finding(RECEIVERS, f"missed_{s.misses}", "warn", f"Radio {s.misses} missed {_share(s.missed[s.misses])} of all "
                           f"messages in the last {_period(s.missed)}, and radio {other} {_share(s.missed[other])}",
                           AGAIN.format(s.misses), "missed"))
    if s.quiet is not None:
        seconds, missed = s.quiet
        out.append(Finding(RECEIVERS, "quiet", "bad" if missed >= compare.Quiet.MANY else "warn",
                           f"No message came in without an error for {english.duration(seconds)}, while as a rule at least "
                           f"{missed:,.0f} do in that time", SILENT, "quiet"))
    return out


def _sending(s: Snapshot) -> list[Finding]:
    out = []
    if s.transmits and s.tx_stopped is not None:
        tone, why = s.tx_stopped
        out.append(Finding(TRANSMITTER, "tx_off", tone, f"Nothing is transmitted: {why}", SEE_OTHERS))
    if s.power_off_db is not None and s.sent is not None:
        out.append(Finding(TRANSMITTER, "power_off", "warn", f"The last packets went out {abs(s.power_off_db):.1f} dB "
                           f"{'stronger' if s.power_off_db > 0 else 'weaker'} than their setting should give (the last one at "
                           f"{s.sent['sma_dbm']:g} dBm)", f"{antenna.LOOK} If they are fine, the transmit amplifier may be damaged.",
                           "sent"))
    if s.tx_errors >= TX_ERRORS:
        out.append(Finding(TRANSMITTER, "tx_errors", "warn", f"{_count(s.tx_errors, 'packet')} could not be sent in the last hour"
                           + (f"; the last one: {s.tx_errors_why}" if s.tx_errors_why else ""), THE_LOG))
    if s.held_back >= HELD_BACK:
        out.append(Finding(TRANSMITTER, "held_back", "warn", f"oeHoe held back {_count(s.held_back, 'packet')} in the last ten minutes"
                           + (f"; the last one: {s.held_back_why}" if s.held_back_why else ""), ""))
    return out


def _controller(s: Snapshot) -> list[Finding]:
    out = []
    if s.bus_errors >= BUS_ERRORS:
        out.append(Finding(CONTROLLERS, "bus_errors", "warn", f"The controller counted {s.bus_errors} errors on its link with the Pi "
                           "in the last hour", "Look at the connector between the two boards.", "controller"))
    status = lora_rf.record(s.rf, lora_rf.STATUS)
    cause, uptime = status.get("reset_cause"), _num(status.get("uptime_s"))
    if isinstance(cause, int) and cause >> WATCHDOG & 1 and uptime is not None and uptime < 3600:
        out.append(Finding(CONTROLLERS, "controller_restarts", "warn",
                           f"The controller stopped working and was restarted by its own watchdog {english.duration(uptime)} ago",
                           "If it comes back, look for a new version of its firmware.", "controller"))
    elif s.restarts >= RESTARTS:
        out.append(Finding(CONTROLLERS, "controller_restarts", "warn", f"The controller started again {s.restarts} times in the last hour",
                           "Look at the supply of the RF board.", "controller"))
    return out
