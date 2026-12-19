# -*- coding: utf-8 -*-
"""UPS（ups.com）。

2026-11 现场记录（**尚未用真实单号校验**，选择器是候选集）：
  - 查询页：https://www.ups.com/track?loc=en_US （用户提供的地址）
  - 美国节点 IP 一般不用登录；可能弹人机验证（滑块/图片），引擎会挂起等你手动过。
  - 一批最多贴 25 个单号，结果每页 5 条 —— 所以必须翻页。翻页逻辑在
    BaseCarrier.collect_batch()：按"这一页认出的单号集合有没有变"判断，
    不数页码，点不动就停。

第一次实跑如果日志说"找不到批量输入框"，按下面 3 步校准（30 秒）：
  1. 打开 https://www.ups.com/track?loc=en_US ，F12 -> Elements；
  2. 右键单号输入框 -> Copy selector，放到 batch_input_selectors[0]；
  3. 查一批单号，选中包住结果的容器 -> 替换 result_selectors[0]，
     把 `Next`/翻页按钮的 selector 放到 next_page_selectors[0]。
"""
from __future__ import annotations

import random
import time
from typing import List

from playwright.sync_api import Page

from ..parsing import MAX_DETAIL, MAX_EVENTS, clip, dedupe_events, find_timestamp, strip_timestamp
from ..models import TrackEvent
from .base import (BaseCarrier, BatchAborted, first_visible, normalize_number,
                   safe_body_text)

_RESULT_WORDS = (
    "delivered",
    "in transit",
    "out for delivery",
    "on the way",
    "arrived at",
    "departed from",
    "picked up",
    "label created",
    "shipper created a label",
    "not found",
    "no tracking information",
    "invalid tracking number",
)


