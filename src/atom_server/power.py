#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""Ask Windows not to suspend the node while the server runs.

The node is often a laptop. After its idle time Windows suspends it, the network goes down and a production that was drawing pictures for the Mac loses its server
in the middle (the Mac saw "Host is down" and "Connection refused" three times in two days). `SetThreadExecutionState` with `ES_SYSTEM_REQUIRED` tells Windows
that the system is in use for as long as the thread that asked lives: the display can still go off. It does not stop a suspend that a person asks for with the power
button or the lid, and that is the limit of what a program can do without changing the power plan of the machine."""
from __future__ import annotations

import sys
from typing import Any

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

_state: dict[str, Any] = {"keep_awake": False, "reason": "not asked"}


def _kernel32() -> Any:
    import ctypes

    return ctypes.windll.kernel32  # type: ignore[attr-defined]


def keep_awake(kernel32: Any = None) -> bool:
    """Ask Windows to keep the system awake. Call it from the thread that serves the node, and `release` when it ends. False where it does not apply or does not work."""
    if kernel32 is None and sys.platform != "win32":
        _state.update(keep_awake=False, reason=f"not applicable on {sys.platform}")
        return False
    try:
        previous = (kernel32 or _kernel32()).SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except (OSError, AttributeError) as error:
        _state.update(keep_awake=False, reason=f"{type(error).__name__}: {error}")
        return False
    ok = bool(previous)  # the call returns the previous state, and 0 when it failed
    _state.update(keep_awake=ok, reason="the system is required while the server runs" if ok else "Windows refused the request")
    return ok


def release(kernel32: Any = None) -> None:
    """Let Windows suspend the node again."""
    if _state["keep_awake"]:
        try:
            (kernel32 or _kernel32()).SetThreadExecutionState(ES_CONTINUOUS)
        except (OSError, AttributeError):
            pass
    _state.update(keep_awake=False, reason="released")


def status() -> dict[str, Any]:
    return dict(_state)
