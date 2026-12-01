"""Regression tests for retries, cloud turns, cleanup and the public MCP interface."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

try:
    from bridge_mcp import create_server
    from agent_bridge.private_studio import snapshot_sources
    from agent_bridge.studio_client import authorize_target
    from agent_bridge.workflows import Plan, Workflow
except ModuleNotFoundError as error:
    if error.name not in {"filelock", "psutil", "mcp", "pydantic"}:
        raise
    raise unittest.SkipTest("Run this suite using the bridge_mcp.py pinned dependencies") from error

from agent_bridge.store import Store, BridgeError
from unittest.mock import patch

MAIN_PLACE = 12345

A = "claude-bridge-test"
B = "gpt-bridge-test"


class StudioFixture:
    def __init__(self):
        self.before_dispatch = None
        self.cloud_value = "base"
        self.mode = "Edit"
        self.private_modes = {A: "Edit", B: "Edit"}
        self.save_calls = 0
        self.fail_save = False
        self.edit_ok = True
        self.moderated_note = False
        self.notes = None
        self.ops = []

    async def list(self):
        return [
            {"id": "main", "placeId": MAIN_PLACE, "persistedToCloud": True, "mode": self.mode},
            *[
                {"id": a, "file": a + ".rbxl", "persistedToCloud": False, "mode": self.private_modes[a]}
                for a in (A, B)
            ],
        ]

    async def cloud(self, studio_id=None, mode="Edit"):
        if studio_id not in (None, "main") or (mode and self.mode != mode):
            raise BridgeError(409, "Wrong place or mode")
        return (await self.list())[0]

    async def evaluate(self, sid, body, mode="Edit"):
        self.ops.append((sid, mode))
        if self.before_dispatch:
            self.before_dispatch()
        if body == "return true":
            return self.edit_ok
        if sid != "main":
            return {"count": 0}
        if self.cloud_value == "conflict":
            return {"conflict": "Workspace/Shop"}
        count = int(self.cloud_value == "base")
        if "for _, change in changes" in body:
            self.cloud_value = "tested"
        return {"count": count}

    async def call(self, name, **args):
        if self.before_dispatch:
            self.before_dispatch()
        if name == "start_stop_play":
            mode = "Play" if args["is_start"] else "Edit"
            if args["studio_id"] == "main":
                self.mode = mode
            else:
                self.private_modes[args["studio_id"]] = mode
            return {}
        assert name == "save_place" and args["studio_id"] == "main"
        self.save_calls += 1
        self.notes = args.get("notes")
        if self.fail_save:
            raise TimeoutError("reply lost")
        if self.moderated_note:
            return ('Saved: Saved to Roblox. Version notes were not saved: they did not pass text moderation.\n'
                    '{"message":"Saved to Roblox.","notesSaved":false,"status":"Saved","version":124}')
        return {"status": "Saved", "version": 123, "notesSaved": True}


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        configured = patch("agent_bridge.studio_client.MAIN_PLACE", MAIN_PLACE)
        configured.start()
        self.addCleanup(configured.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "db", self.root)
        self.work = Workflow(self.store, self.root)
        self.studio = StudioFixture()
        self.plan = Plan.model_validate(
            {
                "title": "Shop change",
                "targets": [
                    {
                        "path": ["Workspace", "Shop"],
                        "property": "Value",
                        "before": "base",
                        "after": "tested",
                    }
                ],
                "edit_check": "return true",
                "play_check": "return true",
            }
        )
        for agent in (A, B):
            self.work.begin(agent, "Codex", agent, [], True)
            with self.store._transaction() as db:
                db.execute(
                    "INSERT INTO private_sessions(agent,file,folder,state,studio_id,opened) VALUES(?,?,?,'open',?,1)",
                    (agent, agent + ".rbxl", temp.name, agent),
                )

    async def queue(self, agent):
        return await self.work.queue(agent, self.plan, self.studio, 0)

    async def test_independent_verification_fifo_and_automatic_release(self):
        a = await self.queue(A)
        b = await self.queue(B)
        self.assertEqual(b["status"], "queued")
        self.assertEqual(b["id"], (await self.queue(B))["id"])
        future = asyncio.create_task(self.work.wait(B, b["id"], 3))
        receipt = await self.work.integrate(A, a["id"], self.studio)
        self.assertEqual(123, receipt["version"])
        self.assertEqual(await self.work.integrate(A, a["id"], self.studio), receipt)
        self.assertEqual(1, self.studio.save_calls)
        self.assertEqual("held", (await future)["status"])
        self.assertEqual("Edit", self.studio.mode)
        report = self.work.report()
        self.assertEqual(1, report["first_pass_verified"])
        self.assertEqual(2, report["integration_wait"]["acquired"])
        with self.assertRaisesRegex(BridgeError, "Close"):
            self.work.finish(A)
        self.work.private.update(A, state="closed")
        self.assertTrue(self.work.finish(A)["done"])
        self.assertEqual(1, self.work.report()["completed_with_save_and_cleanup"])

    async def test_conflict_does_not_write_or_block_next_agent(self):
        a = await self.queue(A)
        b = await self.queue(B)
        self.studio.cloud_value = "conflict"
        with self.assertRaisesRegex(BridgeError, "baseline"):
            await self.work.integrate(A, a["id"], self.studio)
        self.assertEqual("conflict", self.studio.cloud_value)
        self.assertEqual(0, self.studio.save_calls)
        self.assertEqual("held", (await self.work.wait(B, b["id"], 0))["status"])

    async def test_expiry_between_apply_and_save_does_not_dispatch_save(self):
        a = await self.queue(A)
        original = self.studio.evaluate

        async def evaluate(sid, body, mode="Edit"):
            result = await original(sid, body, mode)
            if sid == "main" and "for _, change in changes" in body:
                with self.store._transaction() as db:
                    db.execute("UPDATE requests SET lease_until=0 WHERE id=?", (a["id"],))
            return result

        self.studio.evaluate = evaluate
        with self.assertRaisesRegex(BridgeError, "turn"):
            await self.work.integrate(A, a["id"], self.studio)
        self.assertEqual(0, self.studio.save_calls)
        self.assertEqual("uncertain", self.work.report()["integrations"][0]["status"])

    async def test_note_has_no_digits(self):
        a = await self.queue(A)
        await self.work.integrate(A, a["id"], self.studio)
        self.assertNotRegex(self.studio.notes, r"\d")
        self.assertIn("Shop change", self.studio.notes)

    async def test_moderated_note_is_verified_and_recorded(self):
        a = await self.queue(A)
        self.studio.moderated_note = True
        receipt = await self.work.integrate(A, a["id"], self.studio)
        self.assertEqual(124, receipt["version"])
        self.assertTrue(receipt["notes_rejected"] and receipt["verified_after_save"])
        self.assertEqual("saved", self.work.report()["integrations"][0]["status"])
        self.assertEqual(1, self.studio.save_calls)

    async def test_moderated_note_with_failed_verify_stays_uncertain(self):
        a = await self.queue(A)
        self.studio.moderated_note = True
        original = self.studio.evaluate

        async def evaluate(sid, body, mode="Edit"):
            if sid == "main" and body == "return true" and self.studio.save_calls:
                return False
            return await original(sid, body, mode)

        self.studio.evaluate = evaluate
        with self.assertRaisesRegex(BridgeError, "Edit behavior"):
            await self.work.integrate(A, a["id"], self.studio)
        self.assertEqual("uncertain", self.work.report()["integrations"][0]["status"])

    async def test_ambiguous_save_is_not_retried_and_blocks_new_mutation(self):
        a = await self.queue(A)
        self.studio.fail_save = True
        with self.assertRaises(TimeoutError):
            await self.work.integrate(A, a["id"], self.studio)
        self.work.release(A, a["id"], "Back in Edit; inspect version history")
        b = await self.queue(B)
        with self.assertRaisesRegex(BridgeError, "reconciled"):
            await self.work.integrate(B, b["id"], self.studio)
        await self.work.reconcile(
            B, b["id"], a["id"], self.studio, "Inspected version 444 with matching note", 444
        )
        receipt = await self.work.integrate(A, a["id"], self.studio)
        self.assertEqual(444, receipt["version"])
        self.assertEqual(1, self.studio.save_calls)

    async def test_proxy_guards_target_turn_and_private_save(self):
        a = await self.queue(A)
        for name, sid, agent in [
            ("save_place", "main", A),
            ("execute_luau", "main", A),
            ("save_place", A, A),
            ("screen_capture", "main", B),
            ("screen_capture", "stale", A),
        ]:
            with self.subTest(name=name, sid=sid), self.assertRaises(BridgeError):
                await authorize_target(self.work, self.studio, name, {"studio_id": sid}, agent, a["id"])
        self.assertTrue(
            await authorize_target(
                self.work, self.studio, "screen_capture", {"studio_id": "main"}, A, a["id"]
            )
        )
        with self.assertRaises(BridgeError):
            await authorize_target(self.work, self.studio, "execute_luau", {"studio_id": A}, B, None)
        await authorize_target(self.work, self.studio, "execute_luau", {"studio_id": A}, A, None)

    async def test_mcp_tools_and_file_claims(self):
        server = create_server(self.work)
        names = {tool.name for tool in await server.list_tools()}
        self.assertTrue(
            {"begin_task", "open_private_test", "wait_for_turn", "integrate_cloud_change", "bridge_report"}
            <= names
        )
        a = self.work.begin(A, "Codex", A, ["src/shop.luau"], True)
        b = self.work.begin(B, "Codex", B, ["src/shop.luau"], True)
        self.assertEqual("held", a["files"]["status"])
        self.assertEqual("queued", b["files"]["status"])
        self.assertEqual(
            a["files"]["id"], self.work.begin(A, "Codex", A, ["src/shop.luau"], True)["files"]["id"]
        )

    def test_begin_handoffs_are_recent_full_and_capped_with_a_count(self):
        sender = "claude-bridge-sender"
        self.store.dispatch("register", {"agent": sender, "provider": "Claude", "task": "send"})
        send = lambda text, to="all": self.store.dispatch(
            "send", {"agent": sender, "to": to, "channel": "general", "text": text}
        )["message"]["id"]
        old = send("stale broadcast")
        with closing(self.store._connect()) as db, db:
            db.execute("UPDATE messages SET created_at=created_at-90000 WHERE id=?", (old,))
        for i in range(10):
            send(f"recent {i}")
        send("x" * 1000)
        self.store.dispatch("register", {"agent": A, "provider": "Codex", "task": A})
        direct = send("for you", to=A)

        first = self.work.begin(A, "Codex", A, [], True)
        texts = [m["text"] for m in first["handoffs"]]
        self.assertEqual("for you", texts[0])  # unacknowledged direct message, in full
        broadcasts = texts[1:]
        self.assertEqual(8, len(broadcasts))
        self.assertNotIn("stale broadcast", broadcasts)
        self.assertEqual("x" * 1000, broadcasts[0])  # never shortened
        note = first["handoffs_note"]
        self.assertIn("3 more broadcasts from the last 24 h", note)
        self.assertIn("1 broadcasts older than 24 h", note)

        # A repeat call shows the same recent broadcasts again; an acknowledged direct message drops out.
        self.store.dispatch("ack", {"agent": A, "message_id": direct})
        again = self.work.begin(A, "Codex", A, [], True)
        self.assertEqual(broadcasts, [m["text"] for m in again["handoffs"]])

    def test_snapshot_includes_untracked_sources_and_excludes_unmapped_files(self):
        (self.root / "src").mkdir()
        project = self.root / "default.project.json"
        project.write_text(json.dumps({"tree": {"$path": "src"}}))
        (self.root / "src" / "Untracked.luau").write_text("return true")
        dest = self.root / "isolated"
        self.assertEqual(dest / project.name, snapshot_sources(self.root, project, dest))
        (self.root / "src" / "Untracked.luau").write_text("return false")
        self.assertEqual("return true", (dest / "src" / "Untracked.luau").read_text())
        self.assertFalse((dest / "db").exists())

    async def test_failed_private_check_never_queues_and_cancellation_requires_cleanup(self):
        self.studio.edit_ok = False
        with self.assertRaisesRegex(BridgeError, "Edit behavior"):
            await self.queue(A)
        self.assertEqual([], self.store.snapshot()["requests"])
        with self.assertRaisesRegex(BridgeError, "Close"):
            self.work.finish(A, "cancelled", "Owner ended task")
        self.work.private.update(A, state="closed")
        self.assertEqual("cancelled", self.work.finish(A, "cancelled", "Owner ended task")["outcome"])
        self.assertEqual(0, self.work.report()["completed_with_save_and_cleanup"])

    async def test_shared_pass_is_idempotent_and_cancellable(self):
        a = await self.work.shared_pass(A, "capture", 0)
        b = await self.work.shared_pass(B, "recovery", 0)
        self.assertEqual(b["id"], (await self.work.shared_pass(B, "recovery", 0))["id"])
        self.assertEqual("queued", b["status"])
        self.assertEqual("cancelled", self.work.release(B, b["id"], "Using private copy")["status"])
        self.assertEqual("released", self.work.release(A, a["id"], "Edit")["status"])

    async def manual_pass(self):
        rid = (await self.work.shared_pass(A, "Manual cloud integration", 0))["id"]
        self.work.release(A, rid, f"Saved place {MAIN_PLACE} v425. Shop checked in Play.")
        return rid

    @patch("agent_bridge.workflows.MAIN_PLACE", MAIN_PLACE)
    async def test_manual_save_is_idempotent_scoped_and_requires_cleanup(self):
        rid = await self.manual_pass()
        for agent, place, version in [(B, MAIN_PLACE, 425), (A, 999, 425), (A, MAIN_PLACE, 42)]:
            with self.assertRaises(BridgeError):
                self.work.record_manual_save(agent, rid, place, version, "Checked history and shop")
        server = create_server(self.work)
        args = dict(agent=A, request_id=rid, place_id=MAIN_PLACE, saved_version=425,
                    verification="Checked history and shop")
        first = await server.call_tool("record_manual_cloud_save", args)
        self.assertEqual(first, await server.call_tool("record_manual_cloud_save", args))
        with self.assertRaisesRegex(BridgeError, "Close"):
            self.work.finish(A)
        self.work.private.update(A, state="closed")
        self.assertTrue(self.work.finish(A)["done"])
        self.assertEqual(1, self.work.report()["completed_with_save_and_cleanup"])
        self.assertEqual(0, self.studio.save_calls)

    @patch("agent_bridge.workflows.MAIN_PLACE", MAIN_PLACE)
    async def test_blocked_manual_save_repaired_from_original_handoff(self):
        rid = await self.manual_pass()
        self.work.private.update(A, state="closed")
        self.work.finish(A, "blocked", "Could not record the manual save")
        with self.assertRaisesRegex(BridgeError, "sole blocker"):
            self.work.record_manual_save(B, rid, MAIN_PLACE, 425, "Checked original save receipt")
        receipt = self.work.record_manual_save(
            B, rid, MAIN_PLACE, 425, "Checked original save receipt", complete_blocked=True
        )
        self.assertEqual((A, B, "manual"), (receipt["owner"], receipt["confirmed_by"], receipt["method"]))
        self.assertEqual("done", self.work.finish(A)["outcome"])
        self.assertEqual(0, self.work.report()["first_pass_attempted"])
        self.assertEqual(0, self.work.report()["integration_wait"]["acquired"])

    async def test_cleanup_already_closed_works_offline(self):
        self.work.private.update(A, state="closed")
        with patch("bridge_mcp.connect", side_effect=AssertionError("Should not start Studio")):
            result = await create_server(self.work).call_tool("close_private_test", {"agent": A})
        self.assertEqual({"closed": True}, json.loads(result[0].text))

    @patch("agent_bridge.workflows.MAIN_PLACE", MAIN_PLACE)
    async def test_manual_save_cannot_replace_automatic_integration_or_missing_evidence(self):
        rid = (await self.queue(A))["id"]
        self.work.release(A, rid, f"Observed place {MAIN_PLACE} v425")
        with self.assertRaisesRegex(BridgeError, "different integration"):
            self.work.record_manual_save(A, rid, MAIN_PLACE, 425, "Read version")
        rid = (await self.work.shared_pass(A, "Inspect Studio", 0))["id"]
        self.work.release(A, rid, "Back in Edit")
        with self.assertRaisesRegex(BridgeError, "handoff"):
            self.work.record_manual_save(A, rid, MAIN_PLACE, 425, "Read version")

    async def test_source_file_is_frozen_before_integrating(self):
        module = self.root / "Shop.luau"
        module.write_text("tested", encoding="utf-8")
        payload = self.plan.model_dump()
        payload["targets"][0]["after"] = {"tree": "checkout", "file": "Shop.luau"}
        plan = Plan.model_validate(payload)
        claim = await self.work.queue(A, plan, self.studio, 0)
        module.write_text("unreviewed", encoding="utf-8")
        with self.store._transaction() as db:
            frozen = db.execute(
                "SELECT plan FROM integrations WHERE request_id=?", (claim["id"],)
            ).fetchone()[0]
        self.assertEqual("tested", json.loads(frozen)["targets"][0]["after"])
        with self.assertRaisesRegex(BridgeError, "different plan"):
            await self.work.queue(A, plan, self.studio, 0)
