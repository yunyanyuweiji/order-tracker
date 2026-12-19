# -*- coding: utf-8 -*-
"""异常判定：这条单号到底有没有“真的动过”。

判定优先级（很重要）：
    已签收 > 物流异常 > 运输中 > 只有面单
因为已签收的页面上通常还留着 "Shipping Label Created" 的历史记录，
如果先看面单关键字，就会把签收单误判成异常单。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List

from .models import TrackEvent
from .parsing import dedupe_events

# ---- 关键词表（英文 + 中文，大小写不敏感）----------------------------------

_LABEL_WORDS = [
    "shipping label created",
    "label created",
    "electronic information",
    "electronic shipping info",
    "shipment information received",
    "order processed",
    "pre-shipment",
    "pre shipment",
    "awaiting item",
    "awaiting package",
    "usps awaiting item",
    "已创建面单",
    "面单已创建",
    "电子面单",
    "等待揽收",
    "待揽收",
    "信息已录入",
]

_MOVING_WORDS = [
    "in transit",
    "in-transit",
    "arrived at",
    "departed",
    "processed through",
    "processed at",
    "accepted at",
    "picked up",
    "out for delivery",
    "moving through network",
    "in route",
    "on the way",
    "transferred",
    "arrived at post office",
    "运输中",
    "已揽收",
    "已收寄",
    "已发出",
    "到达",
    "离开",
    "派送中",
    "转运",
]

_DELIVERED_WORDS = [
    "delivered",
    "delivered to",
    "signed for",
    "已签收",
    "已妥投",
    "投递成功",
]

# 说“将要送到 / 预计送达”的散文句里也含 delivered，不能当成已签收。
# 例如 USPS 的进度说明：
#   "Your package is moving within the USPS network and is on track to be
#    delivered by the expected delivery date."
_DELIVERED_FALSE = [
    "to be delivered",
    "will be delivered",
    "expected delivery",
    "delivery date",
    "delivery by",
    "estimated delivery",
    "预计送达",
    "预计投递",
    "即将送达",
]

_EXCEPTION_WORDS = [
    "returned",
    "return to sender",
    "refused",
    "delivery exception",
    "exception",
    "held",
    "delivery attempt",
    "undeliverable",
    "address issue",
    "no access",
    "lost",
    "damaged",
    "退回",
    "拒收",
    "异常",
    "滞留",
    "无法投递",
]

_NOT_FOUND_WORDS = [
    "not found",
    "no record",
    "no tracking information",
    "unable to locate",
    "invalid tracking",
    "please check the number",
    "please verify the number",
    "no information available",
    "data is empty",
    "no data found",
    "no results",
    "no shipment found",
    "could not find",
    "all of 0 were successful",
    "查询不到",
    "暂无轨迹",
    "无轨迹信息",
    "单号不存在",
]


def _compile(words) -> "re.Pattern":
    """英文用前后置断言做“整词”匹配，中文直接子串匹配。

    `\\bdelivered\\b` 会漏掉以标点结尾的短语，所以用 `(?<![a-z0-9])…(?![a-z0-9])`；
    同时也能避免 undelivered 被当成 delivered。
    """
    parts = []
    for w in words:
        if re.search(r"[a-zA-Z]", w):
            parts.append(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])")
        else:
            parts.append(re.escape(w))
    return re.compile("|".join(parts), re.IGNORECASE)


_LABEL_RE = _compile(_LABEL_WORDS)
_MOVING_RE = _compile(_MOVING_WORDS)
_DELIVERED_RE = _compile(_DELIVERED_WORDS)
_DELIVERED_FALSE_RE = _compile(_DELIVERED_FALSE)
_EXCEPTION_RE = _compile(_EXCEPTION_WORDS)
_NOT_FOUND_RE = _compile(_NOT_FOUND_WORDS)


def _find_delivered(blob: str):
    """找一个“真的签收”的关键字。

    delivered 出现在“on track to be delivered by the expected delivery date”
    这类句子里时不算签收 —— 这是 USPS 在途说明的原话，之前会把在途单
    误判成已签收，从而漏掉本该标出来的单号。
    """
    for m in _DELIVERED_RE.finditer(blob):
        window = blob[max(0, m.start() - 80): m.end() + 80]
        if _DELIVERED_FALSE_RE.search(window):
            continue
        return m
    return None


@dataclass
class Decision:
    verdict: str
    reason: str
    matched: List[str] = field(default_factory=list)
    event_count: int = 0
    # 这几条轨迹是不是全都属于"面单阶段"（USPS Awaiting Item + Shipping Label
    # Created 常常同时出现，是同一个阶段的两种说法，不能因为"两条轨迹"就降级成待复核）
    all_label: bool = False

    @property
    def label(self) -> str:
        from .models import VERDICT_TEXT

        return VERDICT_TEXT.get(self.verdict, self.verdict)


def classify(events: List[TrackEvent], raw_text: str = "", strict_single: bool = True) -> Decision:
    """根据轨迹列表给出结论。

    注意：raw_text 只在“一条轨迹都没解析出来”时用来判断“查不到单号”。
    绝不能用整页文本做关键字判断 —— 很多网站的进度条图例会同时印着
    Delivered / In Transit / Label Created，那样必然误判。
    """
    uniq = dedupe_events(events)

    if not uniq:
        if raw_text and _NOT_FOUND_RE.search(raw_text):
            return Decision("not_found", "页面提示查不到该单号")
        return Decision("failed", "页面上没有解析到任何轨迹，也没有“无记录”提示")

    # 只拿“状态”去匹配。detail 里常混进页面的状态图例/菜单文字，例如 USPS 的
    # "USPS Tracking Plus® Delivered Out for Delivery Preparing for Delivery
    #  On the Way In Transit, Arriving On Time" —— 那是图例，不是这条单号的状态，
    # 拿它匹配会把在途单判成已签收。
    status_blob = " ".join((e.status or "") for e in uniq)
    detail_blob = " ".join(f"{e.time} {e.status} {e.detail}" for e in uniq)
    blob = status_blob if len(status_blob.strip()) >= 8 else detail_blob
    count = len(uniq)

    m = _find_delivered(blob)
    if m:
        return Decision("delivered", f"命中已签收关键字「{m.group(0)}」", [m.group(0)], count)

    m = _EXCEPTION_RE.search(blob)
    if m:
        return Decision("exception", f"命中异常关键字「{m.group(0)}」", [m.group(0)], count)

    m = _MOVING_RE.search(blob)
    if m:
        return Decision("moving", f"命中运输中关键字「{m.group(0)}」", [m.group(0)], count)

    m = _LABEL_RE.search(blob)
    if m:
        reason = f"只有面单类轨迹「{m.group(0)}」，没有后续更新"
        if strict_single and count > 1:
            reason += f"（共 {count} 条面单轨迹，建议人工复核）"
        # "USPS Awaiting Item" + "Shipping Label Created" 是同一天的两句话，
        # 不能因为轨迹条数 >1 就放过 —— 这些单号正是用户要找的异常单。
        all_label = all(_LABEL_RE.search((e.status or "") + " " + (e.detail or "")) for e in uniq)
        return Decision("label_only", reason, [m.group(0)], count, all_label)

    return Decision("failed", f"解析到 {count} 条轨迹，但没有命中任何已知状态关键字", [], count)


def is_anomaly(decision: Decision, strict_single: bool = True) -> bool:
    if decision.verdict != "label_only":
        return False
    if decision.all_label:
        return True
    return decision.event_count <= 1 if strict_single else True


def needs_review(decision: Decision, strict_single: bool = True) -> bool:
    """只有面单但有多条记录 —— 严格模式下不算异常，单独列出来给人看。"""
    return decision.verdict == "label_only" and not is_anomaly(decision, strict_single)
