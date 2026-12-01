"""Agent workflows shared by the MCP and CLI. The legacy FIFO remains authoritative."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import math
from pathlib import Path
import re
import statistics
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from filelock import FileLock

from .private_studio import PrivateStudios
from .project_settings import MAIN_PLACE
from .store import BridgeError, _identity, _text

# begin_task handoffs. The old reply (20 newest broadcasts in full, on every call) was about 20 KB that stayed
# in each worker's context for its whole run.
HANDOFF_HOURS = 24
HANDOFF_LIMIT = 8
DIRECT_LIMIT = 10


class FileText(BaseModel):
    """Read a UTF-8 source file once when preparing the plan."""

    model_config = ConfigDict(extra="forbid")
    tree: Literal["checkout", "private"]
    file: str

    def read(self, checkout, private):
        root = (Path(private["folder"]) / "source" if self.tree == "private" else checkout).resolve()
        path = (root / self.file).resolve(strict=True)
        if Path(self.file).is_absolute() or not path.is_relative_to(root):
            raise BridgeError(400, "Source references must stay inside the selected tree")
        return path.read_text(encoding="utf-8-sig")


class Target(BaseModel):
    """Exact Studio path. A custom reader returns a stable string fingerprint of that object."""

    model_config = ConfigDict(extra="forbid")
    path: list[str] = Field(min_length=1)
    before: str | FileText
    after: str | FileText
    property: str | None = None
    read_luau: str | None = None
    apply_luau: str | None = None
    rollback_luau: str | None = None

    @model_validator(mode="after")
    def supported(self):
        if any(not part for part in self.path) or self.before == self.after:
            raise ValueError("Provide an exact path and different before/after values")
        if self.property:
            if self.read_luau or self.apply_luau or self.rollback_luau:
                raise ValueError("Choose a string property or custom Luau bodies")
        elif not (self.read_luau and self.apply_luau and self.rollback_luau):
            raise ValueError("Custom object changes need read_luau, apply_luau and rollback_luau")
        return self


class Plan(BaseModel):
    """Immutable cloud change. Use path segments relative to game. Checks return boolean true."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=170)
    targets: list[Target] = Field(min_length=1, max_length=64)
    edit_check: str = Field(min_length=1)
    play_check: str | None = None
    play_context: str = Field(default="Server", pattern="^(Server|Client)$")

    @model_validator(mode="after")
    def distinct(self):
        keys = [(tuple(t.path), t.property) for t in self.targets]
        if len(set(keys)) != len(keys):
            raise ValueError("Repeated target and property")
        return self


def literal(value):
    # Arbitrary user text is data, including when it contains long-bracket delimiters.
    data = json.dumps(value, ensure_ascii=False)
    level = "="
    while "]" + level + "]" in data:
        level += "="
    return 'game:GetService("HttpService"):JSONDecode([' + level + "[" + data + "]" + level + "])"


def save_note(agent, rid, title):
    """Version note made of words only. Roblox's text filter rejected most notes that carried
    digit runs (agent dates, request ids, species codes), so digits are dropped and the request
    id is written as letters, one per digit (0=a ... 9=j): request 606 reads "ref gag"."""
    ref = "".join(chr(ord("a") + int(d)) for d in str(rid))
    words = re.sub(r"\d+", " ", f"{agent} {title}")
    words = re.sub(r"[^A-Za-z ,:'()-]+", " ", words)
    return re.sub(r"\s+", " ", f"{words} ref {ref}").strip()[:200]


def save_receipt(raw):
    """save_place returns a dict, or text such as "Saved: <message> {json}" when the note fails."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and "{" in raw:
        try:
            value = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        except ValueError:
            return None
        return value if isinstance(value, dict) else None
    return None



def target_check(plan, action):
    """Resolve unambiguous children and validate every precondition before applying any."""
    code = [
        """local function resolve(parts)
    local node = game
    for _, name in parts do
        local found
        for _, child in node:GetChildren() do
            if child.Name == name then
                assert(not found, "Ambiguous child: " .. name)
                found = child
            end
        end
        assert(found, "Missing child: " .. name)
        node = found
    end
    return node
