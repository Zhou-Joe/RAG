"""
OCR + 向量化流水线引擎。

处理一份普通上传的 Document：
  1. MD/TXT → 直接读取
  2. PDF    → 调 MinerU API（submit→poll→fetch）→ Markdown
  3. 切块   → section-aware 分块（复用父项目逻辑）
  4. 向量化 → embedding → 写入该 KB 的 Chroma collection

异步执行：process_document() 在后台线程中调用。
自动采集生成的文档仅保存 Markdown 供追踪表 AI 提炼，不写入向量索引。
"""
from __future__ import annotations

import base64 as _base64
import contextlib
import html
import io
import json
import logging
import hashlib
import os
import re
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
from urllib.parse import urlsplit

# 让 FOS_RAG 能复用父项目的切块逻辑
_PARENT = Path(__file__).resolve().parent.parent.parent
if str(_PARENT) not in sys.path:
    sys.path.insert(0, str(_PARENT))

from langchain_chroma import Chroma  # noqa: E402
from langchain_core.documents import Document as LCDocument  # noqa: E402
from langchain_text_splitters import RecursiveCharacterTextSplitter  # noqa: E402

from django.conf import settings  # noqa: E402

from .config import (  # noqa: E402
    embedding_settings,
    mineru_settings,
    retrieval_settings,
)
from .md2html import md_to_html  # noqa: E402


# ------------------------------------------------------------------
# MinerU OCR（PDF → Markdown）
# ------------------------------------------------------------------
def _mineru_headers() -> dict[str, str]:
    h: dict[str, str] = {"Accept": "application/json"}
    key = mineru_settings()["api_key"]
    if key:
        h["Authorization"] = f"Bearer {key}"
    return h


# MinerU 要求文件名只含 [a-zA-Z0-9._-]，3–512 字符，且以合法字符开头。
# 上传文件名常含中文/空格/特殊符号（如 "大型游乐设施…报告.pdf"），会被拒绝。
def _mineru_safe_name(raw: str) -> str:
    """把任意文件名转成 MinerU 可接受的 ASCII 名称，保留扩展名并保证唯一。"""
    stem = Path(raw).stem
    ext = Path(raw).suffix.lower() or ".pdf"
    # 非法字符 → 下划线，再去掉开头不合法字符
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", stem)
    safe = re.sub(r"^[^a-zA-Z0-9]+", "", safe)
    # 压缩连续下划线/点
    safe = re.sub(r"[_\-.]{2,}", "_", safe).strip("._-") or "doc"
    # 加短后缀保证唯一 & 最小长度 ≥3
    suffix = "_" + os.urandom(3).hex()
    # 截断到给扩展名留出空间（512 上限）
    max_stem = 512 - len(ext) - len(suffix)
    safe = safe[:max_stem]
    return f"{safe}{suffix}{ext}"


# MinerU 4.x 的 markdown 把插图内联为 data URL；此处匹配 ![alt](data:...)
_DATAURL_IMG_RE = re.compile(r"!\[([^\]]*)\]\(data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=]+)\)")


def _image_name(mime: str, b64: str) -> str:
    """图片 data URL → 内容哈希文件名（与直传照片/旧版 MinerU 约定一致，幂等）。"""
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(mime, "jpg")
    return hashlib.sha256(_base64.b64decode(b64)).hexdigest() + "." + ext


def _mineru_upload(client: httpx.Client, api_base: str, raw: bytes, safe_name: str) -> str:
    """大文件走 uploads 三步流程（inline 限 1MB）：登记 → 传内容 → 完成拿 file_id。

    同内容（sha256）重复上传时，服务端直接返回已完成状态（后续 PUT/complete
    报 409），此时回查 upload 拿其 file 复用。
    """
    r = client.post(f"{api_base}/v1/uploads", json={
        "filename": safe_name, "bytes": len(raw), "mime_type": "application/pdf",
        "purpose": "parse", "sha256sum": hashlib.sha256(raw).hexdigest(),
    }, headers=_mineru_headers(), timeout=120)
    r.raise_for_status()
    up = r.json()
    if not (up.get("file") or {}).get("id"):
        uid = up["id"]
        rc = client.put(f"{api_base}/v1/uploads/{uid}/content", content=raw,
                        headers={**_mineru_headers(), "Content-Type": "application/octet-stream"},
                        timeout=1800)
        if rc.status_code == 200:
            r2 = client.post(f"{api_base}/v1/uploads/{uid}/complete", json={},
                             headers=_mineru_headers(), timeout=120)
            r2.raise_for_status()
            up = r2.json()
        elif rc.status_code != 409:  # 409=同内容已传完，走回查
            rc.raise_for_status()
        if not (up.get("file") or {}).get("id"):
            up = client.get(f"{api_base}/v1/uploads/{uid}",
                            headers=_mineru_headers(), timeout=30).json()
    fid = (up.get("file") or {}).get("id")
    if not fid:
        raise RuntimeError(f"MinerU 上传未返回 file: {str(up)[:200]}")
    return fid


# ------------------------------------------------------------------
# MinerU 协议适配：4.0.x File API 与 4.1.x Tasks API
# ------------------------------------------------------------------
# 4.0.12 与 4.1.x 的 v1 接口互不兼容（4.1.0 删掉了 /v1/file_parse、/v1/uploads*
# 和 /v1/tasks/{id}/result，output_formats 也从 markdown|middle_json|
# structured_content|zip 改成 default|docx|html|latex），但 4.1 的 "default"
# 产物包里仍然是 markdown.md + structured_content.json，内容结构一模一样。
# 因此只在「传输层」分叉，探测一次版本后各走各的，产物统一交给
# _mineru_finalize，落盘/溯源/红圈定位的下游完全不变。
#   4.0.x：inline(≤1MB) 或 /v1/uploads 换 file_id → POST /v1/file_parse
#          → GET /v1/tasks/{id} 轮询 → GET /v1/tasks/{id}/result（JSON 内联产物）
#   4.1.x：POST /v1/tasks 声明文件 → PUT 响应里的 upload.url 传字节
#          → GET /v1/tasks/{id} 轮询 → GET files[0].result_url 下载 result.zip
_MINERU_TIMEOUT = 7200            # 单次请求的兜底超时（大 PDF 解析很慢）
_MINERU_POLL_SECONDS = 6          # 轮询间隔（测试里改成 0 免等待）
_MINERU_MAX_WAIT = 7200           # 一份 PDF 的 OCR 等待上限
_MINERU_INLINE_MAX = 900_000      # 4.0 的 inline 上限是 1048576 字节，留点余量
_MINERU_LEASE_HEADER = "X-MinerU-Task-Lease-Seconds"
_MINERU_LEASE_SECONDS = 3600      # 4.1 结果租约：排队久/下载慢时别被服务端清掉
_MINERU_PENDING = {"waiting-file", "pending", "queued", "running"}
_MINERU_DONE = {"completed", "partial"}
_MINERU_BAD = {"failed", "canceled", "expired"}
# 测试注入点：替换成 httpx.MockTransport 即可离线跑完整 OCR 协议
_MINERU_TRANSPORT: Any = None
# api_base → (探测时刻, 版本元组, 版本原文)：换服务后最多 5 分钟自动跟上
_MINERU_VERSION_TTL = 300
_MINERU_VERSION_CACHE: dict[str, tuple[float, tuple[int, int], str]] = {}


def _mineru_client(timeout: float = _MINERU_TIMEOUT) -> httpx.Client:
    return httpx.Client(timeout=timeout, transport=_MINERU_TRANSPORT)


