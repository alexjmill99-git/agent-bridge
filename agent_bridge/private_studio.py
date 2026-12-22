"""Disposable, independently addressable private Studio and Rojo sessions."""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

from filelock import FileLock
import psutil

from . import background_window
from .project_settings import SCRATCH
from .store import BridgeError, _identity
from .studio_client import studio_install

HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_SUSPENDED = 0x00000004


def snapshot_sources(root, project, dest):
    """Copy exactly the Rojo project graph, including untracked mapped files and packages."""
    seen = set()
    fingerprints = {}

    def copy(path):
        path = path.resolve(strict=True)
        relative = path.relative_to(root)
        if path in seen:
            return
        seen.add(path)
        if path.is_dir():
            if dest.resolve().is_relative_to(path):
                raise BridgeError(
                    400, "The private snapshot destination falls inside a mapped source directory"
                )
            for child in path.iterdir():
                copy(child)
            return
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        data = path.read_bytes()
        target.write_bytes(data)
        fingerprints[path] = hashlib.sha256(data).digest()
        if path.name.endswith(".project.json"):

            def walk(node):
                if isinstance(node, dict):
                    if "$path" in node:
                        copy(path.parent / node["$path"])
                    for key, child in node.items():
                        if not key.startswith("$"):
                            walk(child)

            walk(json.loads(data)["tree"])

    copy(project)
    # Changes to a file during a copy would create a mixed baseline.
    for path, digest in fingerprints.items():
        if hashlib.sha256(path.read_bytes()).digest() != digest:
            raise BridgeError(409, f"Source changed during snapshot: {path}. Retry.")
    for path in seen:
        if path.is_dir() and any(child.resolve() not in seen for child in path.iterdir()):
            raise BridgeError(409, f"Source added during snapshot: {path}. Retry.")
    manifest = {p.relative_to(root).as_posix(): digest.hex() for p, digest in fingerprints.items()}
    (dest.parent / "source-hashes.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2), encoding="utf-8"
    )
    return dest / project.relative_to(root)


def owned_process(pid, started):
    if not pid or started is None:
        return None
    try:
        proc = psutil.Process(pid)
        return proc if proc.create_time() == started and proc.is_running() else None
    except psutil.NoSuchProcess:
        return None


