# -*- coding: utf-8 -*-
"""承运商适配器基类。

新增一家物流只要三步：
    1. 复制 gofo.py 起个新文件；
    2. 填 entry_url / 输入框 / 提交按钮 / 轨迹容器的选择器；
    3. 在 carriers/__init__.py 里登记。
抓取、拟人化延时、验证码挂起这些通用逻辑不用动。
"""
from __future__ import annotations

import random
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Sequence, Tuple
from urllib.parse import quote

from playwright.sync_api import Page

from ..models import TrackEvent
from ..parsing import clip, dedupe_events, find_timestamp, split_timeline, strip_timestamp

MAX_DETAIL = 160
MAX_EVENTS = 40

# 项目根（tracker/carriers/base.py 往上三层）。冻结成 exe 后由 _shot_path 换成 exe 所在目录。
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class BatchAborted(Exception):
    """用户点了"停止"：从批量等待/翻页里立刻退出来，别干等到超时。"""


def first_visible(page: Page, selectors: Sequence[str], timeout_ms: int = 8000):
    """依次试候选选择器，返回第一个可见且可点的 locator；都没有则 None。

    写成"候选列表"是有意为之：同一家的页面会 A/B、会改版、移动端/PC 端
    结构还不一样，多给几个兜底比死磕一个选择器活得久。

    每个选择器要遍历**所有**匹配项，不能取 `.first`：响应式站点常把同一套控件
    渲染两份（桌面一份、移动端一份，另一份 display:none），`.first` 很可能正好
    拿到隐藏的那份，点上去就 45 秒超时。
    """
    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        for sel in selectors:
            try:
                loc = page.locator(sel)
                count = loc.count()
            except Exception:  # noqa: BLE001  页面正在跳转时会抛
                continue
            for i in range(min(count, 10)):
                cand = loc.nth(i)
                try:
                    if cand.is_visible() and cand.is_enabled():
                        return cand
                except Exception:  # noqa: BLE001
                    continue
        if time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(250)


def human_type(locator, text: str) -> None:
    """一个字符一个字符地敲，节奏像真人。"""
    try:
        # 不能用默认 30 秒：页面上的 cookie/告警条会把输入框盖住，点击会一直等到
        # 超时（实测 USPS 这里白等 30 秒）。点不到就直接聚焦，照样能输入。
        locator.click(timeout=3000)
    except Exception:  # noqa: BLE001
        try:
            locator.focus()
        except Exception:  # noqa: BLE001
            pass
    try:
        locator.fill("")
    except Exception:  # noqa: BLE001
        pass
    delay = random.randint(70, 180)
    try:
        locator.press_sequentially(text, delay=delay)   # Playwright >= 1.38
    except AttributeError:
        locator.type(text, delay=delay)                 # 旧版本兜底


def safe_body_text(page: Page) -> str:
    try:
        return clip(page.inner_text("body"), 40000)
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- 单号归一化
#
# 批量查询最怕"单号与状态错位"。页面上的单号可能带空格、连字符，大小写也
# 不一定统一（"GFUS 0108-2522 7756 81"），所以匹配前先归一化。
_NORM_KEEP = re.compile(r"[0-9A-Z]")


def normalize_number(text: str) -> str:
    """只留数字和大写字母：'GFUS 0108-2522' -> 'GFUS01082522'。"""
    return "".join(_NORM_KEEP.findall((text or "").upper()))


def _norm_with_map(text: str) -> Tuple[str, List[int]]:
    """归一化整段文本，并记住每个归一化字符在原文里的下标。

    有了这张表，才能在**原文**里按单号出现的位置切块 —— 直接对归一化文本
    切出来的块没有换行和标点，解析不了轨迹。
    """
    chars: List[str] = []
    idx: List[int] = []
    for i, ch in enumerate(text or ""):
        up = ch.upper()
        if up.isascii() and up.isalnum():
            chars.append(up)
            idx.append(i)
    return "".join(chars), idx


_TIME_OF_DAY_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_TZ_RE = re.compile(
    r"\((?:GMT|UTC)\s*[+-]\d{1,2}(?::?\d{2})?\)"
    r"|(?:GMT|UTC)\s*[+-]\d{1,2}(?::?\d{2})?"
    r"|\b(?:PST|PDT|EST|EDT|CST|CDT|MST|MDT|PT|ET|CT|MT)\b",
    re.IGNORECASE,
)


def _split_stamp(line: str) -> Tuple[str, str] | None:
    """把一行拆成 (时间戳, 状态文字)；没有时间戳返回 None。

    时间戳会带上"几点几分"和时区 —— ``find_timestamp`` 只认日期，单独用它
    拼出来的时间是「2026-11-11」，两条记录会撞成同一个时间。
    """
    ts = find_timestamp(line)
    if not ts:
        return None
    bits = [ts]
    tm = _TIME_OF_DAY_RE.search(line)
    if tm:
        bits.append(tm.group(0))
    tz = _TZ_RE.search(line)
    if tz:
        bits.append(tz.group(0))
    stamp = " ".join(bits)
    text = strip_timestamp(line)
    text = _TIME_OF_DAY_RE.sub(" ", text)
    text = _TZ_RE.sub(" ", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" \t-–—|,·:()")
    return stamp, text


