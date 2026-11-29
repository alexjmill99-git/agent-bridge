"""Coordinate work on files and Studio in this checkout."""

import argparse
import http.client
import json
from pathlib import Path
import socket
import subprocess
import sqlite3
import sys
import threading
import time
from urllib.parse import urlencode

from agent_bridge.project_settings import ROOT
from agent_bridge.store import BridgeError, Store


STATE_DIR = ROOT / ".tmp" / "agent-bridge"
PORT = 47322


class HttpStore:
    """Use the authenticated service backed by this checkout's coordination store."""

    def __init__(self, state_dir, port):
        if not 1 <= port <= 65535:
            raise BridgeError(400, "HTTP transport requires a loopback port from 1 to 65535")
        self.port = port
        try:
            self.token = (state_dir / "token").read_text(encoding="utf-8").strip()
        except FileNotFoundError as exc:
            raise BridgeError(503, "Agent Bridge is closed. Open Start Agent Bridge.vbs in this project.") from exc
        if len(self.token) < 32:
            raise BridgeError(400, "Bridge token file is invalid. Check the selected state directory.")
        health = self._call("/health")
        project = health.get("project_root") if isinstance(health, dict) else None
        if (not isinstance(project, str) or Path(project).resolve() != ROOT or health.get("ok") is not True
                or health.get("service") != "agent-bridge" or health.get("version") != 1):
            raise BridgeError(409, f"The service on port {port} is not this checkout's Agent Bridge")

    def _call(self, path, payload=None):
        # An explicit loopback connection neither uses environment proxies nor
        # follows redirects, so the token stays on this host and port.
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        headers = {"X-Bridge-Token": self.token}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            connection.request("POST" if data is not None else "GET", path, body=data, headers=headers)
            response = connection.getresponse()
            status, raw = response.status, response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise BridgeError(503, f"Cannot reach Agent Bridge on port {self.port}. Open Start Agent Bridge.vbs in this project.") from exc
        finally:
            connection.close()

        try:
            result = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise BridgeError(502, f"The service on port {self.port} did not return Agent Bridge JSON (HTTP {status})") from exc
        if status != 200:
            detail = result.get("error") if isinstance(result, dict) else None
            raise BridgeError(status, detail if isinstance(detail, str) else f"Agent Bridge returned HTTP {status}")
        return result

    def snapshot(self):
        return self._call("/api/state")

    def events(self, after=0, agent=None, channel=None):
        options = {"after": after, "agent": agent, "channel": channel}
        query = urlencode({key: value for key, value in options.items() if value is not None})
        return self._call(f"/api/events?{query}")

    def dispatch(self, action, payload):
        return self._call("/api/action", {"action": action, "payload": payload})


def parser():
    app = argparse.ArgumentParser(description=__doc__)
    app.add_argument("--state-dir", type=Path, default=STATE_DIR, help="Directory for local coordination state")
    app.add_argument("--port", type=int, default=PORT, help="Loopback port for the desktop window's service")
    app.add_argument("--transport", choices=("local", "http"), default="local",
                     help="Use the local transactional store or the authenticated loopback service")
    sub = app.add_subparsers(dest="command", required=True)
    start = sub.add_parser("launch", help="Open or restore the desktop window that shows agents, messages and the Studio turn")
    start.add_argument("--headless", action="store_true", help="Run the service without a window (tests)")
    status = sub.add_parser("status", help="Show open claims, active agents, open tasks and recent messages")
    status.add_argument("--full", action="store_true", help="Include all claims, agents, tasks and up to 300 recent messages")
    status.add_argument("--hours", type=float, default=24, help="Activity window for the brief status view")
    flow = sub.add_parser("workflow", help="Run the same typed workflows as the AgentBridge MCP")
    flow.add_argument("tool", help="For example begin_task, open_private_test, request_cloud_turn or bridge_report")
    flow.add_argument("--input", type=Path, help="UTF-8 JSON arguments (defaults to an empty object)")
    for name in ("register", "heartbeat", "send", "inbox", "ack", "task", "request", "acquire", "renew", "release", "cancel", "resolve"):
        command = sub.add_parser(name)
        command.add_argument("--agent", required=True, help="Unique session ID for this work item")
        if name == "register":
            command.add_argument("--provider", required=True)
            command.add_argument("--task", default="")
        elif name == "heartbeat":
            command.add_argument("--status")
            command.add_argument("--task")
        elif name == "send":
            command.add_argument("--to", default="all")
            command.add_argument("--channel", default="general")
            body = command.add_mutually_exclusive_group(required=True)
            body.add_argument("--text")
            body.add_argument("--text-file", type=Path, help="Read exact multiline UTF-8 message")
            command.add_argument("--reply-to", type=int)
        elif name == "inbox":
            command.add_argument("--after", type=int, default=0)
            command.add_argument("--channel")
            command.add_argument("--wait", type=float, default=0, help="Wait up to 60 seconds for new messages")
        elif name == "ack":
            command.add_argument("--message", dest="message_id", type=int, required=True)
        elif name == "task":
            command.add_argument("--title", required=True)
            command.add_argument("--status", default="working")
            command.add_argument("--task-id", type=int)
            command.add_argument("--scope", dest="scopes", action="append", default=[])
        elif name == "request":
            command.add_argument("--resource", dest="resources", action="append", required=True)
            command.add_argument("--purpose", required=True)
            command.add_argument("--ttl", dest="ttl_seconds", type=int, default=300)
        else:
            command.add_argument("--request", dest="request_id", type=int, required=True)
            if name == "renew":
                command.add_argument("--ttl", dest="ttl_seconds", type=int, default=300)
            if name in ("release", "resolve"):
                command.add_argument("--note", required=name == "resolve", default="")
    return app


