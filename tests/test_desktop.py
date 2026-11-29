"""Desktop window, HTTP service and owner-claim checks with disposable state.

Run: python -m unittest tests.test_desktop
Needs a Tk display; the test window is withdrawn at once and destroyed afterwards.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request

from agent_bridge.project_settings import PROJECT_NAME
from agent_bridge.desktop import BridgeWindow
from agent_bridge.server import start_server
from agent_bridge.store import Store


class DesktopCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="bridge-desktop-")
        root = Path(self.temporary.name)
        (root / "project").mkdir()
        self.state_dir = root / "state"
        self.store = Store(self.state_dir / "bridge.sqlite3", project_root=root / "project")

    def tearDown(self):
        self.temporary.cleanup()

    def act(self, action, **payload):
        return self.store.dispatch(action, payload)

    def studio_request(self, agent):
        return self.act("request", agent=agent, resources=["studio:control"], purpose=f"{agent} pass")["request"]["id"]

    def test_owner_idle_presence_keeps_owner_claim(self):
        self.act("register", agent="owner", provider="Human", task="Desktop coordination")
        held = self.studio_request("owner")
        self.act("acquire", agent="owner", request_id=held)
        self.act("heartbeat", agent="owner", status="idle")
        status = {r["id"]: r["status"] for r in self.store.snapshot()["requests"]}
        self.assertEqual("held", status[held])

    def test_idle_agent_still_loses_claim(self):
        self.act("register", agent="worker", provider="Claude")
        held = self.studio_request("worker")
        self.act("acquire", agent="worker", request_id=held)
        self.act("heartbeat", agent="worker", status="idle")
        status = {r["id"]: r["status"] for r in self.store.snapshot()["requests"]}
        self.assertEqual("released", status[held])

    def test_window_shows_studio_holder_and_queue(self):
        for agent in ("capture", "waiter"):
            self.act("register", agent=agent, provider="Claude")
        held = self.studio_request("capture")
        self.act("acquire", agent="capture", request_id=held)
        self.studio_request("waiter")
        window = BridgeWindow(self.store, self.state_dir, 0)
        try:
            window.root.withdraw()
            window._render(self.store.snapshot())
            text = window.studio_turn.get("1.0", "end")
            self.assertIn("In use by capture", text)
            self.assertIn("Waiting: waiter", text)
            self.assertIn(PROJECT_NAME, window.summary.get())
        finally:
            window.pool.shutdown(wait=True)
            window.root.destroy()

    def test_http_service_requires_token(self):
        server = start_server(self.store, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/api/state"
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(url, timeout=5)
            self.assertEqual(401, denied.exception.code)
            request = urllib.request.Request(url, headers={"X-Bridge-Token": server.token})
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertIn("requests", json.loads(response.read()))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
