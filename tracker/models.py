# -*- coding: utf-8 -*-
"""数据结构：一条轨迹、一个待查订单、一次查询结论。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List


@dataclass
class TrackEvent:
    """物流轨迹上的一条记录。"""

    time: str = ""
    status: str = ""
    detail: str = ""

    def as_text(self) -> str:
        parts = [p for p in (self.time, self.status, self.detail) if p]
        return " | ".join(parts)


@dataclass
class OrderJob:
    """Excel 里的一行（已筛选为“已发货”）。"""

    index: int                      # 在 Excel 中的行号（1 基，含表头）
    row: dict                       # 原始整行，导出时要原样带出去
    tracking_no: str
    carrier: str = ""               # 识别出的承运商 key，"" = 没识别出来


@dataclass
class TrackOutcome:
    """一个单号的查询结果。"""

    job: OrderJob
    carrier_label: str = ""
    verdict: str = "failed"         # label_only / moving / delivered / exception
                                    # / not_found / failed / unsupported
    events: List[TrackEvent] = field(default_factory=list)
    raw_text: str = ""
    note: str = ""
    url: str = ""
    elapsed: float = 0.0
    attempts: int = 0
    human_rounds: int = 0
    review: bool = False            # 只有面单类记录、但轨迹不止一条 -> 待复核

    @property
    def is_anomaly(self) -> bool:
        """只有面单、没有任何后续轨迹 = 要找的异常单。"""
        return self.verdict == "label_only" and not self.review

    @property
    def latest(self) -> str:
        if not self.events:
            return ""
        e = self.events[0]
        return e.status or e.detail

    @property
    def digest(self) -> str:
        """轨迹摘要，导出时放一列，方便人工扫一眼。"""
        if not self.events:
            return ""
        lines = []
        for e in self.events[:6]:
            bit = " / ".join(p for p in (e.time, e.status or e.detail) if p)
            if bit:
                lines.append(bit)
        more = " …" if len(self.events) > 6 else ""
        return " ⇢ ".join(lines) + more


VERDICT_TEXT = {
    "label_only": "异常：仅创建面单，无后续更新",
    "moving": "正常：运输中",
    "delivered": "正常：已签收",
    "exception": "异常：物流异常/退回",
    "not_found": "查不到该单号",
    "failed": "查询失败，跳过",
    "unsupported": "未识别的物流商",
}
