# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Sensors on the board: what they are and how one reading is taken.

A board profile names the sensors of its PCB under ``sensors:``. Each reading
is a small mapping in the shape of OpenHop's ``openhop_modem`` sensor, with the
key names OpenHop formats and puts into MeshCore telemetry:

- temperature: ``die_temperature_c`` (OpenHop also shows it as ``temperature_c``);
- a power rail: ``bus_voltage_v``, ``current_ma`` and ``power_mw``.

A sensor of type ``extension`` gets its reading from the extension of the board profile
(``oehoe.core.extension``); its reading can also hold ``measurements``, numbers and booleans that
OpenHop shows on its sensor page.

Register maps from the data sheets:
INA3221 (TI SBOS576C, §8), TMP1075 (TI SBOS854F, §7.3) and DS3231 (Analog
Devices rev 10, "Temperature Registers (11h-12h)"). All send the most
significant byte first.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Callable, Optional, Protocol

from .i2c import I2CBus


class SensorError(Exception):
    """A reading could not be taken (the message is shown in OpenHop)."""


I2C_TYPES = ("tmp1075", "ina3221", "ds3231")
SENSOR_TYPES = ("concentrator_temperature", "extension") + I2C_TYPES
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclasses.dataclass(frozen=True)
class SensorSpec:
    """One sensor from the board profile."""

    id: str
    type: str
    label: str
    bus: int = 1
    address: Optional[int] = None
    channel: Optional[int] = None  # INA3221: 1, 2 or 3
    shunt_ohms: Optional[float] = None  # INA3221
    former_labels: tuple[str, ...] = ()  # earlier labels: OpenHop's name follows a new label (openhop_config)


def parse_sensor_specs(raw: Any, where: str = "board profile") -> tuple[SensorSpec, ...]:
    """The ``sensors:`` list of a board profile; raises ValueError with all problems."""
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{where}: sensors must be a list")
    specs: list[SensorSpec] = []
    problems: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            problems.append(f"sensors[{i}] must be a mapping")
            continue
        sid = str(item.get("id") or "")
        stype = str(item.get("type") or "").strip().lower()
        name = f"sensor '{sid}'" if sid else f"sensors[{i}]"
        if not _ID_RE.match(sid):
            problems.append(f"{name}: id must be 1 to 32 characters a-z, 0-9, '_' or '-'")
        elif sid in seen:
            problems.append(f"{name}: duplicate id")
        seen.add(sid)
        if stype not in SENSOR_TYPES:
            problems.append(f"{name}: type must be one of {', '.join(SENSOR_TYPES)}, not {stype!r}")
            continue
        label = str(item.get("label") or sid)
        former = item.get("former_labels") or []
        if not isinstance(former, list) or not all(isinstance(f, str) and f.strip() for f in former):
            problems.append(f"{name}: former_labels must be a list of labels")
            former = []
        bus, address, channel, shunt = 1, None, None, None
        if stype in I2C_TYPES:
            try:
                bus = int(item.get("bus", 1))
                address = int(item["address"])
            except (KeyError, TypeError, ValueError):
                problems.append(f"{name}: an I2C sensor needs address (and optionally bus)")
                continue
            if not 0x03 <= address <= 0x77:
                problems.append(f"{name}: I2C address 0x{address:02x} is outside 0x03-0x77")
        if stype == "ina3221":
            try:
                channel = int(item["channel"])
                shunt = float(item["shunt_ohms"])
            except (KeyError, TypeError, ValueError):
                problems.append(f"{name}: an INA3221 rail needs channel (1-3) and shunt_ohms")
                continue
            if channel not in (1, 2, 3):
                problems.append(f"{name}: channel must be 1, 2 or 3")
            if not shunt > 0:
                problems.append(f"{name}: shunt_ohms must be above 0")
        specs.append(SensorSpec(sid, stype, label, bus, address, channel, shunt,
                                tuple(f.strip() for f in former if f.strip() != label)))
    if problems:
        raise ValueError(f"{where}: " + "; ".join(problems))
    return tuple(specs)


class Reader(Protocol):
    def read(self) -> dict[str, Any]:
        """One reading; raises SensorError (or OSError for I2C) when it fails."""


