"""Status list, local filtering and selection actions for the monitoring window."""

from __future__ import annotations

import re
import tkinter as tk
from tkinter import ttk

from .gui_theme import AutoScrollbar, COLORS

ATTENTION = {"error", "restricted", "retrying", "suspended", "unknown", "confirming"}
METHOD_LABELS = {
    "bilibili_room_init": "房间状态",
    "huya_profile_room": "房间状态",
    "douyu_betard": "房间状态",
    "kuaishou_initial_state": "直播间页面",
    "room_page": "直播间页面",
    "profile_live_link": "主页直播链接",
    "webcast_info_by_user": "用户直播信息",
    "html": "用户主页",
    "ies_api": "用户资料",
    "webcast_api": "直播间信息",
    "ies_share": "分享页面",
    "none": "暂无结果",
    "unknown": "待确认",
}


def split_log_line(line):
    """Keep warnings distinct and leave unfamiliar log formats intact."""
    match = re.match(r"^(\d{2}:\d{2}:\d{2}) \[(\w+)\] (.*)$", line)
    if not match:
        return "", line, COLORS["text"]
    stamp, level, text = match.groups()
    color = {"WARNING": COLORS["warning"], "ERROR": COLORS["danger"],
             "CRITICAL": COLORS["danger"]}.get(level, COLORS["text"])
    return stamp, text, color


