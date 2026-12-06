# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Small helpers for MeshCore packets.

The addon does not route anything: OpenHop does that. The addon does need to
see a few things in a packet:

- the payload type, to give ACKs priority in the TX queue;
- a hash that stays the same from hop to hop, to recognise its own
  transmission and packets that were received more than once.

Packet layout (see ``openhop_core/protocol/packet.py``)::

    header (1 B) | transport codes (4 B, only for TRANSPORT_FLOOD/DIRECT)
    | path_len (1 B: bits 0-5 hop count, bits 6-7 hash size - 1)
    | path (hops x hash size B) | payload
"""

from __future__ import annotations

import hashlib

ROUTE_TRANSPORT_FLOOD = 0x00
ROUTE_FLOOD = 0x01
ROUTE_DIRECT = 0x02
ROUTE_TRANSPORT_DIRECT = 0x03

PAYLOAD_TYPE_ACK = 0x03
PAYLOAD_TYPE_TRACE = 0x09

# Payload types that jump the TX queue.
PRIORITY_PAYLOAD_TYPES = frozenset({PAYLOAD_TYPE_ACK})


def route_type(packet: bytes) -> int | None:
    return packet[0] & 0x03 if packet else None


def payload_type(packet: bytes) -> int | None:
    return (packet[0] >> 2) & 0x0F if packet else None


def is_priority(packet: bytes) -> bool:
    """True for packets that get priority (ACKs)."""
    return payload_type(packet) in PRIORITY_PAYLOAD_TYPES


def is_trace(packet: bytes) -> bool:
    return payload_type(packet) == PAYLOAD_TYPE_TRACE


def extract_payload(packet: bytes) -> bytes:
    """Return the payload after the header, transport codes and path.

    A packet that is too short or malformed is returned whole, so the hash
    stays usable.
    """
    if not packet or len(packet) < 2:
        return packet
    rt = packet[0] & 0x03
    idx = 5 if rt in (ROUTE_TRANSPORT_FLOOD, ROUTE_TRANSPORT_DIRECT) else 1
    if idx >= len(packet):
        return packet
    path_len = packet[idx]
    hops = path_len & 0x3F
    hash_size = ((path_len >> 6) & 0x03) + 1
    start = idx + 1 + hops * hash_size
    if start >= len(packet):
        return packet
    return packet[start:]


def stable_hash(packet: bytes, length: int = 16) -> str:
    """Hash over the header and payload, without the path.

    The path changes at every hop; header and payload do not. This lets the
    addon recognise the same message even when a neighbour repeats it with a
    longer path.
    """
    if not packet:
        return ""
    return hashlib.sha256(packet[0:1] + extract_payload(packet)).hexdigest()[:length]
