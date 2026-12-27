# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The virtual openHop Modem: one TCP port per OpenHop radio.

OpenHop connects to it with its own radio type ``modem_tcp``
(``TCPLoRaRadio`` in openhop_core). The behaviour follows the openHop Modem
firmware and what the client expects:

- PING, SET_CONFIG, TX_REQUEST/TX_DONE, RX_START/RX_STARTED and RX_PACKET are
  the core; STATUS_REQ, NOISE_REQ and GET_RF_CAPS always get a quick answer,
  so the client never waits for a timeout;
- CAD_REQUEST runs a real CAD on the hardware, through the TX queue,
  with the thresholds of SET_CAD_PARAMS. OpenHop does the waiting when the
  channel is busy. Without CAD on the channel the answer is "clear"; a CAD
  that did not finish gives ERR_CAD_FAILED, which OpenHop treats as clear,
  or nothing when OpenHop has stopped waiting for it (``CAD_ERROR_S``);
- SET_CONFIG is answered right away. OpenHop chooses the air settings of its
  radio: the addon checks them against the hardware (otherwise
  ``ERR_INVALID_CONFIG``) and applies them a moment later, together with
  the other settings OpenHop pushes one by one;
- GET_RF_CAPS reports the boosted RX gain for a receiver that has one; the
  addon follows SET_RX_BOOST;
- CMD_ERROR has no request id; the server only sends it when the request
  itself fails;
- one client at a time: a new connection replaces the old one;
- what goes to OpenHop waits in a bounded outbox (``OUTBOX_LIMIT`` frames).
  A client that stops reading is disconnected when it is full, with a
  warning and the number of frames that did not go out; OpenHop connects
  again. A connection that closes gets ``CLOSE_GRACE_S`` to take what is
  queued, and is then dropped, so stopping always finishes.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import hmac
import ipaddress
import logging
import struct
import time
from typing import Callable, Optional, Protocol

from ..backends.base import TX_BLOCKED, CadOutcome, CadParams, ChannelSpec, LoRaParams, RadioBackend, RxFrame
from ..core.config import RadioSpec
from ..core.rx_pipeline import RxPipeline
from ..core.tx_scheduler import TxOutcome, TxScheduler
from ..core.waiting import wait_for
from . import frames as fr

log = logging.getLogger("oehoe.modem")

# Frames waiting for a client that does not read. The socket buffer (64 KiB by default,
# some 250 received packets) fills first, so a full outbox means OpenHop has stopped
# reading; the connection is closed then.
OUTBOX_LIMIT = 64
# How long a closing connection may still write out what is queued before it is dropped.
CLOSE_GRACE_S = 2.0
# OpenHop waits at most 1.0 s for the answer to a CAD, then it goes on with the packet. An error has no request id: one
# that comes later than that is the answer to the packet for OpenHop, which then counts it as failed although it goes on
# the air. So the error of a CAD goes out within this time, or not at all.
CAD_ERROR_S = 0.9
# After settings that were refused OpenHop connects again every 30 s, for as long as they stay: the log says it once,
# and again after this time.
CONFIG_REPEAT_S = 3600.0
# OpenHop waits 10.0 s for the answer to a packet, counted from just before it sends the request, and its answers carry
# no number: one that comes later is taken for the answer to the packet after it, and an error then fails whatever
# OpenHop asked last. So an answer that is not ready within this time is not sent: OpenHop has given the packet up.
TX_ANSWER_S = 9.8
# A connection without the token of the modem, or with another one, is refused; OpenHop then tries again every 30 s for as
# long as that lasts. The log says so once, and again after this time or when the reason changes; the status counts them.
UNAUTHORIZED_REPEAT_S = 3600.0
# A modem that does not transmit refuses every packet of OpenHop. The log says so at the first one, and again after this
# time or when the reason changes; the page counts them all.
TX_REFUSED_REPEAT_S = 3600.0
# A connection is OpenHop from its first valid frame on (with a token: from its AUTH with that token). OpenHop sends that
# frame right after connecting; a connection that has sent none after this time is something else (a check of the
# port, a scanner) and is closed. Until then it does not take the place of the connection OpenHop has.
FIRST_FRAME_S = 5.0
# How many connections may wait for their first frame at a time, so that a port that is open to a network cannot be made
# to hold as many connections as someone opens in FIRST_FRAME_S. With one more, one is closed: the oldest of the address
# that has the most of them waiting (an IPv6 address counts by its /64: one sender has all of those). With as many each,
# not the address OpenHop last connected from, and then the one that waits longest. So an address that opens many closes
# its own, and an OpenHop that comes back from its own address keeps its connection (it waits a moment too, until its
# first frame is read). Not covered: a stream from the address of OpenHop itself, and a first OpenHop among a stream
# from many addresses.
MAX_SILENT = 8
# For how long the status says that connections were refused for the token. OpenHop tries again within 30 s, so without
# OpenHop connected a refusal older than this is over (OpenHop stopped trying). With OpenHop connected it is someone
# else who tries: that stays shown longer.
UNAUTHORIZED_SHOWN_S = 120.0
UNAUTHORIZED_SHOWN_CONNECTED_S = 3600.0