class Overview:
    """Keep the monitor selection separate from the set of visible rows."""

    def __init__(self, parent, *, px, compact, lights, status_width, on_new, on_log, on_stop, scroll_form):
        self.px = px
        self.compact = compact
        self.current = ""
        self.lights = lights
        self.rows = {}
        self._visible = None
        self._counts = None
        self._recent = None
        self.query = tk.StringVar(parent)
        self.scope = tk.StringVar(parent, "all")
        self.on_log = on_log
        gap = px(8 if compact else 14)
        parent.grid_columnconfigure(2, weight=1)
        parent.grid_rowconfigure(1, weight=1)
        self.toolbar = toolbar = ttk.Frame(parent)
        toolbar.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, gap))
        toolbar.grid_columnconfigure(3, weight=1)
        self.filters = {}
        for i, value in enumerate(("all", "live", "attention")):
            button = ttk.Radiobutton(
                toolbar, variable=self.scope, value=value,
                style="Filter.TRadiobutton", command=self.apply_filter,
            )
            button.grid(row=0, column=i, padx=(0, px(5)))
            self.filters[value] = button
        ttk.Label(toolbar, text="查找", style="Muted.TLabel").grid(
            row=0, column=4, padx=(0, px(8))
        )
        self.search = ttk.Entry(toolbar, textvariable=self.query, width=14 if compact else 22)
        self.search.grid(row=0, column=5)
        self.search.bind("<Escape>", lambda _: self.query.set(""))
        self.new = ttk.Button(toolbar, text="新增主播", command=on_new)
        self.new.grid(row=0, column=6, padx=(gap, 0))
        self.tree = ttk.Treeview(
            parent, columns=("status", "platform", "name", "last_check", "detail"),
            displaycolumns=("name", "status"), selectmode="browse", height=6,
        )
        for column, label, width in (
            ("#0", "", px(32)), ("name", "主播", px(148 if compact else 188)),
            ("status", "状态", status_width),
        ):
            anchor = tk.W if column == "name" else tk.CENTER
            self.tree.heading(column, text=label, anchor=anchor)
            self.tree.column(column, width=width, minwidth=width, stretch=False, anchor=anchor)
        self.tree.grid(row=1, column=0, sticky="ns")
        self.tree.tag_configure("stripe", background="#f8fafd")
        self.vertical = AutoScrollbar(parent, orient=tk.VERTICAL, command=self.tree.yview)
        self.vertical.mount(row=1, column=1)
        self.tree.configure(yscrollcommand=self.vertical.set)
        self.tree.bind("<Return>", self.open_log)

        self.empty = ttk.Frame(parent)
        self.empty.grid(row=1, column=0, columnspan=3)
        self.empty_label = ttk.Label(self.empty, style="Section.TLabel")
        self.empty_label.pack(side=tk.LEFT)
        self.empty_action = ttk.Button(self.empty, style="Primary.TButton")
        self.empty_action.pack(side=tk.LEFT, padx=(px(15), 0))
        self.on_new = on_new

        self.panel = ttk.Frame(parent, padding=(px(16 if compact else 26), 0, 0, 0))
        self.panel.grid(row=1, column=2, sticky="nsew")
        self.on_stop = on_stop
        self.canvas = scroll_form(self.panel, self._build_inspector, padding=0)
        self.query.trace_add("write", self.apply_filter)

    def _build_inspector(self, body):
        px = self.px
        space = px(8 if self.compact else 16)
        body.grid_columnconfigure(0, weight=1)
        self.summary = ttk.Label(body, style="Inspector.TLabel", justify=tk.LEFT)
        self.summary.grid(row=0, column=0, sticky="ew", pady=(space // 2, 0))
        self.platform = ttk.Label(body, style="Muted.TLabel")
        self.platform.grid(row=1, column=0, sticky="w", pady=(px(4), space))
        self.stop = ttk.Button(body, text="停止所选主播", command=self.on_stop, state=tk.DISABLED)
        self.stop.grid(row=0, column=1, rowspan=2, sticky="ne", pady=px(10), padx=px(4))
        meta = ttk.Frame(body, padding=(px(14), px(7 if self.compact else 14)), style="App.TFrame")
        meta.grid(row=2, column=0, columnspan=2, sticky="ew", padx=(0, px(4)))
        meta.grid_columnconfigure(1, weight=1)
        self.facts = []
        for i, label in enumerate(("直播标题", "最近检测", "推送结果")):
            ttk.Label(meta, style="Subtitle.TLabel", text=label).grid(
                row=i, column=0, sticky="nw", padx=(0, px(16)), pady=px(4)
            )
            fact = ttk.Label(meta, background=COLORS["canvas"], justify=tk.LEFT)
            fact.grid(row=i, column=1, sticky="ew", pady=px(4))
            self.facts.append(fact)
        self.health_title = ttk.Label(meta, style="Subtitle.TLabel", text="检测来源")
        self.health_title.grid(row=3, column=0, sticky="nw", padx=(0, px(16)), pady=px(4))
        self.health = ttk.Label(meta, background=COLORS["canvas"], justify=tk.LEFT)
        self.health.grid(row=3, column=1, sticky="ew", pady=px(4))
        self.health_title.grid_remove()
        self.health.grid_remove()
        ttk.Label(body, text="最近动态", style="Section.TLabel").grid(
            row=3, column=0, sticky="w", pady=(space, px(10))
        )
        self.log = ttk.Button(body, text="完整日志", command=self.open_log)
        self.log.grid(row=3, column=1, sticky="e", padx=px(4), pady=(space, px(10)))
        ttk.Separator(body).grid(row=4, column=0, columnspan=2, sticky="ew")
        feed = ttk.Frame(body, padding=(0, px(7), px(4), 0))
        feed.grid(row=5, column=0, columnspan=2, sticky="ew")
        feed.grid_columnconfigure(1, weight=1)
        self.empty_feed = ttk.Label(feed, text="本次监控暂无记录", style="Muted.TLabel")
        self.empty_feed.grid(row=0, column=0, columnspan=2, sticky="w", pady=px(10))
        self.activity = []
        for i in range(5):
            stamp = ttk.Label(feed, style="Muted.TLabel")
            stamp.grid(row=i, column=0, padx=(0, px(20)), pady=px(6), sticky="nw")
            message = ttk.Label(feed, justify=tk.LEFT)
            message.grid(row=i, column=1, sticky="ew", pady=px(6))
            self.activity.append((stamp, message))

        def fit(event):
            if event.width <= 1:
                return
            self.summary.configure(wraplength=max(px(72), event.width - self.stop.winfo_reqwidth() - px(20)))
            for label in (*self.facts, self.health):
                label.configure(wraplength=max(px(56), event.width - px(130)))
            for _, message in self.activity:
                message.configure(wraplength=max(px(56), event.width - px(108)))
        body.bind("<Configure>", fit, add="+")

    def open_log(self, _event=None):
        if self.tree.selection():
            self.on_log(self.tree.selection()[0])

    def clear_filter(self):
        self.scope.set("all")
        self.query.set("")

    def put(self, key, state, values):
        self.rows[key] = (state, values)
        if not self.tree.exists(key):
            self.tree.insert("", tk.END, iid=key)
        self.tree.item(key, values=values, image=self.lights.get(state, self.lights["pending"]))

    def reset(self):
        # Detached rows are not returned by get_children().
        if self.rows:
            self.tree.delete(*self.rows)
        self.rows.clear()
        self.current = ""
        self._visible = None

    def apply_filter(self, *_args):
        scope = self.scope.get()
        query = self.query.get().strip().casefold()
        visible = []
        live = attention = 0
        for key, (state, values) in self.rows.items():
            live += state == "live"
            attention += state in ATTENTION
            if (scope == "live" and state != "live") or (scope == "attention" and state not in ATTENTION):
                continue
            if query and not any(query in part.casefold() for part in values[:3]):
                continue
            visible.append(key)
        counts = (len(self.rows), live, attention)
        if counts != self._counts:
            self._counts = counts
            for button, label, count in zip(self.filters.values(), ("全部", "直播中", "需关注"), counts):
                button.configure(text=f"{label}  {count}")
        if self._visible == visible:
            return
        self._visible = visible
        previous = self.tree.selection()
        if previous and previous[0] not in visible:
            self.tree.selection_remove(*previous)
        self.tree.set_children("", *visible)
        for i, key in enumerate(visible):
            self.tree.item(key, tags=("stripe",) if i % 2 else ())
        if self.rows:
            self.toolbar.grid()
        else:
            self.toolbar.grid_remove()
        if visible:
            self.empty.grid_remove()
            self.tree.grid()
            self.panel.grid()
            if not self.tree.selection() or self.tree.selection()[0] not in visible:
                self.tree.selection_set(visible[0])
                self.tree.focus(visible[0])
                self.tree.see(visible[0])
        else:
            self.tree.selection_remove(*self.tree.selection())
            self.tree.grid_remove()
            self.vertical.grid_remove()
            self.panel.grid_remove()
            self.empty_label.configure(text="没有匹配的主播" if self.rows else "还没有主播")
            self.empty_action.configure(
                text="清除筛选" if self.rows else "新增主播",
                command=self.clear_filter if self.rows else self.on_new,
            )
            self.empty.grid()

    def show_selection(self, key, title, notification, lines, health=()):
        if self.current != key:
            self.canvas.yview_moveto(0)
        self.current = key
        if key in self.rows and health and self.rows[key][0] not in {"stopped", "suspended"}:
            self.health.configure(text="\n".join(health))
            self.health_title.grid()
            self.health.grid()
        else:
            self.health_title.grid_remove()
            self.health.grid_remove()
        self.log.configure(state=tk.NORMAL if key in self.rows else tk.DISABLED)
        if key not in self.rows:
            self.summary.configure(text="请选择主播")
            self.platform.configure(text="")
            for label in self.facts:
                label.configure(text="")
            self.show_activity([])
            return
        state, (status, platform, name, checked, detail) = self.rows[key]
        self.summary.configure(text=name)
        color = "success" if state == "live" else "warning" if state in ATTENTION else "muted"
        self.platform.configure(text=f"{platform}    ·    {status}", foreground=COLORS[color])
        if notification:
            detail = detail.removesuffix("  ·  " + notification)
        self.facts[0].configure(text=title or "暂无直播标题")
        self.facts[1].configure(text=f"{checked}    {detail}".strip())
        self.facts[2].configure(text=notification or "暂无推送记录")
        self.show_activity(lines)

    def show_activity(self, lines):
        recent = lines[-len(self.activity):]
        if recent == self._recent:
            return
        self._recent = recent
        if lines:
            self.empty_feed.grid_remove()
        else:
            self.empty_feed.grid()
        for index, (stamp, message) in enumerate(self.activity):
            if index >= len(lines):
                stamp.grid_remove()
                message.grid_remove()
                continue
            time, text, color = split_log_line(lines[-index - 1])
            stamp.configure(text=time)
            message.configure(text=text, foreground=color)
            stamp.grid()
            message.grid()
