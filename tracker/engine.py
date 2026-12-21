# -*- coding: utf-8 -*-
"""查询引擎：跑在独立线程里，负责节奏、重试、人工挂起与恢复。

线程模型（这一点想清楚，后面所有问题都简单了）：

    Tk 主线程   ── queue.Queue ──>  渲染日志/进度/弹提示
        │                              ▲
        └── resume/stop 事件 ──>  工作线程（Playwright 同步 API + 阻塞等待）

工作线程里"暂停"不是 sleep 轮询，而是等一个 threading.Event；
界面线程只做两件事：清/置事件、往队列里塞消息。两边不共享任何 Tk 对象。
"""
from __future__ import annotations

import queue
import threading
import time
import traceback
from typing import Callable, Dict, List

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from . import carriers
from .batch import split_batches
from .browser import BrowserSession
from .carriers.base import BatchAborted, normalize_number, safe_body_text
from .challenge import detect_challenge, wait_challenge_clear, is_cors_error
from .classify import classify, needs_review
from . import win_focus
from .config import LanePolicy, Settings, rand_between
from .models import OrderJob, TrackOutcome

# 检测到验证码后先安静等这么久：Cloudflare Turnstile 经常 10~30 秒自己过，
# 自动过掉比弹窗让用户点"继续"体验好得多。等不过去才挂起。
CLOUDFLARE_GRACE_MS = 20_000
# USPS 白屏专项：空白超过这么多秒就自动重开页面重试（不弹人工黄条）
BLANK_RETRY_SECONDS = 18.0
# 重试用尽仍然点不动/没结果时，用这个前缀标记"放弃这一批/这一单"。
# 调用方看到它就不再弹人工黄条，只记一条 warn 立刻跳下一个，避免整任务卡死。
GIVEUP_PREFIX = "__giveup__:"
# v20：慢网/加载未完成这类"可自动重试"的错误用这个前缀，不弹人工黄条，
# 引擎自动重试到 max_retries 次；仍不行就当这一批/这一单失败跳过。
RETRY_PREFIX = "__retry__:"
# USPS 疑似风控（白屏 + 控制台 CORS 报错）时黄条上展示的提示
USPS_CORS_REASON = (
    "USPS 疑似风控（浏览器控制台报 CORS、页面白屏/没有结果）："
    "请更换 Clash 节点，或等待 10~30 分钟后点【已处理，继续】重试本批"
)


class Stopped(Exception):
    """用户点了停止，用它把工作线程从任意阻塞点弹出来。"""


