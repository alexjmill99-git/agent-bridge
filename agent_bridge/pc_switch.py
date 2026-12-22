"""The owner's "I'm using the PC" switch, read by every agent on this computer.

The tray icon (scripts/pc_tray.py) holds a named Windows event while the switch
is on. Nothing is written to disk, so quitting the tray or restarting the PC
always turns the switch off and can never strand waiting agents.

    python pc_switch.py status             # prints on or off
    python pc_switch.py wait [SECONDS]     # returns once off (default 540); exit 1 if still on
    python pc_switch.py hook               # Claude Code PreToolUse hook

This file uses only the standard library because the hook runs before every
desktop or Chrome call.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import time

EVENT = "Local\\AgentOwnerUsingPC"
SYNCHRONIZE = 0x00100000

# Calls that hand control back stay available so an agent can let go.
DESKTOP_TOOL = re.compile(r"mcp__(computer-use|claude-in-chrome)__(?!release_full_control$|app_release$)")

MESSAGE = (
    "The owner is using this PC, so desktop and Chrome control are on hold. Do not work around this with "
    "another tool or a script. Carry on with work that does not need the desktop: private Studio copies, "
    "Studio MCP calls and the built-in browser still work. To resume, run "
    "`python tools/agent_bridge/agent_bridge/pc_switch.py wait` in the background and retry when it exits "
    "with code 0. Only the owner turns the switch off, from the tray."
)


def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel.OpenEventW.restype = kernel.CreateEventW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel


def in_use(name=EVENT):
    if os.name != "nt":
        return False
    kernel = _kernel()
    handle = kernel.OpenEventW(SYNCHRONIZE, False, name)
    if handle:
        kernel.CloseHandle(handle)
    return bool(handle)


class Switch:
    """Held by the tray icon."""

    def __init__(self, name=EVENT):
        self.name = name
        self.handle = None

    @property
    def on(self):
        return self.handle is not None

    def set(self, on):
        kernel = _kernel()
        if on and not self.handle:
            self.handle = kernel.CreateEventW(None, True, False, self.name)
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
        elif not on and self.handle:
            kernel.CloseHandle(self.handle)
            self.handle = None


def notice():
    """Extra field for bridge replies, for agents whose client has no hook."""
    return {"owner_using_pc": MESSAGE} if in_use() else {}


def decision(tool, using):
    if not using or not DESKTOP_TOOL.match(tool):
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": MESSAGE,
        }
    }


def main(args):
    if args == ["status"]:
        print("on" if in_use() else "off")
    elif args[:1] == ["wait"] and len(args) <= 2:
        deadline = time.monotonic() + float(args[1] if len(args) == 2 else 540)
        while in_use():
            if time.monotonic() >= deadline:
                print("on")
                return 1
            time.sleep(1)
        print("off")
    elif args == ["hook"]:
        result = decision(json.load(sys.stdin).get("tool_name", ""), in_use())
        if result:
            print(json.dumps(result))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
