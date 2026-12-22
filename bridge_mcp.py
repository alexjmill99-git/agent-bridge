# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0", "psutil==7.2.2", "filelock==3.32.7"]
# ///
"""Project-local stdio tools for Claude, Codex, and the bridge workflow CLI."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from mcp.server.fastmcp import FastMCP
from pydantic import Field
from typing import Annotated, Literal

from bridge import ROOT, STATE_DIR
from agent_bridge import pc_switch
from agent_bridge.store import Store
from agent_bridge.project_settings import PROJECT_NAME
from agent_bridge.studio_client import MAIN_PLACE, connect
from agent_bridge.workflows import Plan, Workflow

Wait = Annotated[int, Field(ge=0, le=60)]
Agent = Annotated[str, Field(pattern=r"^(?:gpt|claude)-[a-z0-9_.-]{1,74}$")]


def create_server(work):
    mcp = FastMCP(
        f"{PROJECT_NAME} Agent Bridge",
        instructions=(
            "Begin with your unique agent ID. Use open_private_test without a Studio turn. "
            "Prepare and verify changes privately, then request a cloud turn, integrate, release, "
            "close the private session without saving, and finish the task."
        ),
    )

    @mcp.tool()
    def begin_task(
        agent: Agent,
        provider: Literal["Codex", "GPT", "Claude"],
        task: str,
        files: list[str],
        game_change: bool = True,
    ) -> dict:
        """Register/resume a task, show relevant handoffs, request and acquire available file claims."""
        return {**work.begin(agent, provider, task, files, game_change), **pc_switch.notice()}

    @mcp.tool()
    async def open_private_test(
        agent: Agent,
        prepared_file: str | None = None,
        source_root: str | None = None,
        project: str = "default.project.json",
        live_sync: bool = False,
        wait_seconds: Wait = 35,
    ) -> dict:
        """Open/reuse your isolated local Studio without a shared turn. Optional private Rojo source and port."""
        work.require_task(agent)
        async with connect() as studio:
            return await work.private.open(
                agent, studio, prepared_file, source_root, project, live_sync, wait_seconds
            )

    @mcp.tool()
    async def close_private_test(agent: Agent) -> dict:
        """Stop your private Play, discard and verify closure of your owned window and Rojo server."""
        work.require_task(agent)
        with work.private.lock(agent):
            record = work.private.record(agent)
            if not record or record["state"] == "closed":
                return {"closed": True}
        async with connect() as studio:
            return await work.private.finish(agent, studio)

    @mcp.tool()
    async def request_cloud_turn(agent: Agent, plan: Plan, wait_seconds: Wait = 0) -> dict:
        """Privately verify the desired objects and behavior, freeze this plan, then join the existing FIFO."""
        if MAIN_PLACE is None:
            raise ValueError("Set place_id in the game checkout's agent-bridge.json before queueing a cloud change")
        async with connect() as studio:
            result = await work.queue(agent, plan, studio, wait_seconds)
        return {"target_place": MAIN_PLACE, **result}

    @mcp.tool()
    async def request_studio_pass(agent: Agent, purpose: str, wait_seconds: Wait = 0) -> dict:
        """Get a short shared turn for cloud captures, shared desktop input or recovery. Private launches skip this queue."""
        return {**await work.shared_pass(agent, purpose, wait_seconds), **pc_switch.notice()}

    @mcp.tool()
    async def wait_for_turn(agent: Agent, request_id: int, wait_seconds: Wait = 45) -> dict:
        """Wait for and acquire your existing file or Studio request. Repeat on queued without re-enqueuing."""
        return await work.wait(agent, request_id, wait_seconds)

    @mcp.tool()
    async def integrate_cloud_change(agent: Agent, request_id: int) -> dict:
        """Under your held turn, verify baseline, apply scoped edits, check behavior and save with a task note."""
        async with connect() as studio:
            return await work.integrate(agent, request_id, studio)

    @mcp.tool()
    def release_cloud_turn(agent: Agent, request_id: int, note: str) -> dict:
        """Release a held cloud turn or cancel a queued one, preserving file claims and the handoff note."""
        return work.release(agent, request_id, note)

    @mcp.tool()
    def record_manual_cloud_save(
        agent: Agent,
        request_id: int,
        place_id: int,
        saved_version: Annotated[int, Field(gt=0)],
        verification: str,
        complete_blocked: bool = False,
    ) -> dict:
        """Attach an observed manual cloud save and behavior check to the original release handoff.

        Use the released pass ID. Its note must include the main place ID and v<number>.
        Set complete_blocked only if the missing receipt was the sole outstanding issue.
        Recording this receipt works offline and never repeats the save.
        """
        return work.record_manual_save(
            agent, request_id, place_id, saved_version, verification, complete_blocked
        )

    @mcp.tool()
    async def reconcile_cloud_change(
        agent: Agent,
        held_request_id: int,
        operation_id: int,
        observation: str,
        saved_version: int | None = None,
    ) -> dict:
        """After inspecting Edit mode and history, record the outcome of an interrupted operation. Never repeats a save."""
        async with connect() as studio:
            return await work.reconcile(
                agent, held_request_id, operation_id, studio, observation, saved_version
            )

    @mcp.tool()
    def finish_task(
        agent: Agent, outcome: Literal["done", "blocked", "cancelled"] = "done", note: str = ""
    ) -> dict:
        """Complete the task after verified cloud integration for game changes and private-window cleanup."""
        return work.finish(agent, outcome, note)

    @mcp.tool()
    def bridge_report(hours: Annotated[float, Field(gt=0, le=8760)] = 24) -> dict:
        """Show queue wait median/p95, private launch requests, first-pass results, saves and verified cleanup."""
        return work.report(hours)

    return mcp


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--state-dir", type=Path, default=STATE_DIR)
    args.add_argument("--call", help="Call one workflow with a JSON object on stdin")
    args.add_argument("--studio-proxy", action="store_true")
    opts = args.parse_args()
    work = Workflow(Store(opts.state_dir / "bridge.sqlite3", project_root=ROOT))
    if opts.studio_proxy:
        from agent_bridge.studio_client import run_proxy

        asyncio.run(run_proxy(work))
        return
    server = create_server(work)
    if opts.call:
        try:
            result = asyncio.run(server.call_tool(opts.call, json.load(sys.stdin.buffer)))
            if isinstance(result, tuple):
                result = result[1]
            if isinstance(result, list) and len(result) == 1 and result[0].type == "text":
                result = json.loads(result[0].text)
            print(json.dumps(result, indent=2))
        except Exception as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            raise SystemExit(1)
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