def _mineru_version_tuple(raw: str) -> tuple[int, int] | None:
    """'4.1.7' / 'mineru-4.1' → (4, 1)；读不到版本号返回 None。"""
    m = re.search(r"(\d+)\.(\d+)", raw or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def _mineru_protocol(client: httpx.Client, api_base: str,
                     headers: dict | None = None, *, cache: bool = True) -> tuple[str, str]:
    """探测服务端版本 → ("tasks"|"file", 版本原文)。

    /v1/health 在 4.0/4.1 都返回 {"status":"ok","version":"x.y.z"}；
    4.1 的 /v1/models 还广告 mineru-<version> 虚拟模型，可作为第二信号。
    拿不到版本号时按 4.0 File API 处理（沿用旧实现「只看连通性、不校验响应体」
    的宽容行为）；明确低于 4.0 的服务直接报错，免得在 404 上绕一圈。
    """
    hit = _MINERU_VERSION_CACHE.get(api_base)
    if cache and hit and time.time() - hit[0] < _MINERU_VERSION_TTL:
        return ("tasks" if hit[1] >= (4, 1) else "file"), hit[2]

    h = headers or _mineru_headers()
    raw = ""
    first_error: Exception | None = None
    denied: int | None = None
    for path in ("/v1/health", "/v1/models"):
        try:
            r = client.get(f"{api_base}{path}", headers=h, timeout=10)
        except Exception as e:                       # 连不上：原样抛给调用方
            first_error = first_error or e
            continue
        if r.status_code in (401, 403):
            denied = denied or r.status_code
            continue
        if r.status_code >= 400:
            continue
        try:
            d = r.json()
        except Exception:
            continue
        raw = str(d.get("version") or "")
        if not _mineru_version_tuple(raw):
            data = d.get("data") or [{}]
            raw = str((data[0] or {}).get("id") or "")   # mineru-4.1.7
        if _mineru_version_tuple(raw):
            break
    ver = _mineru_version_tuple(raw)
    if ver is None:
        if first_error is not None:
            raise RuntimeError(f"无法连接 MinerU ({api_base}): {first_error}")
        if denied is not None:
            raise RuntimeError(
                f"MinerU 拒绝访问（HTTP {denied}）：请在站点配置里填写该服务的 API Key。")
        # 没任一个 /v1 端点报版本：很可能是 3.x（只有根 /health）。确认一下就明说，
        # 否则到 /v1/file_parse 上只拿得到一句没头没脑的 404。
        try:
            legacy = client.get(f"{api_base}/health", headers=h, timeout=8)
            legacy_raw = str((legacy.json() or {}).get("version") or "") if legacy.status_code < 400 else ""
            legacy_ver = _mineru_version_tuple(legacy_raw)
        except Exception:
            legacy_ver, legacy_raw = None, ""
        if legacy_ver is None:
            return "file", ""
        ver, raw = legacy_ver, legacy_raw
    if ver < (4, 0):
        raise RuntimeError(
            f"MinerU {raw} 不受支持：需要 4.0.x（File API）或 4.1.x（Tasks API）。"
            " 3.x 的 POST /tasks 表单接口已移除，请升级到 4.0.12 或 4.1.x。")
    if cache:
        _MINERU_VERSION_CACHE[api_base] = (time.time(), ver, raw)
    return ("tasks" if ver >= (4, 1) else "file"), raw


def mineru_probe(api_base: str = "", api_key: str = "") -> dict:
    """设置页「测试」：判定可达性与将使用的协议，并把版本报给界面。

    探测成功同时写入版本缓存，下一次 OCR 直接复用。版本号读不到时算连通但给
    warning：4.x 才会在 /v1/health 里报 version，老服务能连通却解不了 PDF。
    """
    base = (api_base or mineru_settings()["api_base"]).rstrip("/")
    h: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    try:
        with _mineru_client(timeout=15) as client:
            protocol, raw = _mineru_protocol(client, base, h)
    except Exception as e:
        msg = str(e)
        if "不受支持" in msg:
            return {"ok": False, "status": 200, "detail": msg[:200]}
        return {"ok": False, "status": None, "detail": "连接失败：" + msg[:160]}
    if not raw:
        return {"ok": True, "warning": True, "status": 200,
                "detail": "已连通，但未报告版本号，将按 4.0 File API 解析。"
                          "建议部署 MinerU 4.0.12 或 4.1.7。"}
    label = "Tasks API（4.1）" if protocol == "tasks" else "File API（4.0）"
    return {"ok": True, "status": 200, "version": raw, "protocol": protocol,
            "detail": f"MinerU {raw} 可达，PDF 将按 {label} 解析。"}


def _mineru_tier(client: httpx.Client, api_base: str, tier: str,
                 headers: dict | None = None) -> str:
    """4.1 服务端按 --tier 发布可用档位（auto 时未必开了 standard）。"""
    try:
        r = client.get(f"{api_base}/v1/tiers", headers=headers or _mineru_headers(), timeout=10)
        if r.status_code >= 400:
            return tier
        ids = {str((t or {}).get("id") or "") for t in (r.json().get("data") or [])}
    except Exception:
        return tier
    if not ids or tier in ids:
        return tier
    for cand in ("standard", "basic", "flash", "advanced"):
        if cand in ids:
            return cand
    return tier


def _mineru_wait(client: httpx.Client, api_base: str, task_id: str, d: dict,
                 headers: dict, on_progress=None) -> dict:
    """轮询到终态。4.0 用 queued/running，4.1 多了 waiting-file/pending，判定共用。"""
    waited = 0
    while (d.get("status") or "").lower() in _MINERU_PENDING and waited < _MINERU_MAX_WAIT:
        if on_progress and waited % 12 == 0:
            # 排队还是识别、服务侧任务号：显卡上没动静时，凭这行对到 MinerU 的日志
            queued = (d.get("status") or "").lower() != "running"
            on_progress(f"OCR {'排队' if queued else '识别'}中…"
                        f"（已等待 {waited}s · 服务任务 {task_id[:8] or '?'}）")
        time.sleep(_MINERU_POLL_SECONDS)
        waited += max(_MINERU_POLL_SECONDS, 1)
        rp = client.get(f"{api_base}/v1/tasks/{task_id}", headers=headers, timeout=30)
        rp.raise_for_status()
        d = rp.json()
    status = (d.get("status") or "unknown").lower()
    if status in _MINERU_BAD:
        raise RuntimeError(f"MinerU 任务失败: {d.get('error') or status}")
    if status not in _MINERU_DONE:
        raise RuntimeError(f"MinerU 任务状态异常: {status}")
    return d


def _mineru_fetch_file_api(client: httpx.Client, api_base: str, raw: bytes, safe_name: str,
                           tier: str, on_progress=None) -> tuple[str, dict | None, dict[str, bytes]]:
    """MinerU 4.0.x：/v1/file_parse 提交，/v1/tasks/{id}/result 取 JSON 内联产物。"""
    # 提交任务（小文件直接 200 完成，大文件 202 排队）。
    # ≤1MB 走 inline；超过走 uploads 流程（服务端 inline 上限 1048576 字节）。
    if len(raw) <= _MINERU_INLINE_MAX:
        source = {"type": "inline", "name": safe_name,
                  "data": _base64.b64encode(raw).decode()}
    else:
        source = {"type": "file_id",
                  "file_id": _mineru_upload(client, api_base, raw, safe_name)}
        # 上传完成即视为进入 OCR 阶段：大文件的解析在 POST 内同步进行，
        # 可能耗时数分钟，不能让阶段一直停在「正在提交」
        if on_progress:
            on_progress("OCR 识别中…（大文件解析可能需要几分钟）")
    body = {
        "files": [{"source": source}],
        "tier": tier,
        "output_formats": ["markdown", "structured_content"],
    }
    r = client.post(f"{api_base}/v1/file_parse", json=body, headers=_mineru_headers(), timeout=7200)
    if r.status_code >= 400:
        # 带上服务端错误详情（如 inline 超限/文件损坏），而非干巴巴的 400
        raise RuntimeError(f"MinerU 提交失败 HTTP {r.status_code}: {r.text[:300]}")
    d = r.json()
    task_id = d.get("task_id") or ""
    if not task_id:
        raise RuntimeError(f"MinerU 未返回 task_id: {d}")

    d = _mineru_wait(client, api_base, task_id, d, _mineru_headers(), on_progress)

    if on_progress:
        on_progress("正在获取 OCR 结果…")
    # 轮询响应的 files[].content 是空壳（同步小文件除外），完整产物在 /result
    if not ((d.get("files") or [{}])[0].get("content") or {}).get("markdown"):
        r3 = client.get(f"{api_base}/v1/tasks/{task_id}/result",
                        headers=_mineru_headers(), timeout=1800)
        if r3.status_code >= 400:
            raise RuntimeError(f"MinerU 取结果失败 HTTP {r3.status_code}: {r3.text[:300]}")
        d = r3.json()
    files = d.get("files") or []
    fentry = files[0] if files else {}
    if fentry.get("status") == "failed":
        raise RuntimeError(f"MinerU 解析失败: {fentry.get('error')}")
    content = fentry.get("content") or {}
    md = content.get("markdown") or ""
    sc = content.get("structured_content") or None
    if not md and not sc:
        raise RuntimeError("MinerU 结果中无 markdown")
    return md, sc, {}


def _mineru_zip_member(z: "zipfile.ZipFile", target: str) -> bytes | None:
    """按文件名（忽略所在目录）取 zip 成员。"""
    low = target.lower()
    for n in z.namelist():
        if not n.endswith("/") and n.lower().rsplit("/", 1)[-1] == low:
            return z.read(n)
    return None


def _mineru_read_result_zip(blob: bytes) -> tuple[str, dict | None, dict[str, bytes]]:
    """解开 4.1 的 result.zip → (markdown, structured_content, 插图字节)。

    output_formats=["default"] 时服务端打包 markdown.md / middle_json.json /
    structured_content.json，插图既可能仍内联成 data URL，也可能落成 images/*
    成员——后者由 _mineru_finalize 兜底改写成 ![](images/<内容哈希>.jpg)。
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as e:
        raise RuntimeError(f"MinerU 结果不是可解压的产物包（{len(blob)} 字节）: {e}")
    md, sc, assets = "", None, {}
    named = {"markdown.md", "middle_json.json", "structured_content.json"}
    with zf:
        b = _mineru_zip_member(zf, "markdown.md")
        if b:
            md = b.decode("utf-8", errors="replace")
        b = _mineru_zip_member(zf, "structured_content.json")
        if b:
            try:
                sc = json.loads(b.decode("utf-8", errors="replace"))
            except Exception:
                sc = None
        for n in zf.namelist():
            if n.endswith("/"):
                continue
            base = n.lower().rsplit("/", 1)[-1]
            if base in named or not base.endswith((".jpg", ".jpeg", ".png", ".webp")):
                continue
            assets.setdefault(base, zf.read(n))
    return md, sc, assets


def _mineru_fetch_tasks_api(client: httpx.Client, api_base: str, raw: bytes, safe_name: str,
                            tier: str, on_progress=None) -> tuple[str, dict | None, dict[str, bytes]]:
    """MinerU 4.1.x：POST /v1/tasks 声明 → 上传链接传字节 → 轮询 → 下载 result.zip。"""
    headers = {**_mineru_headers(), _MINERU_LEASE_HEADER: str(_MINERU_LEASE_SECONDS)}
    body = {
        # 4.1 取消了 inline：文件只能走任务自带的上传链接
        "files": [{"file_name": safe_name, "bytes": len(raw),
                   "sha256sum": hashlib.sha256(raw).hexdigest()}],
        "tier": tier,
        # markdown / structured_content 在 4.1 已不是合法档位，"default" 才会
        # 同时打包 markdown.md 与 structured_content.json
        "output_formats": ["default"],
    }
    r = client.post(f"{api_base}/v1/tasks", json=body, headers=headers, timeout=120)
    if r.status_code >= 400:
        raise RuntimeError(f"MinerU 建任务失败 HTTP {r.status_code}: {r.text[:300]}")
    d = r.json()
    task_id = d.get("task_id") or ""
    if not task_id:
        raise RuntimeError(f"MinerU 未返回 task_id: {d}")

    entry = (d.get("files") or [{}])[0]
    upload = entry.get("upload") or {}
    if upload.get("url"):
        if on_progress:
            on_progress("正在上传到 MinerU…")
        uh = {**_mineru_headers(), **(upload.get("headers") or {})}
        # 服务端会校验 Content-Length 与声明的 bytes 一致，httpx 自动带上
        rc = client.put(upload["url"], content=raw, headers=uh, timeout=1800)
        if rc.status_code >= 400:
            # 410=上传链接过期，409=任务已被取消/该文件已终态
            raise RuntimeError(f"MinerU 上传失败 HTTP {rc.status_code}: {rc.text[:300]}")
        rp = client.get(f"{api_base}/v1/tasks/{task_id}", headers=headers, timeout=30)
        rp.raise_for_status()
        d = rp.json()

    if on_progress:
        on_progress("OCR 识别中…")
    d = _mineru_wait(client, api_base, task_id, d, headers, on_progress)

    if on_progress:
        on_progress("正在获取 OCR 结果…")
    entry = ((d.get("files") or [{}])[0])
    if entry.get("status") == "failed":
        raise RuntimeError(f"MinerU 解析失败: {entry.get('error')}")
    url = entry.get("result_url") or ""
    if not url:
        raise RuntimeError(f"MinerU 未返回 result_url: {str(d)[:200]}")
    r3 = client.get(url, headers=_mineru_headers(), timeout=1800)
    if r3.status_code >= 400:
        raise RuntimeError(f"MinerU 取结果失败 HTTP {r3.status_code}: {r3.text[:300]}")
    md, sc, assets = _mineru_read_result_zip(r3.content)
    if not md and not sc:
        raise RuntimeError("MinerU 结果包中没有 markdown.md / structured_content.json")
    return md, sc, assets


def _mineru_finalize(md: str, sc: dict | None,
                     assets: dict[str, bytes] | None = None) -> tuple[str, dict[str, str], list | None]:
    """两种协议的产物 → 统一的 (md, images, content_list)。

    - 插图：data URL 或 4.1 zip 里的 images/* 成员，一律改写成
      ![](images/<内容哈希>.jpg) 并收集 images dict——与直传照片/旧版 MinerU
      的产物形状一致，落盘/溯源/权限视图全链路复用；
    - content_list 由 structured_content（pages→blocks）摊平而来，每条带
      page_idx + 0-1000 归一化 bbox，供 chunk 溯源与红圈定位。
    """
    images: dict[str, str] = {}

    # 4.1 的 zip 插图：按文件名备用（md 里是相对引用时才有用）
    asset_urls: dict[str, str] = {}
    for name, data in (assets or {}).items():
        mime = {"png": "image/png", "webp": "image/webp"}.get(
            name.rsplit(".", 1)[-1].lower(), "image/jpeg")
        asset_urls[name.lower()] = f"data:{mime};base64," + _base64.b64encode(data).decode()

    def _register(data_url: str) -> str:
        """data URL → images/<内容哈希>.<ext>，并登记到 images。"""
        m = re.match(r"data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=]+)", data_url)
        if not m:
            return ""
        name = _image_name(m.group(1), m.group(2))
        images.setdefault(name, data_url)
        return name

    # 插图：md 内联 data URL → images/<哈希> 引用，并收集 images dict
    def _to_hash_ref(m: "re.Match") -> str:
        mime, data = m.group(2), m.group(3)
        name = _image_name(mime, data)
        images.setdefault(name, f"data:{mime};base64,{data}")
        return f"![{m.group(1)}](images/{name})"

    md = _DATAURL_IMG_RE.sub(_to_hash_ref, md)

    # 4.1 未内联时的相对引用：![..](images/xxx.jpg) → 内容哈希名
    if asset_urls:
        def _rel_ref(m: "re.Match") -> str:
            alt, tgt = m.group(1), m.group(2).strip().strip("<>").split()[0]
            if tgt.startswith("data:") or tgt.startswith("http"):
                return m.group(0)
            url = asset_urls.get(tgt.lower().rsplit("/", 1)[-1])
            name = _register(url) if url else ""
            return f"![{alt}](images/{name})" if name else m.group(0)

        md = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _rel_ref, md)

    # structured_content → 旧版 content_list 形状（provenance._locate_blocks 消费）。
    # 4.x 的 bbox 是 0-1 归一化，旧版为 0-1000：统一放大保持红圈定位比例。
    content_list: list = []
    for page in (sc or {}).get("pages") or []:
        pidx = page.get("page_idx")
        for blk in page.get("blocks") or []:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type") or "text"
            bbox = blk.get("bbox")
            if isinstance(bbox, (list, tuple)) and bbox and all(
                isinstance(v, (int, float)) and v <= 1.0001 for v in bbox
            ):
                bbox = [round(float(v) * 1000, 2) for v in bbox]
            entry: dict = {"type": btype, "page_idx": pidx, "bbox": bbox}
            if btype in ("image", "chart"):
                src = blk.get("image_source") or ""
                if src not in ("", None) and not src.startswith("data:"):
                    src = asset_urls.get(str(src).lower().rsplit("/", 1)[-1], "") or src
                name = _register(src) if src.startswith("data:") else ""
                if name:
                    entry["img_path"] = f"images/{name}"
                content_list.append(entry)
                continue
            c = blk.get("content")
            if isinstance(c, str):
                entry["text"] = c
            elif isinstance(c, dict):
                # 表格等结构化 content：html → 旧版 table_body，caption 列表透传
                if c.get("html"):
                    entry["table_body"] = c["html"]
                cap = c.get("caption") or c.get("table_caption")
                if isinstance(cap, list) and cap:
                    entry["table_caption"] = cap
                elif isinstance(cap, str) and cap:
                    entry["table_caption"] = [cap]
            else:
                for k in ("text", "table_body"):
                    if blk.get(k):
                        entry[k] = blk[k]
            content_list.append(entry)

    return md, images, content_list or None


def parser_health() -> dict:
    """平台共享解析服务的 /health 原样带回（它的 base 带 /v1，体检在根路径）。

    排查「解析中」卡住要看它：device 是不是 cpu、queued 有没有堆、
    server_restarts 是否在涨——一涨就是在跑的任务丢了。
    """
    base = (os.environ.get("AIGAME_PARSE_BASE") or "").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    if not base:
        return {"error": "AIGAME_PARSE_BASE 未配置"}
    try:
        with _mineru_client(timeout=5) as client:
            return client.get(f"{base}/health", timeout=5).json()
    except Exception as exc:  # noqa: BLE001 - 体检对任何异常都给结论，而不是把调用方带崩
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}


_AIGAME_POLL_SECONDS = 5    # 平台契约：5 秒轮一次，不要 1 秒
_AIGAME_MAX_BLIPS = 24      # 连续 24 次（约 2 分钟）轮不上就当解析服务没回来


def _ocr_pdf_aigame(pdf_path: Path, on_progress=None) -> tuple[str, dict[str, str], list | None]:
    """比赛工作站共享文档解析 API（AIGAME_PARSE_BASE）适配层。

    协议与 MinerU 4.x 任务 API 不同：POST /parse（multipart）→ {"id"}；
    GET /jobs/{id} 每 5 秒轮询（平台契约要求）；done 后 GET /jobs/{id}/markdown
    取全文。平台只回 Markdown 文本——无图片/结构化产物，插图与页级溯源
    按缺省降级（chunk 正常入库，证据面板无红圈定位）。
    这个共享服务全比赛共用、跑在 CPU 上，且常因内存超限被重启（实测 /health 里
    server_restarts=48）：服务一重启任务就没了，之后查任务是 404——立刻报错让重试，
    不能拿着丢掉的任务号白轮满 60 分钟（2026-11-27 的「解析中」卡住就是这么来的）。
    """
    base = (os.environ.get("AIGAME_PARSE_BASE") or "").rstrip("/")
    key = os.environ.get("AIGAME_KEY") or mineru_settings().get("api_key") or ""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    raw = pdf_path.read_bytes()
    with _mineru_client() as client:
        if on_progress:
            on_progress("正在提交到文档解析服务…")
        r = client.post(
            f"{base}/parse", headers=headers,
            files={"file": (pdf_path.name, raw, "application/pdf")},
            timeout=600,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"文档解析提交失败 HTTP {r.status_code}: {r.text[:300]}")
        job = (r.json() or {}).get("id") or ""
        if not job:
            raise RuntimeError(f"文档解析未返回任务 id: {r.text[:200]}")
        deadline = time.monotonic() + 3600
        blips = 0
        while time.monotonic() < deadline:
            time.sleep(_AIGAME_POLL_SECONDS)  # 契约：5 秒轮一次，不要 1 秒
            if on_progress:
                on_progress("解析中…（长文档排队可能需要几分钟）")
            try:
                jp = client.get(f"{base}/jobs/{job}", headers=headers, timeout=60)
            except httpx.HTTPError:
                jp = None
            if jp is not None and jp.status_code == 404:
                raise RuntimeError(f"解析服务已重启、任务 {job[:8]} 丢失，可点重试重新提交")
            if jp is None or jp.status_code >= 500:
                blips += 1   # 服务正在重启：给它一会儿回来的时间，回来前轮不到结果
                if blips > _AIGAME_MAX_BLIPS:
                    raise RuntimeError("解析服务连续不可访问（可能在重启），可稍后点重试")
                continue
            jp.raise_for_status()
            blips = 0
            status = ((jp.json() or {}).get("status") or "").lower()
            if status in ("done", "succeeded", "success"):
                break
            if status in ("failed", "error", "cancelled"):
                raise RuntimeError(f"文档解析失败: {jp.text[:300]}")
        else:
            raise RuntimeError("文档解析超时（60 分钟）")
        md = client.get(f"{base}/jobs/{job}/markdown", headers=headers, timeout=300).text
    return md, {}, None


def _ocr_pdf(pdf_path: Path, on_progress=None) -> tuple[str, dict[str, str], list | None]:
    """调 MinerU 把 PDF 转为 Markdown，自动适配 4.0.x / 4.1.x 两套 v1 协议。

    返回 (md, images, content_list)，形状与协议无关，见 _mineru_finalize。
    on_progress: 可选回调 fn(str) → None，在上传与轮询时调用以更新进度描述。
    """
    if (os.environ.get("MINERU_API_MODE") or "").strip().lower() == "aigame":
        return _ocr_pdf_aigame(pdf_path, on_progress)
    api_base = mineru_settings()["api_base"].rstrip("/")
    # 旧 backend 取值映射到 4.x 的 tier：pipeline→standard、vlm→flash；
    # 也允许直接配置 flash/basic/standard/advanced。
    backend = (mineru_settings()["backend"] or "").strip().lower()
    tier = {"vlm": "flash", "pipeline": "standard"}.get(backend, backend or "standard")
    if tier not in {"flash", "basic", "standard", "advanced"}:
        tier = "standard"

    raw = pdf_path.read_bytes()
    safe_name = _mineru_safe_name(pdf_path.name)

    with _mineru_client() as client:
        protocol, ver = _mineru_protocol(client, api_base)
        if on_progress:
            on_progress(f"正在提交到 MinerU {ver or ''}…".rstrip())
        if protocol == "tasks":
            tier = _mineru_tier(client, api_base, tier)
            md, sc, assets = _mineru_fetch_tasks_api(client, api_base, raw, safe_name, tier, on_progress)
        else:
            md, sc, assets = _mineru_fetch_file_api(client, api_base, raw, safe_name, tier, on_progress)

    return _mineru_finalize(md, sc, assets)


def run_ocr(file_path: Path, file_type: str, on_progress=None) -> str:
    """提取文档的 Markdown 文本（兼容旧调用方，只要文本）。"""
    return run_ocr_with_images(file_path, file_type, on_progress)[0]


def run_ocr_with_images(file_path: Path, file_type: str, on_progress=None) -> tuple[str, dict[str, str], list | None]:
    """提取 Markdown + 文档图片 + 版面条目。

    MD/TXT → 直接读取（无图片）；PDF → 调 MinerU（return_images + content_list）；
    IMAGE → 直传照片标准化（EXIF 转正 + 缩放）后包装成单图文档。
    返回 (md, images, content_list)；images = {文件名: data:image/...;base64,...}，
    content_list 仅 PDF 有（chunk 溯源用；服务端未返回时为 None）。
    on_progress 仅对 PDF / 大图有效。
    """
    if file_type in ("md", "markdown", "txt"):
        if on_progress:
            on_progress("正在读取文本文件…")
        return file_path.read_text(encoding="utf-8", errors="ignore"), {}, None
    elif file_type in ("docx", "eml", "msg"):
        if on_progress:
            on_progress("正在读取 Word 或邮件文件…")
        from .document_formats import office_email_to_markdown
        md, images = office_email_to_markdown(file_path, file_type)
        return md, images, None
    elif file_type in ("csv", "tsv", "xlsx", "xlsm"):
        if on_progress:
            on_progress("正在读取电子表格…")
        from .spreadsheet_documents import spreadsheet_to_markdown
        return spreadsheet_to_markdown(file_path, file_type), {}, None
    elif file_type == "pdf":
        return _ocr_pdf(file_path, on_progress=on_progress)
    elif file_type == "image":
        md, images = _process_photo(file_path, on_progress=on_progress)
        return md, images, None
    else:
        raise ValueError(f"不支持的文件类型: {file_type}")


# 直传照片嵌入前的统一边长上限：手机原图动辄 4000px/5MB+，
# base64 后会撑爆 WeMM 请求；1568px 是主流多模态模型的常用输入档
_PHOTO_MAX_SIDE = 1568


def _process_photo(file_path: Path, on_progress=None) -> tuple[str, dict[str, str]]:
    """直传照片 → (md, images)，结构与 MinerU 的 PDF 输出一致，
    落盘/图片块索引/引用缩略图全部复用 PDF 插图链路。

    EXIF 转正（手机竖拍）→ 超 1568px 缩边 → JPEG 重编码 →
    以内容哈希命名（sha256，与 MinerU 约定相同，保证幂等）。
    md 里 caption 与图片同行：_image_chunks 剥掉图片语法后，
    剩余文本即该图片块的检索上下文。
    """
    from PIL import Image, ImageOps

    if on_progress:
        on_progress("正在处理图片…")
    with Image.open(file_path) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode != "RGB":
            bg = Image.new("RGB", im.size, (255, 255, 255))
            if im.mode in ("RGBA", "LA", "PA"):
                bg.paste(im, mask=im.convert("RGBA").split()[-1])
            else:
                bg.paste(im.convert("RGB"))
            im = bg
        if max(im.size) > _PHOTO_MAX_SIDE:
            im.thumbnail((_PHOTO_MAX_SIDE, _PHOTO_MAX_SIDE))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=88)
    raw = buf.getvalue()
    name = hashlib.sha256(raw).hexdigest() + ".jpg"
    b64 = _base64.b64encode(raw).decode()
    caption = f"照片上传：{Path(file_path).name}"
    return f"{caption} ![](images/{name})", {name: f"data:image/jpeg;base64,{b64}"}


# ------------------------------------------------------------------
# 文档图片落盘与 URL 重写
# 图片存 data/doc_images/<doc_id>/<hash>.jpg（不进 media/：
# media 由 Django 静态服务直接暴露，会绕过部门级访问控制；
# 读取统一走 /kb/doc/<id>/img/<name> 视图做权限校验）。
# ------------------------------------------------------------------
# （_base64 已在模块顶部导入）

# MinerU 图片名 = 内容哈希（sha256，64 位 hex）；兼容 32 位（md5）
_DOC_IMG_NAME_RE = re.compile(r"^[0-9a-f]{32}(?:[0-9a-f]{32})?\.(jpg|jpeg|png|webp)$", re.IGNORECASE)


def doc_image_dir(doc_id) -> Path:
    d = Path(settings.DATA_DIR) / "doc_images" / str(doc_id)
    return d


def save_doc_images(doc_id, images: dict[str, str]) -> int:
    """把 MinerU 返回的 base64 图片落盘。返回新写入的数量（已存在则跳过）。"""
    if not images:
        return 0
    d = doc_image_dir(doc_id)
    d.mkdir(parents=True, exist_ok=True)
    n = 0
    for name, data_url in images.items():
        if not _DOC_IMG_NAME_RE.fullmatch(name):
            continue  # 文件名不是内容哈希格式，防路径注入
        b64 = (data_url or "").split(",", 1)[-1]
        try:
            raw = _base64.b64decode(b64)
        except Exception:
            continue
        out = d / name
        if out.exists() and out.stat().st_size == len(raw):
            continue
        out.write_bytes(raw)
        n += 1
    return n


def rewrite_img_srcs(html: str, doc_id) -> str:
    """把 <img> 的相对图片引用 images/x.jpg 重写为受权限保护的视图 URL，
    并注入 loading=lazy + decoding=async（带图文档整页可达几十 MB，懒加载
    只拉视口内的）。幂等：绝对 src 不再重写、已带 loading 的不重复注入。"""
    if not html:
        return html
    prefix = f"/kb/doc/{doc_id}/img/"

    def _md_repl(m):
        return m.group(1) + prefix + m.group(2) + m.group(3)

    html = re.sub(r"(!\[[^\]]*\]\()images/([0-9a-f]+\.(?:jpg|jpeg|png|webp))(\))",
                  _md_repl, html, flags=re.IGNORECASE)

    def _img_tag_repl(m):
        tag = m.group(0)
        # 相对 src → 受权限保护的视图 URL（兼容单/双引号）
        tag = re.sub(
            r'src=(["\'])images/([0-9a-f]+\.(?:jpg|jpeg|png|webp))\1',
            lambda s: f"src={s.group(1)}{prefix}{s.group(2)}{s.group(1)}",
            tag, flags=re.IGNORECASE)
        if "loading=" not in tag:
            tag = tag[:-1].rstrip() + ' loading="lazy" decoding="async">'
        return tag

    return re.sub(r"<img\b[^>]*>", _img_tag_repl, html, flags=re.IGNORECASE)


def mount_doc_images(html: str) -> str:
    """文档查看页输出前调用：文档图片地址补上挂载前缀（APP_BASE_PATH）。

    入库时存的是不带前缀的站内地址（/kb/doc/<id>/img/<name>），聊天引用那条路是前端补前缀的；
    但查看页是整段 HTML 直接输出，只能在这里补。平台挂在 /uc<NN>/ 下时不补，浏览器会按站点根去
    请求，落到代理的「No app is mounted at this path」。已经带前缀的不动（幂等）。"""
    base = (settings.FORCE_SCRIPT_NAME or "").rstrip("/")
    if not base or not html:
        return html
    return re.sub(r'src=(["\'])/kb/doc/', lambda m: f"src={m.group(1)}{base}/kb/doc/", html)


# ------------------------------------------------------------------
# 嵌入前清洗：把 MinerU 的原始 HTML（表格等）转成结构化纯文本。
# 仅用于嵌入路径（run_indexing）；查看页（md_to_html）仍用原始 md_content。
# ------------------------------------------------------------------
# HTML cell parsing is delegated to table_structure; tag syntax may vary.
_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table\s*>", re.DOTALL | re.IGNORECASE)
_DETAILS_RE = re.compile(r"<details>\s*<summary>[^<]*</summary>(.*?)</details>", re.DOTALL)
_IMG_TAG_RE = re.compile(r"<img\s[^>]*/?>", re.IGNORECASE)
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LATEX_RE = re.compile(r"\$([^$]+)\$")


def _html_table_to_text(table_html: str) -> str:
    """把一个 <table>…</table> 转成「每行一格、| 分隔」的纯文本。

    用二维网格 + rowspan/colspan 下沉算法正确还原合并单元格：一个 rowspan=3 的单元格
    会向下方 2 行同一列「下沉」其值，使每行自描述（优于留空，便于嵌入/检索）。
    全宽分隔行（单格 colspan 跨所有列，如「主要受力结构部件」）只输出其文本，作表内小标题。
    OCR 表偶见越过表尾的 rowspan（如 2 行表标 rowspan=17），网格算法会拒绝；
    此时退化为按单元格出现顺序平铺（文本一字不丢），标签/跨度本身损坏仍照常报错。
    """
    from .table_structure import parse_table, table_text
    try:
        return table_text(table_html)
    except ValueError:
        rows = parse_table(table_html)  # 标签或跨度值损坏时这里仍抛出，不静默
    return '\n'.join(' | '.join(c['text'] for c in cells if c['text']) for cells in rows)


def _md_for_embedding(md: str) -> str:
    """生成「用于嵌入」的纯文本版 markdown（不改原始 md_content）。

    转换：HTML 表格 → 结构化文本；去 <img>/markdown 图片；<details> 只留正文；
    去 LaTeX 的 $ 包裹；HTML 实体反转义。保留 markdown 标题/列表/段落结构
    （切块仍按 ## 分节）。
    """
    if not md:
        return ""
    # 1. 表格 → 结构化文本
    out = _TABLE_RE.sub(lambda m: _html_table_to_text(m.group(0)), md)
    # 2. <details> 只留内部正文
    out = _DETAILS_RE.sub(lambda m: html.unescape(m.group(1).strip()), out)
    # 3. 去图片标签（HTML <img> 与 markdown ![](...)）
    out = _IMG_TAG_RE.sub("", out)
    out = _MD_IMG_RE.sub("", out)
    # 4. LaTeX 去掉 $ 包裹，保留内部文本
    out = _LATEX_RE.sub(r"\1", out)
    # 5. 全局反转义 HTML 实体
    out = html.unescape(out)
    # 6. 压缩连续 3+ 空行为 2 空（清洗后表格展开可能产生大量空行）
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out


# ------------------------------------------------------------------
# 切块（section-aware，按 ## 标题分节）
# ------------------------------------------------------------------
_SECTION_HEADING = re.compile(r"^#+\s*([^\n【\(]+)", re.MULTILINE)
_SECTION_SPLIT = re.compile(r"(?=\n##\s)", re.MULTILINE)


def _clean_section_name(raw: str) -> str:
    """从标题文本里取一段干净的节名（取首个中文片段，回退原文）。"""
    m = re.search(r"[\u4e00-\u9fff]{1,10}", raw)
    return (m.group(0) if m else raw).strip()


def _section_aware_chunk(text: str, source_name: str) -> list[LCDocument]:
    """按 ## 标题分节切块，每块携带所属节名（section）。

    切块器保留 chunk_overlap（默认 150 字），让相邻块共享一段重叠内容，
    避免表格/段落被硬切断后丢失上下文。MinerU 的原始 HTML（表格/图片）原样保留。
    """
    rs = retrieval_settings()
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=rs["chunk_size"],
        chunk_overlap=rs["chunk_overlap"],
        separators=["\n\n", "。", "；", "\n", " ", ""],
    )
    out: list[LCDocument] = []
    input_version = _embed_input_version("text")
    sections = _SECTION_SPLIT.split(text)
    for sec in sections:
        if not sec.strip():
            continue
        head_m = _SECTION_HEADING.match(sec.lstrip())
        section = _clean_section_name(head_m.group(1)) if head_m else ""
        sub_texts = splitter.split_text(sec) if len(sec) > rs["chunk_size"] else [sec]
        for ct in sub_texts:
            ct = ct.strip()
            if not ct:
                continue
            if section and section not in ct[:50]:
                ct = f"【{section}】\n{ct}"
            out.append(LCDocument(
                page_content=ct,
                metadata={
                    "source": source_name, "section": section,
                    "embedding_input_version": input_version,
                },
            ))
    return out