def spawn(args, cwd, hidden_window=False, suspended=False):
    startup = None
    if hidden_window and hasattr(subprocess, "STARTUPINFO"):
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
    return psutil.Popen(
        [str(x) for x in args],
        cwd=cwd,
        startupinfo=startup,
        creationflags=HIDDEN | (CREATE_SUSPENDED if suspended else 0),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def keep_in_background(proc):
    """Studio shows itself despite the hidden start-up flag, so a watcher hides this one process.

    The process starts suspended so that its splash screen cannot beat the watcher. It
    always resumes, even if the watcher fails, since a visible Studio still works.
    """
    try:
        watcher = spawn(
            [sys.executable, background_window.__file__, "watch", proc.pid, repr(proc.create_time())],
            Path(background_window.__file__).parent,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and watcher.poll() is None:
            if background_window.watching(proc.pid):
                break
            time.sleep(0.05)
    finally:
        proc.resume()


def launched_copy(row):
    proc = owned_process(row["pid"], row["started"])
    if proc:
        return proc
    # Recover the narrow crash gap between Popen returning and committing its PID.
    found = []
    for candidate in psutil.process_iter(["name"]):
        if (candidate.info["name"] or "").casefold() != "robloxstudiobeta.exe":
            continue
        try:
            if row["file"] in candidate.cmdline():
                found.append(candidate)
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    if len(found) > 1:
        raise BridgeError(409, "Multiple Studio processes opened this private path")
    return found[0] if found else None


class PrivateStudios:
    def __init__(self, store, scratch=SCRATCH):
        self.store = store
        self.root = scratch.resolve() / "agent-tests"

    def record(self, agent):
        with closing(self.store._connect()) as db:
            row = db.execute("SELECT * FROM private_sessions WHERE agent=?", (agent,)).fetchone()
            return dict(row) if row else None

    def update(self, agent, **fields):
        with self.store._transaction() as db:
            db.execute(
                "UPDATE private_sessions SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE agent=?",
                (*fields.values(), agent),
            )

    def lock(self, agent):
        self.root.mkdir(parents=True, exist_ok=True)
        return FileLock(self.root / (_identity(agent) + ".lock"), timeout=0)

    @staticmethod
    def matches(studios, file):
        return [
            s
            for s in studios
            if s.get("persistedToCloud") is False
            and Path(s.get("file", "")).name.casefold() == Path(file).name.casefold()
        ]

    async def open(
        self,
        agent,
        studio,
        prepared_file=None,
        source_root=None,
        project="default.project.json",
        live_sync=False,
        wait_seconds=35,
    ):
        with self.lock(agent):
            studios = await studio.list()
            row = self.record(agent)
            if not row or row["state"] == "closed":
                if prepared_file and (source_root or live_sync):
                    raise BridgeError(400, "Choose a prepared place or a Rojo source snapshot")
                folder = Path(tempfile.mkdtemp(prefix=agent + "-", dir=self.root))
                suffix = Path(prepared_file).suffix.lower() if prepared_file else ".rbxl"
                if suffix not in (".rbxl", ".rbxlx"):
                    raise BridgeError(400, "Expected an rbxl or rbxlx file")
                file = folder / (folder.name + suffix)
                if prepared_file:
                    source = Path(prepared_file).resolve(strict=True)
                    await asyncio.to_thread(shutil.copyfile, source, file)
                else:
                    root = Path(source_root or self.store.project_root).resolve(strict=True)
                    project_path = (root / project).resolve(strict=True)
                    if not project_path.is_relative_to(root) or not project_path.name.endswith(
                        ".project.json"
                    ):
                        raise BridgeError(400, "Expected a project file inside the source root")
                    isolated = await asyncio.to_thread(
                        snapshot_sources, root, project_path, folder / "source"
                    )
                    config = json.loads(isolated.read_bytes())
                    config["servePlaceIds"] = [0]
                    isolated.write_text(json.dumps(config, indent=2), encoding="utf-8")
                    build = await asyncio.to_thread(
                        subprocess.run,
                        ["rojo", "build", str(isolated), "-o", str(file)],
                        cwd=self.store.project_root,
                        capture_output=True,
                        timeout=180,
                        creationflags=HIDDEN,
                    )
                    if build.returncode:
                        raise BridgeError(
                            409, "Rojo build failed: " + build.stderr.decode(errors="replace")[-1600:]
                        )
                    (folder / "project-path.txt").write_text(str(isolated), encoding="utf-8")
                with self.store._transaction() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO private_sessions(agent,folder,file,state,opened) VALUES(?,?,?,'prepared',?)",
                        (agent, str(folder), str(file), time.time()),
                    )
                row = self.record(agent)
            file = Path(row["file"])
            folder = file.parent
            if live_sync and not owned_process(row["rojo_pid"], row["rojo_started"]):
                project_file = Path((folder / "project-path.txt").read_text(encoding="utf-8"))
                await asyncio.to_thread(self.start_rojo, agent, project_file)
            matches = self.matches(studios, file)
            proc = launched_copy(row)
            if proc and proc.pid != row["pid"]:
                self.update(agent, pid=proc.pid, started=proc.create_time())
            if not matches and not proc:
                exe = studio_install() / "RobloxStudioBeta.exe"
                background = background_window.enabled()
                proc = spawn(
                    [exe, "--task", "EditFile", "--localPlaceFile", file],
                    folder,
                    hidden_window=True,
                    suspended=background,
                )
                self.update(agent, pid=proc.pid, started=proc.create_time(), state="opening")
                if background:
                    await asyncio.to_thread(keep_in_background, proc)
            deadline = time.monotonic() + wait_seconds
            while not matches and time.monotonic() < deadline:
                await asyncio.sleep(0.7)
                matches = self.matches(await studio.list(), file)
            if len(matches) > 1:
                raise BridgeError(
                    409, "Multiple Studios have this private filename. Resolve the ambiguity first."
                )
            if matches:
                self.update(agent, studio_id=matches[0]["id"], state="open")
            return self.record(agent)

    def start_rojo(self, agent, project):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        proc = spawn(
            ["rojo", "serve", project, "--address", "127.0.0.1", "--port", port], self.store.project_root
        )
        self.update(agent, rojo_pid=proc.pid, rojo_started=proc.create_time(), port=port)
        for _ in range(40):
            if proc.poll() is not None:
                raise BridgeError(
                    409, "Private Rojo server exited during startup. Retry with live_sync enabled."
                )
            for candidate in [proc, *proc.children(recursive=True)]:
                try:
                    listeners = candidate.net_connections(kind="tcp")
                except psutil.NoSuchProcess:
                    continue
                if any(c.status == psutil.CONN_LISTEN and c.laddr.port == port for c in listeners):
                    self.update(agent, rojo_pid=candidate.pid, rojo_started=candidate.create_time())
                    return
            time.sleep(0.1)
        raise BridgeError(503, "Private Rojo server is still starting. Inspect its recorded port.")

    async def finish(self, agent, studio):
        with self.lock(agent):
            row = self.record(agent)
            if not row or row["state"] == "closed":
                return {"closed": True}
            matches = self.matches(await studio.list(), row["file"])
            if len(matches) > 1:
                raise BridgeError(409, "Ambiguous private window; close the owned duplicate and retry")
            proc = launched_copy(row)
            if matches and matches[0]["mode"] == "Play":
                await studio.call("start_stop_play", studio_id=matches[0]["id"], is_start=False)
                for _ in range(20):
                    matches = self.matches(await studio.list(), row["file"])
                    if all(s["mode"] == "Edit" for s in matches):
                        break
                    await asyncio.sleep(0.4)
                if any(s["mode"] != "Edit" for s in matches):
                    raise BridgeError(409, "Play is still stopping. Retry cleanup.")
            if proc:
                arguments = proc.cmdline()
                if (
                    not matches
                    or proc.name().casefold() != "robloxstudiobeta.exe"
                    or row["file"] not in arguments
                    or (row["studio_id"] and matches[0]["id"] != row["studio_id"])
                ):
                    raise BridgeError(
                        409, "Window identity changed. Inspect before discarding the duplicate."
                    )
                # This dedicated process opened our uniquely named disposable snapshot.
                # Exiting it without a save avoids sending keys to any foreground window.
                proc.terminate()
                await asyncio.to_thread(proc.wait, 10)
            for _ in range(12):
                if not self.matches(await studio.list(), row["file"]):
                    break
                await asyncio.sleep(0.5)
            else:
                raise BridgeError(
                    409, "Owned duplicate is still visible. Close it with Don't Save and retry."
                )
            rojo = owned_process(row["rojo_pid"], row["rojo_started"])
            if rojo:
                for child in reversed(rojo.children(recursive=True)):
                    child.terminate()
                rojo.terminate()
                await asyncio.to_thread(rojo.wait, 10)
            self.update(agent, state="closed", studio_id=None, pid=None, rojo_pid=None, port=None)
            return {"closed": True, "source_folder": row["folder"]}
