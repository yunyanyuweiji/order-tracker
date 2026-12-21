# -*- coding: utf-8 -*-
"""自动更新：从 GitHub Releases 检查新版本、下载安装包并校验 SHA256。

设计约定：
- 只依赖标准库（urllib / hashlib），走 Windows 系统代理与系统证书；
- 检查更新 8 秒超时；失败返回中文人话原因，绝不抛到界面线程；
- 下载完做 SHA256 校验（优先用 GitHub Release asset 自带的 digest，
  其次找 SHA256SUMS 资产）；校验失败会删掉文件并报错；
- 只下载、不静默安装：下载完成后由界面提示，用户点「运行安装包」才
  调 os.startfile 启动安装向导（选项 B：手工确认安装）。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

# 当前程序版本（用于和远程 Release 比较）。改版本时记得同步 ui.BUILD_TAG。
APP_VERSION = "1.23.0"

GITHUB_REPO = "yunyanyuweiji/order-tracker"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"

USER_AGENT = f"OrderTracker-Updater/{APP_VERSION}"
CHECK_TIMEOUT = 8.0
DOWNLOAD_TIMEOUT = 30.0


@dataclass
class ReleaseInfo:
    """一次可用更新的全部信息（同时用于界面展示与下载）。"""

    version: str
    tag: str
    name: str
    notes: str
    page_url: str
    download_url: str
    file_name: str
    size: int
    sha256: str
    published_at: str = ""


def parse_version(raw: object) -> Tuple[int, ...]:
    """把 "1.0.1" / "v1.2" 解析成 (1, 0, 1)，非数字段直接忽略。"""
    text = str(raw or "").strip().lstrip("vV")
    parts = []
    for chunk in text.replace("-", ".").replace("_", ".").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts) or (0,)


def is_newer(remote: object, local: str = APP_VERSION) -> bool:
    """远程版本是否比本地新（逐段比较，缺失的段按 0 补齐）。"""
    a, b = parse_version(remote), parse_version(local)
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    return a > b


def _http_error_text(exc: urllib.error.HTTPError) -> str:
    code = getattr(exc, "code", 0)
    if code == 404:
        return "仓库里还没有发布版本（Release）或仓库地址不正确"
    if code in (403, 429):
        return "GitHub API 访问受限（可能有频率限制），请稍后再试"
    return f"GitHub 返回 HTTP {code}"


def _get_json(url: str, timeout: float) -> Tuple[Optional[dict], str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024)
    except urllib.error.HTTPError as exc:
        return None, _http_error_text(exc)
    except Exception as exc:  # noqa: BLE001  网络问题一律当"检查不到"
        return None, f"连不上更新服务器：{type(exc).__name__}: {exc}"[:220]
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as exc:  # noqa: BLE001
        return None, f"更新接口返回的不是合法 JSON：{exc}"[:220]
    if not isinstance(data, dict):
        return None, "更新接口返回格式异常"
    return data, ""


def _pick_installer(assets: list) -> Optional[dict]:
    """从 Release 资产里挑安装包：优先含 Setup 的 exe。"""
    exes = []
    for item in assets or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", ""))
        url = str(item.get("browser_download_url", ""))
        if name.lower().endswith(".exe") and url:
            exes.append(item)
    if not exes:
        return None
    for item in exes:
        if "setup" in str(item.get("name", "")).lower():
            return item
    for item in exes:
        if "物流异常单查询" in str(item.get("name", "")):
            return item
    return exes[0]


def _sha_from_checksum_asset(assets: list, file_name: str, timeout: float) -> str:
    """没有 asset.digest 时，尝试从同 Release 的 SHA256SUMS 文件里找哈希。"""
    for item in assets or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).lower()
        if "sha256" not in name and "checksum" not in name:
            continue
        url = str(item.get("browser_download_url", ""))
        if not url:
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read(256 * 1024).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.replace("\t", " ").split(None, 1)
            if len(parts) < 2:
                continue
            token = parts[0].lower().replace("sha256:", "").lstrip("*")
            target = parts[1].strip().lstrip("*")
            if target == file_name and len(token) == 64 and all(c in "0123456789abcdef" for c in token):
                return token
    return ""


def fetch_release(timeout: float = CHECK_TIMEOUT) -> Tuple[Optional[ReleaseInfo], str]:
    """拉取 GitHub 最新 Release。

    返回 (ReleaseInfo, "") 或 (None, 人话失败原因)。
    """
    data, reason = _get_json(RELEASES_API, timeout)
    if data is None:
        return None, reason

    tag = str(data.get("tag_name", "") or "").strip()
    if not tag:
        return None, "最新 Release 没有 tag_name 字段"
    version = tag.lstrip("vV")
    if not any(ch.isdigit() for ch in version):
        return None, f"Release 版本号无法识别：{tag}"

    assets = data.get("assets") or []
    asset = _pick_installer(assets)
    if asset is None:
        return None, f"v{version} 的 Release 里还没有上传 exe 安装包"

    file_name = str(asset.get("name", "Setup.exe"))
    url = str(asset.get("browser_download_url", ""))
    try:
        size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        size = 0

    sha = ""
    digest = str(asset.get("digest") or "").strip().lower()
    if digest.startswith("sha256:"):
        candidate = digest.split(":", 1)[1].strip()
        if len(candidate) == 64:
            sha = candidate
    if not sha:
        sha = _sha_from_checksum_asset(assets, file_name, timeout)

    info = ReleaseInfo(
        version=version,
        tag=tag,
        name=str(data.get("name", "") or f"v{version}"),
        notes=str(data.get("body", "") or ""),
        page_url=str(data.get("html_url", "") or RELEASES_PAGE),
        download_url=url,
        file_name=file_name,
        size=size,
        sha256=sha,
        published_at=str(data.get("published_at", "") or ""),
    )
    return info, ""


def _update_dir(dest_dir: Optional[str]) -> str:
    if dest_dir:
        return dest_dir
    root = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return os.path.join(root, "OrderTracker", "updates")


def download(url: str,
             dest_dir: Optional[str] = None,
             progress: Optional[Callable[[int, int], None]] = None,
             timeout: float = DOWNLOAD_TIMEOUT,
             expected_sha256: str = "",
             file_name: str = "") -> str:
    """流式下载安装包并校验（若提供哈希），返回本地完整路径。

    progress(已下载字节, 总字节) —— 总字节为 0 表示服务器没给 Content-Length。
    """
    target_dir = _update_dir(dest_dir)
    os.makedirs(target_dir, exist_ok=True)
    name = os.path.basename(file_name or url.split("?")[0]) or "Setup.exe"
    if not name.lower().endswith(".exe"):
        name += ".exe"
    path = os.path.join(target_dir, name)
    part = path + ".part"

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    hasher = hashlib.sha256()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                hasher.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except urllib.error.HTTPError as exc:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        raise RuntimeError(f"下载失败：{_http_error_text(exc)}") from exc
    except Exception:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        raise

    if not os.path.exists(part) or os.path.getsize(part) <= 0:
        try:
            if os.path.exists(part):
                os.remove(part)
        except OSError:
            pass
        raise RuntimeError("下载到的安装包是 0 字节")

    actual_sha = hasher.hexdigest()
    if expected_sha256:
        expected = expected_sha256.strip().lower()
        if actual_sha != expected:
            try:
                os.remove(part)
            except OSError:
                pass
            raise RuntimeError("安装包 SHA256 校验失败，下载文件已删除，请重试")

    os.replace(part, path)
    return path


def sha256_of(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def launch(path: str) -> None:
    """交给系统执行（会弹出安装向导，不会静默装）。"""
    os.startfile(path)  # type: ignore[attr-defined]  仅 Windows