class UpsCarrier(BaseCarrier):
    key = "ups"
    label = "UPS"
    enabled = True

    # v19：UPS 绝不降级成单查。
    # 批量失败 → 二次组包（collect_batch 里 4 个一组）→ 仍然没返回的单号直接记失败跳过。
    # 它的单查页（时间轴 #shipProg_View）和批量页结构完全不同，一旦降级会逐条开页
    # 磨十几分钟，而且解析出来只有 1 条轨迹、数据不准 —— 用户明确要求宁缺毋滥。
    allow_single_fallback = False

    mode = "form"
    entry_url = "https://www.ups.com/track?loc=en_US"

    # 用户提供的真实 HTML（m03958）：
    #   <textarea id="stApp_trackingNumber" name="tracking_widget_input"
    #             placeholder="Enter up to 25 tracking numbers, one per line.">
    input_selectors = (
        "#stApp_trackingNumber",
        'textarea[name="tracking_widget_input"]',
        'textarea[id*="trackingNumber" i]',
        'input[id*="trackingNumber" i]',
        'input[placeholder*="tracking" i]',
    )
    # UPS 的"批量"是一块 textarea；找不到就退回单号输入框（换行分隔也能用）
    batch_input_selectors = (
        "#stApp_trackingNumber",
        'textarea[name="tracking_widget_input"]',
        'textarea[placeholder*="one per line" i]',
        'textarea[placeholder*="25 tracking" i]',
        'textarea[id*="tracking" i]',
    )

    submit_selectors = (
        'button#st-button_1',
        'button[aria-label*="Track" i]',
        'button[id*="track"]',
        'button[type="submit"]',
        'input[type="submit"]',
        'button:has-text("Track")',
        'button:has-text("Update")',
        'a[role="button"]:has-text("Track")',
        '[class*="track"] button',
    )

    result_selectors = (
        "#st-information-holder",
        "#stApp_titleSummary",
        "[class*=tracking-detail]",
        "[class*=track-result]",
        "[class*=ups-track]",
    )

    not_found_texts = (
        "not found",
        "no tracking information",
        "invalid tracking number",
        "we could not find",
        "please check the number",
        "unable to locate",
    )

    # 一次 25 个，结果每页 5 条
    batch_limit = 25
    # v20：15 秒对慢网太紧，结果没齐就当成"缺号"去二次组包，一组一组地重来，
    # 看着就像在逐条查。放宽到 25 秒，并且"等齐或静默 8 秒"才收工（wait_for_batch）。
    WAIT_MS = 25000
    batch_quiet_seconds = 8.0
    _TRACK_CTA = "#stApp_btnTrack"
    _BODY_STATUS_WORDS = tuple(normalize_number(w) for w in _RESULT_WORDS if len(w) > 5)
    _batch_numbers = ()

    # UPS 的 Track 是 Angular 按钮（<button><span class="btnText btn-label-left">Track</span></button>），
    # 直接被 cookie 浮层盖住时 click 会一直等到超时；回车在 Angular 表单上也不一定触发。
    # 所以走 submit_batch() 里的多级兜底：文本定位 → 外层 button → 坐标点击 → JS click()。
    submit_by_enter_first = False

    _COOKIE_SELECTORS = (
        "#onetrust-accept-btn-handler",
        "button#onetrust-accept-btn-handler",
        'button:has-text("Accept All")',
        'button:has-text("Accept all")',
        'button:has-text("I Accept")',
        "#onetrust-close-btn-container button",
        'button[aria-label="Close"]',
    )

    # 翻页按钮：UPS 的结果分页在列表底部
    next_page_selectors = (
        'button[aria-label*="next" i]',
        'a[aria-label*="next" i]',
        'button:has-text("Next")',
        'a:has-text("Next")',
        'button:has-text("下一页")',
        '[class*="pagination"] [class*="next"]',
        '[class*="pager"] button:last-child',
    )

    # 现场实测（2026-11）：UPS 首页右下角会弹 OneTrust 的 Cookie 浮层
    # （标题 "This website uses cookies and analytics technologies"），
    # 它正好盖住输入框左边的区域。不主动点掉的话，Playwright 的 click 会
    # 一直等到超时，于是被误判成"找不到输入框"并弹人工验证黄条。
    _OVERLAY_SELECTORS = (
        "#onetrust-banner-sdk",
        "#onetrust-consent-sdk",
        ".onetrust-pc-dark-filter",
        '[class*="cookie-banner" i]',
        '[id*="cookie" i][class*="banner" i]',
    )

    _OVERLAY_JS = """() => {
        const accept = document.querySelector('#onetrust-accept-btn-handler');
        if (accept) { accept.click(); return 'accept'; }
        const close = document.querySelector(
            '#onetrust-close-btn-container button, button[aria-label="Close"], ' +
            'button[aria-label*="close" i], [class*="onetrust"] button[aria-label*="close" i]'
        );
        if (close) { close.click(); return 'close'; }
        document.querySelectorAll(
            '#onetrust-consent-sdk, #onetrust-banner-sdk, .onetrust-pc-dark-filter, [class*="cookie-banner" i]'
        ).forEach((el) => el.remove());
        // 弹窗打开时常把滚动锁死，一并恢复
        document.documentElement.style.overflow = '';
        if (document.body) document.body.style.overflow = '';
        return 'removed';
    }"""

    def _clear_overlays(self, page: Page) -> bool:
        """清理 Cookie 弹窗；清不掉也别抛异常，fill/Enter 大多还能用。

        返回 True 表示确实清掉了东西（调用方会因此重试一次点击）。
        """
        found = False
        for sel in self._OVERLAY_SELECTORS:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    found = True
                    break
            except Exception:  # noqa: BLE001
                continue
        if found:
            self._note("找到 Cookie 弹窗，尝试清理…", "info")

        # 两轮：OneTrust 有时先弹"同意"，点掉后才露出"关闭"
        for _ in range(2):
            for sel in self._COOKIE_SELECTORS + (
                "#onetrust-close-btn-container button",
                'button[aria-label*="close" i]',
                '[class*="onetrust"] button[aria-label*="close" i]',
            ):
                try:
                    loc = page.locator(sel).first
                    if loc.count() and loc.is_visible():
                        loc.click(timeout=1500)
                        page.wait_for_timeout(350)
                        self._note("UPS：已点掉 Cookie 弹窗", "info")
                        found = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            else:
                continue
            break
        if found:
            # 浮层是动画收起的，等一下再找输入框
            page.wait_for_timeout(500)
        try:
            page.evaluate(self._OVERLAY_JS)
        except Exception:  # noqa: BLE001
            pass
        if found:
            page.wait_for_timeout(300)
        return found

    # v16（恢复后补回）：页面一加载就挂死循环定时器，Location 弹窗冒头 500ms 内删掉。
    # 注意 add_init_script 的字符串是"直接执行的脚本"，不能写成箭头函数表达式
    # （那样只会定义一个函数、永远不会调用），所以这里用自执行函数包起来。
    _LOCATOR_GUARD_JS = """
    (() => {
      if (window.__upsLocatorGuard) return;
      window.__upsLocatorGuard = true;
      setInterval(() => {
        try {
          const m = document.querySelector('#ups-locator-modal');
          if (m) {
            m.remove();
            document.querySelectorAll('.modal-backdrop').forEach(el => el.remove());
            if (document.body) document.body.classList.remove('modal-open');
            document.documentElement.style.overflow = '';
            if (document.body) document.body.style.overflow = '';
          }
        } catch (e) {}
      }, 500);
    })();
    """

    # v11：没有关闭按钮时，直接把这个抽屉从 DOM 里删掉（连同 Bootstrap 遮罩与滚动锁）。
    _LOCATOR_REMOVE_JS = """() => {
        const m = document.querySelector('#ups-locator-modal');
        if (m) m.remove();
        document.querySelectorAll('.modal-backdrop').forEach((el) => el.remove());
        if (document.body) document.body.classList.remove('modal-open');
        document.documentElement.style.overflow = '';
        if (document.body) document.body.style.overflow = '';
    }"""

    def _clear_location_drawer(self, page: Page) -> bool:
        """清掉「Find a UPS Location」抽屉：先点它自己的关闭按钮，关不掉就 JS 硬删。"""
        try:
            if page.locator("#ups-locator-modal").count() == 0:
                return False
        except Exception:  # noqa: BLE001
            return False
        self._note("UPS：找到 Find a UPS Location 弹窗（#ups-locator-modal），尝试清理…", "info")
        cleared = False
        try:
            close = page.locator("#ups-flyout-close-button").first
            if close.count() and close.is_visible():
                close.click(timeout=1500)
                page.wait_for_timeout(300)
                self._note("UPS：点 #ups-flyout-close-button 关掉了弹窗", "info")
                cleared = True
        except Exception:  # noqa: BLE001
            pass
        try:
            if page.locator("#ups-locator-modal").count() > 0:
                page.evaluate(self._LOCATOR_REMOVE_JS)
                page.wait_for_timeout(200)
                self._note("UPS：已把 #ups-locator-modal 从 DOM 里删掉（含 modal-open / 遮罩）", "info")
                cleared = True
        except Exception:  # noqa: BLE001
            pass
        return cleared

    def clear_blockers(self, page: Page) -> bool:
        drawer = self._clear_location_drawer(page)
        overlay = self._clear_overlays(page)
        return drawer or overlay

    def _install_locator_guard(self, page: Page) -> None:
        """在每个新文档里挂上"弹窗冒头就删"的定时器（v16）。"""
        try:
            page.add_init_script(script=self._LOCATOR_GUARD_JS)
        except Exception:  # noqa: BLE001
            pass

    def open(self, page: Page, tracking_no: str) -> None:
        """单号查询：先清弹窗，再找输入框；第一次没找到就等 2 秒重试一次。"""
        self._watch_json(page)
        self._install_locator_guard(page)
        self._goto_checked(page, self.entry_url)
        self._clear_overlays(page)

        box = first_visible(page, self.input_selectors, timeout_ms=6000)
        if box is None:
            # 别急着弹人工：弹窗常常是"先渲染、后收起"，再给它一次机会
            self._note("UPS：暂时没看到单号输入框，清理弹窗后再试一次…", "warn")
            page.wait_for_timeout(2000)
            self._clear_overlays(page)
            box = first_visible(page, self.input_selectors, timeout_ms=8000)
        if box is None:
            raise LookupError(
                "UPS：没找到单号输入框（Cookie 弹窗可能没清掉，或页面改版）"
            )
        # 走批量那条路（一行一个单号），提交/跳转/清弹窗重试的逻辑与批量完全一致
        self.fill_batch(page, [tracking_no])

    def _before_batch(self, page: Page) -> None:
        """批量：进查询页第一件事就是清 Cookie 弹窗，再等 textarea 出现。"""
        self.clear_blockers(page)
        if first_visible(page, self.batch_input_selectors, timeout_ms=8000) is None:
            self._note("UPS：还没看到批量输入框，清理弹窗后再等一次…", "warn")
            page.wait_for_timeout(1500)
            self._clear_overlays(page)

    # ------------------------------------------------------------------ 提交
    # ---------------------------------------------------------------- 批量（v12–v19）
    def open_batch(self, page: Page, numbers) -> None:
        """每批都从干净的查询页开始：goto 重载 → 清弹窗 → 找输入框 → 贴单号。"""
        self._note(f"UPS：重新打开查询页，准备提交 {len(numbers)} 个单号")
        self._install_locator_guard(page)
        self._watch_json(page)
        self._goto_checked(page, self.entry_url)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=self.WAIT_MS)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(500)
        self._clear_overlays(page)
        box = first_visible(page, self.batch_input_selectors, timeout_ms=self.WAIT_MS)
        if box is None:
            if self.clear_blockers(page):
                page.wait_for_timeout(1500)
                box = first_visible(page, self.batch_input_selectors, timeout_ms=6000)
        if box is None:
            raise LookupError("UPS：刷新后没找到批量输入框（可能被弹窗挡住，或页面改版）")
        # 这里是 v14.1 踩过的坑：open_batch 只 goto 不填，结果"一个单号都没输就等 15 秒"。
        self.fill_batch(page, numbers)

    def settle_batch(self, page: Page, box, numbers) -> None:
        """输入框里别留空行 / 结尾换行（UPS 会数成第 26 行，红字拒绝查询）。"""
        page.wait_for_timeout(random.randint(700, 1300))
        self._tidy_textarea(page, box, numbers)

    def _tidy_textarea(self, page: Page, box, numbers) -> None:
        try:
            raw = box.input_value(timeout=2000) or ""
        except Exception:  # noqa: BLE001
            return
        wanted = {normalize_number(n) for n in numbers}
        lines = [ln.strip() for ln in raw.replace("\r", "\n").split("\n")]
        # numbers 为空时（测试里手动调 settle_batch）只做"去空行/去结尾换行"，
        # 不乱删内容；传了单号才顺便把不属于这一批的旧行清掉。
        kept = [ln for ln in lines if ln and (not wanted or normalize_number(ln) in wanted)]
        payload = "\n".join(kept)
        if not kept or payload == raw.strip():
            return
        try:
            box.fill(payload)
            self._note(f"UPS：清掉了输入框里的空行 / 结尾换行（现在 {len(kept)} 行）")
        except Exception:  # noqa: BLE001
            pass

    def submit_batch(self, page: Page, box, numbers) -> None:
        """点 Track：事件链 → 坐标点击 → JS → DOM → 回车，五级降级（v17）。"""
        self._batch_numbers = tuple(numbers)
        self.clear_blockers(page)
        page.wait_for_timeout(250)
        name = self._fire_track(page, box)
        if not name and self.clear_blockers(page):
            name = self._fire_track(page, box)
        if not name:
            path = self._save_failure_shot(page, "error_ups")
            raise LookupError(
                f"UPS：几种方式都没点动 Track 按钮（页面可能改版）"
                + (f"，已截图：{path}" if path else "")
            )
        self._note(f"UPS：用「{name}」点了 Track，等结果（最多 {self.WAIT_MS // 1000} 秒）…")
        self._guard_locator_popup(page, box)
        ok = False
        try:
            ok = self.wait_for_batch(page, numbers, timeout_ms=self.WAIT_MS)
        except BatchAborted:
            raise
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            self._note("UPS：结果回来了一部分，先收下（没出来的会换新页面二次组包）")
        else:
            self._note(f"UPS：{self.WAIT_MS // 1000} 秒内一个单号都没出来，换新页面二次组包…", "warn")

    def _nums(self):
        return list(getattr(self, "_batch_numbers", ()))

    def _fire_track(self, page: Page, box=None) -> str:
        """返回"哪一级点中的"，全失败返回空串。"""
        nums = self._nums()
        steps = (
            ("完整鼠标事件链 → #stApp_btnTrack button",
             lambda: page.evaluate(self._TRACK_EVENT_CHAIN_JS)),
            ("坐标物理点击 #stApp_btnTrack button",
             lambda: self._phys_click(page, "#stApp_btnTrack button")),
            ("JS 点击外层 ups-cta#stApp_btnTrack",
             lambda: self._js_click_cta(page)),
            ("DOM 点击 #stApp_btnTrack button",
             lambda: self._click_selector(page, "#stApp_btnTrack button")),
        )
        clicked = ""
        for name, fn in steps:
            try:
                did = fn()
            except Exception:  # noqa: BLE001
                continue
            if did is False:
                continue
            clicked = name
            if not nums or self._submitted(page, nums, timeout_ms=4000):
                return name
        # 按钮存在、某一级确实发出去了（只是结果还没渲染，慢网时常见）：
        # 返回这级名字，让 submit_batch 去 wait_for_batch 等，不再盲按回车。
        # 找不到任何 Track 按钮时返回空串，由 submit_batch 截图并抛 LookupError。
        return clicked

    def _locator_open(self, page: Page) -> bool:
        try:
            loc = page.locator("#ups-locator-modal")
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def _guard_locator_popup(self, page: Page, box, wait_ms: int = 2000) -> None:
        """提交后 2 秒盯一眼：Location 弹窗冒头就关掉、重新提交一次。"""
        try:
            page.wait_for_timeout(wait_ms)
        except Exception:  # noqa: BLE001
            return
        if not self._locator_open(page):
            return
        self.clear_blockers(page)
        page.wait_for_timeout(300)
        name = self._fire_track(page, box)
        if name:
            self._note(f"UPS：Location 弹窗又冒出来了，关掉后用「{name}」重新提交", "warn")

    def _has_track_button(self, page: Page) -> bool:
        try:
            return page.locator("#stApp_btnTrack").count() > 0
        except Exception:  # noqa: BLE001
            return False

    def _phys_click(self, page: Page, selector: str) -> bool:
        loc = page.locator(selector).first
        box = loc.bounding_box(timeout=2000)
        if not box:
            return False
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
        page.mouse.move(x - 40, y - 24, steps=8)
        page.wait_for_timeout(120)
        page.mouse.move(x, y, steps=6)
        page.mouse.click(x, y)
        return True

    def _js_click_cta(self, page: Page) -> bool:
        return bool(page.evaluate("""() => {
            const cta = document.querySelector('#stApp_btnTrack');
            if (!cta) return false;
            (cta.querySelector('button') || cta).click();
            return true;
        }"""))

    def _click_selector(self, page: Page, selector: str) -> bool:
        loc = page.locator(selector).first
        if not loc.count():
            return False
        loc.click(timeout=3000)
        return True

    _TRACK_EVENT_CHAIN_JS = """() => {
      const cta = document.querySelector('#stApp_btnTrack');
      if (!cta) return false;
      const btn = cta.querySelector('button') || cta;
      const r = btn.getBoundingClientRect();
      const opts = {bubbles: true, cancelable: true, view: window,
                    clientX: r.left + r.width / 2, clientY: r.top + r.height / 2,
                    button: 0};
      for (const t of ['pointerover', 'pointerenter', 'pointerdown', 'mousedown',
                       'pointerup', 'mouseup', 'click']) {
        try {
          const ev = (t.startsWith('pointer') && window.PointerEvent)
            ? new PointerEvent(t, Object.assign({pointerId: 1, pointerType: 'mouse',
                                                 isPrimary: true}, opts))
            : new MouseEvent(t, opts);
          btn.dispatchEvent(ev);
        } catch (e) {}
      }
      try { cta.dispatchEvent(new MouseEvent('click', opts)); } catch (e) {}
      return true;
    }"""

    def wait_for_batch(self, page: Page, numbers, timeout_ms=None, should_stop=None) -> bool:
        """v20：等这一批"到齐"再走，而不是认出第一个就返回。

        v19 只要 parse_batch 非空就 return True —— 慢网下 UPS 一页 5 条先回来，
        剩下的被当缺号丢给二次组包，一组一组重来，看起来像在逐条查。
        这里改成：全部认出来立即返回；否则按 batch_quiet_seconds 静默判定到齐。
        """
        limit = min(timeout_ms or self.WAIT_MS, self.WAIT_MS)
        deadline = time.monotonic() + limit / 1000.0
        quiet = float(getattr(self, "batch_quiet_seconds", 8.0) or 8.0)
        last_count = -1
        last_growth = time.monotonic()
        body_seen_at = 0.0
        while time.monotonic() < deadline:
            if should_stop is not None and should_stop():
                raise BatchAborted()
            if self._locator_open(page):
                self.clear_blockers(page)
            try:
                got = self.parse_batch(page, numbers) or {}
            except Exception:  # noqa: BLE001
                got = {}
            count = len(got)
            now = time.monotonic()
            if count >= len(numbers):
                return True
            if count > last_count:
                last_count = count
                last_growth = now
            elif count > 0 and now - last_growth >= quiet:
                return True
            if count == 0:
                try:
                    raw = safe_body_text(page)
                    norm = normalize_number(raw)
                    low = raw.lower()
                    has_body = (any(normalize_number(n) in norm for n in numbers)
                                and any(w in low for w in _RESULT_WORDS))
                    if has_body and not body_seen_at:
                        body_seen_at = now
                    if has_body and now - body_seen_at >= 3.0:
                        return True
                    if self.looks_not_found(raw):
                        return True
                except Exception:  # noqa: BLE001
                    pass
            page.wait_for_timeout(500)
        return last_count > 0

    def collect_batch(self, page: Page, numbers, note=None, max_pages: int = 20,
                      should_stop=None):
        """先跑基类（含翻页），缺号换新页面二次组包，绝不原地死等、绝不单查。"""
        self._batch_numbers = tuple(numbers)
        got = super().collect_batch(page, numbers, note=note, max_pages=max_pages,
                                    should_stop=should_stop)
        missing = [n for n in numbers if n not in got]
        if not missing:
            return got
        if note:
            note(f"第一轮认出 {len(got)}/{len(numbers)}，剩下 {len(missing)} 个换新页面二次组包…",
                 "warn")
        for size in (len(missing), 4):
            todo = [n for n in numbers if n not in got]
            if not todo:
                break
            step = max(1, min(size, len(todo), self.batch_limit))
            for i in range(0, len(todo), step):
                if should_stop is not None and should_stop():
                    raise BatchAborted()
                chunk = todo[i:i + step]
                try:
                    self.open_batch(page, chunk)
                    part = super().collect_batch(page, chunk, note=note, max_pages=6,
                                                 should_stop=should_stop)
                except BatchAborted:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if note:
                        note(f"UPS：二次组包 {len(chunk)} 个失败（{type(exc).__name__}），继续下一组",
                             "warn")
                    part = {}
                for k, v in part.items():
                    got.setdefault(k, v)
            if len(got) >= len(numbers):
                break
        return got

    def _dismiss_cookie(self, page: Page) -> None:
        for sel in self._COOKIE_SELECTORS:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=1500)
                    page.wait_for_timeout(300)
                    self._note("UPS：先点掉了 Cookie 提示", "info")
                    return
            except Exception:  # noqa: BLE001
                continue

    # 用户实测（m04842）：UPS 结果页显示 "We Have Your Package"，但页面上
    # 残留一个隐藏的 captcha 容器，detect_challenge 一命中就弹黄条，整批作废。
    result_words = BaseCarrier.result_words + (
        "we have your package",
        "we have it",
        "processing at",
        "loaded on delivery vehicle",
        "shipment progress",
    )

    def results_visible(self, page: Page) -> bool:
        # 结果容器 #st-information-holder 里只要有内容，就算结果已经在页面上
        try:
            holder = page.locator("#st-information-holder")
            if holder.count() > 0:
                text = (holder.first.inner_text() or "").strip()
                if len(text) > 20:
                    return True
        except Exception:  # noqa: BLE001
            pass
        return super().results_visible(page)

    # ------------------------------------------------------- 单查时间轴（v18）
    # 用户 m05716 给的 DOM：单查结果页和批量卡片完全不同 ——
    # 顶部大状态是 span#stApp_nameKey（如 Transferred to Local Post Office），
    # 详细轨迹在 div#shipProg_View 里，一行一个
    # .shipProg_act_Milestone / .shipProg_act_ActivityScan / .shipProg_act_Location。
    _TOP_STATUS = "#stApp_nameKey"
    _TIMELINE = "#shipProg_View"
    _SINGLE_PARSE_JS = """() => {
        const view = document.querySelector('#shipProg_View');
        const top = document.querySelector('#stApp_nameKey');
        if (!view && !top) return null;
        const rows = [];
        if (view) {
            view.querySelectorAll('[class*="shipProg_act_"]').forEach(el => {
                const cls = (el.className && el.className.baseVal !== undefined)
                    ? el.className.baseVal : (el.className || '');
                const text = (el.innerText || '').trim();
                if (text) rows.push({cls: String(cls), text: text});
            });
        }
        return {status: top ? (top.innerText || '').trim() : '', rows: rows};
    }"""

    def _single_rows(self, page: Page):
        """单查结构存在时返回 (顶部状态, [(class, text)…])，否则 None。"""
        try:
            data = page.evaluate(self._SINGLE_PARSE_JS)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(data, dict):
            return None
        return (data.get("status") or "", data.get("rows") or [])

    def parse(self, page: Page) -> List[TrackEvent]:
        """单查优先走 #shipProg_View 时间轴；没有这个结构才回退基类。

        用户 m05716 的原话：单查页和批量页结构完全不同，千万别再套批量的
        正则/选择器，否则"页面明明出结果了，程序还报查询失败"。
        """
        picked = self._single_rows(page)
        if picked is None:
            return super().parse(page)
        top, rows = picked
        events: List[TrackEvent] = []
        if top:
            events.append(TrackEvent(time="", status=top, detail=""))
        # Milestone 排在 ActivityScan 前面（时间 → 状态 → 地点），所以先把时间
        # 存起来，等下一条状态行再挂上去，不能直接盖到上一条轨迹上
        pending_time = ""
        for row in rows:
            if not isinstance(row, dict):
                continue
            cls = str(row.get("cls") or "")
            text = str(row.get("text") or "")
            low_cls = cls.lower()
            lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
            if not lines:
                continue
            if "milestone" in low_cls:
                stamp = find_timestamp(text)
                if stamp:
                    # 这一行基本就是"日期 + 时间"
                    pending_time = strip_timestamp(text) or clip(text, 40)
                elif events:
                    events[-1].detail = clip(
                        (events[-1].detail + " · " + text).strip(" ·"), MAX_DETAIL
                    )
                continue
            if "location" in low_cls:
                if events:
                    events[-1].detail = clip(
                        (events[-1].detail + " · " + " ".join(lines)).strip(" ·"), MAX_DETAIL
                    )
                continue
            # ActivityScan / 其它：一条新的轨迹
            status = lines[0]
            rest = " · ".join(lines[1:]) if len(lines) > 1 else ""
            stamp = find_timestamp(text)
            events.append(
                TrackEvent(
                    time=pending_time or ((strip_timestamp(text) or clip(text, 40)) if stamp else ""),
                    status=clip(status, 160),
                    detail=clip(rest, MAX_DETAIL),
                )
            )
            pending_time = ""
        if pending_time and events and not events[-1].time:
            events[-1].time = pending_time
        events = [e for e in events if (e.status or e.detail or e.time)]
        return dedupe_events(events)[:MAX_EVENTS]

    def has_result(self, page: Page) -> bool:
        if super().has_result(page):
            return True
        picked = self._single_rows(page)
        if picked is not None:
            top, rows = picked
            if top or rows:
                return True
        low = safe_body_text(page).lower()
        if not low:
            return False
        if any(w in low for w in self.not_found_texts):
            return True
        return any(w in low for w in _RESULT_WORDS)

