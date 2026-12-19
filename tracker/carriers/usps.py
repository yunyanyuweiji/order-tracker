# -*- coding: utf-8 -*-
"""USPS。

2026-11 实测记录：
- 老地址 https://tools.usps.com/go/TrackConfirmAction?tLabels=... 基本直接返回
  403 "Access Denied"（Akamai），已弃用。
- 新地址 https://tools.usps.com/tracking/ 是查询页；带参数
  https://tools.usps.com/tracking/?tLabels=<单号> 会 302 到
  https://tools.usps.com/tracking/<单号>，正常渲染 "Tracking Number: ..."、
  "Expected Delivery by ..." 和轨迹列表。
- Akamai 会时不时甩一张 "HTTP Status 400 - Bad Request" 白屏出来，手动 F5 就
  恢复 —— 基类 _goto_checked() 已经做了"最多自动刷新 2 次"，这里不用重复写。
- 它按 IP 限流：短时间连续查询十几次后开始 403/空白，这时换 Clash 节点即可。
- 页面上常有一个 cookie/告警条（div.g-alert）盖住内容，它会挡住**点击**，
  所以这里优先用 fill + Enter 提交，避免被遮挡元素卡 45 秒。

流程按"先在首页输入框里输入单号再提交"来做（更像真人，也不会因为 GET 参数
带单号触发 WAF）；只有在首页找不到输入框、或者提交后迟迟没有轨迹时，才退回
带参数的直连地址兜底。

标题命中 "Access Denied" 时 challenge 检测会命中，UI 会弹出人工处理提示，
提示语里会引导用户"换个代理节点后点继续"。
"""
from __future__ import annotations

import random
import re
from typing import Dict, List, Sequence
from urllib.parse import quote

from playwright.sync_api import Page

from ..models import TrackEvent
from ..parsing import dedupe_events
from .base import BaseCarrier, first_visible, safe_body_text


# 结果卡片里除了状态，还混着 "Copy"、"Add to Informed Delivery"、
# "Get More Out of USPS Tracking"、"What Do USPS Tracking Status Mean?" 这类
# 按钮和说明文字。只留下长得像 USPS 状态的行，避免把按钮文案当轨迹
# （之前就是抓到 "3 Copy Add to Informed Delivery" 判成查询失败）。
_USPS_STATUS_RE = re.compile(
    r"(label created|awaiting item|awaiting package|pre-?shipment|"
    r"in transit|out for delivery|delivered|delivery attempt|"
    r"arrived at|arrived|departed|accepted at|accepted|picked up|"
    r"usps in possession|processing|moving within|available for pickup|"
    r"forwarded|return to sender|exception|delay|rescheduled)",
    re.I,
)

# "January 1, 2026 12:00 PM" / "January 1, 2026, 12:00 pm"（USPS 用的是月名）
_USPS_DATE_RE = re.compile(
    r"(?:January|February|March|April|May|June|July|August|September|October|"
    r"November|December)\s+\d{1,2},\s*\d{4}(?:,?\s+\d{1,2}:\d{2}\s*(?:AM|PM))?",
    re.I,
)