# ------------------------------------------------------------------
# Embedding（复用父项目客户端）
# ------------------------------------------------------------------
def is_wemm(model: str) -> bool:
    """识别 WeMM；EmbeddingGemma 使用独立的输入格式。"""
    return "wemm" in (model or "").lower()


def is_embeddinggemma(model: str) -> bool:
    return "embeddinggemma" in (model or "").lower()


# WeMM 官方评测口径：查询侧加 Instruct 前缀。但 A/B 实测（2026-09-07，
# 三个带图库 × 7 组中英查询）裸查询余弦距离全部更优（好 0.08~0.13），
# 故默认裸查询；设 WEMM_QUERY_INSTRUCT=1 可启用前缀做后续实验
# （如换中文 instruction 文案）。
_WEMM_QUERY_INSTRUCT = (
    "Given a user question, retrieve relevant passages and figures "
    "from the internal knowledge base"
)


def _embed_input_version(modality: str) -> str:
    """语料块嵌入时的输入格式版本，随 chunk metadata 入库（Indexed 同款做法）。
    查询侧格式调整不作数；此版本变化才意味着旧语料向量需要重嵌。
    modality: text=纯文本块，media=图文交错块（图片）。
    """
    e = embedding_settings()
    if _native_embedding_class(e["model"], e["base_url"]) is EmbeddingGemmaEmbeddings:
        return f"embeddinggemma-{modality}-document-v1"
    # Preserve existing stamps for WeMM and OpenAI-compatible endpoints.
    family = "wemm" if is_wemm(e["model"]) or is_embeddinggemma(e["model"]) else "openai"
    return f"{family}-{modality}-user-v1"


