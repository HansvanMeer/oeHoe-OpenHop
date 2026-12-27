# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..core.waiting import wait_for
from . import english

FORMAT = 3
SERVICES = {"rf": "lora-rf", "pwr": "lora-pwr"}
SOCKETS = {"rf": "/run/lora-rf/request.sock", "pwr": "/run/lora-pwr/request.sock"}
MAX_MESSAGE_BYTES = 4096
ANSWER_TIMEOUT_S = 12.0
RESULTS = ("accepted", "refused", "error", "uncertain")


def error_text(exc: BaseException) -> str:
    return getattr(exc, "strerror", None) or str(exc)


async def send(path: str | Path, message: dict[str, Any], timeout_s: float = ANSWER_TIMEOUT_S) -> dict[str, Any]:
    line = (json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    if len(line) > MAX_MESSAGE_BYTES:
        raise ValueError(f"a message of {len(line)} bytes is longer than {MAX_MESSAGE_BYTES}")
    reader, writer = await wait_for(asyncio.open_unix_connection(str(path)), timeout_s)
    try:
        writer.write(line)
        await writer.drain()
        raw = await wait_for(reader.readline(), timeout_s)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
    if not raw:
        raise ConnectionError("the service closed the connection without an answer")
    try:
        answer = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"an answer that is not JSON: {raw[:200]!r}") from exc
    if not isinstance(answer, dict):
        raise ValueError(f"an answer that is not a JSON object: {raw[:200]!r}")
    if answer.get("format") != FORMAT:
        raise ValueError(f"an answer that is not format {FORMAT}: {raw[:200]!r}")
    return answer


@dataclass
class Answer:
    result: Optional[str]
    why: str = ""
    code: Optional[str] = None
    reason: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    note_codes: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def read_answer(raw: dict[str, Any]) -> Answer:
    result = raw.get("result")
    if result not in RESULTS:
        return Answer(None, f"an answer with the result {english.shown(result)}", raw=raw)
    reason = raw["reason"] if isinstance(raw.get("reason"), dict) else {}
    notes = [n for n in raw["notes"] if isinstance(n, dict)] if isinstance(raw.get("notes"), list) else []
    return Answer(result, english.refusal(reason) if reason else "", reason.get("code"), reason,
                  [english.note(n) for n in notes], [str(n.get("code")) for n in notes], raw)


def no_answer(exc: BaseException, service: str) -> Answer:
    if isinstance(exc, PermissionError):
        why = f"no access to the socket of {service}: the user of oeHoe is not in the group {service}"
    elif isinstance(exc, (FileNotFoundError, ConnectionRefusedError)):
        why = f"the service {service} does not run (its socket does not answer)"
    elif isinstance(exc, TimeoutError):
        why = f"{service} did not answer within {ANSWER_TIMEOUT_S:g} s"
    elif isinstance(exc, ConnectionError):
        why = f"{service} closed the connection without an answer"
    else:
        why = f"{type(exc).__name__}: {error_text(exc)}"
    return Answer(None, why)
