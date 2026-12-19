# -*- coding: utf-8 -*-
"""GOFO Express（美国末端派送）。

站点是 Nuxt 单页应用：查询页 https://www.gofo.com/us/track ，结果由前端
POST https://www.gofo.com/us/cnee-api/consignee/track/query/page 后渲染，
所以只能"等结果容器出现"，不能只等 load 事件。

下面这些选择器是**用真实页面核对过**的（2026-11，经 Clash 代理实测）：
  - 输入框：整页只有一个，placeholder 是 "Enter your Tracking Number..."
  - 查询按钮：页面同时渲染了桌面和移动两份，其中一份 display:none，
    所以要点 div.track-btn 里那个 —— 基类 first_visible() 会挑"可见且可点"的
  - 结果表格：div.track-list
    （列：TRACKING NUMBER / WAYBILL NO / CURRENT STATUS / LAST EVENT）
  - 查不到时：表格里显示 "Data is Empty"，下面一行
    "N queries were submitted; all of 0 were successful, resulting in N failures."

万一改版导致解析不出轨迹，按这 4 步重新校准（30 秒）：
  1. 打开 https://www.gofo.com/us/track ，F12 -> Elements；
  2. 右键单号输入框 -> Copy selector，替换 input_selectors[0]；
  3. 查询按钮同理 -> submit_selectors[0]；
  4. 查一个真实单号，选中包住结果表格的那层 div（class 含 track-list），
     替换 result_selectors[0]（别选 body，会把页脚菜单一起读进来）。
"""
from __future__ import annotations

import random
import re
import time
from typing import List

from ..models import TrackEvent
from ..parsing import clip, dedupe_events
from .base import (BaseCarrier, BatchAborted, _split_stamp, first_visible,
                   normalize_number, safe_body_text)

# 卡片展开后的排版（实测）：状态单独一行，下一行是"城市, 州 + 时间"
_STATUS_RE = re.compile(
    r"(shipping\s+label\s+created|label\s+created|pre-?shipment|in\s+transit|"
    r"out\s+for\s+delivery|delivered|arrived\s+at|departed|picked\s+up|"
    r"processing|accepted|at\s+local\s+facility|delivery\s+exception|"
    r"forwarded|returned\s+to\s+sender|available\s+for\s+pickup|"
    r"面单|已揽收|运输中|派送中|已签收)",
    re.I,
)


