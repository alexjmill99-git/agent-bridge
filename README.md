# Agent Bridge

Use Agent Bridge when several people or agents share a checkout and need to reserve files or a Studio playtest. Run the commands from the repository root with Python 3.10 or later. The first command creates a local SQLite database in `.tmp/agent-bridge/`. Each checkout has its own queue.

```powershell
python bridge.py status
python bridge.py register --agent ui-editor --provider Codex --task "Check the client startup"
$claim = python bridge.py request --agent ui-editor --resource file:src/client --purpose "Edit the client startup" | ConvertFrom-Json
python bridge.py acquire --agent ui-editor --request $claim.request.id
```

Begin work once `acquire` reports `held`. Directory claims cover descendants. Use `--resource studio:control` for a Studio session, or repeat `--resource` to reserve multiple resources together. Requests for overlapping resources run in queue order. The default lease is five minutes. Renew before it expires during longer operations.

```powershell
python bridge.py renew --agent ui-editor --request $claim.request.id
python bridge.py release --agent ui-editor --request $claim.request.id
python bridge.py send --agent ui-editor --to all --text "Client startup is ready for a playtest."
python bridge.py inbox --agent ui-editor
python bridge.py heartbeat --agent ui-editor --status done
```

All participants use the same checkout and choose unique agent IDs. The tool records cooperative reservations. File editing and Studio playtests are separate actions. Run the isolated test suite with `python -m unittest discover -s . -p test_bridge.py`.