class BaseCarrier:
    key = "base"
    label = "Base"
    enabled = True

    # "form"   = 打开首页，输入单号再点查询
    # "direct" = 单号直接拼在 URL 里（USPS 这种）
    mode = "form"
    entry_url = ""
    direct_url = ""                 # 需要 {tracking_no} 占位符

    # 有的站点是前端 XHR 渲染，DOM 里只挂着"收起"状态的摘要，文本读不全。
    # 子类声明 json_url_part（响应 URL 的子串）后，基类会监听这个接口，
    # parse() 优先用 JSON，读不到再退回 DOM 文本。
    json_url_part = ""

    input_selectors: Sequence[str] = ()
    submit_selectors: Sequence[str] = ()
    result_selectors: Sequence[str] = ()

    # ---------------------------------------------------------------- 批量
    # 批量查询：一次把一批单号贴进输入框、点一次查询。
    # 不能批量的话把 supports_batch 设 False，引擎会退回逐条查。
    supports_batch = True
    # 批量+二次组包都没拿到结果时，是否允许降级成"逐条单查"。
    # UPS 关闭：它的单查页和批量页结构完全不同，实测一次降级能烧掉十几分钟，
    # 而且解析出来的只有 1 条轨迹、数据不准 —— 宁可跳过让用户手查。
    allow_single_fallback = True
    batch_limit = 20                 # 一批最多贴几个（各家页面实测上限）
    # v20：批量结果已认出部分单号后，连续多久没有新增就认定"这一批到齐了"。
    # 以前固定约 4.2 秒，慢网时 GOFO 分多次回来的 XHR 还没到齐就收工 →
    # 缺号 → 掉进逐条单查。放宽成时间阈值并允许各承运商覆盖。
    batch_quiet_seconds: float = 8.0
    batch_sep = "\n"                 # 单号之间的分隔符，有的站要空格/逗号
    batch_input_selectors: Sequence[str] = ()   # 空 = 沿用 input_selectors
    # 有些站（UPS）的查询按钮容易被 cookie 条遮住/点了没反应：先回车，没反应再点按钮
    submit_by_enter_first = False
    # 翻页按钮（按"内容有没有变"判断，不去数页数）
    next_page_selectors: Sequence[str] = (
        'button[aria-label*="next" i]',
        'a[aria-label*="next" i]',
        'button:has-text("Next")',
        'a:has-text("Next")',
        'button:has-text("下一页")',
        'a:has-text("下一页")',
        '[class*="pagination"] [class*="next"]',
        '[class*="pager"] button:last-child',
    )


    # 页面出现这些提示 = 单号查不到（不是被拦）
    not_found_texts: Sequence[str] = (
        "not found",
        "no record",
        "no tracking information",
        "无法查询",
        "暂无轨迹",
    )

    def __init__(self) -> None:
        self._json_page = None
        self._json_payloads: List[dict] = []
        # 引擎会挂一个回调上来，用来把"自动刷新了""重试了"这类话说给用户听
        self.note_sink = None

    def _note(self, text: str, level: str = "info") -> None:
        if self.note_sink is not None:
            try:
                self.note_sink(text, level)
            except Exception:  # noqa: BLE001  日志失败不能影响抓取
                pass

    def _watch_json(self, page: Page) -> None:
        """每次查新单号前清空旧响应，并保证每张 page 只挂一个监听。"""
        if not self.json_url_part:
            return
        self._json_payloads = []
        if self._json_page is page:
            return
        self._json_page = page
        page.on("response", self._on_json_response)

    def _on_json_response(self, response) -> None:
        try:
            if self.json_url_part and self.json_url_part not in response.url:
                return
            self._json_payloads.append(response.json())
        except Exception:  # noqa: BLE001  页面跳转 / 非 JSON 响应都会抛
            pass

    def parse_records(self) -> List[TrackEvent]:
        """从最近一次接口响应里取轨迹；没有就返回空列表（走 DOM 兜底）。"""
        return []

    # ------------------------------------------------------------------ 打开
    def open(self, page: Page, tracking_no: str) -> None:
        self._watch_json(page)
        if self.mode == "direct" and self.direct_url:
            self._goto_checked(page, self.direct_url.format(tracking_no=quote(tracking_no, safe="")))
            return

        self._goto_checked(page, self.entry_url)
        self._fill_and_submit(page, tracking_no)

    @staticmethod
    def _is_bad_request(page: Page, status: int) -> bool:
        """这次导航是不是撞上了 400 Bad Request 白屏。

        USPS 的 Akamai 会时不时直接甩一张 "HTTP Status 400 - Bad Request" 的
        白页出来，手动 F5 一下就好 —— 那我们也刷新一下，没必要惊动用户。
        """
        if status == 400:
            return True
        if status and status != 0:
            return False                    # 其它状态码（403 等）交给挑战检测
        try:
            head = page.evaluate(
                "() => (document.title || '') + '\\n' + "
                "((document.body && document.body.innerText) || '').slice(0, 800)"
            )
        except Exception:  # noqa: BLE001
            return False
        low = (head or "").lower()
        return "bad request" in low or "http status 400" in low

    @staticmethod
    def is_blank_shell(page: Page) -> bool:
        """页面只有一堆 <script>、body 一片空白（脚本没跑起来 / 风控给了个壳）。

        USPS 前端是 SPA，被风控时会给一个"只有脚本、没有内容"的 200 空壳；
        这时候既没报错也没轨迹，等下去只会白等 15 秒。刷新一次往往就好了。
        """
        try:
            return bool(
                page.evaluate(
                    """() => {
                        if (!document.body) return true;
                        if ((document.body.innerText || '').trim().length >= 40) return false;
                        // 还有可见的输入框/按钮，说明页面是"渲染出来了但字少"，
                        // 不是空白壳（别把正常小页面误判成壳去刷新）
                        const ctrls = document.querySelectorAll('input,button,textarea,select');
                        for (const c of ctrls) {
                            if (c.offsetWidth || c.offsetHeight) return false;
                        }
                        return document.scripts.length > 0;
                    }"""
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def _wait_for_render(self, page: Page, timeout_ms: int = 6000) -> bool:
        """空白壳多给它几秒（传感器脚本要时间），返回是否已经渲染出内容。"""
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            if not self.is_blank_shell(page):
                return True
            page.wait_for_timeout(400)
        return not self.is_blank_shell(page)

    def _goto_checked(self, page: Page, url: str, retries: int = 2) -> int:
        """goto 之后检查 400 / 空白壳 / "空文件响应"，最多自动刷新 retries 次。

        只重试 400 和空白壳：403/Access Denied 是风控，刷新只会更黑，那种要交给人工。
        """
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:  # noqa: BLE001
            raise self._goto_error(exc) from exc
        status = getattr(resp, "status", 0) if resp is not None else 0
        for _ in range(retries):
            bad400 = self._is_bad_request(page, status)
            if bad400:
                self._note(f"{self.label}：页面返回 400，自动刷新一次…", "warn")
            elif self.is_blank_shell(page):
                self._note(f"{self.label}：页面只出了空白壳，先等它渲染…", "warn")
                if self._wait_for_render(page, 5000):
                    break
                self._note(f"{self.label}：还是一张空白页，自动刷新一次…", "warn")
            else:
                break
            page.wait_for_timeout(random.randint(700, 1500))
            try:
                resp = page.reload(wait_until="domcontentloaded", timeout=60000)
                status = getattr(resp, "status", 0) if resp is not None else 0
            except Exception as exc:  # noqa: BLE001  刷新时页面被关/导航中断
                raise self._goto_error(exc) from exc
        if status == 400:
            self._note(f"{self.label}：刷新 2 次仍是 400，交给人工处理", "err")
        elif self.is_blank_shell(page):
            self._note(f"{self.label}：刷新后仍是空白页，交给人工处理", "err")
        return status

    @staticmethod
    def _goto_error(exc: Exception) -> Exception:
        """把 goto 的怪异常翻译成"人话"。

        UPS 在 IP 被识别成机器人时，Akamai 会回一个
        `200 + Content-Type: application/blank` 的 194 字节空壳，
        Chromium 把它当下载，Playwright 抛 `Page.goto: Download is starting`
        —— 报这个原文用户完全看不懂，也不知道下一步该干嘛。
        """
        text = str(exc)
        if "Download is starting" in text:
            return LookupError(
                "网站返回了一个空响应（Akamai 风控，多见于 UPS）。"
                "在 Clash 里换一个美国节点，然后点【已处理，继续】重试"
            )
        return exc

    def _fill_and_submit(self, page: Page, tracking_no: str) -> None:
        box = first_visible(page, self.input_selectors, timeout_ms=15000)
        if box is None:
            # 找不到输入框，一般是被拦在首页了；交给上层去弹人工验证
            raise LookupError(f"{self.label}：找不到单号输入框，可能被拦截或页面改版")
        human_type(box, tracking_no)

        # 真人敲完会停一下再点
        page.wait_for_timeout(random.randint(300, 900))
        btn = self.find_submit(page, box)
        if btn is not None:
            if not self.click_submit(page, btn):
                box.press("Enter")
        else:
            box.press("Enter")

    def find_submit(self, page: Page, box):
        """找到"这个输入框对应"的提交按钮。

        默认就是按 submit_selectors 找第一个可见的。像 GOFO 这种页面上有
        7 个 `button.roll-button`（顶部导航也有一个 TRACK）的站点，必须覆盖。
        """
        return first_visible(page, self.submit_selectors, timeout_ms=6000)

    def _mouse_click(self, page: Page, loc) -> bool:
        """用真实鼠标轨迹点一下：滑入 → 微调 → 物理点击。

        为什么不用 locator.click()：有些前端（GOFO 的 `button.roll-button`）
        只对真实鼠标事件有反应，Playwright 的合成点击被它们自己的浮层/手势
        逻辑吃掉了 —— 表现为"点了但页面毫无反应"，用户手动点一下却立刻出结果。
        """
        box = loc.bounding_box()
        if not box or box.get("width", 0) <= 0:
            return False
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        page.mouse.move(x - 60, y - 36, steps=10)
        page.wait_for_timeout(random.randint(120, 260))
        page.mouse.move(x, y, steps=6)
        page.wait_for_timeout(random.randint(90, 200))
        page.mouse.click(x, y)
        return True

    def click_submit(self, page: Page, btn) -> bool:
        """三套点击方案：真实鼠标 → force 点击 → JS 原生 click()。"""
        plans = (
            ("真实鼠标轨迹", lambda: self._mouse_click(page, btn)),
            ("force 点击", lambda: btn.click(force=True, timeout=3000) or True),
            ("JS 原生 click()",
             lambda: btn.evaluate("el => { (el.closest('button') || el).click(); return true; }")),
        )
        for name, action in plans:
            try:
                if action():
                    self._note(f"{self.label}：用「{name}」点了查询按钮", "info")
                    return True
            except Exception as exc:  # noqa: BLE001
                self._note(f"{self.label}：{name}失败（{clip(str(exc), 70)}）", "warn")
        return False

    # ------------------------------------------------------------------ 等结果
    def has_result(self, page: Page) -> bool:
        for sel in self.result_selectors:
            try:
                if page.locator(sel).first.count() > 0:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # 结果已经"真的出来了"的特征词。用于给验证码检测加门闩：
    # 结果都渲染出来了还弹"检测到验证码"，会把整批已拿到的数据作废。
    result_words: Tuple[str, ...] = (
        "in transit",
        "out for delivery",
        "delivered",
        "arrived at",
        "departed",
        "picked up",
        "accepted",
        "shipping label created",
        "label created",
        "on the way",
        "we have your package",
        "shipment progress",
    )

    def results_visible(self, page: Page) -> bool:
        """页面已经把轨迹（单号 + 状态词）渲染出来了？"""
        try:
            if not self.has_result(page):
                return False
            low = (safe_body_text(page) or "").lower()
        except Exception:  # noqa: BLE001
            return False
        if not low:
            return False
        return any(word in low for word in self.result_words)

    def wait_for_result(self, page: Page, timeout_ms: int = 15000, should_stop=None) -> bool:
        """等到"结果区真的有内容"：有轨迹行，或明确写了查不到。

        只看容器出现是不够的：SPA 常常先把空表格骨架渲染出来（只有表头），
        这时候读到的文本会把"正常查询"误判成"查询失败"，然后白白重试。
        所以这里按"文本连续几次没变化"来判断结果已经渲染完。
        should_stop 同理：点了停止要能立刻退出，不能干等 15 秒。
        """
        deadline = time.monotonic() + timeout_ms / 1000.0
        last_text = None
        stable = 0
        while time.monotonic() < deadline:
            if should_stop is not None and should_stop():
                raise BatchAborted()
            if self.has_result(page):
                text = self.result_text(page)
                if self.parse(page) or self.looks_not_found(text):
                    return True
                if text and text == last_text:
                    stable += 1
                    if stable >= 3:          # 连续 3 次都一样 ≈ 渲染完了
                        return True
                else:
                    stable = 0
                last_text = text
            page.wait_for_timeout(500)
        return False

    def looks_not_found(self, text: str) -> bool:
        """页面上的提示是不是"这个单号查不到"（而不是被拦截）。"""
        low = (text or "").lower()
        return any(w.lower() in low for w in self.not_found_texts)

    # ------------------------------------------------------------------ 解析
    def result_text(self, page: Page) -> str:
        """优先取轨迹容器的文本；取不到（或取到的只是标题/表头）才退回整页。

        这里取"命中的最长一段"而不是第一个：像 USPS 的 `text=Tracking Number:`
        只会命中页面顶部那行 "Tracking Number: 9400..."，真轨迹在下面，
        用它去解析会得到 0 条轨迹 —— 明明页面上有，却被判成查询失败。
        """
        best = ""
        for sel in self.result_selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    text = (loc.inner_text() or "").strip()
                    if len(text) > len(best):
                        best = text
            except Exception:  # noqa: BLE001
                continue
        if len(best) < 80:          # 太短 ≈ 只是标题，不是结果区
            best = safe_body_text(page)
        return clip(best, 40000)

    def parse(self, page: Page) -> List[TrackEvent]:
        # 接口 JSON 最准（DOM 可能只渲染摘要/收起状态），拿不到再解析文本
        records = self.parse_records()
        if records:
            return records
        return split_timeline(self.result_text(page))

    # ================================================================ 批量
    #
    # 批量查询的三条铁律（少一条都会静默出错）：
    #   1. 绝不按"第几条结果 = 第几个单号"配对 —— 站点返回顺序不保证；
    #   2. 只在**块内**反查单号，命中恰好 1 个才认，0 个或 2 个以上都不猜；
    #   3. 翻页靠"这一页认出的单号集合有没有变"判断，不按页码死循环。
    #
    def open_batch(self, page: Page, numbers: Sequence[str]) -> None:
        """打开查询页并把一批单号贴进去。"""
        self._watch_json(page)
        self._goto_checked(page, self.entry_url)
        self._before_batch(page)
        self.fill_batch(page, numbers)

    def _before_batch(self, page: Page) -> None:
        """钩子：需要预热/点掉提示条的站点覆盖它。"""

    def clear_blockers(self, page: Page) -> bool:
        """钩子：清掉挡住输入框/按钮的弹窗、Cookie 墙、浮层。

        返回 True 表示**确实清掉了东西**，调用方会在"点了查询没反应"时
        再点一次（而不是直接判失败、更不是悄悄退化成逐条单查）。
        默认什么也不做 —— 各家的弹窗长得完全不一样，只有实测过的站点覆盖它。
        """
        return False

    def reveal_details(self, page: Page, numbers: Sequence[str], note=None) -> None:
        """钩子：结果默认是折叠状态的站点覆盖它（GOFO 要逐个点 EXPAND）。

        每次翻到一页都会调用一次，实现要写成幂等的：已经展开的不用再点。
        """

    def wait_for_batch(self, page: Page, numbers: Sequence[str], timeout_ms: int = 25000,
                       should_stop=None) -> bool:
        """等这一批的结果渲染出来。

        不能"认出一个就返回"：GOFO 一批 3 个单号时，第一张卡片先出来，
        这时就去解析只能拿到 1 个，剩下 2 个会被误判成"批量没返回"并走
        逐条复查 —— 白白多花几倍时间。也不能"4 秒没新增就收工"（v19 的
        毛病）：慢网时接口分多次 XHR 回来，间隔稍长就会把半批结果当完整。
        v20 改成按 batch_quiet_seconds（默认 8 秒，GOFO 12 秒）没新增才算
        到齐；全部认出来立即返回。

        should_stop：用户点了"停止"就立刻抛 BatchAborted，
        不然这里最长要干等 timeout_ms，界面上看着像卡死。
        """
        deadline = time.monotonic() + timeout_ms / 1000.0
        last_count = -1
        last_growth = time.monotonic()
        quiet = float(getattr(self, "batch_quiet_seconds", 8.0) or 8.0)
        while time.monotonic() < deadline:
            if should_stop is not None and should_stop():
                raise BatchAborted()
            try:
                got = self.parse_batch(page, numbers)
            except Exception:  # noqa: BLE001
                got = {}
            count = len(got)
            if count >= len(numbers):
                return True
            now = time.monotonic()
            if count > last_count:
                last_count = count
                last_growth = now
            elif count > 0 and now - last_growth >= quiet:
                return True
            if count == 0 and self.looks_not_found(safe_body_text(page)):
                return True
            page.wait_for_timeout(600)
        return bool(last_count > 0)

    def settle_batch(self, page: Page, box, numbers: Sequence[str]) -> None:
        """填完单号后的“真人看一眼再点”的等待钩子。

        站点可覆盖：GOFO 这里要等标签渲染 + Tab 失焦 + 等按钮可用；
        UPS 这里要去掉空行 / 结尾换行。默认就是随机停 0.6~1.5 秒。
        """
        page.wait_for_timeout(random.randint(600, 1500))

    def fill_batch(self, page: Page, numbers: Sequence[str]) -> None:
        """把一批单号一次贴进输入框，再点查询。

        这里最关键的不是"贴进去"，而是**确认真的贴进去了**：
        `keyboard.insert_text` 在某些页面（GOFO 的 `<input type=text>`）会
        静默失败——不报错、值也没变，点查询等于查了个空，于是整批"没返回"、
        掉进逐条复查，看起来就像"根本没走批量"。所以填完必须回读输入框。
        """
        # 有些站的 Cookie 墙是"页面加载完再弹"的，贴单号前先清一次
        self.clear_blockers(page)

        box = first_visible(page, self.batch_input_selectors or self.input_selectors, timeout_ms=15000)
        if box is None:
            # 也可能是弹窗把输入框盖住了：清一次再找
            if self.clear_blockers(page):
                box = first_visible(page, self.batch_input_selectors or self.input_selectors,
                                    timeout_ms=8000)
        if box is None:
            raise LookupError(f"{self.label}：找不到批量输入框，可能被拦截或页面改版")

        self._last_box = box
        payload = self.batch_sep.join(numbers)
        try:
            box.click(timeout=3000)
        except Exception:  # noqa: BLE001  被提示条盖住也能输入
            try:
                box.focus()
            except Exception:  # noqa: BLE001
                pass
        try:
            box.fill("")
        except Exception:  # noqa: BLE001
            pass

        if not self._put_text(page, box, payload, numbers):
            raise LookupError(f"{self.label}：单号粘贴不进去（输入框没接受这批单号），可能页面改版了")

        got = self._box_value(box)
        self._note(f"已填入 {len(numbers)} 个单号（输入框里 {len(got)} 个字符）", "info")

        # 真人看一眼再点 + 站点专属整理（GOFO 等标签渲染/按钮可用，UPS 去空行）
        self.settle_batch(page, box, numbers)

        # 提交这一段交给 submit_batch：UPS 要派发完整鼠标事件链、
        # 还要在提交后 2 秒盯一眼 Location 弹窗，和普通站点差别太大。
        self.submit_batch(page, box, numbers)

        if self._submitted(page, numbers, timeout_ms=10000):
            return
        # 点了查询但页面一点反应都没有：再补一次回车，避免"看着像卡住"
        box.press("Enter")
        if not self._submitted(page, numbers, timeout_ms=8000):
            raise LookupError(f"{self.label}：点了查询但页面没有反应（按钮可能被遮挡或改版）")

    def submit_batch(self, page: Page, box, numbers: Sequence[str]) -> None:
        """点查询按钮（批量）。默认：需要回车优先就回车，否则点最近的按钮。"""
        if self.submit_by_enter_first:
            box.press("Enter")
            if self._submitted(page, numbers, timeout_ms=8000):
                return
            self._note("回车没有触发查询，改点按钮", "warn")
        btn = self.find_submit(page, box)
        if btn is not None and self.click_submit(page, btn):
            return
        box.press("Enter")

    def retrigger(self, page: Page) -> str:
        """等了 10 秒还没动静时的兜底重触发，返回"用了什么招"，没有则空串。"""
        box = getattr(self, "_last_box", None)
        try:
            btn = self.find_submit(page, box)
        except Exception:  # noqa: BLE001
            btn = None
        if btn is not None:
            try:
                if self.click_submit(page, btn):
                    return "再点一次查询按钮"
            except Exception:  # noqa: BLE001
                pass
        if box is not None:
            try:
                box.focus()
                page.keyboard.press("Enter")
                return "回车"
            except Exception:  # noqa: BLE001
                pass
        return ""

    # ---------------------------------------------------------------- 失败取证
    #
    # 页面点不动时留一张截图，用户把图发过来就能一眼看出是"页面改版"
    # 还是"被浮层挡住"——比来回猜选择器省事得多。
    #
    def _shot_path(self, tag: str) -> Path:
        import sys

        if getattr(sys, "frozen", False):
            root = Path(sys.executable).parent
        else:
            root = PROJECT_ROOT
        return root / f"{tag}.png"

    def _save_failure_shot(self, page: Page, tag: str = "error") -> str:
        path = self._shot_path(tag)
        try:
            page.screenshot(path=str(path), full_page=False, timeout=8000)
            self._note(f"已截图：{path}", "warn")
            return str(path)
        except Exception:  # noqa: BLE001
            return ""

    def _put_text(self, page: Page, box, payload: str, numbers: Sequence[str]) -> bool:
        """三种填法依次试，回读输入框确认真进去了。"""
        first = normalize_number(numbers[0])
        last = normalize_number(numbers[-1])
        # 多行框（USPS/UPS/SwiftX 的 textarea）是真·一行一个单号；
        # 单行 input 只能拿空格/逗号分隔，别在它里面按回车（会直接提交表单）。
        try:
            is_area = (box.evaluate("el => el.tagName") or "").upper() == "TEXTAREA"
        except Exception:  # noqa: BLE001
            is_area = False
        multiline = is_area and self.batch_sep in ("\n", "\r\n")
        for how in ("insert_text", "fill", "type"):
            try:
                if how == "insert_text":
                    page.keyboard.insert_text(payload)
                elif how == "fill":
                    box.fill(payload)
                else:
                    # 单行 <input> 里回车会直接提交表单，所以这批改用空格分隔
                    sep = self.batch_sep
                    text = payload
                    if sep in ("\n", "\r\n"):
                        text = sep.join(numbers).replace(sep, " ")
                    box.press_sequentially(text, delay=50)
            except Exception:  # noqa: BLE001
                continue
            raw_value = self._box_value(box)
            value = normalize_number(raw_value)
            if value and first in value and last in value:
                if multiline:
                    rows = [ln for ln in raw_value.replace("\r", "\n").split("\n") if ln.strip()]
                    if len(rows) == len(numbers):
                        self._note(f"每行一个单号，共 {len(numbers)} 行")
                    else:
                        self._note("页面把换行吃成了空格，仍按多单号提交", "warn")
                return True
            try:
                box.fill("")
            except Exception:  # noqa: BLE001
                pass
        return False

    @staticmethod
    def _box_value(box) -> str:
        try:
            return box.input_value(timeout=2000) or ""
        except Exception:  # noqa: BLE001
            return ""

    def _submitted(self, page: Page, numbers: Sequence[str], timeout_ms: int = 8000) -> bool:
        """页面有没有"接单"：出现结果区 / 出现这批单号 / 出现查不到文案。"""
        if not numbers:
            return False
        wanted = [normalize_number(n) for n in numbers[:3]]
        end = time.monotonic() + timeout_ms / 1000.0
        while True:
            try:
                if self.has_result(page):
                    return True
            except Exception:  # noqa: BLE001
                pass
            try:
                text = normalize_number(safe_body_text(page))
            except Exception:  # noqa: BLE001
                text = ""
            if text and any(w and w in text for w in wanted):
                return True
            if self.looks_not_found(safe_body_text(page)):
                return True
            if time.monotonic() >= end:
                return False
            page.wait_for_timeout(400)

    def batch_text(self, page: Page) -> str:
        """批量结果用整页文本切块 —— 每一家的结果卡片外层 class 都不一样。"""
        return clip(safe_body_text(page), 120000)

    # 在整页里找"只包含这一个单号"的**最小**元素，把它自己的文本拿出来。
    # 为什么不用选择器：USPS / UPS 的结果卡片是前端框架渲染的，
    # class 名带哈希、层级会变；而"innerText 里恰好只有这一个单号"这件事
    # 是页面结构本身保证的，比任何 class 都稳。这样侧边栏、按钮、
    # 其它包裹的卡片都不会混进来（之前就是抓到 "3 Copy Add to Informed Delivery"）。
    _CARD_TEXT_JS = """
    ([number, others, maxChars, mustWords]) => {
      const norm = (s) => (s || "").toUpperCase().replace(/[^0-9A-Z]/g, "");
      const me = norm(number);
      const otherNorms = (others || []).map(norm).filter((n) => n && n !== me);
      const words = (mustWords || []).map((w) => (w || "").toLowerCase()).filter(Boolean);
      const hasWord = (t) => !words.length || words.some((w) => t.indexOf(w) >= 0);
      let best = null;
      const all = document.body ? document.body.querySelectorAll("*") : [];
      for (const el of all) {
        const tag = el.tagName;
        if (tag === "SCRIPT" || tag === "STYLE" || tag === "NOSCRIPT") continue;
        const t = el.innerText || "";
        if (!t || t.length > maxChars) continue;
        const nt = norm(t);
        if (!nt.includes(me)) continue;
        if (otherNorms.some((o) => nt.includes(o))) continue;
        // 只要"含这个单号的元素"，可能会拿到单号外面那层只有一串数字的
        // <span>；要求它同时带上状态词，才是真正的包裹卡片。
        if (!hasWord(t.toLowerCase())) continue;
        if (!best || t.length < best.innerText.length) best = el;
      }
      return best ? best.innerText : "";
    }
    """

    # 判断"这是不是一张结果卡片"的关键词；纯单号元素不算卡片。
    card_status_words: Tuple[str, ...] = ()

    def card_text_for(
        self,
        page: Page,
        number: str,
        numbers: Sequence[str],
        max_chars: int = 4000,
    ) -> str:
        """返回页面上"只含这一个单号"的最小卡片的文本；找不到返回空串。"""
        try:
            text = page.evaluate(
                self._CARD_TEXT_JS,
                [number, list(numbers), max_chars, list(self.card_status_words)],
            )
        except Exception:  # noqa: BLE001
            return ""
        return text or ""

    def find_blocks(self, text: str, numbers: Sequence[str]) -> List[Tuple[str, str]]:
        """按单号在文本里出现的位置切块，返回 [(单号, 块文本)]。

        这一步是"防错位"的关键：块的边界由**单号本身**决定，而不是由行号
        或结果顺序决定，所以页面怎么排序都不会把状态配到别人的单号上。
        """
        norm, index_map = _norm_with_map(text)
        if not norm:
            return []
        hits: List[Tuple[int, int, str]] = []
        for no in numbers:
            key = normalize_number(no)
            if len(key) < 5:        # 太短的"单号"在正文里到处都是，不能当锚点
                continue
            start = 0
            while True:
                pos = norm.find(key, start)
                if pos < 0:
                    break
                hits.append((index_map[pos], index_map[pos + len(key) - 1] + 1, no))
                start = pos + len(key)
        hits.sort()
        # 同一个单号在页面上出现两次（表头摘要 + 详情卡片）时，只留第一处起点
        merged: List[Tuple[int, int, str]] = []
        for start, end, no in hits:
            if merged and start <= merged[-1][1]:
                continue
            merged.append((start, end, no))

        blocks: List[Tuple[str, str]] = []
        for i, (start, _end, no) in enumerate(merged):
            stop = merged[i + 1][0] if i + 1 < len(merged) else len(text)
            block = (text[start:stop] or "").strip()
            if len(block) >= 8:          # 太短的是"单号刚出现过"的残留
                blocks.append((no, block))
        return blocks

    def parse_block(self, block: str) -> List[TrackEvent]:
        """解析单块的轨迹，同时兼容两种常见排版：

        - 时间在前：``2026-11-10 11:30:59  Arrived at hub``
        - 状态在前、时间另起一行（USPS 新版就是这样）::

              Delivered
              November 10, 2026, 1:23 pm

        之前的默认实现只认第一种，会把第二种的**第一条状态**（也就是最容易
        判成"只有面单"的那条）直接丢掉，所以这里自己配对，不再复用
        split_timeline 的"时间戳之前一律丢弃"。
        """
        raw_lines = [" ".join(ln.split()) for ln in (block or "").splitlines()]
        lines = [ln for ln in raw_lines if ln and not re.fullmatch(r"[\W_]+", ln)]
        if not lines:
            return []
        body = lines[1:]          # 第一行是单号（find_blocks 的切点）

        # 先给每一行打标签：纯时间 / 时间+文字 / 纯文字
        items: List[Tuple[str, str, str]] = []      # (kind, time, text)
        for line in body:
            parts = _split_stamp(line)
            if parts is None:
                items.append(("text", "", line))
                continue
            stamp, text = parts
            if text:
                items.append(("ts_text", stamp, text))
            else:
                items.append(("ts", stamp, ""))

        events: List[TrackEvent] = []
        consumed = set()
        for i, (kind, ts, text) in enumerate(items):
            if i in consumed:
                continue
            if kind == "ts_text":
                events.append(TrackEvent(time=ts, status=text[:MAX_DETAIL]))
                continue
            if kind == "ts":
                # 纯时间行：能配给上一段还没时间的文字就配给它
                target = next((e for e in reversed(events) if not e.time), None)
                if target is not None:
                    target.time = ts
                else:
                    events.append(TrackEvent(time=ts))
                continue

            # 纯文字行：看下一行是不是"纯时间"，是就配上，跳过那一行
            nxt = items[i + 1] if i + 1 < len(items) else None
            if nxt is not None and nxt[0] == "ts":
                events.append(TrackEvent(time=nxt[1], status=text[:MAX_DETAIL]))
                consumed.add(i + 1)
                continue
            if events and not events[-1].status:
                events[-1].status = text[:MAX_DETAIL]
            elif events and len(events[-1].detail) < MAX_DETAIL:
                events[-1].detail = (events[-1].detail + " " + text).strip()[:MAX_DETAIL]
            else:
                events.append(TrackEvent(status=text[:MAX_DETAIL]))

        events = [e for e in events if e.status or e.detail]
        return dedupe_events(events)[:MAX_EVENTS]

    def batch_records(self, numbers: Sequence[str]) -> Dict[str, List[TrackEvent]]:
        """从接口 JSON 里直接拿"单号 -> 轨迹"。有 JSON 的站点覆盖这个，
        错位风险为零（单号是接口字段，不靠文本切）。"""
        return {}

    def parse_batch(self, page: Page, numbers: Sequence[str]) -> Dict[str, List[TrackEvent]]:
        """解析当前页，返回 {单号: 轨迹列表}。只包含"认出来了"的单号。"""
        records = self.batch_records(numbers)
        if records:
            return records
        if self.json_url_part and self._json_payloads:
            # 有 JSON 接口的站点，接口没返回就是没查到。这时候再去正文里
            # 凑块很危险：比如 GOFO 的 "…resulting in 1 failures" 里就带着
            # 那个坏单号，会把整段页脚当成它的轨迹。
            return {}

        text = self.batch_text(page)
        out: Dict[str, List[TrackEvent]] = {}
        for no, block in self.find_blocks(text, numbers):
            events = self.parse_block(block)
            if events:
                out.setdefault(no, []).extend(events)
        return {no: dedupe_events(evs) for no, evs in out.items()}

    # ---------------------------------------------------------------- 翻页
    def _next_button(self, page: Page):
        for sel in self.next_page_selectors:
            try:
                loc = page.locator(sel)
                count = min(loc.count(), 5)
            except Exception:  # noqa: BLE001
                continue
            for i in range(count):
                cand = loc.nth(i)
                try:
                    if not cand.is_visible():
                        continue
                    if str(cand.get_attribute("disabled") or "").lower() in ("true", "disabled"):
                        continue
                    if "disabled" in (cand.get_attribute("class") or "").lower():
                        continue
                    return cand
                except Exception:  # noqa: BLE001
                    continue
        return None

    def has_next_page(self, page: Page) -> bool:
        return self._next_button(page) is not None

    def goto_next_page(self, page: Page) -> bool:
        btn = self._next_button(page)
        if btn is None:
            return False
        try:
            btn.click(timeout=5000)
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _page_signature(page: Page) -> Tuple[int, str]:
        try:
            text = page.inner_text("body")
        except Exception:  # noqa: BLE001
            return (0, "")
        return (len(text), text[:300])

    def collect_batch(self, page: Page, numbers: Sequence[str],
                      note=None, max_pages: int = 20, should_stop=None) -> Dict[str, List[TrackEvent]]:
        """把这一批的所有页都抓完，返回 {单号: 轨迹}。

        结束条件（任一满足）：
          - 这批单号全认出来了；
          - 没有"下一页"按钮了；
          - 点了下一页，但认出的单号集合没变（翻不动，防死循环）；
          - 到了 max_pages 上限；
          - 用户点了"停止"（should_stop 返回真 → 抛 BatchAborted）。
        """
        numbers = list(numbers)
        got: Dict[str, List[TrackEvent]] = {}
        seen_heads = set()
        pages = 0
        # 第一页先等结果渲染出来：open_batch 点完查询就立刻解析的话，
        # XHR 还没回来，会得到"一个都没认出来"的假结果。
        try:
            self.wait_for_batch(page, numbers, should_stop=should_stop)
        except BatchAborted:
            raise
        except Exception:  # noqa: BLE001
            pass
        if self.json_url_part:
            # 有 JSON 接口的站点多等一会儿：接口里的轨迹比正文干净得多。
            # GOFO 一批 100 个会分多次 XHR 回来 —— v20 改成"全部单号到齐，或
            # 一段时间没有新的接口响应才收工"，不再一回来一两个就提前退出。
            json_deadline = time.monotonic() + float(getattr(self, "json_wait_seconds", 8.0))
            quiet = float(getattr(self, "batch_quiet_seconds", 8.0) or 8.0)
            last_payloads = -1
            last_growth = time.monotonic()
            while time.monotonic() < json_deadline:
                if should_stop is not None and should_stop():
                    raise BatchAborted()
                try:
                    recs = self.batch_records(numbers)
                except Exception:  # noqa: BLE001
                    recs = {}
                if len(recs) >= len(numbers):
                    break
                now = time.monotonic()
                n_payloads = len(self._json_payloads)
                if n_payloads != last_payloads:
                    last_payloads = n_payloads
                    last_growth = now
                elif n_payloads > 0 and now - last_growth >= quiet:
                    break
                page.wait_for_timeout(400)
        while pages < max_pages:
            pages += 1
            if should_stop is not None and should_stop():
                raise BatchAborted()
            if pages > 1:
                page.wait_for_timeout(random.randint(800, 1600))
            # 结果默认折叠的站点（GOFO 的 EXPAND）先展开，再解析；
            # 不展开的话每行只能看到一句 CURRENT STATUS，轨迹永远是 1 条。
            try:
                self.reveal_details(page, numbers, note)
            except BatchAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                if note:
                    note(f"{self.label}：展开明细时出错（{type(exc).__name__}），继续解析", "warn")
            try:
                result = self.parse_batch(page, numbers)
            except Exception as exc:  # noqa: BLE001
                if note:
                    note(f"{self.label}：第 {pages} 页解析失败（{type(exc).__name__}）", "warn")
                break
            for no, evs in result.items():
                got.setdefault(no, []).extend(evs)

            if all(n in got for n in numbers):
                break
            head = tuple(sorted(result))
            if head and head in seen_heads:
                break                      # 这一页和之前某一页认出的单号完全一样
            if head:
                seen_heads.add(head)
            if not self.has_next_page(page):
                break

            signature = self._page_signature(page)
            if not self.goto_next_page(page):
                break
            # 等"页面真的换了"：正文长度或开头变了才算翻过去
            deadline = time.monotonic() + 12.0
            changed = False
            while time.monotonic() < deadline:
                if self._page_signature(page) != signature:
                    changed = True
                    break
                page.wait_for_timeout(400)
            if not changed:
                if note:
                    note(f"{self.label}：点了下一页但内容没变，停止翻页", "warn")
                break
        return {no: dedupe_events(evs) for no, evs in got.items()}

