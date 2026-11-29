"""Exercise the CLI's store and loopback transports against disposable state."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest

from bridge import ROOT, main
from agent_bridge.server import start_server
from agent_bridge.store import Store


class HttpCliCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agent-bridge-cli-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.state_dir = root / "state"
        self.store = Store(self.state_dir / "bridge.sqlite3", project_root=ROOT)

    def cli(self, *args, port=None, state_dir=None, error=False):
        command = ["--state-dir", str(state_dir or self.state_dir)]
        if port is not None:
            command += ["--port", str(port), "--transport", "http"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(command + list(args))
        if error:
            self.assertEqual(1, code, out.getvalue())
            self.assertEqual("", out.getvalue())
            return json.loads(err.getvalue())["error"]
        self.assertEqual(0, code, err.getvalue())
        self.assertEqual("", err.getvalue())
        return json.loads(out.getvalue())

    def server(self, store=None):
        server = start_server(store or self.store, port=0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def test_local_and_http_use_one_queue_and_preserve_notes(self):
        self.cli("register", "--agent", "worker", "--provider", "Codex")
        port = self.server()
        self.cli("register", "--agent", "reviewer", "--provider", "Human", port=port)
        request = self.cli("request", "--agent", "worker", "--resource", "studio:control",
                           "--purpose", "Review one pass")
        claim_id = str(request["request"]["id"])
        self.cli("acquire", "--agent", "worker", "--request", claim_id, port=port)
        self.assertEqual("held", self.cli("status", "--full")["requests"][0]["status"])

        forbidden = self.cli("release", "--agent", "reviewer", "--request", claim_id,
                             "--note", "Another agent's claim", port=port, error=True)
        self.assertEqual("request belongs to another agent", forbidden)
        note = "Studio back in Edit.\nProbe removed."
        self.cli("release", "--agent", "worker", "--request", claim_id, "--note", note, port=port)
        inbox = self.cli("inbox", "--agent", "reviewer", "--channel", "resources", port=port)
        self.assertTrue(inbox[-1]["text"].endswith(note))
        self.assertEqual("released", self.cli("status", "--full")["requests"][0]["status"])

    def test_wrong_checkout_is_rejected_before_writing(self):
        other_root = self.state_dir.parent / "other-project"
        other_root.mkdir()
        foreign = Store(self.state_dir / "bridge.sqlite3", project_root=other_root)
        port = self.server(foreign)
        message = self.cli("register", "--agent", "worker", "--provider", "Codex", port=port, error=True)
        self.assertIn("not this checkout's Agent Bridge", message)
        self.assertEqual([], self.store.snapshot()["agents"])
        message = self.cli("launch", "--headless", port=port, error=True)
        self.assertIn("not this checkout's Agent Bridge", message)
        self.assertFalse((self.state_dir / "show-window").exists())

    def test_occupied_port_only_restores_the_authenticated_listener(self):
        port = self.server()
        with self.assertRaises(OSError):
            duplicate = start_server(self.store, port=port)
            duplicate.server_close()
        relaunched = self.cli("launch", "--headless", port=port)
        self.assertEqual("already_running", relaunched["status"])
        self.assertTrue((self.state_dir / "show-window").is_file())

    def test_stopped_service_has_no_silent_local_fallback(self):
        server = start_server(self.store, port=0)
        port = server.server_address[1]
        server.server_close()
        command = ("register", "--agent", "worker", "--provider", "Codex")
        message = self.cli(*command, port=port, error=True)
        self.assertIn("Cannot reach Agent Bridge", message)
        self.assertEqual([], self.cli("status", "--full")["agents"])
        self.assertTrue(self.cli(*command)["ok"])

    def test_wrong_token_is_rejected(self):
        port = self.server()
        other_state = self.state_dir.parent / "wrong-state"
        other_state.mkdir()
        (other_state / "token").write_text("x" * 40, encoding="ascii")
        message = self.cli("status", "--full", port=port, state_dir=other_state, error=True)
        self.assertEqual("valid X-Bridge-Token required", message)


if __name__ == "__main__":
    unittest.main()
