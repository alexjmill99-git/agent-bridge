"""Resolve the consuming game checkout independently of the tool installation."""
import json
import os
from pathlib import Path
import tempfile


def project_root():
    configured = os.environ.get("AGENT_BRIDGE_PROJECT_ROOT")
    if configured:
        return Path(configured).expanduser().resolve(strict=True)
    installed = Path(__file__).resolve().parent.parent  # the tool's checkout, above this package
    if installed.name == "agent_bridge" and installed.parent.name == "tools":
        return installed.parent.parent
    return Path.cwd().resolve()


ROOT = project_root()
config_path = ROOT / "agent-bridge.json"
config = json.loads(config_path.read_text(encoding="utf-8-sig")) if config_path.is_file() else {}
PROJECT_NAME = config.get("project_name", ROOT.name)
MAIN_PLACE = config.get("place_id")
if MAIN_PLACE is not None and (type(MAIN_PLACE) is not int or MAIN_PLACE <= 0):
    raise ValueError("agent-bridge.json place_id must be a positive integer")
scratch_path = Path(config.get("scratch_dir", Path(tempfile.gettempdir()) / "agent-bridge" / ROOT.name))
SCRATCH = (ROOT / scratch_path).resolve()
