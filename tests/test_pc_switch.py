"""The owner's "I'm using the PC" switch."""

import os
import unittest

from agent_bridge.pc_switch import Switch, decision, in_use


class PcSwitchTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_on_and_off(self):
        name = f"Local\\AgentPcSwitchTest-{os.getpid()}"
        switch = Switch(name)
        self.assertFalse(in_use(name))
        switch.set(True)
        self.assertTrue(in_use(name))
        switch.set(True)
        switch.set(False)
        self.assertFalse(in_use(name))

    def test_holds_desktop_and_chrome_only_while_on(self):
        for tool in ("mcp__computer-use__left_click", "mcp__claude-in-chrome__navigate"):
            self.assertEqual(
                decision(tool, True)["hookSpecificOutput"]["permissionDecision"], "deny"
            )
            self.assertIsNone(decision(tool, False))

    def test_other_tools_and_letting_go_stay_available(self):
        for tool in (
            "mcp__Roblox_Studio__video_capture",
            "mcp__Claude_Browser__navigate",
            "mcp__computer-use__release_full_control",
            "mcp__computer-use__app_release",
            "Bash",
        ):
            self.assertIsNone(decision(tool, True))


if __name__ == "__main__":
    unittest.main()
