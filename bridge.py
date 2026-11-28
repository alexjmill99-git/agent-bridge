"""Coordinate work on files and Studio in this checkout."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

from store import BridgeError, Store


ROOT = Path.cwd().resolve()
STATE_DIR = ROOT / ".tmp" / "agent-bridge"


def parser():
    app = argparse.ArgumentParser(description=__doc__)
    app.add_argument("--state-dir", type=Path, default=STATE_DIR, help="Directory for local coordination state")
    sub = app.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="Show open claims, active agents, open tasks and recent messages")
    status.add_argument("--full", action="store_true", help="Include all claims, agents, tasks and up to 300 recent messages")
    status.add_argument("--hours", type=float, default=24, help="Activity window for the brief status view")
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


def main(argv=None):
    options = vars(parser().parse_args(argv))
    command = options.pop("command")
    state_dir = options.pop("state_dir")
    try:
        store = Store(state_dir / "bridge.sqlite3", project_root=ROOT)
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