class ModemController(Protocol):
    """What a modem server asks of the addon (``Addon`` implements it)."""

    def effective_channel(self, channel_id: str) -> ChannelSpec: ...

    def request_change(
        self, channel_id: str, *, params: Optional[LoRaParams] = None, rx_boost: Optional[bool] = None
    ) -> list[str]: ...


@dataclasses.dataclass
class ModemStats:
    connections: int = 0
    rx_delivered: int = 0
    tx_requests: int = 0
    tx_done: int = 0
    tx_failed: int = 0
    tx_refused: int = 0  # refused because no channel of this modem transmits (receive only, or settings it cannot send)
    tx_answers_late: int = 0  # answers to a packet that were not sent: OpenHop no longer waited for them (TX_ANSWER_S)
    unauthorized: int = 0  # connections refused for the token of this modem, since the start
    unauthorized_run: int = 0  # ... since OpenHop last connected (or since the start): what the page counts
    unauthorized_why: str = ""  # "no token" or "wrong token": the last of those, until OpenHop connects with the token
    cad_requests: int = 0
    cad_clear: int = 0
    cad_busy: int = 0
    cad_failed: int = 0
    cad_skipped: int = 0  # answered "clear" without a CAD, because this modem does not transmit
    config_accepted: int = 0
    config_rejected: int = 0
    unknown_commands: int = 0
    frame_crc_errors: int = 0
    outbox_overflows: int = 0  # connections closed because OpenHop stopped reading
    # Frames for OpenHop that oeHoe dropped from its outbox because of that. What was already
    # handed to the socket (its buffer, a frame in a hanging write) goes with the connection and
    # is not counted: the socket does not tell how many frames that is.
    frames_dropped: int = 0
    last_rssi: float = 0.0
    last_snr: float = 0.0
    last_config_error: str = ""  # why the last SET_CONFIG from OpenHop was refused; empty once one fits
    last_config_request: str = ""  # what OpenHop asked for then
    last_config_problems: list = dataclasses.field(default_factory=list)  # the same reasons, one by one

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def _describe_request(p) -> str:
    """What OpenHop asked for, for the plugin page."""
    return (f"{p.frequency / 1e6:.3f} MHz, {p.bandwidth / 1000:g} kHz, SF{p.spreading_factor}, "
            f"CR 4/{p.coding_rate}, {p.tx_power} dBm")


def address_group(host: str) -> str:
    """What the connections of an address count under: the address itself, and an IPv6 address by its /64."""
    try:
        address = ipaddress.ip_address(str(host).split("%", 1)[0])
    except ValueError:
        return str(host)
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(address) >> 64 << 64, 64)))


class _Client:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, authed: bool,
                 on_drop: Optional[Callable[["_Client", int, bool], None]] = None) -> None:
        self.reader = reader
        self.writer = writer
        self.authed = authed
        self.configured = False
        self.again = False  # OpenHop tries again, after an attempt of which the settings were refused
        self.served = False  # it is (or was) the connection of OpenHop: it sent a valid frame, with the token if there is one
        self.commands = 0  # received so far
        self.outbox: collections.deque[bytes] = collections.deque()
        self._wake = asyncio.Event()
        self._on_drop = on_drop  # (client, frames dropped, because the outbox was full)
        self._abort_timer: Optional[asyncio.TimerHandle] = None
        self.closing = False  # nothing new is queued; what is queued still goes out
        self.closed = False
        self.peer = writer.get_extra_info("peername")
        self.host = self.peer[0] if isinstance(self.peer, (tuple, list)) and self.peer else str(self.peer)  # its address
        self.group = address_group(self.host)  # what its silent connections count under (MAX_SILENT)
        self.since = time.monotonic()  # when it connected
        self.writer_task: Optional[asyncio.Task] = None

    def send(self, data: bytes) -> bool:
        """Queue a frame; False when it does not go out (closing, or the client stopped reading)."""
        if self.closing:
            return False
        if len(self.outbox) >= OUTBOX_LIMIT:
            self.abort(overflow=True)  # the waiting frames and this one are dropped
            return False
        self.outbox.append(data)
        self._wake.set()
        return True

    async def pump(self) -> None:
        """Write everything from the outbox in order; only close afterwards."""
        try:
            while True:
                while self.outbox:
                    self.writer.write(self.outbox.popleft())
                    await self.writer.drain()
                if self.closing:
                    break
                self._wake.clear()
                await self._wake.wait()
        except ConnectionError:
            pass
        finally:
            self.closed = True
            if self._abort_timer is not None:
                self._abort_timer.cancel()
            try:
                self.writer.close()
            except Exception:
                pass

    def close(self) -> None:
        """Close cleanly: the outbox is written out first, within CLOSE_GRACE_S."""
        if self.closing:
            return
        self.closing = True
        self._wake.set()
        self._abort_timer = asyncio.get_running_loop().call_later(CLOSE_GRACE_S, self.abort)

    def abort(self, overflow: bool = False) -> int:
        """Drop the connection now, with what is still queued; returns the number of frames dropped.

        ``overflow``: the outbox was full, and the frame that did not fit counts as dropped too.
        """
        dropped = len(self.outbox) + (1 if overflow else 0)
        self.outbox.clear()
        self.closing = True
        self._wake.set()
        if not self.closed:
            try:
                self.writer.transport.abort()
            except Exception:
                pass
        if (dropped or overflow) and self._on_drop is not None:
            self._on_drop(self, dropped, overflow)
        return dropped


