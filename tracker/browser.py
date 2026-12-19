# -*- coding: utf-8 -*-
"""Playwright 浏览器会话：代理注入 + 反自动化指纹 + 出口 IP 自检。

关于代理，只有一句要紧的：

    browser = p.chromium.launch(headless=False, proxy={"server": "http://127.0.0.1:7897"})

这是官方支持的标准写法（proxy 也可以传给 browser.new_context）。常见错误是
把账号密码写进 server URL，Chromium 会忽略并用匿名方式连代理，结果是 407。
"""
from __future__ import annotations

import json
import os
import tempfile
import time

from playwright.sync_api import Page, sync_playwright

from . import win_focus
from .config import Settings

# 可选注入：去掉最明显的自动化特征（默认关闭，见 Settings.stealth_js）。
# 改 navigator.plugins、伪造 window.chrome.runtime 这类动作，Cloudflare
# Turnstile 会直接判成"不兼容的浏览器扩展"，SwiftX 就是这么被挡住的。
_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {
  get: () => [{name: 'Chrome PDF Plugin'}, {name: 'Chrome PDF Viewer'}, {name: 'Native Client'}]
});
window.chrome = window.chrome || { runtime: {} };
const originalQuery = window.navigator.permissions && window.navigator.permissions.query;
if (originalQuery) {
  window.navigator.permissions.query = (parameters) => (
    parameters && parameters.name === 'notifications'
      ? Promise.resolve({ state: Notification.permission })
      : originalQuery(parameters)
  );
}
"""

_CHROME_ARGS = [
    # 只留这几条。实测：给新 context 塞 extra_http_headers（Accept-Language 之类），
    # 再叠加一堆启动参数，Turnstile 会直接判成"不兼容的浏览器扩展"。
    # 精简参数 + 真实 Chrome + 持久化 profile，反而能自己过。
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--no-first-run",
    "--no-default-browser-check",
    "--start-maximized",
]


class BrowserSession:
    """一个常驻的浏览器实例，整批单号共用，避免反复启动被看出问题。"""

    def __init__(self, settings: Settings, slot: int = 0):
        self.settings = settings
        # 并发时每条通道一个浏览器；Chromium 的同一个 user_data_dir 只能被一个
        # 进程占用，所以按 slot 分目录（slot 0 = 主目录，保留已过的 Cloudflare 验证）。
        self.slot = int(slot)
        self._pw = None
        self.browser = None
        self.context = None
        self.page: Page = None
        self.windows: set = set()      # 本会话拉起的浏览器窗口句柄（用于最小化/还原）

    # ---------------------------------------------------------------- 生命周期
    def profile_dir(self) -> str:
        """持久化用户目录（相当于本程序私有的 ``./user_data``）。

        放在 ``%LOCALAPPDATA%\\OrderTracker\\chrome-profile``：程序装在哪、是不是
        打包成 exe 都不影响写权限；一个账号一份，过完验证/Cookie 都会留下。
        并发时每条通道用各自的目录（Chromium 同一目录只能被一个进程占用）。
        """
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        root = os.path.join(base, "OrderTracker")
        name = "chrome-profile" if self.slot <= 0 else f"chrome-profile-{self.slot + 1}"
        path = os.path.join(root, name)
        os.makedirs(path, exist_ok=True)
        return path

    def start(self) -> Page:
        # 启动前先看桌面上已经有哪些浏览器窗口，之后多出来的才是我们的
        before = win_focus.snapshot()
        self._pw = sync_playwright().start()
        kwargs = {
            # 必须 False：验证码要人肉过，无头就没得点了
            "headless": bool(self.settings.headless),
            "args": _CHROME_ARGS,
            # v20：不能用 "viewport": None —— launch_persistent_context 会把它当
            # 未设置，仍然套默认 1280×720 的固定视口，窗口最大化页面也不铺满。
            # 真正的写法是在 _open() 里传 no_viewport=True，让页面跟着真实窗口走。
            "locale": "en-US",
            "timezone_id": "America/New_York",
            "ignore_https_errors": True,
            "accept_downloads": False,
            # Playwright 默认给 Chromium 加 --no-sandbox，Chrome 顶部会挂一条
            # "您使用的是不受支持的命令行标记" 的黄条。显式打开沙箱去掉它。
            "chromium_sandbox": True,
            # 别加 extra_http_headers：实测 Turnstile 会把"额外注入的请求头"当成
            # 扩展改包行为，直接报 "Incompatible browser extension"。Accept-Language
            # 用 locale="en-US" 已经够了，Sec-Fetch-* 交给 Chromium 自己填最真。
        }
        proxy = self.settings.as_proxy()
        if proxy:
            kwargs["proxy"] = proxy

        try:
            self.context = self._launch(kwargs)
        except Exception as exc:  # noqa: BLE001
            self._safe_stop_pw()
            raise RuntimeError(self._launch_error(exc)) from exc

        self.context.set_default_timeout(self.settings.nav_timeout_ms)

        # 默认不注入：真实 Chrome 本身就不带 webdriver 标志（下面 args 里那条
        # 启动参数已经关掉了 AutomationControlled），额外改 JS 反而是破绽。
        if getattr(self.settings, "stealth_js", False):
            self.context.add_init_script(_STEALTH_JS)
        pages = [p for p in self.context.pages if not p.is_closed()]
        self.page = pages[0] if pages else self.context.new_page()
        # Chromium 没有 --start-minimized（那是 Electron 的开关），所以用
        # Win32 的 ShowWindow 真正收进任务栏：用户办公时不被挡屏幕。
        # 无头模式没有窗口，别白等那几秒。
        if not self.settings.headless:
            self.minimize_windows(before)
        return self.page

    # ------------------------------------------------------------ 窗口最小化
    def minimize_windows(self, before) -> None:
        """把这次新拉起的浏览器窗口最小化（等它映射出来，最多 10 秒）。"""
        try:
            self.windows |= win_focus.track_new(before)
        except Exception:  # noqa: BLE001  最小化失败绝不能影响查询
            pass

    def restore_windows(self) -> None:
        """只还原本会话自己的窗口（绝不去动别的通道的浏览器）。"""
        try:
            win_focus.restore(set(self.windows))
        except Exception:  # noqa: BLE001
            pass

    def minimize_again(self) -> None:
        try:
            win_focus.minimize(self.windows)
        except Exception:  # noqa: BLE001
            pass

    def _open(self, kwargs: dict, channel: str = None):
        kw = dict(kwargs)
        if channel:
            kw["channel"] = channel
        if getattr(self.settings, "persistent_profile", False):
            kw.setdefault("user_data_dir", self.profile_dir())
            # no_viewport=True：页面随真实窗口尺寸自适应（全屏/缩放都能铺满）
            kw.setdefault("no_viewport", True)
            return self._pw.chromium.launch_persistent_context(**kw)
        # 非持久化：launch 只收浏览器级参数，视口相关参数放进 new_context
        launch_keys = ("headless", "args", "proxy", "chromium_sandbox", "channel")
        launch_kw = {k: kw[k] for k in launch_keys if k in kw}
        browser = self._pw.chromium.launch(**launch_kw)
        self.browser = browser
        ctx_keys = ("locale", "timezone_id", "ignore_https_errors", "accept_downloads")
        ctx_kw = {k: kw[k] for k in ctx_keys if k in kw}
        ctx_kw.setdefault("no_viewport", True)
        return browser.new_context(**ctx_kw)

    def _launch(self, kwargs: dict):
        """优先用 Playwright 自带的 Chromium；没装就退回系统里的 Chrome / Edge。

        `playwright install chromium` 要下 170MB 左右，国内网络常卡住。而机器上
        本来就装了 Chrome/Edge，用 channel 直接驱动它们既省事，指纹也更真。
        """
        want = (getattr(self.settings, "channel", "") or "").strip()
        if want:
            return self._open(kwargs, channel=want)
        try:
            return self._open(kwargs)
        except Exception as exc:  # noqa: BLE001
            if "Executable doesn't exist" not in str(exc):
                raise
            errors = []
            for ch in ("chrome", "msedge"):
                try:
                    return self._open(kwargs, channel=ch)
                except Exception as inner:  # noqa: BLE001
                    errors.append(f"  {ch}: {str(inner).splitlines()[0][:120]}")
            raise RuntimeError(
                "没有可用浏览器：Playwright 自带的 Chromium 未安装，系统里也没找到 "
                "Chrome/Edge。请先执行 `python -m playwright install chromium`。\n"
                + "\n".join(errors)
            )

    @staticmethod
    def _launch_error(exc: Exception) -> str:
        text = str(exc)
        low = text.lower()
        if "singletonlock" in low or "already in use" in low or "processsingleton" in low:
            return (
                "浏览器用户目录被占用：上一次的 Chrome 窗口没关干净。\n"
                "请先关掉本程序之前打开的 Chrome 窗口，再点开始。"
            )
        return f"浏览器启动失败：{text}"

    def ensure_page(self) -> Page:
        """页面崩了/被关了就地重开一个，整批任务不中断。"""
        if self.page is not None and not self.page.is_closed():
            return self.page
        self.page = self.context.new_page()
        return self.page

    def close(self) -> None:
        # launch_persistent_context 没有独立的 browser 对象，关 context 就是关窗口
        try:
            if self.context is not None:
                self.context.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.browser is not None:
                self.browser.close()
        except Exception:  # noqa: BLE001
            pass
        self._safe_stop_pw()

    def _safe_stop_pw(self):
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._pw = None

    # ---------------------------------------------------------------- 自检
    def probe_egress_ip(self, timeout_ms: int = 20000) -> str:
        """打印出口 IP —— 这是判断 Clash 是否真的生效最快的方法。"""
        page = self.ensure_page()
        for url in ("https://api.ipify.org?format=json", "https://ifconfig.me/ip"):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(500)
                body = page.inner_text("body").strip()
                try:
                    return json.loads(body).get("ip", "")
                except Exception:  # noqa: BLE001
                    if body and len(body) < 64:
                        return body
            except Exception:  # noqa: BLE001
                continue
        return ""

    def restart(self) -> Page:
        """代理挂掉或浏览器卡死时整体重启一次。"""
        self.close()
        time.sleep(1.0)
        return self.start()
