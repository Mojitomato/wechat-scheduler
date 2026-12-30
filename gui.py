"""微信定时消息 —— 图形界面（tkinter）。"""
from __future__ import annotations

import copy
import logging
import os
import queue
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Dict, List, Optional

import uiautomation as auto

import app
import wechat
from scheduler import ConfigError, Task
from time_fields import TimeFields, TimeList

APP_TITLE = "微信定时消息"
FONT = ("Microsoft YaHei UI", 10)
MSG_SEP = "---"

TYPE_LABELS = {"once": "一次性", "daily": "每天", "weekly": "每周", "monthly": "每月", "interval": "每隔 N 分钟"}
LABEL_TYPES = {v: k for k, v in TYPE_LABELS.items()}
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

log = logging.getLogger("gui")


def _split(s: str) -> List[str]:
    for sep in ("，", "、", ";", "；", "\n"):
        s = s.replace(sep, ",")
    return [x.strip() for x in s.split(",") if x.strip()]


def _as_list(v) -> list:
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


# ---------------------------------------------------------------------------
# 日志 -> 界面
# ---------------------------------------------------------------------------
class QueueHandler(logging.Handler):
    def __init__(self, q: "queue.Queue[str]"):
        super().__init__()
        self.q = q

    def emit(self, record):
        try:
            self.q.put_nowait(self.format(record))
        except Exception:
            pass


