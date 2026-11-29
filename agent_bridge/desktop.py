"""Native Tk desktop; provider-neutral messages never execute code or wake agents."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import queue
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

from .project_settings import PROJECT_NAME

BG = "#101620"
PANEL = "#182231"
SURFACE = "#202d40"
TEXT = "#edf3fc"
MUTED = "#9fb0c9"
ACCENT = "#69dfc1"
AMBER = "#ffc675"


class BridgeWindow:
    def __init__(self, store, state_dir: Path, port: int):
        self.store, self.state_dir, self.port = store, state_dir, port
        self.root = tk.Tk()
        self.root.title(f"Agent Bridge | {PROJECT_NAME}")
        width = max(1080, min(1420, self.root.winfo_screenwidth() - 80))
        height = max(700, min(880, self.root.winfo_screenheight() - 100))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(1080, 700)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.root.iconify)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bridge-desktop")
        self.completed = queue.Queue()
        self.pending_snapshot = False
        self.snapshot = {}
        self.message_signature = None
        self.show_stamp = self._show_stamp()
        self.last_heartbeat = 0
        self.selected_reply = None
        self.channel = tk.StringVar(value="All channels")
        self.recipient = tk.StringVar(value="all")
        self.send_channel = tk.StringVar(value="general")
        self.search = tk.StringVar()
        self.pin = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="Connecting to the local queue...")
        self.summary = tk.StringVar(value="Messages, handoffs and shared work in one place")
        self._style()
        self._build()
        self.store.dispatch("register", {"agent": "owner", "provider": "Human", "task": "Desktop coordination"})
        self.root.after(150, self._tick)

    def _style(self):
        self.root.option_add("*Font", "{Segoe UI} 10")
        self.root.option_add("*TCombobox*Listbox.background", SURFACE)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background=PANEL)
        style.configure("TLabel", background=PANEL, foreground=TEXT)
        style.configure("TButton", background=SURFACE, foreground=TEXT, borderwidth=0, padding=(12, 8))
        style.map("TButton", background=[("active", "#354a67")], foreground=[("disabled", "#66758b")])
        style.configure("Accent.TButton", background=ACCENT, foreground=BG)
        style.map("Accent.TButton", background=[("active", "#8debd4")])
        style.configure("Treeview", background=PANEL, foreground=TEXT, fieldbackground=PANEL, rowheight=36, borderwidth=0)
        style.configure("Treeview.Heading", background=SURFACE, foreground=MUTED, relief="flat", padding=8)
        style.map("Treeview", background=[("selected", "#30465f")])
        style.configure("TCombobox", foreground=TEXT, fieldbackground=SURFACE, background=SURFACE, arrowcolor=TEXT, padding=5)
        style.map("TCombobox", fieldbackground=[("readonly", SURFACE)], selectbackground=[("readonly", SURFACE)], selectforeground=[("readonly", TEXT)])
        style.configure("TEntry", foreground=TEXT, fieldbackground=SURFACE, insertcolor=TEXT, padding=7)
        style.configure("TCheckbutton", background=BG, foreground=MUTED)
        style.map("TCheckbutton", background=[("active", BG)])
        style.configure("Vertical.TScrollbar", background=SURFACE, troughcolor=PANEL, arrowcolor=MUTED)

    def _label(self, parent, text, size=11, color=TEXT, bold=False, **pack):
        widget = tk.Label(parent, text=text, bg=parent.cget("bg"), fg=color,
                          font=("Segoe UI", size, "bold" if bold else "normal"), anchor="w")
        widget.pack(**pack)
        return widget

    def _text(self, parent, **kwargs):
        return tk.Text(parent, bg=PANEL, fg=TEXT, insertbackground=TEXT, relief="flat",
                       wrap="word", padx=14, pady=12, selectbackground="#365878", **kwargs)

    def _build(self):
        header = tk.Frame(self.root, bg=BG)
        header.pack(fill="x", padx=24, pady=(20, 15))
        title = tk.Frame(header, bg=BG)
        title.pack(side="left")
        self._label(title, "AGENT BRIDGE", size=21, bold=True)
        tk.Label(title, textvariable=self.summary, bg=BG, fg=MUTED, anchor="w").pack(anchor="w", pady=(3, 0))
        ttk.Button(header, text="Quit bridge", command=self._quit).pack(side="right", padx=(12, 0))
        ttk.Checkbutton(header, text="Keep on top", variable=self.pin,
                        command=lambda: self.root.attributes("-topmost", self.pin.get())).pack(side="right")
        self._label(header, "LOCAL  /  GPT + CLAUDE", color=ACCENT, bold=True, side="right", padx=20)

        workspace = tk.PanedWindow(self.root, orient="horizontal", bg=BG, sashwidth=9, bd=0)
        workspace.pack(fill="both", expand=True, padx=20)
        left = tk.Frame(workspace, bg=PANEL)
        middle = tk.Frame(workspace, bg=PANEL)
        right = tk.Frame(workspace, bg=PANEL)
        workspace.add(left, width=260, minsize=220)
        workspace.add(middle, width=680, minsize=420, stretch="always")
        workspace.add(right, width=390, minsize=330)

        self._label(left, "AGENT SESSIONS", bold=True, padx=14, pady=(16, 3), fill="x")
        self._label(left, "Presence is reported by each agent", size=9, color=MUTED, padx=14, pady=(0, 9), fill="x")
        self.agents = ttk.Treeview(left, columns=("provider", "status"), show="tree headings", height=6)
        self.agents.heading("#0", text="Session")
        self.agents.heading("provider", text="Type")
        self.agents.heading("status", text="Status")
        self.agents.column("#0", width=120, minwidth=80)
        self.agents.column("provider", width=55, minwidth=45, stretch=False)
        self.agents.column("status", width=75, minwidth=55, stretch=False)
        self.agents.pack(fill="x", padx=8)
        self.agents.bind("<<TreeviewSelect>>", self._agent_detail)
        self.agent_info = self._text(left, height=4, font=("Segoe UI", 10))
        self.agent_info.pack(fill="x", padx=3)
        self._set_text(self.agent_info, "Agents join with the same local command, regardless of model or app.")
        self._label(left, "WORK BOARD", bold=True, padx=14, pady=(14, 6), fill="x")
        self.tasks = ttk.Treeview(left, columns=("status",), show="tree headings", height=3)
        self.tasks.heading("#0", text="Task / owner")
        self.tasks.heading("status", text="State")
        self.tasks.column("#0", width=150)
        self.tasks.column("status", width=75, stretch=False)
        ttk.Button(left, text="+ Add work item", command=self._new_task).pack(side="bottom", fill="x", padx=14, pady=12)
        self.tasks.pack(fill="both", expand=True, padx=8)
        self.tasks.bind("<<TreeviewSelect>>", self._task_detail)

        bar = tk.Frame(middle, bg=PANEL)
        bar.pack(fill="x", padx=14, pady=14)
        self._label(bar, "CONVERSATION", bold=True, side="left")
        self.channel_box = ttk.Combobox(bar, textvariable=self.channel, values=("All channels", "general", "studio", "files"), state="readonly", width=15)
        self.channel_box.pack(side="right")
        self.channel_box.bind("<<ComboboxSelected>>", lambda _: self._render_messages(force=True))
        search_row = tk.Frame(middle, bg=PANEL)
        search_row.pack(fill="x", padx=14, pady=(0, 8))
        self._label(search_row, "Filter", color=MUTED, side="left", padx=(0, 10))
        ttk.Entry(search_row, textvariable=self.search).pack(fill="x", expand=True)
        self.search.trace_add("write", lambda *_: self._render_messages(force=True))
        feed_frame = tk.Frame(middle, bg=PANEL)
        feed_frame.pack(fill="both", expand=True)
        self.feed = self._text(feed_frame, height=10, cursor="arrow", font=("Segoe UI", 11))
        feed_scroll = ttk.Scrollbar(feed_frame, command=self.feed.yview)
        self.feed.configure(yscrollcommand=feed_scroll.set)
        feed_scroll.pack(side="right", fill="y")
        self.feed.pack(side="left", fill="both", expand=True)
        self.feed.tag_configure("meta", foreground=ACCENT, font=("Segoe UI", 10, "bold"), spacing1=12)
        self.feed.tag_configure("body", spacing1=5, spacing3=6)
        self.feed.tag_configure("system", foreground=MUTED, font=("Segoe UI", 10))
        self.feed.tag_configure("receipt", foreground=MUTED, font=("Segoe UI", 9), spacing3=8)
        self.feed.bind("<ButtonRelease-1>", self._choose_message)

        compose = tk.Frame(middle, bg=SURFACE)
        compose.pack(fill="x", padx=12, pady=12)
        compose_top = tk.Frame(compose, bg=SURFACE)
        compose_top.pack(fill="x", padx=10, pady=(10, 4))
        self._label(compose_top, "You â†’", color=MUTED, side="left", padx=(0, 6))
        self.recipients = ttk.Combobox(compose_top, textvariable=self.recipient, values=("all",), width=18)
        self.recipients.pack(side="left")
        ttk.Combobox(compose_top, textvariable=self.send_channel, values=("general", "studio", "files"), width=11).pack(side="right")
        self.composer = self._text(compose, height=3, font=("Segoe UI", 11))
        self.composer.configure(bg=SURFACE)
        self.composer.pack(fill="x")
        self.composer.bind("<Control-Return>", lambda _: self._send())
        bottom = tk.Frame(compose, bg=SURFACE)
        bottom.pack(fill="x", padx=10, pady=(0, 10))
        self.reply_label = self._label(bottom, "Click a message to reply or acknowledge", size=9, color=MUTED, side="left")
        ttk.Button(bottom, text="Send", style="Accent.TButton", command=self._send).pack(side="right")
        ttk.Button(bottom, text="Ack", command=self._ack).pack(side="right", padx=6)

        self._label(right, "RESOURCE QUEUE", bold=True, padx=14, pady=(16, 3), fill="x")
        self._label(right, "Only overlapping work waits", size=9, color=MUTED, padx=14, pady=(0, 12), fill="x")
        right_actions = tk.Frame(right, bg=PANEL)
        right_actions.pack(side="bottom", fill="x")
        self.requests = ttk.Treeview(right, columns=("owner", "status"), show="tree headings", height=3)
        for key, title, width in (("#0", "Request", 120), ("owner", "Agent", 105), ("status", "State", 90)):
            self.requests.heading(key, text=title)
            self.requests.column(key, width=width, minwidth=60)
        self.requests.pack(fill="both", expand=True, padx=8)
        self.requests.bind("<<TreeviewSelect>>", lambda _: self._request_detail())
        self.request_info = self._text(right, height=4, font=("Segoe UI", 10))
        self.request_info.pack(side="bottom", fill="x", padx=3, before=self.requests)
        self._set_text(self.request_info, "Select a request to see its files, lease, purpose and blockers.\n\nStudio is reserved only during active installation or testing.")
        controls = tk.Frame(right_actions, bg=PANEL)
        controls.pack(fill="x", padx=12, pady=(0, 8))
        ttk.Button(controls, text="Claim my turn", command=lambda: self._request_action("acquire")).pack(side="left", expand=True, fill="x", padx=(0, 3))
        ttk.Button(controls, text="Release mine", command=lambda: self._request_action("release")).pack(side="left", expand=True, fill="x", padx=(3, 0))
        ttk.Button(right_actions, text="Request Studio for me", command=self._request_studio).pack(fill="x", padx=12, pady=3)
        ttk.Button(right_actions, text="End a claim or queued requestâ€¦", command=self._resolve).pack(fill="x", padx=12, pady=(3, 12))
        self._label(right_actions, "STUDIO TURN", bold=True, padx=14, pady=(10, 4), fill="x")
        self.studio_turn = self._text(right_actions, height=4, font=("Segoe UI", 10))
        self.studio_turn.pack(fill="x", padx=3, pady=(0, 8))
        footer = tk.Frame(self.root, bg=BG)
        footer.pack(side="bottom", fill="x", padx=24, pady=12, before=workspace)
        tk.Label(footer, textvariable=self.status, bg=BG, fg=MUTED, anchor="w").pack(side="left")
        self._label(footer, "Closing minimizes  Â·  History stays saved", size=9, color=MUTED, side="right")

    @staticmethod
    def _set_text(widget, value):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.configure(state="disabled")

    def _submit(self, fn, callback):
        future = self.pool.submit(fn)
        future.add_done_callback(lambda f: self.completed.put((callback, f)))

    def _action(self, action, payload, callback=None):
        def done(result):
            self.status.set(f"Saved Â· {action} Â· {datetime.now():%H:%M:%S}")
            if callback:
                callback(result)
        self._submit(lambda: self.store.dispatch(action, payload), done)

    def _tick(self):
        try:
            while True:
                callback, future = self.completed.get_nowait()
                try:
                    callback(future.result())
                except Exception as exc:
                    self.pending_snapshot = False
                    self.status.set(f"Needs attention: {exc}")
        except queue.Empty:
            pass
        if not self.pending_snapshot:
            self.pending_snapshot = True
            self._submit(self.store.dashboard_snapshot, self._render)
        if time.monotonic() - self.last_heartbeat > 30:
            self.last_heartbeat = time.monotonic()
            self._submit(lambda: self.store.dispatch("heartbeat", {"agent": "owner", "status": "idle"}), lambda _: None)
        stamp = self._show_stamp()
        if stamp != self.show_stamp:
            self.show_stamp = stamp
            self.root.deiconify()
            self.root.lift()
        self.root.after(700, self._tick)

    def _show_stamp(self):
        try:
            return (self.state_dir / "show-window").stat().st_mtime_ns
        except OSError:
            return 0

    def _sync_tree(self, tree, items):
        existing = set(tree.get_children())
        for item_id, label, values in items:
            key = str(item_id)
            if key in existing:
                if tree.item(key, "text") != label or tuple(map(str, tree.item(key, "values"))) != tuple(map(str, values)):
                    tree.item(key, text=label, values=values)
                existing.remove(key)
            else:
                tree.insert("", "end", iid=key, text=label, values=values)
        for key in existing:
            tree.delete(key)

    def _render(self, snapshot):
        self.pending_snapshot = False
        self.snapshot = snapshot
        agents = snapshot.get("agents", [])
        requests = snapshot.get("requests", [])
        open_requests = [r for r in requests if r["status"] in ("queued", "held")]
        online = sum(1 for a in agents if a.get("online"))
        self.summary.set(f"{PROJECT_NAME}   Â·   {online} present   Â·   {len(open_requests)} open requests   Â·   saved locally")
        self._sync_tree(self.agents, [(a["agent"], a["agent"], (a.get("provider", ""), a.get("status", "") if a.get("online") else "away")) for a in agents])
        self._sync_tree(self.tasks, [(t["id"], f'{t["title"]} Â· {t["agent"]}', (t["status"],)) for t in snapshot.get("tasks", []) if t["status"] != "done"])
        def scope_label(request):
            scopes = request["resources"]
            files = sum(s.startswith("file:") for s in scopes)
            labels = (["Studio"] if "studio:control" in scopes else [])
            if files:
                labels.append(f'{files} file scope' + ("s" if files != 1 else ""))
            labels.extend(s for s in scopes if not s.startswith("file:") and s != "studio:control")
            return f'#{request["id"]} ' + " + ".join(labels)
        self._sync_tree(self.requests, [(r["id"], scope_label(r), (r["agent"], "ready" if r.get("can_acquire") else r["status"])) for r in open_requests])
        self.recipients.configure(values=["all"] + [a["agent"] for a in agents if a["agent"] != "owner"])
        channels = {m.get("channel", "general") for m in snapshot.get("messages", [])}
        self.channel_box.configure(values=["All channels"] + sorted(channels | {"general", "studio", "files"}))
        # Existing channel selections remain stable across refreshes.
        self._render_messages()
        studio = [r for r in open_requests if "studio:control" in r["resources"]]
        holder = next((r for r in studio if r["status"] == "held"), None)
        waiting = [r for r in studio if r["status"] == "queued"]
        if holder:
            left = max(0, int((holder.get("lease_until") or 0) - time.time()))
            lines = [f'In use by {holder["agent"]} (#{holder["id"]}, lease {left // 60}m {left % 60}s left)', holder.get("purpose", "")]
        else:
            lines = ["Studio is free."]
        if waiting:
            lines.append("Waiting: " + ", ".join(f'{r["agent"]} (#{r["id"]})' for r in waiting))
        private = snapshot.get("private_tests", [])
        if private:
            lines.append("Private tests: " + ", ".join(r["agent"] for r in private))
        for operation in snapshot.get("integrations", [])[:3]:
            receipt = json.loads(operation.get("receipt") or "{}")
            version = f" Â· version {receipt['version']}" if receipt.get("version") else ""
            lines.append(f'#{operation["request_id"]} {operation["agent"]}: {operation["status"]}{version}')
        self._set_text(self.studio_turn, "\n".join(lines))
        if self.requests.selection():
            self._request_detail()
        if self.status.get().startswith("Connecting"):
            self.status.set(f"Live on this computer Â· refreshes automatically Â· port {self.port}")

    def _render_messages(self, force=False):
        messages = self.snapshot.get("messages", [])
        channel, query = self.channel.get(), self.search.get().casefold().strip()
        filtered = [m for m in messages if m.get("kind") != "ack" and (channel == "All channels" or m.get("channel") == channel)
                    and (not query or query in (m.get("text", "") + " " + m.get("agent", "") + " " + m.get("to", "")).casefold())]
        signature = json.dumps(filtered, sort_keys=True)
        if signature == self.message_signature and not force:
            return
        self.message_signature = signature
        scroll = self.feed.yview()
        follow = not scroll or scroll[1] >= 0.97
        self.feed.configure(state="normal")
        self.feed.delete("1.0", "end")
        if not filtered:
            self.feed.insert("end", "A shared place to coordinate\n\n", "meta")
            self.feed.insert("end", "Agents post progress, ask about overlapping files and hand off Studio here. Messages and acknowledgments stay saved between sessions.\n\nChoose a channel or send a message below to get started.", "system")
        for message in filtered:
            mid = message["id"]
            tag = f"message:{mid}"
            stamp = datetime.fromtimestamp(message.get("created_at", time.time())).strftime("%H:%M")
            meta = f'#{mid}  {message.get("agent", "system")} â†’ {message.get("to", "all")}   Â·   {message.get("channel", "general")}   Â·   {stamp}'
            if message.get("reply_to"):
                meta += f'   â†³ #{message["reply_to"]}'
            self.feed.insert("end", meta + "\n", ("meta", tag))
            self.feed.insert("end", message.get("text", "") + "\n", ("system" if message.get("kind") == "system" else "body", tag))
            if message.get("kind") == "message":
                acks = message.get("acks", [])
                self.feed.insert("end", ("Acknowledged: " + ", ".join(acks) if acks else "No acknowledgment yet") + "\n", ("receipt", tag))
        self.feed.configure(state="disabled")
        if follow:
            self.feed.see("end")
        else:
            self.feed.yview_moveto(scroll[0])

    def _choose_message(self, event):
        for tag in self.feed.tag_names(f"@{event.x},{event.y}"):
            if tag.startswith("message:"):
                self.selected_reply = int(tag.split(":")[1])
                self.reply_label.configure(text=f"Reply to #{self.selected_reply}  Â·  Esc to clear")
                message = next((m for m in self.snapshot.get("messages", []) if m["id"] == self.selected_reply), None)
                if message:
                    self.send_channel.set(message.get("channel", "general"))
                    if message.get("agent") not in ("system", "owner"):
                        self.recipient.set(message["agent"])
                self.root.bind("<Escape>", lambda _: self._clear_reply())
                break

    def _clear_reply(self):
        self.selected_reply = None
        self.reply_label.configure(text="Click a message to reply or acknowledge")

    def _send(self):
        text = self.composer.get("1.0", "end-1c").strip()
        if not text:
            return "break"
        payload = {"agent": "owner", "to": self.recipient.get() or "all", "channel": self.send_channel.get() or "general", "text": text}
        if self.selected_reply:
            payload["reply_to"] = self.selected_reply
        def saved(_):
            if self.composer.get("1.0", "end-1c").strip() == text:
                self.composer.delete("1.0", "end")
            self._clear_reply()
        self._action("send", payload, saved)
        return "break"

    def _ack(self):
        if not self.selected_reply:
            self.status.set("Select a message, then click Ack.")
            return
        self._action("ack", {"agent": "owner", "message_id": self.selected_reply})

    def _agent_detail(self, _event=None):
        selected = self.agents.selection()
        if not selected:
            return
        agent = next((a for a in self.snapshot.get("agents", []) if a["agent"] == selected[0]), None)
        if agent:
            stamp = datetime.fromtimestamp(agent["last_seen"]).strftime("%H:%M:%S")
            self._set_text(self.agent_info, f'{agent["agent"]}\n{agent.get("task") or "No task reported"}\nLast check-in: {stamp}')

    def _task_detail(self, _event=None):
        selected = self.tasks.selection()
        task = next((t for t in self.snapshot.get("tasks", []) if selected and str(t["id"]) == selected[0]), None)
        if task:
            self._set_text(self.agent_info, f'{task["agent"]} Â· {task["status"]}\n{task["title"]}\n' + ", ".join(task.get("scopes", [])))

    def _selected_request(self):
        selected = self.requests.selection()
        return next((r for r in self.snapshot.get("requests", []) if selected and str(r["id"]) == selected[0]), None)

    def _request_detail(self):
        request = self._selected_request()
        if not request:
            return
        details = f'#{request["id"]} Â· {request["agent"]}\n{request["purpose"]}\n\n' + "\n".join(request["resources"])
        if request.get("lease_until"):
            remaining = int(request["lease_until"] - time.time())
            policy = "fixed Studio turn" if "studio:control" in request["resources"] else "holder activity extends it"
            details += (f"\n\nLease: {remaining}s remaining ({policy})" if remaining > 0
                        else "\n\nLease ran out; it is released on the next refresh")
        blockers = request.get("blockers", [])
        if blockers:
            details += "\n\nWaiting on: " + "; ".join(f'{b.get("agent", "unknown")} ({b.get("resource", "#" + str(b.get("id", "")))})' if isinstance(b, dict) else str(b) for b in blockers)
        elif request.get("can_acquire"):
            details += "\n\nReady for this agent to claim."
        self._set_text(self.request_info, details)

    def _request_action(self, action):
        request = self._selected_request()
        if not request or request["agent"] != "owner":
            self.status.set("These controls apply to your own requests. Agents manage their own claims.")
            return
        self._action(action, {"agent": "owner", "request_id": request["id"], "note": "Human released from desktop"})

    def _resolve(self):
        request = self._selected_request()
        if not request or request["status"] not in ("held", "queued"):
            self.status.set("Select a held claim or queued request to end it. Idle, done and silent agents are released automatically.")
            return
        note = simpledialog.askstring("End this claim", "Why is this claim being ended? The agent sees this note:", parent=self.root)
        if note and note.strip():
            self._action("resolve", {"agent": "owner", "request_id": request["id"], "note": note.strip()})

    def _request_studio(self):
        purpose = simpledialog.askstring("Request Studio", "What will you use Studio for?", parent=self.root)
        if purpose and purpose.strip():
            self._action("request", {"agent": "owner", "resources": ["studio:control"], "purpose": purpose.strip(), "ttl_seconds": 300})

    def _new_task(self):
        title = simpledialog.askstring("New work item", "Describe the work item:", parent=self.root)
        if title and title.strip():
            self._action("task", {"agent": "owner", "title": title.strip(), "status": "queued", "scopes": []})

    def _quit(self):
        if messagebox.askyesno("Quit Agent Bridge", "Close the window and its optional HTTP service?\n\nHistory and resource holds stay saved. Local agent commands continue to work. Reopen the launcher to watch the conversation again.", parent=self.root):
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.root.destroy()

    def run(self):
        self.root.mainloop()
