# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Small HTTP API of the addon.

- ``GET /api/stats``: telemetry in the shape OpenHop's ``openhop_modem``
  sensor reads. That sensor picks up numbers and booleans from the mappings
  ``environment``, ``counters``, ``measurements`` and ``telemetry``
  (OpenHop's guide to adding sensors:
  https://github.com/openhop-dev/openhop_repeater/blob/main/docs/adding_sensors.md).
  This way the addon's values
  show up in OpenHop itself, without a management UI of its own. OpenHop
  names each value after its last key and shows them sorted by their path,
  three to a row, so only what OpenHop does not show already goes there, each
  value once and with a name that says what it is: the state of each radio
  under ``telemetry`` (one row per radio, after the counters); the values per
  channel (OpenHop shows those per radio itself) under ``channels`` and the
  details per radio under ``receivers``, both outside what OpenHop picks up.
- ``GET /api/sensors/<id>``: the latest reading of one sensor of the board,
  in the same shape: ``die_temperature_c``, or ``bus_voltage_v``,
  ``current_ma`` and ``power_mw``, or a group of values under
  ``measurements``. 503 when there is no valid reading.
- ``GET /api/sensors``: all sensors of the board with their readings.
- ``GET /api/status``: everything, for diagnosis (``oehoe-radio status``).

Optionally protected with HTTP Basic Auth, which OpenHop's sensor supports. With only a password in the
configuration every user name is good: OpenHop's sensor makes "admin" of an empty one.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
from typing import Any

from .. import __version__
from ..core.config import ApiSettings
from ..core.waiting import wait_for

log = logging.getLogger("oehoe.api")

MAX_REQUEST_BYTES = 8192
# How long a stop waits for the connections that are still open: OpenHop gives the whole plugin 5 s to stop.
STOP_S = 1.0


def receiver_measurements(radios: Any) -> dict[str, Any]:
    """Per radio of a backend that reports its radios itself (``radios`` in its status): what the
    channels do not show already. The counters of the chip (frames, CRC and header errors since the
    channel was set up), the header errors oeHoe saw, how many device errors the chip reported at the
    last check and how many checks found some, how often the radio was set up again, and whether it
    receives now."""
    out: dict[str, Any] = {}
    if not isinstance(radios, list):
        return out
    for radio in radios:
        if not isinstance(radio, dict) or not radio.get("receiver"):
            continue
        entry: dict[str, Any] = {"receiving": radio.get("state") == "receiving"}
        for key in ("header_errors", "chip_frames", "chip_crc_errors", "chip_header_errors", "restarts",
                    "device_error_reports"):
            value = radio.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                entry[key] = value
        entry["device_errors"] = len(radio.get("device_errors") or [])
        out[str(radio["receiver"])] = entry
    return out


def radio_health(receivers: dict[str, Any]) -> dict[str, Any]:
    """Per radio, for OpenHop's sensor page: whether it receives, how often it was set up again and how
    many device errors it reported at the last check. OpenHop names a value after its last key only,
    so each key names its radio (``sx1262_a restarts``); otherwise the values of two radios would look
    the same."""
    out: dict[str, Any] = {}
    for receiver, entry in receivers.items():
        values = {f"{receiver} receiving": entry.get("receiving"), f"{receiver} restarts": entry.get("restarts"),
                  f"{receiver} device errors": entry.get("device_errors")}
        out[receiver] = {k: v for k, v in values.items() if v is not None}
    return out


def stats_document(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Turn the state into the format of OpenHop's sensor."""
    received = sent = 0
    counters = {
        "crc_errors": 0,
        "duplicate_dropped": 0,
        "tx_dropped": 0,
        "tx_retries": 0,
        "lbt_blocked": 0,
        "cad_requests": 0,
        "cad_clear": 0,
        "cad_busy": 0,
        "cad_failed": 0,
        "cad_late": 0,
    }
    channels = {}
    for cid, ch in snapshot.get("channels", {}).items():
        rx = ch["rx"]
        tx = ch["tx"]
        received += rx.get("delivered", 0)
        sent += tx.get("sent", 0)
        counters["crc_errors"] += rx.get("crc_errors", 0)
        counters["duplicate_dropped"] += rx.get("duplicate_dropped", 0)
        counters["tx_dropped"] += tx.get("dropped_ttl", 0) + tx.get("dropped_overflow", 0) + tx.get(
            "dropped_deadline", 0
        ) + tx.get("dropped_hw", 0)
        counters["tx_retries"] += tx.get("retries", 0)
        counters["lbt_blocked"] += tx.get("blocked_lbt", 0)
        for key in ("cad_requests", "cad_clear", "cad_busy", "cad_failed", "cad_late"):
            counters[key] += tx.get(key, 0)
        entry: dict[str, Any] = {"rx": rx.get("delivered", 0), "tx": tx.get("sent", 0), "crc_errors": rx.get("crc_errors", 0)}
        if ch.get("noise_floor_dbm") is not None:
            entry["noise_floor_dbm"] = round(float(ch["noise_floor_dbm"]), 1)
        if rx.get("last_rssi") is not None:
            entry["last_rssi_dbm"] = round(float(rx["last_rssi"]), 1)
        if rx.get("last_snr") is not None:
            entry["last_snr_db"] = round(float(rx["last_snr"]), 1)
        channels[cid] = entry

    # The names OpenHop knows for a modem: it shows them with crc_errors as its own values, so they are
    # not counted a second time under another name.
    counters["rx_packets"] = received
    counters["tx_packets"] = sent
    events = snapshot.get("hw_events", {})
    counters["hw_warnings"] = int(events.get("warning", 0))
    counters["hw_errors"] = int(events.get("error", 0))
    measurements: dict[str, Any] = {
        "tx_queue_pending": sum(ch.get("pending", 0) for ch in snapshot.get("channels", {}).values()),
    }
    telemetry: dict[str, Any] = {
        "radios_connected": sum(1 for r in snapshot.get("radios", {}).values() if r.get("connected")),
        "radios_total": len(snapshot.get("radios", {})),
    }
    receivers = receiver_measurements((snapshot.get("backend_status") or {}).get("radios"))
    if receivers:
        # after the counters and the queue: so each radio has a row of its own on OpenHop's page
        telemetry["radios"] = radio_health(receivers)
    # OpenHop reads board, firmware and uptime under "system". The temperature of
    # the concentrator is a sensor of its own (/api/sensors/<id>), so that
    # it appears once in OpenHop and in its telemetry.
    doc = {
        "system": {
            "board": snapshot.get("board"),
            "firmware": f"oeHoe {__version__}",
            "uptime_sec": snapshot.get("uptime_s", 0),
        },
        "counters": counters,
        "measurements": measurements,
        "telemetry": telemetry,
        "channels": channels,
    }
    if receivers:
        doc["receivers"] = receivers
    return doc


class ApiServer:
    def __init__(self, addon, settings: ApiSettings) -> None:
        self.addon = addon
        self.settings = settings
        self._server = None
        self._writers: set[asyncio.StreamWriter] = set()  # of the connections that are open

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.settings.listen, self.settings.port)
        log.info("API listening on %s:%d", self.settings.listen, self.settings.port)

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for writer in self._writers:  # also of one that has asked nothing yet, such as a browser that connects ahead
            writer.close()
        try:
            await wait_for(self._server.wait_closed(), STOP_S)
        except asyncio.TimeoutError:
            for writer in self._writers:  # one that does not read its answer
                writer.transport.abort()

    def _authorized(self, headers: dict[str, str]) -> bool:
        if not self.settings.username and not self.settings.password:
            return True
        value = headers.get("authorization", "")
        if not value.lower().startswith("basic "):
            return False
        try:
            user, _, password = base64.b64decode(value[6:].strip()).partition(b":")
        except Exception:
            return False
        # As bytes: compare_digest does not take a text with a letter outside ASCII.
        user_ok = not self.settings.username or hmac.compare_digest(user, self.settings.username.encode())
        return hmac.compare_digest(password, self.settings.password.encode()) and user_ok

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            await self._answer(reader, writer)
        except Exception as exc:
            self.addon.log_failure("an answer of the API", exc)
            await self._send(writer, 500, {"error": "oeHoe could not answer this; its log says why"})
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            return
        if len(raw) > MAX_REQUEST_BYTES:
            await self._send(writer, 413, {"error": "request too large"})
            return
        lines = raw.decode("latin-1").split("\r\n")
        try:
            method, target, _ = lines[0].split(" ", 2)
        except ValueError:
            await self._send(writer, 400, {"error": "invalid request"})
            return
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if not self._authorized(headers):
            await self._send(writer, 401, {"error": "not authorised"}, extra={"WWW-Authenticate": 'Basic realm="oeHoe"'})
            return
        path = target.split("?", 1)[0]
        if method != "GET":
            await self._send(writer, 405, {"error": "only GET"})
        elif path == "/api/stats":
            await self._send(writer, 200, stats_document(self.addon.snapshot()))
        elif path == "/api/status":
            await self._send(writer, 200, self.addon.snapshot())
        elif path == "/api/sensors":
            sensors = self.addon.sensors
            await self._send(writer, 200, {"sensors": sensors.summary() if sensors is not None else []})
        elif path.startswith("/api/sensors/"):
            await self._send_sensor(writer, path[len("/api/sensors/"):])
        else:
            await self._send(writer, 404, {"error": "unknown path"})

    async def _send_sensor(self, writer: asyncio.StreamWriter, sensor_id: str) -> None:
        sensors = self.addon.sensors
        if sensors is None or sensors.spec(sensor_id) is None:
            await self._send(writer, 404, {"error": "unknown sensor"})
            return
        reading = sensors.current(sensor_id)
        if not reading.ok:
            await self._send(writer, 503, {"error": reading.error})
            return
        await self._send(writer, 200, dict(reading.data))

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, status: int, body: dict, extra: dict | None = None) -> None:
        reasons = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
                   413: "Payload Too Large", 500: "Internal Server Error", 503: "Service Unavailable"}
        data = json.dumps(body, default=str).encode()
        head = [
            f"HTTP/1.1 {status} {reasons.get(status, 'OK')}",
            "Content-Type: application/json",
            f"Content-Length: {len(data)}",
            "Connection: close",
        ]
        for k, v in (extra or {}).items():
            head.append(f"{k}: {v}")
        try:
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + data)
            await writer.drain()
        except OSError:  # the one who asked is gone
            pass
        finally:
            writer.close()