def setup_logging(q: "queue.Queue[str]") -> None:
    log_dir = app.BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(log_dir / "wechat-scheduler.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    qh = QueueHandler(q)
    qh.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    root.addHandler(fh)
    root.addHandler(qh)
    for noisy in ("PIL", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# 任务编辑对话框
# ---------------------------------------------------------------------------
class TaskDialog(tk.Toplevel):
    def __init__(self, master, raw: Optional[Dict[str, Any]], existing_names: List[str], grace: float = 120):
        super().__init__(master)
        self.grace = float(grace)
        self.title("编辑任务" if raw else "新建任务")
        self.transient(master)
        self.resizable(True, True)
        self.result: Optional[Dict[str, Any]] = None
        self.existing_names = existing_names
        raw = copy.deepcopy(raw) if raw else {
            "name": "", "enabled": True, "targets": [], "messages": [],
            "schedule": {"type": "daily", "time": ["08:00"]},
        }
        sch = raw.get("schedule") or {}

        f = ttk.Frame(self, padding=12)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        r = 0

        ttk.Label(f, text="任务名称").grid(row=r, column=0, sticky="w", pady=4)
        self.v_name = tk.StringVar(value=raw.get("name", ""))
        ttk.Entry(f, textvariable=self.v_name).grid(row=r, column=1, sticky="ew", pady=4)
        self.v_enabled = tk.BooleanVar(value=bool(raw.get("enabled", True)))
        ttk.Checkbutton(f, text="启用", variable=self.v_enabled).grid(row=r, column=2, padx=(8, 0))
        r += 1

        ttk.Label(f, text="发送对象").grid(row=r, column=0, sticky="w", pady=4)
        self.v_targets = tk.StringVar(value="，".join(_as_list(raw.get("targets") or raw.get("to"))))
        ttk.Entry(f, textvariable=self.v_targets).grid(row=r, column=1, columnspan=2, sticky="ew", pady=4)
        r += 1
        ttk.Label(f, text="多个用逗号分隔；必须与微信中的备注名 / 群名【完全一致】", foreground="#888").grid(
            row=r, column=1, columnspan=2, sticky="w")
        r += 1

        ttk.Label(f, text="消息内容").grid(row=r, column=0, sticky="nw", pady=4)
        self.t_msg = tk.Text(f, height=7, width=60, font=FONT, wrap="word", undo=True)
        self.t_msg.grid(row=r, column=1, columnspan=2, sticky="nsew", pady=4)
        f.rowconfigure(r, weight=1)
        msgs = [str(m) for m in _as_list(raw.get("messages") or raw.get("message"))]
        self.t_msg.insert("1.0", f"\n{MSG_SEP}\n".join(msgs))
        r += 1
        ttk.Label(f, text=f"多条消息之间用单独一行 {MSG_SEP} 分隔；可用占位符 {{date}} {{time}} {{datetime}} {{weekday}}",
                  foreground="#888").grid(row=r, column=1, columnspan=2, sticky="w")
        r += 1

        ttk.Label(f, text="附件").grid(row=r, column=0, sticky="nw", pady=4)
        ff = ttk.Frame(f)
        ff.grid(row=r, column=1, columnspan=2, sticky="ew", pady=4)
        ff.columnconfigure(0, weight=1)
        self.lb_files = tk.Listbox(ff, height=3, font=FONT)
        self.lb_files.grid(row=0, column=0, rowspan=2, sticky="ew")
        for p in _as_list(raw.get("files")):
            self.lb_files.insert("end", p)
        ttk.Button(ff, text="添加文件", command=self._add_files).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(ff, text="移除", command=self._del_file).grid(row=1, column=1, padx=(6, 0))
        r += 1

        ttk.Separator(f).grid(row=r, column=0, columnspan=3, sticky="ew", pady=8)
        r += 1

        ttk.Label(f, text="计划类型").grid(row=r, column=0, sticky="w", pady=4)
        self.v_type = tk.StringVar(value=TYPE_LABELS.get(str(sch.get("type", "daily")), "每天"))
        cb = ttk.Combobox(f, textvariable=self.v_type, values=list(TYPE_LABELS.values()), state="readonly", width=14)
        cb.grid(row=r, column=1, sticky="w", pady=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self._show_type())
        r += 1

        # 各类型的输入项
        self.sf = ttk.Frame(f)
        self.sf.grid(row=r, column=0, columnspan=3, sticky="ew")
        self.sf.columnconfigure(1, weight=1)
        r += 1
        default_once = (datetime.now() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
        self.at = TimeList(self.sf, _as_list(sch.get("at")) or [default_once], dated=True)
        self.times = TimeList(self.sf, _as_list(sch.get("time")) or ["08:00"])
        days = [int(x) for x in _as_list(sch.get("days")) if str(x).isdigit()]
        self.v_week = [tk.BooleanVar(value=(i + 1) in days) for i in range(7)]
        self.v_mdays = tk.StringVar(value="，".join(str(d) for d in days) if sch.get("type") == "monthly" else "1")
        self.v_minutes = tk.StringVar(value=str(sch.get("minutes", 60)))
        between = _as_list(sch.get("between"))
        self.period = ttk.Frame(self.sf)
        self.limited = tk.BooleanVar(value=len(between) == 2)
        ttk.Checkbutton(self.period, text="限定时段", variable=self.limited,
                        command=self._toggle_period).pack(side="left", padx=(0, 6))
        self.start_time = TimeFields(self.period, between[0] if self.limited.get() else "08:00")
        self.end_time = TimeFields(self.period, between[1] if self.limited.get() else "18:00")
        self.start_time.pack(side="left")
        ttk.Label(self.period, text=" 至 ").pack(side="left")
        self.end_time.pack(side="left")
        self._toggle_period()
        self._show_type()

        ttk.Label(f, text="随机延迟(秒)").grid(row=r, column=0, sticky="w", pady=4)
        self.v_jitter = tk.StringVar(value=str(raw.get("jitter", 0)))
        ttk.Spinbox(f, from_=0, to=3600, textvariable=self.v_jitter, width=8).grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(f, text="在计划时间后随机延迟 0~N 秒再发送，0 表示准时", foreground="#888").grid(
            row=r, column=1, columnspan=2, sticky="w")
        r += 1

        bf = ttk.Frame(f)
        bf.grid(row=r, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(bf, text="保存", command=self._ok).pack(side="left", padx=4)
        ttk.Button(bf, text="取消", command=self.destroy).pack(side="left")

        self.bind("<Escape>", lambda e: self.destroy())
        self.grab_set()
        self.geometry(f"+{master.winfo_rootx() + 80}+{master.winfo_rooty() + 40}")
        self.wait_visibility()
        self.focus_set()

    def _toggle_period(self):
        for fields in (self.start_time, self.end_time):
            fields.enable(self.limited.get())

    def _show_type(self):
        for w in self.sf.winfo_children():
            if w in (self.at, self.times, self.period):
                w.grid_remove()
            else:
                w.destroy()
        t = LABEL_TYPES[self.v_type.get()]
        hint = lambda row, text: ttk.Label(self.sf, text=text, foreground="#888").grid(
            row=row, column=1, columnspan=2, sticky="w")
        if t == "once":
            ttk.Label(self.sf, text="发送时间").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 22))
            self.at.grid(row=0, column=1, sticky="w")
            hint(1, "24 小时制 · 分段输入或下拉选择")
            return
        row = 0
        if t == "weekly":
            ttk.Label(self.sf, text="星期").grid(row=row, column=0, sticky="w", pady=4)
            wf = ttk.Frame(self.sf)
            wf.grid(row=row, column=1, sticky="w")
            for i, v in enumerate(self.v_week):
                ttk.Checkbutton(wf, text=WEEKDAYS[i], variable=v).pack(side="left", padx=(0, 6))
            row += 1
        if t == "monthly":
            ttk.Label(self.sf, text="每月几号").grid(row=row, column=0, sticky="w", pady=4)
            ttk.Entry(self.sf, textvariable=self.v_mdays).grid(row=row, column=1, sticky="ew")
            row += 1
            hint(row, "例如 1，15（当月没有的日期会跳过，如 2 月 30 号）")
            row += 1
        if t in ("daily", "weekly", "monthly"):
            ttk.Label(self.sf, text="时间").grid(row=row, column=0, sticky="w", pady=4, padx=(0, 22))
            self.times.grid(row=row, column=1, sticky="w")
            row += 1
            hint(row, "24 小时制 · 分段输入或下拉选择")
        if t == "interval":
            ttk.Label(self.sf, text="间隔(分钟)").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 8))
            ttk.Spinbox(self.sf, from_=1, to=10080, textvariable=self.v_minutes, width=8).grid(row=0, column=1, sticky="w")
            ttk.Label(self.sf, text="生效时段").grid(row=1, column=0, sticky="w", pady=4)
            self.period.grid(row=1, column=1, sticky="w")
            hint(2, "不勾选时全天生效。时间从每天 0 点开始按间隔对齐。")

    def _add_files(self):
        for p in filedialog.askopenfilenames(parent=self, title="选择要发送的文件"):
            self.lb_files.insert("end", p)

    def _del_file(self):
        for i in reversed(self.lb_files.curselection()):
            self.lb_files.delete(i)

    def _collect(self) -> Dict[str, Any]:
        t = LABEL_TYPES[self.v_type.get()]
        sch: Dict[str, Any] = {"type": t}
        if t == "once":
            sch["at"] = self.at.get()
        elif t in ("daily", "weekly", "monthly"):
            sch["time"] = self.times.get()
            if t == "weekly":
                sch["days"] = [i + 1 for i, v in enumerate(self.v_week) if v.get()]
            if t == "monthly":
                try:
                    sch["days"] = [int(x) for x in _split(self.v_mdays.get())]
                except ValueError:
                    raise ConfigError("每月几号应填写数字")
        else:
            try:
                sch["minutes"] = int(self.v_minutes.get())
            except ValueError:
                raise ConfigError("间隔分钟应填写数字")
            if self.limited.get():
                sch["between"] = [self.start_time.get(), self.end_time.get()]

        text = self.t_msg.get("1.0", "end").rstrip("\n")
        msgs, cur = [], []
        for line in text.split("\n"):
            if line.strip() == MSG_SEP:
                msgs.append("\n".join(cur))
                cur = []
            else:
                cur.append(line)
        msgs.append("\n".join(cur))
        msgs = [m.strip("\n") for m in msgs if m.strip()]

        try:
            jitter = int(self.v_jitter.get() or 0)
        except ValueError:
            raise ConfigError("随机延迟应填写数字")
        raw = {
            "name": self.v_name.get().strip(),
            "enabled": self.v_enabled.get(),
            "targets": _split(self.v_targets.get()),
            "messages": msgs,
        }
        files = list(self.lb_files.get(0, "end"))
        if files:
            raw["files"] = files
        if jitter:
            raw["jitter"] = jitter
        raw["schedule"] = sch
        return raw

    def _ok(self):
        try:
            raw = self._collect()
            if not raw["name"]:
                raise ConfigError("请填写任务名称")
            if raw["name"] in self.existing_names:
                raise ConfigError(f"任务名称「{raw['name']}」已存在")
            t = Task.parse(raw, 0)  # 校验
        except ConfigError as e:
            messagebox.showerror("无法保存", str(e), parent=self)
            return
        # 时间已过的提示（按“从未执行过”计算）
        if t.enabled:
            status = app.plan_task(t, {"grace_seconds": self.grace}, {})
            if status == "expired":
                if not messagebox.askyesno(
                        "时间已过", f"设定的时间已经过去超过 {self.grace:g} 秒，此任务不会发送。\n仍要保存吗？", parent=self):
                    return
            elif t.fire and t.fire <= datetime.now():
                messagebox.showinfo("时间已过", "设定的时间刚刚过去（在补发宽限时间内），启动定时后会立即补发。", parent=self)
        self.result = raw
        self.destroy()


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------
class MainWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.config_path = app.DEFAULT_CONFIG
        self.data = app.load_raw(self.config_path)
        self.log_q: "queue.Queue[str]" = queue.Queue()
        setup_logging(self.log_q)
        self._dirty_tree = False
        self.service = app.SchedulerService(self.config_path, on_update=self._mark_dirty)
        self.busy = False
        self._worker_done = threading.Event()
        self._worker_failures: List[tuple] = []
        self._worker_check_only = False
        self._last_refresh = time.time()

        root.title(APP_TITLE)
        root.geometry("1080x720")
        root.minsize(820, 560)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure(".", font=FONT)
        style.configure("Treeview", rowheight=28, font=FONT)
        style.configure("Treeview.Heading", font=(FONT[0], 10, "bold"))
        style.configure("Run.TLabel", foreground="#1a7f37", font=(FONT[0], 10, "bold"))
        style.configure("Stop.TLabel", foreground="#888888", font=(FONT[0], 10, "bold"))
        style.configure("Err.TLabel", foreground="#c62828", font=(FONT[0], 10, "bold"))

        self._build_toolbar()
        pw = ttk.PanedWindow(root, orient="vertical")
        pw.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        pw.add(self._build_tree(pw), weight=3)
        pw.add(self._build_bottom(pw), weight=2)

        self._refresh_tree()
        self.root.after(200, self._poll)
        log.info("就绪。进程 PID=%d，自动回睡=%s，配置文件：%s", os.getpid(),
                 "开启" if self._settings()["return_sleep"] and self._settings()["wake_enabled"] else "关闭",
                 self.config_path)

    # ---------- 布局 ----------
    def _build_toolbar(self):
        bar = ttk.Frame(self.root, padding=(10, 10, 10, 6))
        bar.pack(fill="x")
        ttk.Button(bar, text="新建任务", command=self._new).pack(side="left")
        ttk.Button(bar, text="编辑", command=self._edit).pack(side="left", padx=4)
        ttk.Button(bar, text="复制", command=self._copy).pack(side="left")
        ttk.Button(bar, text="删除", command=self._delete).pack(side="left", padx=4)
        ttk.Button(bar, text="启用/停用", command=self._toggle).pack(side="left")
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        self.btn_check = ttk.Button(bar, text="校验联系人", command=lambda: self._run_selected(check_only=True))
        self.btn_check.pack(side="left")
        self.btn_now = ttk.Button(bar, text="立即发送", command=lambda: self._run_selected(check_only=False))
        self.btn_now.pack(side="left", padx=4)

        self.btn_start = ttk.Button(bar, text="▶ 启动定时", command=self._toggle_service)
        self.btn_start.pack(side="right")
        self.v_dry = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="演练模式(不发送)", variable=self.v_dry).pack(side="right", padx=8)

        status = ttk.Frame(self.root, padding=(12, 0, 12, 6))
        status.pack(side="bottom", fill="x")
        self.lbl_status = ttk.Label(status, text="● 定时未启动", style="Stop.TLabel")
        self.lbl_status.pack(side="left")
        ttk.Label(status, text=f"配置：{self.config_path}", foreground="#888").pack(side="right")

    def _build_tree(self, parent):
        frame = ttk.Frame(parent)
        cols = ("enabled", "name", "targets", "schedule", "next", "content")
        self.tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="extended")
        heads = {"enabled": ("状态", 60), "name": ("任务名称", 150), "targets": ("发送对象", 170),
                 "schedule": ("计划", 200), "next": ("下次发送", 150), "content": ("内容", 300)}
        for c, (text, w) in heads.items():
            self.tree.heading(c, text=text)
            self.tree.column(c, width=w, anchor="center" if c in ("enabled", "next") else "w",
                             stretch=c == "content")
        self.tree.tag_configure("off", foreground="#999999")
        self.tree.tag_configure("err", foreground="#c62828")
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self._edit())
        self.tree.bind("<Delete>", lambda e: self._delete())
        return frame

    def _build_bottom(self, parent):
        nb = ttk.Notebook(parent)

        # 日志
        lf = ttk.Frame(nb, padding=6)
        self.txt_log = ScrolledText(lf, height=10, font=("Consolas", 10), state="disabled", wrap="word")
        self.txt_log.pack(fill="both", expand=True)
        self.txt_log.tag_configure("err", foreground="#c62828")
        self.txt_log.tag_configure("ok", foreground="#1a7f37")
        nb.add(lf, text="运行日志")

        # 快速发送
        qf = ttk.Frame(nb, padding=10)
        qf.columnconfigure(1, weight=1)
        ttk.Label(qf, text="发送对象").grid(row=0, column=0, sticky="w", pady=4)
        self.v_qto = tk.StringVar()
        ttk.Entry(qf, textvariable=self.v_qto).grid(row=0, column=1, sticky="ew", pady=4)
        ttk.Label(qf, text="备注名/群名需完全一致，多个用逗号分隔", foreground="#888").grid(row=0, column=2, padx=8)
        ttk.Label(qf, text="消息").grid(row=1, column=0, sticky="nw", pady=4)
        self.t_qmsg = tk.Text(qf, height=4, font=FONT, wrap="word")
        self.t_qmsg.grid(row=1, column=1, columnspan=2, sticky="nsew", pady=4)
        qf.rowconfigure(1, weight=1)
        qb = ttk.Frame(qf)
        qb.grid(row=2, column=1, columnspan=2, sticky="e")
        ttk.Button(qb, text="仅校验联系人", command=lambda: self._quick(True)).pack(side="left", padx=4)
        ttk.Button(qb, text="发送", command=lambda: self._quick(False)).pack(side="left")
        nb.add(qf, text="快速发送")

        nb.add(self._build_settings(nb), text="设置")
        return nb

    def _build_settings(self, parent):
        f = ttk.Frame(parent, padding=10)
        s = {**app.DEFAULT_SETTINGS, **(self.data.get("settings") or {})}
        self.sv: Dict[str, tk.Variable] = {}

        def rng(v):
            v = _as_list(v)
            return f"{v[0]}-{v[1]}" if len(v) == 2 else str(v[0])

        items = [
            ("hotkey", "微信唤出快捷键", tk.StringVar(value=s["hotkey"]), "与微信“设置-快捷键-显示/隐藏窗口”一致"),
            ("send_key", "发送键", tk.StringVar(value=s["send_key"]), "enter 或 ctrl+enter"),
            ("target_interval", "联系人间隔(秒)", tk.StringVar(value=rng(s["target_interval"])), "如 2-5 表示随机 2~5 秒"),
            ("grace_seconds", "补发宽限(秒)", tk.StringVar(value=str(s["grace_seconds"])),
             "计划时间已过去多久以内仍补发（含启动定时时），超过则不发送"),
            ("prepare_seconds", "提前准备(秒)", tk.StringVar(value=str(s["prepare_seconds"])),
             "提前 N 秒完成切窗和填字，卡准计划时间发送；0 关闭（0~90）"),
            ("retries", "立即重试次数", tk.StringVar(value=str(s["retries"])), "发送失败后马上重试几次"),
            ("retry_minutes", "延后重试时长(分钟)", tk.StringVar(value=str(s["retry_minutes"])),
             "定时发送失败（如微信未登录）后，在这段时间内继续重试；0 关闭"),
            ("retry_interval", "延后重试间隔(分钟)", tk.StringVar(value=str(s["retry_interval"])), "每隔多久重试一次"),
            ("idle_wait", "等待空闲(秒)", tk.StringVar(value=str(s["idle_wait"])), "您正在操作电脑时，等空闲 N 秒再发；0 关闭"),
        ]
        for i, (key, label, var, hint) in enumerate(items):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
            if key == "send_key":
                ttk.Combobox(f, textvariable=var, values=["enter", "ctrl+enter"], state="readonly", width=18).grid(
                    row=i, column=1, sticky="w", pady=3)
            else:
                ttk.Entry(f, textvariable=var, width=20).grid(row=i, column=1, sticky="w", pady=3)
            ttk.Label(f, text=hint, foreground="#888").grid(row=i, column=2, sticky="w", padx=10)
            self.sv[key] = var
        cf = ttk.Frame(f)
        cf.grid(row=len(items), column=0, columnspan=3, sticky="w", pady=6)
        for key, label in (("notify", "失败时弹出系统通知"), ("auto_stop", "无待发送任务时自动停止定时"),
                           ("wake_enabled", "提前 2 分钟唤醒电脑"), ("keep_awake", "关闭定时唤醒时阻止睡眠"), ("screenshot", "前台发送后截图"),
                           ("restore_focus", "发送后切回原窗口"),
                           ("return_sleep", "定时唤醒后，发送完成 30 秒后回睡")):
            v = tk.BooleanVar(value=bool(s[key]))
            i = len(self.sv) - len(items)
            ttk.Checkbutton(cf, text=label, variable=v).grid(row=i // 3, column=i % 3, sticky="w", padx=(0, 16))
            self.sv[key] = v
        ttk.Button(f, text="保存设置", command=self._save_settings).grid(row=len(items) + 1, column=0, sticky="w")
        return f

    # ---------- 数据 ----------
    @property
    def raw_tasks(self) -> List[Dict[str, Any]]:
        return self.data.setdefault("tasks", [])

    def _save(self) -> bool:
        try:
            app.save_raw(self.config_path, self.data)
            return True
        except (ConfigError, OSError) as e:
            messagebox.showerror("保存失败", str(e))
            self.data = app.load_raw(self.config_path)
            return False
        finally:
            self._refresh_tree()

    def _selected(self) -> List[int]:
        return sorted(int(i) for i in self.tree.selection())

    def _mark_dirty(self):
        self._dirty_tree = True  # 来自后台线程，交给 _poll 在主线程刷新

    def _refresh_tree(self):
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        now = datetime.now()
        running = self.service.running
        planned = {t.name: t.fire for t in self.service.tasks} if running else {}
        state = (self.service._state() if running else app.load_state())
        settings = self._settings()
        retries = self.service.retry_info() if running else {}
        for i, raw in enumerate(self.raw_tasks):
            try:
                t = Task.parse(raw, i)
                status = app.plan_task(t, settings, state, now)
                nxt = planned.get(t.name, t.fire) if running else t.fire
                if not t.enabled:
                    nxt_text = "—"
                elif t.name in retries:
                    r = retries[t.name]
                    nxt_text = f"失败，{r.next_at:%H:%M:%S} 重试"
                elif status == "done":
                    nxt_text = "已完成"
                elif status == "expired":
                    nxt_text = "已过期（不发送）"
                elif nxt and nxt <= now:
                    nxt_text = "立即补发"
                else:
                    nxt_text = nxt.strftime("%m-%d %H:%M:%S") if nxt else "—"
                content = " / ".join(m.replace("\n", "↵") for m in t.messages)
                if t.files:
                    content += f"  [附件 {len(t.files)} 个]"
                values = ("启用" if t.enabled else "停用", t.name, "、".join(t.targets), t.schedule.describe(),
                          nxt_text, content)
                tag = ("err",) if t.name in retries else () if (t.enabled and status == "pending") else ("off",)
            except ConfigError as e:
                values = ("错误", raw.get("name", f"任务{i + 1}"), "", str(e), "", "")
                tag = ("err",)
            self.tree.insert("", "end", iid=str(i), values=values, tags=tag)
        for s in sel:
            if self.tree.exists(s):
                self.tree.selection_add(s)

    # ---------- 任务操作 ----------
    def _names(self, exclude: Optional[int] = None) -> List[str]:
        return [str(t.get("name")) for i, t in enumerate(self.raw_tasks) if i != exclude]

    def _grace(self) -> float:
        try:
            return float(self._settings()["grace_seconds"])
        except (TypeError, ValueError):
            return 120.0

    def _new(self):
        dlg = TaskDialog(self.root, None, self._names(), self._grace())
        self.root.wait_window(dlg)
        if dlg.result:
            self.raw_tasks.append(dlg.result)
            self._save()

    def _edit(self):
        sel = self._selected()
        if not sel:
            return
        i = sel[0]
        dlg = TaskDialog(self.root, self.raw_tasks[i], self._names(exclude=i), self._grace())
        self.root.wait_window(dlg)
        if dlg.result:
            self.raw_tasks[i] = dlg.result
            self._save()

    def _copy(self):
        sel = self._selected()
        if not sel:
            return
        raw = copy.deepcopy(self.raw_tasks[sel[0]])
        base, n = raw.get("name", "任务"), 2
        while f"{base}-副本{n if n > 2 else ''}" in self._names():
            n += 1
        raw["name"] = f"{base}-副本{n if n > 2 else ''}"
        raw["enabled"] = False
        self.raw_tasks.append(raw)
        self._save()

    def _delete(self):
        sel = self._selected()
        if not sel:
            return
        names = "、".join(str(self.raw_tasks[i].get("name")) for i in sel)
        if not messagebox.askyesno("删除任务", f"确定删除：{names}？"):
            return
        for i in reversed(sel):
            del self.raw_tasks[i]
        self._save()

    def _toggle(self):
        sel = self._selected()
        if not sel:
            return
        for i in sel:
            self.raw_tasks[i]["enabled"] = not self.raw_tasks[i].get("enabled", True)
        self._save()

    def _save_settings(self):
        out: Dict[str, Any] = {}
        try:
            for k, v in self.sv.items():
                val = v.get()
                if k in ("notify", "auto_stop", "wake_enabled", "return_sleep", "keep_awake", "screenshot", "restore_focus"):
                    out[k] = bool(val)
                elif k == "retry_interval":
                    out[k] = float(val)
                elif k == "target_interval":
                    parts = [float(x) for x in str(val).replace("~", "-").split("-") if x.strip()]
                    out[k] = parts if len(parts) == 2 else parts[0]
                elif k in ("grace_seconds", "prepare_seconds", "retries", "idle_wait", "retry_minutes"):
                    out[k] = int(val)
                else:
                    out[k] = str(val).strip()
            if not 0 <= out.get("prepare_seconds", 0) <= 90:
                messagebox.showerror("保存失败", "提前准备秒数应在 0~90 之间")
                return
        except (ValueError, IndexError):
            messagebox.showerror("保存失败", "数值格式不正确")
            return
        self.data["settings"] = {**(self.data.get("settings") or {}), **out}
        if self._save():
            log.info("设置已保存")

    # ---------- 发送 ----------
    def _set_busy(self, busy: bool):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.btn_now.configure(state=state)
        self.btn_check.configure(state=state)

    def _settings(self) -> Dict[str, Any]:
        return {**app.DEFAULT_SETTINGS, **(self.data.get("settings") or {})}

    def _worker(self, task: Task, check_only: bool):
        if self.busy:
            messagebox.showinfo(APP_TITLE, "上一个操作还在进行中")
            return
        self._set_busy(True)

        self._worker_failures: List[tuple] = []
        self._worker_check_only = check_only

        def run():
            try:
                with auto.UIAutomationInitializerInThread():
                    app.run_task(task, self._settings(), check_only=check_only, wait_idle=False,
                                 failures=self._worker_failures)
            except Exception as e:
                log.exception("执行出错")
                self._worker_failures.append(("", str(e)))
            finally:
                self._worker_done.set()  # tkinter 只能在主线程操作，交给 _poll 处理

        threading.Thread(target=run, daemon=True).start()

    def _run_selected(self, check_only: bool):
        sel = self._selected()
        if len(sel) != 1:
            messagebox.showinfo(APP_TITLE, "请先选中一个任务")
            return
        try:
            task = Task.parse(self.raw_tasks[sel[0]], sel[0])
        except ConfigError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        if not check_only and not messagebox.askyesno(
                "立即发送", f"确定现在就把任务「{task.name}」的内容发送给：\n{'、'.join(task.targets)}？"):
            return
        self._worker(task, check_only)

    def _quick(self, check_only: bool):
        targets = _split(self.v_qto.get())
        msg = self.t_qmsg.get("1.0", "end").strip()
        if not targets:
            messagebox.showinfo(APP_TITLE, "请填写发送对象")
            return
        if not check_only and not msg:
            messagebox.showinfo(APP_TITLE, "请填写消息")
            return
        if not check_only and not messagebox.askyesno("发送", f"确定发送给：{'、'.join(targets)}？"):
            return
        task = Task.parse({"name": "快速发送", "targets": targets, "messages": [msg or "(check)"],
                           "schedule": {"type": "daily", "time": "00:00"}}, 0)
        self._worker(task, check_only)

    # ---------- 定时服务 ----------
    def _toggle_service(self):
        if self.service.running:
            self.service.stop()
        else:
            try:
                self.service.start(dry_run=self.v_dry.get())
                if not self.service.pending() and self.service.settings.get("auto_stop", True):
                    messagebox.showinfo(APP_TITLE, "没有待发送的定时任务（任务未启用、已完成或时间已过期），定时未启动。")
            except (ConfigError, OSError) as e:
                messagebox.showerror("无法启动", str(e))
        self._update_status()
        self._refresh_tree()

    def _update_status(self):
        if self.service.running:
            text = "● 定时运行中" + ("（演练）" if self.service.dry_run else "")
            n = len(self.service.retry_queue)
            if n:
                text += f"　⚠ {n} 个任务发送失败，等待重试"
            self.lbl_status.configure(text=text, style="Err.TLabel" if n else "Run.TLabel")
            self.btn_start.configure(text="■ 停止定时")
        else:
            self.lbl_status.configure(text="● 定时未启动", style="Stop.TLabel")
            self.btn_start.configure(text="▶ 启动定时")

    def _poll(self):
        lines = []
        while True:
            try:
                lines.append(self.log_q.get_nowait())
            except queue.Empty:
                break
        if lines:
            self.txt_log.configure(state="normal")
            for line in lines:
                tag = "err" if ("[失败]" in line or "失败" in line or "错误" in line) else \
                    "ok" if ("[成功]" in line or "[校验通过]" in line or "锁屏发送已核对新增记录" in line) else ""
                self.txt_log.insert("end", line + "\n", tag)
            if int(self.txt_log.index("end-1c").split(".")[0]) > 3000:
                self.txt_log.delete("1.0", "1000.0")
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
        if self._worker_done.is_set():
            self._worker_done.clear()
            self._set_busy(False)
            if self._worker_failures:  # 手动操作已结束，此时弹窗不会干扰微信操作
                what = "校验" if self._worker_check_only else "发送"
                lines = "\n".join(f"{x}：{why}" if x else why for x, why in self._worker_failures)
                messagebox.showerror(f"{what}失败", f"以下联系人{what}失败：\n\n{lines}")
        if time.time() - self._last_refresh > 15:  # 定期刷新“下次发送/已过期”等状态
            self._dirty_tree = True
        if self._dirty_tree:
            self._dirty_tree = False
            self._last_refresh = time.time()
            # 文件可能被后台重新加载过（例如手动编辑了 yaml）
            try:
                self.data = app.load_raw(self.config_path)
            except Exception:
                pass
            self._refresh_tree()
        self._update_status()
        self.root.after(300, self._poll)

    def _on_close(self):
        if self.service.running and not messagebox.askyesno(
                APP_TITLE, "定时服务正在运行，关闭窗口将停止所有定时发送。确定退出？"):
            return
        if self.service.running:
            self.service.stop()
        self.root.destroy()


def main():
    wechat.set_dpi_aware()
    root = tk.Tk()
    try:
        root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
    except tk.TclError:
        pass
    MainWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