def _fmt_time(raw: str, tz: str) -> str:
    """'2026-11-10T11:30:59.000-0800' + 'PT' -> '2026-11-10 11:30:59 PT'。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    head = raw[:19].replace("T", " ")
    tz = (tz or "").strip()
    return f"{head} {tz}" if tz else head


def _fmt_where(item: dict) -> str:
    """'Chino' + 'CA' -> 'Chino, CA'。"""
    city = (item.get("processCity") or item.get("processLocation") or "").strip()
    prov = (item.get("processProvince") or "").strip()
    if city and prov and prov.lower() not in city.lower():
        return f"{city}, {prov}"
    return city or prov


class GofoCarrier(BaseCarrier):
    key = "gofo"
    label = "GOFO Express"
    enabled = True

    mode = "form"
    entry_url = "https://www.gofo.com/us/track"

    # 查询接口。DOM 里只渲染摘要（详情是"收起"状态），所以优先读它的 JSON：
    # data.success[].trackEventList[] = {processDate, processContent, processCity, ...}
    json_url_part = "track/query/page"

    input_selectors = (
        'input[placeholder*="Tracking Number"]',
        'input[placeholder*="racking" i]',
        'input[placeholder*="单号"]',
        'form input[type="text"]',
        'input[type="text"]',
    )

    # 用户 F12 实测（2026-11-12）：
    #   <button type="button" class="... roll-button bg-[#FC4C02] ...">
    #     <span data-v-c8271650="">Track</span></button>
    # 普通 locator.click() 会被页面自己的浮层吃掉，必须真实鼠标轨迹点击。
    submit_selectors = (
        "button.roll-button",
        'button:has-text("Track")',
        "div.track-btn button:not(:has-text('Clear'))",
        "div.track-btn button",
        "button.track-btn",
        'button:text-is("TRACK")',
        'button[type="submit"]',
    )

    # 结果表格容器。从实测的那个开始，后面几个是给改版留的兜底。
    result_selectors = (
        "div.track-list",
        '[class*="track-list"]',
        '[class*="tracking-detail"]',
        '[class*="track-detail"]',
        '[class*="timeline"]',
    )

    not_found_texts = (
        "data is empty",
        "all of 0 were successful",
        "not found",
        "no record",
        "no tracking",
        "invalid",
        "暂无轨迹",
        "查询不到",
    )

    # 输入框不限长，接口一次回 100 条，实测 3 个单号一次贴进去能出 3 条结果；
    # 新版页面换成了多行 textarea（一行一个单号），两种都兼容。
    batch_limit = 100
    batch_input_selectors = (
        'textarea[placeholder*="Tracking Number" i]',
        'textarea[placeholder*="racking" i]',
        'textarea[placeholder*="单号"]',
        'input[placeholder*="Tracking Number"]',
        'input[placeholder*="racking" i]',
        'input[placeholder*="单号"]',
        'form input[type="text"]',
        'input[type="text"]',
    )

    # 一批 100 个单号时接口会分几次 XHR 回来，8 秒不够
    json_wait_seconds = 20.0

    # v20：GOFO 慢网时缺号只做一次"整批补查"，不再降级成一个个单查。
    # v19 的链路：4 秒没新增就收工 → 缺号 → 逐条单查（用户实测一大批能拖很久）。
    allow_single_fallback = False
    batch_quiet_seconds = 12.0

    # 结果列表默认是"收起"的：每个单号一行，只显示 CURRENT STATUS。
    # 右侧的 EXPAND 是一段 tailwind 画出来的箭头（class 里带 rotate-180），
    # 不点开的话，DOM 里根本看不到逐条轨迹。
    _EXPAND_TEXT = "EXPAND"

    # card_text_for 用：GOFO 卡片里一定带一个当前状态，靠这个词把
    # "只含单号的空壳 div" 排掉，避免抓到单号旁边那一圈按钮文字。
    card_status_words = (
        "shipping label created",
        "label created",
        "in transit",
        "out for delivery",
        "delivered",
        "arrived at",
        "departed",
        "picked up",
        "processing",
        "accepted",
        "at local facility",
        "delivery exception",
    )

    # 现场（m03958）：GOFO 会弹一块**巨大的黑色 Cookie 遮罩**，把输入框整块盖住，
    # 结果"填了单号却点不到查询"，整批没返回 → 被误判成需要逐条查。
    # 这块遮罩的文案是 "We Value Your Privacy"，按钮文案是 "ACCEPT COOKIES"。
    _COOKIE_WALL_TEXT = "We Value Your Privacy"
    _ACCEPT_TEXTS = ("ACCEPT COOKIES", "ACCEPT ALL", "ACCEPT", "I ACCEPT", "GOT IT")

    # 兜底：找不到按钮就把"半屏大"的那个祖先节点直接摘掉
    _COOKIE_WALL_JS = """() => {
        const KEY = 'We Value Your Privacy';
        const nodes = Array.from(document.querySelectorAll('div,section,aside,footer'));
        const hit = nodes.find(el => {
            const t = el.innerText || '';
            return t.includes(KEY) && t.length < 5000;
        });
        if (!hit) return '';
        let node = hit;
        for (let i = 0; i < 6 && node && node.parentElement; i++) {
            const r = node.getBoundingClientRect();
            if (r.width >= window.innerWidth * 0.5 && r.height >= 80) break;
            node = node.parentElement;
        }
        (node || hit).remove();
        document.documentElement.style.overflow = '';
        if (document.body) document.body.style.overflow = '';
        return 'removed';
    }"""

    def _wall_visible(self, page) -> bool:
        try:
            if page.get_by_text(self._COOKIE_WALL_TEXT, exact=False).count() > 0:
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            low = safe_body_text(page).lower()
        except Exception:  # noqa: BLE001
            return False
        return self._COOKIE_WALL_TEXT.lower() in low

    def clear_blockers(self, page) -> bool:
        """清掉 GOFO 的 Cookie 遮罩。清掉了返回 True，调用方会再点一次查询。"""
        if not self._wall_visible(page):
            return False
        self._note("GOFO：检测到 Cookie 遮罩（We Value Your Privacy），尝试清理…", "info")
        cleared = False

        # 1) 优先按文案点"ACCEPT COOKIES"
        for text in self._ACCEPT_TEXTS:
            try:
                loc = page.get_by_text(text, exact=False)
                count = min(loc.count(), 6)
            except Exception:  # noqa: BLE001
                continue
            for i in range(count):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    el.scroll_into_view_if_needed(timeout=800)
                    el.click(timeout=1500, force=True)
                    cleared = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            if cleared:
                break

        # 2) 点不到就直接把遮罩节点摘掉
        if not cleared:
            try:
                cleared = bool(page.evaluate(self._COOKIE_WALL_JS))
            except Exception:  # noqa: BLE001
                cleared = False

        if cleared:
            page.wait_for_timeout(600)
            if self._wall_visible(page):
                # 动画没结束/有两层，再来一次 JS
                try:
                    page.evaluate(self._COOKIE_WALL_JS)
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(400)
            self._note("GOFO：Cookie 遮罩已清掉，输入框可以操作了", "ok")
        else:
            self._note("GOFO：Cookie 遮罩还在（没找到 ACCEPT 按钮）", "warn")
        return cleared

    def _before_batch(self, page) -> None:
        self.clear_blockers(page)
        first_visible(page, self.batch_input_selectors, timeout_ms=8000)

    def find_submit(self, page, box):
        """挑"输入框旁边那个" TRACK。

        实测（2026-11-12）：整页有 7 个 `button.roll-button` —— 顶部导航一个
        TRACK、页脚一个 TRACK、联系表单两个、查询区一个。原来按选择器取第一个，
        正好命中顶部导航那个：点了不报错，但**根本不发查询请求**，
        于是整批"没返回"、错误退化成单查（用户 m04212 看到的就是这个）。
        所以这里按"离输入框最近的、文字是 Track 的按钮"来选。
        """
        try:
            ibox = box.bounding_box()
        except Exception:  # noqa: BLE001
            ibox = None
        if ibox:
            icx = ibox["x"] + ibox["width"] / 2
            icy = ibox["y"] + ibox["height"] / 2
            best = None
            best_disabled = None
            best_score = None
            for sel in ("button.roll-button", 'button:has-text("Track")',
                        "div.track-btn button:not(:has-text('Clear'))",
                        'button[type="submit"]'):
                try:
                    loc = page.locator(sel)
                    count = loc.count()
                except Exception:  # noqa: BLE001
                    continue
                for i in range(min(count, 12)):
                    el = loc.nth(i)
                    try:
                        if not el.is_visible():
                            continue
                        text = (el.inner_text() or "").strip().lower()
                        if text not in ("track", "track ＞", "查询"):
                            continue
                        disabled = el.is_disabled() or (
                            (el.get_attribute("aria-disabled") or "").lower() == "true"
                        )
                        bb = el.bounding_box()
                        if not bb:
                            continue
                        cx = bb["x"] + bb["width"] / 2
                        cy = bb["y"] + bb["height"] / 2
                        score = abs(cx - icx) + abs(cy - icy) * 1.5
                        # 可用按钮优先；全都 disabled 时也留一个候选，交给
                        # _wait_track_enabled() 去等它变可用。
                        if disabled:
                            if best_disabled is None:
                                best_disabled = el
                            continue
                        if best_score is None or score < best_score:
                            best, best_score = el, score
                    except Exception:  # noqa: BLE001
                        continue
            if best is not None:
                return best
            if best_disabled is not None:
                return best_disabled
        return first_visible(page, self.submit_selectors, timeout_ms=6000)

    def settle_batch(self, page, box, numbers) -> None:
        """批量填完后的关键等待（v10，用户 m04436 实测出来的）。

        GOFO 会把几十个单号渲染成标签（Tag），这期间查询按钮可能是
        disabled / aria-disabled="true" 的：程序填完立刻点，前端还没流转完，
        点什么都没反应 —— 单查时只有一个号码、渲染快，所以"单查能点通、
        批量点不通"。
        """
        page.wait_for_timeout(2500)          # 等标签渲染完
        try:
            page.keyboard.press("Tab")        # 让输入框失焦，触发前端状态更新
        except Exception:  # noqa: BLE001
            pass
        try:
            box.blur()
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(300)
        self._wait_track_enabled(page, box, timeout_ms=8000)

    def _wait_track_enabled(self, page, box, timeout_ms: int = 8000):
        """等"输入框旁边那个 Track"从 disabled 变可用。"""
        deadline = time.monotonic() + timeout_ms / 1000.0
        noted = False
        while time.monotonic() < deadline:
            btn = self.find_submit(page, box)
            if btn is not None:
                try:
                    aria = (btn.get_attribute("aria-disabled") or "").lower() == "true"
                    if btn.is_enabled() and not aria:
                        return btn
                    if not noted:
                        noted = True
                        self._note("GOFO：查询按钮还是禁用的（标签还在渲染），等它变可用…", "info")
                except Exception:  # noqa: BLE001
                    pass
            page.wait_for_timeout(300)
        return self.find_submit(page, box)

    def _submitted(self, page, numbers, timeout_ms: int = 10000) -> bool:
        """判断"页面真的接单了"。

        不能看正文里有没有单号：GOFO 的输入框会把已输入的号码渲染成标签，
        正文里一直有这些号码 —— 基类那套 `numbers 出现在正文里就算提交成功`
        在这里必然误判（实测：点了顶部导航的 TRACK，正文里照样有单号，
        但一个网络请求都没发出去）。
        真正可靠的信号：查询接口有响应、结果表格出现了、或页面弹出
        "N queries were submitted / Data is Empty"。
        """
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            try:
                if self._json_payloads or self.has_result(page):
                    return True
                body = safe_body_text(page).lower()
                if "queries were submitted" in body or "data is empty" in body:
                    return True
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(300)
        return False

    def submit_batch(self, page, box, numbers) -> None:
        """GOFO 点查询：真实鼠标轨迹 → force 点击 → JS 原生 click()。

        现场反馈（m04212）：按钮明明在（用户手点立刻出结果），Playwright 的
        普通点击却被页面拦下来，随后整批被判"没提交"，错误退化成逐条单查。
        所以这里自己排三级，**每级都验证页面真的接单了**才收工；三级都失败
        才抛错（抛错后引擎会清障重试一次，仍不行才转人工，不会直接降级）。
        """
        self.clear_blockers(page)
        # v16：用户 m05470 给的最终结构 ——
        #   <div class="flex justify-end track-btn px-6">
        #     <button>Clear</button><button class="roll-button"><span>Track</span></button>
        #   </div>
        # 第一招：结构锁定 + 强制点击。现场证明这是最稳的一招。
        try:
            loc = page.locator('div.track-btn button:has-text("Track")').last
            if loc.count():
                loc.click(force=True, timeout=4000)
                if self._submitted(page, numbers, timeout_ms=15000):
                    self._note("GOFO：用 div.track-btn 里的 Track（force 点击）提交成功", "ok")
                    page.wait_for_timeout(random.randint(600, 1200))
                    return
                self._note("GOFO：div.track-btn 的 Track 点了但没结果，改用 JS 点它的最后一个按钮…", "warn")
        except Exception as exc:  # noqa: BLE001
            self._note(f"GOFO：div.track-btn 强点没成功（{clip(str(exc), 70)}）", "warn")

        # 第二招：直接取 div.track-btn 下最后一个 button，原生 click()
        # （Clear 在前、Track 在后，所以最后一个就是查询按钮）
        try:
            n = page.evaluate("""() => {
                const wrap = document.querySelector('div.track-btn');
                if (!wrap) return 0;
                const btns = wrap.querySelectorAll('button');
                if (!btns.length) return 0;
                btns[btns.length - 1].click();
                return btns.length;
            }""")
        except Exception:  # noqa: BLE001
            n = 0
        if n:
            self._note(f"GOFO：JS 点了 div.track-btn 的最后一个按钮（共 {n} 个）…", "info")
            if self._submitted(page, numbers, timeout_ms=15000):
                self._note("GOFO：JS 原生 click() 提交成功，结果回来了", "ok")
                page.wait_for_timeout(random.randint(600, 1200))
                return

        btn = self.find_submit(page, box)
        if btn is not None:
            try:
                aria = (btn.get_attribute("aria-disabled") or "").lower() == "true"
                if btn.is_disabled() or aria:
                    self._note("GOFO：查询按钮还是禁用状态，等它可用…", "warn")
                    btn = self._wait_track_enabled(page, box, timeout_ms=8000) or btn
            except Exception:  # noqa: BLE001
                pass
        if btn is None:
            box.press("Enter")
            if self._submitted(page, numbers, timeout_ms=10000):
                return
            raise LookupError("GOFO：页面上找不到查询按钮（可能改版或被浮层挡住）")

        # v15：先来一记"结构无关"的 JS 强点 —— 批量数量变化时 DOM/class 会变，
        # 按"文字是 TRACK、在输入框下方"直接 dispatchEvent，最不容易被结构骗。
        try:
            n = page.evaluate(self._JS_TRACK_JS, self.input_selectors[0])
        except Exception:  # noqa: BLE001
            n = 0
        if n:
            self._note(f"GOFO：JS 找到 {n} 个 Track，先派发原生 click 事件…", "info")
            if self._submitted(page, numbers, timeout_ms=15000):
                self._note("GOFO：JS 原生事件触发成功，结果回来了", "ok")
                page.wait_for_timeout(random.randint(600, 1200))
                return
            self._note("GOFO：JS 事件点了但没结果，继续用鼠标点…", "warn")

        plans = (
            ("真实鼠标轨迹", lambda: self._mouse_click(page, btn)),
            ("force 点击", lambda: btn.click(force=True, timeout=3000) or True),
            ("JS 原生 click()",
             lambda: btn.evaluate("el => { (el.closest('button') || el).click(); return true; }")),
        )
        for i, (name, action) in enumerate(plans):
            try:
                if not action():
                    continue
            except Exception as exc:  # noqa: BLE001
                self._note(f"GOFO：{name}没成功（{clip(str(exc), 70)}）", "warn")
                continue
            self._note(f"GOFO：用「{name}」点了查询，等结果…", "info")
            # 第一级多等一会儿（接口慢），后面几级给 8 秒
            wait_ms = 15000 if i == 0 else 8000
            if self._submitted(page, numbers, timeout_ms=wait_ms):
                self._note("GOFO：查询已提交，结果回来了", "ok")
                page.wait_for_timeout(random.randint(600, 1200))
                return
            self._note(f"GOFO：{name}点了但页面没反应，换下一种点法", "warn")

        # 最后再试一次回车（有的版本按钮是 submit，回车能走表单）
        box.press("Enter")
        if self._submitted(page, numbers, timeout_ms=8000):
            self._note("GOFO：回车触发了查询", "ok")
            return
        self._save_failure_shot(page, "error_gofo")
        raise LookupError(
            "GOFO：三种点击方式都试过了，页面还是没反应（按钮可能被浮层盖住）。"
            "已截图 error_gofo.png；把遮罩层或按钮外围元素的 HTML 发我，我直接锁定它"
        )

    def _batch_records_ready(self, numbers) -> bool:
        """接口 JSON 已经把这批单号**全部**拿到才不用点 EXPAND。

        少于全部时要展开：没返回的那几个可能是"接口没带轨迹、DOM 里才有"，
        展开后还可以用卡片文本兜底，不能白白丢掉。
        """
        try:
            return len(self.batch_records(numbers)) >= len(numbers)
        except Exception:  # noqa: BLE001
            return False

    def reveal_details(self, page, numbers, note=None) -> None:
        """把结果列表里所有的 EXPAND 都点开。

        接口 JSON（trackEventList）其实已经带全了轨迹，所以 JSON 已经拿到
        过半单号时就不点 —— 点 100 次每行要 0.2 秒，纯属浪费时间。
        只有 JSON 没回来（改版/被拦）时才退回 DOM 展开 + 正文解析。
        """
        if self._batch_records_ready(numbers):
            return

        total = 0
        for _ in range(3):
            clicked = 0
            buttons = page.get_by_text(self._EXPAND_TEXT, exact=True)
            count = min(buttons.count(), 150)
            for i in range(count):
                el = buttons.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    el.scroll_into_view_if_needed(timeout=800)
                    el.click(timeout=1000, force=True)
                    clicked += 1
                except Exception:  # noqa: BLE001
                    # React 的点击监听挂在父节点上，用原生 click 冒泡过去
                    try:
                        el.evaluate(
                            "e => { const t = e.closest('button') || e.parentElement; (t || e).click(); }"
                        )
                        clicked += 1
                    except Exception:  # noqa: BLE001
                        continue
                page.wait_for_timeout(random.randint(150, 300))
            total += clicked
            page.wait_for_timeout(random.randint(800, 1400))
            if clicked == 0:
                # 有的版本不显示 EXPAND 字样，只有那段 rotate-180 的箭头
                arrows = page.locator('span[class*="rotate-180"]')
                arrow_count = min(arrows.count(), 150)
                for i in range(arrow_count):
                    el = arrows.nth(i)
                    try:
                        if el.is_visible():
                            el.click(timeout=800, force=True)
                            clicked += 1
                    except Exception:  # noqa: BLE001
                        continue
                total += clicked
                page.wait_for_timeout(random.randint(600, 1000))
                if clicked == 0:
                    break

        if note:
            level = "info" if total else "warn"
            note(f"GOFO：展开了 {total} 条轨迹详情", level)

    def parse_block(self, block: str) -> List[TrackEvent]:
        """按 GOFO 卡片的真实排版解析：状态一行，地点 + 时间在下一行。

        不能用基类的通用配对：基类会把"Rincon, GA 2026-11-11 06:35:50 ET"
        这一行本身当成一条状态，于是"Out for Delivery"和地点被拆成两条，
        判重时就会把只有面单的单号判成在途/失败。这里只认状态词，
        紧跟其后的"地点 + 时间"行归到上一条的 time/detail。
        """
        lines = [ln.strip() for ln in (block or "").splitlines() if ln.strip()]
        events: List[TrackEvent] = []
        i = 0
        while i < len(lines):
            line = lines[i]
            hit = _split_stamp(line)
            if _STATUS_RE.search(line):
                stamp = ""
                status = line
                if hit:
                    stamp, rest = hit
                    status = (rest or line).strip()
                detail = ""
                if i + 1 < len(lines):
                    nxt = _split_stamp(lines[i + 1])
                    if nxt:
                        stamp = stamp or nxt[0]
                        detail = (nxt[1] or "")[:160]
                        i += 1
                events.append(
                    TrackEvent(time=stamp, status=status[:200], detail=detail)
                )
            elif hit and events and not events[-1].time:
                # 纯"地点 + 时间"行：回填给上一条
                events[-1].time = hit[0]
                if hit[1] and not events[-1].detail:
                    events[-1].detail = hit[1][:160]
            i += 1
        # 卡片顶部还有一行"CURRENT STATUS"摘要（没有时间），它和第一条明细
        # 往往是同一句话；留着会让"只有面单"的单号变成 2 条轨迹。
        if len(events) > 1 and not events[0].time:
            events.pop(0)
        return dedupe_events(events)

    def parse_batch(self, page, numbers):
        """接口优先；接口漏掉的单号用"展开后的卡片文本"兜底。

        只补 JSON 里没有的单号，JSON 已经有轨迹的绝不再用正文覆盖 ——
        GOFO 页脚（"…resulting in 1 failures"）里会带坏单号，正文很容易配错。
        """
        out = self.batch_records(numbers)
        missing = [n for n in numbers if n not in out]
        if not missing:
            return out
        for no in missing:
            try:
                text = self.card_text_for(page, no, numbers)
            except Exception:  # noqa: BLE001
                text = ""
            if not text:
                continue
            events = self.parse_block(text)
            if events:
                out[no] = events
        return out

    def batch_records(self, numbers) -> dict:
        """批量：直接用接口里的 waybillNo 配对，错位风险为零。

        实测 GOFO 的输入框是 <input>，虽然 value 里的换行会被前端吃掉，
        但提交时前端仍会按换行拆成多个单号，接口 data.success[] 里逐个返回。
        """
        from ..parsing import clip, dedupe_events

        want = {normalize_number(n): n for n in numbers}
        out: dict = {}
        for payload in reversed(self._json_payloads):
            rows = ((payload or {}).get("data") or {}).get("success") or []
            for row in rows:
                no = row.get("waybillNo") or row.get("trackingNumber") or row.get("no") or ""
                key = normalize_number(no)
                original = want.get(key)
                if not original:
                    continue
                events: List[TrackEvent] = []
                for item in row.get("trackEventList") or []:
                    status = (item.get("processContent") or "").strip()
                    if not status:
                        continue
                    events.append(
                        TrackEvent(
                            time=_fmt_time(
                                item.get("processDate"),
                                item.get("processTimeZoneMapping"),
                            ),
                            status=status[:200],
                            detail=_fmt_where(item),
                        )
                    )
                if events:
                    out.setdefault(original, []).extend(events)
        return {no: dedupe_events(evs) for no, evs in out.items()}

    def collect_batch(self, page, numbers, note=None, max_pages: int = 20, should_stop=None):
        """v20：缺号只做"整批补查一次"（批量提交，不是逐条单查）。

        v19 慢网时 GOFO 一批只回一半 → 剩下的进入逐条单查，用户看到的是
        "一个单号一个单号地查"，一批拖很久。这里先把缺号再整批提交一次；
        还有缺的就交回引擎按 allow_single_fallback=False 记失败跳过。
        """
        got = super().collect_batch(page, numbers, note=note, max_pages=max_pages,
                                    should_stop=should_stop)
        missing = [n for n in numbers if n not in got]
        if missing and len(missing) < len(numbers) and len(missing) <= self.batch_limit:
            if note:
                note(f"GOFO：第一轮认出 {len(got)}/{len(numbers)}，"
                     f"剩下 {len(missing)} 个整批补查一次…", "warn")
            try:
                self.open_batch(page, missing)
                part = super().collect_batch(page, missing, note=note, max_pages=6,
                                             should_stop=should_stop)
                for k, v in part.items():
                    got.setdefault(k, v)
            except BatchAborted:
                raise
            except Exception as exc:  # noqa: BLE001
                if note:
                    note(f"GOFO：补查 {len(missing)} 个失败（{type(exc).__name__}），"
                         f"按没查到处理", "warn")
        return got

    def parse_records(self) -> List[TrackEvent]:
        """从查询接口的 JSON 里取轨迹（比读 DOM 稳，详情不会被"收起"挡住）。"""
        for payload in reversed(self._json_payloads):
            rows = ((payload or {}).get("data") or {}).get("success") or []
            events: List[TrackEvent] = []
            for row in rows:
                for item in row.get("trackEventList") or []:
                    status = (item.get("processContent") or "").strip()
                    if not status:
                        continue
                    events.append(
                        TrackEvent(
                            time=_fmt_time(
                                item.get("processDate"),
                                item.get("processTimeZoneMapping"),
                            ),
                            status=status[:200],
                            detail=_fmt_where(item),
                        )
                    )
            if events:
                return dedupe_events(events)
        return []
