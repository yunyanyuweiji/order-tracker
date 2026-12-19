# -*- coding: utf-8 -*-
"""把 Playwright 拉起来的浏览器窗口最小化到任务栏，只在需要人工时弹回来。

为什么不用 pygetwindow / pywin32：
  这两个都要额外装依赖，装到便携 Python / 打包 exe 里都是坑（pywin32 还要
  按位数匹配）。这里直接用 ctypes 调 user32，零依赖、打包不会多一个 dll。

如何只认"我们自己的"浏览器窗口：
  启动浏览器**之前**给桌面上现有的浏览器窗口拍个快照，启动后新出现、且
  进程名是 chrome / msedge / chromium 的顶层窗口才算我们的。
  这样不会误伤用户自己开着的 Chrome。

注意：Chromium 并没有 `--start-minimized` 这个开关（那是 Electron 的），
传了也会被忽略，所以这里用 Win32 的 ShowWindow 真正去最小化。
"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes
from typing import Iterable, List, Set

_IS_WINDOWS = sys.platform == "win32"

SW_MINIMIZE = 6
SW_RESTORE = 9
SW_SHOWMAXIMIZED = 3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_BROWSER_EXES = {"chrome.exe", "msedge.exe", "chromium.exe", "chrome_proxy.exe"}

_lock = threading.Lock()
_tracked: Set[int] = set()

if _IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
else:  # pragma: no cover - 只有 Windows 有这套 API
    _user32 = None
    _kernel32 = None
    _EnumProc = None


def available() -> bool:
    return _IS_WINDOWS


def _process_name(pid: int) -> str:
    if not _kernel32:
        return ""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def _browser_windows() -> List[int]:
    """当前桌面上所有"可见、有标题、进程是浏览器"的顶层窗口。"""
    if not _user32:
        return []
    found: List[int] = []

    def _cb(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            if _user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            pid = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if _process_name(pid.value) in _BROWSER_EXES:
                found.append(int(hwnd))
        except Exception:  # noqa: BLE001  枚举途中窗口被销毁是常事
            pass
        return True

    try:
        _user32.EnumWindows(_EnumProc(_cb), 0)
    except Exception:  # noqa: BLE001
        return found
    return found


def snapshot() -> Set[int]:
    """启动浏览器之前拍快照。"""
    return set(_browser_windows())


def _is_window(hwnd: int) -> bool:
    try:
        return bool(_user32 and _user32.IsWindow(hwnd))
    except Exception:  # noqa: BLE001
        return False


def is_minimized(hwnd: int) -> bool:
    try:
        return bool(_user32 and _user32.IsIconic(hwnd))
    except Exception:  # noqa: BLE001
        return False


def _show(hwnd: int, cmd: int) -> None:
    try:
        _user32.ShowWindow(hwnd, cmd)
    except Exception:  # noqa: BLE001
        pass


def minimize(handles: Iterable[int]) -> int:
    n = 0
    for hwnd in list(handles):
        if _is_window(hwnd):
            _show(hwnd, SW_MINIMIZE)
            n += 1
    return n


def restore(handles: Iterable[int]) -> int:
    """从任务栏还原到**原来的大小**并置顶（v20：不再强制最大化）。

    只恢复传进来的窗口，调用方负责只传"出问题的那一个会话"的窗口句柄；
    SW_RESTORE 会保留窗口最小化之前的位置/大小（如果之前就是最大化，也还是最大化）。
    """
    n = 0
    for hwnd in list(handles):
        if not _is_window(hwnd):
            continue
        try:
            _user32.ShowWindow(hwnd, SW_RESTORE)
            _user32.SetForegroundWindow(hwnd)
            _user32.BringWindowToTop(hwnd)
            n += 1
        except Exception:  # noqa: BLE001
            continue
    return n


def track_new(before: Set[int], timeout: float = 10.0) -> Set[int]:
    """等浏览器窗口出现并立刻最小化，返回本轮新窗口句柄（并入全局跟踪表）。

    Playwright 的启动是异步的：launch() 返回时窗口可能还没映射出来，
    所以要轮询一小会儿；找到之后再多看两轮，防止第二个窗口（下载/弹窗）漏掉。
    """
    if not _IS_WINDOWS:
        return set()
    seen: Set[int] = set()
    appeared_at = 0.0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        new = {h for h in _browser_windows() if h not in before and h not in seen}
        if new:
            for hwnd in new:
                _show(hwnd, SW_MINIMIZE)
            seen |= new
            appeared_at = appeared_at or time.monotonic()
        if seen and time.monotonic() - appeared_at > 1.2:
            break
        time.sleep(0.35)
    if seen:
        with _lock:
            _tracked.update(seen)
    return seen


def restore_tracked() -> int:
    with _lock:
        handles = set(_tracked)
    return restore(handles)


def minimize_tracked() -> int:
    with _lock:
        handles = set(_tracked)
    n = minimize(handles)
    with _lock:
        # 已经关掉的窗口别再留着占位
        _tracked.intersection_update(h for h in handles if _is_window(h))
    return n


def tracked_count() -> int:
    with _lock:
        return len(_tracked)
