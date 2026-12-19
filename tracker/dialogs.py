# -*- coding: utf-8 -*-
"""Premium Soft UI 风格的消息弹窗（替代系统 messagebox）。

用法：
    show_message(parent, "info"|"warning"|"error"|"success", "标题", "内容")
    show_message(parent, "warning", "标题", "内容", ask=True)  # 返回 True/False

弹窗为模态（transient + grab_set），支持 Enter（确定/是）与 Esc（关闭/否），
所有颜色取自 theme，浅色/深色主题自动适配。
"""
from __future__ import annotations

import customtkinter as ctk

from . import theme

_KINDS = {
    "info": (theme.ACCENT, theme.ACCENT_SOFT, "i"),
    "warning": (theme.WARN, theme.WARN_BG, "!"),
    "error": (theme.DANGER, theme.DANGER_BG, "×"),
    "success": (theme.SUCCESS, theme.SUCCESS_BG, "✓"),
}


def show_message(parent, kind: str = "info", title: str = "提示", message: str = "",
                 ask: bool = False) -> bool:
    """显示一个 Premium Soft UI 弹窗。

    ask=True 时为确认框（是/否），返回 True 表示点「是」或按 Enter；
    ask=False 时返回 True（关闭/确定）。
    """
    if parent is None:
        return False
    accent, accent_bg, glyph = _KINDS.get(kind, _KINDS["info"])
    result = {"ok": False}

    win = ctk.CTkToplevel(parent)
    win.withdraw()
    win.title(title)
    win.configure(fg_color=theme.WINDOW)
    win.resizable(False, False)
    try:
        win.transient(parent)
    except Exception:  # noqa: BLE001
        pass

    card = ctk.CTkFrame(
        win, fg_color=theme.CARD, corner_radius=14,
        border_width=1, border_color=theme.BORDER,
    )
    card.pack(fill="both", expand=True, padx=14, pady=14)

    head = ctk.CTkFrame(card, fg_color="transparent")
    head.pack(fill="x", padx=22, pady=(20, 0))

    badge = ctk.CTkLabel(
        head, text=glyph, width=30, height=30, corner_radius=15,
        fg_color=accent_bg, text_color=accent, font=theme.font(16, "bold"),
    )
    badge.pack(side="left")

    title_label = ctk.CTkLabel(
        head, text=title, font=theme.font(16, "bold"),
        text_color=theme.TEXT, anchor="w", justify="left",
    )
    title_label.pack(side="left", padx=(10, 0))

    msg_label = ctk.CTkLabel(
        card, text=message, font=theme.font(13), text_color=theme.TEXT,
        justify="left", anchor="w", wraplength=430,
    )
    msg_label.pack(fill="x", padx=24, pady=(14, 6))

    btns = ctk.CTkFrame(card, fg_color="transparent")
    btns.pack(fill="x", padx=22, pady=(10, 20))

    def _close(value: bool):
        result["ok"] = value
        try:
            win.grab_release()
        except Exception:  # noqa: BLE001
            pass
        win.destroy()

    if ask:
        ctk.CTkButton(
            btns, text="否", width=88, height=34, corner_radius=9,
            fg_color=theme.SUB, hover_color=theme.SUB_HOVER,
            text_color=theme.TEXT, font=theme.font(13),
            border_width=1, border_color=theme.BORDER,
            command=lambda: _close(False),
        ).pack(side="right", padx=(8, 0))
        yes_btn = ctk.CTkButton(
            btns, text="是", width=88, height=34, corner_radius=9,
            fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT, font=theme.font(13, "bold"),
            command=lambda: _close(True),
        )
        yes_btn.pack(side="right")
        default_btn = yes_btn
    else:
        default_btn = ctk.CTkButton(
            btns, text="确定", width=88, height=34, corner_radius=9,
            fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
            text_color=theme.ON_ACCENT, font=theme.font(13, "bold"),
            command=lambda: _close(True),
        )
        default_btn.pack(side="right")

    win.protocol("WM_DELETE_WINDOW", lambda: _close(False))
    win.bind("<Return>", lambda _e: default_btn.invoke())
    win.bind("<Escape>", lambda _e: _close(False))
    default_btn.focus_set()

    # 居中于父窗口
    win.update_idletasks()
    try:
        parent.update_idletasks()
        pw = parent.winfo_width()
        ph = parent.winfo_height()
        px = parent.winfo_rootx()
        py = parent.winfo_rooty()
        ww = max(360, win.winfo_reqwidth())
        wh = win.winfo_reqheight()
        pos_x = max(px + (pw - ww) // 2, 0)
        pos_y = max(py + (ph - wh) // 2, 0)
    except Exception:  # noqa: BLE001
        pos_x, pos_y = 220, 160
    win.geometry(f"+{pos_x}+{pos_y}")
    win.deiconify()
    try:
        win.lift()
        win.grab_set()
        win.focus_force()
    except Exception:  # noqa: BLE001
        pass
    try:
        parent.wait_window(win)
    except Exception:  # noqa: BLE001
        pass
    return result["ok"]
