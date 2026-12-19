# -*- coding: utf-8 -*-
"""SwiftX（swiftx-express.com）。

2026-11 实测（有头 + 代理 + 持久化 profile）：
  - 查询页 https://swiftx-express.com/track ，外面套 Cloudflare Turnstile。
    Turnstile 多数时候 10~30 秒会自己过；过不去时引擎会挂起等你点一下复选框
    （"Verify you are human"），点完再点界面上的「继续」，程序会自动重输单号。
  - 找到真正的查询页之后，输入框是 **textarea#tracking-number**（不是 input！），
    placeholder 是 "Enter tracking number(s), one per line e.g. SWX…"；
    按钮是 `button[type=submit]`，文案 TRACK。
  - 结果区（div.mt-12.max-w-6xl）文本长这样，状态是**倒序**、只有第一条带时间：

        SWXDEMO000000000000001
        Out for Delivery
        Updated 2026-01-01 00:00:00 (GMT-08:00)

        Out for Delivery

        Arrived at Origin Hub

        Shipping Label Created

        Enter the last 4 digits of the recipient's phone number to view full tracking

  - 注意 "Enter the last 4 digits of the recipient's phone number"：SwiftX 只对
    收件人电话后四位开放完整轨迹。我们拿不到这个信息，所以只能读到上面这几条
    状态。对"是否只有面单"这个判断来说已经够了（面单 + 后续状态都看得见）。
"""
from __future__ import annotations

from typing import List

from playwright.sync_api import Page

from ..models import TrackEvent
from .base import BaseCarrier, safe_body_text

# 页面出现这些词 = 轨迹已经渲染出来了（或明确查不到）
_RESULT_WORDS = (
    "delivered",
    "in transit",
    "out for delivery",
    "arrived at",
    "departed",
    "picked up",
    "label created",
    "not found",
    "no results",
    "no record",
    "invalid",
)

# 轨迹列表到这里就结束了，后面的都是页脚/客服信息
_STOP_LINES = (
    "enter the last 4 digits",
    "view full tracking",
    "contact us",
    "quick links",
)


class SwiftXCarrier(BaseCarrier):
    key = "swiftx"
    label = "SwiftX"
    enabled = True

    mode = "form"
    entry_url = "https://swiftx-express.com/track"

    # 站点是 Next.js 前端，查询接口没抓到（被 Turnstile 挡着），先走文本解析。
    json_url_part = "track/query"

    input_selectors = (
        "textarea#tracking-number",
        'textarea[placeholder*="tracking" i]',
        "textarea",
        'input[placeholder*="tracking" i]',
        'input[name*="track" i]',
    )

    submit_selectors = (
        'button[type="submit"]',
        'button:has-text("TRACK")',
        'button:has-text("Track")',
        'button:has-text("查询")',
    )

    result_selectors = (
        'div[class*="max-w-6xl"][class*="mt-12"]',
        'div[class*="shadow-xl"]',
        "main",
    )

    not_found_texts = (
        "tracking not found",
        "order not found",
        "not found",
        "no record",
        "no results",
        "invalid tracking",
        "unable to find",
        "查询不到",
    )

    def __init__(self) -> None:
        super().__init__()
        self._current_no = ""

    # 输入框（textarea）明说 "one per line"，一批 20 个比较稳
    batch_limit = 20

    def parse_block(self, block: str) -> List[TrackEvent]:
        """批量时按块解析：块的第一行是单号，后面是状态，`Updated …` 属于上一条。"""
        lines = [ln.strip() for ln in (block or "").splitlines()]
        events: List[TrackEvent] = []
        seen = set()
        for line in lines[1:]:          # 第 0 行是单号本身
            if not line or len(line) > 120:
                continue
            low = line.lower()
            if low.startswith(_STOP_LINES):
                break
            if low.startswith("updated"):
                if events and not events[0].time:
                    events[0].time = line[7:].strip()
                continue
            if low in seen:
                continue
            seen.add(low)
            events.append(TrackEvent(time="", status=line, detail=""))
        return events

    def open(self, page: Page, tracking_no: str) -> None:
        self._current_no = (tracking_no or "").strip()
        super().open(page, tracking_no)

    def has_result(self, page: Page) -> bool:
        text = safe_body_text(page).lower()
        if not text:
            return False
        # 明确写了"查不到"也算结果出来了。注意这时单号在 textarea 里，
        # 不会出现在 innerText 中，所以不能再要求"正文含单号"。
        if any(w in text for w in self.not_found_texts):
            return True
        if self._current_no and self._current_no.lower() not in text:
            return False
        return any(w in text for w in _RESULT_WORDS)

    def parse(self, page: Page) -> List[TrackEvent]:
        """SwiftX 的状态是纯文本行，没有 row 结构，按行抠。"""
        text = safe_body_text(page)
        if not text:
            return []
        no = self._current_no or ""
        low = text.lower()
        idx = low.find(no.lower()) if no else -1
        if idx < 0:
            return []
        tail = text[idx + len(no):]

        for stop in _STOP_LINES:
            j = tail.lower().find(stop)
            if j >= 0:
                tail = tail[:j]

        events: List[TrackEvent] = []
        seen = set()
        for raw in tail.splitlines():
            line = raw.strip()
            if not line or len(line) > 120:
                continue
            if line.lower().startswith("updated"):
                # "Updated 2026-11-11 07:33:11 (GMT-08:00)" 属于上面那条状态
                if events and not events[0].time:
                    events[0].time = line[7:].strip()
                continue
            key = line.lower()
            if key in seen:
                continue
            seen.add(key)
            events.append(TrackEvent(time="", status=line, detail=""))
        return events

    def parse_records(self) -> List[TrackEvent]:
        return []