class Engine:
    def __init__(self, emit: Callable[[str, dict], None]):
        self._emit = emit
        self.results: List[TrackOutcome] = []
        self.error = ""

        self._stop = threading.Event()
        self._pause = threading.Event()
        self._human_ready = threading.Event()
        self._human_action = "continue"
        # 用户点黄条时把它置位：真正调 bring_to_front 的必须是持有那个 page 的
        # 工作线程（Playwright 的同步对象线程绑定，UI 线程直接调会报错）
        self._focus_pending = False

        # 多条通道同时跑：结果、计数、人工弹窗都要排队
        self._lock = threading.Lock()
        self._human_lock = threading.Lock()
        self._done = 0
        self._total = 0
        self._paused_reported = False
        # 每家的批次队列（USPS 可以多个浏览器共享同一个队列）
        self._batch_queues: Dict[str, "queue.Queue"] = {}
        self._usps_checked = 0
        # 失败补查一轮：_retry_round=1 时 _push 用新结果替换初轮结果；
        # _manual_skipped 记录人工主动点「跳过」的单号，不参与补查。
        self._retry_round = 0
        self._retry_done = 0
        self._retry_total = 0
        self._result_pos: Dict[int, int] = {}
        self._manual_skipped: set = set()
        self._label_prefix = "任务"
        # v20：每张 page 的控制台 CORS 报错时间（页面白屏时用来识别 USPS 风控）
        self._cors_pages: set = set()
        self._cors_hits: Dict[int, float] = {}

    # ------------------------------------------------------------ 外部控制
    def stop(self) -> None:
        self._human_action = "stop"
        self._stop.set()
        self._human_ready.set()
        self._pause.clear()

    def pause(self) -> None:
        self._pause.set()

    def resume(self) -> None:
        self._pause.clear()

    @property
    def is_paused(self) -> bool:
        return self._pause.is_set()

    def human_continue(self) -> None:
        self._human_action = "continue"
        self._human_ready.set()

    def human_skip(self) -> None:
        self._human_action = "skip"
        self._human_ready.set()

    def request_focus(self) -> None:
        """界面点黄条时调用：让正在等待的那条通道把浏览器窗口顶到最前面。"""
        self._focus_pending = True

    # ------------------------------------------------------------ 主流程
    def run(self, jobs: List[OrderJob], settings: Settings) -> None:
        """按承运商分通道、批量查询。

        1. 先在主线程给"没物流方式 / 未启用 / 没单号"的行直接下结论（不开浏览器）；
        2. 有承运商的按 key 分组，每组再按每家的批上限切成若干批
           （一次粘贴 + 一次查询 = 一批，比一个单号开一次页面快一个数量级）；
        3. 同一家内部串行（请求密度可控），不同家之间并行，最多
           settings.concurrency 家 —— 这就是界面上"同时查几家承运商"的意思。
           批量之后同一家开三个窗口没有意义，反而更容易被封。
        """
        self._total = len(jobs)
        groups: Dict[str, List[OrderJob]] = {}
        labels: Dict[str, str] = {}
        instant: List[OrderJob] = []
        for job in jobs:
            carrier = carriers.get(job.carrier)
            if carrier is None or not carrier.enabled or not job.tracking_no:
                instant.append(job)
            else:
                groups.setdefault(carrier.key, []).append(job)
                labels[carrier.key] = carrier.label

        stopped = False
        threads: List[threading.Thread] = []
        try:
            self._emit("state", {"state": "starting"})
            for job in instant:
                self._record_instant(job)

            self._emit("log", {"level": "info", "text": f"共 {len(jobs)} 个单号，开始查询…"})
            if groups:
                threads = self._start_lanes(groups, labels, settings, label_prefix="任务", first_round=True)

            self._emit("state", {"state": "running"})
            stopped = self._join_workers(threads) or stopped

            # 失败补查（方案 B）：初轮全部结束后，对所有「查询失败」的单号
            # 再跑一轮（人工主动跳过的除外，没有承运商/单号的不算）。
            if not stopped and not self._stop.is_set() and not self.error:
                retry_jobs = self._collect_retry_jobs()
                if retry_jobs:
                    self._emit(
                        "log",
                        {
                            "level": "warn",
                            "text": f"失败补查：共有 {len(retry_jobs)} 个单号查询失败，开始补查（只补一轮）…",
                        },
                    )
                    retry_groups: Dict[str, List[OrderJob]] = {}
                    retry_labels: Dict[str, str] = {}
                    for job in retry_jobs:
                        carrier = carriers.get(job.carrier)
                        retry_groups.setdefault(carrier.key, []).append(job)
                        retry_labels[carrier.key] = carrier.label
                    with self._lock:
                        self._retry_round = 1
                        self._retry_done = 0
                        self._retry_total = len(retry_jobs)
                        self._usps_checked = 0
                    try:
                        retry_threads = self._start_lanes(
                            retry_groups, retry_labels, settings,
                            label_prefix="补查", first_round=False,
                        )
                        threads.extend(retry_threads)
                        stopped = self._join_workers(retry_threads) or stopped
                    finally:
                        with self._lock:
                            self._retry_round = 0
        except Stopped:
            stopped = True
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.error = f"{type(exc).__name__}: {exc}"
            self._emit("log", {"level": "err", "text": f"运行中断：{self.error}"})
        finally:
            for t in threads:
                t.join(1.0)
            with self._lock:
                done = len(self.results)
                self.results.sort(key=lambda o: o.job.index)
            if done < len(jobs) and not self.error:
                stopped = True
            self._emit(
                "done",
                {
                    "total": len(jobs),
                    "done": done,
                    "stopped": stopped or self._stop.is_set(),
                    "error": self.error,
                },
            )

    # ------------------------------------------------------------ 通道调度 / 失败补查
    def _start_lanes(
        self,
        groups: Dict[str, List[OrderJob]],
        labels: Dict[str, str],
        settings: Settings,
        label_prefix: str = "任务",
        first_round: bool = True,
    ) -> List[threading.Thread]:
        """按承运商分组建队列、起线程；初轮与补查轮共用。"""
        self._label_prefix = label_prefix
        parts: List[str] = []
        batch_queues: Dict[str, "queue.Queue"] = {}
        for key, group in groups.items():
            carrier = carriers.get(key)
            batches = split_batches(key, carrier.label, group, carrier.batch_limit)
            q: "queue.Queue" = queue.Queue()
            for batch in batches:
                q.put(batch)
            batch_queues[key] = q
            parts.append(f"{carrier.label} {len(group)} 单 / {len(batches)} 批")
        others = [k for k in groups if k != "usps"]
        workers = min(max(1, settings.concurrency), max(1, len(others)))
        self._emit(
            "log",
            {
                "level": "info",
                "text": ("按承运商分组：" if first_round else "补查分组：")
                + "、".join(parts)
                + f"；同时查 {max(workers, 1 if 'usps' in groups else 0)} 家",
            },
        )
        self._batch_queues = batch_queues
        slots = iter(range(1, len(groups) + max(1, int(settings.usps_concurrency)) + 4))
        threads: List[threading.Thread] = []

        if "usps" in groups:
            n_usps = max(1, min(3, int(settings.usps_concurrency)))
            if first_round and n_usps > 1:
                self._emit(
                    "log",
                    {
                        "level": "info",
                        "text": (
                            f"USPS 通道：{n_usps} 个浏览器并发（单 IP，触发验证码会弹人工提示）"
                        ),
                    },
                )
            for i in range(n_usps):
                t = threading.Thread(
                    target=self._usps_worker,
                    args=(
                        batch_queues["usps"], labels, settings, next(slots),
                        f"{label_prefix}-U{i + 1}",
                    ),
                    name=f"usps-{label_prefix}-{i + 1}",
                    daemon=True,
                )
                threads.append(t)
                t.start()

        if others:
            pool: "queue.Queue[str]" = queue.Queue()
            for key in others:
                pool.put(key)
            for _i in range(workers):
                t = threading.Thread(
                    target=self._carrier_worker,
                    args=(pool, groups, labels, settings, next(slots)),
                    name=f"lane-{label_prefix}-{_i + 1}",
                    daemon=True,
                )
                threads.append(t)
                t.start()
        return threads

    def _join_workers(self, threads: List[threading.Thread]) -> bool:
        stopped = False
        for t in threads:
            while t.is_alive():
                t.join(0.2)
                if self._stop.is_set():
                    stopped = True
        return stopped

    def _collect_retry_jobs(self) -> List[OrderJob]:
        """收集需要补查（只补一轮）的失败单号。"""
        with self._lock:
            if len(self.results) != self._total:
                return []
            outcomes = list(self.results)
        retry: List[OrderJob] = []
        seen: set = set()
        for outcome in sorted(outcomes, key=lambda o: o.job.index):
            job = outcome.job
            if outcome.verdict != "failed":
                continue
            if job.index in self._manual_skipped or job.index in seen:
                continue
            if not job.tracking_no:
                continue
            carrier = carriers.get(job.carrier)
            if carrier is None or not carrier.enabled:
                continue
            retry.append(job)
            seen.add(job.index)
        return retry

    # ------------------------------------------------------------ CORS 监听（v20）
    def _attach_console_hook(self, page) -> None:
        """给每个查询页挂 console 监听：记录 CORS 报错的时间。"""
        try:
            if id(page) in self._cors_pages:
                return
            self._cors_pages.add(id(page))

            def _on_console(msg, p=page):
                try:
                    if is_cors_error(getattr(msg, "text", "") or ""):
                        self._cors_hits[id(p)] = time.monotonic()
                except Exception:  # noqa: BLE001
                    pass

            page.on("console", _on_console)
        except Exception:  # noqa: BLE001
            pass

    def _cors_reason(self, page, carrier) -> str:
        """USPS 控制台最近 30 秒内报过 CORS → 返回风控提示；否则空串。"""
        if getattr(carrier, "key", "") != "usps":
            return ""
        ts = self._cors_hits.get(id(page))
        if ts is None or time.monotonic() - ts > 30.0:
            return ""
        return USPS_CORS_REASON

    # ------------------------------------------------------------ 两条通道
    def _open_session(self, settings: Settings, slot: int, label: str):
        session = BrowserSession(settings, slot=slot)
        page = session.start()
        self._attach_console_hook(page)
        self._emit("log", {"level": "ok", "text": f"[{label}] 浏览器已启动，代理：{settings.proxy or '直连（未设代理）'}"})
        if slot == 0 and settings.verify_proxy_ip:
            ip = session.probe_egress_ip()
            if ip:
                self._emit("log", {"level": "info", "text": f"当前出口 IP：{ip}（若不是你的代理 IP，说明代理没生效）"})
            else:
                self._emit("log", {"level": "warn", "text": "出口 IP 检测失败，请确认 Clash 已开启并允许局域网连接"})
        return session, page

    def _carrier_worker(self, pool: "queue.Queue[str]", groups, labels, settings: Settings, slot: int) -> None:
        """一家承运商一个通道：批量查完这家再取下一家，最多 concurrency 家并行。"""
        session = None
        label = f"{self._label_prefix}-{slot}"
        try:
            session, _page = self._open_session(settings, slot, label)
            while not self._stop.is_set():
                try:
                    key = pool.get_nowait()
                except queue.Empty:
                    break
                carrier = carriers.get(key)
                if carrier is None:
                    continue
                lane = settings.lane(key)
                jobs = groups.get(key, [])
                if not getattr(carrier, "supports_batch", True):
                    # 有些站点没有批量输入框，只能一个个查（适配器里改 supports_batch=False）
                    self._emit(
                        "log",
                        {
                            "level": "info",
                            "text": f"[{label}] 开始查 {carrier.label}：{len(jobs)} 单（不支持批量，逐个查询）",
                        },
                    )
                    for job in jobs:
                        if self._stop.is_set():
                            break
                        self._wait_if_paused()
                        self._handle_one(session, job, settings, lane, label)
                    continue
                batches = list(self._batch_queues.get(key).queue) if self._batch_queues.get(key) else []
                self._emit(
                    "log",
                    {
                        "level": "info",
                        "text": (
                            f"[{label}] 开始查 {carrier.label}：{len(jobs)} 单，分 {len(batches)} 批"
                            + (
                                f"，每批前等 {lane.before[0]:.0f}-{lane.before[1]:.0f} 秒"
                                if lane.before[1] >= 2
                                else f"，每批前等 {lane.before[0]:.1f}-{lane.before[1]:.1f} 秒"
                            )
                        ),
                    },
                )
                queue_for_key = self._batch_queues.get(key)
                checked = 0
                while queue_for_key is not None and not self._stop.is_set():
                    try:
                        batch = queue_for_key.get_nowait()
                    except queue.Empty:
                        break
                    self._wait_if_paused()
                    self._run_batch(session, carrier, batch, settings, lane, label)
                    checked += len(batch)
                    if self._stop.is_set():
                        break
                    if (
                        lane.cooldown_every
                        and checked % lane.cooldown_every < len(batch)
                        and checked < len(jobs)
                    ):
                        secs = rand_between(lane.cooldown)
                        self._emit(
                            "log",
                            {
                                "level": "warn",
                                "text": (
                                    f"[{label}] {carrier.label} 已查 {checked} 单，冷却 {secs:.0f} 秒后再继续"
                                    "（按 IP 限流，别省这一步）"
                                ),
                            },
                        )
                        self._sleep(secs)
        except Stopped:
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._emit("log", {"level": "err", "text": f"[{label}] 通道异常退出：{type(exc).__name__}: {exc}"})
        finally:
            if session is not None:
                session.close()

    def _usps_worker(self, batch_queue: "queue.Queue", labels, settings: Settings,
                     slot: int, label: str) -> None:
        """USPS 专用通道：多个浏览器共享同一个批次队列（界面"USPS 并发查询数量"）。

        同一家内部仍然是"一批粘贴一次查询"，只是把批次分给 N 个浏览器；
        触发验证码时照旧弹人工黄条（同一个 IP 并发本来就更容易被风控）。
        """
        session = None
        try:
            session, _page = self._open_session(settings, slot, label)
            carrier = carriers.get("usps")
            lane = settings.lane("usps")
            while not self._stop.is_set():
                try:
                    batch = batch_queue.get_nowait()
                except queue.Empty:
                    break
                self._wait_if_paused()
                self._run_batch(session, carrier, batch, settings, lane, label)
                if self._stop.is_set():
                    break
                with self._lock:
                    self._usps_checked += len(batch)
                    checked = self._usps_checked
                every = lane.cooldown_every
                if (
                    every
                    and checked % every < len(batch)
                    and not batch_queue.empty()
                    and not self._stop.is_set()
                ):
                    secs = rand_between(lane.cooldown)
                    self._emit(
                        "log",
                        {
                            "level": "warn",
                            "text": (
                                f"[{label}] USPS 累计已查 {checked} 单，冷却 {secs:.0f} 秒后再继续"
                                "（界面里可以关掉冷却）"
                            ),
                        },
                    )
                    self._usps_cooldown_sleep(batch_queue, secs)
        except Stopped:
            pass
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._emit("log", {"level": "err", "text": f"[{label}] USPS 通道异常退出：{type(exc).__name__}: {exc}"})
        finally:
            if session is not None:
                session.close()

    def _usps_cooldown_sleep(self, batch_queue: "queue.Queue", seconds: float) -> None:
        """USPS 冷却：队列没有剩余批次时立刻结束；停止/暂停可打断。"""
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self._stop.is_set():
                raise Stopped()
            if self._pause.is_set():
                self._wait_if_paused()
                continue
            if batch_queue.empty():
                return
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.25, remaining))

    def _note_fn(self, carrier, label: str):
        prefix = f"[{label}] " if label else ""

        def note(text: str, level: str = "info") -> None:
            self._emit("log", {"level": level, "text": prefix + "  " + text})

        return note

    def _run_batch(self, session: BrowserSession, carrier, batch, settings: Settings,
                   lane: LanePolicy, label: str) -> None:
        """跑一批：贴单号 → 查询（含翻页）→ 逐个出结论 → 缺号降级单查。"""
        prefix = f"[{label}] " if label else ""
        started = time.monotonic()
        numbers = batch.numbers
        self._emit(
            "batch_start",
            {
                "carrier": batch.carrier,
                "label": carrier.label,
                "index": batch.index,
                "total": batch.total,
                "count": len(batch),
                "retry": bool(self._retry_round),
                "retry_done": self._retry_done,
                "retry_total": self._retry_total,
            },
        )
        self._emit(
            "log",
            {
                "level": "info",
                "text": f"{prefix}{carrier.label}：正在批量查询第 {batch.index}/{batch.total} 批（{len(batch)} 个单号）…",
            },
        )

        parsed: Dict[str, list] = {}
        note = ""
        blocked = False       # 本批被验证码挡住、用户选择了"跳过"
        human_skipped = False  # 人工主动点了跳过（补查时不参与）
        giveup = False        # 重试用尽，直接放弃本批（不弹黄条）
        for attempt in range(1, settings.max_retries + 1):
            if self._stop.is_set():
                raise Stopped()
            if attempt == 1:
                # 拟人化：一批开始前先愣一会儿（USPS 5-10 秒，其它 0.5-1 秒）
                self._sleep(rand_between(lane.before))
            else:
                self._emit(
                    "log",
                    {
                        "level": "info",
                        "text": f"{prefix}第 {attempt} 次尝试：{carrier.label} 第 {batch.index}/{batch.total} 批",
                    },
                )

            page = session.ensure_page()
            reason = self._prepare(page, carrier, batch.jobs[0], settings, label=label, numbers=numbers)
            if reason:
                if reason.startswith(RETRY_PREFIX):
                    # v20：慢网/页面没加载完导致的超时或"点不动" —— 自动重试，
                    # 不弹人工黄条；重试用尽就记失败跳过这批，绝不死循环。
                    note = reason[len(RETRY_PREFIX):].strip()
                    if attempt < settings.max_retries:
                        self._emit("log", {
                            "level": "warn",
                            "text": (
                                f"{prefix}{carrier.label}：{note}，"
                                f"自动重试（{attempt}/{settings.max_retries}）…"
                            ),
                        })
                        self._sleep(1.5)
                        continue
                    giveup = True
                    self._emit("log", {
                        "level": "warn",
                        "text": (
                            f"{prefix}{carrier.label}：{note}，重试 {settings.max_retries} 次仍失败，"
                            "这批直接跳过（稍后再跑或换节点）"
                        ),
                    })
                    break
                if reason.startswith(GIVEUP_PREFIX):
                    # v16：点不动/白屏/久等无结果 —— 记一条 warn，直接跳下一批
                    note = reason[len(GIVEUP_PREFIX):].strip()
                    giveup = True
                    self._emit("log", {
                        "level": "warn",
                        "text": f"{prefix}{carrier.label}：{note}，这批直接跳过（可换节点或稍后再跑）",
                    })
                    break
                self._emit("log", {"level": "warn", "text": f"{prefix}需要人工处理：{reason}"})
                # v20：补上漏传的 numbers=numbers（以前批量人工验证后判"没结果"，
                # 白走一轮 refill/重试），并把本会话窗口传给 _ask_human
                resolved = self._human_resolve(
                    page, carrier, reason, settings, label, numbers=numbers, session=session
                )
                if resolved == "skip":
                    note = "人工处理后仍读不到轨迹，这批跳过"
                    blocked = True
                    human_skipped = True
                    break
                if not resolved:
                    note = "人工处理后仍读不到轨迹，这批跳过"
                    blocked = True
                    break
                if resolved == "refill":
                    continue
                try:
                    parsed = carrier.collect_batch(
                        page, numbers, note=self._note_fn(carrier, label),
                        should_stop=self._stop.is_set,
                    )
                except BatchAborted:
                    raise Stopped()
                except Exception:  # noqa: BLE001
                    parsed = {}
                if parsed:
                    break
                continue

            try:
                parsed = carrier.collect_batch(
                    page, numbers, note=self._note_fn(carrier, label),
                    should_stop=self._stop.is_set,
                )
            except BatchAborted:
                raise Stopped()
            except Exception as exc:  # noqa: BLE001
                self._emit(
                    "log",
                    {"level": "warn", "text": f"{prefix}批量解析出错：{type(exc).__name__}: {exc}"},
                )
                parsed = {}
            if parsed:
                break
            self._sleep(1.0)

        missing: List[OrderJob] = []
        anomalies = 0
        # 这条日志很关键：认出来的数量明显少于批量数，说明是"贴进去/提交"的问题，
        # 不是解析的问题，用户贴日志就能一眼定位。
        self._emit(
            "log",
            {
                "level": "ok" if len(parsed) >= len(numbers) else "warn",
                "text": (
                    f"{prefix}{carrier.label}：第 {batch.index} 批认出 {len(parsed)}/{len(numbers)} 个单号"
                    + ("" if parsed else "（一个都没认出来，检查是不是没提交成功）")
                ),
            },
        )
        for job in batch.jobs:
            if self._stop.is_set():
                raise Stopped()
            events = parsed.get(job.tracking_no) or []
            decision = classify(events, "", settings.strict_single_event) if events else None
            # 批量页面的每一块都是"按单号反查"切出来的，块里混进页面按钮/图例是常事
            # （USPS 的 "3 Copy Add to Informed Delivery"）。所以只要批量这一步
            # 给出 failed / 什么状态都没命中，就不能直接记失败 —— 一律转单号复查。
            if decision is not None and decision.verdict != "failed":
                outcome = TrackOutcome(
                    job=job,
                    carrier_label=carrier.label,
                    verdict=decision.verdict,
                    events=events,
                    note=note or decision.reason,
                    elapsed=time.monotonic() - started,
                    attempts=1,
                    review=needs_review(decision, settings.strict_single_event),
                )
                if self._push(outcome, label):
                    anomalies += 1
            else:
                missing.append(job)

        if missing and (blocked or giveup):
            if giveup:
                self._emit("log", {
                    "level": "warn",
                    "text": (f"{prefix}{carrier.label}：本批重试用尽（{note}），"
                             f"剩下 {len(missing)} 个单号不再逐个重试，直接记失败跳过"),
                })
            else:
                # 用户已经手动选了"跳过这批"，再逐个单查只会不停弹同一个验证码窗口
                self._emit(
                    "log",
                    {
                        "level": "warn",
                        "text": (
                            f"{prefix}{carrier.label}：本批被拦截且已选择跳过，"
                            f"剩下 {len(missing)} 个单号不再逐个重试"
                        ),
                    },
                )
            if human_skipped:
                with self._lock:
                    self._manual_skipped.update(job.index for job in missing)
            for job in missing:
                events: list = []
                self._push(
                    TrackOutcome(
                        job=job,
                        carrier_label=carrier.label,
                        verdict="failed",
                        events=events,
                        note=note or "批量查询被拦截，已跳过",
                        elapsed=time.monotonic() - started,
                        attempts=1,
                    ),
                    label,
                )
            missing = []

        # v19/v20：UPS、GOFO 关掉降级单查。批量（含二次组包/补查）都没拿到就
        # 直接记失败跳过，绝不进 _track_one —— 实测一次降级能磨掉十几分钟。
        if missing and not getattr(carrier, "allow_single_fallback", True):
            self._emit(
                "log",
                {
                    "level": "warn",
                    "text": (
                        f"{prefix}{carrier.label}：批量查询没拿到 "
                        f"{len(missing)} 个单号，按设置不做单查，直接记失败跳过"
                        "（要查这几个请手动去官网查）"
                    ),
                },
            )
            for job in missing:
                self._push(
                    TrackOutcome(
                        job=job,
                        carrier_label=carrier.label,
                        verdict="failed",
                        events=[],
                        note="批量查询没返回（该承运商不做单查兜底），已跳过",
                        elapsed=time.monotonic() - started,
                        attempts=1,
                    ),
                    label,
                )
            missing = []

        if missing:
            self._emit(
                "log",
                {
                    "level": "warn",
                    "text": (
                        f"{prefix}{carrier.label}：{len(missing)} 个单号批量没返回/解析失败，"
                        "自动转单号复查（降级模式，慢一点但不漏单）…"
                    ),
                },
            )
            for job in missing:
                if self._stop.is_set():
                    raise Stopped()
                self._wait_if_paused()
                outcome = self._handle_one(session, job, settings, lane, label)
                if outcome is not None and outcome.is_anomaly:
                    anomalies += 1

        self._emit(
            "batch_done",
            {
                "carrier": batch.carrier,
                "label": carrier.label,
                "index": batch.index,
                "total": batch.total,
                "anomalies": anomalies,
                "elapsed": time.monotonic() - started,
            },
        )
        self._emit(
            "log",
            {
                "level": "ok" if anomalies else "info",
                "text": (
                    f"{prefix}{carrier.label}：第 {batch.index} 批查询完成，"
                    f"发现 {anomalies} 个异常（用时 {time.monotonic() - started:.1f} 秒）"
                ),
            },
        )

    def _record_instant(self, job: OrderJob) -> None:
        """不用开浏览器就能定性的行：没物流方式 / 未启用 / 没单号。"""
        carrier = carriers.get(job.carrier)
        if carrier is None:
            outcome = TrackOutcome(
                job=job,
                verdict="unsupported",
                note="“物流方式”列没写清楚（需包含 GOFO / USPS / SwiftX / UPS），无法判断去哪个网站查",
            )
        elif not carrier.enabled:
            outcome = TrackOutcome(
                job=job,
                carrier_label=carrier.label,
                verdict="unsupported",
                note=f"{carrier.label} 暂未启用查询，已跳过",
            )
        else:
            outcome = TrackOutcome(
                job=job,
                carrier_label=carrier.label,
                verdict="failed",
                note="这一行没有跟踪号",
            )
        self._push(outcome, "")

    def _push(self, outcome: TrackOutcome, label: str) -> bool:
        """记一条结果并通知界面；返回是否异常单。补查轮用新结果替换初轮结果。"""
        job_index = outcome.job.index
        with self._lock:
            if self._retry_round:
                pos = self._result_pos.get(job_index)
                if pos is None:
                    self._result_pos[job_index] = len(self.results)
                    self.results.append(outcome)
                else:
                    self.results[pos] = outcome
                self._done = len(self.results)
                self._retry_done += 1
                n = self._done
                retry_done = self._retry_done
                retry_total = self._retry_total
                is_retry = True
            else:
                self._result_pos[job_index] = len(self.results)
                self.results.append(outcome)
                self._done = len(self.results)
                n = self._done
                retry_done = 0
                retry_total = 0
                is_retry = False
        if is_retry:
            self._emit(
                "row_updated",
                {
                    "n": n,
                    "total": self._total,
                    "outcome": outcome,
                    "task": label,
                    "retry_done": retry_done,
                    "retry_total": retry_total,
                },
            )
        else:
            self._emit("row_done", {"n": n, "total": self._total, "outcome": outcome, "task": label})
        return outcome.is_anomaly

    def _handle_one(self, session, job: OrderJob, settings: Settings, lane: LanePolicy, label: str):
        """查一个单号：发进度 → 查 → 记结果 → 按通道节奏歇一下。"""
        with self._lock:
            done = self._done
            retry = bool(self._retry_round)
            retry_done = self._retry_done
            retry_total = self._retry_total
        self._emit(
            "row_start",
            {
                "n": done, "total": self._total, "job": job, "task": label,
                "retry": retry, "retry_done": retry_done, "retry_total": retry_total,
            },
        )
        try:
            outcome = self._track_one(session, job, settings, lane, label)
        except Stopped:
            raise
        except Exception as exc:  # noqa: BLE001  单个单号炸掉不能带走整批
            traceback.print_exc()
            outcome = TrackOutcome(
                job=job,
                verdict="failed",
                note=f"{type(exc).__name__}: {exc}"[:200],
                elapsed=0.0,
            )

        self._push(outcome, label)
        if not self._stop.is_set():
            self._sleep(rand_between(lane.after))
        return outcome


    # ------------------------------------------------------------ 单个单号
    def _track_one(self, session: BrowserSession, job: OrderJob, settings: Settings,
                   lane: LanePolicy, label: str) -> TrackOutcome:
        started = time.monotonic()
        carrier = carriers.get(job.carrier)

        if carrier is None:
            return TrackOutcome(
                job=job,
                verdict="unsupported",
                note="“物流方式”列没写清楚（需包含 GOFO / USPS / SwiftX），无法判断去哪个网站查",
            )
        if not carrier.enabled:
            return TrackOutcome(
                job=job,
                carrier_label=carrier.label,
                verdict="unsupported",
                note=f"{carrier.label} 暂未启用查询，已跳过",
            )
        if not job.tracking_no:
            return TrackOutcome(
                job=job,
                carrier_label=carrier.label,
                verdict="failed",
                note="这一行没有跟踪号",
            )

        # 硬闸门：即使别的路径把 UPS 单号送进单查，也直接跳过（v19）
        if not getattr(carrier, "allow_single_fallback", True):
            return TrackOutcome(
                job=job,
                carrier_label=carrier.label,
                verdict="failed",
                note=f"{carrier.label}：已禁用单号复查（批量失败直接跳过，请手动查询）",
            )

        note = ""
        last_reason = ""
        human_rounds = 0
        attempts = 0

        for attempt in range(1, settings.max_retries + 1):
            attempts = attempt
            if self._stop.is_set():
                raise Stopped()

            if attempt == 1:
                # 拟人化：输单号之前先愣一会儿（USPS 5-10 秒，其它 0.5-1 秒）
                self._sleep(rand_between(lane.before))
            else:
                self._emit("log", {"level": "info", "text": f"[{label}] 第 {attempt} 次尝试：{job.tracking_no}"})

            page = session.ensure_page()
            reason = self._prepare(page, carrier, job, settings, label=label)

            if reason:
                if reason.startswith(RETRY_PREFIX):
                    # v20：慢网错误自动重试，不弹黄条；用完次数就记失败跳过
                    last_reason = reason[len(RETRY_PREFIX):].strip()
                    if attempt < settings.max_retries:
                        self._emit("log", {
                            "level": "warn",
                            "text": (
                                f"[{label}] {job.tracking_no}：{last_reason}，"
                                f"自动重试（{attempt}/{settings.max_retries}）…"
                            ),
                        })
                        self._sleep(1.2)
                        continue
                    note = last_reason + "，已跳过该单"
                    self._emit("log", {
                        "level": "warn",
                        "text": f"[{label}] {job.tracking_no}：{note}",
                    })
                    break
                if reason.startswith(GIVEUP_PREFIX):
                    # v16：单查也一样，重试用尽直接跳过，不弹黄条卡住整个任务
                    last_reason = reason[len(GIVEUP_PREFIX):].strip()
                    note = last_reason + "，已跳过该单"
                    self._emit("log", {
                        "level": "warn",
                        "text": f"[{label}] {job.tracking_no}：{note}",
                    })
                    break
                last_reason = reason
                human_rounds += 1
                self._emit("log", {"level": "warn", "text": f"[{label}] 需要人工处理：{reason}"})
                resolved = self._human_resolve(page, carrier, reason, settings, label,
                                               session=session)
                if resolved == "skip":
                    note = "人工处理后仍读不到轨迹，已跳过该单"
                    with self._lock:
                        self._manual_skipped.add(job.index)
                    break
                if not resolved:
                    note = "人工处理后仍读不到轨迹，已跳过该单"
                    break
                if resolved == "refill":
                    # 常见于 Cloudflare：人工过完验证后页面是"干净的首页/查询页"，
                    # 但单号还没输进去，所以要把查询整个重做一遍。
                    reason2 = self._prepare(page, carrier, job, settings, label=label)
                    if reason2:
                        last_reason = reason2
                        if reason2.startswith(RETRY_PREFIX) or reason2.startswith(GIVEUP_PREFIX):
                            last_reason = reason2.split(":", 1)[-1].strip()
                        if attempt < settings.max_retries:
                            continue
                        note = last_reason
                        break

            events = carrier.parse(page)
            if not events:
                # SPA 渲染慢一拍是常态，再给两秒
                page.wait_for_timeout(2500)
                events = carrier.parse(page)

            # 没有轨迹行时，把结果区和整页文本一起交给判定：
            # "查不到"的提示有时只在结果表格里（比如 GOFO 的 "Data is Empty"）。
            body = "" if events else (carrier.result_text(page) + "\n" + safe_body_text(page))
            decision = classify(events, body, settings.strict_single_event)

            if decision.verdict == "failed" and attempt < settings.max_retries:
                note = decision.reason
                continue

            return TrackOutcome(
                job=job,
                carrier_label=carrier.label,
                verdict=decision.verdict,
                events=events,
                raw_text=body,
                note=note or decision.reason,
                url=page.url,
                elapsed=time.monotonic() - started,
                attempts=attempt,
                human_rounds=human_rounds,
                review=needs_review(decision, settings.strict_single_event),
            )

        return TrackOutcome(
            job=job,
            carrier_label=carrier.label,
            verdict="failed",
            note=note or last_reason or "多次重试仍失败",
            elapsed=time.monotonic() - started,
            attempts=attempts,
            human_rounds=human_rounds,
        )

    def _prepare(self, page, carrier, job: OrderJob, settings: Settings,
                 allow_wait: bool = True, label: str = "", numbers=None) -> str:
        """打开查询页并等结果。返回空串 = 一切正常；否则返回要吃人工的原因。

        numbers 非空 = 批量：open_batch / 填一批 / 等这一批；
        numbers 为空 = 单查：open / 输入一个单号 / 等这一个。
        """
        prefix = f"[{label}] " if label else ""
        self._attach_console_hook(page)
        # 适配器内部（自动刷新 400、退回直连地址等）想说的话，直接进日志窗口
        carrier.note_sink = lambda text, level="info": self._emit(
            "log", {"level": level, "text": prefix + "  " + text}
        )

        def _open() -> None:
            if numbers:
                carrier.open_batch(page, numbers)
            else:
                carrier.open(page, job.tracking_no)

        try:
            _open()
        except LookupError as exc:
            # 找不到输入框多半是被拦在挑战页了（SwiftX 的 Cloudflare 就是这种），
            # 能识别出挑战特征就报挑战，比"找不到输入框"有用得多
            page.wait_for_timeout(1200)
            cors = self._cors_reason(page, carrier)
            if cors:
                return cors
            reason = detect_challenge(page)
            if reason:
                if allow_wait and wait_challenge_clear(page, CLOUDFLARE_GRACE_MS):
                    self._emit("log", {"level": "ok", "text": prefix + "验证页自己通过了，重新打开查询页…"})
                    return self._prepare(page, carrier, job, settings, allow_wait=False,
                                         label=label, numbers=numbers)
                return reason
            text = str(exc)
            # UPS 的 Akamai 空响应要人换节点后点"继续"；其余"找不到输入框/点不动"
            # 大多是慢网/还没渲染完 —— v20 自动重试，不再弹人工黄条。
            if "Akamai" in text or "风控" in text or "已处理，继续" in text:
                return text
            return RETRY_PREFIX + text
        except PlaywrightTimeoutError:
            return RETRY_PREFIX + (
                f"页面加载超过 {settings.nav_timeout_ms / 1000:.0f} 秒仍未完成（网络慢，自动重试）"
            )
        except PlaywrightError as exc:
            msg = str(exc)
            if "ERR_PROXY_CONNECTION_FAILED" in msg or "ERR_TUNNEL_CONNECTION_FAILED" in msg:
                return "代理连不上（Clash 没开、端口不是 7897，或节点挂了），请在浏览器里确认后继续"
            if "ERR_NAME_NOT_RESOLVED" in msg or "ERR_INTERNET_DISCONNECTED" in msg:
                return "打不开网站（网络/代理异常），请检查后继续"
            if "ERR_CERT" in msg:
                return "证书错误（代理中间人证书没装），可在 Clash 里关掉「TUN 模式」或装证书后继续"
            return RETRY_PREFIX + f"打开页面失败：{type(exc).__name__}: {msg}"[:160]
        except Exception as exc:  # noqa: BLE001
            return RETRY_PREFIX + f"页面操作异常：{type(exc).__name__}: {exc}"[:160]

        # v15：白屏自愈 —— 空白超过 12 秒就重开页面，最多 3 次，绝不为此弹黄条
        for blank_try in range(3):
            reason = self._await_results(page, carrier, settings, label, numbers=numbers)
            if reason != "__blank__":
                return reason
            if blank_try == 2:
                return GIVEUP_PREFIX + f"页面连续白屏（{BLANK_RETRY_SECONDS:.0f} 秒内都没渲染出内容）"
            self._emit("log", {
                "level": "warn",
                "text": prefix + f"页面白屏，自动重新打开查询页（第 {blank_try + 1} 次）…",
            })
            try:
                if numbers:
                    carrier.open_batch(page, numbers)
                else:
                    carrier.open(page, job.tracking_no)
            except Exception:  # noqa: BLE001
                pass
        return GIVEUP_PREFIX + f"页面连续白屏（{BLANK_RETRY_SECONDS:.0f} 秒内都没渲染出内容）"

    def _results_ready(self, page, carrier, numbers=None) -> bool:
        """结果是不是已经出来了 —— 只认"真拿到东西"，不认页面长得像。"""
        try:
            if numbers:
                if carrier.parse_batch(page, numbers):
                    return True
            elif carrier.parse(page):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            if carrier.results_visible(page):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            body = safe_body_text(page)
            if carrier.looks_not_found(body):
                return True
            # v16 宽容判定：正文里同时出现"本批任意单号 + 状态词"就算结果到了。
            # 页面结构再陌生，只要货已经在正文里，就不该再等下去。
            low = body.lower()
            words = getattr(carrier, "result_words", ()) or ()
            if any(w in low for w in words):
                if numbers:
                    norm = normalize_number(body)
                    if any(normalize_number(n) in norm for n in numbers):
                        return True
                else:
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _await_results(self, page, carrier, settings: Settings, label: str,
                       numbers=None) -> str:
        """目标检测循环：结果 > 遮挡 > 验证码 > 10 秒重触发。"""
        prefix = f"[{label}] " if label else ""
        timeout_s = max(3.0, settings.result_timeout_ms / 1000.0)
        deadline = time.monotonic() + timeout_s
        retriggers = 0
        last_retrigger = time.monotonic()
        blank_since = None
        waited_challenge = False

        while True:
            if self._stop.is_set():
                raise Stopped()
            if self._results_ready(page, carrier, numbers):
                return ""
            # v20：USPS 白屏 + 控制台刚报 CORS → 疑似风控，弹黄条提示换节点/稍后重试
            cors = self._cors_reason(page, carrier)
            if cors:
                try:
                    body_now = (safe_body_text(page) or "").strip()
                except Exception:  # noqa: BLE001
                    body_now = ""
                try:
                    blank = carrier.is_blank_shell(page)
                except Exception:  # noqa: BLE001
                    blank = True
                if blank or len(body_now) < 80:
                    return cors
            if not self._pause.is_set():
                try:
                    if carrier.clear_blockers(page):
                        self._emit("log", {"level": "info",
                                           "text": prefix + "清掉了一个挡在页面上的浮层，继续等结果…"})
                        if self._results_ready(page, carrier, numbers):
                            return ""
                except Exception:  # noqa: BLE001
                    pass
            # 白屏计时（USPS 的 SPA 会先吐一个空壳）
            try:
                if carrier.is_blank_shell(page):
                    if blank_since is None:
                        blank_since = time.monotonic()
                    elif time.monotonic() - blank_since >= BLANK_RETRY_SECONDS:
                        return "__blank__"
                else:
                    blank_since = None
            except Exception:  # noqa: BLE001
                blank_since = None
            # 验证码：先让它自己过（Turnstile 多数 10~30 秒），过不了才算需要人
            challenge = None
            try:
                challenge = detect_challenge(page)
            except Exception:  # noqa: BLE001
                challenge = None
            if challenge:
                if not waited_challenge and wait_challenge_clear(page, CLOUDFLARE_GRACE_MS):
                    waited_challenge = True
                    self._emit("log", {"level": "ok", "text": prefix + "验证页自己通过了，继续读取…"})
                    if self._results_ready(page, carrier, numbers):
                        return ""
                    continue
                return challenge
            # 10 秒没动静就再触发一次提交（最多 3 次）
            if (retriggers < 3
                    and time.monotonic() - last_retrigger >= 10.0
                    and time.monotonic() < deadline):
                what = ""
                try:
                    what = carrier.retrigger(page) or ""
                except Exception:  # noqa: BLE001
                    what = ""
                retriggers += 1
                last_retrigger = time.monotonic()
                if what:
                    self._emit("log", {
                        "level": "info",
                        "text": prefix + f"10 秒没动静，用「{what}」重新触发了一次提交",
                    })
            if time.monotonic() >= deadline:
                break
            page.wait_for_timeout(500)

        if self._results_ready(page, carrier, numbers):
            return ""
        try:
            challenge = detect_challenge(page)
        except Exception:  # noqa: BLE001
            challenge = None
        if challenge:
            return challenge
        cors = self._cors_reason(page, carrier)
        if cors:
            return cors
        reason = f"等了 {timeout_s:.0f} 秒还没出现物流轨迹"
        if retriggers <= 0:
            # 一次都没机会重触发（比如页面还没渲染完就超时了）→ 保留人工路径
            return reason
        return GIVEUP_PREFIX + f"等了 {timeout_s:.0f} 秒、重触发 {retriggers} 次仍没出结果"

    def _focus_browser(self, page, windows=None) -> None:
        """只把出问题的那一个浏览器窗口还原到原来的大小并置前。

        v20：以前调 win_focus.restore_tracked() 会恢复全局所有浏览器窗口并强制
        最大化 —— 一条通道弹人工提示，其它通道的办公窗口全被放大。现在只动
        传进来的这个会话的窗口，而且绝不再强制最大化。
        """
        try:
            handles = set(windows or ())
            if handles:
                win_focus.restore(handles)
        except Exception:  # noqa: BLE001
            pass
        try:
            if page is not None:
                page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass

    def _human_resolve(self, page, carrier, reason: str, settings: Settings,
                       label: str = "", numbers=None, session=None) -> str:
        """挂起，等用户在浏览器里处理完再回来复读页面。

        返回：
          "ok"     = 验证过了，结果已经在页面上（直接解析）
          "refill" = 验证过了，但页面没有结果（重新输入单号再查一次）
          "skip"   = 用户主动点了「跳过」
          ""       = 多轮仍不通过
        """
        prefix = f"[{label}] " if label else ""
        windows = session.windows if session is not None else None
        for rnd in range(1, settings.max_human_rounds + 1):
            hint = reason if rnd == 1 else f"复查仍未通过（{reason}）"
            action = self._ask_human(
                hint, rnd, settings.max_human_rounds, label=label, page=page, windows=windows
            )
            if action == "skip":
                return "skip"
            page.wait_for_timeout(800)
            # 结果优先：哪怕验证码框还飘在上面，只要拿到轨迹就立刻收下
            try:
                if self._results_ready(page, carrier, numbers):
                    self._emit("log", {"level": "ok", "text": prefix + "人工验证已通过，继续读取当前页面…"})
                    return "ok"
            except Exception:  # noqa: BLE001
                pass
            if detect_challenge(page) is None:
                self._emit("log", {"level": "ok", "text": prefix + "拦截已解除，重新输入单号再查一次…"})
                return "refill"
            self._emit("log", {"level": "warn", "text": prefix + "页面上仍然看不到轨迹，请确认验证是否真的完成了"})
        return ""

    def _ask_human(self, reason: str, rnd: int, max_rounds: int,
                   label: str = "", page=None, windows=None) -> str:
        """同一时刻只允许一个通道弹人工提示（多条通道会抢同一个浏览器窗口）。"""
        while not self._human_lock.acquire(timeout=0.2):
            if self._stop.is_set():
                raise Stopped()
        try:
            self._human_action = "continue"
            self._human_ready.clear()
            self._emit("need_human", {
                "reason": reason, "round": rnd, "max": max_rounds, "task": label,
            })
            if page is not None:
                self._focus_browser(page, windows)
            while not self._human_ready.wait(0.2):
                if self._stop.is_set():
                    raise Stopped()
                if self._focus_pending:
                    self._focus_pending = False
                    if page is not None:
                        self._focus_browser(page, windows)
            if self._human_action == "stop" or self._stop.is_set():
                raise Stopped()
            self._emit("human_cleared", {"task": label})
            # 人工处理完只把"这一个"浏览器窗口收回任务栏，其它通道不动
            try:
                handles = set(windows or ())
                if handles:
                    win_focus.minimize(handles)
            except Exception:  # noqa: BLE001
                pass
            return self._human_action
        finally:
            try:
                self._human_lock.release()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ 节流
    def _wait_if_paused(self) -> None:
        if not self._pause.is_set():
            return
        self._emit("state", {"state": "paused"})
        while self._pause.is_set():
            if self._stop.is_set():
                raise Stopped()
            time.sleep(0.2)
        self._emit("state", {"state": "running"})

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self._stop.is_set():
                raise Stopped()
            if self._pause.is_set():
                self._wait_if_paused()
                continue
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.25, remaining))
