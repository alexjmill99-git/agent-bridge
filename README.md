# Agent Bridge

**Lets several AI coding agents work on the same Roblox game without overwriting each other.**

Agent Bridge is a local coordination tool for Claude and Codex sessions that share a project. Agents reserve files before editing, test in their own Studio windows, take turns for anything shared, and apply changes to the live cloud place only after verifying them.

## Why it is needed

One AI agent on a project is straightforward. Two or more introduce a problem: each session can easily act as if it has the project to itself.

A Roblox game makes this sharper than an ordinary codebase:

- **The cloud place is shared.** A save captures the entire current Edit session, including anything another agent left half-finished.
- **Studio is shared.** Play mode, screen captures, keyboard and mouse input cannot safely serve two sessions at once.
- **Much of the game is not in files.** Parts, properties and UI objects live inside the place, where Git cannot merge them.
- **Separate sessions do not share context.** Without a common channel, one agent has no way to know what another is changing.

Agent Bridge gives every session one shared queue, one message board and one checked path into the cloud place.

## Problems it solves

| Problem | What goes wrong | How Agent Bridge handles it |
| --- | --- | --- |
| Two agents edit the same code | The second write silently replaces the first | File and directory claims, granted in first-come order |
| Agents compete for Studio | One stops Play while another is testing | A single shared Studio turn, limited to three minutes |
| Testing blocks everyone | Agents wait in line just to try their own change | Each agent gets a private local copy of the place to test in |
| Unfinished work reaches the live game | A save publishes another agent's partial edits | Changes are tested privately, then applied one target at a time |
| The place changed in the meantime | An agent overwrites a newer value | The expected current value is checked first, and a mismatch stops the change |
| A save is interrupted | Retrying could apply or save the change twice | It is recorded as `uncertain` and reconciled by inspection, never replayed |
| An agent stalls or quits | Its claims stay held forever | Claims expire, and idle or finished agents release them |
| Nobody knows what happened | Handoffs are lost between sessions | Messages, saved version numbers, receipts and a desktop dashboard |

## Examples

The agent names and tasks below are illustrative.

### Two agents want the same code

One agent is reworking the shop UI and claims `src/client`:

```powershell
python bridge.py request --agent claude-shop --resource file:src/client --purpose "Rework shop UI"
```

```powershell
python bridge.py acquire --agent claude-shop --request 1
```

A second agent then wants to fix a script inside that folder:

```powershell
python bridge.py request --agent gpt-inventory --resource file:src/client/inventory.luau --purpose "Fix item pickup"
```

```powershell
python bridge.py acquire --agent gpt-inventory --request 2
```

The last command is refused with `request is blocked by claude-shop (#1)`. The second agent keeps its place in the queue and can acquire the file once the first claim is released. The numbers `1` and `2` are the request IDs in a new queue.

### Several agents need to playtest

Three agents each have a change to try. Instead of sharing one window, each opens a **private test**: a disposable local copy of the game built from its Rojo project. Each can run Play independently. Only shared actions, such as putting a change into the main cloud place, wait for a turn.

### A change is ready for the live game

An agent wants to rename a shop label from "Starter Items" to "Featured Items".

1. It makes the change in its private copy, where the bridge runs a check.
2. It queues a plan stating the object, the expected current value and the new value.
3. When its turn arrives, the bridge confirms the live label still has the expected value.
4. The bridge applies the change, reads it back, runs the checks and saves with the agent's ID in the version note.
5. The turn is released for the next agent.

If someone else had changed that label to something different, step 3 would stop the integration and leave the newer value in place.

## Where it is used

Agent Bridge fits wherever more than one agent session touches the same Roblox project:

- **Parallel feature work**, such as one agent on UI, one on gameplay and one on bug fixes.
- **Mixed tools**, with Claude Code and Codex sharing one checkout and one queue.
- **Live-place changes** that need a tested, traceable route into the cloud version.
- **Human oversight**, where the project owner watches agents, messages, claims and the current Studio turn in a desktop window.

The file queue and messaging also work without a cloud place configured. Studio workflows require Windows and Roblox Studio.

Claims are cooperative: they coordinate agents that use the bridge but do not lock files on disk. Direct edits in Studio and other programs can bypass it.

## How it works

```mermaid
flowchart LR
    A[Claim files] --> B[Build and test<br>in a private copy]
    B --> C[Queue for<br>a cloud turn]
    C --> D{Live objects match<br>the expected state?}
    D -- Yes --> E[Apply, verify, save]
    D -- No --> F[Stop and<br>release the turn]
    E --> G[Close the copy<br>and finish]
```

## Quick start

The dashboard and command line need Python 3.10+ with Tk. Studio workflows also need Windows, Roblox Studio with MCP enabled, Rojo and [`uv`](https://docs.astral.sh/uv/).

```powershell
git clone https://github.com/alexjmill99-git/agent-bridge.git
```

```powershell
cd agent-bridge
```

```powershell
python bridge.py launch
```

This opens the dashboard. On Windows you can also double-click **Start Agent Bridge.vbs**.

To use it with a game, add it as a submodule and register its MCP servers. See [Installation](docs/technical-reference.md#installation).

## Documentation

The [technical reference](docs/technical-reference.md) covers configuration, commands, the agent workflow, Studio turns, recovery, code layout and tests.

## Project layout

```text
agent-bridge/
├── agent_bridge/            Core library: queue, Studio control, workflows, dashboard
├── docs/                    Technical reference
├── scripts/                 Launcher script
├── tests/                   Test suite
├── bridge.py                Command-line entry point
├── bridge_mcp.py            MCP server for Claude and Codex
└── Start Agent Bridge.vbs   Double-click to open the dashboard
```
