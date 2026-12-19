# -*- coding: utf-8 -*-
"""Premium Soft UI 主题（浅色 / 深色）。

所有颜色都写成 CustomTkinter 的 (light, dark) 元组，切换外观模式时
控件自动取对应值；原生 Tk 的日志标签用 pick() 解析成具体色值。
主题偏好单独保存在 %LOCALAPPDATA%\\OrderTracker\\ui_theme.json，
不碰业务配置（Settings）。
"""
from __future__ import annotations

import json
import os

import customtkinter as ctk

# ---- Premium Soft UI 颜色系统（与 docs/PREMIUM_SOFT_UI.md 一致）----------------
WINDOW = ("#F3F6FA", "#171D28")
CARD = ("#FFFFFF", "#222B39")
SUB = ("#EAF0F7", "#293547")
SUB_HOVER = ("#DCE7F4", "#33425A")
INPUT = ("#FFFFFF", "#1D2633")
BORDER = ("#E3EAF2", "#354154")
ACCENT = ("#3478D4", "#6D9FEA")
ACCENT_HOVER = ("#2868C2", "#5A8DD9")
# 实心按钮用略深的蓝，保证深色模式下白字仍有足够对比度
BUTTON = ("#3478D4", "#3A6FC0")
BUTTON_HOVER = ("#2868C2", "#3262AC")
ACCENT_TEXT = ("#2868C2", "#8FB7F0")
ACCENT_SOFT = ("#EAF1FB", "#263447")
ACCENT_SOFT_HOVER = ("#DCE8F8", "#2E3F55")
ACCENT_LINE = ("#C9DAF0", "#3B4E68")
TEXT = ("#26364A", "#E5EBF4")
MUTED = ("#738197", "#9AA9BD")
FAINT = ("#95A2B4", "#7F8FA5")
WHITE = "#FFFFFF"
ON_ACCENT = "#FFFFFF"

# 状态色（柔和、低饱和；深浅两套）
SUCCESS = ("#2E8B60", "#7CC59E")
SUCCESS_BG = ("#E9F5EF", "#24382E")
SUCCESS_HOVER = ("#DAEDE2", "#2C4437")
SUCCESS_LINE = ("#BFDFCD", "#3A5A49")
WARN = ("#B0782C", "#D8B077")
WARN_BG = ("#FBF3E6", "#3A2F20")
WARN_HOVER = ("#F5E7CF", "#46392A")
WARN_LINE = ("#EAD3AE", "#5C4A33")
DANGER = ("#C05656", "#E08B8B")
DANGER_BG = ("#FAECEC", "#3A2628")
DANGER_HOVER = ("#F5DCDC", "#483034")
DANGER_LINE = ("#EFCACA", "#623F42")
PURPLE = ("#6E5AA8", "#B39ADB")

DISABLED_BG = ("#E3EAF2", "#2A3445")
DISABLED_TEXT = ("#A3B0C2", "#6F7F95")
SWITCH_BG = ("#D3DDEA", "#354154")
SWITCH_BUTTON = ("#FFFFFF", "#DCE4EF")
SCROLL = ("#DCE4EE", "#3A4658")
LOG_BG = ("#FAFBFD", "#1B2432")
LOG_INFO = ("#3C4C61", "#A9B7CB")

FONT_CANDIDATES = ("Microsoft YaHei UI", "Microsoft YaHei", "微软雅黑", "Segoe UI", "Arial")
MONO_CANDIDATES = ("Consolas", "Cascadia Mono", "Courier New")
FONT_FAMILY = "Microsoft YaHei UI"
MONO_FAMILY = "Consolas"


def init_fonts(root) -> None:
    """按当前系统实际可用的字体选，缺字体也不至于异常。"""
    global FONT_FAMILY, MONO_FAMILY
    try:
        from tkinter import font as tkfont

        families = set(tkfont.families(root))
        for name in FONT_CANDIDATES:
            if name in families:
                FONT_FAMILY = name
                break
        for name in MONO_CANDIDATES:
            if name in families:
                MONO_FAMILY = name
                break
    except Exception:  # noqa: BLE001
        pass


def font(size: int = 13, weight: str | None = None):
    if weight:
        return (FONT_FAMILY, size, weight)
    return (FONT_FAMILY, size)


def mono(size: int = 12):
    return (MONO_FAMILY, size)


# ---- 主题偏好（独立文件，不影响业务配置）--------------------------------------
def _theme_file() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "OrderTracker")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        pass
    return os.path.join(folder, "ui_theme.json")


def load_mode() -> str:
    """返回 "light" 或 "dark"；没写过默认浅色。"""
    try:
        with open(_theme_file(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        mode = str(data.get("appearance", "light")).lower()
        return "dark" if mode == "dark" else "light"
    except Exception:  # noqa: BLE001
        return "light"


def save_mode(mode: str) -> None:
    try:
        with open(_theme_file(), "w", encoding="utf-8") as fh:
            json.dump({"appearance": "dark" if mode == "dark" else "light"}, fh)
    except Exception:  # noqa: BLE001
        pass


def pick(color) -> str:
    """把 (light, dark) 元组解析成当前外观模式的十六进制颜色。"""
    if isinstance(color, (tuple, list)) and len(color) == 2:
        dark = str(ctk.get_appearance_mode()).lower() == "dark"
        return color[1] if dark else color[0]
    return str(color)


def apply_mode(mode: str) -> None:
    ctk.set_appearance_mode("dark" if mode == "dark" else "light")
