"""ClaudeRunner dashboard (Tkinter).

    pythonw dashboard.py      (or double-click start_dashboard.bat)
"""
import os
import re
import sys
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, simpledialog, ttk

from claude_runner.channel import fmt_duration
from claude_runner.config import ROOT, ConfigError, is_elevated
from claude_runner.manager import RunnerManager

REFRESH_MS = 700
C = {
    "bg": "#1b1d23", "panel": "#23262e", "field": "#2c3039", "border": "#3a3f4b",
    "fg": "#e4e6eb", "muted": "#8b93a1", "accent": "#5b9cf5",
    "ok": "#4cc38a", "warn": "#f0b429", "bad": "#ef5350", "admin": "#ff6b6b",
}
FONT = ("Segoe UI", 10)
MONO = ("Cascadia Mono", 9) if os.name == "nt" else ("Courier", 9)
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")
UI_SCALE = 1.0  # set from the real font size once Tk is up (high-DPI screens)


def px(n):
    return int(n * UI_SCALE)


def open_path(path):
    if os.name == "nt" and Path(path).exists():
        os.startfile(str(path))


def get_path(data, path):
    for key in path:
        data = data[key]
    return data


def set_path(data, path, value):
    for key in path[:-1]:
        data = data[key]
    data[path[-1]] = value


class Form:
    """Small label/field grid bound to a channel config dict."""

    def __init__(self, parent, fields):
        self.vars = {}
        parent.columnconfigure(1, weight=1)
        for row, (kind, label, path, hint) in enumerate(fields):
            if kind == "bool":
                var = tk.BooleanVar()
                ttk.Checkbutton(parent, text=label, variable=var).grid(row=row, column=0, columnspan=2, sticky="w", pady=3)
            else:
                var = tk.StringVar()
                ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3, padx=(0, 10))
                ttk.Entry(parent, textvariable=var, width=12 if kind in ("int", "float", "time") else 30).grid(
                    row=row, column=1, sticky="w" if kind in ("int", "float", "time") else "ew", pady=3)
            if hint:
                ttk.Label(parent, text=hint, style="Muted.TLabel").grid(row=row, column=2, sticky="w", padx=8)
            self.vars[path] = (kind, label, var)

    def load(self, cfg):
        for path, (kind, _, var) in self.vars.items():
            value = get_path(cfg, path)
            if kind == "list":
                var.set(", ".join(value))
            elif kind == "bool":
                var.set(bool(value))
            elif kind == "float":
                var.set(f"{float(value):g}")
            else:
                var.set(str(value))

    def apply(self, cfg):
        """Write form values into cfg; raises ValueError with a readable message."""
        for path, (kind, label, var) in self.vars.items():
            raw = var.get()
            if kind == "bool":
                value = bool(raw)
            elif kind == "list":
                value = [x.strip() for x in str(raw).split(",") if x.strip()]
            elif kind in ("int", "float"):
                try:
                    value = int(raw) if kind == "int" else float(raw)
                except ValueError:
                    raise ValueError(f"{label}: enter a number")
                if value < 0:
                    raise ValueError(f"{label}: must be 0 or more")
            elif kind == "time":
                value = raw.strip()
                if value and not TIME_RE.match(value):
                    raise ValueError(f"{label}: use 24h HH:MM, or leave blank")
            else:
                value = raw.strip()
            set_path(cfg, path, value)


