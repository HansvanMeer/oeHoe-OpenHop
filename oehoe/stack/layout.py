# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

from typing import Any, Optional

TRANSMIT = (
    ("tx", "State and limits", ("Transmitting", "Controller", "Limit", "Full power", "On the air now", "Longest packet allowed now",
                            "Airtime allowed per hour", "Held back")),
    ("tx_path", "Power", ("Power confirmed by lora-rf", "TX power of the channels", "Power at the SMA, measured",
                          "Power of this setting", "Power out of the transmit amplifier", "Transmit attenuator",
                          "Level of radio A", "Last wish to transmit")),
    ("tx_packet", "Antenna and last packet", ("Antenna (VSWR)", "Forward", "Reflected", "Return loss", "Second meter",
                                              "Time on the air", "Last packet", "Packets sent", "Transmit airtime in the last hour")),
)
NEW_NAMES = {("tx_path", "State"): "Controller"}

ORDER = ("tx", "tx_path", "tx_packet", "strong", "rx_chain", "strong_events", "charger", "signals", "temperatures", "fan",
         "rf_board", "service_rf", "service_pwr", "rf_details", "rf_settings", "meshcore")
WIDE = {"signals", "temperatures"}
IN_FIGURES = {"rails"}


def arrange(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {group["id"]: group for group in groups}
    sources = [by_id[key] for key, _, _ in TRANSMIT if key in by_id]
    if len(sources) > 1:
        place = {label: key for key, _, labels in TRANSMIT for label in labels}
        rows: dict[str, list[dict[str, Any]]] = {key: [] for key, _, _ in TRANSMIT}
        for group in sources:
            for item in group["items"]:
                label = NEW_NAMES.get((group["id"], item.get("label")), item.get("label"))
                item = dict(item, _old=group.get("old"), label=label)
                rows[place.get(item["label"], group["id"])].append(item)
        path = by_id["tx_path"]
        for key, title, labels in TRANSMIT:
            order = {label: i for i, label in enumerate(labels)}
            items = sorted(rows[key], key=lambda item: order.get(item["label"], len(order)))
            base = by_id.get(key) or {k: v for k, v in path.items() if k not in ("items", "id", "title")}
            by_id[key] = {**base, "id": key, "section": path["section"], "title": title,
                          **_age(items, path.get("note"), base.get("note"))}
    if "meshcore" in by_id:
        by_id["meshcore"] = dict(by_id["meshcore"], items=[_channel(row) for row in by_id["meshcore"]["items"]])
    known = {key: i for i, key in enumerate(ORDER)}
    shown = [dict(group, wide=True) if key in WIDE else group for key, group in by_id.items() if key not in IN_FIGURES]
    return sorted(shown, key=lambda group: known.get(group["id"], len(known)))


def _age(items: list[dict[str, Any]], why: Optional[str], note: Optional[str]) -> dict[str, Any]:
    ages = {item["_old"] for item in items}
    rows = [{key: value for key, value in item.items() if key != "_old"} for item in items]
    if len(ages) == 1:
        return {"items": rows, "old": ages.pop(), "note": note}
    for row, item in zip(rows, items):
        if item["_old"] is not None:
            words = f"value of {item['_old']} ago" if item["_old"] else "old value"
            row["note"] = f"{words}; {row['note']}" if row.get("note") else words
    age = next(age for age in ages if age is not None)
    return {"items": rows, "old": None, "old_part": age, "note": note if why == note else " ".join(part for part in (why, note) if part) or None}


def _channel(row: dict[str, Any]) -> dict[str, Any]:
    name, what = str(row.get("label") or ""), row.get("note")
    if not name.startswith("Channel ") or not what:
        return row
    what, _, more = what.partition(": ")
    return dict(row, label=f"{name.removeprefix('Channel ')}. {what}", note=None, about=more or None)


def item(groups: list[dict[str, Any]], group: str, label: str) -> dict[str, Any]:
    return next((row for g in groups if g["id"] == group for row in g["items"] if row.get("label") == label), {})


def figure(label: str, value: Any, unit: Optional[str] = None, note: Optional[str] = None, tone: Optional[str] = None,
           about: Optional[str] = None) -> dict[str, Any]:
    return {"label": label, "value": value, "unit": unit, "note": note, "tone": tone, **({"about": about} if about else {})}