def _embedding_fingerprint(e: dict) -> str:
    identity = (e["model"], e["dimensions"], e["base_url"])
    if _native_embedding_class(e["model"], e["base_url"]) is EmbeddingGemmaEmbeddings:
        # The old Gemma adapter indexed plain, unprompted text. Reject those
        # collections until rebuilt, even when URL/model/dimensions are unchanged.
        identity += ("embeddinggemma-document-v1",)
    return hashlib.sha256(repr(identity).encode()).hexdigest()


class WeMMEmbeddings:
    """自托管 WeMM 向量化服务客户端（实现 langchain Embeddings 接口）。

    协议：POST {base_url}/embed  {"inputs": [{"text": ...}], "dimension": n}
          → {"embeddings": [[...], ...]}
    服务空闲 10 分钟会自动卸载模型，下一个请求现场冷加载（20s+），
    因此超时给足；默认小批次，避免单次推理过久。
    """

    _BATCH = 4
    _TIMEOUT = 180

    def __init__(self, base_url: str, dimensions: int | None = None):
        self.base_url = (base_url or "").rstrip("/")
        self.dimensions = dimensions or None
        self._BATCH = int(getattr(settings, "WEMM_BATCH_SIZE", 4))
        self._TIMEOUT = float(getattr(settings, "WEMM_REQUEST_TIMEOUT", 180))
        if not 1 <= self._BATCH <= 32 or self._TIMEOUT <= 0:
            raise ValueError("WeMM 批次必须为 1–32，超时必须为正数")

    def _embed_raw(self, items: list[dict]) -> list[list[float]]:
        """按原生 EmbedItem 列表批量嵌入（text/image_b64/... 任选）。"""
        out: list[list[float]] = []
        for i in range(0, len(items), self._BATCH):
            batch = items[i:i + self._BATCH]
            payload: dict[str, Any] = {"inputs": batch}
            if self.dimensions:
                payload["dimension"] = self.dimensions
            r = httpx.post(self.base_url + "/embed", json=payload, timeout=self._TIMEOUT)
            r.raise_for_status()
            vecs = (r.json() or {}).get("embeddings")
            if not vecs or len(vecs) != len(batch):
                raise ValueError(
                    f"WeMM 返回向量数不匹配（{len(vecs or [])}/{len(batch)}），"
                    f"端点：{self.base_url}")
            out.extend(vecs)
        return out

    def _embed(self, texts: list[str]) -> list[list[float]]:
        return self._embed_raw([{"text": t} for t in texts])

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(list(texts))

    def embed_query(self, text: str) -> list[float]:
        prompt = text
        if os.environ.get("WEMM_QUERY_INSTRUCT", "0").strip().lower() in ("1", "true", "on", "yes"):
            prompt = f"Instruct: {_WEMM_QUERY_INSTRUCT}\nQuery: {text}"
        return self._embed([prompt])[0]

    def embed_contents(self, inputs: list[list[dict]]) -> list[list[float]]:
        """多模态嵌入：每个 input 是原生 content 列表（图文交错）。

        例: [{"type": "text", "text": "轨道布置图"},
             {"type": "image", "image": "data:image/jpeg;base64,..."}]
        与 embed_documents 同批量/超时策略；服务端 content 格式不兼容时抛错，
        由调用方决定降级（image_b64 单图 或 跳过图片块）。
        """
        out: list[list[float]] = []
        for i in range(0, len(inputs), self._BATCH):
            batch = inputs[i:i + self._BATCH]
            payload: dict[str, Any] = {"inputs": [{"content": c} for c in batch]}
            if self.dimensions:
                payload["dimension"] = self.dimensions
            r = httpx.post(self.base_url + "/embed", json=payload, timeout=self._TIMEOUT)
            r.raise_for_status()
            vecs = (r.json() or {}).get("embeddings")
            if not vecs or len(vecs) != len(batch):
                raise ValueError(
                    f"WeMM 返回向量数不匹配（{len(vecs or [])}/{len(batch)}），"
                    f"端点：{self.base_url}")
            out.extend(vecs)
        return out


