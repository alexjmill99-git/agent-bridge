# /// script
# requires-python = ">=3.11"
# dependencies = ["pystray==0.19.5", "pillow>=11,<13"]
# ///
"""Tray icon for the owner's "I'm using the PC" switch. Left-click toggles it."""

import ctypes
from pathlib import Path
import sys

from PIL import Image, ImageDraw
import pystray

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_bridge.pc_switch import Switch  # noqa: E402

LABEL = "I'm using the PC"
ERROR_ALREADY_EXISTS = 183


def picture(on):
    """A monitor: solid orange with a pause sign when on, grey outline when off."""
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    if on:
        draw.rounded_rectangle((2, 6, 61, 47), 8, fill="#FF8A1F")
        draw.rectangle((21, 15, 28, 38), fill="white")
        draw.rectangle((36, 15, 43, 38), fill="white")
    else:
        draw.rounded_rectangle((3, 7, 60, 46), 8, outline="#A8A8A8", width=6)
    draw.rectangle((18, 53, 45, 59), fill="#FF8A1F" if on else "#A8A8A8")
    return image


def title(on):
    return f"{LABEL}: ON. Agents can't take the desktop." if on else f"{LABEL}: off"


def main():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW(None, False, "Local\\AgentPcSwitchTray")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return
    switch = Switch()

    def toggle(icon, _item):
        switch.set(not switch.on)
        icon.icon, icon.title = picture(switch.on), title(switch.on)

    def leave(icon, _item):
        switch.set(False)
        icon.stop()

    pystray.Icon(
        "agent-pc-switch",
        picture(False),
        title(False),
        pystray.Menu(
            pystray.MenuItem(LABEL, toggle, checked=lambda _: switch.on, default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit (turns the switch off)", leave),
        ),
    ).run()


if __name__ == "__main__":
    main()
