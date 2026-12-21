# -*- coding: utf-8 -*-
"""CustomTkinter 界面（Premium Soft UI，浅色 / 深色）。

界面线程只做三件事：
    1. 把用户的动作翻译成 Engine 上的 Event（开始/暂停/继续/跳过）；
    2. 每 100ms 从 queue 里取工作线程的消息渲染出来；
    3. 永远不直接调用 Playwright / 本地桥 HTTP 线程。

主题（Premium Soft UI）统一放在 theme.py，偏好独立保存在
%LOCALAPPDATA%\\OrderTracker\\ui_theme.json，不碰业务配置。
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
import tkinter as tk
import traceback
from tkinter import filedialog

import customtkinter as ctk

from . import theme, updater
from .config import Settings, parse_range
from .dialogs import show_message
from .engine import Engine, Stopped  # noqa: F401  (Stopped 供类型提示/调试用)
from .excel_io import (
    build_jobs,
    export_pod_merged,
    export_results,
    filter_shipped,
    read_orders,
)
from .models import VERDICT_TEXT
from .pod_bridge import PodBridge

try:  # 拖拽是可选能力，没装 tkinterdnd2 也能用（点按钮选文件）
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _HAS_DND = True
except Exception:  # noqa: BLE001
    _HAS_DND = False

ctk.set_default_color_theme("blue")

# 打包日期 + 关键功能，写在标题栏右侧；用户贴截图时能直接看出是哪一版
BUILD_TAG = "v23.0.0 · 2026-12-21 · 本地桥 / POD 联动 / Premium Soft UI"


def _resource_path(name: str) -> str:
    """找随程序一起分发的资源（app.ico）：先看 exe 同目录，再看 PyInstaller 解包目录。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
        for cand in (os.path.join(base, name),
                     os.path.join(getattr(sys, "_MEIPASS", base), name)):
            if os.path.exists(cand):
                return cand
        return os.path.join(base, name)
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name)


if _HAS_DND:

    class _Root(ctk.CTk, TkinterDnD.DnDWrapper):
        """CustomTkinter 和 tkinterdnd2 共存的官方写法。"""

        dnd_ready = False

        def __init__(self):
            super().__init__()
            try:
                # 少了 tkdnd 的运行库也不该让整个程序起不来，退化成"点按钮选文件"
                self.TkdndVersion = TkinterDnD._require(self)
                self.dnd_ready = True
            except Exception:  # noqa: BLE001
                self.dnd_ready = False

else:

    class _Root(ctk.CTk):
        dnd_ready = False