class EmbeddingGemmaEmbeddings(WeMMEmbeddings):
    """本地 EmbeddingGemma 2：复用 /embed 传输，独立处理任务前缀和图文格式。"""

    def __init__(self, base_url: str, dimensions: int | None = None):
        super().__init__(base_url, dimensions)
        if self.dimensions is not None and self.dimensions not in (128, 256, 512, 768):
            raise ValueError("EmbeddingGemma 2 维度仅支持 128/256/512/768")

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed_raw([{"text": text, "prompt_name": "Document"} for text in texts])

    def embed_query(self, text: str) -> list[float]:
        return self._embed_raw([{"text": text, "prompt_name": "SearchQuery"}])[0]

    def embed_contents(self, inputs: list[list[dict]]) -> list[list[float]]:
        items = []
        for parts in inputs:
            text, images = [], []
            for part in parts:
                if part["type"] == "text":
                    text.append(part["text"])
                elif part["type"] == "image":
                    text.append("<|image|>")
                    images.append(part["image"])
                else:
                    raise ValueError(f"EmbeddingGemma 不支持此内容类型：{part['type']}")
            if not text:
                raise ValueError("EmbeddingGemma 图文输入不能为空")
            # The service forwards content dictionaries directly to encode(),
            # without applying prompt_name. Format the document text here once.
            content: dict[str, Any] = {"text": "title: none | text: " + "\n".join(text)}
            if images:
                content["image"] = images
            items.append({"content": content})
        return self._embed_raw(items)


# 部署中的 EmbeddingGemma 服务（FastAPI；GET /health 的 modalities 指示服务端
# 多模态开关）只暴露 OpenAI 兼容的 /v1/embeddings，没有 WeMM 的 /embed 原生端点，
# 因此不能走 EmbeddingGemmaEmbeddings。它的 input 条目形如 {"text": ...} /
# {"image_base64": <裸 base64>}，同一条目内的图文融合成一条向量（实测同一 caption：
# 图文融合↔纯文本 余弦≈0.84、纯图↔文本≈0.58），正是图片块「图 + 文本锚定」需要的
# 形态。服务端未开多模态时该请求报错，由 _index_image_chunks 降级为跳过图片块。
_OPENAI_VISION_CLASS: type | None = None
_OPENAI_VISION_LOCK = threading.Lock()


def openai_gemma_vision_class() -> type:
    """OpenAI 协议 + 图片嵌入的客户端类（懒建，避免模块级 import openai）。"""
    global _OPENAI_VISION_CLASS
    if _OPENAI_VISION_CLASS is not None:
        return _OPENAI_VISION_CLASS
    with _OPENAI_VISION_LOCK:
        if _OPENAI_VISION_CLASS is None:
            from langchain_openai import OpenAIEmbeddings

            class OpenAIGemmaVisionEmbeddings(OpenAIEmbeddings):
                """文本侧原样继承父类（请求体不变，既有语料/查询向量继续可用），
                只补 WeMM 同款的 embed_contents / _embed_raw 图片入口。"""

                def _batch(self) -> int:
                    return max(1, min(32, int(self.chunk_size or 4)))

                def _create(self, items: list[dict]) -> list[list[float]]:
                    kwargs: dict[str, Any] = {"model": self.model, "input": items}
                    if self.dimensions:
                        kwargs["dimensions"] = self.dimensions
                    resp = self.client.create(**kwargs)
                    vecs = [d.embedding for d in (getattr(resp, "data", None) or [])]
                    if len(vecs) != len(items):
                        raise ValueError(
                            f"embedding 返回向量数不匹配（{len(vecs)}/{len(items)}），"
                            f"端点：{self.openai_api_base}")
                    return vecs

                def _create_batched(self, items: list[dict]) -> list[list[float]]:
                    out: list[list[float]] = []
                    n = self._batch()
                    for i in range(0, len(items), n):
                        out.extend(self._create(items[i:i + n]))
                    return out

                @staticmethod
                def _bare_b64(value: str) -> str:
                    # image_base64 只收裸 base64，data URL 前缀须剥掉
                    return value.split(",", 1)[-1] if value.startswith("data:") else value

                def _embed_raw(self, items: list[dict]) -> list[list[float]]:
                    """兼容 WeMM 原生条目写法（image_b64 / image → image_base64）。"""
                    alias = {"image_b64": "image_base64", "image": "image_base64"}
                    normalized: list[dict[str, Any]] = []
                    for item in items:
                        out: dict[str, Any] = {}
                        for k, v in item.items():
                            key = alias.get(k, k)
                            if key == "image_base64" and isinstance(v, str):
                                v = self._bare_b64(v)
                            out[key] = v
                        normalized.append(out)
                    return self._create_batched(normalized)

                def embed_contents(self, inputs: list[list[dict]]) -> list[list[float]]:
                    """图文交错 content → 服务端融合条目（每条目一张图）。

                    与 WeMMEmbeddings.embed_contents 同签名，故图片块/整页块索引
                    无需区分两种服务；文本按出现顺序拼接。
                    """
                    items: list[dict[str, Any]] = []
                    for parts in inputs:
                        texts: list[str] = []
                        images: list[str] = []
                        for part in parts:
                            ptype = part.get("type")
                            if ptype == "text":
                                texts.append(part.get("text") or "")
                            elif ptype == "image":
                                images.append(part.get("image") or "")
                            else:
                                raise ValueError(f"该 embedding 服务不支持内容类型：{ptype}")
                        if len(images) > 1:
                            raise ValueError("EmbeddingGemma 服务每个条目只接受一张图片")
                        item: dict[str, Any] = {"text": "\n".join(t for t in texts if t)}
                        if images:
                            item["image_base64"] = self._bare_b64(images[0])
                        items.append(item)
                    return self._create_batched(items)

            _OPENAI_VISION_CLASS = OpenAIGemmaVisionEmbeddings
    return _OPENAI_VISION_CLASS


def supports_image_embedding(ef: Any) -> bool:
    """该 embedding 客户端能否嵌入图片（WeMM 原生 /embed 或 Gemma 服务 /v1/embeddings）。"""
    return callable(getattr(ef, "embed_contents", None))


