# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Waiting with a limit: ``asyncio.wait_for`` as Python 3.12 and later have it, also on Python 3.11.

On Python 3.11 (Raspberry Pi OS bookworm) ``asyncio.wait_for`` drops a cancellation that comes in the same moment as the
result it waits for (python/cpython issue 86296). The task then goes on as if nobody cancelled it. A task that waits in a
loop, such as the watchdog of lora_pkt_fwd, never ended in that case, and what cancelled it waited for it forever: a stop
or a change of the channels of oeHoe could hang (seen in the tests on Python 3.11 on 24-12-2026). So every module of
oeHoe waits with ``wait_for`` of this module.
"""
from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable
from typing import Optional, TypeVar

T = TypeVar("T")


async def wait_for_with_timeout(awaitable: Awaitable[T], timeout: Optional[float]) -> T:
    """What ``asyncio.wait_for`` does since Python 3.12: the wait is not in a task of its own, so a cancellation always
    reaches the caller. TimeoutError when it lasts longer than ``timeout`` seconds (None: no limit)."""
    if timeout is not None and timeout <= 0:
        return await asyncio.wait_for(awaitable, timeout)  # it does not wait then, so nothing can get lost
    task = asyncio.current_task()
    before = task.cancelling() if task is not None else 0
    limit = asyncio.timeout(timeout)
    try:
        async with limit:
            return await awaitable
    except asyncio.CancelledError as exc:
        # Python 3.11.0 to 3.11.2 (Raspberry Pi OS bookworm has 3.11.2): in a task that dropped a cancellation before, the
        # limit itself comes out as a CancelledError (python/cpython issue 102780). No new cancellation: it was the limit.
        if limit.expired() and task is not None and task.cancelling() <= before:
            raise TimeoutError from exc
        raise


wait_for = asyncio.wait_for if sys.version_info >= (3, 12) else wait_for_with_timeout
