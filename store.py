"""SQLite-backed messages, tasks and cooperative resource claims for this checkout."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Iterator


class BridgeError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _text(value: Any, name: str, maximum: int, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not value.strip() and not empty):
        raise BridgeError(400, f"{name} must be a {'possibly empty ' if empty else ''}string")
    if len(value) > maximum or "\x00" in value:
        raise BridgeError(400, f"{name} must be at most {maximum} characters without NUL")
    return value.strip()


def _identity(value: Any, name: str = "agent") -> str:
    value = _text(value, name, 80)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,79}", value):
        raise BridgeError(400, f"{name} must use letters, numbers, dot, dash, underscore or @")
    return value.lower()


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise BridgeError(400, f"{name} must be an integer from {minimum} to {maximum}")
    return value


INACTIVE = ("idle", "offline", "done")
STUDIO_TURN_SECONDS = 180


def resources_conflict(left: list[str], right: list[str]) -> bool:
    """File claims include their descendants; all other names are exact matches."""
    for a in left:
        for b in right:
            if a == b:
                return True
            if a.startswith("file:") and b.startswith("file:"):
                if a.startswith(b + "/") or b.startswith(a + "/"):
                    return True
    return False


class Store:
    def __init__(self, path: Path | str, project_root: Path | str | None = None):
        self.path = Path(path).resolve()
        self.project_root = Path(project_root).resolve() if project_root else None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            # WAL lets several sessions read status and inboxes while one writes.
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(f"""
                CREATE TABLE IF NOT EXISTS agents (
                    agent TEXT PRIMARY KEY, provider TEXT NOT NULL, task TEXT NOT NULL,
                    status TEXT NOT NULL, last_seen REAL NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL,
                    recipient TEXT NOT NULL, channel TEXT NOT NULL, text TEXT NOT NULL,
                    reply_to INTEGER, kind TEXT NOT NULL, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS acknowledgments (
                    message_id INTEGER NOT NULL REFERENCES messages(id),
                    agent TEXT NOT NULL, created_at REAL NOT NULL,
                    PRIMARY KEY(message_id, agent)
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL,
                    title TEXT NOT NULL, status TEXT NOT NULL, scopes TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL,
                    resources TEXT NOT NULL, purpose TEXT NOT NULL, status TEXT NOT NULL,
                    ttl_seconds INTEGER NOT NULL, lease_until REAL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_recipient ON messages(recipient, id);
                CREATE INDEX IF NOT EXISTS requests_state ON requests(status, id);
                CREATE TABLE IF NOT EXISTS private_sessions (
                    agent TEXT PRIMARY KEY, folder TEXT NOT NULL, file TEXT NOT NULL UNIQUE,
                    studio_id TEXT, pid INTEGER, started REAL, rojo_pid INTEGER, rojo_started REAL,
                    port INTEGER, state TEXT NOT NULL, opened REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS integrations (
                    request_id INTEGER PRIMARY KEY REFERENCES requests(id), agent TEXT NOT NULL,
                    plan TEXT NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL DEFAULT '',
                    studio_id TEXT, receipt TEXT, detail TEXT, first_check INTEGER,
                    created REAL NOT NULL, updated REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_cloud_operation ON integrations((1))
                    WHERE status IN ('running','uncertain');
                CREATE TABLE IF NOT EXISTS workflow_tasks (
                    agent TEXT PRIMARY KEY, game_change INTEGER NOT NULL, finished REAL
                );
                CREATE TRIGGER IF NOT EXISTS workflow_done_guard BEFORE UPDATE OF status ON agents
                WHEN NEW.status='done' AND EXISTS (
                    SELECT 1 FROM workflow_tasks WHERE agent=NEW.agent AND finished IS NULL)
                BEGIN
                    SELECT RAISE(ABORT,'Use finish_task to verify integration and private cleanup');
                END;

                -- Old desktop processes and new CLI sessions write the same queue.
                -- Fix a Studio turn's deadline on acquire, across both transports.
                CREATE TRIGGER IF NOT EXISTS bound_studio_turn
                AFTER UPDATE OF lease_until ON requests
                WHEN NEW.status='held' AND instr(NEW.resources, '"studio:control"') > 0
                  AND NEW.lease_until > CASE WHEN OLD.status='held' THEN OLD.lease_until
                                            ELSE NEW.updated_at + {STUDIO_TURN_SECONDS} END
                BEGIN
                    UPDATE requests SET
                        lease_until=CASE WHEN OLD.status='held' THEN OLD.lease_until
                                         ELSE NEW.updated_at + {STUDIO_TURN_SECONDS} END,
                        ttl_seconds=CASE WHEN OLD.status='held' THEN OLD.ttl_seconds
                                         ELSE {STUDIO_TURN_SECONDS} END
                    WHERE id=NEW.id;
                END;
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        return db

    @contextmanager
    def _transaction(self, agent: str | None = None) -> Iterator[sqlite3.Connection]:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            if agent is not None:
                self._touch(db, agent)  # the caller's own call counts before the sweep judges it
            self._sweep(db)
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _scopes(self, values: Any, *, optional: bool = False) -> list[str]:
        if not isinstance(values, list) or not (0 if optional else 1) <= len(values) <= 32:
            raise BridgeError(400, "resources/scopes must contain 1 to 32 resource names" if not optional
                              else "scopes must contain 0 to 32 resource names")
        result = []
        for raw in values:
            scope = _text(raw, "resource", 260).replace("\\", "/").lower()
            if scope.startswith("file:"):
                path = scope[5:].rstrip("/")
                if not path or path.startswith("/") or ":" in path:
                    raise BridgeError(400, "file resources must name a project-relative path")
                if any(part in ("", ".", "..") for part in path.split("/")):
                    raise BridgeError(400, "file resources cannot contain empty, dot or traversal segments")
                if any(part.endswith((".", " ")) for part in path.split("/")):
                    raise BridgeError(400, "file path segments cannot end in dots or spaces")
                if any(re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part) for part in path.split("/")):
                    raise BridgeError(400, "file resources cannot use reserved device names")
                if any(ord(character) < 32 for character in path) or any(c in path for c in '*?<>|"'):
                    raise BridgeError(400, "invalid file resource path")
                if self.project_root:
                    resolved = (self.project_root / path).resolve()
                    try:
                        resolved.relative_to(self.project_root)
                    except ValueError:
                        raise BridgeError(400, "file resource escapes the project") from None
                    # Normalize aliases from existing symlinks so they cannot evade a claim.
                    path = resolved.relative_to(self.project_root).as_posix().lower()
                    if path == ".":
                        raise BridgeError(400, "claim a specific file or directory, not the entire project")
                scope = "file:" + path
            elif not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}:[a-z0-9][a-z0-9._/-]{0,119}", scope):
                raise BridgeError(400, "resource must be file:relative/path or kind:name")
            if scope.startswith("studio:") and scope != "studio:control":
                raise BridgeError(400, "Studio uses the single resource studio:control")
            if scope not in result:
                result.append(scope)
        return sorted(result)

    def _event(self, db: sqlite3.Connection, agent: str, text: str,
               channel: str = "coordination", recipient: str = "all", kind: str = "system",
               reply_to: int | None = None) -> int:
        cursor = db.execute("INSERT INTO messages(agent,recipient,channel,text,reply_to,kind,created_at) "
                            "VALUES(?,?,?,?,?,?,?)", (agent, recipient, channel, text, reply_to, kind, time.time()))
        return cursor.lastrowid

    def _touch(self, db: sqlite3.Connection, agent: str) -> None:
        now = time.time()
        db.execute("INSERT INTO agents VALUES(?,?,?,?,?,?,?) ON CONFLICT(agent) "
                   "DO UPDATE SET last_seen=excluded.last_seen,updated_at=excluded.updated_at",
                   (agent, "unknown", "", "working", now, now, now))

    def _end(self, db: sqlite3.Connection, row: sqlite3.Row, status: str, reason: str) -> None:
        db.execute("UPDATE requests SET status=?,updated_at=? WHERE id=?", (status, time.time(), row["id"]))
        verb = "Queued request" if status == "cancelled" else "Claim"
        self._event(db, "bridge", f"{verb} #{row['id']} by {row['agent']} {status}: {reason} "
                    f"({', '.join(json.loads(row['resources']))})", "resources")

    def _sweep(self, db: sqlite3.Connection) -> None:
        """Free everything a stopped, idle or finished agent was holding or waiting for."""
        now = time.time()
        for row in db.execute("SELECT * FROM requests WHERE status='held' AND lease_until<=?",
                              (now,)).fetchall():
            self._end(db, row, "expired", "its lease deadline passed")
        for row in db.execute("SELECT r.* FROM requests r JOIN agents a ON a.agent=r.agent "
                              "WHERE r.status IN ('held','queued') AND a.status IN (?,?,?) "
                              # The owner's desktop window reports idle presence every 30 s; their claims still expire.
                              "AND lower(a.provider)<>'human' AND r.agent<>'owner'", INACTIVE).fetchall():
            self._end(db, row, "released" if row["status"] == "held" else "cancelled",
                      "its agent is idle, offline or done, and only a working agent may hold or wait for a lock")
        for row in db.execute("SELECT r.* FROM requests r JOIN agents a ON a.agent=r.agent "
                              "WHERE r.status='queued' AND a.last_seen + r.ttl_seconds < ?", (now,)).fetchall():
            self._end(db, row, "cancelled", f"its agent showed no activity for {row['ttl_seconds']} s; request again when ready")

    def _keepalive(self, db: sqlite3.Connection, agent: str) -> None:
        """Activity renews ordinary claims. Shared Studio turns have a fixed deadline."""
        db.execute("""UPDATE requests SET lease_until=MAX(lease_until, ? + ttl_seconds)
                      WHERE agent=? AND status='held' AND instr(resources, '"studio:control"')=0""",
                   (time.time(), agent))

    def _resume(self, db: sqlite3.Connection, agent: str) -> None:
        """Requesting or holding a lock means working; an idle status would release it at once."""
        if db.execute("UPDATE agents SET status='working',updated_at=? WHERE agent=? AND status IN (?,?,?)",
                      (time.time(), agent, *INACTIVE)).rowcount:
            self._event(db, agent, "status: working (requested or holds a resource)", "agents")

    def enqueue(self, db, agent, scopes, purpose, ttl):
        self._resume(db, agent)
        now = time.time()
        request_id = db.execute("INSERT INTO requests(agent,resources,purpose,status,ttl_seconds,lease_until,created_at,updated_at) "
                                "VALUES(?,?,?,'queued',?,NULL,?,?)", (agent, json.dumps(scopes), purpose, ttl, now, now)).lastrowid
        self._event(db, agent, f"Queued #{request_id}: {', '.join(scopes)} — {purpose}", "resources")
        return self._request(db, request_id)

    def _blockers(self, db: sqlite3.Connection, request: dict) -> list[dict]:
        blockers = []
        for row in db.execute("SELECT * FROM requests WHERE id<>? AND "
                              "(status='held' OR (status='queued' AND id<?)) ORDER BY id",
                              (request["id"], request["id"])):
            if resources_conflict(request["resources"], json.loads(row["resources"])):
                blockers.append({"kind": "request", "id": row["id"], "agent": row["agent"],
                                 "status": row["status"], "resources": json.loads(row["resources"])})
        return blockers

    def _request(self, db: sqlite3.Connection, request_id: int) -> dict:
        row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            raise BridgeError(404, "request not found")
        result = dict(row)
        result["resources"] = json.loads(result["resources"])
        result["blockers"] = self._blockers(db, result) if result["status"] == "queued" else []
        result["can_acquire"] = result["status"] == "queued" and not result["blockers"]
        return result

    def _message(self, db: sqlite3.Connection, message_id: int) -> dict:
        row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            raise BridgeError(404, "message not found")
        result = dict(row)
        result["to"] = result.pop("recipient")
        result["acks"] = [r[0] for r in db.execute("SELECT agent FROM acknowledgments WHERE message_id=? ORDER BY agent",
                                                   (message_id,))]
        return result

    def _task(self, db: sqlite3.Connection, task_id: int) -> dict:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise BridgeError(404, "task not found")
        result = dict(row)
        result["scopes"] = json.loads(result["scopes"])
        return result

    def _agent(self, db: sqlite3.Connection, agent: str) -> dict:
        result = dict(db.execute("SELECT * FROM agents WHERE agent=?", (agent,)).fetchone())
        result["online"] = result["status"] != "offline" and time.time() - result["last_seen"] < 120
        return result

    def snapshot(self) -> dict:
        """Current state plus latest 300 messages; complete message history is in events()."""
        with self._transaction() as db:
            return {
                "agents": [self._agent(db, row[0]) for row in db.execute("SELECT agent FROM agents ORDER BY agent")],
                "messages": [self._message(db, row[0]) for row in db.execute(
                    "SELECT id FROM (SELECT id FROM messages ORDER BY id DESC LIMIT 300) ORDER BY id")],
                "tasks": [self._task(db, row[0]) for row in db.execute("SELECT id FROM tasks ORDER BY id DESC")],
                "requests": [self._request(db, row[0]) for row in db.execute("SELECT id FROM requests ORDER BY id")],
                "private_tests": [dict(row) for row in db.execute("SELECT agent,file,studio_id,state FROM private_sessions WHERE state<>'closed'")],
                "integrations": [dict(row) for row in db.execute("SELECT request_id,agent,status,stage,receipt,detail FROM integrations ORDER BY updated DESC LIMIT 20")],
            }

    def dashboard_snapshot(self) -> dict:
        """Sweep leases briefly, then render only the active queue in a read transaction."""
        with self._transaction():
            pass
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            agents = [dict(r) for r in db.execute("SELECT * FROM agents ORDER BY agent")]
            for agent in agents:
                agent["online"] = agent["status"] != "offline" and time.time() - agent["last_seen"] < 120
            messages = [dict(r) for r in db.execute("SELECT * FROM (SELECT * FROM messages ORDER BY id DESC LIMIT 300) ORDER BY id")]
            acks = {}
            if messages:
                for row in db.execute("SELECT message_id,agent FROM acknowledgments WHERE message_id>=? ORDER BY agent", (messages[0]["id"],)):
                    acks.setdefault(row[0], []).append(row[1])
            for message in messages:
                message["to"] = message.pop("recipient")
                message["acks"] = acks.get(message["id"], [])
            return {"agents": agents, "messages": messages,
                    "tasks": [self._task(db, r[0]) for r in db.execute("SELECT id FROM tasks WHERE status<>'done' ORDER BY id DESC")],
                    "requests": [self._request(db, r[0]) for r in db.execute("SELECT id FROM requests WHERE status IN ('held','queued') ORDER BY id")],
                    "private_tests": [dict(r) for r in db.execute("SELECT agent,file,studio_id,state FROM private_sessions WHERE state<>'closed'")],
                    "integrations": [dict(r) for r in db.execute("SELECT request_id,agent,status,stage,receipt,detail FROM integrations ORDER BY updated DESC LIMIT 20")]}

    def events(self, after: int = 0, agent: str | None = None, channel: str | None = None) -> list[dict]:
        """Up to 500 events after an ID; addressed filter includes broadcast and sent messages."""
        after = _integer(after, "after", 0, 2**63 - 1)
        query = "SELECT id FROM messages WHERE id>?"
        params: list[Any] = [after]
        if agent is not None:
            agent = _identity(agent)
            query += " AND (recipient IN ('all',?) OR agent=?)"
            params.extend((agent, agent))
        if channel is not None:
            query += " AND channel=?"
            params.append(_identity(channel, "channel"))
        # Reading the inbox proves presence (keeps a queue place) but extends no claim.
        with self._transaction(agent) as db:
            return [self._message(db, row[0]) for row in db.execute(query + " ORDER BY id LIMIT 500", params)]

    def dispatch(self, action: str, payload: dict) -> dict:
        """Apply one local coordination command in a transaction."""
        if not isinstance(action, str) or action not in {
            "register", "heartbeat", "send", "ack", "task", "request", "acquire", "renew", "release", "cancel", "resolve"
        }:
            raise BridgeError(400, "unknown action")
        if not isinstance(payload, dict):
            raise BridgeError(400, "payload must be an object")
        agent = _identity(payload.get("agent"))
        with self._transaction(agent) as db:
            if action in ("register", "heartbeat"):
                current = self._agent(db, agent)
                provider = _text(payload.get("provider", current["provider"]), "provider", 40)
                task = _text(payload.get("task", current["task"]), "task", 400, empty=True)
                status = _identity(payload.get("status", "working" if action == "register" else current["status"]), "status")
                db.execute("UPDATE agents SET provider=?,task=?,status=? WHERE agent=?", (provider, task, status, agent))
                if action == "register" or (provider, task, status) != (current["provider"], current["task"], current["status"]):
                    self._event(db, agent, f"{action}: {provider}; {status}" + (f"; {task}" if task else ""), "agents")
                if status in INACTIVE:
                    self._sweep(db)  # an idle, offline or done agent lets go at once
                else:
                    self._keepalive(db, agent)
                return {"ok": True, "agent": self._agent(db, agent)}
            if action in ("send", "ack", "task", "request", "acquire", "renew"):
                self._keepalive(db, agent)
            if action == "send":
                to = _identity(payload.get("to", "all"), "to")
                channel = _identity(payload.get("channel", "general"), "channel")
                message = _text(payload.get("text"), "text", 8000)
                reply = payload.get("reply_to")
                if reply is not None:
                    reply = _integer(reply, "reply_to", 1, 2**63 - 1)
                    self._message(db, reply)
                message_id = self._event(db, agent, message, channel, to, "message", reply)
                return {"ok": True, "message": self._message(db, message_id)}
            if action == "ack":
                message_id = _integer(payload.get("message_id"), "message_id", 1, 2**63 - 1)
                message = self._message(db, message_id)
                if message["to"] not in ("all", agent) and message["agent"] != agent and agent != "owner":
                    raise BridgeError(403, "only an addressed participant may acknowledge this message")
                cursor = db.execute("INSERT OR IGNORE INTO acknowledgments VALUES(?,?,?)", (message_id, agent, time.time()))
                if cursor.rowcount:
                    self._event(db, agent, f"Acknowledged message #{message_id}", message["channel"], message["agent"], "ack", message_id)
                return {"ok": True, "ack": {"message_id": message_id, "agent": agent}}
            if action == "task":
                title = _text(payload.get("title"), "title", 400)
                status = _identity(payload.get("status", "working"), "status")
                scopes = self._scopes(payload.get("scopes", []), optional=True)
                now = time.time()
                task_id = payload.get("task_id")
                if task_id is None:
                    task_id = db.execute("INSERT INTO tasks(agent,title,status,scopes,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                                         (agent, title, status, json.dumps(scopes), now, now)).lastrowid
                else:
                    task_id = _integer(task_id, "task_id", 1, 2**63 - 1)
                    task = self._task(db, task_id)
                    if task["agent"] != agent:
                        raise BridgeError(403, "task belongs to another agent")
                    db.execute("UPDATE tasks SET title=?,status=?,scopes=?,updated_at=? WHERE id=?",
                               (title, status, json.dumps(scopes), now, task_id))
                self._event(db, agent, f"Task #{task_id}: {status} — {title}", "tasks")
                if status == "done" and not db.execute("SELECT 1 FROM tasks WHERE agent=? AND status<>'done'", (agent,)).fetchone():
                    for row in db.execute("SELECT * FROM requests WHERE agent=? AND status IN ('held','queued')", (agent,)).fetchall():
                        self._end(db, row, "released" if row["status"] == "held" else "cancelled",
                                  "its agent marked its last open task done, and a done agent cannot hold or wait for a lock")
                return {"ok": True, "task": self._task(db, task_id)}
            if action == "request":
                scopes = self._scopes(payload.get("resources"))
                purpose = _text(payload.get("purpose"), "purpose", 1000)
                ttl = _integer(payload.get("ttl_seconds", 300), "ttl_seconds", 60, 1800)
                return {"ok": True, "request": self.enqueue(db, agent, scopes, purpose, ttl)}
            request_id = _integer(payload.get("request_id"), "request_id", 1, 2**63 - 1)
            request = self._request(db, request_id)
            if action != "resolve" and request["agent"] != agent:
                raise BridgeError(403, "request belongs to another agent")
            now = time.time()
            note = _text(payload.get("note", ""), "note", 1000, empty=True)
            if action in ("acquire", "renew"):
                self._resume(db, agent)
            if action == "acquire":
                if request["status"] == "held":
                    return {"ok": True, "request": request}
                if request["status"] != "queued":
                    raise BridgeError(409, "only a queued request may be acquired")
                if request["blockers"]:
                    raise BridgeError(409, "request is blocked by " + ", ".join(
                        f"{b['agent']} (#{b['id']})" for b in request["blockers"]))
                db.execute("UPDATE requests SET status='held',lease_until=?,updated_at=? WHERE id=?",
                           (now + request["ttl_seconds"], now, request_id))
            elif action == "renew":
                if request["status"] != "held":
                    raise BridgeError(409, "only a held claim may be renewed; an expired claim was already released, so request it again")
                if "studio:control" in request["resources"]:
                    raise BridgeError(409, "Studio turns have a fixed deadline. Finish cleanup, release and requeue for another pass.")
                ttl = _integer(payload.get("ttl_seconds", request["ttl_seconds"]), "ttl_seconds", 60, 1800)
                db.execute("UPDATE requests SET ttl_seconds=?,lease_until=?,updated_at=? WHERE id=?", (ttl, now + ttl, now, request_id))
            elif action == "release":
                if request["status"] in ("released", "expired"):
                    return {"ok": True, "request": request}
                if request["status"] != "held":
                    raise BridgeError(409, "only a held claim may be released; cancel a queued request")
                db.execute("UPDATE requests SET status='released',updated_at=? WHERE id=?", (now, request_id))
            elif action == "cancel":
                if request["status"] == "cancelled":
                    return {"ok": True, "request": request}
                if request["status"] != "queued":
                    raise BridgeError(409, "only a queued request may be cancelled; release held claims")
                db.execute("UPDATE requests SET status='cancelled',updated_at=? WHERE id=?", (now, request_id))
            elif action == "resolve":
                if agent != "owner":
                    raise BridgeError(403, "only the owner actor may end another agent's claim")
                if request["status"] not in ("held", "queued"):
                    raise BridgeError(409, "only a held claim or queued request may be resolved; this one already ended")
                if not note:
                    raise BridgeError(400, "resolution requires a note saying why the claim is being ended")
                status = "cancelled" if request["status"] == "queued" else "released"
                db.execute("UPDATE requests SET status=?,updated_at=? WHERE id=?", (status, now, request_id))
            self._event(db, agent, f"{action.capitalize()} #{request_id}: {', '.join(request['resources'])}" + (f" — {note}" if note else ""), "resources")
            return {"ok": True, "request": self._request(db, request_id)}