def _native_embedding_class(model: str, base_url: str):
    if (base_url or "").rstrip("/").endswith("/v1"):
        return None
    if is_embeddinggemma(model):
        return EmbeddingGemmaEmbeddings
    if is_wemm(model):
        return WeMMEmbeddings
    return None


def _embeddings():
    e = embedding_settings()
    native_class = _native_embedding_class(e["model"], e["base_url"])
    if native_class is not None:
        if not e["base_url"]:
            raise ValueError("向量服务未配置 Base URL。")
        return native_class(base_url=e["base_url"], dimensions=e["dimensions"])

    from langchain_openai import OpenAIEmbeddings

    # Batch capacity is a service contract, not a property of a loopback URL.
    batch_size = int(getattr(settings, 'EMBEDDING_BATCH_SIZE', 16))
    if not 1 <= batch_size <= 32:
        raise ValueError('EMBEDDING_BATCH_SIZE 必须在 1–32 范围内')
    request_timeout = 45
    klass = OpenAIEmbeddings
    if is_wemm(e["model"]) or is_embeddinggemma(e["model"]):
        batch_size = min(batch_size, int(getattr(settings, "WEMM_BATCH_SIZE", 4)))
        request_timeout = float(getattr(settings, "WEMM_REQUEST_TIMEOUT", 180))
        if not 1 <= batch_size <= 32 or request_timeout <= 0:
            raise ValueError("WeMM 批次必须为 1–32，超时必须为正数")
    if is_embeddinggemma(e["model"]):
        # 不带 /v1 的 Gemma 端点已在上面走原生 EmbeddingGemmaEmbeddings；到这里
        # 说明是 OpenAI 协议服务，用它自带的 /v1/embeddings 图片条目嵌入图片。
        klass = openai_gemma_vision_class()
    return klass(
        model=e["model"],
        dimensions=e["dimensions"],
        # Ollama's OpenAI-compatible API does not need authentication, but the
        # OpenAI SDK still requires a non-empty value when constructing it.
        api_key=e["api_key"] or "local-no-key",
        base_url=e["base_url"],
        check_embedding_ctx_length=False,
        chunk_size=batch_size,
        request_timeout=request_timeout,
        max_retries=0,
    )


def _kb_persist_dir(kb_slug: str) -> Path:
    d = Path(settings.CHROMA_ROOT) / kb_slug
    d.mkdir(parents=True, exist_ok=True)
    return d


def chroma_settings():
    """全进程唯一权威的 Chroma Settings，所有客户端都必须用它。

    chromadb 按 persist 目录缓存 System，同一个目录上出现不同的 Settings 会直接抛
    「An instance of Chroma already exists for <dir> with different settings」。
    langchain 的 Chroma() 不传 client_settings 时用的是默认值（telemetry 开），
    而删除/清理路径过去各自传 anonymized_telemetry=False——于是「先删文档、
    再删知识库」在同一个服务进程里必然 500（manage_delete）。
    """
    from chromadb.config import Settings
    return Settings(anonymized_telemetry=False)


def chroma_client(kb_slug: str):
    """打开该库的原生 Chroma 客户端（与 langchain 侧同一 Settings，可安全共存）。"""
    from chromadb import PersistentClient
    return PersistentClient(path=str(_kb_persist_dir(kb_slug)), settings=chroma_settings())


@contextlib.contextmanager
def _chroma_writer(kb_slug: str):
    """入库用的 Chroma 句柄，用完即关。

    不关的话它的 sqlite 连接和线程一直占到进程退出：入库过多少个库，就常驻
    多少套，检索侧的客户端缓存上限也就管不住它们。
    """
    vs = Chroma(
        collection_name=_chroma_collection_name(kb_slug),
        embedding_function=_embeddings(),
        persist_directory=str(_kb_persist_dir(kb_slug)),
        client_settings=chroma_settings(),
    )
    try:
        yield vs
    finally:
        try:
            vs._client.close()
        except Exception:
            pass


def _chroma_collection_name(kb_slug: str) -> str:
    """把 kb_slug 转成合法的 Chroma collection 名。

    Chroma 要求 collection 名：3–512 字符，仅 [a-zA-Z0-9._-]，
    且以字母/数字开头和结尾。短 slug（如 'P8' 只有 2 字符）会被拒绝，
    所以补足长度；非法字符替换为下划线。
    """
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", kb_slug)
    safe = re.sub(r"^[^a-zA-Z0-9]+", "", safe)
    safe = re.sub(r"[_\-.]{2,}", "_", safe).strip("._-") or "kb"
    # 保证长度 ≥ 3 且以字母/数字结尾（Chroma 要求 3–512，首尾须为 [a-zA-Z0-9]）
    if len(safe) < 3:
        safe = (safe + "012"[:3 - len(safe)])
    # 最终再保险一次：去掉尾部非字母数字
    safe = re.sub(r"[^a-zA-Z0-9]+$", "", safe)
    if len(safe) < 3:
        safe = (safe + "012")[:3]
    return safe[:512]


_IMG_MIN_BYTES = 3072  # 小于 3KB 的多为页眉 logo/装饰线，不入多模态索引


_IMG_CTX_LINES = 4      # caption 缺失时向上下行取上下文的窗口
_IMG_CTX_MAX_CHARS = 300


def _ctx_valid(s: str) -> bool:
    """上下文/caption 是否有语义锚定价值：CAD 图纸页的邻近文本常是零散
    单元格数字（"5 1 4"），无锚定价值反而稀释嵌入。"""
    return len(re.findall(r"[\u4e00-\u9fff]|[A-Za-z]{2,}", s or "")) >= 3


def _image_ctx_text(lines: list[str], idx: int) -> str:
    """图片引用行 caption 为空时，取前后邻近的文本行做语义锚定。

    图纸类 PDF 的插图常独占一行（行内无图注），但图名/标题栏文字就在
    上下几行（MinerU 把图注渲染为图片上/下方段落）。无文本锚定的裸图
    嵌入与文本查询距离实测 1.3+，带锚定 0.6 左右——caption 质量直接
    决定图片可检索性。跳过标题行（已由 section 承载）与其它图片引用行。
    """
    picked: list[str] = []

    def _clean(s: str) -> str:
        s = re.sub(r"<[^>]+>", " ", s)  # HTML 标签整段剥掉（td/rowspan 等是噪声）
        s = re.sub(r"!\[[^\]]*\]\([^)]*\)|<img\s[^>]*/?>|images/[0-9a-f]+\.(?:jpg|jpeg|png|webp)",
                   "", s, flags=re.IGNORECASE)
        return re.sub(r"[!*\[\]()<>#|]", " ", s).strip()

    for span in (range(idx - 1, max(-1, idx - 1 - _IMG_CTX_LINES), -1),
                 range(idx + 1, min(len(lines), idx + 1 + _IMG_CTX_LINES))):
        for j in span:
            line = lines[j]
            if "images/" in line and re.search(r"!\[|<img", line, re.IGNORECASE):
                continue  # 相邻图片行（并排小图）不作上下文
            if _SECTION_HEADING.match(line.lstrip()):
                continue
            txt = _clean(line)
            if len(txt) < 2:
                continue
            picked.append(txt)
            if sum(len(p) for p in picked) >= _IMG_CTX_MAX_CHARS:
                return " ".join(picked)[:_IMG_CTX_MAX_CHARS]
    ctx = " ".join(picked)[:_IMG_CTX_MAX_CHARS].strip()
    return ctx if _ctx_valid(ctx) else ""


def _image_chunks(md_content: str, source_name: str, doc_id,
                  content_list: list | None = None) -> list[tuple[Any, Path]]:
    """提取文档图片 → (chunk, 图片文件路径) 列表。

    图片来源 = md 引用 ∪ content_list 的 image/chart 条目：MinerU 对表格
    截图/图例类插图只在 content_list 给 img_path（md 里用 HTML 表格代替，
    不放 ![]() 引用）——只扫 md 会漏掉这类图。
    caption 优先级：md 行内 → content_list 的 image_caption（图内标题，
    OCR 出的真图注）→ 图片行前后邻近文本 → 章节名 →「文档插图」。
    仅返回磁盘上确实存在且 ≥ _IMG_MIN_BYTES 的图片。
    """
    d = doc_image_dir(doc_id)
    out: list[tuple[Any, Path]] = []
    if not d.is_dir():
        return out
    section = ""
    seen: set[str] = set()
    input_version = _embed_input_version("media")
    lines = (md_content or "").splitlines()

    def _emit(name: str, caption: str, sec: str) -> None:
        if name in seen:
            return
        seen.add(name)
        p = d / name
        try:
            if not p.is_file() or p.stat().st_size < _IMG_MIN_BYTES:
                return
        except OSError:
            return
        ctx = f"【{sec}】" if sec else ""
        ctx = (ctx + (caption or sec or "文档插图")).strip()
        chunk = LCDocument(page_content=ctx, metadata={
            "source": source_name, "section": sec,
            "type": "image", "image": name,
            "embedding_input_version": input_version,
        })
        out.append((chunk, p))

    for i, line in enumerate(lines):
        head = _SECTION_HEADING.match(line.lstrip())
        if head:
            section = _clean_section_name(head.group(1))
        for m in re.finditer(r"images/([0-9a-f]+\.(?:jpg|jpeg|png|webp))", line, re.IGNORECASE):
            caption = re.sub(
                r"!\[[^\]]*\]\([^)]*\)|<img\s[^>]*/?>|images/[0-9a-f]+\.(?:jpg|jpeg|png|webp)",
                "", line, flags=re.IGNORECASE,
            )
            caption = re.sub(r"[!*\[\]()<>#]", "", caption).strip()[:120]
            if not _ctx_valid(caption):
                caption = _image_ctx_text(lines, i)
            _emit(m.group(1), caption[:_IMG_CTX_MAX_CHARS], section)

    # content_list 补充：md 未引用的图（表格截图/图例），caption 用图内标题
    if content_list:
        for block in content_list:
            if not isinstance(block, dict) or block.get("type") not in ("image", "chart"):
                continue
            img = block.get("img_path") or ""
            name = img.rsplit("/", 1)[-1]
            if not name:
                continue
            cap = " ".join(
                str(c) for c in (block.get("image_caption")
                                 or block.get("chart_caption") or []) if str(c).strip()
            ).strip()[:_IMG_CTX_MAX_CHARS]
            if not _ctx_valid(cap):
                cap = ""  # 图内标题是零散数字（CAD 图纸）时无锚定价值
            _emit(name, cap, section)
    return out