class UspsCarrier(BaseCarrier):
    key = "usps"
    label = "USPS"
    enabled = True

    mode = "form"
    entry_url = "https://tools.usps.com/tracking/"
    # 兜底用：首页输入框找不到、或提交后没结果时才用
    direct_url = "https://tools.usps.com/tracking/?tLabels={tracking_no}"

    # 真正的查询框是页面中间那个 <textarea id="tracking-input">，
    # placeholder "Enter up to 35 tracking or barcode numbers"，配 #trackBtn 按钮。
    # 顶部导航里那几个 name="q" 的 "Search or Enter a Tracking Number" 是**站内搜索**，
    # 之前误把它当成查询框：点它会被 cookie 提示条盖住（白等 30 秒），
    # 敲进去也只是跳转到别处。所以 textarea 必须排在最前。
    input_selectors = (
        'textarea#tracking-input',
        '#tracking-input',
        'textarea[placeholder*="tracking" i]',
        'input[name="tLabels"]',
        'form input[type="text"]',
    )
    submit_selectors = (
        'button#trackBtn',
        '#trackBtn',
        'button.tracking-btn',
        'button:has-text("Track")',
    )

    result_selectors = (
        "#trackingActivityList",
        "[class*=tracking-history]",
        "[class*=activity-list]",
        "text=Tracking Number:",
    )

    not_found_texts = (
        "not found",
        "no record",
        "please check the number",
        "we could not find",
        "status not available",
        "invalid tracking number",
    )

    # textarea 明说 "Enter up to 35 tracking or barcode numbers"
    batch_limit = 35

    def _before_batch(self, page: Page) -> None:
        self._dismiss_overlays(page)

    def open_batch(self, page: Page, numbers) -> None:
        """批量也先逛一下主站热身（冷启动直冲查询页最容易吃 400/空白壳）。"""
        if not getattr(self, "_warmed", False):
            try:
                self._goto_checked(page, "https://www.usps.com/")
                page.wait_for_timeout(random.randint(500, 1100))
                self._warmed = True
            except Exception:  # noqa: BLE001
                pass
        super().open_batch(page, numbers)

    # 会挡住点击的提示条/弹窗上的"同意/关闭"按钮
    _DISMISS_SELECTORS = (
        'button:has-text("Accept")',
        'button:has-text("I Agree")',
        'button:has-text("Got it")',
        'button:has-text("Close")',
        'button[aria-label*="close" i]',
        'a:has-text("Accept")',
    )

    def _dismiss_overlays(self, page: Page) -> None:
        """顺手点掉 cookie/告警条；点不掉也没关系，fill 不受遮挡影响。"""
        for sel in self._DISMISS_SELECTORS:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click(timeout=1500)
                    page.wait_for_timeout(random.randint(200, 500))
                    return
            except Exception:  # noqa: BLE001
                continue
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass

    # 页面正文里出现这些词，基本可以断定"这个单号有结果了"。
    # USPS 的查询页是 SPA，结果容器的 class 隔三差五就换，靠选择器认不可靠，
    # 所以这里再用"正文里有没有单号 + 状态词"兜一层。
    _RESULT_WORDS = (
        "delivered",
        "in transit",
        "out for delivery",
        "arrived at",
        "departed",
        "shipping label created",
        "label created",
        "pre-shipment",
        "usps in possession",
        "accepted at",
        "status not available",
        "invalid tracking number",
        "we could not find",
    )

    # 判断"这是不是包裹卡片"而不是"单号外层那个纯数字 span"。
    card_status_words = (
        "label created",
        "awaiting item",
        "awaiting package",
        "in transit",
        "out for delivery",
        "delivered",
        "arrived",
        "departed",
        "accepted",
        "pre-shipment",
        "status not available",
        "invalid tracking number",
        "we could not find",
    )

    def has_result(self, page: Page) -> bool:
        if super().has_result(page):
            return True
        text = safe_body_text(page)
        low = text.lower()
        no = getattr(self, "_current_no", "") or ""
        if no and no.replace(" ", "") not in low.replace(" ", ""):
            return False
        return any(w in low for w in self._RESULT_WORDS)

    def open(self, page: Page, tracking_no: str) -> None:
        self._current_no = tracking_no
        self._watch_json(page)

        # 先逛一下主站（www.usps.com 一般不拦），拿到正常会话 cookie 再去
        # tools.usps.com —— 冷启动直冲查询页最容易被 Akamai 判机器人，
        # 给个空白壳或者 400。一个会话只需要热身一次。
        if not getattr(self, "_warmed", False):
            try:
                self._goto_checked(page, "https://www.usps.com/")
                page.wait_for_timeout(random.randint(500, 1100))
                self._warmed = True
            except Exception:  # noqa: BLE001  热身失败不影响后面
                pass

        self._goto_checked(page, self.entry_url)
        self._dismiss_overlays(page)

        # ---- 优先走真人流程：输入框 -> 输入 -> 提交
        box = first_visible(page, self.input_selectors, timeout_ms=10000)
        if box is not None:
            self._submit_via_form(page, box, tracking_no)
            if self.wait_for_result(page, timeout_ms=9000):
                return
            self._note("USPS：首页提交后没等到轨迹，改用带参数的地址重试…", "warn")
        else:
            self._note("USPS：首页没找到单号输入框，改用带参数的地址重试…", "warn")

        # ---- 兜底：带参数直连（实测能渲染出轨迹）
        self._goto_checked(page, self.direct_url.format(tracking_no=quote(tracking_no, safe="")))

    def parse_block(self, block: str) -> List[TrackEvent]:
        """USPS 的结果卡片不是"时间在前"的时间轴，而是一段自由排版的文本：

            Tracking Number:
            9200000000000000000000
            Copy Add to Informed Delivery Remove X
            Latest Update
            A shipping label has been prepared for your item. ...
            USPS Awaiting Item
            Shipping Label Created
            DEMO CITY, ST 00000
            January 1, 2026 12:00 PM

        基类的 parse_block 会把相邻的文字行全部并成一条的 detail，
        结果 status 只剩 "Copy Add to Informed Delivery" —— 这正是用户遇到的
        "抓到按钮文案、判查询失败"。这里改成：
          · 长得像 USPS 状态的行单独成一条轨迹；
          · 日期行（January 1, 2026 12:00 PM）留给上一条状态当时间；
          · 其余按钮/说明/地点一律丢掉。
        """
        events: List[TrackEvent] = []
        for raw in (block or "").splitlines():
            line = " ".join(raw.split())
            if not line or re.fullmatch(r"[\W_]+", line):
                continue
            date = _USPS_DATE_RE.search(line)
            if date:
                if events and not events[-1].time:
                    events[-1].time = date.group(0)
                continue
            if _USPS_STATUS_RE.search(line):
                events.append(TrackEvent(status=line[:160]))
        return dedupe_events(events)

    def parse(self, page: Page) -> List[TrackEvent]:
        """单号查询也优先只看这张卡片，避免页脚/侧栏的按钮文案混进来。"""
        no = getattr(self, "_current_no", "") or ""
        text = self.card_text_for(page, no, [no], max_chars=8000) if no else ""
        if not text:
            text = self.result_text(page)
        events = self.parse_block(text) if text else []
        if events:
            return events
        return super().parse(page)

    def parse_batch(self, page: Page, numbers: Sequence[str]) -> Dict[str, List[TrackEvent]]:
        """批量结果按"包裹卡片"逐个取文本，绝不拿整页文本切块。

        整页里既有别的包裹，也有侧边栏、按钮、"Add to Informed Delivery"
        这类文案；按单号位置切块时很容易把邻居的文字带进来。
        这里改成：为每个单号找到"只含它自己"的最小元素，只在那个元素里解析。
        """
        out: Dict[str, List[TrackEvent]] = {}
        for no in numbers:
            text = self.card_text_for(page, no, numbers)
            if not text:
                continue
            events = dedupe_events(self.parse_block(text))
            if events:
                out[no] = events
        if out:
            return out
        # 一张卡片都没定位到（页面还在渲染 / 改版了）才退回整页切块
        return super().parse_batch(page, numbers)

    def _submit_via_form(self, page: Page, box, tracking_no: str) -> None:
        from .base import human_type

        human_type(box, tracking_no)
        page.wait_for_timeout(random.randint(300, 900))
        try:
            btn = first_visible(page, self.submit_selectors, timeout_ms=3000)
            if btn is not None:
                btn.click(timeout=4000)
            else:
                box.press("Enter")
        except Exception:  # noqa: BLE001  按钮被提示条盖住会超时
            try:
                box.press("Enter")
            except Exception:  # noqa: BLE001
                pass