end
local changes = {}
local results = {}"""
    ]
    for t in plan.targets:
        path = literal(t.path)
        read = "return target[" + literal(t.property) + "]" if t.property else t.read_luau
        write = "target[" + literal(t.property) + "] = desired" if t.property else t.apply_luau
        undo = "target[" + literal(t.property) + "] = before" if t.property else t.rollback_luau
        if t.property == "Source":
            editor = 'game:GetService("ScriptEditorService")'
            read = "return " + editor + ":GetEditorSource(target)"
            write = (
                editor
                + ":UpdateSourceAsync(target, function(current) if current == before then return desired end return nil end)"
            )
            undo = (
                editor
                + ":UpdateSourceAsync(target, function(current) if current == desired then return before end return nil end)"
            )
        code.append(
            "do\nlocal target = resolve("
            + path
            + ")\nlocal function read()\n"
            + read
            + "\nend\nlocal before = "
            + literal(t.before)
            + "\nlocal desired = "
            + literal(t.after)
            + "\nlocal value = read()\nlocal label = "
            + literal("/".join(t.path))
            + "\nif value == desired then table.insert(results, 'already_applied')\n"
            "elseif value == before then table.insert(results, 'base')\n"
            "else return {conflict=label} end\n"
            "if value ~= desired then table.insert(changes, {apply=function()\n"
            "assert(read() == before, 'Target changed during apply: ' .. label)\n"
            + write
            + "\nassert(read() == desired, 'Readback failed: ' .. label)\nend, undo=function()\n"
            "if read() == before then return end\nassert(read() == desired, 'Inspect partial edit: ' .. label)\n"
            + undo
            + "\nassert(read() == before, 'Rollback readback failed: ' .. label)\nend}) end\nend"
        )
    if action == "apply":
        code.append("""local attempted = {}
for _, change in changes do
    table.insert(attempted, change)
    local ok, failure = pcall(change.apply)
    if not ok then
        local errors = {tostring(failure)}
        for i = #attempted, 1, -1 do
            local restored, detail = pcall(attempted[i].undo)
            if not restored then table.insert(errors, tostring(detail)) end
        end
        error(table.concat(errors, " | "))
    end