def _index_image_chunks(vs, img_items: list[tuple[Any, Path]], kb_slug: str,
                        source_name: str, doc_id=None) -> int:
    """把图片块用 WeMM 多模态嵌入（图 + 上下文）写入 Chroma。

    优先 content 图文交错编码；服务端不认该格式则退回 image_b64 单图编码；
    任何失败只记录告警并跳过图片块 —— 文本块已入库，检索不降级。
    id 带 doc_id 前缀：独立库多文档共用同一张图（同 sha256）时避免撞 id
    被 chromadb 静默丢弃、引用张冠李戴。
    """
    if not img_items:
        return 0
    log = logging.getLogger(__name__)
    ef = _embeddings()
    if not supports_image_embedding(ef):
        log.info("当前 embedding 不支持图片嵌入（%s），跳过 %d 个图片块 kb=%s",
                 type(ef).__name__, len(img_items), kb_slug)
        return 0
    import base64 as b64mod

    def _data_url(p: Path) -> str:
        mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
        return f"data:{mime};base64," + b64mod.b64encode(p.read_bytes()).decode()

    def _raw_b64(p: Path) -> str:
        # image_b64 字段只收裸 base64（服务端拒绝 data URL：Only base64 data is allowed，
        # 已对 192.168.1.10:8300 实测确认）
        return b64mod.b64encode(p.read_bytes()).decode()

    inputs: list[list[dict]] = []
    for chunk, p in img_items:
        inputs.append([
            {"type": "text", "text": chunk.page_content},
            {"type": "image", "image": _data_url(p)},
        ])
    try:
        vecs = ef.embed_contents(inputs)
    except Exception as e:
        log.warning("WeMM 图文交错嵌入失败（%s），退回单图嵌入", str(e)[:120])
        try:
            vecs = ef._embed_raw([{"image_b64": _raw_b64(p)} for _c, p in img_items])
        except Exception as e2:
            log.warning("WeMM 图片嵌入不可用，跳过 %d 个图片块 kb=%s: %s",
                        len(img_items), kb_slug, str(e2)[:120])
            return 0
    try:
        col = vs._collection  # langchain_chroma 暴露的原生 collection
        col.add(
            ids=[f"img-{doc_id}-{m['image']}" for _c, m in
                 ((c, c.metadata) for c, _p in img_items)],
            embeddings=vecs,
            documents=[c.page_content for c, _p in img_items],
            metadatas=[c.metadata for c, _p in img_items],
        )
        return len(img_items)
    except Exception:
        log.exception("图片块写入 Chroma 失败 kb=%s source=%s", kb_slug, source_name)
        return 0


# ------------------------------------------------------------------
# 视觉文档模式：整页渲染 + 页文本锚定的多模态块（图纸/扫描件用）
# ------------------------------------------------------------------
# 渲染边长上限：Qwen 系视觉 patch=16，1024 边 ≈ 64×88 个 patch ≈ 5.6k 视觉
# token——超出会挤爆嵌入上下文，再大也会被服务端缩回
_PAGE_RENDER_MAX_SIDE = 1024
_PAGE_TEXT_CHARS = 400        # 页面文本锚定截断（够语义锚定，不撑爆输入）
_PAGE_EMBED_BATCH = 4        # 页面图 base64 大，批量压小避免单请求过大


def _render_page_jpeg(pdf_path: Path, page_no: int,
                      max_side: int = _PAGE_RENDER_MAX_SIDE) -> bytes | None:
    """渲染 PDF 某页为 JPEG（等比缩到 max_side 内）。失败返回 None。"""
    from .pdf_pages import PdfError, render_page_jpeg
    try:
        return render_page_jpeg(pdf_path, page_no, max_side)
    except IndexError:   # 越页
        return None
    except (OSError, PdfError):
        logging.getLogger(__name__).warning(
            "页面渲染失败（跳过该页块）page=%s", page_no, exc_info=True)
        return None


def page_texts(content_list: list | None) -> dict[int, str]:
    """content_list → {页码: 页面文本}。

    表格块用与文本块嵌入同一套 _html_table_to_text 渲染（保证锚定文本与
    文本块可互相召回）；跳过页眉/页脚。每页截断到 _PAGE_TEXT_CHARS。
    """
    if not content_list:
        return {}
    out: dict[int, list[str]] = {}
    for block in content_list:
        if not isinstance(block, dict):
            continue
        btype = block.get("type") or ""
        page = block.get("page_idx")
        if not isinstance(page, int) or btype in ("header", "footer", "page_number"):
            continue
        if btype == "table":
            text = _html_table_to_text(block.get("table_body") or "")[:200]
        elif btype in ("image", "chart"):
            caps = block.get("image_caption") or block.get("chart_caption") or []
            text = " ".join(str(c) for c in caps if str(c).strip())[:120]
        else:
            text = str(block.get("text") or "").strip()[:200]
        if text:
            out.setdefault(page, []).append(text)
    return {p: (" ".join(parts))[:_PAGE_TEXT_CHARS] for p, parts in out.items()}


def _page_chunks(source_name: str, content_list: list) -> list[tuple[Any, int]]:
    """整页块：page_content = 【第N页】+ 页面文本（锚定），metadata 带
    type=image（图片召回道可召回）与 page=N（消费端区分页面块与插图块）。"""
    from langchain_core.documents import Document as _Doc
    input_version = _embed_input_version("media")
    out: list[tuple[Any, int]] = []
    for page, text in sorted(page_texts(content_list).items()):
        content = f"【第{page + 1}页】{text or '页面图像'}"
        out.append((_Doc(page_content=content, metadata={
            "source": source_name, "section": f"第{page + 1}页",
            "type": "image", "image": f"page{page}", "page": page,
            "embedding_input_version": input_version,
        }), page))
    return out


def _index_page_chunks(vs, doc, kb_slug: str, content_list: list) -> int:
    """整页块入库：渲染 → WeMM content 图文交错嵌入 → 写 Chroma + 溯源行。

    chunk_id 确定性（page-<doc_id>-<N>），溯源行 blocks 不带 bbox（证据面板
    只渲染整页不画框）。任何失败只跳过页面块，不影响文本/插图块。
    """
    import base64 as b64mod
    from .models import ChunkProvenance

    log = logging.getLogger(__name__)
    try:
        pdf_path = Path(doc.file.path)
    except (NotImplementedError, ValueError, AttributeError):
        return 0
    items = _page_chunks(doc.original_name, content_list)
    if not items:
        return 0
    ef = _embeddings()
    if not supports_image_embedding(ef):
        log.info("当前 embedding 不支持图片嵌入（%s），跳过 %d 个整页块 kb=%s",
                 type(ef).__name__, len(items), kb_slug)
        return 0

    def _data_url(page_no: int) -> str | None:
        raw = _render_page_jpeg(pdf_path, page_no)
        if not raw:
            return None
        return "data:image/jpeg;base64," + b64mod.b64encode(raw).decode()

    ids, vecs, docs, metas, prov_rows = [], [], [], [], []
    for i in range(0, len(items), _PAGE_EMBED_BATCH):
        batch = items[i:i + _PAGE_EMBED_BATCH]
        urls = [(_data_url(p), c, p) for c, p in batch]
        usable = [(u, c, p) for u, c, p in urls if u]
        if not usable:
            continue
        try:
            batch_vecs = ef.embed_contents([
                [{"type": "text", "text": c.page_content},
                 {"type": "image", "image": u}]
                for u, c, _p in usable
            ])
        except Exception as e:
            log.warning("整页块嵌入失败（本批跳过 %d 页）: %s", len(usable), str(e)[:120])
            continue
        for (u, c, p), v in zip(usable, batch_vecs):
            ids.append(f"page-{doc.id}-{p}")
            vecs.append(v)
            docs.append(c.page_content)
            metas.append(c.metadata)
            prov_rows.append(ChunkProvenance(
                chunk_id=f"page-{doc.id}-{p}", document=doc, kb_slug=kb_slug,
                page_start=p, page_end=p,
                blocks=[{"page": p, "bbox": None, "kind": "page"}],
            ))
    if not ids:
        return 0
    try:
        vs._collection.upsert(ids=ids, embeddings=vecs, documents=docs,  # noqa: SLF001
                               metadatas=metas)
        ChunkProvenance.objects.bulk_create(prov_rows, batch_size=500,
                                            ignore_conflicts=True)
        return len(ids)
    except Exception:
        log.exception("整页块写入失败 kb=%s doc=%s", kb_slug, doc.id)
        return 0


def _remove_page_chunks(kb_slug: str, doc_id) -> int:
    """删除某文档的全部整页块（关闭视觉文档模式时）。返回删除向量数。"""
    from .models import ChunkProvenance

    n = ChunkProvenance.objects.filter(document_id=doc_id,
                                       chunk_id__startswith=f"page-{doc_id}-").delete()[0]
    try:
        with contextlib.closing(chroma_client(kb_slug)) as client:  # 用完即关
            col = client.get_collection(_chroma_collection_name(kb_slug))
            col.delete(where={"$and": [{"type": "image"},
                                       {"source": {"$exists": True}},
                                       {"page": {"$gte": 0}}]})
    except Exception:
        logging.getLogger(__name__).warning(
            "整页块向量删除失败（溯源已清）kb=%s doc=%s", kb_slug, doc_id,
            exc_info=True)
    return n


