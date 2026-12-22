"""Keep one bridge-launched Studio process off the owner's screen.

Studio ignores the hidden start-up flag and shows its window anyway, so the
bridge runs this watcher beside each private copy. It hides the copy's windows
as they appear and hands focus back to the window the owner was using. It ends
with the Studio process.

    python background_window.py watch PID CREATE_TIME   # started by the bridge
    python background_window.py show PID                # bring a copy on screen

Only windows of the given process are ever touched.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
import threading

OBJECT_SHOW = 0x8002
SYSTEM_FOREGROUND = 0x0003
SW_SHOWNA = 8
# NOSIZE | NOMOVE | NOZORDER | NOACTIVATE | HIDEWINDOW | NOOWNERZORDER | NOSENDCHANGING
HIDE_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0080 | 0x0200 | 0x0400
GA_ROOT = 2
WAIT_OBJECT_0 = 0
WAIT_FAILED = 0xFFFFFFFF
SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x0002
QUERY_LIMITED = 0x1000
QS_ALLINPUT = 0x04FF
SWEEP_MS = 500


def enabled():
    return os.name == "nt" and os.environ.get("AGENT_BRIDGE_SHOW_STUDIO") != "1"


def event_name(pid):
    return f"Local\\AgentBridgeShowStudio-{pid}"


class Concealer:
    """Decides what to hide and where focus returns. `win` wraps the Win32 calls."""

    def __init__(self, pid, win):
        self.pid = pid
        self.win = win
        self.hidden = []
        self.owner_window = None
        self.on_foreground(win.foreground())

    def on_foreground(self, hwnd):
        if not hwnd:
            return
        if self.win.pid(hwnd) != self.pid:
            self.owner_window = hwnd
            return
        self.conceal(hwnd)
        if self.owner_window and self.win.foreground() != self.owner_window:
            self.win.focus(self.owner_window)

    def on_show(self, hwnd):
        if self.win.pid(hwnd) == self.pid and self.win.is_top_level(hwnd):
            self.conceal(hwnd)

    def conceal(self, hwnd):
        if self.win.visible(hwnd):
            if hwnd not in self.hidden:
                self.hidden.append(hwnd)
            self.win.hide(hwnd)

    def sweep(self):
        for hwnd in self.win.windows(self.pid):
            self.conceal(hwnd)

    def reveal(self):
        for hwnd in self.hidden:
            if self.win.pid(hwnd) == self.pid and self.win.title(hwnd):
                self.win.show(hwnd)


class Win32:
    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.enum_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.hook_type = ctypes.WINFUNCTYPE(
            None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
            wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
        )
        u, k = self.user, self.kernel
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetAncestor.argtypes, u.GetAncestor.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.IsWindowVisible.argtypes = u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, *[ctypes.c_int] * 4, wintypes.UINT]
        u.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
        u.EnumWindows.argtypes = [self.enum_type, wintypes.LPARAM]
        u.SetWinEventHook.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, self.hook_type,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ]
        u.SetWinEventHook.restype = wintypes.HANDLE
        u.MsgWaitForMultipleObjects.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD, wintypes.DWORD,
        ]
        u.MsgWaitForMultipleObjects.restype = wintypes.DWORD
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k.OpenProcess.restype = k.OpenEventW.restype = k.CreateEventW.restype = wintypes.HANDLE
        k.SetEvent.argtypes = k.CloseHandle.argtypes = [wintypes.HANDLE]

    def foreground(self):
        return self.user.GetForegroundWindow()

    def pid(self, hwnd):
        value = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(value))
        return value.value

    def is_top_level(self, hwnd):
        return self.user.GetAncestor(hwnd, GA_ROOT) == hwnd

    def visible(self, hwnd):
        return bool(self.user.IsWindowVisible(hwnd))

    def title(self, hwnd):
        return self.user.GetWindowTextLengthW(hwnd) > 0

    def hide(self, hwnd):
        # ShowWindowAsync waits for Studio to read its messages, which takes seconds while
        # the splash is up. This form applies at once, but may block until Studio replies.
        threading.Thread(
            target=self.user.SetWindowPos, args=(hwnd, None, 0, 0, 0, 0, HIDE_FLAGS), daemon=True
        ).start()

    def show(self, hwnd):
        self.user.ShowWindowAsync(hwnd, SW_SHOWNA)

    def focus(self, hwnd):
        self.user.SetForegroundWindow(hwnd)

    def windows(self, pid):
        found = []

        @self.enum_type
        def collect(hwnd, _):
            if self.pid(hwnd) == pid:
                found.append(hwnd)
            return True

        self.user.EnumWindows(collect, 0)
        return found


def watch(pid, created):
    import psutil

    try:
        if abs(psutil.Process(pid).create_time() - created) > 0.01:
            return
    except psutil.NoSuchProcess:
        return
    win = Win32()
    process = win.kernel.OpenProcess(SYNCHRONIZE | QUERY_LIMITED, False, pid)
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    guard = Concealer(pid, win)

    @win.hook_type
    def on_event(_hook, event, hwnd, id_object, _child, _thread, _time):
        if not hwnd or id_object != 0:
            return
        if event == SYSTEM_FOREGROUND:
            guard.on_foreground(hwnd)
        else:
            guard.on_show(hwnd)

    hooks = [
        win.user.SetWinEventHook(OBJECT_SHOW, OBJECT_SHOW, None, on_event, pid, 0, 0),
        win.user.SetWinEventHook(SYSTEM_FOREGROUND, SYSTEM_FOREGROUND, None, on_event, 0, 0, 0),
    ]
    if not all(hooks):
        raise ctypes.WinError(ctypes.get_last_error())
    # Created last: its existence tells the bridge that the hooks are in place.
    release = win.kernel.CreateEventW(None, True, False, event_name(pid))
    handles = (wintypes.HANDLE * 2)(process, release)
    message = wintypes.MSG()
    guard.sweep()
    while True:
        result = win.user.MsgWaitForMultipleObjects(2, handles, False, SWEEP_MS, QS_ALLINPUT)
        if result == WAIT_OBJECT_0:
            return
        if result == WAIT_FAILED:
            raise ctypes.WinError(ctypes.get_last_error())
        if result == WAIT_OBJECT_0 + 1:
            guard.reveal()
            return
        while win.user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            win.user.DispatchMessageW(ctypes.byref(message))
        guard.sweep()


def watching(pid):
    win = Win32()
    event = win.kernel.OpenEventW(EVENT_MODIFY_STATE, False, event_name(pid))
    if event:
        win.kernel.CloseHandle(event)
    return bool(event)


def show(pid):
    win = Win32()
    event = win.kernel.OpenEventW(EVENT_MODIFY_STATE, False, event_name(pid))
    if not event:
        raise SystemExit(f"No background watcher is running for process {pid}")
    win.kernel.SetEvent(event)
    win.kernel.CloseHandle(event)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "watch":
        watch(int(sys.argv[2]), float(sys.argv[3]))
    elif len(sys.argv) == 3 and sys.argv[1] == "show":
        show(int(sys.argv[2]))
    else:
        raise SystemExit(__doc__)