end""")
    code.append("return {states=results, count=#changes}")
    return "\n".join(code)


class Workflow:
    def __init__(self, store, scratch=None):
        self.store = store
        self.private = PrivateStudios(store, scratch) if scratch else PrivateStudios(store)

    def begin(self, agent, provider, task, files, game_change):
        agent = _identity(agent)
        if agent in ("owner", "bridge") or provider not in ("Claude", "Codex", "GPT"):
            raise BridgeError(400, "Use a unique worker ID and Claude, Codex or GPT")
        task = _text(task, "task", 400)
        scopes = self.store._scopes(["file:" + f for f in files], optional=True)
        with self.store._transaction(agent) as db:
            prior = db.execute(
                "SELECT a.task,w.finished,w.game_change FROM workflow_tasks w JOIN agents a USING(agent) WHERE agent=?",
                (agent,),
            ).fetchone()
            if prior and (
                prior["finished"] or prior["task"] != task or bool(prior["game_change"]) != game_change
            ):
                raise BridgeError(409, "This worker ID already identifies a different or finished task")
            db.execute(
                "UPDATE agents SET task=?,provider=?,status='working' WHERE agent=?",
                (task, provider, agent),
            )
            db.execute("INSERT OR IGNORE INTO workflow_tasks VALUES(?,?,NULL)", (agent, int(game_change)))
            if not prior:
                self.store._event(db, agent, "Started: " + task, "agents")
            claim = None
            if scopes:
                row = db.execute(
                    "SELECT id FROM requests WHERE agent=? AND resources=? AND status IN ('held','queued') ORDER BY id LIMIT 1",
                    (agent, json.dumps(scopes)),
                ).fetchone()
                claim = (
                    self.store._request(db, row[0])
                    if row
                    else self.store.enqueue(db, agent, scopes, task, 300)
                )
            messages, note = self._handoffs(db, agent)
        if claim and claim["can_acquire"]:
            claim = self.store.dispatch("acquire", {"agent": agent, "request_id": claim["id"]})["request"]
        result = {"agent": agent, "files": claim, "handoffs": messages}
        if note:
            result["handoffs_note"] = note
        return result

    def _handoffs(self, db, agent):
        """Messages worth reading at task start, kept small: every call stays in the caller's context.

        Unacknowledged direct messages to this worker, and broadcasts from the last HANDOFF_HOURS (newest
        HANDOFF_LIMIT), all in full. Anything left out is counted in the note, with the inbox command.
        """
        direct = [
            self.store._message(db, r[0])
            for r in db.execute(
                "SELECT id FROM messages m WHERE kind='message' AND recipient=? AND NOT EXISTS ("
                "SELECT 1 FROM acknowledgments k WHERE k.message_id=m.id AND k.agent=?) "
                "ORDER BY id DESC LIMIT ?",
                (agent, agent, DIRECT_LIMIT),
            )
        ]
        cutoff = time.time() - HANDOFF_HOURS * 3600
        rows = db.execute(
            "SELECT id, created_at>=? FROM messages WHERE kind='message' AND recipient='all' "
            "AND channel IN ('studio','general','coordination') ORDER BY id DESC",
            (cutoff,),
        ).fetchall()
        recent = [r[0] for r in rows if r[1]]
        broadcasts = [self.store._message(db, i) for i in recent[:HANDOFF_LIMIT]]
        hidden_recent, older = len(recent) - len(broadcasts), len(rows) - len(recent)
        notes = []
        if hidden_recent:
            notes.append(f"{hidden_recent} more broadcasts from the last {HANDOFF_HOURS} h")
        if older:
            notes.append(f"{older} broadcasts older than {HANDOFF_HOURS} h")
        if notes:
            notes = ["Not shown: " + " and ".join(notes),
                     f"read any of them in full with: python bridge.py inbox --agent {agent} --after <id - 1>"]
        return direct + broadcasts, "; ".join(notes)

    def require_task(self, agent):
        with closing(self.store._connect()) as db:
            if not db.execute(
                "SELECT 1 FROM workflow_tasks WHERE agent=? AND finished IS NULL", (agent,)
            ).fetchone():
                raise BridgeError(409, "Call begin_task with your task ID first")

    async def wait(self, agent, request_id, seconds):
        end = time.monotonic() + min(60, max(0, seconds))
        while True:
            with self.store._transaction(agent) as db:
                claim = self.store._request(db, request_id)
                if claim["agent"] != agent:
                    raise BridgeError(403, "Request belongs to a different agent")
            if claim["can_acquire"]:
                claim = self.store.dispatch("acquire", {"agent": agent, "request_id": request_id})[
                    "request"
                ]
            if claim["status"] != "queued" or time.monotonic() >= end:
                return claim
            await asyncio.sleep(min(0.5, max(0, end - time.monotonic())))

    async def shared_pass(self, agent, purpose, seconds):
        self.require_task(agent)
        purpose = _text(purpose, "purpose", 400)
        with self.store._transaction(agent) as db:
            pending = db.execute(
                """SELECT r.* FROM requests r WHERE agent=? AND status IN ('held','queued')
                                    AND instr(resources,'"studio:control"')>0""",
                (agent,),
            ).fetchone()
            if pending:
                if pending["purpose"] != purpose or json.loads(pending["resources"]) != ["studio:control"]:
                    raise BridgeError(
                        409, f"Finish or release your existing Studio request #{pending['id']}"
                    )
                rid = pending["id"]
            else:
                rid = self.store.enqueue(db, agent, ["studio:control"], purpose, 300)["id"]
        return await self.wait(agent, rid, seconds)

    async def queue(self, agent, plan, studio, seconds):
        self.require_task(agent)
        private = self.private.record(agent)
        if not private:
            raise BridgeError(409, "Open and test your private copy before queueing")
        frozen = plan.model_dump()
        for target, values in zip(plan.targets, frozen["targets"]):
            for key in ("before", "after"):
                value = getattr(target, key)
                if isinstance(value, FileText):
                    values[key] = value.read(self.store.project_root, private)
        plan = Plan.model_validate(frozen)
        data = plan.model_dump_json()
        with closing(self.store._connect()) as db:
            existing = db.execute(
                "SELECT i.request_id,i.plan FROM integrations i JOIN requests r ON r.id=i.request_id WHERE i.agent=? AND r.status IN ('queued','held')",
                (agent,),
            ).fetchone()
        if existing:
            if existing["plan"] != data:
                raise BridgeError(409, "A different plan is already queued. Release or cancel it first.")
            return await self.wait(agent, existing["request_id"], seconds)
        if private["state"] != "open":
            raise BridgeError(409, "Open and test your private copy before queueing")
        matches = self.private.matches(await studio.list(), private["file"])
        if len(matches) != 1 or matches[0]["id"] != private["studio_id"] or matches[0]["mode"] != "Edit":
            raise BridgeError(409, "Expected the owned private Studio in Edit mode")
        sid = private["studio_id"]
        await self.verify_edit(studio, sid, plan)
        if plan.play_check:
            await self.play_test(studio, sid, plan)
        with self.store._transaction(agent) as db:
            row = db.execute(
                """SELECT r.id,i.plan FROM requests r LEFT JOIN integrations i ON i.request_id=r.id
                                WHERE r.agent=? AND r.status IN ('held','queued') AND instr(r.resources,'"studio:control"')>0""",
                (agent,),
            ).fetchone()
            if row and row["plan"] != data:
                raise BridgeError(409, "A different Studio request is already open for this agent")
            if row:
                rid = row["id"]
            else:
                rid = self.store.enqueue(db, agent, ["studio:control"], plan.title, 300)["id"]
                now = time.time()
                db.execute(
                    "INSERT INTO integrations(request_id,agent,plan,status,created,updated) VALUES(?,?,?,'prepared',?,?)",
                    (rid, agent, data, now, now),
                )
        return await self.wait(agent, rid, seconds)

    @staticmethod
    async def verify_edit(studio, sid, plan):
        result = await studio.evaluate(sid, target_check(plan, "verify"))
        if not isinstance(result, dict) or result.get("count") != 0:
            raise BridgeError(409, "Target readback differs from the tested result: " + str(result)[:500])
        if await studio.evaluate(sid, plan.edit_check) is not True:
            raise BridgeError(409, "Edit behavior check did not return true")

    @staticmethod
    async def play_test(studio, sid, plan, guard=None):
        async def ensure(mode):
            deadline = time.monotonic() + 10
            while True:
                current = next((s for s in await studio.list() if s["id"] == sid), None)
                if current and current["mode"] == mode:
                    break
                if not current or time.monotonic() >= deadline:
                    raise BridgeError(409, f"Test Studio did not enter {mode} mode")
                await asyncio.sleep(0.4)
            if guard:
                await guard(mode)

        await ensure("Edit")
        await studio.call("start_stop_play", studio_id=sid, is_start=True)
        try:
            await ensure("Play")
            if await studio.evaluate(sid, plan.play_check, plan.play_context) is not True:
                raise BridgeError(409, "Play behavior check did not return true")
        finally:
            # Only our targeted Play is stopped; recovery handles an expired turn.
            await ensure("Play")
            await studio.call("start_stop_play", studio_id=sid, is_start=False)
            await ensure("Edit")

    def held(self, db, agent, rid):
        row = self.store._request(db, rid)
        if (
            row["agent"] != agent
            or row["status"] != "held"
            or row["resources"] != ["studio:control"]
            or row["lease_until"] <= time.time()
        ):
            raise BridgeError(
                409, "A current dedicated studio:control turn owned by this worker is required"
            )
        return row

    def stage(self, agent, rid, stage):
        with self.store._transaction(agent) as db:
            self.held(db, agent, rid)
            if not db.execute(
                "UPDATE integrations SET stage=?, updated=? WHERE request_id=? AND status='running'",
                (stage, time.time(), rid),
            ).rowcount:
                raise BridgeError(409, "This integration is no longer running")

    def cloud_lock(self):
        # Also fences an already-dispatched command if its SQLite lease expires.
        # The OS releases this handle on process exit. An uncertain receipt persists.
        return FileLock(self.store.path.with_name("cloud-command.lock"), timeout=0)

    async def integrate(self, agent, rid, studio):
        with self.cloud_lock():
            return await self._integrate(agent, rid, studio)

    async def _integrate(self, agent, rid, studio):
        with self.store._transaction(agent) as db:
            record = db.execute(
                "SELECT * FROM integrations WHERE request_id=? AND agent=?", (rid, agent)
            ).fetchone()
            if not record:
                raise BridgeError(404, "Prepared integration not found")
            if record["status"] == "saved":
                return json.loads(record["receipt"])
            self.held(db, agent, rid)
            pending = db.execute(
                "SELECT request_id,stage FROM integrations WHERE status IN ('running','uncertain')"
            ).fetchone()
            if pending:
                raise BridgeError(
                    409, f"Cloud operation #{pending[0]} needs to finish or be reconciled ({pending[1]})"
                )
            db.execute(
                "UPDATE integrations SET status='running',stage='preflight',updated=? WHERE request_id=?",
                (time.time(), rid),
            )
        plan = Plan.model_validate_json(record["plan"])
        changed = False
        try:
            sid = (await studio.cloud())["id"]
            with self.store._transaction(agent) as db:
                db.execute("UPDATE integrations SET studio_id=? WHERE request_id=?", (sid, rid))

            def before_dispatch():
                with self.store._transaction(agent) as db:
                    self.held(db, agent, rid)

            studio.before_dispatch = before_dispatch

            async def guard(mode):
                await studio.cloud(sid, mode)
                with self.store._transaction(agent) as db:
                    self.held(db, agent, rid)

            await guard("Edit")
            check = await studio.evaluate(sid, target_check(plan, "check"))
            if not isinstance(check, dict) or "count" not in check:
                raise BridgeError(409, "Cloud target changed since the baseline: " + str(check)[:500])
            if check["count"]:
                await guard("Edit")
                self.stage(agent, rid, "apply")
                changed = True
                result = await studio.evaluate(sid, target_check(plan, "apply"))
                if not isinstance(result, dict) or "count" not in result:
                    raise BridgeError(409, "A target changed before dispatch: " + str(result)[:500])
            await guard("Edit")
            self.stage(agent, rid, "verify")
            await self.verify_edit(studio, sid, plan)
            if plan.play_check:
                self.stage(agent, rid, "play")
                changed = True
                await self.play_test(studio, sid, plan, guard)
                await guard("Edit")
                await self.verify_edit(studio, sid, plan)
            await guard("Edit")
            self.stage(agent, rid, "save")
            changed = True
            raw = await studio.call("save_place", studio_id=sid, notes=save_note(agent, rid, plan.title))
            receipt = save_receipt(raw)
            if not receipt or receipt.get("status") != "Saved":
                raise BridgeError(409, "Cloud save requires review: " + str(raw)[:800])
            with self.store._transaction() as db:
                db.execute(
                    "UPDATE integrations SET receipt=?,stage='save_returned' WHERE request_id=?",
                    (json.dumps(receipt), rid),
                )
            if not receipt.get("version"):
                raise BridgeError(
                    409,
                    "Save returned without a confirmed version. Inspect version history before retrying.",
                )
            if receipt.get("notesSaved") is False:
                # Studio confirmed the save and its version; only the note failed text moderation.
                # Prove the saved state from the live place instead of leaving a manual reconcile.
                await guard("Edit")
                await self.verify_edit(studio, sid, plan)
                receipt = {**receipt, "notes_rejected": True, "verified_after_save": True}
            self.record_save(rid, receipt)
            return receipt
        except BaseException as exc:
            with self.store._transaction() as db:
                db.execute(
                    "UPDATE integrations SET status=?,detail=?,first_check=coalesce(first_check,0),updated=? WHERE request_id=?",
                    ("uncertain" if changed else "conflict", str(exc)[:1200], time.time(), rid),
                )
                if not changed:
                    claim = db.execute(
                        "SELECT * FROM requests WHERE id=? AND status='held'", (rid,)
                    ).fetchone()
                    if claim:
                        self.store._end(db, claim, "released", "cloud preflight ended before mutation")
            raise
        finally:
            studio.before_dispatch = None

    def record_save(self, rid, receipt):
        with self.store._transaction() as db:
            db.execute(
                "UPDATE integrations SET status='saved',stage='verified',receipt=?,detail=NULL,first_check=coalesce(first_check,1),updated=? WHERE request_id=?",
                (json.dumps(receipt), time.time(), rid),
            )
            self.store._event(
                db, "bridge", f"Verified cloud save for #{rid}, version {receipt.get('version')}", "studio"
            )
            row = db.execute("SELECT * FROM requests WHERE id=? AND status='held'", (rid,)).fetchone()
            if row:
                self.store._end(db, row, "released", "verified, saved and returned to Edit")

    def release(self, agent, rid, note):
        with self.store._transaction(agent) as db:
            r = self.store._request(db, rid)
            if r["agent"] != agent or r["resources"] != ["studio:control"]:
                raise BridgeError(403, "Expected this agent's dedicated Studio request")
            op = db.execute("SELECT status FROM integrations WHERE request_id=?", (rid,)).fetchone()
            if op and op[0] == "running":
                raise BridgeError(409, "The cloud command is still in flight")
        action = "cancel" if r["status"] in ("queued", "cancelled") else "release"
        return self.store.dispatch(action, {"agent": agent, "request_id": rid, "note": note})["request"]

    async def reconcile(self, agent, held_id, operation, studio, observation, saved_version=None):
        """Explicit recovery after checking Studio/history. Never redispatch an ambiguous save."""
        with self.cloud_lock():
            return await self._reconcile(agent, held_id, operation, studio, observation, saved_version)

    async def _reconcile(self, agent, held_id, operation, studio, observation, saved_version):
        observation = _text(observation, "observed Studio state and history", 1000)
        with self.store._transaction(agent) as db:
            self.held(db, agent, held_id)
            row = db.execute("SELECT * FROM integrations WHERE request_id=?", (operation,)).fetchone()
            if not row or row["status"] not in ("running", "uncertain"):
                raise BridgeError(409, "No unresolved operation with that ID")
            old = self.store._request(db, operation)
            if row["status"] == "running" and old["status"] == "held":
                raise BridgeError(409, "Original runner still holds its turn")
        if not row["studio_id"] and row["stage"] != "preflight":
            raise BridgeError(409, "Original cloud target is unknown")
        candidates = await studio.list()
        original_open = any(s["id"] == row["studio_id"] for s in candidates)
        target = await studio.cloud(row["studio_id"] if original_open else None, mode=None)
        sid = target["id"]
        if original_open and target["mode"] == "Play" and row["stage"] == "play":
            with self.store._transaction(agent) as db:
                self.held(db, agent, held_id)
            await studio.call("start_stop_play", studio_id=sid, is_start=False)
        await studio.cloud(sid)
        plan = Plan.model_validate_json(row["plan"])
        result = await studio.evaluate(sid, target_check(plan, "check"))
        if saved_version is not None:
            if saved_version <= 0 or row["stage"] not in ("save", "save_returned"):
                raise BridgeError(400, "A matching saved version is only valid for an interrupted save")
            await self.verify_edit(studio, sid, plan)
        with self.store._transaction(agent) as db:
            self.held(db, agent, held_id)
            if not db.execute(
                "UPDATE integrations SET status=?,detail=?,updated=? WHERE request_id=? AND status IN ('running','uncertain')",
                ("reconciled" if not saved_version else "saved", observation, time.time(), operation),
            ).rowcount:
                raise BridgeError(409, "Already reconciled")
            if saved_version:
                db.execute(
                    "UPDATE integrations SET receipt=? WHERE request_id=?",
                    (
                        json.dumps(
                            {"version": saved_version, "confirmed_by": agent, "evidence": observation}
                        ),
                        operation,
                    ),
                )
            self.store._event(db, agent, f"Reconciled operation #{operation}: {observation}", "studio")
        return {"targets": result, "saved_version": saved_version, "observation": observation}

    def record_manual_save(self, agent, rid, place_id, version, verification, complete_blocked=False):
        """Attach the original Studio pass handoff to a manually confirmed save, without using Studio."""
        verification = _text(verification, "save and behavior verification", 1000)
        if place_id != MAIN_PLACE or MAIN_PLACE is None or version <= 0:
            raise BridgeError(400, "Specify the configured main place and its positive saved version")
        with self.store._transaction(agent) as db:
            request = self.store._request(db, rid)
            owner = request["agent"]
            task = db.execute(
                "SELECT w.*,a.status FROM workflow_tasks w JOIN agents a USING(agent) WHERE agent=?",
                (owner,),
            ).fetchone()
            if not task or not task["game_change"] or request["resources"] != ["studio:control"]:
                raise BridgeError(409, "Expected a dedicated Studio pass for a registered game change")
            previous = db.execute(
                "SELECT stage,receipt FROM integrations WHERE request_id=?", (rid,)
            ).fetchone()
            if previous:
                if previous["stage"] == "manual":
                    receipt = json.loads(previous["receipt"])
                    if receipt["version"] == version and receipt["place_id"] == place_id:
                        return receipt
                raise BridgeError(409, "This request already has a different integration record")
            blocked = task["finished"] is not None and task["status"] == "blocked"
            if task["finished"] is not None and not blocked:
                raise BridgeError(409, "This task is already closed")
            if blocked and not complete_blocked:
                raise BridgeError(
                    409, "Confirm the missing receipt was the sole blocker with complete_blocked"
                )
            if owner != agent and not blocked:
                raise BridgeError(403, "Only the owner may record a manual save for an active task")
            if (
                owner != agent
                and not db.execute(
                    "SELECT 1 FROM workflow_tasks WHERE agent=? AND finished IS NULL", (agent,)
                ).fetchone()
            ):
                raise BridgeError(403, "Begin your own task before reconciling a blocked worker's handoff")
            handoff = db.execute(
                """SELECT id,text FROM messages WHERE agent=? AND kind='system' AND channel='resources'
                   AND text LIKE ? ORDER BY id LIMIT 1""",
                (owner, f"Release #{rid}: studio:control %"),
            ).fetchone()
            if (
                request["status"] != "released"
                or not handoff
                or not re.search(rf"\b{place_id}\b", handoff["text"])
                or not re.search(rf"\b(?:v|version\s+){version}\b", handoff["text"], re.I)
            ):
                raise BridgeError(
                    409,
                    "Release the manual pass with the cloud place ID, version (e.g. v425) "
                    "and the result of the behavior check in its handoff",
                )
            receipt = {
                "method": "manual",
                "place_id": place_id,
                "version": version,
                "request_id": rid,
                "owner": owner,
                "confirmed_by": agent,
                "handoff_id": handoff["id"],
                "handoff": handoff["text"],
                "verification": verification,
            }
            now = time.time()
            db.execute(
                """INSERT INTO integrations(request_id,agent,plan,status,stage,receipt,created,updated)
                   VALUES(?,?,'{}','saved','manual',?,?,?)""",
                (rid, owner, json.dumps(receipt), now, now),
            )
            self.store._event(
                db,
                agent,
                f"Recorded manual save v{version} for {owner}, turn #{rid}, from handoff #{handoff['id']}",
                "studio",
            )
            if blocked:
                db.execute("UPDATE workflow_tasks SET finished=NULL WHERE agent=?", (owner,))
                self._finish(db, owner, "done", f"Manual save v{version} reconciled by {agent}")
            return receipt

    def finish(self, agent, outcome="done", note=""):
        if outcome not in {"done", "blocked", "cancelled"}:
            raise BridgeError(400, "Unknown task outcome")
        if outcome != "done":
            note = _text(note, "reason for ending the task", 1000)
        with self.store._transaction(agent) as db:
            return self._finish(db, agent, outcome, note)

    def _finish(self, db, agent, outcome, note):
        row = db.execute("SELECT * FROM workflow_tasks WHERE agent=?", (agent,)).fetchone()
        if not row:
            raise BridgeError(404, "Unknown task")
        if row["finished"]:
            final = db.execute("SELECT status FROM agents WHERE agent=?", (agent,)).fetchone()[0]
            return {"done": final == "done", "outcome": final}
        if db.execute(
            "SELECT 1 FROM private_sessions WHERE agent=? AND state<>'closed'", (agent,)
        ).fetchone():
            raise BridgeError(409, "Close your private test before finishing")
        if db.execute(
            "SELECT 1 FROM integrations WHERE agent=? AND status IN ('running','uncertain')", (agent,)
        ).fetchone():
            raise BridgeError(409, "Resolve the pending cloud operation")
        if (
            outcome == "done"
            and row["game_change"]
            and not db.execute(
                "SELECT 1 FROM integrations WHERE agent=? AND status='saved'", (agent,)
            ).fetchone()
        ):
            raise BridgeError(
                409,
                "A verified cloud save is required. For a manual pass with a confirmed "
                "save, use record_manual_cloud_save with the original release handoff.",
            )
        latest = db.execute(
            """SELECT i.status FROM integrations i JOIN requests r ON r.id=i.request_id
                               WHERE i.agent=? AND r.status<>'cancelled' ORDER BY i.request_id DESC LIMIT 1""",
            (agent,),
        ).fetchone()
        if outcome == "done" and latest and latest[0] != "saved":
            raise BridgeError(409, "The latest integration still needs a verified cloud save")
        if (
            outcome == "done"
            and db.execute(
                """SELECT 1 FROM integrations i JOIN requests r ON r.id=i.request_id
                         WHERE i.agent=? AND i.status<>'saved' AND r.status IN ('held','queued')""",
                (agent,),
            ).fetchone()
        ):
            raise BridgeError(409, "Finish or withdraw the other queued integration first")
        db.execute(
            "UPDATE workflow_tasks SET finished=coalesce(finished,?) WHERE agent=?",
            (time.time(), agent),
        )
        db.execute("UPDATE agents SET status=? WHERE agent=?", (outcome, agent))
        for claim in db.execute(
            "SELECT * FROM requests WHERE agent=? AND status IN ('held','queued')", (agent,)
        ).fetchall():
            self.store._end(
                db, claim, "released" if claim["status"] == "held" else "cancelled", "task " + outcome
            )
        self.store._event(db, agent, "Task " + outcome + (" — " + note if note else ""), "agents")
        return {"done": outcome == "done", "outcome": outcome}

    def report(self, hours=24):
        since = time.time() - hours * 3600
        with closing(self.store._connect()) as db:
            requests = db.execute(
                """SELECT * FROM requests WHERE instr(resources,'"studio:control"')>0 AND created_at>=?""",
                (since,),
            ).fetchall()
            acquired = {}
            for event in db.execute(
                "SELECT text,created_at FROM messages WHERE channel='resources' AND text LIKE 'Acquire #%' AND created_at>=?",
                (since,),
            ):
                match = re.match(r"Acquire #(\d+):", event[0])
                if match:
                    acquired.setdefault(int(match[1]), event[1])
            plans = {
                r["request_id"]: dict(r)
                for r in db.execute(
                    "SELECT request_id,agent,status,stage,first_check,receipt,detail FROM integrations WHERE created>=?",
                    (since,),
                )
            }
            finished = db.execute(
                """SELECT count(*) FROM workflow_tasks w JOIN agents a USING(agent) WHERE a.status='done' AND w.game_change=1 AND w.finished>=?
                                    AND EXISTS(SELECT 1 FROM integrations i WHERE i.agent=w.agent AND i.status='saved')
                                    AND NOT EXISTS(SELECT 1 FROM private_sessions p WHERE p.agent=w.agent AND p.state<>'closed')""",
                (since,),
            ).fetchone()[0]
            open_private = [
                dict(r)
                for r in db.execute(
                    "SELECT agent,file,studio_id,state,port FROM private_sessions WHERE state<>'closed'"
                )
            ]

        def waits(rows):
            times = sorted(acquired[r["id"]] - r["created_at"] for r in rows if r["id"] in acquired)
            return {
                "acquired": len(times),
                "median_seconds": round(statistics.median(times), 1) if times else None,
                "p95_seconds": round(times[math.ceil(0.95 * len(times)) - 1], 1) if times else None,
            }

        return {
            "hours": hours,
            "shared_wait": waits(requests),
            "integration_wait": waits([r for r in requests if r["id"] in plans and plans[r["id"]]["stage"] != "manual"]),
            "private_launch_queue_requests_by_purpose": sum(
                bool(re.search(r"\bopen\b.*\b(duplicate|private copy)\b", r["purpose"], re.I))
                for r in requests
            ),
            "first_pass_verified": sum(r["first_check"] == 1 for r in plans.values()),
            "first_pass_attempted": sum(r["first_check"] is not None for r in plans.values()),
            "completed_with_save_and_cleanup": finished,
            "open_private": open_private,
            "integrations": list(plans.values()),
        }