class ChannelPanel(ttk.Frame):
    def __init__(self, master, app, channel):
        super().__init__(master, padding=10)
        self.app = app
        self.channel = channel
        self._log_seq = -1
        self._history_len = -1
        self._live_sig = None

        self._build_status()
        self._build_actions()
        body = ttk.PanedWindow(self, orient="horizontal")
        body.grid(row=2, column=0, sticky="nsew", pady=(10, 0))
        self.rowconfigure(2, weight=1)
        self.columnconfigure(0, weight=1)
        body.add(self._build_settings(body), weight=2)
        body.add(self._build_activity(body), weight=3)
        self.reload_settings()

    # ---- layout -----------------------------------------------------------
    def _build_status(self):
        box = ttk.Frame(self, style="Card.TFrame", padding=10)
        box.grid(row=0, column=0, sticky="ew")
        for i in range(4):
            box.columnconfigure(i, weight=1)
        self.lbl_watch = ttk.Label(box, style="Big.TLabel")
        self.lbl_lock = ttk.Label(box, style="Big.TLabel")
        self.lbl_mode = ttk.Label(box, style="Big.TLabel")
        self.lbl_queue = ttk.Label(box, style="Big.TLabel")
        for i, w in enumerate((self.lbl_watch, self.lbl_lock, self.lbl_mode, self.lbl_queue)):
            w.grid(row=0, column=i, sticky="w")
        self.lbl_detail = ttk.Label(box, style="CardMuted.TLabel")
        self.lbl_detail.grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.lbl_current = ttk.Label(box, style="Card.TLabel")
        self.lbl_current.grid(row=2, column=0, columnspan=4, sticky="w", pady=(2, 0))

    def _build_actions(self):
        bar = ttk.Frame(self)
        bar.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.btn_start = ttk.Button(bar, text="▶ Start watcher", style="Accent.TButton", command=self.start)
        self.btn_stop = ttk.Button(bar, text="■ Stop watcher", command=self.stop)
        self.btn_kill = ttk.Button(bar, text="✖ Kill job", style="Danger.TButton", command=self.kill)
        self.btn_claim = ttk.Button(bar, text="Claim for project…", command=self.claim)
        self.btn_clear = ttk.Button(bar, text="Clear channel", style="Danger.TButton", command=self.clear)
        for w in (self.btn_start, self.btn_stop, self.btn_kill, self.btn_claim, self.btn_clear):
            w.pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Rejected", command=lambda: open_path(self.channel.rejected_dir)).pack(side="right")
        ttk.Button(bar, text="Output", command=lambda: open_path(self.channel.output_dir)).pack(side="right", padx=6)
        ttk.Button(bar, text="Input", command=lambda: open_path(self.channel.input_dir)).pack(side="right")

    def _build_settings(self, parent):
        nb = ttk.Notebook(parent)

        # Auto-disconnect
        tab = ttk.Frame(nb, padding=10)
        nb.add(tab, text="Auto-disconnect")
        ttk.Label(tab, text="Stop watching when any enabled rule hits (0 / blank = off).\n"
                            "Rules are checked between jobs — a running job is never cut off.",
                  style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        grid = ttk.Frame(tab)
        grid.pack(fill="x")
        self.form_ad = Form(grid, [
            ("float", "Idle timeout (min)", ("auto_disconnect", "idle_minutes"), "no jobs for this long"),
            ("float", "Max session (min)", ("auto_disconnect", "max_session_minutes"), "after starting"),
            ("int", "Max jobs", ("auto_disconnect", "max_jobs"), "per session"),
            ("time", "Stop at (HH:MM)", ("auto_disconnect", "stop_at"), "24h clock"),
            ("bool", "Stop when the queue is empty (after ≥1 job)", ("auto_disconnect", "stop_when_queue_empty"), ""),
            ("bool", "Stop after a job fails", ("auto_disconnect", "stop_on_error"), ""),
        ])
        self._save_row(tab, self.form_ad)

        # Permissions
        tab = ttk.Frame(nb, padding=10)
        nb.add(tab, text="Permissions")
        self.var_admin = tk.BooleanVar()
        ttk.Checkbutton(tab, text="ADMIN MODE  (jobs run in an elevated / admin PowerShell)",
                        style="Admin.TCheckbutton", variable=self.var_admin,
                        command=self.toggle_admin).pack(anchor="w")
        self.lbl_admin_note = ttk.Label(tab, style="Muted.TLabel", wraplength=px(460), justify="left")
        self.lbl_admin_note.pack(anchor="w", pady=(2, 8))
        perm_fields = lambda p: [  # noqa: E731
            ("list", "Allowed shells", ("permissions", p, "allowed_shells"), "e.g. powershell, gitbash"),
            ("str", "Execution policy", ("permissions", p, "execution_policy"), "RemoteSigned / Bypass"),
            ("int", "Max runtime (sec)", ("permissions", p, "max_runtime_sec"), "0 = unlimited"),
            ("bool", "Run elevated (UAC)", ("permissions", p, "elevated"), ""),
            ("bool", "Allow inline commands (JSON jobs)", ("permissions", p, "allow_inline_commands"), ""),
            ("bool", "Allow custom working dir", ("permissions", p, "allow_custom_cwd"), ""),
            ("bool", "Inherit full environment", ("permissions", p, "inherit_env"), ""),
        ]
        user_box = ttk.LabelFrame(tab, text=" User profile (admin OFF) ", padding=8)
        user_box.pack(fill="x")
        self.form_user = Form(user_box, perm_fields("user"))
        admin_box = ttk.LabelFrame(tab, text=" Admin profile (admin ON) ", padding=8)
        admin_box.pack(fill="x", pady=(8, 0))
        self.form_admin = Form(admin_box, perm_fields("admin"))
        self._save_row(tab, self.form_user, self.form_admin)

        # General
        tab = ttk.Frame(nb, padding=10)
        nb.add(tab, text="General")
        grid = ttk.Frame(tab)
        grid.pack(fill="x")
        self.form_gen = Form(grid, [
            ("float", "Poll interval (sec)", ("poll_interval_sec",), ""),
            ("float", "Auto-release lock (min idle)", ("auto_release_idle_min",), "0 = only manual clear"),
            ("bool", "Require <project>__ file names", ("require_project_tag",), ""),
            ("bool", "Release lock when watcher stops (queue empty)", ("release_on_disconnect",), ""),
            ("bool", "Start this watcher when the dashboard opens", ("autostart",), ""),
        ])
        ttk.Label(tab, text=f"Folder: {self.channel.root}", style="Muted.TLabel").pack(anchor="w", pady=(10, 0))
        self._save_row(tab, self.form_gen)
        return nb

    def _save_row(self, parent, *forms):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(12, 0))
        ttk.Button(row, text="Save", style="Accent.TButton", command=lambda: self.save(*forms)).pack(side="left")
        ttk.Button(row, text="Revert", command=self.reload_settings).pack(side="left", padx=6)

    def _build_activity(self, parent):
        nb = ttk.Notebook(parent)
        tab = ttk.Frame(nb)
        nb.add(tab, text="Jobs")
        cols = ("time", "project", "job", "status", "exit", "duration", "mode")
        self.jobs = ttk.Treeview(tab, columns=cols, show="headings", height=8)
        for col, width in zip(cols, (140, 100, 170, 70, 50, 70, 60)):
            self.jobs.heading(col, text=col.title())
            self.jobs.column(col, width=px(width), anchor="w", stretch=col == "job")
        for tag, color in (("ok", C["ok"]), ("failed", C["bad"]), ("rejected", C["warn"]), ("other", C["bad"])):
            self.jobs.tag_configure(tag, foreground=color)
        sb = ttk.Scrollbar(tab, orient="vertical", command=self.jobs.yview)
        self.jobs.configure(yscrollcommand=sb.set)
        self.jobs.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.jobs.bind("<Double-1>", self._open_job)

        self.txt_log = self._text_tab(nb, "Log")
        self.txt_live = self._text_tab(nb, "Live output")
        return nb

    def _text_tab(self, nb, title):
        frame = ttk.Frame(nb)
        nb.add(frame, text=title)
        txt = tk.Text(frame, bg=C["panel"], fg=C["fg"], insertbackground=C["fg"], relief="flat",
                      font=MONO, wrap="none", state="disabled", padx=6, pady=4)
        sb = ttk.Scrollbar(frame, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        return txt

    # ---- actions ----------------------------------------------------------
    def start(self):
        self.channel.start()

    def stop(self):
        if self.channel.current and not messagebox.askyesno(
                "Stop watcher", "A job is running. The watcher will stop after it finishes.\n\nContinue?"):
            return
        self.channel.stop()

    def kill(self):
        cur = self.channel.current
        if cur and messagebox.askyesno("Kill job", f"Kill {cur['project']}/{cur['name']} on {self.channel.name}?"):
            self.channel.kill_current()

    def claim(self):
        project = simpledialog.askstring("Claim channel", f"Project that should own {self.channel.name}:", parent=self)
        if project:
            ok, msg = self.channel.claim(project.strip())
            if not ok:
                messagebox.showwarning("Claim channel", msg)

    def clear(self):
        snap = self.channel.snapshot()
        owner = (snap["lock"] or {}).get("project", "nobody")
        msg = f"Release {self.channel.name} from '{owner}'?"
        if snap["pending"]:
            msg += f"\n\n{snap['pending']} queued file(s) will be moved to rejected/."
        if messagebox.askyesno("Clear channel", msg):
            ok, err = self.channel.clear()
            if not ok:
                messagebox.showwarning("Clear channel", err)

    def toggle_admin(self):
        enable = self.var_admin.get()
        if enable and not messagebox.askyesno(
                "Enable admin mode",
                f"Enable ADMIN permissions on {self.channel.name}?\n\n"
                "New jobs will use the admin profile (elevated PowerShell, wider limits)."):
            self.var_admin.set(False)
            return
        self.app.settings.set_admin(self.channel.name, enable)
        self.channel.log(f"Admin mode {'ON' if enable else 'OFF'}")

    def save(self, *forms):
        cfg = self.channel.cfg
        try:
            for form in forms:
                form.apply(cfg)
        except ValueError as e:
            messagebox.showerror("Invalid setting", str(e))
            return
        self.app.settings.replace_channel(self.channel.name, cfg)
        self.channel.log("Settings saved")

    def reload_settings(self):
        cfg = self.channel.cfg
        for form in (self.form_ad, self.form_user, self.form_admin, self.form_gen):
            form.load(cfg)
        self.var_admin.set(bool(cfg["permissions"]["admin_enabled"]))

    def _open_job(self, _event):
        sel = self.jobs.selection()
        if sel:
            open_path(sel[0].split("|", 1)[1])

    # ---- refresh ----------------------------------------------------------
    def refresh(self, snap):
        cur = snap["current"]
        if snap["watching"]:
            up = fmt_duration(time.time() - snap["started_at"])
            self.lbl_watch.configure(text=f"● WATCHING  {up}", foreground=C["ok"])
        else:
            self.lbl_watch.configure(text="○ STOPPED", foreground=C["muted"])
        lock = snap["lock"]
        if lock:
            since = datetime.fromtimestamp(lock["since"]).strftime("%H:%M") if lock.get("since") else "?"
            self.lbl_lock.configure(text=f"LOCKED: {lock.get('project')}  (since {since})", foreground=C["warn"])
        else:
            self.lbl_lock.configure(text="FREE", foreground=C["ok"])
        admin = snap["mode"] == "admin"
        self.lbl_mode.configure(text="⚠ ADMIN" if admin else "USER", foreground=C["admin"] if admin else C["fg"])
        self.lbl_queue.configure(text=f"Queue: {snap['pending']}",
                                 foreground=C["accent"] if snap["pending"] else C["fg"])
        t = snap["totals"]
        stopped = "" if snap["watching"] else f"   ·   last stop: {snap['stop_reason']}"
        self.lbl_detail.configure(
            text=f"Auto-disconnect: {snap['auto_disconnect']}   ·   session jobs: {snap['session_jobs']}   ·   "
                 f"total ok {t['ok']} / failed {t['failed']} / rejected {t['rejected']}{stopped}")
        if cur:
            self.lbl_current.configure(
                text=f"Running: {cur['project']}/{cur['name']}  [{cur['profile']} · {cur.get('shell', '?')}]  "
                     f"{fmt_duration(time.time() - cur['started'])}", foreground=C["accent"])
        else:
            self.lbl_current.configure(text="Idle", foreground=C["muted"])

        self.btn_start.state(["disabled"] if snap["watching"] else ["!disabled"])
        self.btn_stop.state(["!disabled"] if snap["watching"] else ["disabled"])
        self.btn_kill.state(["!disabled"] if cur else ["disabled"])
        self.btn_claim.state(["disabled"] if lock else ["!disabled"])
        self.btn_clear.state(["!disabled"] if (lock or snap["pending"]) else ["disabled"])
        note = ("Admin jobs open a UAC prompt (dashboard is not elevated)."
                if not self.app.elevated else "Dashboard is elevated: admin jobs need no prompt.")
        if self.app.elevated:
            note += "  Note: user-mode jobs also run elevated while the dashboard is."
        self.lbl_admin_note.configure(text=note)

        if snap["log_seq"] != self._log_seq:
            self._log_seq = snap["log_seq"]
            self._set_text(self.txt_log, "\n".join(snap["logs"]))
        if len(snap["history"]) != self._history_len or snap["history"][-1:] != getattr(self, "_last_hist", None):
            self._history_len = len(snap["history"])
            self._last_hist = snap["history"][-1:]
            self.jobs.delete(*self.jobs.get_children())
            for i, h in enumerate(reversed(snap["history"])):
                status = h.get("status", "?")
                tag = status if status in ("ok", "failed", "rejected") else "other"
                dur = fmt_duration(h.get("duration_sec") or 0)
                self.jobs.insert("", "end", iid=f"{i}|{h.get('out_dir', '')}", tags=(tag,), values=(
                    (h.get("started") or "").replace("T", " "), h.get("project"), h.get("job"), status,
                    "" if h.get("exit_code") is None else h.get("exit_code"), dur, h.get("profile")))
        self._refresh_live(cur)

    def _refresh_live(self, cur):
        if not cur:
            if self._live_sig is not None:
                self._live_sig = None
            return
        out = Path(cur["out_dir"])
        parts, sig = [], [cur["id"]]
        for name in ("stdout.log", "stderr.log", "launcher.log"):
            p = out / name
            try:
                size = p.stat().st_size
            except OSError:
                continue
            sig.append(size)
            if size:
                with open(p, "rb") as f:
                    f.seek(max(0, size - 20000))
                    parts.append(f"── {name} ──\n" + f.read().decode("utf-8", "replace"))
        if sig != self._live_sig:
            self._live_sig = sig
            self._set_text(self.txt_live, "\n".join(parts) or "(no output yet)")

    @staticmethod
    def _set_text(widget, text):
        at_bottom = widget.yview()[1] >= 0.999
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("end", text)
        widget.configure(state="disabled")
        if at_bottom:
            widget.see("end")


class Dashboard(tk.Tk):
    def __init__(self, manager):
        super().__init__()
        self.manager = manager
        self.settings = manager.config
        self.elevated = is_elevated()
        self.title("ClaudeRunner" + ("  [Administrator]" if self.elevated else ""))
        global UI_SCALE
        UI_SCALE = max(1.0, tkfont.Font(family=FONT[0], size=FONT[1]).metrics("linespace") / 17)
        w = min(px(1320), int(self.winfo_screenwidth() * 0.94))
        h = min(px(880), int(self.winfo_screenheight() * 0.9))
        self.geometry(f"{w}x{h}+{(self.winfo_screenwidth() - w) // 2}+{max(0, (self.winfo_screenheight() - h) // 3)}")
        self.minsize(min(w, px(1000)), min(h, px(640)))
        self.configure(bg=C["bg"])
        self._style()

        header = ttk.Frame(self, padding=(12, 10))
        header.pack(fill="x")
        ttk.Label(header, text="ClaudeRunner", style="Title.TLabel").pack(side="left")
        self.lbl_summary = ttk.Label(header, style="Muted.TLabel")
        self.lbl_summary.pack(side="left", padx=16)
        for text, cmd, style in (("Open folder", lambda: open_path(ROOT), "TButton"),
                                 ("+ Add channel", self.add_channel, "TButton"),
                                 ("■ Stop all", self.stop_all, "TButton"),
                                 ("▶ Start all", manager.start_all, "Accent.TButton")):
            ttk.Button(header, text=text, command=cmd, style=style).pack(side="right", padx=(6, 0))
        if not self.elevated and os.name == "nt":
            ttk.Button(header, text="Restart as admin", command=self.restart_elevated).pack(side="right", padx=(6, 0))

        cols = ("watcher", "lock", "mode", "queue", "running", "ok", "failed", "rejected", "auto")
        heads = ("Watcher", "Project lock", "Mode", "Queue", "Running job", "OK", "Failed", "Rejected", "Auto-disconnect")
        self.overview = ttk.Treeview(self, columns=cols, show="tree headings", height=len(manager.channels))
        self.overview.heading("#0", text="Channel")
        self.overview.column("#0", width=px(90), stretch=False)
        for col, head, width in zip(cols, heads, (110, 150, 60, 55, 200, 45, 55, 65, 240)):
            self.overview.heading(col, text=head)
            self.overview.column(col, width=px(width), anchor="w", stretch=col in ("running", "auto"))
        self.overview.tag_configure("watching", foreground=C["ok"])
        self.overview.tag_configure("stopped", foreground=C["muted"])
        self.overview.tag_configure("admin", foreground=C["admin"])
        self.overview.pack(fill="x", padx=12)
        self.overview.bind("<<TreeviewSelect>>", self._select_from_overview)

        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=12)
        self.panels = {}
        for name in manager.channels:
            self._add_panel(name)

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        manager.autostart()
        self.after(100, self.refresh)

    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=C["bg"], foreground=C["fg"], fieldbackground=C["field"],
                    bordercolor=C["border"], lightcolor=C["border"], darkcolor=C["border"],
                    troughcolor=C["panel"], font=FONT, insertcolor=C["fg"])
        s.configure("TFrame", background=C["bg"])
        s.configure("Card.TFrame", background=C["panel"])
        s.configure("TLabel", background=C["bg"], foreground=C["fg"])
        s.configure("Card.TLabel", background=C["panel"])
        s.configure("CardMuted.TLabel", background=C["panel"], foreground=C["muted"])
        s.configure("Big.TLabel", background=C["panel"], font=("Segoe UI Semibold", 12))
        s.configure("Title.TLabel", font=("Segoe UI Semibold", 16))
        s.configure("Muted.TLabel", foreground=C["muted"])
        s.configure("TLabelframe", background=C["bg"], bordercolor=C["border"])
        s.configure("TLabelframe.Label", background=C["bg"], foreground=C["muted"])
        s.configure("TCheckbutton", background=C["bg"], foreground=C["fg"], indicatorbackground=C["field"])
        s.map("TCheckbutton", background=[("active", C["bg"])], indicatorbackground=[("selected", C["accent"])])
        s.configure("Admin.TCheckbutton", foreground=C["admin"], font=("Segoe UI Semibold", 11))
        s.map("Admin.TCheckbutton", background=[("active", C["bg"])], indicatorbackground=[("selected", C["admin"])])
        s.configure("TEntry", fieldbackground=C["field"], foreground=C["fg"])
        s.configure("TButton", background=C["field"], foreground=C["fg"], padding=(10, 4), borderwidth=0)
        s.map("TButton", background=[("disabled", C["panel"]), ("active", C["border"])],
              foreground=[("disabled", C["muted"])])
        s.configure("Accent.TButton", background=C["accent"], foreground="#ffffff")
        s.map("Accent.TButton", background=[("disabled", C["panel"]), ("active", "#4a86d8")])
        s.configure("Danger.TButton", background="#5a2a2c", foreground="#ffd7d7")
        s.map("Danger.TButton", background=[("disabled", C["panel"]), ("active", "#7a3236")])
        s.configure("TNotebook", background=C["bg"], borderwidth=0)
        s.configure("TNotebook.Tab", background=C["panel"], foreground=C["muted"], padding=(14, 5))
        s.map("TNotebook.Tab", background=[("selected", C["field"])], foreground=[("selected", C["fg"])])
        s.configure("Treeview", background=C["panel"], fieldbackground=C["panel"], foreground=C["fg"],
                    rowheight=px(24))
        s.configure("Treeview.Heading", background=C["field"], foreground=C["muted"], relief="flat")
        s.map("Treeview", background=[("selected", "#34445e")])
        s.configure("TPanedwindow", background=C["bg"])

    def _add_panel(self, name):
        panel = ChannelPanel(self.tabs, self, self.manager.channels[name])
        self.tabs.add(panel, text=f"  {name}  ")
        self.panels[name] = panel
        self.overview.insert("", "end", iid=name, text=name)
        self.overview.configure(height=min(len(self.panels), 8))

    def _select_from_overview(self, _event):
        sel = self.overview.selection()
        if sel and sel[0] in self.panels:
            self.tabs.select(self.panels[sel[0]])

    def add_channel(self):
        name = simpledialog.askstring("Add channel", "Channel name (blank = next chN):", parent=self)
        if name is None:
            return
        try:
            name = self.manager.add_channel(name.strip() or None)
        except ConfigError as e:
            messagebox.showerror("Add channel", str(e))
            return
        self._add_panel(name)
        self.tabs.select(self.panels[name])

    def stop_all(self):
        self.manager.stop_all()

    def restart_elevated(self):
        if self.manager.any_running_job():
            messagebox.showwarning("Restart as admin", "Wait for running jobs to finish first.")
            return
        import ctypes
        exe = sys.executable
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, f'"{Path(__file__).resolve()}"', str(ROOT), 1)
        if rc > 32:
            self.manager.stop_all(reason="dashboard restarted as admin")
            self.manager.join_all(5)
            self.destroy()

    def refresh(self):
        watching = locked = running = 0
        for name, panel in self.panels.items():
            snap = panel.channel.snapshot()
            try:
                panel.refresh(snap)
            except tk.TclError:
                continue
            watching += snap["watching"]
            locked += bool(snap["lock"])
            running += bool(snap["current"])
            cur = snap["current"]
            t = snap["totals"]
            tag = "admin" if snap["mode"] == "admin" else ("watching" if snap["watching"] else "stopped")
            self.overview.item(name, tags=(tag,), values=(
                "● watching" if snap["watching"] else "○ stopped",
                f"locked: {snap['lock'].get('project')}" if snap["lock"] else "free",
                snap["mode"].upper(), snap["pending"],
                f"{cur['project']}/{cur['name']}" if cur else "",
                t["ok"], t["failed"], t["rejected"], snap["auto_disconnect"]))
        self.lbl_summary.configure(
            text=f"{len(self.panels)} channels  ·  {watching} watching  ·  {locked} locked  ·  {running} running"
                 + ("  ·  ELEVATED" if self.elevated else ""))
        self.after(REFRESH_MS, self.refresh)

    def on_close(self):
        if self.manager.any_running_job():
            if not messagebox.askyesno("Quit", "Jobs are still running. Kill them and quit?"):
                return
            self.manager.stop_all(kill=True, reason="dashboard closed")
        else:
            self.manager.stop_all(reason="dashboard closed")
        self.manager.join_all(5)
        self.destroy()


def main():
    if os.name == "nt":
        try:  # crisp text on high-DPI screens instead of a blurry bitmap-scaled window
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    try:
        manager = RunnerManager()
    except ConfigError as e:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("ClaudeRunner", str(e))
        return 1
    Dashboard(manager).mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
