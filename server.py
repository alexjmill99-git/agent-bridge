"""Authenticated loopback-only HTTP interface for the Agent Bridge Store."""

from __future__ import annotations

import hmac
import json
import secrets
import socket
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from .store import BridgeError, Store
except ImportError:  # run as a script from tools/agent_bridge
    from store import BridgeError, Store


def _token(path: Path) -> str:
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise RuntimeError("Bridge token file is invalid; preserve state and repair it before starting")
    return token


def start_server(store: Store, port: int = 47322) -> ThreadingHTTPServer:
    """Bind 127.0.0.1 and return a server; caller starts serve_forever in a thread.

    All routes require X-Bridge-Token, including /health. The token persists at
    store.path.parent/token. No wildcard listening, command execution or CORS.
    GET /api/state, /api/events?after=0&agent=name&channel=general, /health.
    POST /api/action {"action":"...", "payload":{...}}.
    """
    token = _token(store.path.parent / "token")

    class Handler(BaseHTTPRequestHandler):
        server_version = "AgentBridge/1"

        def log_message(self, *_args):
            pass

        def _json(self, status: int, body: dict | list):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _authorized(self) -> bool:
            supplied = self.headers.get("X-Bridge-Token", "")
            if not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
                self._json(401, {"ok": False, "error": "valid X-Bridge-Token required"})
                return False
            host = self.headers.get("Host", "").split(":", 1)[0].lower()
            if host not in ("127.0.0.1", "localhost"):
                self._json(403, {"ok": False, "error": "loopback host required"})
                return False
            origin = self.headers.get("Origin")
            if origin:
                try:
                    parsed = urlsplit(origin)
                    allowed = (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
                               and parsed.port == self.server.server_port)
                except ValueError:
                    allowed = False
                if not allowed:
                    self._json(403, {"ok": False, "error": "external browser origins are not allowed"})
                    return False
            return True

        def do_GET(self):
            if not self._authorized():
                return
            try:
                parsed = urlsplit(self.path)
                if parsed.path == "/health":
                    self._json(200, {"ok": True, "service": "agent-bridge", "version": 1,
                                     "project_root": str(store.project_root) if store.project_root else None})
                elif parsed.path == "/api/state":
                    self._json(200, store.snapshot())
                elif parsed.path == "/api/events":
                    query = parse_qs(parsed.query)
                    try:
                        after = int(query.get("after", ["0"])[0])
                    except ValueError:
                        raise BridgeError(400, "after must be a nonnegative integer") from None
                    self._json(200, store.events(after, query.get("agent", [None])[0], query.get("channel", [None])[0]))
                else:
                    self._json(404, {"ok": False, "error": "route not found"})
            except BridgeError as exc:
                self._json(exc.status, {"ok": False, "error": exc.message})
            except sqlite3.Error:
                self._json(503, {"ok": False, "error": "coordination storage unavailable; no ownership granted"})

        def do_POST(self):
            if not self._authorized():
                return
            if self.path != "/api/action":
                self._json(404, {"ok": False, "error": "route not found"})
                return
            try:
                if self.headers.get("Transfer-Encoding"):
                    raise BridgeError(400, "chunked requests are unsupported")
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    raise BridgeError(400, "valid Content-Length required") from None
                if not 1 <= length <= 65536:
                    raise BridgeError(413, "JSON request must be 1 to 65536 bytes")
                self.connection.settimeout(5)
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                except (ValueError, UnicodeError, TimeoutError):
                    raise BridgeError(400, "valid complete UTF-8 JSON required") from None
                if not isinstance(body, dict):
                    raise BridgeError(400, "request body must be an object")
                self._json(200, store.dispatch(body.get("action"), body.get("payload")))
            except BridgeError as exc:
                self._json(exc.status, {"ok": False, "error": exc.message})
            except sqlite3.Error:
                self._json(503, {"ok": False, "error": "coordination storage unavailable; no ownership granted"})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler, bind_and_activate=False)
    try:
        # Windows reuse-address listeners can share one socket address. A second
        # desktop launch must reach the first listener, never receive its clients.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            server.allow_reuse_address = False
            server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.server_bind()
        server.server_activate()
    except BaseException:
        server.server_close()
        raise
    server.daemon_threads = True
    server.token = token
    server.store = store
    return server