def run_indexing(md_content: str, kb_slug: str, source_name: str, doc_id=None,
                 content_list=None, on_progress=None) -> int:
    """切块 + 向量化 → 写入该 KB 的 Chroma。返回 chunk 数。

    嵌入前先清洗：把 MinerU 的原始 HTML 表格转成结构化纯文本（仅此路径清洗；
    查看页 md_to_html 仍用原始 md_content 渲染真表格）。
    doc_id 提供时，PDF 图片作为独立多模态块入同一向量库（需 WeMM），
    且 content_list（MinerU 版面条目）提供时为每个 chunk 写页码/坐标溯源
    （ChunkProvenance，证据面板与「第 N 页」引用的数据源）。
    """
    if doc_id:
        from .models import Document
        from .spreadsheet_rows import is_table_query_kb
        source_doc = Document.objects.select_related('kb__parent').filter(pk=doc_id).first()
        if source_doc is not None and is_table_query_kb(source_doc.kb):
            raise ValueError('表格查询库不生成向量索引，请使用表格导入流程。')
    clean_md = _md_for_embedding(md_content)
    if md_content.strip() and not clean_md.strip():
        raise ValueError("解析内容清洗后为空，停止索引，请核对原文")
    chunks = _section_aware_chunk(clean_md, source_name)
    if not chunks and not doc_id:
        return 0
    with _chroma_writer(kb_slug) as vs:
        chunk_ids: list[str] = []
        if chunks:
            # Stable IDs are durable checkpoints shared by vectors, FTS and citations.
            from .index_batches import write_batches
            ef = vs._embedding_function
            e = embedding_settings()
            fingerprint = _embedding_fingerprint(e)
            batch_size = getattr(ef, "chunk_size", getattr(ef, "_BATCH", 4))
            metadata = vs._collection.metadata or {}
            previous = metadata.get("embedding_fingerprint")
            if previous and previous != fingerprint:
                raise ValueError("向量模型配置已变化，请重建该库，不能继续混用旧模型片段")
            if not previous:
                vs._collection.modify(metadata={**metadata, "embedding_fingerprint": fingerprint})
            chunk_ids = write_batches(vs, chunks, identity=doc_id or (kb_slug, source_name),
                                      fingerprint=fingerprint, batch_size=batch_size,
                                      progress=on_progress)
        # Publish keyword rows only after vectors succeed; failures remain retryable.
        from . import keyword_index
        if chunks:
            keyword_index.add_chunks(kb_slug, chunks, ids=chunk_ids, strict=True)
        n_img = 0
        img_names: list[str] = []
        if doc_id:
            try:
                from .provenance import parse_content_list as _parse_cl
                cl = _parse_cl(content_list) if content_list is not None else None
                img_items = _image_chunks(md_content, source_name, doc_id,
                                          content_list=cl)
                n_img = _index_image_chunks(vs, img_items, kb_slug, source_name,
                                            doc_id=doc_id)
                img_names = [c.metadata.get("image", "") for c, _p in img_items]
            except Exception:
                logging.getLogger(__name__).exception(
                    "图片块索引失败（不影响文本块）doc=%s", doc_id)
            # chunk 溯源（页码 + 版面 bbox）：content_list 为空 → 清掉旧行即可
            # （无溯源，引用退化到原文切片页）
            if doc_id:
                try:
                    from . import provenance as _prov
                    _prov.persist_content_list(doc_id, content_list)
                    if content_list:
                        from .models import Document
                        _doc = Document.objects.get(id=doc_id)
                        _prov.save_provenance(
                            _doc, kb_slug, chunk_ids, chunks, clean_md,
                            content_list, image_names=img_names)
                    else:
                        from .models import ChunkProvenance
                        ChunkProvenance.objects.filter(document_id=doc_id).delete()
                    # 视觉文档模式（用户按文档勾选，图纸/扫描件用）：整页渲染 +
                    # 页文本锚定的多模态块——文本查询可命中纯 CAD 图纸页
                    if cl:
                        from .models import Document
                        _doc = Document.objects.get(id=doc_id)
                        if getattr(_doc, "page_embed", False) and _doc.file_type == "pdf":
                            try:
                                n_img += _index_page_chunks(vs, _doc, kb_slug, cl)
                            except Exception:
                                logging.getLogger(__name__).exception(
                                    "整页块索引失败（不影响文本块）doc=%s", doc_id)
                except Exception:
                    logging.getLogger(__name__).exception(
                        "chunk 溯源写入失败（不影响向量入库）doc=%s", doc_id)
        _stamp_embedding_model(kb_slug)
        return len(chunks) + n_img


def _stamp_embedding_model(kb_slug: str) -> None:
    """向量化成功后在 KB 上记录所用 embedding 模型（管理页徽章 / 判断是否需重建）。"""
    from .models import KnowledgeBase

    e = embedding_settings()
    KnowledgeBase.objects.filter(slug=kb_slug).update(
        embedding_model=e["model"] or "",
        embedding_dimensions=e["dimensions"],
    )


# ------------------------------------------------------------------
# 完整流水线（异步执行）
# ------------------------------------------------------------------
def build_doc_html(doc) -> None:
    """根据 doc.md_content 生成 HTML 正文并存库（供文档查看页使用）。

    幂等：每次用最新 md_content 重建。供流水线、回填命令、查看页懒构建复用。
    """
    from django.utils import timezone
    from .md2html import md_to_html as _md_to_html

    doc.html_content = rewrite_img_srcs(_md_to_html(doc.md_content or ""), doc.id)
    doc.html_built_at = timezone.now()
    doc.save(update_fields=["html_content", "html_built_at", "updated_at"])


def _process_nonembedded_feed_document(doc) -> None:
    """Store fetched Markdown for tracksheet AI without creating search vectors."""
    from django.utils import timezone
    from .feeds import finalize_feed_document, _delete_vectors
    from .models import Document

    if doc.md_content:
        md = doc.md_content
    else:
        with doc.file.open("rb") as source:
            md = source.read().decode("utf-8")
    html_content = rewrite_img_srcs(md_to_html(md), doc.id)
    if doc.chunk_count:
        # A retry may encounter a generated file indexed by the older path.
        _delete_vectors(doc)
    doc.md_content = md
    doc.html_content = html_content
    doc.html_built_at = timezone.now()
    doc.chunk_count = 0
    doc.status = Document.Status.COMPLETED
    doc.stage_detail = "已保存采集原文 · 未向量化"
    doc.error_msg = ""
    doc.save(update_fields=["md_content", "html_content", "html_built_at", "chunk_count",
                            "status", "stage_detail", "error_msg", "updated_at"])

    kb = doc.kb
    kb.doc_count = kb.documents.filter(status=Document.Status.COMPLETED).count()
    kb.chunk_count = sum(kb.documents.filter(status=Document.Status.COMPLETED)
                         .values_list("chunk_count", flat=True))
    kb.save(update_fields=["doc_count", "chunk_count", "updated_at"])
    if not finalize_feed_document(doc):
        return
    try:
        from .tracker import run_extraction_async
        run_extraction_async(doc.id)
    except Exception:
        logging.getLogger(__name__).exception(
            "追踪表抽取调度失败（不影响采集文档入库）doc=%s", doc.id)


def process_document(doc_id: str) -> None:
    """处理一份 Document 的完整流水线（OCR → 切块 → 向量化）。

    设计为在后台线程中执行；内部捕获所有异常并更新 Document.status。
    """
    # 延迟 import 避免 AppRegistryNotReady
    import django
    django.setup()
    from .models import Document, KnowledgeBase

    try:
        doc = Document.objects.get(id=doc_id)
        from .spreadsheet_rows import is_table_query_kb, import_spreadsheet_document
        if is_table_query_kb(doc.kb):
            import_spreadsheet_document(doc)
            return
        from .feeds import is_current_feed_document, is_nonembedded_feed_document
        if not is_current_feed_document(doc):
            doc.status = Document.Status.SUPERSEDED
            doc.stage_detail = "已由更新版本替代"
            doc.save(update_fields=["status", "stage_detail", "updated_at"])
            return
        if is_nonembedded_feed_document(doc):
            _process_nonembedded_feed_document(doc)
            return
        file_path = Path(doc.file.path)

        # 进度回调：更新 stage_detail
        def update_stage(detail: str):
            doc.stage_detail = detail
            doc.save(update_fields=["stage_detail", "updated_at"])

        doc.error_msg = ""
        doc.save(update_fields=["error_msg"])
        if doc.md_content:
            # Resume indexing without another OCR request or overwriting edits.
            from .provenance import load_content_list
            md, content_list = doc.md_content, load_content_list(doc.id)
        else:
            # 阶段 1: OCR（PDF 同时取回图片并落盘）
            doc.status = Document.Status.OCR
            doc.stage_detail = "开始 OCR…"
            doc.save(update_fields=["status", "stage_detail", "updated_at"])
            md, images, content_list = run_ocr_with_images(file_path, doc.file_type, on_progress=update_stage)
            # 在模型调用前保存版面数据，嵌入失败后仍可恢复原文定位。
            from .provenance import persist_content_list
            persist_content_list(doc.id, content_list)
            try:
                n_img = save_doc_images(doc.id, images)
            except Exception:
                logging.getLogger(__name__).exception("图片落盘失败（不影响文本入库）doc=%s", doc_id)
                n_img = 0
            doc.md_content = md
            doc.html_content = rewrite_img_srcs(md_to_html(md), doc.id)
            from django.utils import timezone
            doc.html_built_at = timezone.now()
            doc.save(update_fields=["md_content", "html_content", "html_built_at", "updated_at"])
        # 阶段 2: 向量化（文本块 + WeMM 多模态图片块）
        doc.status = Document.Status.INDEXING
        doc.stage_detail = "正在切块 + 向量化…"
        doc.save(update_fields=["status", "stage_detail", "updated_at"])
        def index_progress(done, total):
            update_stage(f"正在向量化 {done}/{total} 个片段；已完成片段可续传")
        n_chunks = run_indexing(md, doc.kb.slug, doc.original_name, doc_id=doc.id,
                                content_list=content_list, on_progress=index_progress)
        doc.chunk_count = n_chunks

        # 阶段 3: 完成
        doc.status = Document.Status.COMPLETED
        doc.stage_detail = f"已完成 · {n_chunks} 个片段"
        doc.save(update_fields=["status", "stage_detail", "chunk_count", "updated_at"])

        # 更新 KB 缓存
        kb = doc.kb
        kb.doc_count = kb.documents.filter(status=Document.Status.COMPLETED).count()
        kb.chunk_count = sum(d.chunk_count for d in kb.documents.filter(status=Document.Status.COMPLETED))
        kb.save(update_fields=["doc_count", "chunk_count", "updated_at"])

        # Feed documents become active only after processing succeeds. A
        # superseded in-flight version must not start AI extraction.
        from .feeds import finalize_feed_document
        if not finalize_feed_document(doc):
            return

        # 追踪表：库（或其父文件夹）启用了追踪 → 后台抽取关键信息登记
        # 图谱提取由用户指定单一关注方面后启动，避免无方向的全书抽取。
        try:
            from . import tracker as _tracker
            _tracker.run_extraction_async(doc.id)
        except Exception:
            logging.getLogger(__name__).exception(
                "追踪表抽取调度失败（不影响文档入库）doc=%s", doc_id)

    except Exception as e:
        # 标记失败
        try:
            doc = Document.objects.get(id=doc_id)
            doc.status = Document.Status.FAILED
            doc.error_msg = str(e)[:2000]
            doc.stage_detail = "处理失败"
            doc.save(update_fields=["status", "error_msg", "stage_detail", "updated_at"])
        except Exception:
            pass


def _page_embed_async(doc_id: str) -> None:
    """后台补建某文档的整页视觉块（管理页开启视觉模式时触发）。"""
    def _run():
        import django
        django.setup()
        from .models import Document
        from .provenance import load_content_list
        try:
            doc = Document.objects.get(id=doc_id)
            if not doc.page_embed or doc.file_type != "pdf":
                return
            cl = load_content_list(doc.id)
            if not cl:
                doc.page_embed = False
                doc.save(update_fields=["page_embed", "updated_at"])
                logging.getLogger(__name__).warning(
                    "视觉模式需版面数据（content_list）——旧入库文档请重新上传，doc=%s", doc_id)
                return
            with _chroma_writer(doc.kb.slug) as vs:
                n = _index_page_chunks(vs, doc, doc.kb.slug, cl)
            if n:
                doc.chunk_count = doc.chunk_count + n
                doc.save(update_fields=["chunk_count", "updated_at"])
                kb = doc.kb
                kb.chunk_count = sum(
                    d.chunk_count for d in kb.documents.filter(status=Document.Status.COMPLETED))
                kb.save(update_fields=["chunk_count", "updated_at"])
        except Exception:
            logging.getLogger(__name__).exception("视觉模式页面向量生成失败 doc=%s", doc_id)

    threading.Thread(target=_run, daemon=True).start()


def process_document_async(doc_id: str) -> None:
    """Persisted pending documents are processed serially by the host queue."""
    from .ingestion import enqueue
    enqueue(str(doc_id))
