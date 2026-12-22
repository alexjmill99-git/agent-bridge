"""Background handling of bridge-launched Studio windows."""

import unittest

from agent_bridge.background_window import Concealer

STUDIO, OWNER, OTHER = 10, 20, 30


class FakeWin:
    def __init__(self):
        self.pids = {1: STUDIO, 2: STUDIO, 3: OWNER, 4: OTHER}
        self.shown = {1, 3, 4}
        self.front = 3

    def foreground(self):
        return self.front

    def pid(self, hwnd):
        return self.pids.get(hwnd, 0)

    def is_top_level(self, hwnd):
        return hwnd != 2

    def visible(self, hwnd):
        return hwnd in self.shown

    def title(self, hwnd):
        return True

    def hide(self, hwnd):
        self.shown.discard(hwnd)

    def show(self, hwnd):
        self.shown.add(hwnd)

    def focus(self, hwnd):
        self.front = hwnd

    def windows(self, pid):
        return [h for h, p in self.pids.items() if p == pid]


class ConcealerTests(unittest.TestCase):
    def setUp(self):
        self.win = FakeWin()
        self.guard = Concealer(STUDIO, self.win)

    def test_hides_only_its_own_process(self):
        for hwnd in (1, 3, 4):
            self.guard.on_show(hwnd)
        self.assertEqual(self.win.shown, {3, 4})

    def test_child_windows_are_left_alone(self):
        self.win.shown.add(2)
        self.guard.on_show(2)
        self.assertIn(2, self.win.shown)

    def test_focus_returns_to_the_window_last_used(self):
        self.win.front = 4
        self.guard.on_foreground(4)
        self.win.front = 1
        self.guard.on_foreground(1)
        self.assertEqual(self.win.front, 4)
        self.assertNotIn(1, self.win.shown)

    def test_owner_switching_windows_is_not_interrupted(self):
        self.win.front = 4
        self.guard.on_foreground(4)
        self.assertEqual(self.win.front, 4)

    def test_sweep_and_reveal(self):
        self.guard.sweep()
        self.assertNotIn(1, self.win.shown)
        self.guard.reveal()
        self.assertIn(1, self.win.shown)


if __name__ == "__main__":
    unittest.main()
