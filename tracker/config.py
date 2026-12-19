# -*- coding: utf-8 -*-
"""全局配置：代理解析、随机延时、一次扫描的全部可调参数。"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass

# Clash 的混合端口，默认同时支持 HTTP 和 SOCKS5。
# 注意：v19 起界面不再让用户填代理，Playwright 也不再显式传 proxy，
# 浏览器会自己跟随 Windows 系统代理（Clash 的"系统代理"开关）。
# 这个常量只留给 scripts/ 下的调试脚本用（proxycheck / live_smoke）。
DEFAULT_PROXY = "127.0.0.1:7897"

_PROXY_RE = re.compile(
    r"^(?:(?P<scheme>[a-zA-Z0-9+]+)://)?"
    r"(?:(?P<user>[^:@/\s]+):(?P<pwd>[^@/\s]+)@)?"
    r"(?P<host>[^:/\s]+):(?P<port>\d{1,5})$"
)


def normalize_proxy(raw: str):
    """把 `127.0.0.1:7897` 这类输入转成 Playwright 的 proxy 字典。

    两个坑：
    1. 不写协议时 Chromium 会当成 http，所以这里显式补 `http://`。
    2. Playwright 不接受把账号密码写在 server URL 里 —— 那样会被静默忽略并
       返回 407，必须拆成 username / password 字段。
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    m = _PROXY_RE.match(raw)
    if not m:
        raise ValueError(
            f"代理格式不正确：{raw}\n正确示例：127.0.0.1:7897 或 socks5://127.0.0.1:7897"
        )
    scheme = (m.group("scheme") or "http").lower()
    if scheme not in ("http", "https", "socks5"):
        raise ValueError(f"不支持的代理协议：{scheme}（只支持 http / https / socks5）")
    proxy = {"server": f"{scheme}://{m.group('host')}:{m.group('port')}"}
    if m.group("user"):
        proxy["username"] = m.group("user")
        proxy["password"] = m.group("pwd")
    return proxy


def rand_between(span) -> float:
    lo, hi = float(span[0]), float(span[1])
    if hi < lo:
        lo, hi = hi, lo
    return random.uniform(lo, hi)


def parse_range(text: str, default):
    """把 GUI 里输入的 "2-5" / "2~5" / "3" 解析成 (2.0, 5.0)。"""
    nums = re.findall(r"\d+(?:\.\d+)?", text or "")
    if not nums:
        return default
    lo = float(nums[0])
    hi = float(nums[1]) if len(nums) > 1 else lo
    if hi < lo:
        lo, hi = hi, lo
    return (lo, hi)


@dataclass(frozen=True)
class LanePolicy:
    """一条通道的节奏。USPS 慢、其它快，两条通道各查各的。"""

    label: str
    before: tuple            # 输入单号前随机停留
    after: tuple             # 一单查完后随机休眠
    cooldown_every: int = 0  # 每查 N 单冷却一次，0 = 不冷却
    cooldown: tuple = (0.0, 0.0)
    workers: int = 1         # 这条通道开几个浏览器并发（USPS 必须 1）


@dataclass
class Settings:
    """一次扫描的全部参数。GUI 改的就是这里。"""

    # 留空 = 不显式指定代理，浏览器跟随 Windows 系统代理（v19 起界面不再暴露这一项）
    proxy: str = ""
    headless: bool = False          # 必须 False：人工过验证码要靠这个窗口
    # ---- 节奏：两条通道分开配置 -------------------------------------------
    # USPS：官方站按 IP 限流，必须慢。前后各 5~10 秒，每 10 单强制冷却 60 秒。
    usps_pre_delay: tuple = (5.0, 10.0)
    usps_post_delay: tuple = (5.0, 10.0)
    usps_cooldown_every: int = 10   # 0 = 关闭冷却（界面上的复选框）
    usps_cooldown_delay: tuple = (60.0, 60.0)
    # USPS 同时开几个浏览器（1-3）。单 IP 并发，触发验证码照旧弹人工提示。
    usps_concurrency: int = 2
    # 其它（GOFO / SwiftX / YANWEN…）：没必要慢慢熬，0.5~1 秒起步即可。
    other_pre_delay: tuple = (0.5, 1.0)
    other_post_delay: tuple = (1.0, 2.0)
    # 非 USPS 通道同时开几个浏览器。3 是实测比较稳的值，再高容易一起被风控。
    concurrency: int = 3
    # v20：慢网别一卡就判失败 —— 放宽加载/等结果的超时，并允许自动重试 3 次
    nav_timeout_ms: int = 60_000
    result_timeout_ms: int = 25_000  # 等物流轨迹出现的最长时间
    slow_load_seconds: float = 15.0  # 超过这个时间没结果 = 疑似被拦（仅用于日志提示）
    max_retries: int = 3             # 每批/每单最多尝试几次（重试用尽就跳过，绝不卡死）
    max_human_rounds: int = 3        # 人工验证最多来回几次
    strict_single_event: bool = True  # 严格按“只有一条轨迹”判定异常
    verify_proxy_ip: bool = True      # 启动时打印出口 IP，确认代理生效
    # 留空 = 先用 Playwright 自带 Chromium，没装就自动退回系统 Chrome/Edge
    channel: str = ""                 # 也可指定 "chrome" / "msedge"
    # 注入改 navigator 的隐身脚本（默认关）。Cloudflare Turnstile 会把这类
    # 篡改当成"不兼容的浏览器扩展"，SwiftX 就被它挡在门外 —— 所以默认不注入，
    # 去掉注入后才是真实 Chrome 的指纹。
    stealth_js: bool = False
    # 复用同一份浏览器用户目录：过完一次 Cloudflare，cf_clearance cookie 会留下，
    # 后面的单号就不用再点验证了。并发时每条通道用各自的目录（见 BrowserSession）。
    persistent_profile: bool = True

    def as_proxy(self):
        return normalize_proxy(self.proxy)

    def lane(self, key: str) -> LanePolicy:
        """取某条通道的节奏。key 只有 "usps" / "other" 两种。"""
        if key == "usps":
            return LanePolicy(
                label="USPS",
                before=self.usps_pre_delay,
                after=self.usps_post_delay,
                cooldown_every=max(0, int(self.usps_cooldown_every)),
                cooldown=self.usps_cooldown_delay,
                workers=1,          # 绝对不能并发：USPS 是按 IP 限流的
            )
        return LanePolicy(
            label="其它",
            before=self.other_pre_delay,
            after=self.other_post_delay,
            workers=max(1, min(6, int(self.concurrency or 1))),
        )
