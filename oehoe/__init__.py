# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""oeHoe: an addon for OpenHop.

The addon drives the LoRa hardware and offers every channel (or channel
group) to OpenHop as an openHop Modem over TCP on 127.0.0.1. OpenHop uses its
own built-in radio type ``modem_tcp`` for that; OpenHop's code is not changed.
"""

__version__ = "0.16.12"
