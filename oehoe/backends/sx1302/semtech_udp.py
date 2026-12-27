# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Semtech UDP packet forwarder protocol (v2) as spoken by lora_pkt_fwd.

The backend binds one UDP socket on 127.0.0.1; ``lora_pkt_fwd`` is the
client and uses two sockets (upstream and downstream), both connected to it:

==========  =========  =====================================================
Message     Direction  Layout
==========  =========  =====================================================
PUSH_DATA   C -> Py    ver, token(2), 0x00, gateway EUI(8), JSON (rxpk/stat)
PUSH_ACK    Py -> C    ver, token(2), 0x01
PULL_DATA   C -> Py    ver, token(2), 0x02, gateway EUI(8)   (keep-alive)
PULL_ACK    Py -> C    ver, token(2), 0x04
PULL_RESP   Py -> C    ver, token(2), 0x03, JSON {"txpk": {...}} or {"cadreq": {...}}
TX_ACK      C -> Py    ver, token(2), 0x05, gateway EUI(8), optional JSON
==========  =========  =====================================================

PULL_RESP goes to the address the last PULL_DATA came from. The token of a
PULL_RESP comes back in its TX_ACK.

The post-TX extension of the overlay (``lora_pkt_fwd.c`` ``send_tx_ack``): after
the transmission a second TX_ACK follows with
``{"txpk_ack":{"error":..,"phase":"post_tx","tx_result":"sent|blocked|send_failed",
"cad":{"enabled","detected","retries","tx_noisefloor_dbm","reason","duration_ms"},
"lbt":{"enabled","pass","rssi_dbm","threshold_dbm","retries"}}}``.
On the direct ("imme") TX path this post-TX ACK is the only ACK; errors found
before the transmission (TX_FREQ, TOO_LATE, ...) come as a classic TX_ACK
``{"txpk_ack":{"error":"..."}}``, and the TX_POWER warning as
``{"txpk_ack":{"warn":"TX_POWER","value":N}}``. Since the CAD runs on request, the "cad"
part of the post-TX ACK has ``"reason":"on_request"``: the transmission itself runs no CAD.

