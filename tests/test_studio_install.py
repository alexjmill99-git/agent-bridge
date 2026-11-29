"""Studio installation discovery across Roblox updates and incomplete installs."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

try:
    from agent_bridge.studio_client import studio_install
except ModuleNotFoundError as error:
    if error.name not in {"psutil", "mcp", "pydantic"}:
        raise
    raise unittest.SkipTest("Run using the bridge_mcp.py pinned dependencies") from error

from agent_bridge.store import BridgeError


class StudioInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.versions = self.root / "Roblox" / "Versions"
        self.enterContext(
            patch.dict(
                os.environ,
                {name: temp.name for name in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")},
            )
        )
        self.processes = self.enterContext(patch("agent_bridge.studio_client.psutil.process_iter", return_value=[]))
        self.registered = self.enterContext(
            patch("agent_bridge.studio_client._registered_install", return_value=self.versions / "version-removed")
        )

    def install(self, name, mcp=True):
        folder = self.versions / name
        folder.mkdir(parents=True)
        (folder / "RobloxStudioBeta.exe").touch()
        if mcp:
            (folder / "StudioMCP.exe").touch()
        return folder

    def test_running_install_wins(self):
        active = self.install("version-running")
        self.registered.return_value = self.install("version-registry")
        proc = Mock(info={"name": "RobloxStudioBeta.exe"})
        proc.exe.return_value = str(active / "RobloxStudioBeta.exe")
        self.processes.return_value = [proc]
        self.assertEqual(active, studio_install())
        self.registered.assert_not_called()

    def test_stale_registry_skips_partial_installs(self):
        self.install("version-partial", mcp=False)
        complete = self.install("version-complete")
        self.assertEqual(complete, studio_install())
        (complete / "StudioMCP.exe").unlink()
        with self.assertRaisesRegex(BridgeError, "StudioMCP.exe"):
            studio_install()
