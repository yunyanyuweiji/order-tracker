# -*- coding: utf-8 -*-
"""把物流页面的可见文本，切成一条条带时间的轨迹。

这里刻意做成“和时间戳对齐”的通用解析器：只要页面把每条轨迹渲染成
「日期 + 状态 + 地点」这样的文本块，就算选择器没猜准也能读出大部分内容。
等你用 F12 校准好各家的选择器后，可以让适配器直接返回结构化数据，
这个函数就当兜底。
"""
from __future__ import annotations

import re
from typing import List

from .models import TrackEvent

_TS_PATTERNS = [
    re.compile(r"\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\b"),
    re.compile(r"\b\d{1,2}/\d{1,2}/20\d{2}\b"),
    re.compile(r"\b20\d{2}年\d{1,2}月\d{1,2}日\b"),
    re.compile(
        r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
        r"[a-z]*\.?\s+\d{1,2},?\s+20\d{2}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM|am|pm)\b"),
]

# 页面上的噪声：导航、按钮、语言切换…出现在轨迹之前就直接扔掉。
_NOISE_RE = re.compile(
    r"^(track|tracking|track another|home|sign in|log in|menu|close|"
    r"customer service|contact us|faq|privacy|terms|cookie)\b",
    re.IGNORECASE,
)

MAX_DETAIL = 160
MAX_EVENTS = 40


def find_timestamp(line: str) -> str:
    for pat in _TS_PATTERNS:
        m = pat.search(line)
        if m:
            return m.group(0)
    return ""


def _strip_timestamp(line: str) -> str:
    out = line
    for pat in _TS_PATTERNS:
        out = pat.sub(" ", out)
    out = re.sub(r"^[\s\-–—|,·:]+", "", out)
    out = re.sub(r"[\s\-–—|,·:]+$", "", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def split_timeline(text: str) -> List[TrackEvent]:
    """按时间戳把整段文本切成轨迹列表。"""
    if not text:
        return []

    seen_lines = set()
    lines: List[str] = []
    for raw in text.splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line:
            continue
        key = line.lower()
        if key in seen_lines:      # 页面常有重复渲染
            continue
        seen_lines.add(key)
        lines.append(line)

    events: List[TrackEvent] = []
    for line in lines:
        ts = find_timestamp(line)
        if ts:
            status = _strip_timestamp(line)
            if not status:
                # 纯时间行（日期和状态分两行渲染的情况），先记下时间
                events.append(TrackEvent(time=ts, status="", detail=""))
                continue
            events.append(TrackEvent(time=ts, status=status[:MAX_DETAIL]))
        elif events:
            last = events[-1]
            if not last.status and _NOISE_RE.match(line) is None:
                last.status = line[:MAX_DETAIL]
            elif len(last.detail) < MAX_DETAIL:
                last.detail = (last.detail + " " + line).strip()[:MAX_DETAIL]
        # 第一条时间戳之前的文本一律丢弃（导航栏、说明文字）

    # 丢掉只有时间没有内容的空壳
    events = [e for e in events if e.status or e.detail]
    return events[:MAX_EVENTS]


def dedupe_events(events: List[TrackEvent]) -> List[TrackEvent]:
    """按 (时间, 状态) 去重，避免"最新状态"和"历史列表"重复渲染被算两条。"""
    out: List[TrackEvent] = []
    seen = set()
    for e in events:
        key = (re.sub(r"\W+", "", e.time.lower()), re.sub(r"\W+", "", e.status.lower()))
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def clip(text: str, limit: int = 20000) -> str:
    text = text or ""
    return text if len(text) <= limit else text[:limit]


# 供适配器在“按块解析”时复用：去掉一行里的时间戳，剩下的就是状态文字。
strip_timestamp = _strip_timestamp