The CAD extension of the overlay (``lora_pkt_fwd.c`` ``oehoe_handle_cadreq``):
a PULL_RESP with ``{"cadreq":{"freq_hz","sf","bw_hz","symb","peak","min"}}``
(the last three from OpenHop's ``SET_CAD_PARAMS``, 0 or absent for the default)
runs one CAD on the SX1261. The answer is a TX_ACK with the same token and
``{"cad_ack":{"result","noisefloor_dbm","duration_ms"}}``; result is "clear",
"busy", "cad_timeout", "cad_error", "scan_error", "unsupported" or "invalid".

This module also holds the conversions rxpk -> :class:`RxFrame` and
:class:`LoRaParams` -> txpk, and the airtime estimate (the standard Semtech
formula).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import dataclasses
import json
import math
import random
import re
import time
from typing import Any, Optional

from ..base import CadParams, LoRaParams, RxFrame

PROTOCOL_VERSION = 2

PUSH_DATA = 0x00
PUSH_ACK = 0x01
PULL_DATA = 0x02
PULL_RESP = 0x03
PULL_ACK = 0x04
TX_ACK = 0x05

KIND_NAMES = {
    PUSH_DATA: "PUSH_DATA",
    PUSH_ACK: "PUSH_ACK",
    PULL_DATA: "PULL_DATA",
    PULL_RESP: "PULL_RESP",
    PULL_ACK: "PULL_ACK",
    TX_ACK: "TX_ACK",
}

# Messages that carry the 8-byte gateway EUI after the 4-byte header.
_WITH_EUI = (PUSH_DATA, PULL_DATA, TX_ACK)
_HEADER = 4
_HEADER_EUI = 12

# Errors in a classic TX_ACK. The packet was not transmitted.
DROP_ERRORS = frozenset({"TOO_LATE", "TOO_EARLY", "COLLISION_PACKET", "COLLISION_BEACON"})
FATAL_ERRORS = frozenset({"TX_FREQ", "GPS_UNLOCKED", "UNKNOWN"})
# Codes that are only a warning: the transmission goes ahead.
WARNING_CODES = frozenset({"TX_POWER"})

# rxpk "chan" value the HAL overlay gives to packets of the SX1261 LoRa RX
# (channel E): sx1261_lora_rx_fetch() sets if_chain = 9 ("special marker").
# On the SX1302 IF chain 9 is the FSK modem, so a LoRa packet on chan 9 can
# only come from the SX1261.
SX1261_IF_CHAIN = 9
# rxpk "chan" of radio B as a separate LoRa receiver (channel G): the HAL overlay sets
# if_chain = 10 (SX1250_LORA_IF_CHAIN in loragw_sx1250_lora.h), past the IF chains of the SX1302.
RADIO_B_IF_CHAIN = 10

_DATR_RE = re.compile(r"^SF(\d{1,2})BW(\d{2,3})$")
_BW_FROM_DATR = {62: 62_500, 125: 125_000, 250: 250_000, 500: 500_000}
_BW_TO_DATR = {62_500: "62", 125_000: "125", 250_000: "250", 500_000: "500"}


class ProtocolError(ValueError):
    """A datagram or JSON object that does not follow the protocol."""


@dataclasses.dataclass
class Datagram:
    """One parsed datagram."""

    version: int
    token: int
    kind: int
    eui: Optional[bytes] = None
    body: Optional[dict] = None

    @property
    def kind_name(self) -> str:
        return KIND_NAMES.get(self.kind, f"0x{self.kind:02x}")


def eui_from_hex(text: str) -> bytes:
    """Gateway EUI from 16 hex digits (``gateway_ID`` in the config)."""
    raw = bytes.fromhex(text)
    if len(raw) != 8:
        raise ValueError(f"gateway EUI must be 8 bytes, got {len(raw)}")
    return raw


def _header(token: int, kind: int) -> bytes:
    if not 0 <= token <= 0xFFFF:
        raise ValueError(f"token {token} is not a 16-bit value")
    return bytes([PROTOCOL_VERSION, (token >> 8) & 0xFF, token & 0xFF, kind])


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def parse_datagram(data: bytes) -> Datagram:
    """Parse a datagram; raises :class:`ProtocolError` if it is invalid."""
    if len(data) < _HEADER:
        raise ProtocolError(f"datagram too short ({len(data)} bytes)")
    version, kind = data[0], data[3]
    token = (data[1] << 8) | data[2]
    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"unsupported protocol version {version}")
    if kind not in KIND_NAMES:
        raise ProtocolError(f"unknown message type 0x{kind:02x}")
    eui: Optional[bytes] = None
    offset = _HEADER
    if kind in _WITH_EUI:
        if len(data) < _HEADER_EUI:
            raise ProtocolError(f"{KIND_NAMES[kind]} without gateway EUI ({len(data)} bytes)")
        eui = bytes(data[_HEADER:_HEADER_EUI])
        offset = _HEADER_EUI
    rest = bytes(data[offset:])
    body: Optional[dict] = None
    if kind == TX_ACK:
        # The JSON body (if any) starts at the first '{'.
        brace = rest.find(b"{")
        rest = rest[brace:] if brace >= 0 else b""
    rest = rest.rstrip(b"\x00")
    if rest:
        try:
            parsed = json.loads(rest.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolError(f"invalid JSON in {KIND_NAMES[kind]}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ProtocolError(f"JSON in {KIND_NAMES[kind]} is not an object")
        body = parsed
    elif kind in (PUSH_DATA, PULL_RESP):
        raise ProtocolError(f"{KIND_NAMES[kind]} without JSON body")
    return Datagram(version=version, token=token, kind=kind, eui=eui, body=body)


def build_push_data(token: int, eui: bytes, body: dict) -> bytes:
    return _header(token, PUSH_DATA) + bytes(eui) + _json_bytes(body)


def build_push_ack(token: int) -> bytes:
    return _header(token, PUSH_ACK)


def build_pull_data(token: int, eui: bytes) -> bytes:
    return _header(token, PULL_DATA) + bytes(eui)


def build_pull_ack(token: int) -> bytes:
    return _header(token, PULL_ACK)


def build_pull_resp(token: int, txpk: dict) -> bytes:
    return _header(token, PULL_RESP) + _json_bytes({"txpk": txpk})


def build_cad_request(token: int, params: LoRaParams, cad: Optional[CadParams] = None) -> bytes:
    """PULL_RESP with a CAD request instead of a packet."""
    body: dict[str, Any] = {
        "freq_hz": int(params.frequency),
        "sf": int(params.spreading_factor),
        "bw_hz": int(params.bandwidth),
    }
    if cad is not None:
        body.update({"symb": int(cad.symbol_code), "peak": int(cad.det_peak), "min": int(cad.det_min)})
    return _header(token, PULL_RESP) + _json_bytes({"cadreq": body})


def build_tx_ack(token: int, eui: bytes, txpk_ack: Optional[dict] = None) -> bytes:
    """TX_ACK; without ``txpk_ack`` it is the plain 12-byte ACK of the HAL."""
    out = _header(token, TX_ACK) + bytes(eui)
    if txpk_ack is not None:
        out += _json_bytes({"txpk_ack": txpk_ack})
    return out


# ---------------------------------------------------------------------------
# TX_ACK
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class TxAck:
    """Contents of a TX_ACK."""

    token: int
    error: str = "NONE"
    warning: Optional[str] = None  # "warn" of a classic ACK (TX_POWER)
    warning_value: Optional[int] = None  # "value": the TX power actually used
    phase: Optional[str] = None  # "post_tx" for the post-TX extension
    tx_result: Optional[str] = None  # "sent", "blocked", "send_failed", ...
    cad: dict = dataclasses.field(default_factory=dict)
    lbt: dict = dataclasses.field(default_factory=dict)

    @property
    def is_post_tx(self) -> bool:
        return self.phase == "post_tx"

    @property
    def is_final(self) -> bool:
        """True if this ACK ends the transmission (post-TX ACK or an error)."""
        if self.is_post_tx:
            return True
        return self.error != "NONE" and self.error not in WARNING_CODES

    @property
    def is_drop(self) -> bool:
        """Classic error ACK for a packet that was dropped and may be retried."""
        return not self.is_post_tx and self.error in DROP_ERRORS


def parse_tx_ack(dg: Datagram) -> TxAck:
    """Interpret a TX_ACK datagram."""
    if dg.kind != TX_ACK:
        raise ProtocolError(f"expected TX_ACK, got {dg.kind_name}")
    ack = TxAck(token=dg.token)
    if not dg.body:
        return ack
    inner = dg.body.get("txpk_ack")
    if not isinstance(inner, dict):
        return ack
    err = inner.get("error")
    if isinstance(err, str) and err:
        ack.error = err
    warn = inner.get("warn")
    if isinstance(warn, str) and warn:
        ack.warning = warn
        value = inner.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            ack.warning_value = int(value)
    phase = inner.get("phase")
    ack.phase = phase if isinstance(phase, str) else None
    tx_result = inner.get("tx_result")
    ack.tx_result = tx_result if isinstance(tx_result, str) else None
    cad = inner.get("cad")
    ack.cad = dict(cad) if isinstance(cad, dict) else {}
    lbt = inner.get("lbt")
    ack.lbt = dict(lbt) if isinstance(lbt, dict) else {}
    return ack


# Results of a CAD request that the overlay can give.
CAD_RESULTS = frozenset({"clear", "busy", "cad_timeout", "cad_error", "scan_error", "unsupported", "invalid"})


@dataclasses.dataclass
class CadAck:
    """Answer to a CAD request: a TX_ACK with ``cad_ack``."""

    token: int
    result: str
    noisefloor_dbm: Optional[float] = None
    duration_ms: Optional[float] = None


def parse_cad_ack(dg: Datagram) -> Optional[CadAck]:
    """The CAD answer in a TX_ACK, or None if this TX_ACK is about a packet."""
    if dg.kind != TX_ACK or not isinstance(dg.body, dict):
        return None
    inner = dg.body.get("cad_ack")
    if not isinstance(inner, dict):
        return None
    result = inner.get("result")
    result = result if isinstance(result, str) and result in CAD_RESULTS else "cad_error"
    nf = inner.get("noisefloor_dbm")
    duration = inner.get("duration_ms")
    return CadAck(
        token=dg.token,
        result=result,
        noisefloor_dbm=float(nf) if isinstance(nf, (int, float)) and not isinstance(nf, bool) and -128 < nf < 0 else None,
        duration_ms=float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
    )


class TokenRegistry:
    """Pending PULL_RESP tokens, each with a future that the TX_ACK resolves.

    The future is registered before the PULL_RESP is sent (the ACK can be
    faster than the code after ``sendto``). ACKs that arrive for a token that
    is no longer pending (for example after a time-out) are kept for
    ``cache_ttl_s`` seconds.
    All methods must be called from the event loop thread.
    """

    def __init__(self, cache_ttl_s: float = 30.0, cache_max: int = 512, rng: Optional[random.Random] = None) -> None:
        self._pending: dict[int, asyncio.Future] = {}
        self._cache: "collections.OrderedDict[int, tuple[float, Any]]" = collections.OrderedDict()
        self._cache_ttl_s = cache_ttl_s
        self._cache_max = cache_max
        self._rng = rng or random.Random()
        self.late_count = 0

    @property
    def pending(self) -> int:
        return len(self._pending)

    def new_token(self) -> int:
        """A random 16-bit token that is not pending."""
        for _ in range(1000):
            token = self._rng.randint(0, 0xFFFF)
            if token not in self._pending:
                return token
        raise RuntimeError("no free TX token")

    def register(self, token: int) -> asyncio.Future:
        if token in self._pending:
            raise ValueError(f"token 0x{token:04x} is already pending")
        fut = asyncio.get_running_loop().create_future()
        self._pending[token] = fut
        return fut

    def resolve(self, token: int, value: Any) -> bool:
        """Hand an ACK to the waiting future; return False if nobody waited."""
        fut = self._pending.pop(token, None)
        if fut is not None and not fut.done():
            fut.set_result(value)
            return True
        self.late_count += 1
        self._store(token, value)
        return False

    def is_pending(self, token: int) -> bool:
        return token in self._pending

    def discard(self, token: int) -> None:
        fut = self._pending.pop(token, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def fail_all(self, exc: BaseException) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)

    def cached(self, token: int) -> Optional[Any]:
        """A late ACK for this token, if it is still in the cache."""
        self._prune()
        entry = self._cache.get(token)
        return entry[1] if entry else None

    def _store(self, token: int, value: Any) -> None:
        self._prune()
        while len(self._cache) >= self._cache_max:
            self._cache.popitem(last=False)
        self._cache[token] = (time.monotonic(), value)
        self._cache.move_to_end(token)

    def _prune(self) -> None:
        now = time.monotonic()
        while self._cache:
            token, (ts, _value) = next(iter(self._cache.items()))
            if now - ts <= self._cache_ttl_s:
                break
            self._cache.popitem(last=False)


# ---------------------------------------------------------------------------
# RX: rxpk -> RxFrame
# ---------------------------------------------------------------------------


def parse_datr(datr: Any) -> tuple[Optional[int], Optional[int]]:
    """``"SF8BW125"`` -> (8, 125000); ``"SF8BW62"`` -> (8, 62500).

    Returns (None, None) for FSK (a number) or an unknown string.
    """
    if not isinstance(datr, str):
        return None, None
    m = _DATR_RE.match(datr.strip())
    if not m:
        return None, None
    bw = _BW_FROM_DATR.get(int(m.group(2)))
    if bw is None:
        return None, None
    return int(m.group(1)), bw


def format_datr(spreading_factor: int, bandwidth_hz: int) -> str:
    """(8, 62500) -> ``"SF8BW62"``, the notation of the HAL overlay."""
    try:
        bw = _BW_TO_DATR[int(bandwidth_hz)]
    except KeyError as exc:
        raise ValueError(f"bandwidth {bandwidth_hz} Hz has no datr notation") from exc
    return f"SF{int(spreading_factor)}BW{bw}"


def parse_codr(codr: Any) -> Optional[int]:
    """``"4/5"`` -> 5; ``"OFF"`` or unknown -> None."""
    if not isinstance(codr, str):
        return None
    m = re.match(r"^4/([5-8])$", codr.strip())
    return int(m.group(1)) if m else None


def format_codr(coding_rate: int) -> str:
    """5 -> ``"4/5"``."""
    if not 5 <= int(coding_rate) <= 8:
        raise ValueError(f"coding rate {coding_rate} is outside 5 to 8")
    return f"4/{int(coding_rate)}"


def rxpk_source(rxpk: dict) -> str:
    """``"sx1261"`` for a packet of the SX1261 LoRa RX, ``"radio_b"`` for one of radio B
    (channel G), otherwise ``"sx1302"``.

    The HAL overlay marks SX1261 packets with IF chain 9 (``chan`` 9, a LoRa
    packet on the FSK chain number) and packets of radio B with IF chain 10. As a
    last rule a 62.5 kHz packet is from the SX1261: the SX1302 cannot demodulate
    62.5 kHz.
    """
    if str(rxpk.get("modu", "LORA")).upper() == "LORA":
        try:
            chan = int(rxpk.get("chan", -1))
            if chan == SX1261_IF_CHAIN:
                return "sx1261"
            if chan == RADIO_B_IF_CHAIN:
                return "radio_b"
        except (TypeError, ValueError):
            pass
        _sf, bw = parse_datr(rxpk.get("datr"))
        if bw == 62_500:
            return "sx1261"
    return "sx1302"


def rxpk_to_frame(rxpk: dict, received_at: Optional[float] = None) -> Optional[RxFrame]:
    """Turn one ``rxpk`` object into an :class:`RxFrame`.

    Returns None for non-LoRa packets (FSK). Raises :class:`ProtocolError` for
    a LoRa packet with missing or invalid fields. ``crc_ok`` is ``stat == 1``
    (1 = CRC ok, -1 = CRC error, 0 = no CRC).

    ``codr`` is the coding rate of the sender, from the header of its packet. ``foff`` (the frequency
    of the sender minus that of the channel, in Hz) says something of the sender only in a packet of
    the SX1302 itself: for the other radios the packet forwarder fills in 0.
    """
    if not isinstance(rxpk, dict):
        raise ProtocolError("rxpk entry is not an object")
    modu = str(rxpk.get("modu", "LORA")).upper()
    if modu != "LORA":
        return None
    sf, bw = parse_datr(rxpk.get("datr"))
    if sf is None or bw is None:
        raise ProtocolError(f"invalid datr {rxpk.get('datr')!r}")
    try:
        freq_hz = int(round(float(rxpk["freq"]) * 1_000_000))
    except (KeyError, TypeError, ValueError) as exc:
        raise ProtocolError(f"invalid freq {rxpk.get('freq')!r}") from exc
    data = rxpk.get("data")
    if not isinstance(data, str):
        raise ProtocolError("rxpk without data")
    try:
        payload = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProtocolError(f"invalid base64 in rxpk data: {exc}") from exc
    try:
        rssi = float(rxpk.get("rssi", rxpk.get("rssis")))
        snr = float(rxpk.get("lsnr", 0.0))
    except (TypeError, ValueError) as exc:
        raise ProtocolError("invalid rssi or lsnr in rxpk") from exc
    try:
        stat = int(rxpk.get("stat", -1))
    except (TypeError, ValueError):
        stat = -1
    tmst = rxpk.get("tmst")
    rssis = rxpk.get("rssis")
    source = rxpk_source(rxpk)
    foff = rxpk.get("foff") if source == "sx1302" else None
    frame = RxFrame(
        payload=payload,
        frequency=freq_hz,
        bandwidth=bw,
        spreading_factor=sf,
        rssi=rssi,
        snr=snr,
        crc_ok=stat == 1,
        coding_rate=parse_codr(rxpk.get("codr")),
        source=source,
        tmst=int(tmst) if isinstance(tmst, (int, float)) and not isinstance(tmst, bool) else None,
        signal_rssi=float(rssis) if isinstance(rssis, (int, float)) and not isinstance(rssis, bool) else None,
        freq_offset_hz=float(foff) if isinstance(foff, (int, float)) and not isinstance(foff, bool) else None,
    )
    if received_at is not None:
        frame.received_at = received_at
    return frame


# ---------------------------------------------------------------------------
# TX: LoRaParams -> txpk
# ---------------------------------------------------------------------------


def build_txpk(params: LoRaParams, payload: bytes, rf_chain: int = 0) -> dict:
    """The txpk for one transmission.

    Always ``imme: true`` (direct send, past the JIT queue) and
    ``rfch: 0``: every channel transmits through SX1250 RF0 with the FEM,
    also channel E on 62.5 kHz.
    """
    if not 1 <= len(payload) <= 255:
        raise ValueError(f"payload of {len(payload)} bytes; LoRa allows 1 to 255")
    return {
        "imme": True,
        "freq": round(params.frequency / 1e6, 6),
        "rfch": int(rf_chain),
        "powe": int(params.tx_power),
        "modu": "LORA",
        "datr": format_datr(params.spreading_factor, params.bandwidth),
        "codr": format_codr(params.coding_rate),
        "ipol": False,
        "size": len(payload),
        "data": base64.b64encode(payload).decode("ascii"),
        "prea": int(params.preamble_length),
        "ncrc": False,
    }


def estimate_lora_airtime_ms(
    payload_size: int,
    sf: int = 8,
    bw_hz: int = 125000,
    cr: int = 5,
    preamble: int = 17,
    explicit_header: bool = True,
    crc_on: bool = True,
    low_dr_optimize: Optional[bool] = None,
) -> float:
    """Estimated LoRa airtime in milliseconds.

    Standard Semtech formula. ``cr`` is the denominator (5 to 8 for 4/5 to
    4/8). Low data rate optimisation is, unless given, on where the HAL
    transmits with it (SET_PPM_ON in loragw_sx1302.h): SF11 and SF12 at
    125 kHz and SF12 at 250 kHz, never at 62.5 kHz.
    """
    if low_dr_optimize is None:
        low_dr_optimize = (sf >= 11 and bw_hz == 125000) or (sf == 12 and bw_hz == 250000)
    t_sym_ms = (2 ** sf) / (bw_hz / 1000.0)
    t_preamble_ms = (preamble + (4.25 if sf >= 7 else 6.25)) * t_sym_ms  # SF5 and SF6: a longer sync, and 8 bits less below
    de = 1 if low_dr_optimize else 0
    ih = 0 if explicit_header else 1
    crc_val = 1 if crc_on else 0
    numerator = 8 * payload_size - 4 * sf + (28 if sf >= 7 else 20) + 16 * crc_val - 20 * ih
    denominator = 4 * (sf - 2 * de)
    n_payload = 8 + max(0, math.ceil(numerator / denominator)) * cr
    return t_preamble_ms + n_payload * t_sym_ms


def params_airtime_ms(params: LoRaParams, payload_size: int) -> float:
    """Airtime of a packet with these air settings."""
    return estimate_lora_airtime_ms(
        payload_size,
        sf=params.spreading_factor,
        bw_hz=params.bandwidth,
        cr=params.coding_rate,
        preamble=params.preamble_length,
    )
