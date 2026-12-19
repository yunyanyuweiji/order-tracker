# -*- coding: utf-8 -*-
"""批量查询：把单号按承运商切块。

一次贴一批单号，比一个单号开一次页面快得多 —— 打开一次查询页、粘贴、点一次
查询，就能拿到几十条结果。这里只做"怎么切"，真正填表/翻页/防错位在
carriers/base.py 里（每家页面的差异由适配器覆盖）。

为什么按承运商切：不同家的查询页不一样，而且同一个窗口只能开一个站；
同一家内部按批串行（请求密度可控），不同家之间并行（默认 3 家）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from .models import OrderJob

# 每家输入框一次能贴多少个单号（实测的页面上限）：
#   GOFO   输入框不限长，接口一次能回 100 条
#   USPS   textarea 明说 "Enter up to 35 tracking or barcode numbers"
#   SwiftX textarea 提示 "one per line"，页面一批 20 个稳
#   UPS    一次 25 个，结果每页 5 条（要翻页）
BATCH_LIMITS: Dict[str, int] = {
    "gofo": 100,
    "usps": 35,
    "swiftx": 20,
    "ups": 25,
}


@dataclass(frozen=True)
class Batch:
    """一批要一起查的单号。index 从 1 开始，方便日志写"第 2/5 批"。"""

    carrier: str
    label: str
    index: int
    total: int
    jobs: Tuple[OrderJob, ...]

    @property
    def numbers(self) -> List[str]:
        return [j.tracking_no for j in self.jobs]

    def __len__(self) -> int:
        return len(self.jobs)


def split_batches(carrier: str, label: str, jobs: Sequence[OrderJob],
                  limit: int = 0) -> List[Batch]:
    """把同一家的单号切成若干批。

    limit=0 表示用 BATCH_LIMITS 里的默认上限；再兜底成"一批全放进去"。
    单号去重只在这一批内做（Excel 里同一个单号出现两次是两行订单，两行都要
    各自出结果，所以不能在这里合并行）。
    """
    jobs = list(jobs)
    if not jobs:
        return []
    per = int(limit) if limit else int(BATCH_LIMITS.get(carrier, 20) or 20)
    if per <= 0:
        per = len(jobs)
    total = (len(jobs) + per - 1) // per
    out: List[Batch] = []
    for i in range(total):
        chunk = tuple(jobs[i * per:(i + 1) * per])
        out.append(Batch(carrier=carrier, label=label, index=i + 1, total=total, jobs=chunk))
    return out
