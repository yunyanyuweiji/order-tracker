# -*- coding: utf-8 -*-
"""验证码 / 反爬拦截检测。

判定三件事：
    1. 标题命中 "Just a moment..." / "Access Denied" / "Verify" 之类；
    2. 页面上有 Cloudflare / hCaptcha / reCAPTCHA 的控件；
    3. 正文出现 "verify you are human" / "checking your browser" 之类。
"""
from __future__ import annotations

import re
import time
from typing import Optional

from playwright.sync_api import Page

_TITLE_PATTERNS = [
    r"just a moment",
    r"access denied",
    r"attention required",
    r"are you a robot",
    r"verify(?:ing)? you are human",
    r"security check",
    r"captcha",
    r"请稍候",
    r"安全验证",
    r"人机验证",
]

_BODY_PATTERNS = [
    r"verify you are human",
    r"checking your browser",
    r"checking if the site connection is secure",
    r"unusual traffic",
    r"enable javascript and cookies to continue",
    r"press\s*&\s*hold",
    r"i'?m not a robot",
    r"complete the security check",
    r"请完成验证",
    r"拖动滑块",
    r"滑动验证",
]

_TITLE_RE = re.compile("|".join(_TITLE_PATTERNS), re.IGNORECASE)
_BODY_RE = re.compile("|".join(_BODY_PATTERNS), re.IGNORECASE)

# v20：USPS 白屏时，浏览器控制台常有 CORS 被拦的报错 —— 这是风控/接口被挡的特征
_CORS_RE = re.compile(
    r"blocked by cors policy|has been blocked by cors|access-control-allow-origin|"
    r"cors request|cors error",
    re.IGNORECASE,
)


def is_cors_error(text: str) -> bool:
    """浏览器 console 的一条消息是不是在说 CORS 被拦。"""
    return bool(_CORS_RE.search(text or ""))

_CHALLENGE_SELECTORS = (
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[title*="reCAPTCHA"]',
    'iframe[title*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    "#challenge-form",
    "#challenge-stage",
    ".cf-turnstile",
    "#captcha",
    'div[class*="captcha"]',
)


def detect_challenge(page: Page) -> Optional[str]:
    """返回拦截原因（给 UI 显示）；没检测到返回 None。"""
    try:
        title = page.title() or ""
    except Exception:  # noqa: BLE001
        title = ""
    m = _TITLE_RE.search(title)
    if m:
        return f"页面标题命中「{m.group(0)}」"

    for sel in _CHALLENGE_SELECTORS:
        try:
            loc = page.locator(sel).first
            # 只看"真的显示在页面上"的控件：UPS 结果页会残留隐藏的
            # captcha 容器（display:none / 高度 0），只数 count 会误报。
            if loc.count() > 0 and loc.is_visible():
                return "页面上出现了验证码控件"
        except Exception:  # noqa: BLE001
            continue

    try:
        body = page.inner_text("body")
    except Exception:  # noqa: BLE001
        return None
    m = _BODY_RE.search(body[:6000])
    if m:
        return f"页面提示「{m.group(0)}」"
    return None



def wait_challenge_clear(page: Page, timeout_ms: int = 15_000, poll_ms: int = 1000) -> bool:
    """Cloudflare 的 Turnstile 常常 10~30 秒自己就过了。

    先安静地等一会儿，过了就别弹窗打扰用户 —— 实测 SwiftX 多数情况是自动过的，
    只有少数要人点一下复选框。返回 True = 已经没拦截。
    """
    deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
    while True:
        if detect_challenge(page) is None:
            return True
        if time.monotonic() >= deadline:
            return False
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:  # noqa: BLE001
            return False