def _int16(data: bytes) -> int:
    return int.from_bytes(data[:2], "big", signed=True)


class ConcentratorTemperature:
    """The temperature sensor next to the SX1302 (STTS751 on the SenseCAP M1).

    lora_pkt_fwd owns it: the HAL reads it for the RSSI temperature correction
    and reports it in its statistics, which the backend keeps.
    """

    def __init__(self, temperature: Callable[[], Optional[float]]) -> None:
        self._temperature = temperature

    def read(self) -> dict[str, Any]:
        value = self._temperature()
        if value is None:
            raise SensorError("no recent temperature from the concentrator")
        return {"die_temperature_c": round(float(value), 1)}


class Tmp1075:
    """TI TMP1075: temperature register 00h, 12 bits left-aligned, 0.0625 degC per bit."""

    def __init__(self, bus: I2CBus, address: int) -> None:
        self.bus, self.address = bus, address

    def read(self) -> dict[str, Any]:
        raw = _int16(self.bus.read_register(self.address, 0x00, 2))
        return {"die_temperature_c": (raw >> 4) * 0.0625}  # exact: multiples of 1/16


class Ina3221:
    """TI INA3221, one channel (rail).

    Shunt voltage in register 2n-1, bus voltage in register 2n (n = channel),
    both 13 bits in bit 15..3: 40 uV and 8 mV per bit. The bus voltage is
    measured at IN-, the load side of the shunt. Manufacturer ID (FEh) 5449h.
    """

    MANUFACTURER_ID = 0x5449

    def __init__(self, bus: I2CBus, address: int, channel: int, shunt_ohms: float) -> None:
        self.bus, self.address, self.channel, self.shunt_ohms = bus, address, channel, shunt_ohms
        self._checked = False

    def read(self) -> dict[str, Any]:
        if not self._checked:
            found = int.from_bytes(self.bus.read_register(self.address, 0xFE, 2), "big")
            if found != self.MANUFACTURER_ID:
                raise SensorError(f"no INA3221 at 0x{self.address:02x} (manufacturer ID 0x{found:04x})")
            self._checked = True
        shunt_v = (_int16(self.bus.read_register(self.address, 2 * self.channel - 1, 2)) >> 3) * 40e-6
        bus_v = (_int16(self.bus.read_register(self.address, 2 * self.channel, 2)) >> 3) * 8e-3
        current_a = shunt_v / self.shunt_ohms
        return {
            "bus_voltage_v": round(bus_v, 3),
            "current_ma": round(current_a * 1000.0, 1),
            "power_mw": round(bus_v * current_a * 1000.0, 1),
        }


class Ds3231:
    """Analog Devices DS3231: temperature in 11h (signed degC) and 12h bit 7..6 (0.25 degC).

    The chip converts once every 64 s.
    """

    def __init__(self, bus: I2CBus, address: int) -> None:
        self.bus, self.address = bus, address

    def read(self) -> dict[str, Any]:
        msb, lsb = self.bus.read_register(self.address, 0x11, 2)
        whole = msb - 256 if msb & 0x80 else msb
        return {"die_temperature_c": whole + (lsb >> 6) * 0.25}


def build_reader(
    spec: SensorSpec,
    *,
    temperature: Callable[[], Optional[float]],
    bus_for: Callable[[int], I2CBus],
    extension: Any = None,
) -> Reader:
    if spec.type == "concentrator_temperature":
        return ConcentratorTemperature(temperature)
    if spec.type == "extension":
        reader = extension.sensor_reader(spec) if extension is not None else None
        if reader is None:
            raise ValueError(f"sensor '{spec.id}' is of type extension, but the board extension does not know it")
        return reader
    assert spec.address is not None
    bus = bus_for(spec.bus)
    if spec.type == "tmp1075":
        return Tmp1075(bus, spec.address)
    if spec.type == "ina3221":
        assert spec.channel is not None and spec.shunt_ohms is not None
        return Ina3221(bus, spec.address, spec.channel, spec.shunt_ohms)
    if spec.type == "ds3231":
        return Ds3231(bus, spec.address)
    raise ValueError(f"unknown sensor type {spec.type!r}")
