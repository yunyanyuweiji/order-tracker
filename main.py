# -*- coding: utf-8 -*-
"""程序入口。

双击生成好的 .exe，或者 `python main.py`，都会走到这里。

注意：Playwright 的同步 API 一定要在工作线程里跑（tracker/engine.py 已经这么做了），
Tk 必须在主线程，两者不能混。
"""
from __future__ import annotations

import os
import sys
import traceback

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _enable_dpi_awareness() -> None:
    """Windows 高分屏下不加这行，界面会被系统缩放糊成一片。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)   # Win 8.1+
        except Exception:  # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()         # Win 7 兜底
    except Exception:  # noqa: BLE001
        pass


def _friendly_crash(exc: BaseException) -> None:
    """缺依赖时别只丢一个红字堆栈，告诉用户该装什么。"""
    import tkinter.messagebox as mb

    text = f"{type(exc).__name__}: {exc}"
    hint = ""
    if isinstance(exc, ModuleNotFoundError):
        pkg = (exc.name or "").split(".")[0]
        mapping = {
            "customtkinter": "customtkinter",
            "playwright": "playwright",
            "pandas": "pandas",
            "openpyxl": "openpyxl",
            "tkinterdnd2": "tkinterdnd2",
        }
        need = mapping.get(pkg, pkg)
        hint = f"\n\n缺少依赖 {need}，请先运行：\n  pip install -r requirements.txt\n  python -m playwright install chromium"

    try:
        mb.showerror("启动失败", text + hint)
    except Exception:  # noqa: BLE001
        print(text + hint)


def main() -> int:
    _enable_dpi_awareness()
    try:
        from tracker.ui import App
    except BaseException as exc:  # noqa: BLE001
        traceback.print_exc()
        _friendly_crash(exc)
        return 1

    app = App()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