class App(_Root):
    STATE_TEXT = {
        "idle": "待开始",
        "starting": "启动中",
        "running": "查询中",
        "paused": "已暂停",
        "human": "等待人工验证",
        "stopping": "正在停止",
        "done": "已完成",
    }

    def __init__(self):
        mode = theme.load_mode()
        theme.apply_mode(mode)
        super().__init__()
        self.theme_mode = mode
        theme.init_fonts(self)
        self.configure(fg_color=theme.WINDOW)
        self.title("物流异常单查询 · 只有面单没有更新")
        self._apply_icon()
        # 屏幕不够高时按可用高度收窗口；左栏是可滚动的，任何屏幕都能摸到按钮。
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(1220, max(1020, sw - 80))
        h = min(950, max(740, sh - 60))
        self.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2 - 10)}")
        self.minsize(1000, 660)

        self.excel_path = ""
        self.shipped = None
        self.engine = None
        self.worker = None
        self.results = []
        self.total_jobs = 0
        self.queue = queue.Queue()
        # 注意：不能叫 self.state —— 那是 tkinter.Wm.state 的方法名，
        # 覆盖掉之后 customtkinter 的 DPI 跟踪会在后台报
        # TypeError: 'str' object is not callable
        self.phase = "idle"
        self._update_busy = False
        self._update_dialog = None
        self._update_info = None          # updater.ReleaseInfo（有新版时）
        self._update_phase = "idle"       # idle / available / downloading / ready / download_failed
        self._update_path = ""
        self._update_error = ""
        self._update_done = 0
        self._update_total = 0

        # ---- POD 本地桥状态 ----
        self.pod_bridge = None
        self.pod_rows = []
        self.pod_result = None
        self._pod_task_id = ""
        self._pod_connecting = False
        self._pod_connected = False
        self._pod_querying = False
        self._pod_query_visible = False
        self._pod_result_ready = False

        self.grid_columnconfigure(0, weight=0, minsize=412)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_left()
        self._build_right()
        self._bind_dnd()
        self._set_state("idle")

        self.after(100, self._pump)
        # 启动 2.5 秒后静默检查一次更新，不打断用户操作
        self.after(2500, lambda: self._check_update(silent=True))
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ================================================================ 图标 / 更新
    def _apply_icon(self):
        path = _resource_path("app.ico")
        if not path or not os.path.exists(path):
            return
        try:
            self.iconbitmap(path)
        except Exception:  # noqa: BLE001  图标坏了不该让程序起不来
            traceback.print_exc()

    def _check_update(self, silent: bool = False):
        """后台线程拉 GitHub 最新 Release；结果通过队列回到界面线程。"""
        if getattr(self, "_update_busy", False) or self._update_phase == "downloading":
            return
        self._update_busy = True
        if not silent:
            self._append_log("正在检查更新…", "info")
        try:
            self.version_label.configure(text=f"v{updater.APP_VERSION} · 正在检查更新…")
        except Exception:  # noqa: BLE001
            pass

        def work():
            info, reason = updater.fetch_release()
            self.queue.put(("update", {
                "release": info,
                "reason": reason,
                "silent": silent,
            }))

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _on_version_label_click(self, _event=None):
        """点右下角版本号：有可更新版本就打开更新窗，否则重新检查一次。"""
        if self._update_info is not None and self._update_phase in (
            "available", "downloading", "ready", "download_failed"
        ):
            self._open_update_dialog()
        else:
            self._check_update(silent=False)

    def _on_update_badge_click(self):
        if self._update_info is not None and self._update_phase in (
            "available", "downloading", "ready", "download_failed"
        ):
            self._open_update_dialog()
        else:
            self._check_update(silent=False)

    def _refresh_update_badge(self):
        """右下角低调更新徽标：只在有更新/下载中/已就绪/失败时出现。"""
        if not hasattr(self, "update_badge"):
            return
        phase = self._update_phase
        info = self._update_info
        if info is None or phase not in ("available", "downloading", "ready", "download_failed"):
            try:
                self.update_badge.pack_forget()
            except Exception:  # noqa: BLE001
                pass
            return
        if phase == "available":
            kwargs = dict(
                text=f"发现新版本 v{info.version}",
                fg_color=theme.ACCENT_SOFT, hover_color=theme.ACCENT_SOFT_HOVER,
                text_color=theme.ACCENT_TEXT, border_color=theme.ACCENT_LINE,
            )
        elif phase == "downloading":
            pct = int(self._update_pct() * 100)
            kwargs = dict(
                text=f"更新下载中 {pct}%",
                fg_color=theme.ACCENT_SOFT, hover_color=theme.ACCENT_SOFT_HOVER,
                text_color=theme.ACCENT_TEXT, border_color=theme.ACCENT_LINE,
            )
        elif phase == "ready":
            kwargs = dict(
                text="更新已就绪 · 打开安装",
                fg_color=theme.SUCCESS_BG, hover_color=theme.SUCCESS_HOVER,
                text_color=theme.SUCCESS, border_color=theme.SUCCESS_LINE,
            )
        else:
            kwargs = dict(
                text="更新下载失败 · 点击重试",
                fg_color=theme.DANGER_BG, hover_color=theme.DANGER_HOVER,
                text_color=theme.DANGER, border_color=theme.DANGER_LINE,
            )
        try:
            self.update_badge.configure(**kwargs)
            if not self.update_badge.winfo_manager():
                self.update_badge.pack(side="left")
        except Exception:  # noqa: BLE001
            pass

    def _update_pct(self) -> float:
        total = self._update_total or (self._update_info.size if self._update_info else 0)
        if total and self._update_done:
            return max(0.0, min(1.0, self._update_done / total))
        return 0.0

    def _open_update_dialog(self):
        """更新详情窗：展示版本说明、下载进度与「运行安装包」按钮。"""
        info = self._update_info
        if info is None:
            self._check_update(silent=False)
            return
        dlg = self._update_dialog
        if dlg is not None:
            try:
                if dlg["win"].winfo_exists():
                    dlg["win"].lift()
                    dlg["win"].focus_force()
                    self._sync_update_dialog()
                    return
            except Exception:  # noqa: BLE001
                pass
            self._update_dialog = None

        win = ctk.CTkToplevel(self)
        win.title(f"发现新版本 v{info.version}")
        win.geometry("560x420")
        win.configure(fg_color=theme.WINDOW)
        win.transient(self)
        path = _resource_path("app.ico")
        if path and os.path.exists(path):
            try:
                win.iconbitmap(path)
            except Exception:  # noqa: BLE001
                pass

        head = ctk.CTkFrame(
            win, fg_color=theme.CARD, corner_radius=14,
            border_width=1, border_color=theme.BORDER,
        )
        head.pack(fill="x", padx=16, pady=(16, 0))
        title_lbl = ctk.CTkLabel(
            head, text=f"发现新版本  v{info.version}", font=theme.font(18, "bold"),
            text_color=theme.TEXT,
        )
        title_lbl.pack(side="left", padx=20, pady=14)
        ctk.CTkLabel(
            head, text=f"当前 v{updater.APP_VERSION}", font=theme.font(11),
            text_color=theme.MUTED,
        ).pack(side="right", padx=20, pady=14)

        body = ctk.CTkFrame(
            win, fg_color=theme.CARD, corner_radius=14,
            border_width=1, border_color=theme.BORDER,
        )
        body.pack(fill="both", expand=True, padx=16, pady=14)

        ctk.CTkLabel(body, text="更新内容", font=theme.font(13, "bold"),
                     text_color=theme.TEXT).pack(anchor="w", padx=18, pady=(14, 4))
        notes_box = ctk.CTkTextbox(
            body, height=140, font=theme.font(12), wrap="word",
            fg_color=theme.INPUT, border_color=theme.BORDER, border_width=1,
            text_color=theme.TEXT, corner_radius=10,
        )
        notes_box.pack(fill="both", expand=True, padx=18)
        notes_text = (info.notes or "").strip() or "（作者没有写更新说明）"
        if info.size:
            notes_text += f"\n\n安装包大小：{info.size / 1048576:.1f} MB"
        notes_box.insert("1.0", notes_text)
        notes_box.configure(state="disabled")

        status = ctk.CTkLabel(body, text="", font=theme.font(11), text_color=theme.MUTED,
                              wraplength=500, justify="left")
        status.pack(anchor="w", padx=18, pady=(6, 0))

        bar = ctk.CTkProgressBar(body, height=8, progress_color=theme.ACCENT,
                                 fg_color=theme.SUB)
        bar.set(0)

        btns = ctk.CTkFrame(body, fg_color="transparent")
        btns.pack(fill="x", padx=18, pady=14)

        btn_primary = ctk.CTkButton(
            btns, text="下载安装包", width=132, height=36, corner_radius=9,
            fg_color=theme.BUTTON, hover_color=theme.BUTTON_HOVER,
            text_color=theme.ON_ACCENT, font=theme.font(13, "bold"),
        )
        btn_primary.pack(side="right")
        btn_close = ctk.CTkButton(
            btns, text="稍后", width=96, height=36, corner_radius=9,
            fg_color=theme.SUB, hover_color=theme.SUB_HOVER,
            text_color=theme.TEXT, border_width=1, border_color=theme.BORDER,
            font=theme.font(13), command=win.destroy,
        )
        btn_close.pack(side="right", padx=(0, 8))

        self._update_dialog = {
            "win": win, "title": title_lbl, "status": status, "bar": bar,
            "btn_primary": btn_primary, "btn_close": btn_close,
        }
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        win.after(200, self._sync_update_dialog)

    def _sync_update_dialog(self):
        dlg = self._update_dialog
        if not dlg:
            return
        try:
            if not dlg["win"].winfo_exists():
                self._update_dialog = None
                return
        except Exception:  # noqa: BLE001
            return
        phase = self._update_phase
        info = self._update_info
        btn = dlg["btn_primary"]
        bar = dlg["bar"]
        status = dlg["status"]
        title = dlg["title"]
        try:
            if phase == "available":
                title.configure(text=f"发现新版本  v{info.version}")
                msg = "点击「下载安装包」开始下载；下载完成后会校验 SHA256，由你确认后再运行安装程序。"
                if info.size:
                    msg = f"安装包大小 {info.size / 1048576:.1f} MB。" + msg
                status.configure(text=msg)
                btn.configure(text="下载安装包", state="normal", command=self._start_update_download)
                dlg["btn_close"].configure(text="稍后", state="normal")
                bar.pack_forget()
            elif phase == "downloading":
                title.configure(text=f"正在下载  v{info.version}")
                total = self._update_total or info.size
                done = self._update_done
                if total:
                    status.configure(
                        text=f"正在下载… {done / 1048576:.1f} / {total / 1048576:.1f} MB"
                    )
                else:
                    status.configure(text=f"正在下载… {done / 1048576:.1f} MB")
                bar.pack(fill="x", padx=18, pady=(4, 0))
                bar.set(self._update_pct())
                btn.configure(text="下载中…", state="disabled")
                dlg["btn_close"].configure(text="后台下载", state="normal")
            elif phase == "ready":
                title.configure(text=f"更新包已就绪  v{info.version}")
                status.configure(text="下载完成，SHA256 校验通过。点击「运行安装包」，按向导完成安装。")
                bar.pack(fill="x", padx=18, pady=(4, 0))
                bar.set(1.0)
                btn.configure(text="运行安装包", state="normal", command=self._run_update_installer)
                dlg["btn_close"].configure(text="稍后", state="normal")
            elif phase == "download_failed":
                title.configure(text=f"下载失败  v{info.version}")
                status.configure(text=f"下载失败：{self._update_error}")
                bar.pack_forget()
                btn.configure(text="重试下载", state="normal", command=self._start_update_download)
                dlg["btn_close"].configure(text="关闭", state="normal")
            else:
                status.configure(text="准备中…")
        except Exception:  # noqa: BLE001
            pass

    def _start_update_download(self):
        info = self._update_info
        if info is None or self._update_phase == "downloading":
            return
        self._update_phase = "downloading"
        self._update_error = ""
        self._update_done = 0
        self._update_total = info.size
        self._append_log(f"开始下载更新包 v{info.version}…", "info")
        self._refresh_update_badge()
        self._sync_update_dialog()

        def tick(done: int, total: int):
            self.queue.put(("update_progress", {"done": done, "total": total}))

        def work():
            try:
                path = updater.download(
                    info.download_url, progress=tick,
                    expected_sha256=info.sha256, file_name=info.file_name,
                )
                self.queue.put(("update_ready", {"path": path}))
            except Exception as exc:  # noqa: BLE001
                self.queue.put(("update_failed", {"error": str(exc) or type(exc).__name__}))

        threading.Thread(target=work, name="update-download", daemon=True).start()

    def _run_update_installer(self):
        path = self._update_path
        if not path or not os.path.exists(path):
            show_message(self, "error", "安装包不存在", "更新包已经被移动或删除，请重新下载。")
            self._update_phase = "available"
            self._refresh_update_badge()
            self._sync_update_dialog()
            return
        try:
            updater.launch(path)
            self._append_log(f"已启动更新安装包：{path}", "ok")
            show_message(
                self, "info", "安装程序已启动",
                "请按安装向导完成升级；安装时如果提示关闭程序，请关闭本程序后再继续。",
            )
        except Exception as exc:  # noqa: BLE001
            show_message(self, "error", "启动安装程序失败",
                         f"{exc}\n\n安装包在：{path}")

    # ================================================================ 主题
    def _on_toggle_theme(self):
        self.theme_mode = "dark" if self.theme_mode == "light" else "light"
        theme.apply_mode(self.theme_mode)
        theme.save_mode(self.theme_mode)
        self._refresh_theme_controls()

    def _refresh_theme_controls(self):
        try:
            self.btn_theme.configure(text="浅色模式" if self.theme_mode == "dark" else "深色模式")
        except Exception:  # noqa: BLE001
            pass
        self._init_log_tags()
        self._set_state(self.phase)

    # ================================================================ 布局
    def _build_header(self):
        head = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=24, pady=(16, 4))

        left = ctk.CTkFrame(head, fg_color="transparent")
        left.pack(side="left", anchor="w")
        ctk.CTkLabel(
            left, text="物流异常单查询", font=theme.font(24, "bold"), text_color=theme.TEXT
        ).pack(anchor="w")
        ctk.CTkLabel(
            left,
            text="读取已发货订单 → 到承运商官网查轨迹 → 找出只有“面单已创建”没有后续更新的单号",
            font=theme.font(12),
            text_color=theme.MUTED,
        ).pack(anchor="w", pady=(2, 0))

        self.state_label = ctk.CTkLabel(
            head, text="待开始", font=theme.font(12, "bold"),
            text_color=theme.ACCENT_TEXT, fg_color=theme.ACCENT_SOFT,
            corner_radius=15, width=112, height=30,
        )
        self.state_label.pack(side="right")

        self.btn_theme = ctk.CTkButton(
            head, text="浅色模式" if self.theme_mode == "dark" else "深色模式",
            width=82, height=30, corner_radius=9,
            fg_color=theme.SUB, hover_color=theme.SUB_HOVER, text_color=theme.TEXT,
            border_width=1, border_color=theme.BORDER, font=theme.font(11),
            command=self._on_toggle_theme,
        )
        self.btn_theme.pack(side="right", padx=(0, 8))

    def _card(self, parent, title: str, subtitle: str = ""):
        card = ctk.CTkFrame(
            parent, fg_color=theme.CARD, corner_radius=14,
            border_width=1, border_color=theme.BORDER,
        )
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=16, pady=(13, 6))
        ctk.CTkLabel(head, text=title, font=theme.font(15, "bold"),
                     text_color=theme.TEXT).pack(side="left")
        if subtitle:
            ctk.CTkLabel(head, text=subtitle, font=theme.font(11),
                         text_color=theme.MUTED).pack(side="right")
        return card

    def _entry(self, parent, var: tk.StringVar, width: int = 76):
        entry = ctk.CTkEntry(
            parent, textvariable=var, width=width, height=32, corner_radius=8,
            fg_color=theme.INPUT, border_width=1, border_color=theme.BORDER,
            text_color=theme.TEXT, font=theme.font(12), justify="center",
        )
        entry.bind("<FocusIn>", lambda _e, w=entry: w.configure(border_color=theme.ACCENT))
        entry.bind("<FocusOut>", lambda _e, w=entry: w.configure(border_color=theme.BORDER))
        return entry

    def _build_left(self):
        # 左栏做成可滚动：笔记本 1366x768 上整列内容比窗口高时，
        # 底部"暂停/停止"以前会被切到窗口外面，看起来就像按钮消失了。
        left = ctk.CTkScrollableFrame(
            self, fg_color="transparent", corner_radius=0,
            scrollbar_button_color=theme.SCROLL,
            scrollbar_button_hover_color=theme.ACCENT_LINE,
        )
        left.grid(row=1, column=0, sticky="nsew", padx=(18, 4), pady=(10, 20))

        # ---------------- 文件 ----------------
        file_card = self._card(left, "① 订单表格", "xlsx / xls")
        file_card.pack(fill="x", pady=(0, 12))

        self.drop_zone = ctk.CTkFrame(
            file_card, fg_color=theme.ACCENT_SOFT, corner_radius=12,
            border_width=1, border_color=theme.ACCENT_LINE, height=110,
        )
        self.drop_zone.pack(fill="x", padx=16, pady=(0, 14))
        self.drop_zone.pack_propagate(False)

        self.drop_label = ctk.CTkLabel(
            self.drop_zone, text="把 Excel 拖到这里\n或点击选择文件",
            font=theme.font(13), text_color=theme.ACCENT_TEXT, justify="center",
        )
        self.drop_label.pack(expand=True)
        self.drop_hint = ctk.CTkLabel(
            self.drop_zone, text="", font=theme.font(11), text_color=theme.MUTED
        )
        self.drop_hint.pack(pady=(0, 8))

        for w in (self.drop_zone, self.drop_label):
            w.bind("<Button-1>", lambda _e: self._choose_file())

        # ---------------- 设置 ----------------
        set_card = self._card(left, "② 查询设置")
        set_card.pack(fill="x", pady=(0, 12))

        grid = ctk.CTkFrame(set_card, fg_color="transparent")
        grid.pack(fill="x", padx=16, pady=(0, 14))
        grid.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(grid, text="USPS 等待（前 / 后）", font=theme.font(12),
                     text_color=theme.TEXT).grid(row=0, column=0, sticky="w", pady=6)
        self.pre_var = tk.StringVar(value="5-10")
        self.post_var = tk.StringVar(value="5-10")
        pair = ctk.CTkFrame(grid, fg_color="transparent")
        pair.grid(row=0, column=1, sticky="w", pady=6)
        for i, (var, tag) in enumerate(((self.pre_var, "前"), (self.post_var, "后"))):
            self._entry(pair, var, width=62).pack(side="left", padx=(0, 4))
            ctk.CTkLabel(pair, text=f"秒 {tag}", font=theme.font(11),
                         text_color=theme.MUTED).pack(side="left", padx=(0, 10))
        ctk.CTkLabel(
            grid,
            text="浏览器跟随 Windows 系统代理（Clash 里打开“系统代理”即可）",
            font=theme.font(10), text_color=theme.FAINT, wraplength=250, justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 2))

        # 批量之后"同一家开三个窗口"没有意义，并发改成"同时查几家承运商"
        ctk.CTkLabel(grid, text="同时查几家承运商", font=theme.font(12),
                     text_color=theme.TEXT).grid(row=2, column=0, sticky="w", pady=6)
        self.conc_var = tk.StringVar(value="3")
        self._entry(grid, self.conc_var, width=76).grid(row=2, column=1, sticky="w", pady=6)
        ctk.CTkLabel(
            grid,
            text="GOFO / USPS / SwiftX / UPS 同时开几家（1-6，同一家内部是串行的）",
            font=theme.font(10), text_color=theme.FAINT, wraplength=250, justify="left",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(0, 2))

        # v18：USPS 单独给并发数，1 个 IP 同时开 N 个浏览器一起跑
        ctk.CTkLabel(grid, text="USPS 并发查询数量", font=theme.font(12),
                     text_color=theme.TEXT).grid(row=4, column=0, sticky="w", pady=6)
        self.usps_conc_var = tk.StringVar(value="2")
        self._entry(grid, self.usps_conc_var, width=76).grid(row=4, column=1, sticky="w", pady=6)
        ctk.CTkLabel(
            grid,
            text="同时开几个浏览器查 USPS（1-3；单 IP 并发，遇验证码会弹黄条）",
            font=theme.font(10), text_color=theme.FAINT, wraplength=250, justify="left",
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(0, 2))

        self.strict_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            grid, text="严格模式：只认“唯一一条轨迹”", variable=self.strict_var,
            font=theme.font(12), progress_color=theme.ACCENT,
            fg_color=theme.SWITCH_BG, button_color=theme.SWITCH_BUTTON,
            button_hover_color=theme.SWITCH_BUTTON, text_color=theme.TEXT,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 2))

        self.cool_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            grid, text="开启 USPS 查询冷却", variable=self.cool_var,
            font=theme.font(12), progress_color=theme.ACCENT,
            fg_color=theme.SWITCH_BG, button_color=theme.SWITCH_BUTTON,
            button_hover_color=theme.SWITCH_BUTTON, text_color=theme.TEXT,
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=(4, 2))

        # ---------------- 操作 ----------------
        # 不再贴底：左栏可滚动，卡片按顺序排下来，任何窗口高度都能完整看到按钮
        act_card = self._card(left, "③ 运行")
        act_card.pack(fill="x", pady=(0, 6))

        self.btn_start = ctk.CTkButton(
            act_card, text="开始查询", height=46, corner_radius=10,
            fg_color=theme.BUTTON, hover_color=theme.BUTTON_HOVER,
            text_color=theme.ON_ACCENT, font=theme.font(15, "bold"),
            command=self._on_start,
        )
        self.btn_start.pack(fill="x", padx=16, pady=(0, 10))

        row = ctk.CTkFrame(act_card, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=(0, 12))
        row.grid_columnconfigure((0, 1), weight=1)

        self.btn_pause = ctk.CTkButton(
            row, text="暂停", height=36, corner_radius=10,
            fg_color=theme.ACCENT_SOFT, text_color=theme.ACCENT_TEXT,
            hover_color=theme.ACCENT_SOFT_HOVER, font=theme.font(13, "bold"),
            command=self._on_pause,
        )
        self.btn_pause.grid(row=0, column=0, sticky="ew", padx=(0, 5))

        self.btn_stop = ctk.CTkButton(
            row, text="停止", height=36, corner_radius=10,
            fg_color=theme.DANGER_BG, text_color=theme.DANGER,
            hover_color=theme.DANGER_HOVER, font=theme.font(13, "bold"),
            command=self._on_stop,
        )
        self.btn_stop.grid(row=0, column=1, sticky="ew", padx=(5, 0))

        self.progress = ctk.CTkProgressBar(
            act_card, height=8, corner_radius=4,
            progress_color=theme.ACCENT, fg_color=theme.SUB,
        )
        self.progress.pack(fill="x", padx=16, pady=(4, 6))
        self.progress.set(0)

        self.progress_label = ctk.CTkLabel(
            act_card, text="尚未开始", font=theme.font(11), text_color=theme.MUTED
        )
        self.progress_label.pack(anchor="w", padx=16, pady=(0, 14))

    def _build_right(self):
        right = ctk.CTkFrame(self, fg_color="transparent")
        right.grid(row=1, column=1, sticky="nsew", padx=(10, 22), pady=(10, 20))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)
        self.right = right

        # 人工验证横幅
        self.banner = ctk.CTkFrame(
            right, fg_color=theme.WARN_BG, corner_radius=12,
            border_width=1, border_color=theme.WARN_LINE,
        )
        inner = ctk.CTkFrame(self.banner, fg_color="transparent")
        inner.pack(fill="x", padx=14, pady=10)
        warn = ctk.CTkLabel(
            inner, text="⚠  检测到验证码 / 拦截",
            font=theme.font(14, "bold"), text_color=theme.WARN,
        )
        warn.pack(anchor="w")
        self.banner_text = ctk.CTkLabel(
            inner,
            text="请在弹出的浏览器窗口里手动完成验证，完成后点【已处理，继续】。",
            font=theme.font(12), text_color=theme.TEXT, justify="left", wraplength=620,
        )
        self.banner_text.pack(anchor="w", pady=(2, 8))

        # 整条黄条都能点：浏览器被别的窗口盖住时，点一下就能把它叫回最前面
        for widget in (self.banner, inner, warn, self.banner_text):
            try:
                widget.configure(cursor="hand2")
            except Exception:  # noqa: BLE001
                pass
            widget.bind("<Button-1>", self._on_banner_click)

        btns = ctk.CTkFrame(inner, fg_color="transparent")
        btns.pack(anchor="w")
        ctk.CTkButton(
            btns, text="已处理，继续", width=130, height=32, corner_radius=9,
            fg_color=theme.BUTTON, hover_color=theme.BUTTON_HOVER,
            text_color=theme.ON_ACCENT, font=theme.font(12, "bold"),
            command=self._on_human_continue,
        ).pack(side="left")
        ctk.CTkButton(
            btns, text="跳过此单", width=100, height=32, corner_radius=9,
            fg_color=theme.CARD, text_color=theme.WARN, hover_color=theme.WARN_BG,
            border_width=1, border_color=theme.WARN_LINE, font=theme.font(12),
            command=self._on_human_skip,
        ).pack(side="left", padx=8)
        self.banner.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.banner.grid_remove()

        # 日志
        log_card = self._card(right, "④ 实时日志", "每条单号都有记录")
        log_card.grid(row=1, column=0, sticky="nsew")
        self.log_box = ctk.CTkTextbox(
            log_card, fg_color=theme.LOG_BG, text_color=theme.LOG_INFO,
            font=theme.mono(12), corner_radius=10, border_width=1,
            border_color=theme.BORDER, wrap="word", height=200,
        )
        self.log_box.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self._init_log_tags()

        # POD 联动
        self._build_pod_card(right)

        # 结果
        sum_card = ctk.CTkFrame(
            right, fg_color=theme.CARD, corner_radius=14,
            border_width=1, border_color=theme.BORDER,
        )
        sum_card.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        bar = ctk.CTkFrame(sum_card, fg_color="transparent")
        bar.pack(fill="x", padx=16, pady=12)

        self.summary_label = ctk.CTkLabel(
            bar, text="查询结果：异常 0 单", font=theme.font(13, "bold"),
            text_color=theme.TEXT,
        )
        self.summary_label.pack(side="left")

        self.btn_export = ctk.CTkButton(
            bar, text="导出异常结果", width=150, height=36, corner_radius=10,
            fg_color=theme.SUCCESS_BG, hover_color=theme.SUCCESS_HOVER,
            text_color=theme.SUCCESS, border_width=1, border_color=theme.SUCCESS_LINE,
            font=theme.font(13, "bold"), command=self._on_export,
        )
        self.btn_export.pack(side="right")

        self.btn_log = ctk.CTkButton(
            bar, text="导出日志", width=104, height=36, corner_radius=10,
            fg_color=theme.SUB, hover_color=theme.SUB_HOVER, text_color=theme.TEXT,
            border_width=1, border_color=theme.BORDER, font=theme.font(13),
            command=self._on_export_log,
        )
        self.btn_log.pack(side="right", padx=(0, 8))

        # 右下角：低调的版本号（点击可重新检查更新）+ 有新版本时才出现的更新徽标
        self.update_row = ctk.CTkFrame(sum_card, fg_color="transparent")
        self.update_row.pack(fill="x", padx=16, pady=(0, 8))
        self.update_badge = ctk.CTkButton(
            self.update_row, text="", height=24, corner_radius=8, width=168,
            fg_color=theme.ACCENT_SOFT, hover_color=theme.ACCENT_SOFT_HOVER,
            text_color=theme.ACCENT_TEXT, border_width=1, border_color=theme.ACCENT_LINE,
            font=theme.font(11), command=self._on_update_badge_click,
        )
        self.version_label = ctk.CTkLabel(
            self.update_row, text=f"v{updater.APP_VERSION} · Premium Soft UI",
            font=theme.font(10), text_color=theme.FAINT,
        )
        self.version_label.pack(side="right")
        self.version_label.bind("<Button-1>", self._on_version_label_click)

    def _build_pod_card(self, right):
        """POD 联动：连接 POD（本地桥 + 插件检测）→ 自动查询 → 导出合并表格。"""
        pod_card = ctk.CTkFrame(
            right, fg_color=theme.CARD, corner_radius=14,
            border_width=1, border_color=theme.BORDER,
        )
        pod_card.grid(row=2, column=0, sticky="ew", pady=(12, 0))

        head = ctk.CTkFrame(pod_card, fg_color="transparent")
        head.pack(fill="x", padx=16, pady=(12, 4))
        ctk.CTkLabel(head, text="POD 联动", font=theme.font(15, "bold"),
                     text_color=theme.TEXT).pack(side="left")
        self.pod_state_label = ctk.CTkLabel(
            head, text="未连接", font=theme.font(11), text_color=theme.FAINT
        )
        self.pod_state_label.pack(side="right")

        btns = ctk.CTkFrame(pod_card, fg_color="transparent")
        btns.pack(fill="x", padx=16, pady=(0, 6))

        self.btn_pod_connect = ctk.CTkButton(
            btns, text="连接 POD", width=132, height=36, corner_radius=10,
            fg_color=theme.SUB, hover_color=theme.SUB_HOVER, text_color=theme.TEXT,
            border_width=1, border_color=theme.ACCENT_LINE,
            text_color_disabled=theme.DISABLED_TEXT,
            font=theme.font(13, "bold"), command=self._on_pod_connect,
        )
        self.btn_pod_connect.grid(row=0, column=0, padx=(0, 8))

        self.btn_pod_query = ctk.CTkButton(
            btns, text="POD 自动查询", width=150, height=36, corner_radius=10,
            fg_color=theme.BUTTON, hover_color=theme.BUTTON_HOVER,
            text_color=theme.ON_ACCENT, text_color_disabled=theme.DISABLED_TEXT,
            font=theme.font(13, "bold"), command=self._on_pod_query,
        )
        self.btn_pod_query.grid(row=0, column=1, padx=(0, 8))
        self.btn_pod_query.grid_remove()

        self.btn_pod_export = ctk.CTkButton(
            btns, text="导出合并表格", width=150, height=36, corner_radius=10,
            fg_color=theme.SUCCESS_BG, hover_color=theme.SUCCESS_HOVER,
            text_color=theme.SUCCESS, border_width=1,
            border_color=theme.SUCCESS_LINE, text_color_disabled=theme.DISABLED_TEXT,
            font=theme.font(13, "bold"), command=self._on_pod_export,
        )
        self.btn_pod_export.grid(row=0, column=2)
        self.btn_pod_export.grid_remove()

        self.pod_hint_label = ctk.CTkLabel(
            pod_card,
            text="先查完物流轨迹，再点「连接 POD」搭建本地桥并检查 Haloo POD 插件，"
                 "通过后会自动出现「POD 自动查询」按钮。",
            font=theme.font(11), text_color=theme.FAINT,
            justify="left", anchor="w", wraplength=640,
        )
        self.pod_hint_label.pack(fill="x", anchor="w", padx=16, pady=(0, 12))

    # ================================================================ 日志
    def _log_widget(self):
        return getattr(self.log_box, "_textbox", self.log_box)

    def _init_log_tags(self):
        try:
            t = self._log_widget()
            t.tag_config("info", foreground=theme.pick(theme.LOG_INFO))
            t.tag_config("ok", foreground=theme.pick(theme.SUCCESS))
            t.tag_config("warn", foreground=theme.pick(theme.WARN))
            t.tag_config("err", foreground=theme.pick(theme.DANGER))
            t.tag_config("human", foreground=theme.pick(theme.PURPLE))
            t.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def _append_log(self, text: str, level: str = "info"):
        try:
            t = self._log_widget()
            t.configure(state="normal")
            t.insert("end", f"[{time.strftime('%H:%M:%S')}] {text}\n", (level,))
            t.see("end")
            t.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    # ================================================================ 拖拽
    def _bind_dnd(self):
        if not (_HAS_DND and getattr(self, "dnd_ready", False)):
            return
        try:
            for w in (self, self.drop_zone, self.drop_label):
                w.drop_target_register(DND_FILES)
                w.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:  # noqa: BLE001
            pass

    def _on_drop(self, event):
        try:
            paths = self.tk.splitlist(event.data)
        except Exception:  # noqa: BLE001
            paths = [event.data]
        for p in paths:
            p = str(p).strip("{}")
            if p.lower().endswith((".xlsx", ".xlsm", ".xls")):
                self._load_file(p)
                return
        show_message(self, "warning", "文件类型不对", "请拖入 .xlsx / .xlsm / .xls 文件。")

    # ================================================================ 文件
    def _choose_file(self):
        path = filedialog.askopenfilename(
            title="选择订单表格",
            filetypes=[("Excel 文件", "*.xlsx *.xlsm *.xls"), ("所有文件", "*.*")],
        )
        if path:
            self._load_file(path)

    def _load_file(self, path: str):
        try:
            df = read_orders(path)
            shipped = filter_shipped(df)
        except Exception as exc:  # noqa: BLE001
            show_message(self, "error", "读取失败", str(exc))
            return

        self.excel_path = path
        self.shipped = shipped
        name = os.path.basename(path)
        self.drop_label.configure(text=name, font=theme.font(13, "bold"))
        self.drop_hint.configure(
            text=f"共 {len(df)} 行 · 已发货 {len(shipped)} 单 · 点此可重新选择"
        )
        self._append_log(f"已载入 {name}：总 {len(df)} 行，筛出“已发货” {len(shipped)} 单", "ok")

        jobs = build_jobs(shipped)
        unknown = sum(1 for j in jobs if not j.carrier)
        if unknown:
            self._append_log(
                f"有 {unknown} 单的“物流方式”识别不出承运商，这些会记为“未识别物流商”跳过", "warn"
            )
        if not len(shipped):
            self._append_log("这张表里没有“订单状态”含“已发货”的行", "warn")

    # ================================================================ 运行控制
    def _collect_settings(self) -> Settings:
        try:
            concurrency = int(self.conc_var.get().strip() or "3")
        except ValueError:
            raise ValueError("“同时查几家承运商”要填整数，比如 3。") from None
        concurrency = max(1, min(6, concurrency))
        try:
            usps_conc = int(self.usps_conc_var.get().strip() or "2")
        except ValueError:
            raise ValueError("“USPS 并发查询数量”要填整数，比如 2。") from None
        usps_conc = max(1, min(3, usps_conc))
        return Settings(
            usps_pre_delay=parse_range(self.pre_var.get(), (5.0, 10.0)),
            usps_post_delay=parse_range(self.post_var.get(), (5.0, 10.0)),
            usps_cooldown_every=10 if self.cool_var.get() else 0,
            usps_concurrency=usps_conc,
            concurrency=concurrency,
            strict_single_event=bool(self.strict_var.get()),
        )

    def _on_start(self):
        if self.worker is not None and self.worker.is_alive():
            return
        if self._pod_querying:
            show_message(self, "warning", "POD 正在查询",
                         "POD 正在查询异常单，请等结果返回后再开始新的物流查询。")
            return
        if not self.excel_path:
            show_message(self, "warning", "还没有选择文件", "请先拖入或选择 Excel 表格。")
            return

        try:
            settings = self._collect_settings()
        except ValueError as exc:
            show_message(self, "error", "设置有问题", str(exc))
            return

        try:
            jobs = build_jobs(filter_shipped(read_orders(self.excel_path)))
        except Exception as exc:  # noqa: BLE001
            show_message(self, "error", "读取失败", str(exc))
            return

        if not jobs:
            show_message(self, "info", "没有要查的单",
                         "表格里没有“订单状态”含“已发货”的行。")
            return

        self.results = []
        self.total_jobs = len(jobs)
        self.progress.set(0)
        self.progress_label.configure(text=f"0 / {len(jobs)}")
        self.summary_label.configure(text="查询结果：异常 0 单")
        self._append_log(
            f"开始查询，共 {len(jobs)} 个单号（浏览器跟随系统代理，Clash 里确认已开“系统代理”）", "ok"
        )

        self.engine = Engine(self._emit)
        self._reset_pod_results()
        self.worker = threading.Thread(
            target=self._worker_main, args=(self.engine, jobs, settings), daemon=True
        )
        self.worker.start()
        self._set_state("running")

    def _worker_main(self, engine: Engine, jobs, settings: Settings):
        try:
            engine.run(jobs, settings)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._emit("log", {"level": "err", "text": f"工作线程异常：{exc}"})
            self._emit(
                "done",
                {"total": len(jobs), "done": len(engine.results), "stopped": True, "error": str(exc)},
            )

    def _on_pause(self):
        if self.engine is None:
            return
        if self.engine.is_paused:
            self.engine.resume()
            self._append_log("继续查询", "info")
            self._set_state("running")
        else:
            self.engine.pause()
            self._append_log("已暂停（当前单号查完后停住）", "warn")
            self._set_state("paused")

    def _on_stop(self):
        if self.engine is None:
            return
        self.engine.stop()
        self._append_log("正在停止…", "warn")
        self._set_state("stopping")

    def _on_human_continue(self):
        if self.engine is None:
            return
        self._hide_banner()
        self.engine.human_continue()
        self._append_log("手动验证完成，继续读取当前页面", "ok")

    def _on_human_skip(self):
        if self.engine is None:
            return
        self._hide_banner()
        self.engine.human_skip()
        self._append_log("已跳过当前单号", "warn")

    def _on_banner_click(self, _event=None):
        """点黄条 = 把正在等验证的浏览器窗口叫到最前面。

        注意这里只置一个标志位：真正能调 page.bring_to_front() 的必须是
        持有这个 page 的工作线程（Playwright 的同步对象线程绑定，UI 线程
        直接调用会抛 "Playwright Sync API ... greenlet" 之类的错）。
        """
        if self.phase == "human" and self.engine is not None:
            self.engine.request_focus()
            self._append_log("点黄条：正在把浏览器窗口切到最前面…", "info")

    # ================================================================ 事件泵
    def _emit(self, kind: str, payload: dict):
        """工作线程唯一允许做的事：把消息塞进队列。"""
        self.queue.put((kind, payload))

    def _emit_pod(self, kind: str, payload: dict):
        """本地桥线程唯一允许做的事：把消息塞进队列，由界面线程处理。"""
        self.queue.put((kind, payload))

    def _pump(self):
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                self._dispatch(kind, payload)
        except queue.Empty:
            pass
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        finally:
            if self.winfo_exists():
                self.after(100, self._pump)

    # ================================================================ POD 本地桥
    def _current_outcomes(self):
        if self.engine is not None:
            results = getattr(self.engine, "results", None)
            if results:
                return list(results)
        return list(self.results)

    def _pod_anomaly_numbers(self):
        numbers = []
        seen = set()
        for outcome in self._current_outcomes():
            if not getattr(outcome, "is_anomaly", False):
                continue
            tracking = str(getattr(getattr(outcome, "job", None), "tracking_no", "") or "").strip()
            if tracking and tracking not in seen:
                seen.add(tracking)
                numbers.append(tracking)
        return numbers

    def _sync_pod_visibility(self):
        try:
            if self._pod_query_visible:
                self.btn_pod_query.grid()
            else:
                self.btn_pod_query.grid_remove()
            if self._pod_result_ready:
                self.btn_pod_export.grid()
            else:
                self.btn_pod_export.grid_remove()
        except Exception:  # noqa: BLE001
            pass

    def _refresh_pod_buttons(self):
        busy = self.phase in ("starting", "running", "paused", "human", "stopping")

        if self._pod_connecting:
            self.btn_pod_connect.configure(
                state="disabled", text="正在连接…", fg_color=theme.DISABLED_BG,
                hover_color=theme.DISABLED_BG, text_color=theme.DISABLED_TEXT,
                border_color=theme.BORDER,
            )
        elif self._pod_connected:
            self.btn_pod_connect.configure(
                state="normal", text="已连接 POD", fg_color=theme.SUCCESS_BG,
                hover_color=theme.SUCCESS_HOVER, text_color=theme.SUCCESS,
                border_color=theme.SUCCESS_LINE,
            )
        else:
            self.btn_pod_connect.configure(
                state="normal", text="连接 POD", fg_color=theme.SUB,
                hover_color=theme.SUB_HOVER, text_color=theme.TEXT,
                border_color=theme.ACCENT_LINE,
            )

        anomalies = len(self._pod_anomaly_numbers())
        can_query = (
            self._pod_connected and not busy and not self._pod_querying and anomalies > 0
        )
        self.btn_pod_query.configure(
            state="normal" if can_query else "disabled",
            text="POD 查询中…" if self._pod_querying else "POD 自动查询",
            fg_color=theme.BUTTON if can_query else theme.DISABLED_BG,
            hover_color=theme.BUTTON_HOVER if can_query else theme.DISABLED_BG,
        )
        self.btn_pod_export.configure(
            state="normal" if self._pod_result_ready else "disabled"
        )
        self._sync_pod_visibility()

    def _on_pod_connect(self):
        if self._pod_connecting:
            return
        if self._pod_querying:
            show_message(self, "warning", "POD 正在查询",
                         "POD 正在查询异常单，请等结果返回后再重新连接本地桥。")
            return

        previous = self.pod_bridge
        self.pod_bridge = None
        if previous is not None:
            try:
                previous.stop()
            except Exception:  # noqa: BLE001
                pass

        self._pod_connected = False
        self._pod_query_visible = False
        self._pod_result_ready = False
        self._pod_task_id = ""
        self.pod_rows = []
        self.pod_result = None
        self._pod_connecting = True
        self.pod_state_label.configure(text="正在连接…")
        self.pod_hint_label.configure(
            text="正在本机搭建 POD 本地桥（127.0.0.1），并等待 Haloo POD 插件握手…"
        )
        self._sync_pod_visibility()
        self._refresh_pod_buttons()
        self._append_log("正在搭建 POD 本地桥（127.0.0.1）…", "info")

        bridge = PodBridge(self._emit_pod, app_version=updater.APP_VERSION)
        self.pod_bridge = bridge
        bridge.connect_async()

    def _on_pod_status(self, payload: dict):
        state = payload.get("state")
        port = payload.get("port")
        if state == "ready":
            self._append_log(
                f"POD 本地桥已启动：127.0.0.1:{port}，等待 Haloo POD 插件（v1.8.0+）握手…",
                "info",
            )
            if self._pod_connecting:
                self.pod_state_label.configure(text=f"等待插件 · {port}")
                self.pod_hint_label.configure(
                    text=f"本地桥 127.0.0.1:{port} 已启动，等待 Haloo POD 插件自动握手"
                         f"（要求插件 v1.8.0 或更新，最长等待 75 秒）；若已装新版仍没反应，"
                         f"请点一下浏览器工具栏的插件图标唤醒后台…"
                )
        elif state == "connected":
            plugin = payload.get("plugin") or {}
            version = str(plugin.get("pluginVersion") or "")
            extension = str(plugin.get("extension") or "HalooPOD")
            self._pod_connecting = False
            self._pod_connected = True
            self._pod_query_visible = True
            self.pod_state_label.configure(text=f"已连接 · {port}" if port else "已连接")
            self.pod_hint_label.configure(
                text=f"插件 {extension} v{version} 已通过检测。查询完成并出现异常单后，"
                     f"点「POD 自动查询」把这些异常单号交给插件查询；结果返回后会出现「导出合并表格」。"
            )
            self._append_log(
                f"POD 插件已连接：{extension} v{version}（本地桥 127.0.0.1:{port}）", "ok"
            )
            self._sync_pod_visibility()
            self._refresh_pod_buttons()
        elif state == "incompatible":
            reason = str(payload.get("reason") or "")
            self._pod_connecting = False
            self._pod_connected = False
            self._pod_query_visible = False
            self._pod_result_ready = False
            self.pod_state_label.configure(
                text="未检测到插件" if reason == "no_response" else "插件不符合要求"
            )
            if reason == "no_response":
                self.pod_hint_label.configure(
                    text="没有检测到符合要求的 Haloo POD 插件（v1.8.0+）。若已安装新版仍超时，"
                         "请点一下浏览器工具栏的插件图标唤醒后台，再点「连接 POD」；"
                         "否则请联系管理员索要最新插件。"
                )
                detail = "本地桥已经搭好，但等待 75 秒后仍没有收到 Haloo POD 插件的握手。"
            else:
                self.pod_hint_label.configure(
                    text="插件版本/协议不符合要求。请联系管理员索要最新插件（v1.8.0+），"
                         "安装并启用后再点「连接 POD」。"
                )
                plugin = payload.get("plugin") or {}
                version = str(plugin.get("pluginVersion") or "未知")
                detail = f"插件不符合要求（{reason}，插件版本 {version}）。"
            self._append_log(f"POD 插件检测未通过：{detail}", "warn")
            self._sync_pod_visibility()
            self._refresh_pod_buttons()

            # 明确被拒绝（版本/协议不符）时停掉旧桥，避免旧插件反复握手刷日志；
            # 单纯超时则保留本地桥继续监听，插件晚些启动也能自动连上。
            if reason != "no_response" and self.pod_bridge is not None:
                try:
                    self.pod_bridge.stop()
                except Exception:  # noqa: BLE001
                    pass

            show_message(
                self, "warning", "插件检测未通过",
                "检测插件不符合程序要求，请联系管理员索要最新插件。\n\n" + detail
                + "\n\n提示：请确认扩展管理页里插件版本为 v1.8.0 且已启用（旧的 1.7.0 版本没有本地桥功能）。",
            )
        elif state == "error":
            self._pod_connecting = False
            self._pod_connected = False
            self._pod_query_visible = False
            self.pod_state_label.configure(text="本地桥启动失败")
            error = str(payload.get("error") or "未知错误")
            self.pod_hint_label.configure(text=f"本地桥搭建失败：{error}")
            self._append_log(f"POD 本地桥搭建失败：{error}", "err")
            self._sync_pod_visibility()
            self._refresh_pod_buttons()
            show_message(self, "error", "本地桥搭建失败", f"{error}")

    def _on_pod_task(self, payload: dict):
        task_id = str(payload.get("taskId") or "")
        if self._pod_task_id and task_id and task_id != self._pod_task_id:
            return
        count = payload.get("count", "")
        self.pod_state_label.configure(text="POD 查询中")
        self.pod_hint_label.configure(text=f"POD 插件已领取任务，正在查询 {count} 个单号…")
        self._append_log(f"POD 插件已领取任务（{count} 个单号），开始查询…", "info")

    def _on_pod_progress(self, payload: dict):
        task_id = str(payload.get("taskId") or "")
        if self._pod_task_id and task_id and task_id != self._pod_task_id:
            return
        done, total = payload.get("done"), payload.get("total")
        message = str(payload.get("message") or "")
        if done is not None and total is not None:
            self.pod_state_label.configure(text=f"POD 查询 {done}/{total}")
            self.pod_hint_label.configure(text=f"POD 正在查询：{done}/{total} {message}".strip())
        if message:
            self._append_log(f"POD 进度：{message}", "info")

    def _on_pod_done(self, payload: dict):
        task_id = str(payload.get("taskId") or "")
        if self._pod_task_id and task_id and task_id != self._pod_task_id:
            return
        self._pod_querying = False
        self._pod_task_id = ""
        self.pod_result = payload
        rows = payload.get("rows")
        self.pod_rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        missing = payload.get("missing") if isinstance(payload.get("missing"), list) else []
        errors = payload.get("errors") if isinstance(payload.get("errors"), list) else []
        self._pod_result_ready = True

        if self.pod_rows:
            self.pod_state_label.configure(text="POD 已返回")
            self.pod_hint_label.configure(
                text=f"POD 查询完成：返回 {len(self.pod_rows)} 行订单，未查到 {len(missing)} 个单号。"
                     f"点「导出合并表格」保存（原异常表 + 订单分表）。"
            )
            self._append_log(
                f"POD 查询完成：返回 {len(self.pod_rows)} 行订单，未查到 {len(missing)} 个单号", "ok"
            )
        else:
            self.pod_state_label.configure(text="POD 无结果")
            error = str(payload.get("error") or "没有查到结果")
            self.pod_hint_label.configure(
                text=f"POD 没有返回订单（{error}）。仍可点「导出合并表格」导出异常单，订单分表只会是表头。"
            )
            self._append_log(f"POD 没有查到结果：{error}", "warn")
        for err in errors[:3]:
            self._append_log(f"POD 插件报告：{err}", "warn")
        self._sync_pod_visibility()
        self._refresh_pod_buttons()

    def _on_pod_query(self):
        if self._pod_querying:
            return
        if self._pod_connecting or not self._pod_connected or self.pod_bridge is None:
            show_message(self, "warning", "还没有连接 POD",
                         "请先点击「连接 POD」，完成本地桥搭建和插件检测后再查询。")
            return
        if not self.pod_bridge.plugin_alive():
            self._pod_connected = False
            self._pod_query_visible = False
            self.pod_state_label.configure(text="插件已断开")
            self.pod_hint_label.configure(text="POD 插件连接已断开，请重新点击「连接 POD」。")
            self._sync_pod_visibility()
            self._refresh_pod_buttons()
            show_message(self, "warning", "POD 插件已断开",
                         "POD 插件连接已断开，请重新点击「连接 POD」完成握手。")
            return
        if self.phase in ("starting", "running", "paused", "human", "stopping"):
            show_message(self, "warning", "物流查询进行中",
                         "请等物流查询结束后，再把这些异常单发给 POD 查询。")
            return
        numbers = self._pod_anomaly_numbers()
        if not numbers:
            show_message(self, "info", "还没有异常单",
                         "请先完成物流查询并确认存在异常单，再发送给 POD。")
            return

        self._pod_task_id = ""
        self._pod_result_ready = False
        self.pod_rows = []
        self.pod_result = None
        self._pod_querying = True
        task_id = self.pod_bridge.submit_task(numbers)
        self._pod_task_id = task_id
        self.pod_state_label.configure(text="等待插件领取任务…")
        self.pod_hint_label.configure(text=f"已发送 {len(numbers)} 个异常单号给 Pod 插件，等待查询结果…")
        self._append_log(f"已将 {len(numbers)} 个异常单号发给 POD 插件查询（任务 {task_id}）", "ok")
        self._sync_pod_visibility()
        self._refresh_pod_buttons()

    def _reset_pod_results(self):
        self.pod_result = None
        self.pod_rows = []
        self._pod_result_ready = False
        self._pod_task_id = ""
        if self._pod_connected:
            self.pod_hint_label.configure(
                text="已连接 POD。查询出异常单后可点「POD 自动查询」，结果返回后导出合并表格。"
            )
        self._sync_pod_visibility()
        self._refresh_pod_buttons()

    # ================================================================ 事件分发
    def _dispatch(self, kind: str, payload: dict):
        if kind in ("pod_status", "pod_task", "pod_progress", "pod_done"):
            handler = {
                "pod_status": self._on_pod_status,
                "pod_task": self._on_pod_task,
                "pod_progress": self._on_pod_progress,
                "pod_done": self._on_pod_done,
            }[kind]
            handler(payload)
            return

        if kind == "update":
            self._update_busy = False
            release = payload.get("release")
            silent = payload.get("silent", False)
            if release is None:
                reason = payload.get("reason", "检查更新失败")
                self._update_phase = "check_failed"
                self._update_error = reason
                try:
                    self.version_label.configure(
                        text=f"v{updater.APP_VERSION} · 更新检查失败，点击重试"
                    )
                except Exception:  # noqa: BLE001
                    pass
                self._append_log(f"检查更新失败：{reason}", "warn")
                if not silent:
                    show_message(self, "warning", "检查更新失败",
                                 f"暂时检查不了更新：\n{reason}")
                return
            latest = release.version
            if not updater.is_newer(latest):
                self._update_info = release
                self._update_phase = "uptodate"
                try:
                    self.version_label.configure(
                        text=f"v{updater.APP_VERSION} · 已是最新版本"
                    )
                except Exception:  # noqa: BLE001
                    pass
                self._append_log(f"已经是最新版本（v{updater.APP_VERSION}）", "ok")
                if not silent:
                    show_message(self, "info", "检查更新",
                                 f"已经是最新版本 v{updater.APP_VERSION}。")
                return
            self._update_info = release
            self._update_phase = "available"
            self._update_error = ""
            try:
                self.version_label.configure(text=f"v{updater.APP_VERSION} · Premium Soft UI")
            except Exception:  # noqa: BLE001
                pass
            self._refresh_update_badge()
            self._append_log(f"发现新版本 v{latest}（当前 v{updater.APP_VERSION}）", "ok")
            if not silent:
                self._open_update_dialog()
            return

        if kind == "update_progress":
            self._update_done = int(payload.get("done", 0) or 0)
            total = int(payload.get("total", 0) or 0)
            if total > 0:
                self._update_total = total
            self._refresh_update_badge()
            self._sync_update_dialog()
            return

        if kind == "update_ready":
            self._update_path = str(payload.get("path", ""))
            self._update_phase = "ready"
            self._update_error = ""
            self._update_done = self._update_total or self._update_done
            self._append_log(f"更新包下载完成：{self._update_path}（SHA256 校验通过）", "ok")
            self._refresh_update_badge()
            if self._update_dialog is None:
                self._open_update_dialog()
            else:
                self._sync_update_dialog()
            return

        if kind == "update_failed":
            self._update_phase = "download_failed"
            self._update_error = str(payload.get("error", ""))
            self._append_log(f"更新包下载失败：{self._update_error}", "err")
            self._refresh_update_badge()
            self._sync_update_dialog()
            show_message(self, "error", "更新失败",
                         f"更新包下载失败：\n{self._update_error}")
            return

        if kind == "log":
            self._append_log(payload.get("text", ""), payload.get("level", "info"))
            return

        if kind == "state":
            self._set_state(payload.get("state", "running"))
            return

        if kind == "batch_start":
            total = payload.get("count", 0)
            if payload.get("retry"):
                self.progress.set(
                    payload.get("retry_done", 0) / max(payload.get("retry_total", 1), 1)
                )
                self.progress_label.configure(
                    text=(
                        f"失败补查 {payload.get('retry_done', 0)} / {payload.get('retry_total', 0)}  ·  "
                        f"正在批量查询 {payload.get('label', '')} 第 {payload.get('index', 1)}/{payload.get('total', 1)} 批（{total} 个单号）"
                    )
                )
                return
            self.progress.set(len(self.results) / max(self.total_jobs, 1))
            self.progress_label.configure(
                text=(
                    f"{len(self.results)} / {self.total_jobs}  ·  "
                    f"正在批量查询 {payload.get('label', '')} 第 {payload.get('index', 1)}/{payload.get('total', 1)} 批（{total} 个单号）"
                )
            )
            return

        if kind == "row_start":
            job = payload["job"]
            n, total = payload["n"], payload["total"]
            task = payload.get("task", "")
            prefix = f"[{task}] " if task else ""
            if payload.get("retry"):
                self.progress.set(
                    payload.get("retry_done", 0) / max(payload.get("retry_total", 1), 1)
                )
                self.progress_label.configure(
                    text=(
                        f"失败补查 {payload.get('retry_done', 0)} / {payload.get('retry_total', 0)}  ·  "
                        f"{prefix}正在查 {job.tracking_no or '（无单号）'}"
                    )
                )
            else:
                # 并发的几条通道各自报进度，所以进度条按"已完成数"走，不看通道自己的 n
                self.progress.set(len(self.results) / max(total, 1))
                self.progress_label.configure(
                    text=f"{len(self.results)} / {total}  ·  {prefix}正在查 {job.tracking_no or '（无单号）'}"
                )
            label = job.carrier.upper() if job.carrier else "未识别"
            self._append_log(f"{prefix}[{n}/{total}] {label}  {job.tracking_no or '（无单号）'}", "info")
            return

        if kind == "row_done":
            outcome = payload["outcome"]
            n, total = payload["n"], payload["total"]
            task = payload.get("task", "")
            prefix = f"[{task}] " if task else ""
            self.results.append(outcome)
            self.progress.set(n / max(total, 1))
            if outcome.review:
                text = "待复核：只有面单类记录，但轨迹不止一条"
                level = "warn"
            else:
                text = VERDICT_TEXT.get(outcome.verdict, outcome.verdict)
                level = "ok" if outcome.verdict in ("moving", "delivered") else (
                    "err" if outcome.verdict == "label_only" else "warn"
                )
            self._append_log(f"{prefix}   → {text}（{len(outcome.events)} 条轨迹，{outcome.elapsed:.1f}s）", level)
            self._refresh_summary(total)
            self._refresh_pod_buttons()
            return

        if kind == "row_updated":
            outcome = payload["outcome"]
            total = payload["total"]
            task = payload.get("task", "")
            prefix = f"[{task}] " if task else ""
            idx = next(
                (i for i, o in enumerate(self.results) if o.job.index == outcome.job.index),
                None,
            )
            if idx is None:
                self.results.append(outcome)
            else:
                self.results[idx] = outcome
            retry_done = payload.get("retry_done", 0)
            retry_total = payload.get("retry_total", 0)
            self.progress.set(retry_done / max(retry_total, 1))
            self.progress_label.configure(
                text=(
                    f"失败补查 {retry_done} / {retry_total}  ·  "
                    f"{prefix}{outcome.job.tracking_no or '（无单号）'}"
                )
            )
            if outcome.review:
                text = "待复核：只有面单类记录，但轨迹不止一条"
                level = "warn"
            else:
                text = VERDICT_TEXT.get(outcome.verdict, outcome.verdict)
                level = "ok" if outcome.verdict in ("moving", "delivered") else (
                    "err" if outcome.verdict == "label_only" else "warn"
                )
            self._append_log(
                f"{prefix}【补查 {retry_done}/{retry_total}】{outcome.job.tracking_no} → {text}"
                f"（{len(outcome.events)} 条轨迹，{outcome.elapsed:.1f}s）",
                level,
            )
            self._refresh_summary(total)
            self._refresh_pod_buttons()
            return

        if kind == "need_human":
            self._show_banner(
                payload.get("reason", ""),
                payload.get("round", 1),
                payload.get("max", 3),
                payload.get("task", ""),
            )
            return

        if kind == "human_cleared":
            self._hide_banner()
            return

        if kind == "done":
            self._on_done(payload)
            return

    def _refresh_summary(self, total: int):
        anomaly = sum(1 for o in self.results if o.is_anomaly)
        review = sum(1 for o in self.results if o.review)
        failed = sum(1 for o in self.results if o.verdict in ("failed", "unsupported"))
        self.summary_label.configure(
            text=f"异常 {anomaly} 单  ·  待复核 {review}  ·  失败/跳过 {failed}  ·  已查 {len(self.results)}/{total}"
        )

    def _on_done(self, payload: dict):
        self._hide_banner()
        self._set_state("done")
        done = payload.get("done", len(self.results))
        total = payload.get("total", len(self.results))
        anomaly = sum(1 for o in self.results if o.is_anomaly)
        self._refresh_summary(total)
        self.progress.set(1 if total and done >= total else self.progress.get())
        self.progress_label.configure(text=f"完成 {done} / {total}")

        if payload.get("error"):
            self._append_log(f"运行出错：{payload['error']}", "err")
        elif payload.get("stopped"):
            self._append_log(f"已停止：共查 {done} 单，异常 {anomaly} 单", "warn")
        else:
            self._append_log(f"全部完成：共查 {done} 单，异常 {anomaly} 单", "ok")
            show_message(
                self, "success", "查询完成",
                f"共查询 {done} 单。\n\n异常（只有面单没有更新）：{anomaly} 单\n\n"
                "点“导出异常结果”保存 Excel。",
            )
        self._set_state("done")

    # ================================================================ 横幅
    def _show_banner(self, reason: str, rnd: int, total_round: int, task: str = ""):
        who = f"[{task}] " if task else ""
        self.banner_text.configure(
            text=f"{who}原因：{reason}（第 {rnd}/{total_round} 次）\n"
            "浏览器窗口已经自动切到最前面。如果你又把它点丢了，"
            "点这条黄条就能再叫回来；验证完成后点【已处理，继续】。"
        )
        self.banner.grid()
        self.banner.tkraise()
        self._set_state("human")
        self._append_log(f"{who}⏸ 需要人工处理：{reason}", "human")
        try:
            self.bell()
            self.deiconify()
            self.lift()
        except Exception:  # noqa: BLE001
            pass

    def _hide_banner(self):
        try:
            self.banner.grid_remove()
        except Exception:  # noqa: BLE001
            pass

    # ================================================================ 状态
    def _set_state(self, state: str):
        self.phase = state
        try:
            if state == "human":
                pill_fg, pill_text = theme.WARN_BG, theme.WARN
            elif state == "done":
                pill_fg, pill_text = theme.SUCCESS_BG, theme.SUCCESS
            elif state in ("starting", "running", "paused", "stopping"):
                pill_fg, pill_text = theme.ACCENT_SOFT, theme.ACCENT_TEXT
            else:
                pill_fg, pill_text = theme.SUB, theme.MUTED
            self.state_label.configure(
                text=self.STATE_TEXT.get(state, state), fg_color=pill_fg, text_color=pill_text
            )
        except Exception:  # noqa: BLE001
            pass

        busy = state in ("starting", "running", "paused", "human", "stopping")
        has_results = bool(self._current_outcomes())
        pause_on = state in ("running", "paused")
        start_disabled = busy or self._pod_querying

        # 按钮禁用后默认只是文字变灰、底色照旧，看上去还像能点；
        # 这里把「可点 / 不可点」两套配色显式写出来。
        self.btn_start.configure(
            state="disabled" if start_disabled else "normal",
            fg_color=theme.DISABLED_BG if start_disabled else theme.BUTTON,
            hover_color=theme.DISABLED_BG if start_disabled else theme.BUTTON_HOVER,
            text_color_disabled=theme.DISABLED_TEXT,
        )
        self.btn_pause.configure(
            state="normal" if pause_on else "disabled",
            text="继续" if state == "paused" else "暂停",
            fg_color=theme.ACCENT_SOFT if pause_on else theme.DISABLED_BG,
            hover_color=theme.ACCENT_SOFT_HOVER if pause_on else theme.DISABLED_BG,
            text_color=theme.ACCENT_TEXT if pause_on else theme.DISABLED_TEXT,
            text_color_disabled=theme.DISABLED_TEXT,
        )
        self.btn_stop.configure(
            state="normal" if busy else "disabled",
            fg_color=theme.DANGER_BG if busy else theme.DISABLED_BG,
            hover_color=theme.DANGER_HOVER if busy else theme.DISABLED_BG,
            text_color=theme.DANGER if busy else theme.DISABLED_TEXT,
            text_color_disabled=theme.DISABLED_TEXT,
        )
        export_on = has_results and not busy
        self.btn_export.configure(
            state="normal" if export_on else "disabled",
            fg_color=theme.SUCCESS_BG if export_on else theme.DISABLED_BG,
            hover_color=theme.SUCCESS_HOVER if export_on else theme.DISABLED_BG,
            text_color=theme.SUCCESS if export_on else theme.DISABLED_TEXT,
            text_color_disabled=theme.DISABLED_TEXT,
        )
        # 日志什么时候都能导，查询中也允许（方便边跑边存证）
        self.btn_log.configure(state="normal")
        self._refresh_pod_buttons()

    # ================================================================ 导出
    def _on_export_log(self):
        """把 ④ 实时日志 里的全部内容存成一个 txt。"""
        try:
            text = self._log_widget().get("1.0", "end-1c")
        except Exception:  # noqa: BLE001
            text = ""
        if not text.strip():
            show_message(self, "info", "没有日志", "日志窗口还是空的，先跑一次查询吧。")
            return

        default = f"log_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        path = filedialog.asksaveasfilename(
            title="导出日志",
            defaultextension=".txt",
            initialfile=default,
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as exc:
            show_message(self, "error", "导出失败", f"{type(exc).__name__}: {exc}")
            return
        self._append_log(f"已导出日志：{path}", "ok")

    def _on_export(self):
        outcomes = self._current_outcomes()
        if not outcomes:
            show_message(self, "info", "没有结果", "还没有查询结果可以导出。")
            return

        default = f"物流异常单_{time.strftime('%Y%m%d_%H%M')}.xlsx"
        path = filedialog.asksaveasfilename(
            title="导出查询结果",
            defaultextension=".xlsx",
            initialfile=default,
            filetypes=[("Excel 文件", "*.xlsx")],
        )
        if not path:
            return

        try:
            counts = export_results(outcomes, path)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            show_message(self, "error", "导出失败", f"{type(exc).__name__}: {exc}")
            return

        self._append_log(
            f"已导出 {path}（异常 {counts['异常单']} 单，待复核 {counts['待复核']} 单）", "ok"
        )
        if show_message(
            self, "success", "导出成功",
            f"文件已保存：\n{path}\n\n"
            f"异常单：{counts['异常单']} 行\n待复核：{counts['待复核']} 行\n"
            f"全部结果：{counts['全部结果']} 行\n\n要打开所在文件夹吗？",
            ask=True,
        ):
            try:
                os.startfile(os.path.dirname(path))  # noqa: S606
            except Exception:  # noqa: BLE001
                pass

    def _on_pod_export(self):
        if not self._pod_result_ready:
            return
        outcomes = self._current_outcomes()
        if not any(getattr(o, "is_anomaly", False) for o in outcomes):
            show_message(self, "info", "没有异常单", "还没有异常单可以导出合并表格。")
            return

        default = f"HalooPOD合并_{time.strftime('%Y%m%d_%H%M')}.xlsx"
        path = filedialog.asksaveasfilename(
            title="导出合并表格",
            defaultextension=".xlsx",
            initialfile=default,
            filetypes=[("Excel 文件", "*.xlsx")],
        )
        if not path:
            return

        try:
            counts = export_pod_merged(outcomes, self.pod_rows, path)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            show_message(self, "error", "导出失败", f"{type(exc).__name__}: {exc}")
            return

        self._append_log(
            f"已导出合并表格：{path}（异常单 {counts['异常单']} 行，待复核 {counts['待复核']} 行，"
            f"全部结果 {counts['全部结果']} 行，订单分表 {counts['订单']} 行；"
            f"POD 命中 {counts['匹配单号']} 个单号，未查到 {counts['未查到']} 个单号）",
            "ok",
        )
        if show_message(
            self, "success", "导出成功",
            f"文件已保存：\n{path}\n\n"
            f"异常单：{counts['异常单']} 行\n待复核：{counts['待复核']} 行\n"
            f"全部结果：{counts['全部结果']} 行\n订单（POD 分表）：{counts['订单']} 行\n"
            f"POD 命中：{counts['匹配单号']} 个单号\n"
            f"POD 未查到：{counts['未查到']} 个单号（只保留在异常单里）\n\n"
            "要打开所在文件夹吗？",
            ask=True,
        ):
            try:
                os.startfile(os.path.dirname(path))  # noqa: S606
            except Exception:  # noqa: BLE001
                pass

    # ================================================================ 退出
    def _on_close(self):
        if self.worker is not None and self.worker.is_alive():
            if not show_message(
                self, "warning", "正在查询", "查询还没结束，确定要退出吗？", ask=True
            ):
                return
            if self.engine is not None:
                self.engine.stop()
            self.worker.join(timeout=6)
        if self.pod_bridge is not None:
            try:
                self.pod_bridge.stop()
            except Exception:  # noqa: BLE001
                pass
            self.pod_bridge = None
        self.destroy()
