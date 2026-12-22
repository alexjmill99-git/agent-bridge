# Technical reference

Setup, commands and behavior details for Agent Bridge. For what it is and why it exists, start with the [README](../README.md).

- [Installation](#installation)
- [Local coordination](#local-coordination)
- [Agent workflow](#agent-workflow)
- [Studio turns](#studio-turns)
- [Desktop window](#desktop-window)
- [Code layout](#code-layout)
- [Background Studio windows](#background-studio-windows)
- ["I'm using the PC" switch](#im-using-the-pc-switch)
- [Tests](#tests)

## Installation

Clone this repository for standalone use, or pin it inside a game checkout:

```powershell
git submodule add https://github.com/alexjmill99-git/agent-bridge.git tools/agent_bridge
```

For a fresh clone of a game that pins Agent Bridge, run `git submodule update --init --recursive`. The CLI and desktop use Python 3.10+ with Tk. Studio workflows use Windows, Roblox Studio with MCP enabled, Rojo on PATH, and `uv` with Python 3.11+. The MCP script declares its pinned dependencies.

The commands below use a shell in the standalone tool directory. Set `AGENT_BRIDGE_PROJECT_ROOT` to the absolute path of the game checkout when running the tool against a different directory. Installed at `tools/agent_bridge`, it automatically uses the enclosing game checkout. The CLI, desktop and both MCP clients must resolve the same project root. Their shared state lives under `.tmp/agent-bridge` in that root.

For cloud integration, create `agent-bridge.json` in the **game checkout**. Supply the real numeric place ID and a scratch directory. The local coordination queue works without this file.

```json
{
  "project_name": "My Roblox Game",
  "place_id": 123456789,
  "scratch_dir": "C:/Scratch/MyGame"
}
```

For Claude Code, register `AgentBridge` with command `uv` and arguments `["run", "--script", "tools/agent_bridge/bridge_mcp.py"]`. Register `Roblox_Studio` with the same command and append `--studio-proxy`. Use these same commands in the project's Codex MCP configuration. For a standalone installation, use the absolute path to `bridge_mcp.py` and set the project root for both processes.

## Local coordination

Double-click **Start Agent Bridge.vbs** or run `python bridge.py launch` to open the queue on the desktop. Its authenticated loopback service uses `127.0.0.1:47322`. The normal CLI talks directly to the local database and also works when the desktop is closed.

When the desktop service is running, add `--transport http` before the command to use it. The client checks the service identity and checkout before sending a request. Both transports read and change the same queue.

```powershell
python bridge.py --transport http status
```

```powershell
python bridge.py status
python bridge.py register --agent ui-editor --provider Codex --task "Check the client startup"
$claim = python bridge.py request --agent ui-editor --resource file:src/client --purpose "Edit the client startup" | ConvertFrom-Json
python bridge.py acquire --agent ui-editor --request $claim.request.id
```

Begin work once `acquire` reports `held`. Directory claims cover descendants. Repeat `--resource` for related files and request shared Studio control separately. Overlapping requests run in queue order. File claims default to five minutes and can be renewed.

```powershell
python bridge.py renew --agent ui-editor --request $claim.request.id
python bridge.py release --agent ui-editor --request $claim.request.id
python bridge.py send --agent ui-editor --to all --text "Client startup is ready for a playtest."
python bridge.py inbox --agent ui-editor
python bridge.py heartbeat --agent ui-editor --status done
```

All participants use the same checkout and choose unique agent IDs. The tool records cooperative reservations. File editing and Studio playtests are separate actions.

## Agent workflow

Claude Code and Codex load two project-local MCP servers. **AgentBridge** coordinates work. **Roblox_Studio** forwards native tools and checks the target on shared commands. Both use this checkout's SQLite queue and run with the desktop closed. The launcher uses `uv`, Python 3.11 or newer and pinned dependencies in `bridge_mcp.py`. Start clients in this project. Reconnect project MCP servers in sessions that started before installation. An already-running native connection can keep its old behavior until reloaded.

1. Call `begin_task(agent, provider, task, files, game_change)`. Use a unique ID for each work item, read the returned handoffs and wait for the file claim to be held. Handoffs are your unacknowledged direct messages plus the newest 8 studio, general or coordination broadcasts from the last 24 hours, in full. `handoffs_note` counts any broadcasts left out, and `python bridge.py inbox --agent <id> --after <id - 1>` shows them. Pass `game_change=false` for research or tooling. Use the existing CLI to renew file claims during long editing sessions.
2. Call `open_private_test`. It builds a fixed place from the current Rojo project graph, including untracked mapped files and packages. You can supply a prepared local place with `prepared_file`, or a ready source checkout or Git worktree with `source_root`. An optional `project` selects the project file. Each agent gets a unique scratch folder. A second call reuses the open session. If discovery is still in progress, repeat the call.
3. For live iteration, set `live_sync=true` when building from source. Connect the **private** window's Rojo plugin to the returned loopback port. Work in the returned folder's `source` directory. The private project restricts live sync to local place ID zero. The original source hashes are in `source-hashes.json`. A clean worktree needs the mapped assets and packages for that baseline. The snapshot path can include local files that have yet to be committed.
4. Use `bridge_agent` and the returned `studio_id` for private Studio commands. Transfer the tested source edits to your claimed project files. Keep the main Studio disconnected from a Rojo server that streams other agents' unfinished edits. A Roblox cloud save captures the entire current Edit session.
5. Call `request_cloud_turn` with a plan like the example below. The bridge runs its Edit check and optional Play check in the private window before enqueueing. If it returns `queued`, continue with `wait_for_turn` using the same request ID. Each wait is bounded and can be repeated. Use `request_studio_pass` for shared desktop input, captures or recovery.
6. Once held, call `integrate_cloud_change`. The bridge validates the main place and the exact baseline of every target. It applies only missing changes, reads them back, runs the checks and saves with the worker and request ID in the version note. The note carries words only, because Roblox's text filter rejected notes with digit runs: digits are dropped and the request ID is spelled in letters (0=a … 9=j, so request 606 reads `ref gag`). If Studio confirms the save and its version but still rejects the note, the bridge rereads every target and reruns the edit check on the saved place. When both match, it records the save with `notes_rejected` set, so no manual reconcile is needed. Otherwise the operation stays `uncertain`. An unrelated object change can proceed independently. A conflicting target releases the turn before applying the plan. Success records the returned version and releases the turn automatically. Calling again with the saved request ID returns its receipt.
7. Call `close_private_test` to stop private Play, discard the bridge-launched duplicate and stop its private Rojo process. It checks the window identity, PID and process start time and verifies the duplicate leaves MCP discovery. Isolated source files remain in scratch. Call `finish_task` to release file claims and mark the work done. For a blocked or cancelled task, close its duplicate first and supply `outcome` and `note`.

An example `request_cloud_turn` payload for an existing StringValue follows. Use literal source text for a script's `Source` property. The bridge compares the editor buffer and uses Studio's editor update callback for the write. For geometry, numeric properties or new children, target the existing parent and supply `read_luau`, `apply_luau` and `rollback_luau`. The reader returns a stable string describing the affected objects. The two edit bodies receive `target`, `before` and `desired`. Keep them scoped to that target. Put gameplay assertions in `play_check` with `play_context` set to `Server` or `Client`. Checks must return boolean true. [Studio script editor API](https://create.roblox.com/docs/reference/engine/classes/ScriptEditorService)

```json
{
  "agent": "gpt-shop-label",
  "plan": {
    "title": "Update shop display label",
    "targets": [{
      "path": ["Workspace", "Shop", "DisplayLabel"],
      "property": "Value",
      "before": "Starter Items",
      "after": "Featured Items"
    }],
    "edit_check": "return workspace.Shop.DisplayLabel.Value == 'Featured Items'",
    "play_check": "return workspace.Shop.DisplayLabel.Value == 'Featured Items'",
    "play_context": "Server"
  }
}
```

For large scripts, either value can be a UTF-8 file reference such as `{"tree":"private","file":"src/client/Shop.luau"}` or `{"tree":"checkout","file":"src/client/Shop.luau"}`. Capture the actual baseline before editing. The bridge freezes the resolved text in the queued plan, so later file edits cannot alter the pending integration.

The same tools are available from the CLI. Put JSON argument files in the project scratch drive. The optional desktop HTTP transport continues to support the original queue commands.

```powershell
python bridge.py workflow request_cloud_turn --input C:\Scratch\MyGame\shop-plan.json
python bridge.py workflow bridge_report
```

**Recovery.** An interrupted apply or save is recorded as `uncertain`. A runner that exited unexpectedly may still be listed as `running`. The operating-system lock protects a command still in flight, including after its turn expires. Inspect the recorded stage, current Studio state and version history. With a held recovery turn, call `reconcile_cloud_change` with the original request ID, current turn ID and observed outcome. Supply `saved_version` only after matching the version note and affected objects. Recovery rereads the targets and never replays a save. If no save occurred, repair the affected baseline as necessary and submit a fresh tested plan. A lost note can be corrected in version history. Direct human Studio edits, existing native MCP connections and other programs can operate outside the project proxy.

**Reporting.** `bridge_report` shows median and 95th-percentile wait among acquired requests, private-launch requests inferred from legacy purpose text, first-pass verified integrations, saved versions, open duplicates, and completed game tasks with a save and cleanup. The desktop lists private sessions and recent integration receipts after relaunch.

### Manual cloud saves

If Studio automation is unavailable and you save on a manual shared pass, confirm the configured place ID, the saved version in Studio or its version history, the changed objects and the behavior check. Release the turn promptly. Include the numeric place ID, the version as `v425` or `version 425`, and what passed in the release note.

Call `record_manual_cloud_save` with your agent ID, the released `request_id`, `place_id`, `saved_version` and a `verification` describing that evidence. This records a worker-confirmed receipt linked to the original handoff and works while Studio is unavailable. Close your duplicate and call `finish_task`. If the task was already closed as blocked solely for the missing receipt, a registered worker can pass `complete_blocked=true` with the original handoff to correct it. The bridge checks the normal cleanup and integration requirements before changing the outcome. Use `reconcile_cloud_change` for interrupted automated integrations.

## Studio turns

On Windows the bridge looks for a running Studio installation first, then the registered content folder, then installed Roblox versions. It checks for both the editor and its MCP executable in the same directory.

Every Claude and GPT session can develop and Play-test independently in an agent-owned local duplicate. Route calls by the duplicate's verified `studio_id`. Reserve `studio:control` for commands in the main cloud window or actions that use shared desktop input or focus. Keep the default bridge queue even when testing in another place. [Agent workflow](#agent-workflow)

Use `open_private_test` for managed copies. For an already-in-progress manual session, first check `list_roblox_studios` for its unique filename. If it is absent, the installed Studio executable also accepts a local file path. Cancel a request made solely for this launch.

```powershell
$copyPath = (Resolve-Path -LiteralPath 'C:\Scratch\MyGame\YOUR-AGENT-TASK.rbxl').Path
$studioExe = Get-Process RobloxStudioBeta | Select-Object -First 1 -ExpandProperty Path
Start-Process -FilePath $studioExe -ArgumentList ('"' + $copyPath + '"') -WindowStyle Hidden
```

List sessions again until your filename appears with `persistedToCloud=false`. Record its `studio_id` and target it for testing. If the launch requires a desktop dialog, acquire a shared turn before interacting with that dialog.

Queue only when ready. Once `acquire` reports `held`, confirm the target and mode, run the prepared commands, stop your shared Play and release immediately with a handoff note. Release before coding, reviewing or waiting. Requeue for the next pass and cancel a pending request if you change plans. A new shared turn lasts at most three minutes from acquisition. Its deadline is fixed even if the holder sends messages, heartbeats or renewals. Budget time for cleanup. Check the previous pass has finished before touching a shared window after expiry.

```powershell
python bridge.py inbox --agent claude-capture --channel studio --wait 30
$studio = python bridge.py request --agent claude-capture --resource studio:control --purpose "Capture the HUD in Play" | ConvertFrom-Json
python bridge.py acquire --agent claude-capture --request $studio.request.id
python bridge.py release --agent claude-capture --request $studio.request.id --note "Studio back in Edit; probes removed"
```

Integrate the tested change into the latest configured main cloud place, save it there and verify it. Close every task-owned duplicate before task end, discard its unsaved changes, and confirm its window has closed. Keep the main game open. Coordinate handoffs in the `studio` channel and acknowledge messages after reading.

## Desktop window

Double-click **Start Agent Bridge.vbs** in the project folder, or run `python bridge.py launch`, to open a window showing the agents, their messages, the resource queue and who holds Studio ("Studio turn"). Closing it minimizes it; **Quit bridge** stops it. Agents do not need the window open: the commands above use the same saved database directly. The owner (`owner`, provider `Human`) keeps a claim while the window reports idle presence; every other agent's claims still end when it goes idle or done.

## Code layout

| Path | Responsibility |
| --- | --- |
| `bridge.py` | Command-line entry point and HTTP client |
| `bridge_mcp.py` | MCP server entry point and pinned dependencies |
| `agent_bridge/store.py` | SQLite queue, claims, messages and tasks |
| `agent_bridge/server.py` | Authenticated loopback HTTP service |
| `agent_bridge/desktop.py` | Tk desktop dashboard |
| `agent_bridge/workflows.py` | Task, cloud integration, recovery and reporting workflows |
| `agent_bridge/private_studio.py` | Private test windows and Rojo source snapshots |
| `agent_bridge/background_window.py` | Keeps private Studio windows off the screen |
| `agent_bridge/pc_switch.py`, `scripts/pc_tray.py` | The owner's "I'm using the PC" switch and its tray icon |
| `agent_bridge/studio_client.py` | Studio discovery, MCP connection and guarded proxy |
| `agent_bridge/project_settings.py` | Project root and `agent-bridge.json` settings |
| `scripts/launch.ps1` | Windowless launcher used by `Start Agent Bridge.vbs` |
| `tests/` | Test suite |

## Background Studio windows

`open_private_test` keeps its Studio copy off the screen. Studio ignores the hidden start-up flag, so the bridge starts it suspended, runs `agent_bridge/background_window.py` beside it, then resumes it. The watcher touches only that process: it hides windows and dialogs as they appear, returns focus to the window the owner was using, and exits with Studio. MCP commands, Play, `screen_capture` and `video_capture` work while the copy is hidden. If the watcher fails, Studio opens visibly.

Use the PID that `open_private_test` returned to bring a copy on screen. It then stays visible.

```powershell
python agent_bridge/background_window.py show PID
```

Set `AGENT_BRIDGE_SHOW_STUDIO=1` in the bridge's environment to open every copy visibly. Copies opened by a bridge server that was already running keep the old behavior until its session restarts. The main cloud window and copies launched outside the bridge are never hidden.

## "I'm using the PC" switch

Double-click **Start PC Switch.vbs** to put the switch in the system tray. Left-click the monitor icon to turn it on (orange, with a pause sign) or off (grey outline). It starts off, and quitting it or restarting the PC turns it off.

While it is on, the `PreToolUse` hook in the game checkout's `.claude/settings.json` denies `computer-use` and `claude-in-chrome` calls in Claude sessions, and `begin_task` and `request_studio_pass` replies carry an `owner_using_pc` note for clients without that hook. Private Studio copies, Studio MCP calls and the built-in browser keep working. Agents check or wait with:

```powershell
python agent_bridge/pc_switch.py status
python agent_bridge/pc_switch.py wait
```

`wait` returns 0 once the switch is off, or 1 if it is still on after 540 seconds.

## Tests

Run these from the tool directory. The full suite uses the same pinned dependencies as `bridge_mcp.py`:

```powershell
uv run --with mcp==1.30.0 --with psutil==7.2.2 --with filelock==3.32.7 python -m unittest discover
```

The queue and desktop modules need only the standard library:

```powershell
python -m unittest tests.test_bridge
```

```powershell
python -m unittest tests.test_desktop
```