def brief(state, hours):
    since = time.time() - max(0, hours) * 3600
    return {
        "claims_and_queue": [
            row for row in state["requests"] if row["status"] in ("held", "queued")
        ],
        "active_agents": [
            row for row in state["agents"] if row["last_seen"] >= since
            and row["status"] not in ("idle", "done", "offline")
        ],
        "open_tasks": [row for row in state["tasks"] if row["status"] != "done" and row["updated_at"] >= since],
        "recent_messages": [row for row in state["messages"] if row["created_at"] >= since][-8:],
    }


def restore_window(port, state_dir):
    HttpStore(state_dir, port)
    (state_dir / "show-window").write_text(str(time.time_ns()), encoding="ascii")
    print(json.dumps({"ok": True, "status": "already_running", "port": port}))


def launch(port, state_dir, headless=False):
    """Open the owner's window; a second launch raises the open one."""
    from agent_bridge.server import start_server
    if not 0 <= port <= 65535:
        raise BridgeError(400, "The loopback service port must be from 0 to 65535")
    # On Windows a reuse-address listener can admit a second bind. Detect an
    # existing listener before opening state or binding, then authenticate it.
    if port:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        except (ConnectionRefusedError, TimeoutError):
            pass
        else:
            restore_window(port, state_dir)
            return
    state_dir.mkdir(parents=True, exist_ok=True)
    store = Store(state_dir / "bridge.sqlite3", project_root=ROOT)
    try:
        server = start_server(store, port=port)
    except OSError:
        restore_window(port, state_dir)
        return
    worker = threading.Thread(target=server.serve_forever, daemon=True, name="agent-bridge-http")
    worker.start()
    try:
        if headless:
            print(json.dumps({"ok": True, "status": "running", "port": server.server_address[1]}), flush=True)
            while worker.is_alive():
                worker.join(0.5)
        else:
            from agent_bridge.desktop import BridgeWindow
            BridgeWindow(store, state_dir, port).run()
    finally:
        server.shutdown()
        server.server_close()


def main(argv=None):
    options = vars(parser().parse_args(argv))
    command = options.pop("command")
    state_dir = options.pop("state_dir")
    port = options.pop("port")
    transport = options.pop("transport")
    if command == "workflow":
        if transport != "local":
            print("Studio workflows use the local checkout's shared database.", file=sys.stderr)
            return 1
        try:
            body = options["input"].read_text(encoding="utf-8-sig") if options["input"] else "{}"
            return subprocess.run(["uv", "run", "--script", str(Path(__file__).with_name("bridge_mcp.py")),
                                   "--state-dir", str(state_dir), "--call", options["tool"]],
                                  input=body, encoding="utf-8").returncode
        except OSError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if command == "launch":
        try:
            launch(port, state_dir, options["headless"])
            return 0
        except Exception as exc:
            if sys.stderr is None:  # pythonw has no console: show the failure
                import tkinter.messagebox
                tkinter.messagebox.showerror("Agent Bridge could not open", str(exc))
                return 1
            if isinstance(exc, (BridgeError, OSError, ValueError, sqlite3.Error)):
                print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
                return 1
            raise
    try:
        store = HttpStore(state_dir, port) if transport == "http" else Store(state_dir / "bridge.sqlite3", project_root=ROOT)
        if command == "status":
            result = store.snapshot()
            if not options["full"]:
                result = brief(result, options["hours"])
        elif command == "inbox":
            deadline = time.monotonic() + max(0, min(60, options.pop("wait")))
            while True:
                result = store.events(**options)
                remaining = deadline - time.monotonic()
                if result or remaining <= 0:
                    break
                time.sleep(min(0.6, remaining))
        else:
            payload = {key: value for key, value in options.items() if value is not None}
            if "text_file" in payload:
                payload["text"] = payload.pop("text_file").read_text(encoding="utf-8-sig")
            result = store.dispatch(command, payload)
        print(json.dumps(result, indent=2))
        return 0
    except (BridgeError, OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
