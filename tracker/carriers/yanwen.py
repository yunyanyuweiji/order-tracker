# -*- coding: utf-8 -*-
"""燕文物流（YANWEN）— track.yw56.com.cn

2026-11 实测（经 Clash 代理）：
  - 查询页 https://track.yw56.com.cn/ ，标题 "YW TRACKING"；
  - 输入框 id 是 **numbers_en**（不是首页源码里那个 #username，
    页面脚本会把中文版输入框换成英文版），placeholder：
    "Please enter the parcel tracking number, up to 100 items at a time"
    —— 支持一次贴多行，我们只填一个；
  - 查询按钮 #search；
  - 结果区出现 "Search Results N packages"，下面是表格 + 时间轴，
    时间轴每条是三行：
        2026-11-10
        11:50:57 [GMT-05]
        [Carteret,NJ,07008,US] Parcel departed from Facility.
    所以这里用正则在整页文本里抠 (日期, 时间, 地点, 状态)。

改版后重新校准：
  1. F12 看输入框 id / placeholder，换 input_selectors[0]；
  2. 看查询按钮，换 submit_selectors[0]；
  3. 查一单，确认时间轴还是"日期 / 时间 / [地点] 状态"三行结构，
     否则改 _EVENT_RE。
"""
from __future__ import annotations

import re
from typing import List

from ..models import TrackEvent
from ..parsing import dedupe_events
from .base import BaseCarrier, safe_body_text

# 日期 + 时间 [GMT±x] + 可选 [地点,州,邮编,国家] + 状态
_EVENT_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s*"
    r"(\d{2}:\d{2}:\d{2})\s*"
    r"\[GMT([+-]\d+)\]\s*"
    r"(\[[^\]]{2,60}\])?\s*"
    r"([^\n\[][^\n]{2,200})"
)


class YanWenCarrier(BaseCarrier):
    key = "yanwen"
    label = "YANWEN 燕文"
    # 用户 2026-11 明确说燕文不用查，先关掉；要恢复改成 True 即可（适配器是实测过的）
    enabled = False

    mode = "form"
    entry_url = "https://track.yw56.com.cn/"

    input_selectors = (
        "input#numbers_en",
        'input[placeholder*="parcel tracking number" i]',
        'input[placeholder*="tracking number" i]',
        "input#username",
    )

    submit_selectors = (
        "#search",
        "a#search",
        'button:has-text("Search")',
    )

    # 结果区：出现 "Search Results" 才算查完了（空表格骨架不算）
    result_selectors = (
        "text=Search Results",
        "[class*=search-result]",
        "[class*=result]",
    )

    not_found_texts = (
        "search results 0 packages",
        "no data",
        "not found",
        "no record",
        "查询不到",
        "暂无",
    )

    def parse(self, page) -> List[TrackEvent]:
        """用页面文本里的 (日期, 时间, [地点], 状态) 三行结构抠轨迹。

        注意不能走 result_text()：结果区选择器命中的是 "Search Results" 那一行，
        读出来只有标题，时间轴在它下面的兄弟节点里。
        """
        text = safe_body_text(page)
        events: List[TrackEvent] = []
        for m in _EVENT_RE.finditer(text):
            day, clock, tz, where, status = m.groups()
            where = (where or "").strip()
            status = " ".join((status or "").split())
            if not status:
                continue
            # 跳过把表头/导航当前时间误认成轨迹的情况
            if status.lower().startswith(("packages", "tracking number")):
                continue
            events.append(
                TrackEvent(
                    time=f"{day} {clock} GMT{tz}",
                    status=status[:200],
                    detail=where,
                )
            )
        return dedupe_events(events)
