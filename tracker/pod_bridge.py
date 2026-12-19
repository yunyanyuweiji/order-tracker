# -*- coding: utf-8 -*-
"""Haloo POD 本地桥（127.0.0.1 HTTP）。

桌面程序点击「连接 POD」后启动本机 HTTP 服务；随程序分发的
Haloo POD 插件（v1.8.0+）会在后台轮询本地端口、完成握手，然后领取
「用这些物流单号去 POD 查询」的任务、在它自己的后台标签页里查询，
最后把订单行结果回传。桌面程序只负责排队/汇总/导出，不碰登录态。

安全要点：
  * 只绑定 127.0.0.1；
  * 带浏览器 Origin 头的请求必须是扩展来源（chrome-extension:// 等），
    普通网页的 fetch 会被拒绝；
  * 服务启动时探测服务名（/api/ping 的 service 字段），插件同样校验。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

SERVICE = "order-tracker-pod-bridge"
PROTOCOL = 1
MIN_PLUGIN_VERSION = "1.8.0"
DEFAULT_PORTS = tuple(range(47821, 47831))
_PLUGIN_PREFIXES = ("chrome-extension://", "moz-extension://", "safari-web-extension://")


def parse_version(text: str) -> tuple:
    parts = []
    for piece in str(text or "").strip().split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:4])


def version_ok(plugin_version: str, minimum: str = MIN_PLUGIN_VERSION) -> bool:
    return parse_version(plugin_version) >= parse_version(minimum)


class _BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, addr, handler, bridge):
        super().__init__(addr, handler)
        self.bridge = bridge


class _Handler(BaseHTTPRequestHandler):
    server_version = "OrderTrackerPODBridge/1.0"

    # ---- 基础工具 ---------------------------------------------------------
    def log_message(self, fmt, *args):  # noqa: A003 - 静音 HTTP 日志
        return

    @property
    def bridge(self):
        return self.server.bridge

    def _origin(self) -> str:
        return (self.headers.get("Origin") or "").strip()

    def _origin_allowed(self) -> bool:
        origin = self._origin()
        if not origin:
            return True  # 非浏览器客户端（本机脚本/测试）
        return origin.startswith(_PLUGIN_PREFIXES)

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        origin = self._origin()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", origin if origin else "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:  # noqa: BLE001 - 浏览器断开
            pass

    def _read_json(self) -> Optional[dict]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 5 * 1024 * 1024:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None

    # ---- HTTP 方法 --------------------------------------------------------
    def do_OPTIONS(self):  # noqa: N802
        if not self._origin_allowed():
            self._send_json(403, {"ok": False, "error": "origin_not_allowed"})
            return
        self.send_response(204)
        origin = self._origin()
        self.send_header("Access-Control-Allow-Origin", origin if origin else "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str):
        if not self._origin_allowed():
            self._send_json(403, {"ok": False, "error": "origin_not_allowed"})
            return
        try:
            from urllib.parse import parse_qs, urlparse

            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            if method == "GET" and path == "/api/ping":
                self.bridge._touch()
                self._send_json(200, self.bridge.info())
                return
            if method == "POST" and path == "/api/hello":
                data = self._read_json()
                if data is None:
                    self._send_json(400, {"ok": False, "error": "bad_json"})
                    return
                status, payload = self.bridge._handle_hello(data)
                self._send_json(status, payload)
                return
            if method == "GET" and path == "/api/poll":
                wait = 0.0
                try:
                    wait = float((query.get("wait") or ["0"])[0])
                except (TypeError, ValueError):
                    wait = 0.0
                wait = max(0.0, min(wait, 25.0))
                self.bridge._touch()
                task = self.bridge._poll_for_task(wait)
                self._send_json(200, {"ok": True, "task": task, "service": SERVICE})
                return
            if method == "POST" and path == "/api/progress":
                data = self._read_json()
                if data is None:
                    self._send_json(400, {"ok": False, "error": "bad_json"})
                    return
                self.bridge._touch()
                self.bridge._handle_progress(data)
                self._send_json(200, {"ok": True})
                return
            if method == "POST" and path == "/api/result":
                data = self._read_json()
                if data is None:
                    self._send_json(400, {"ok": False, "error": "bad_json"})
                    return
                self.bridge._touch()
                status, payload = self.bridge._handle_result(data)
                self._send_json(status, payload)
                return
            self._send_json(404, {"ok": False, "error": "not_found"})
        except Exception as exc:  # noqa: BLE001
            try:
                self._send_json(500, {"ok": False, "error": f"bridge_error: {exc}"})
            except Exception:  # noqa: BLE001
                pass


class PodBridge:
    """本机桥服务；线程安全。事件通过 on_event(kind, payload) 回调派发：
    kind ∈ {"pod_status", "pod_task", "pod_progress", "pod_done"}。
    """

    def __init__(self, on_event: Callable[[str, dict], None],
                 host: str = "127.0.0.1",
                 ports: tuple = DEFAULT_PORTS,
                 app_version: str = "",
                 min_plugin_version: str = MIN_PLUGIN_VERSION,
                 hello_timeout: float = 75.0):  # MV3 后台休眠时最多等一次 30 秒 alarm 唤醒，留足余量
        self.on_event = on_event
        self.host = host
        self.ports = tuple(ports)
        self.app_version = app_version
        self.min_plugin_version = min_plugin_version
        self.hello_timeout = hello_timeout

        self._cond = threading.Condition()
        self._server: Optional[_BridgeServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port: Optional[int] = None
        self._stopped = False

        self._tasks: dict = {}
        self._queue: deque = deque()

        self._plugin: Optional[dict] = None
        self._plugin_last_seen = 0.0
        self._hello_event = threading.Event()
        self._hello_rejected = ""
        self._reject_emitted = False

    # ---- 属性 -------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def port(self) -> Optional[int]:
        return self._port

    @property
    def plugin(self) -> Optional[dict]:
        return dict(self._plugin) if self._plugin else None

    # ---- 回调/状态 --------------------------------------------------------
    def _emit(self, kind: str, payload: dict):
        try:
            self.on_event(kind, payload)
        except Exception:  # noqa: BLE001
            pass

    def _touch(self):
        self._plugin_last_seen = time.time()

    def plugin_alive(self, max_idle: float = 90.0) -> bool:
        if not self._plugin or not self._plugin_last_seen:
            return False
        return (time.time() - self._plugin_last_seen) <= max_idle

    def info(self) -> dict:
        return {
            "ok": True,
            "service": SERVICE,
            "protocol": PROTOCOL,
            "appVersion": self.app_version,
            "minPluginVersion": self.min_plugin_version,
        }

    # ---- 生命周期 ---------------------------------------------------------
    def start(self) -> dict:
        with self._cond:
            if self._server is not None:
                return {"ok": True, "port": self._port, "service": SERVICE, "protocol": PROTOCOL}
            server = None
            for port in self.ports:
                try:
                    server = _BridgeServer((self.host, port), _Handler, self)
                    self._port = port
                    break
                except OSError:
                    continue
            if server is None:
                raise OSError("本地桥端口 47821-47830 都被占用")
            self._server = server
            self._stopped = False
            thread = threading.Thread(
                target=self._serve, args=(server,), daemon=True,
                name=f"pod-bridge-{self._port}",
            )
            self._thread = thread
            thread.start()
            port = self._port
        self._emit("pod_status", {"state": "ready", "port": port})
        return {"ok": True, "port": port, "service": SERVICE, "protocol": PROTOCOL}

    def _serve(self, server: _BridgeServer):
        try:
            server.serve_forever(poll_interval=0.25)
        except Exception:  # noqa: BLE001 - 退出时忽略
            pass
        finally:
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
            server = self._server
            self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass

    # ---- 握手 -------------------------------------------------------------
    def connect_async(self, timeout: Optional[float] = None):
        """后台线程：起桥服务并等待符合要求的插件来握手。

        结果都以 pod_status 事件返回：
          ready -> (connected | incompatible)
        """
        timeout = self.hello_timeout if timeout is None else float(timeout)

        def _work():
            try:
                self.start()
            except Exception as exc:  # noqa: BLE001
                self._emit("pod_status", {"state": "error", "error": str(exc)})
                return
            if self._plugin:
                self._emit("pod_status", {"state": "connected", "port": self._port, "plugin": self.plugin})
                return
            got = self._hello_event.wait(timeout)
            if self._plugin:
                return  # connected 已由 _handle_hello 发出
            if got and self._hello_rejected:
                return  # incompatible 已由 _handle_hello 发出
            self._emit("pod_status", {
                "state": "incompatible",
                "port": self._port,
                "reason": "no_response",
            })

        threading.Thread(target=_work, daemon=True, name="pod-bridge-connect").start()

    def _handle_hello(self, data: dict):
        plugin_info = {
            "pluginVersion": str(data.get("pluginVersion") or "").strip(),
            "protocol": data.get("protocol"),
            "extension": str(data.get("extension") or ""),
        }
        version = plugin_info["pluginVersion"]
        protocol = plugin_info["protocol"]
        bad_version = not version_ok(version, self.min_plugin_version)
        bad_protocol = protocol != PROTOCOL
        if bad_version or bad_protocol:
            reason = "协议版本不匹配" if bad_protocol and not bad_version else "插件版本过低或无效"
            self._hello_rejected = reason
            self._hello_event.set()
            # 同一个旧插件会反复来握手：只提醒界面一次，避免弹窗刷屏
            if not self._reject_emitted:
                self._reject_emitted = True
                self._emit("pod_status", {
                    "state": "incompatible",
                    "port": self._port,
                    "reason": reason,
                    "plugin": plugin_info,
                })
            return 200, {
                "ok": False,
                "error": "plugin_incompatible",
                "minPluginVersion": self.min_plugin_version,
                "protocol": PROTOCOL,
            }
        already = self._plugin is not None
        self._reject_emitted = False
        self._plugin = plugin_info
        self._touch()
        self._hello_event.set()
        if not already:
            self._emit("pod_status", {
                "state": "connected",
                "port": self._port,
                "plugin": plugin_info,
            })
        return 200, {
            "ok": True,
            "service": SERVICE,
            "protocol": PROTOCOL,
            "appVersion": self.app_version,
        }

    # ---- 任务队列 ---------------------------------------------------------
    def _poll_for_task(self, wait: float) -> Optional[dict]:
        deadline = time.monotonic() + max(0.0, wait)
        task = None
        with self._cond:
            while not self._queue and not self._stopped:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            if self._queue and not self._stopped:
                task = self._queue.popleft()
        if task is not None:
            self._touch()
            self._emit("pod_task", {
                "taskId": task["taskId"],
                "count": len(task["numbers"]),
            })
        return task

    def submit_task(self, numbers) -> str:
        clean = []
        seen = set()
        for raw in numbers or []:
            text = str(raw or "").strip()
            if text and text not in seen:
                seen.add(text)
                clean.append(text)
        task_id = uuid.uuid4().hex[:12]
        task = {"taskId": task_id, "numbers": clean}
        with self._cond:
            self._tasks[task_id] = task
            self._queue.append(task)
            self._cond.notify_all()
        return task_id

    def pending_count(self) -> int:
        with self._cond:
            return len(self._queue)

    def _handle_progress(self, data: dict):
        task_id = str(data.get("taskId") or "")
        if task_id and task_id not in self._tasks:
            return
        self._emit("pod_progress", {
            "taskId": task_id,
            "done": data.get("done"),
            "total": data.get("total"),
            "message": str(data.get("message") or ""),
        })

    def _handle_result(self, data: dict):
        task_id = str(data.get("taskId") or "")
        with self._cond:
            task = self._tasks.pop(task_id, None)
        if task is None:
            return 404, {"ok": False, "error": "unknown_task"}
        rows = data.get("rows") if isinstance(data.get("rows"), list) else []
        missing = data.get("missing") if isinstance(data.get("missing"), list) else []
        errors = data.get("errors") if isinstance(data.get("errors"), list) else []
        ok = bool(data.get("ok"))
        payload = {
            "taskId": task_id,
            "ok": ok,
            "rows": rows,
            "missing": [str(x) for x in missing],
            "error": str(data.get("error") or ""),
            "errors": [str(x) for x in errors],
            "numbers": list(task["numbers"]),
        }
        self._touch()
        self._emit("pod_done", payload)
        return 200, {"ok": True}