class ModemServer:
    """One virtual modem."""

    def __init__(
        self,
        radio: RadioSpec,
        channels: dict[str, ChannelSpec],
        scheduler: TxScheduler,
        rx: RxPipeline,
        backend: RadioBackend,
        *,
        host: str = "127.0.0.1",
        version: str = "oeHoe",
        controller: Optional[ModemController] = None,
    ) -> None:
        self.radio = radio
        self._channels = channels
        self._controller = controller
        self.scheduler = scheduler
        self.rx = rx
        self.backend = backend
        self.host = host
        self.version = version
        self.stats = ModemStats()
        self._client: Optional[_Client] = None
        self._server: Optional[asyncio.base_events.Server] = None
        self._started = time.monotonic()
        self._tx_tasks: set[asyncio.Task] = set()
        self._handlers: set[asyncio.Task] = set()  # one per connection, also one that is closing
        self._clients: set[_Client] = set()
        self.cad_params: Optional[CadParams] = None  # from SET_CAD_PARAMS
        # Why the settings of OpenHop were refused when it connected, until they fit, and when the log last said so.
        self._refused: list[str] = []
        self._refused_logged = 0.0
        # Why the last packet of OpenHop was refused, and when the log last said so (TX_REFUSED_REPEAT_S).
        self._tx_refusal_said = ""
        self._tx_refusal_logged = 0.0
        self._unauthorized_logged: dict[str, float] = {}  # per reason: when the log last said a connection was refused
        self._unauthorized_at: Optional[float] = None  # when the last one was refused (monotonic)
        self._openhop_group: Optional[str] = None  # the address OpenHop last connected from (address_group)
        self._silent_closed_logged = 0.0  # when the log last said that a connection that said nothing was closed
        self._silent_logged = 0.0  # ... and that it closed connections that said nothing, for their number (MAX_SILENT)

    # ------------------------------------------------------------------

    @property
    def primary(self) -> ChannelSpec:
        """The channel of this modem, with a change from OpenHop that is still waiting."""
        if self._controller is not None:
            return self._controller.effective_channel(self.radio.primary_channel)
        return self._channels[self.radio.primary_channel]

    @property
    def connected(self) -> bool:
        return self._client is not None and not self._client.closing

    @property
    def unauthorized_age_s(self) -> Optional[float]:
        """How long ago the last connection was refused for the token; None when none was since OpenHop connected."""
        if self._unauthorized_at is None or not self.stats.unauthorized_why:
            return None
        return time.monotonic() - self._unauthorized_at

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on_connect, self.host, self.radio.port)
        log.info(
            "Virtual modem '%s' listening on %s:%d (channels: %s)",
            self.radio.id,
            self.host,
            self.radio.port,
            ", ".join(self.radio.channels),
        )

    async def stop(self) -> None:
        """Stop listening and close every connection; returns once all their tasks are done.

        Each client gets ``CLOSE_GRACE_S`` to take what is queued; a client that does
        not read is dropped then. The answers still waiting for the TX queue are cancelled.
        """
        if self._server:
            self._server.close()
        clients = list(self._clients)
        for client in clients:
            client.close()
        writers = [c.writer_task for c in clients if c.writer_task is not None]
        if writers:
            await asyncio.wait(writers, timeout=CLOSE_GRACE_S)
        for client in clients:
            if not client.closed:
                client.abort()
        for task in list(self._tx_tasks):
            task.cancel()
        tasks = [t for t in writers + list(self._handlers) + list(self._tx_tasks) if not t.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=CLOSE_GRACE_S)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=CLOSE_GRACE_S)
        if self._server:
            try:
                await wait_for(self._server.wait_closed(), CLOSE_GRACE_S)
            except asyncio.TimeoutError:
                log.warning("Modem '%s': the listening socket did not close within %.0f s", self.radio.id, CLOSE_GRACE_S)

    def update_channels(self, channels: dict[str, ChannelSpec]) -> None:
        self._channels = channels

    # ------------------------------------------------------------------
    # Received packets to OpenHop
    # ------------------------------------------------------------------

    def deliver(self, channel: ChannelSpec, frame: RxFrame) -> bool:
        client = self._client
        if client is None or client.closing or not client.configured:
            return False
        try:
            payload = fr.pack_rx_packet(frame.payload, frame.rssi, frame.snr)
        except ValueError:
            return False
        if not client.send(fr.build_frame(fr.CMD_RX_PACKET, payload)):
            return False
        self.stats.rx_delivered += 1
        self.stats.last_rssi = frame.rssi
        self.stats.last_snr = frame.snr
        return True

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _client_dropped(self, client: _Client, dropped: int, overflow: bool) -> None:
        """Count and report frames for OpenHop that did not go out."""
        self.stats.frames_dropped += dropped
        if overflow:
            self.stats.outbox_overflows += 1
            log.warning("Modem '%s': %s does not read what oeHoe sends (%d frames waiting); closing the connection, "
                        "%d frames dropped", self.radio.id, client.peer, OUTBOX_LIMIT, dropped)
        else:
            log.warning("Modem '%s': %s did not take %d frames within %.0f s of closing; dropped",
                        self.radio.id, client.peer, dropped, CLOSE_GRACE_S)

    async def _on_connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handler = asyncio.current_task()
        if handler is not None:
            self._handlers.add(handler)
        client = _Client(reader, writer, authed=not self.radio.token, on_drop=self._client_dropped)
        self._clients.add(client)
        self._limit_silent()
        client.again = bool(self._refused)
        client.writer_task = asyncio.create_task(client.pump())
        # Not OpenHop yet: that it becomes at its first valid frame (_take_over). Without one by this time it is closed.
        first_frame_by = time.monotonic() + FIRST_FRAME_S
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                import socket

                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        parser = fr.FrameParser()
        try:
            while not client.closing:
                if client.served:
                    data = await reader.read(4096)
                else:  # the limit ends the wait for a first frame; what comes in at that very moment is not read any more
                    try:
                        data = await wait_for(reader.read(4096), max(0.0, first_frame_by - time.monotonic()))
                    except TimeoutError:
                        self._close_silent(client)
                        break
                if not data:
                    break
                for frame in parser.feed(data):
                    self._dispatch(client, frame)
                    if client.closing:
                        break
                self.stats.frame_crc_errors = parser.crc_errors
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            client.close()
            if self._client is client:
                self._client = None
                # What was refused while OpenHop was connected was something else: it is not why OpenHop is away now.
                self.stats.unauthorized_why, self.stats.unauthorized_run = "", 0
            try:
                task = client.writer_task
                if task is not None:
                    # It ends within CLOSE_GRACE_S (then the connection is dropped); the
                    # time-out is only a safety net, so this handler always ends.
                    done, _ = await asyncio.wait({task}, timeout=CLOSE_GRACE_S * 2)
                    if not done:
                        log.warning("Modem '%s': the writer for %s did not stop; cancelled", self.radio.id, client.peer)
                        task.cancel()
                        await asyncio.wait({task}, timeout=CLOSE_GRACE_S)
            finally:
                self._clients.discard(client)
                if handler is not None:
                    self._handlers.discard(handler)
                quiet = not client.served or (client.again and not client.configured)  # it never was OpenHop, or again
                log.log(logging.DEBUG if quiet else logging.INFO,
                        "Modem '%s': connection with %s closed", self.radio.id, client.peer)

    def _take_over(self, client: _Client) -> None:
        """This connection speaks the protocol, and gave the token when there is one: from now on it is OpenHop, in the
        place of the connection that was."""
        if client is self._client or client.closing:
            return
        old = self._client
        if old is not None and not old.closing:
            log.info("Modem '%s': new connection from %s replaces %s", self.radio.id, client.peer, old.peer)
            old.close()
        self._client = client
        client.served = True
        self.stats.connections += 1
        self.stats.unauthorized_why = ""  # OpenHop is there, with the token when there is one
        self.stats.unauthorized_run = 0  # a refusal from now on is someone else ...
        self._unauthorized_logged.clear()  # ... and the log says the first of those at once
        self._openhop_group = client.group
        log.log(logging.DEBUG if client.again else logging.INFO,
                "Modem '%s': OpenHop connected from %s", self.radio.id, client.peer)

    def _limit_silent(self) -> None:
        """Keep at most MAX_SILENT connections that have sent no valid frame yet. Each one too many closes the oldest of
        the address that has the most of them: who opens many closes his own, not the one of somebody else."""
        silent = sorted((c for c in self._clients if not c.served and not c.closing), key=lambda c: c.since)
        too_many = len(silent) - MAX_SILENT
        if too_many <= 0:
            return
        now = time.monotonic()
        if now - self._silent_logged >= UNAUTHORIZED_REPEAT_S or not self._silent_logged:
            self._silent_logged = now
            log.warning("Modem '%s': too many connections that say nothing (more than %d at a time, the last one from %s): "
                        "closing the oldest. That is not OpenHop; look at what reaches port %d",
                        self.radio.id, MAX_SILENT, silent[-1].peer, self.radio.port)
        waiting: dict[str, list[_Client]] = {}
        for client in silent:  # oldest first, per address
            waiting.setdefault(client.group, []).append(client)
        for _ in range(too_many):
            # The address with the most of them; with as many each, not the one OpenHop last came from, and then the
            # one whose oldest waits longest.
            most = max(waiting.values(), key=lambda clients: (len(clients), clients[0].group != self._openhop_group,
                                                              -clients[0].since))
            most.pop(0).close()
            if not most:
                waiting = {group: clients for group, clients in waiting.items() if clients}

    def _unauthorized(self, client: _Client, why: str) -> None:
        """Refuse a connection that gave no token (``why`` "no token") or another one ("wrong token"), and close it."""
        self.stats.unauthorized += 1
        self.stats.unauthorized_run += 1
        now = time.monotonic()
        self._unauthorized_at = now
        said = self._unauthorized_logged.get(why)  # per reason: taking turns does not fill the log
        if said is None or now - said >= UNAUTHORIZED_REPEAT_S:
            self._unauthorized_logged[why] = now
            gave = "no token" if why == "no token" else "another token"
            if self.connected:  # OpenHop is there with the token: this is something else, and the token does its work
                log.warning("Modem '%s': a connection from %s gave %s and is refused, while OpenHop is connected: something "
                            "else tries port %d (%d refused since the start). Keep the token of this modem, and make it "
                            "long (16 characters or more)", self.radio.id, client.peer, gave, self.radio.port,
                            self.stats.unauthorized)
            else:
                log.warning("Modem '%s': a connection from %s gave %s and is refused (%d since the start). This modem has "
                            "a token: OpenHop only connects with the same one. Set the same token for this radio in "
                            "OpenHop, or take the token off this modem in the settings of oeHoe", self.radio.id,
                            client.peer, gave, self.stats.unauthorized)
        self.stats.unauthorized_why = why
        self._error(client, fr.ERR_UNAUTHORIZED)
        client.close()

    def _close_silent(self, client: _Client) -> None:
        """FIRST_FRAME_S after it connected: a connection that is not OpenHop by now is closed."""
        if client.served or client.closing:
            return
        # One line an hour says it; a port that is tried all the time would fill the log (up to 8 lines in 5 s).
        now = time.monotonic()
        first = not self._silent_closed_logged or now - self._silent_closed_logged >= UNAUTHORIZED_REPEAT_S
        if first:
            self._silent_closed_logged = now
        log.log(logging.INFO if first else logging.DEBUG,
                "Modem '%s': the connection from %s sent no valid frame within %.0f s and is closed: that is not OpenHop%s",
                self.radio.id, client.peer, FIRST_FRAME_S, " (more of these are not in the log for an hour)" if first else "")
        client.close()

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def _reply(self, client: _Client, cmd: int, payload: bytes = b"") -> None:
        client.send(fr.build_frame(cmd, payload))

    def _error(self, client: _Client, code: int) -> None:
        client.send(fr.build_frame(fr.CMD_ERROR, bytes([code])))

    def _dispatch(self, client: _Client, frame: fr.Frame) -> None:
        cmd, payload = frame.cmd, frame.payload
        client.commands += 1
        if not client.authed and cmd != fr.CMD_AUTH:
            # Like the firmware: with a token, AUTH must be the first command.
            self._unauthorized(client, "no token")
            return

        if client.authed:  # without a token: OpenHop from its first frame on
            self._take_over(client)
        if cmd == fr.CMD_AUTH:
            if not self.radio.token or hmac.compare_digest(payload, self.radio.token.encode()):
                client.authed = True
                self._take_over(client)
                self._reply(client, fr.CMD_AUTH_OK)
            else:
                self._unauthorized(client, "wrong token")
        elif cmd == fr.CMD_PING:
            self._reply(client, fr.CMD_PONG)
        elif cmd == fr.CMD_SET_CONFIG:
            self._handle_set_config(client, payload)
        elif cmd == fr.CMD_GET_CONFIG:
            self._reply(client, fr.CMD_CONFIG_RESP, self.current_config().pack())
        elif cmd == fr.CMD_TX_REQUEST:
            self._handle_tx(client, payload)
        elif cmd == fr.CMD_RX_START:
            # Receiving is already running: the hardware restores it after transmitting.
            self._reply(client, fr.CMD_RX_STARTED)
        elif cmd == fr.CMD_CAD_REQUEST:
            self._handle_cad(client)
        elif cmd == fr.CMD_SET_CAD_PARAMS:
            # symNum (RadioLib code) | detPeak | detMin | exitMode, echoed like the firmware.
            if len(payload) != 4 or payload[0] > 0x04:
                self._error(client, fr.ERR_INVALID_CONFIG)
            else:
                self.cad_params = CadParams(
                    symbol_code=payload[0], det_peak=payload[1], det_min=payload[2], exit_mode=payload[3])
                self._reply(client, fr.CMD_CAD_PARAMS_RESP, payload)
        elif cmd == fr.CMD_STATUS_REQ:
            self._reply(client, fr.CMD_STATUS_RESP, self._status_payload())
        elif cmd == fr.CMD_NOISE_REQ:
            self._reply(client, fr.CMD_NOISE_RESP, fr.pack_noise(self.noise_floor_dbm()))
        elif cmd == fr.CMD_GET_RF_CAPS:
            # No AGC or FEM control through this protocol; RX boost where the receiver has it.
            caps = fr.RF_CAP_RX_BOOSTED_GAIN if self.backend.supports_rx_boost(self.primary) else 0
            self._reply(client, fr.CMD_RF_CAPS_RESP, struct.pack("<I", caps))
        elif cmd == fr.CMD_SET_RX_BOOST:
            self._handle_set_rx_boost(client, payload)
        elif cmd == fr.CMD_GET_RX_BOOST:
            ch = self.primary
            if not self.backend.supports_rx_boost(ch):
                self._error(client, fr.ERR_UNSUPPORTED)
            else:
                state = ch.rx_boost if ch.rx_boost is not None else self.backend.rx_boost_default(ch)
                self._reply(client, fr.CMD_RX_BOOST_RESP, bytes([1 if state else 0]))
        elif cmd in (
            fr.CMD_SET_AGC_INTERVAL,
            fr.CMD_GET_AGC_INTERVAL,
            fr.CMD_SET_FEM_STATE,
            fr.CMD_GET_FEM_STATE,
            fr.CMD_SET_WIFI,
            fr.CMD_GET_WIFI,
            fr.CMD_WIFI_RESET,
        ):
            self._error(client, fr.ERR_UNSUPPORTED)
        elif cmd == fr.CMD_GET_VERSION:
            self._reply(client, fr.CMD_VERSION_RESP, self.version.encode()[:64])
        else:
            self.stats.unknown_commands += 1
            self._error(client, fr.ERR_INVALID_CMD)

    # ------------------------------------------------------------------

    def current_config(self) -> fr.RadioConfig:
        p = self.primary.params
        return fr.RadioConfig(
            frequency=p.frequency,
            bandwidth=p.bandwidth,
            spreading_factor=p.spreading_factor,
            coding_rate=p.coding_rate,
            tx_power=p.tx_power,
            sync_word=p.sync_word,
            preamble_length=p.preamble_length,
        )

    def _reject_config(self, client: _Client, problems: list[str]) -> None:
        self.stats.config_rejected += 1
        self.stats.last_config_error = "; ".join(problems)
        self.stats.last_config_problems = list(problems)
        if client.configured:
            log.warning(
                "Modem '%s': OpenHop asks for settings this hardware cannot do (%s); the old settings stay.",
                self.radio.id,
                self.stats.last_config_error,
            )
        else:  # OpenHop closes the connection now: without settings that fit it does not use this modem at all
            now = time.monotonic()
            said = problems == self._refused and now - self._refused_logged < CONFIG_REPEAT_S
            if not said:
                self._refused, self._refused_logged = list(problems), now
            log.log(
                logging.DEBUG if said else logging.WARNING,
                "Modem '%s': OpenHop asks for settings this hardware cannot do (%s). Until you change them in OpenHop "
                "(Configuration, Radio Hardware) this radio does not receive or transmit. OpenHop tries again every 30 s.",
                self.radio.id,
                self.stats.last_config_error,
            )
        self._error(client, fr.ERR_INVALID_CONFIG)

    def _handle_set_config(self, client: _Client, payload: bytes) -> None:
        try:
            cfg = fr.RadioConfig.unpack(payload)
        except ValueError:
            self.stats.config_rejected += 1
            self._error(client, fr.ERR_INVALID_CONFIG)
            return
        current = self.primary
        # The PHY sync word is one byte (0x12 for MeshCore); keep the planned form when it matches.
        sync_word = current.params.sync_word if (cfg.sync_word & 0xFF) == (current.params.sync_word & 0xFF) else cfg.sync_word
        params = dataclasses.replace(
            current.params,
            frequency=int(cfg.frequency),
            bandwidth=int(cfg.bandwidth),
            spreading_factor=int(cfg.spreading_factor),
            coding_rate=int(cfg.coding_rate),
            tx_power=int(cfg.tx_power),
            sync_word=int(sync_word),
            preamble_length=int(cfg.preamble_length),
        )
        if self._controller is None:
            problems = params.problems() or (["only the planned settings"] if params != current.params else [])
        else:
            problems = self._controller.request_change(self.radio.primary_channel, params=params)
        if problems:
            self.stats.last_config_request = _describe_request(params)
            self._reject_config(client, problems)
            return
        client.configured = True
        if self._refused:
            self._refused = []
            log.info("Modem '%s': OpenHop is connected, and its settings fit now (%s)", self.radio.id, _describe_request(params))
        self.stats.config_accepted += 1
        self.stats.last_config_error = ""
        self.stats.last_config_request = ""
        self.stats.last_config_problems = []
        self._reply(client, fr.CMD_CONFIG_RESP, payload)

    def _handle_set_rx_boost(self, client: _Client, payload: bytes) -> None:
        if not self.backend.supports_rx_boost(self.primary):
            self._error(client, fr.ERR_UNSUPPORTED)
            return
        if len(payload) < 1:
            self._error(client, fr.ERR_INVALID_CONFIG)
            return
        wanted = payload[0] != 0
        problems = (self._controller.request_change(self.radio.primary_channel, rx_boost=wanted)
                    if self._controller else ["no controller"])
        if problems:
            log.warning("Modem '%s': RX boost %s not possible (%s)", self.radio.id, "on" if wanted else "off",
                        "; ".join(problems))
            self._error(client, fr.ERR_RADIO_INIT)  # the previous setting stays
            return
        self._reply(client, fr.CMD_RX_BOOST_RESP, bytes([1 if wanted else 0]))

    def tx_refusal(self) -> Optional[str]:
        """Why no channel of this modem transmits now, or None when one does: "receive only" (the switch of the page, or
        tx: false on its channel), or the settings that the hardware receives but cannot send, in the words of the
        backend (``RadioBackend.tx_problem``)."""
        problem = ""
        for cid in self.radio.channels:
            channel = self._channels.get(cid)
            if channel is None or not channel.tx_enabled:
                continue
            why = self.backend.tx_problem(channel)
            if not why:
                return None
            problem = problem or why
        return problem or "receive only"

    def may_transmit(self) -> bool:
        """Whether a channel of this modem transmits (see ``tx_refusal``)."""
        return self.tx_refusal() is None

    def _handle_tx(self, client: _Client, payload: bytes) -> None:
        if not 1 <= len(payload) <= fr.MAX_LORA_PAYLOAD:
            self._error(client, fr.ERR_PAYLOAD_TOO_BIG)
            return
        self.stats.tx_requests += 1
        why = self.tx_refusal()
        if why is not None:
            # Nothing reaches the radio. ERR_UNSUPPORTED, not ERR_CHANNEL_BUSY: OpenHop would retry that.
            self.stats.tx_refused += 1
            now = time.monotonic()
            if why != self._tx_refusal_said or now - self._tx_refusal_logged >= TX_REFUSED_REPEAT_S:
                self._tx_refusal_said, self._tx_refusal_logged = why, now
                log.warning("Modem '%s': %s%s refused a transmission of %d bytes from OpenHop (%d refused)", self.radio.id,
                            why, "," if why == "receive only" else ";", len(payload), self.stats.tx_refused)
            self._error(client, fr.ERR_UNSUPPORTED)
            return
        order = list(self.radio.channels)
        origin = self.rx.origin_channel(self.radio.id, payload)
        if origin in order:
            order.remove(origin)
            order.insert(0, origin)
        future = self.scheduler.submit(order, payload, answer_s=TX_ANSWER_S)  # it must end while OpenHop still waits
        task = asyncio.create_task(self._answer_tx(client, future, time.monotonic()))
        self._tx_tasks.add(task)
        task.add_done_callback(self._tx_tasks.discard)

    def _handle_cad(self, client: _Client) -> None:
        self.stats.cad_requests += 1
        if not self.may_transmit():
            # No transmission follows, so the receiver keeps listening: "clear" without a CAD.
            self.stats.cad_skipped += 1
            self._reply(client, fr.CMD_CAD_RESP, b"\x00")
            return
        future = self.scheduler.submit_cad(self.radio.primary_channel, self.cad_params)
        task = asyncio.create_task(self._answer_cad(client, future, client.commands, time.monotonic()))
        self._tx_tasks.add(task)
        task.add_done_callback(self._tx_tasks.discard)

    async def _answer_cad(self, client: _Client, future: asyncio.Future, number: int, asked_at: float) -> None:
        """Answer the CAD that was command ``number`` of this client, asked for at ``asked_at``."""
        outcome: CadOutcome = await future
        if not outcome.enabled:
            # No CAD on this channel or hardware: the answer is "clear".
            self.stats.cad_clear += 1
            self._reply(client, fr.CMD_CAD_RESP, b"\x00")
        elif outcome.finished:
            if outcome.detected:
                self.stats.cad_busy += 1
            else:
                self.stats.cad_clear += 1
            self._reply(client, fr.CMD_CAD_RESP, b"\x01" if outcome.detected else b"\x00")
        else:
            # Like the firmware: the CAD did not finish. OpenHop treats this as clear.
            self.stats.cad_failed += 1
            # Only while OpenHop waits for it. It sends one command at a time: after another one it waits no longer.
            if client.commands == number and time.monotonic() - asked_at < CAD_ERROR_S:
                self._error(client, fr.ERR_CAD_FAILED)

    async def _answer_tx(self, client: _Client, future: asyncio.Future, asked_at: float) -> None:
        """Answer the packet OpenHop asked for at ``asked_at``, as long as it waits for that answer."""
        outcome: TxOutcome = await future
        if outcome.ok:
            self.stats.tx_done += 1
        else:
            self.stats.tx_failed += 1
        took = time.monotonic() - asked_at
        if took >= TX_ANSWER_S:
            self.stats.tx_answers_late += 1
            log.warning("Modem '%s': the answer to a packet of OpenHop came too late, %.1f s after its request (the packet was %s). "
                        "OpenHop waits 10 s and then counts the packet as failed; the answer is not sent, because OpenHop "
                        "would take it for the answer to its next packet (%d times since the start)",
                        self.radio.id, took, "sent" if outcome.ok else f"not sent: {outcome.status}", self.stats.tx_answers_late)
            return
        if outcome.ok:
            self._reply(client, fr.CMD_TX_DONE, fr.pack_airtime_us(outcome.airtime_ms))
            return
        if outcome.status == TX_BLOCKED:
            # LBT found the channel busy: OpenHop retries within its own
            # budget (ERR_CHANNEL_BUSY is feedback, not a failure).
            self._error(client, fr.ERR_CHANNEL_BUSY)
        else:
            self._error(client, fr.ERR_TX_TIMEOUT)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def noise_floor_dbm(self) -> float:
        value = self.backend.noise_floor_dbm(self.radio.primary_channel)
        if value is None:
            stats = self.rx.stats.get(self.radio.primary_channel)
            value = stats.noise_floor_estimate() if stats else None
        return -99.0 if value is None else float(value)

    def _status_payload(self) -> bytes:
        crc_errors = sum(self.rx.stats[c].crc_errors for c in self.radio.channels if c in self.rx.stats)
        state = fr.RADIO_STATE_TX if self.scheduler.in_flight in self.radio.channels else fr.RADIO_STATE_IDLE_RX
        backend_state = self.backend.status().get("state")
        if backend_state == "error":
            state = fr.RADIO_STATE_ERROR
        return fr.pack_status(
            uptime_s=int(time.monotonic() - self._started),
            rx_count=self.stats.rx_delivered,
            tx_count=self.stats.tx_done,
            crc_errors=crc_errors,
            last_rssi=self.stats.last_rssi,
            last_snr=self.stats.last_snr,
            noise_floor=self.noise_floor_dbm(),
            temp_c=self.backend.temperature_c(),
            radio_state=state,
        )
