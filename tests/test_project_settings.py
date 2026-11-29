"""Verify standalone and submodule consumers use the intended game configuration."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class CheckoutSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.game = Path(tmp.name) / "game"
        self.game.mkdir()
        self.runner = Path(tmp.name) / "other"
        self.runner.mkdir()
        self.code = Path(__file__).resolve().parents[1]
        self.settings = self.code / "agent_bridge" / "project_settings.py"

    def read(self, code, cwd, explicit=None):
        env = os.environ.copy()
        env.pop("AGENT_BRIDGE_PROJECT_ROOT", None)
        if explicit:
            env["AGENT_BRIDGE_PROJECT_ROOT"] = str(explicit)
        command = ("import sys,json; sys.path.insert(0,sys.argv[1]); import agent_bridge.project_settings as s; "
                   "print(json.dumps([str(s.ROOT),s.MAIN_PLACE,str(s.SCRATCH)]))")
        data = subprocess.check_output([sys.executable, "-B", "-c", command, str(code)], cwd=cwd, env=env)
        return json.loads(data)

    def install(self, code):
        package = code / "agent_bridge"
        package.mkdir(parents=True)
        shutil.copyfile(self.settings, package / "project_settings.py")
        (package / "__init__.py").touch()

    def test_standalone_coordinates_current_checkout_without_cloud_target(self):
        code = self.runner / "standalone"
        self.install(code)
        root, place, _ = self.read(code, self.game)
        self.assertEqual(Path(root), self.game)
        self.assertIsNone(place)

    def test_submodule_reads_enclosing_game_from_another_directory(self):
        code = self.game / "tools" / "agent_bridge"
        self.install(code)
        (self.game / "agent-bridge.json").write_text(json.dumps({"place_id": 123, "scratch_dir": "scratch"}))
        root, place, scratch = self.read(code, self.runner)
        self.assertEqual((Path(root), place, Path(scratch)), (self.game, 123, self.game / "scratch"))

    def test_explicit_checkout_overrides_working_directory(self):
        root, _, _ = self.read(self.code, self.runner, explicit=self.game)
        self.assertEqual(Path(root), self.game)
