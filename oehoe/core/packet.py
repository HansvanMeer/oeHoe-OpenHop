# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Small helpers for MeshCore packets.

The addon does not route anything: OpenHop does that. The addon does need to
see a few things in a packet:

- the payload type, to give ACKs priority in the TX queue;
- a hash that stays the same from hop to hop, to recognise its own
  transmission and packets that were received more than once;
- which node transmitted a frame, for what its header says of that node
  (``oehoe/core/nodes.py``).

Packet layout (see ``openhop_core/protocol/packet.py``)::

    header (1 B) | transport codes (4 B, only for TRANSPORT_FLOOD/DIRECT)
    | path_len (1 B: bits 0-5 hop count, bits 6-7 hash size - 1)
    | path (hops x hash size B) | payload
"""

from __future__ import annotations

import hashlib
from typing import Optional

ROUTE_TRANSPORT_FLOOD = 0x00
ROUTE_FLOOD = 0x01
ROUTE_DIRECT = 0x02
ROUTE_TRANSPORT_DIRECT = 0x03

PAYLOAD_TYPE_ACK = 0x03
PAYLOAD_TYPE_ADVERT = 0x04
PAYLOAD_TYPE_TRACE = 0x09

HASH_SIZE_MAX = 3  # bytes of a node hash in a path; the fourth value of its two bits is reserved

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


def last_sender(packet: bytes) -> Optional[str]:
    """The node that transmitted this frame, as the hash (hex, 1 to 3 bytes) of its public key; None when the frame does
    not say it.

    The rule of OpenHop (``get_upstream_peer_identity`` in ``repeater/neighbour_links.py``): each repeater adds its hash
    at the end of the path of a flood packet, so the last one there is the node that was heard. A direct packet holds the
    path still to go, and a trace the SNR per hop. An advert that no node repeated yet comes from its own node, whose
    public key it begins with.
    """
    if len(packet) < 2 or is_trace(packet):
        return None
    route = packet[0] & 0x03
    at = 5 if route in (ROUTE_TRANSPORT_FLOOD, ROUTE_TRANSPORT_DIRECT) else 1
    if at >= len(packet):
        return None
    hops, size = packet[at] & 0x3F, (packet[at] >> 6) + 1
    end = at + 1 + hops * size
    if size > HASH_SIZE_MAX or end > len(packet):
        return None
    if hops:
        return packet[end - size:end].hex() if route in (ROUTE_TRANSPORT_FLOOD, ROUTE_FLOOD) else None
    if payload_type(packet) == PAYLOAD_TYPE_ADVERT and len(packet) >= end + 32:
        return packet[end:end + HASH_SIZE_MAX].hex()
    return None
