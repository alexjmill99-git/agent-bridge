"""Integration tests for local coordination with isolated temporary state."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from agent_bridge.store import BridgeError, Store


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.test_root = Path(tempfile.gettempdir()).resolve()
        self.temporary = tempfile.TemporaryDirectory(prefix="case-", dir=self.test_root)
        self.project = Path(self.temporary.name) / "project"
        self.project.mkdir()
        self.db = Path(self.temporary.name) / "bridge.sqlite3"
        self.store = Store(self.db, project_root=self.project)

    def tearDown(self):
        self.assertTrue(Path(self.temporary.name).resolve().is_relative_to(self.test_root))
        self.temporary.cleanup()

    def action(self, action, **payload):
        result = self.store.dispatch(action, payload)
        self.assertTrue(result["ok"])
        return result

    def request(self, agent, *resources, purpose="bounded test", ttl_seconds=60):
        return self.action("request", agent=agent, resources=list(resources),
                           purpose=purpose, ttl_seconds=ttl_seconds)["request"]

    def acquire(self, request, agent=None):
        return self.action("acquire", agent=agent or request["agent"],
                           request_id=request["id"])["request"]

    def release(self, request, agent=None):
        return self.action("release", agent=agent or request["agent"],
                           request_id=request["id"], note="bounded operation finished")["request"]

    def find_request(self, request_id):
        return next(r for r in self.store.snapshot()["requests"] if r["id"] == request_id)

    def assert_error(self, status, action, **payload):
        with self.assertRaises(BridgeError) as caught:
            self.store.dispatch(action, payload)
        self.assertEqual(status, caught.exception.status)
        return str(caught.exception)

    def expire(self, request):
        with closing(sqlite3.connect(self.db)) as db:
            with db:
                db.execute("UPDATE requests SET lease_until=? WHERE id=?", (time.time() - 120, request["id"]))


class CliTests(StoreCase):
    def test_cli_creates_state_and_reserves_studio_across_processes(self):
        script = Path(__file__).resolve().parents[1] / "bridge.py"
        state_dir = self.project / "state"

        def run(*arguments):
            result = subprocess.run(
                [sys.executable, "-B", str(script), "--state-dir", str(state_dir), *arguments],
                cwd=self.project, capture_output=True, text=True, check=True,
            )
            return json.loads(result.stdout)

        self.assertEqual([], run("status")["claims_and_queue"])
        self.assertTrue((state_dir / "bridge.sqlite3").is_file())
        request = run("request", "--agent", "playtester", "--resource", "studio:control",
                      "--purpose", "Verify startup")["request"]
        claim_args = ("--agent", "playtester", "--request", str(request["id"]))
        self.assertEqual("held", run("acquire", *claim_args)["request"]["status"])
        self.assertEqual("released", run("release", *claim_args)["request"]["status"])
        self.assertEqual([], run("status")["claims_and_queue"])


class ClaimTests(StoreCase):
    def test_concurrent_claim_has_only_one_holder(self):
        requests = [self.request(f"agent-{n}", "studio:control") for n in range(12)]
        barrier = threading.Barrier(len(requests))

        def attempt(request):
            barrier.wait(timeout=10)
            try:
                return self.store.dispatch("acquire", {"agent": request["agent"], "request_id": request["id"]})["request"]["id"]
            except BridgeError as error:
                self.assertEqual(409, error.status)
                return None

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            winners = [result for result in pool.map(attempt, requests) if result is not None]
        self.assertEqual([requests[0]["id"]], winners)
        self.assertEqual(1, sum(r["status"] == "held" for r in self.store.snapshot()["requests"]))

    def test_disjoint_files_proceed_while_studio_is_busy(self):
        studio = self.acquire(self.request("gpt-native", "studio:control"))
        waiter = self.request("claude-native", "studio:control")
        first = self.acquire(self.request("gpt-art", "file:assets/new-icons"))
        second = self.acquire(self.request("claude-code", "file:src/server/Managers/NewFeature.luau"))
        self.assertEqual("held", first["status"])
        self.assertEqual("held", second["status"])
        self.assertEqual("held", self.find_request(studio["id"])["status"])
        self.assertFalse(self.find_request(waiter["id"])["can_acquire"])

    def test_case_and_slash_normalization_prevents_duplicate_file_holders(self):
        self.acquire(self.request("gpt", "file:src/client/UI/Panel.luau"))
        queued = self.request("claude", "file:SRC\\CLIENT\\ui\\PANEL.LUAU")
        self.assert_error(409, "acquire", agent="claude", request_id=queued["id"])

    def test_directory_scope_blocks_descendants_but_not_sibling_prefix(self):
        self.acquire(self.request("gpt", "file:src/client/UI"))
        descendant = self.request("claude", "file:src/client/UI/Shop/View.luau")
        self.assert_error(409, "acquire", agent="claude", request_id=descendant["id"])
        sibling = self.acquire(self.request("other", "file:src/client/UI2/View.luau"))
        self.assertEqual("held", sibling["status"])

    def test_parent_directory_claim_conflicts_with_held_descendant(self):
        self.acquire(self.request("gpt", "file:src/client/UI/Shop.luau"))
        parent = self.request("claude", "file:src/client")
        self.assert_error(409, "acquire", agent="claude", request_id=parent["id"])

    def test_fifo_overlapping_queue_and_disjoint_bypass(self):
        held = self.acquire(self.request("holder", "file:src/client"))
        earlier = self.request("earlier", "file:src")
        later = self.request("later", "file:src/server")
        # A younger request cannot jump a queued overlapping predecessor.
        self.assert_error(409, "acquire", agent="later", request_id=later["id"])
        bypass = self.acquire(self.request("independent", "file:assets/icons"))
        self.assertEqual("held", bypass["status"])
        self.release(held)
        self.acquire(earlier)
        self.assert_error(409, "acquire", agent="later", request_id=later["id"])
        self.release(earlier)
        self.assertEqual("held", self.acquire(later)["status"])

    def test_multiple_resources_are_acquired_atomically(self):
        studio = self.acquire(self.request("native", "studio:control"))
        combined = self.request("integrator", "file:src/shared/Config.luau", "studio:control")
        self.assert_error(409, "acquire", agent="integrator", request_id=combined["id"])
        self.assertEqual("queued", self.find_request(combined["id"])["status"])
        self.release(studio)
        held = self.acquire(combined)
        self.assertEqual("held", held["status"])
        self.assertEqual(2, len(held["resources"]))

    def test_cancel_waiter_unblocks_following_request(self):
        first = self.request("first", "file:src/client")
        second = self.request("second", "file:src/client/A.luau")
        self.assert_error(409, "acquire", agent="second", request_id=second["id"])
        self.action("cancel", agent="first", request_id=first["id"])
        self.assertEqual("cancelled", self.find_request(first["id"])["status"])
        self.assertEqual("held", self.acquire(second)["status"])

    def test_release_is_owner_checked_and_idempotent_acquire_is_safe(self):
        held = self.acquire(self.request("holder", "studio:control"))
        self.assertEqual(held["id"], self.acquire(held)["id"])
        with self.assertRaises(BridgeError):
            self.release(held, agent="intruder")
        self.assertEqual("held", self.find_request(held["id"])["status"])
        self.assertEqual("released", self.release(held)["status"])
        next_request = self.request("next", "studio:control")
        self.assertEqual("held", self.acquire(next_request)["status"])

    def test_expired_claim_releases_itself_and_unblocks_the_queue(self):
        held = self.acquire(self.request("away", "studio:control"))
        waiting = self.request("next", "studio:control")
        self.expire(held)
        self.assertEqual("expired", self.find_request(held["id"])["status"])
        self.assertTrue(self.find_request(waiting["id"])["can_acquire"])
        self.assert_error(409, "renew", agent="away", request_id=held["id"], ttl_seconds=60)
        self.assertEqual("expired", self.release(held)["status"])  # late release is harmless
        self.assertEqual("held", self.acquire(waiting)["status"])

    def test_holder_activity_keeps_a_file_claim_but_cannot_revive_an_expired_one(self):
        held = self.acquire(self.request("busy", "file:src/startup.luau"))
        with closing(sqlite3.connect(self.db)) as db:
            with db:
                db.execute("UPDATE requests SET lease_until=? WHERE id=?", (time.time() + 5, held["id"]))
        self.action("heartbeat", agent="busy", status="working", task="still testing")
        self.assertGreater(self.find_request(held["id"])["lease_until"], time.time() + 50)
        self.action("send", agent="busy", to="all", channel="studio", text="Still in Play")
        self.assertEqual("held", self.find_request(held["id"])["status"])
        self.expire(held)
        self.action("heartbeat", agent="busy", task="back after the lease ran out")
        self.assertEqual("expired", self.find_request(held["id"])["status"])

    def test_studio_has_a_fixed_turn_and_requeues_behind_waiters(self):
        held = self.acquire(self.request("busy", "studio:control", ttl_seconds=1800))
        deadline = held["lease_until"]
        self.assertEqual(180, deadline - held["updated_at"])
        waiter = self.request("next", "studio:control")
        self.action("heartbeat", agent="busy", status="working")
        self.action("send", agent="busy", text="Reviewing captures")
        self.assertEqual(deadline, self.acquire(held)["lease_until"])
        self.assert_error(409, "renew", agent="busy", request_id=held["id"])
        # An older desktop process can still send its original blanket keepalive.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE requests SET lease_until=lease_until+900 WHERE id=?", (held["id"],))
        self.assertEqual(deadline, self.find_request(held["id"])["lease_until"])
        self.release(held)
        later = self.request("busy", "studio:control")
        self.assertFalse(later["can_acquire"])
        self.assertEqual("held", self.acquire(waiter)["status"])

    def test_reading_the_inbox_proves_presence_but_does_not_extend_a_claim(self):
        held = self.acquire(self.request("reader", "studio:control"))
        with closing(sqlite3.connect(self.db)) as db:
            with db:
                db.execute("UPDATE agents SET last_seen=? WHERE agent='reader'", (time.time() - 500,))
        before = self.find_request(held["id"])["lease_until"]
        self.store.events(0, "reader")
        agent = next(a for a in self.store.snapshot()["agents"] if a["agent"] == "reader")
        self.assertGreater(agent["last_seen"], time.time() - 5)
        self.assertEqual(before, self.find_request(held["id"])["lease_until"])

    def test_idle_offline_or_done_agent_cannot_hold_or_wait(self):
        for status in ("idle", "offline", "done"):
            with self.subTest(status=status):
                agent = f"worker-{status}"
                held = self.acquire(self.request(agent, f"file:src/{status}/held.luau"))
                queued = self.request(agent, "file:src/blocked.luau")
                self.action("heartbeat", agent=agent, status=status)
                self.assertEqual("released", self.find_request(held["id"])["status"])
                self.assertEqual("cancelled", self.find_request(queued["id"])["status"])

    def test_idle_agent_already_holding_is_swept_on_any_transaction(self):
        held = self.acquire(self.request("napper", "studio:control"))
        with closing(sqlite3.connect(self.db)) as db:
            with db:
                db.execute("UPDATE agents SET status='idle' WHERE agent='napper'")
        self.assertEqual("released", self.find_request(held["id"])["status"])
        self.assertEqual("held", self.acquire(self.request("next", "studio:control"))["status"])

    def test_requesting_or_acquiring_marks_an_idle_agent_working(self):
        self.action("register", agent="returner", provider="Claude", task="earlier work")
        self.action("heartbeat", agent="returner", status="idle")
        held = self.acquire(self.request("returner", "studio:control"))
        self.assertEqual("held", self.find_request(held["id"])["status"])
        agent = next(a for a in self.store.snapshot()["agents"] if a["agent"] == "returner")
        self.assertEqual("working", agent["status"])

    def test_marking_the_last_open_task_done_releases_everything(self):
        first = self.action("task", agent="finisher", title="Part one", status="working")["task"]
        second = self.action("task", agent="finisher", title="Part two", status="working")["task"]
        held = self.acquire(self.request("finisher", "studio:control"))
        queued = self.request("finisher", "file:src/client/Late.luau")
        self.action("task", agent="finisher", task_id=first["id"], title="Part one", status="done")
        self.assertEqual("held", self.find_request(held["id"])["status"])
        self.action("task", agent="finisher", task_id=second["id"], title="Part two", status="done")
        self.assertEqual("released", self.find_request(held["id"])["status"])
        self.assertEqual("cancelled", self.find_request(queued["id"])["status"])

    def test_silent_waiter_loses_its_place_in_the_queue(self):
        held = self.acquire(self.request("holder", "studio:control"))
        silent = self.request("silent", "studio:control", ttl_seconds=60)
        reader = self.request("reader", "studio:control", ttl_seconds=60)
        with closing(sqlite3.connect(self.db)) as db:
            with db:
                db.execute("UPDATE agents SET last_seen=? WHERE agent IN ('silent','reader')", (time.time() - 120,))
        self.store.events(0, "reader")  # the reader is still polling its inbox
        self.assertEqual("cancelled", self.find_request(silent["id"])["status"])
        self.assertEqual("queued", self.find_request(reader["id"])["status"])
        self.release(held)
        self.assertEqual("held", self.acquire(reader)["status"])

    def test_persistence_keeps_claims_and_queue_order_on_restart(self):
        held = self.acquire(self.request("first", "studio:control"))
        waiting = self.request("second", "studio:control")
        self.store = Store(self.db, project_root=self.project)
        self.assertEqual("held", self.find_request(held["id"])["status"])
        self.assert_error(409, "acquire", agent="second", request_id=waiting["id"])
        self.release(held)
        self.assertEqual("held", self.acquire(waiting)["status"])

    def test_renewal_requires_holder_and_updates_lease(self):
        held = self.acquire(self.request("holder", "file:src/shared/Config.luau"))
        with self.assertRaises(BridgeError):
            self.action("renew", agent="other", request_id=held["id"], ttl_seconds=180)
        renewed = self.action("renew", agent="holder", request_id=held["id"], ttl_seconds=180)["request"]
        self.assertGreater(renewed["lease_until"], held["lease_until"] + 100)

    def test_owner_can_end_any_claim_with_a_note(self):
        held = self.acquire(self.request("lost-worker", "studio:control"))
        self.assert_error(403, "resolve", agent="other-agent", request_id=held["id"], note="Checked")
        self.assert_error(400, "resolve", agent="owner", request_id=held["id"], note="")
        resolved = self.action("resolve", agent="owner", request_id=held["id"],
                               note="Owner ended the turn; Studio checked")["request"]
        self.assertEqual("released", resolved["status"])
        self.assert_error(409, "resolve", agent="owner", request_id=held["id"], note="Again")
        self.assertEqual("held", self.acquire(self.request("next", "studio:control"))["status"])

    def test_owner_can_clear_abandoned_queue_without_claiming_it(self):
        abandoned = self.request("lost-worker", "file:src/client")
        waiting = self.request("next", "file:src/client/New.luau")
        self.action("resolve", agent="owner", request_id=abandoned["id"], note="Original agent stopped")
        self.assertEqual("cancelled", self.find_request(abandoned["id"])["status"])
        self.assertEqual("held", self.acquire(waiting)["status"])


class MessagingTests(StoreCase):
    def test_unaddressed_agent_cannot_acknowledge_a_direct_message(self):
        sent = self.action("send", agent="gpt", to="claude", channel="handoffs", text="Please review Config.")["message"]
        self.assert_error(403, "ack", agent="stranger", message_id=sent["id"])
        self.assertFalse(self.store.events(agent="claude")[0]["acks"])

    def test_directed_messages_are_visible_and_acknowledged_explicitly(self):
        sent = self.action("send", agent="gpt", to="claude", channel="handoffs", text="Config ready to trade.")["message"]
        self.action("send", agent="gpt", to="someone-else", channel="handoffs", text="Unrelated direct message.")
        broadcast = self.action("send", agent="gpt", to="all", channel="handoffs", text="Studio released.")["message"]
        messages = self.store.events(agent="claude", channel="handoffs")
        self.assertEqual([sent["id"], broadcast["id"]], [m["id"] for m in messages])
        self.assertEqual(messages, self.store.events(agent="claude", channel="handoffs"), "Reading must not implicitly acknowledge messages")
        self.action("ack", agent="claude", message_id=sent["id"])
        self.action("ack", agent="claude", message_id=sent["id"])
        self.store = Store(self.db, project_root=self.project)
        persisted = next(m for m in self.store.events(agent="claude") if m["id"] == sent["id"])
        self.assertTrue(persisted["acks"])
        self.assertEqual(1, len(persisted["acks"]))

    def test_message_cursor_and_channel_filter_are_independent(self):
        first = self.action("send", agent="a", to="all", channel="studio", text="First.")["message"]
        second = self.action("send", agent="b", to="all", channel="source", text="Second.")["message"]
        self.assertEqual([second["id"]], [m["id"] for m in self.store.events(after=first["id"])])
        self.assertEqual([first["id"]], [m["id"] for m in self.store.events(channel="studio")])

    def test_reply_keeps_reference_to_message(self):
        initial = self.action("send", agent="a", to="b", channel="handoffs", text="May I take Config?")["message"]
        reply = self.action("send", agent="b", to="a", channel="handoffs", text="Released.", reply_to=initial["id"])["message"]
        self.assertEqual(initial["id"], reply["reply_to"])


class ValidationTests(StoreCase):
    def test_rejects_empty_or_escaping_file_scopes(self):
        for resource in ("file:", "file:../outside", "file:src/../../outside", "file:/absolute", "file:C:\\outside", "file:src/../outside"):
            with self.subTest(resource=resource):
                self.assert_error(400, "request", agent="a", resources=[resource], purpose="bad scope", ttl_seconds=60)

    def test_rejects_bad_ttls_and_identifiers(self):
        for ttl in (0, 59, 1801, -1, "tomorrow", None, True):
            with self.subTest(ttl=ttl):
                self.assert_error(400, "request", agent="a", resources=["studio:control"], purpose="test", ttl_seconds=ttl)
        for request_id in (0, -1, None, "abc", True):
            with self.subTest(request_id=request_id):
                self.assert_error(400, "acquire", agent="a", request_id=request_id)

    def test_rejects_invalid_message_and_request_shapes(self):
        cases = [
            ("request", {"agent": "a", "resources": [], "purpose": "none"}),
            ("request", {"agent": "a", "resources": "studio:control", "purpose": "bad type"}),
            ("request", {"agent": "a", "resources": [None], "purpose": "bad type"}),
            ("send", {"agent": "a", "to": "all", "channel": "general", "text": ""}),
            ("send", {"agent": "a", "to": "all", "channel": "general", "text": ["wrong"]}),
            ("send", {"agent": [], "to": "all", "channel": "general", "text": "bad agent"}),
        ]
        for action, payload in cases:
            with self.subTest(action=action, payload=payload):
                self.assert_error(400, action, **payload)


if __name__ == "__main__":
    unittest.main(verbosity=2)
