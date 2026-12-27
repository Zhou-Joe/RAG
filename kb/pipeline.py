"""
OCR + 向量化流水线引擎。

处理一份普通上传的 Document：
  1. MD/TXT → 直接读取
  2. PDF    → 调 OvisOCR3 API（支持批量解析）→ Markdown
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
from time import monotonic

from .db_retry import retry_on_db_lock
from .document_cleanup import document_work
import hashlib
import os
import re
import sys
import threading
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
    retrieval_settings,
)
from .md2html import md_to_html  # noqa: E402


# ------------------------------------------------------------------
# OvisOCR3 PDF parsing (independent gateway + model service)
# ------------------------------------------------------------------
def _ocr_pdf(pdf_path: Path, on_progress=None) -> tuple[str, dict[str, str], list | None]:
    """Return Markdown, content-hashed figures, and page-grounded regions."""
    from .ocr_client import parse_pdf
    return parse_pdf(pdf_path, on_progress=on_progress)


def run_ocr(file_path: Path, file_type: str, on_progress=None) -> str:
    """提取文档的 Markdown 文本（兼容旧调用方，只要文本）。"""
    return run_ocr_with_images(file_path, file_type, on_progress)[0]


def run_ocr_with_images(file_path: Path, file_type: str, on_progress=None) -> tuple[str, dict[str, str], list | None]:
    """提取 Markdown + 文档图片 + 版面条目。

    MD/TXT → 直接读取（无图片）；PDF → 调 OvisOCR3 API（正文 + 裁剪插图 + content_list）；
    IMAGE → 直传照片标准化（EXIF 转正 + 缩放）后包装成单图文档。
    返回 (md, images, content_list)；images = {文件名: data:image/...;base64,...}，
    content_list 仅 PDF 有（chunk 溯源用；服务端未返回时为 None）。
    on_progress 仅对 PDF / 大图有效。
    """
    from .document_formats import PRESENTATION_TYPES, office_email_to_markdown

    if file_type in ("md", "markdown", "txt"):
        if on_progress:
            on_progress("正在读取文本文件…")
        return file_path.read_text(encoding="utf-8", errors="ignore"), {}, None
    elif file_type in PRESENTATION_TYPES or file_type in ("docx", "eml", "msg"):
        if on_progress:
            on_progress("正在读取 PowerPoint 幻灯片…" if file_type in PRESENTATION_TYPES else "正在读取 Word 或邮件文件…")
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
    """直传照片 → (md, images)，结构与 OvisOCR3 的 PDF 输出一致，
    落盘/图片块索引/引用缩略图全部复用 PDF 插图链路。

    EXIF 转正（手机竖拍）→ 超 1568px 缩边 → JPEG 重编码 →
    以内容哈希命名（sha256，与 OvisOCR3 约定相同，保证幂等）。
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

# OvisOCR3 图片名 = 内容哈希（sha256，64 位 hex）；兼容 32 位（md5）
_DOC_IMG_NAME_RE = re.compile(r"^[0-9a-f]{32}(?:[0-9a-f]{32})?\.(jpg|jpeg|png|webp)$", re.IGNORECASE)


def doc_image_dir(doc_id) -> Path:
    d = Path(settings.DATA_DIR) / "doc_images" / str(doc_id)
    return d


def save_doc_images(doc_id, images: dict[str, str]) -> int:
    """把 OvisOCR3 返回的 base64 图片落盘。返回新写入的数量（已存在则跳过）。"""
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
# 嵌入前清洗：把 OvisOCR3 的原始 HTML（表格等）转成结构化纯文本。
# 仅用于嵌入路径（run_indexing）；查看页（md_to_html）仍用原始 md_content。
# ------------------------------------------------------------------
# HTML cell parsing is delegated to table_structure; tag syntax may vary.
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
    此时退化为按单元格出现顺序平铺（文本一字不丢）。
    标记本身写坏时（跨度离谱、表格里套表格、标签没闭合）由 table_structure 按最朴素的结构读取，
    一个字不丢，文件照常入库；有几处这样的表格会写进文档的阶段详情（见 damaged_tables）。
    """
    from .table_structure import parse_table, table_text
    try:
        return table_text(table_html)
    except ValueError:
        rows = parse_table(table_html)
    return '\n'.join(' | '.join(c['text'] for c in cells if c['text']) for cells in rows)


def render_ocr_tables(md: str) -> str:
    """Render the visible cells in each OCR table as text, keeping row boundaries.

    A nested table belongs to the table around it, so that one is read whole."""
    from .table_structure import table_spans
    out, last = [], 0
    for start, end in table_spans(md):
        out += [md[last:start], _html_table_to_text(md[start:end])]
        last = end
    out.append(md[last:])
    return ''.join(out)


def _md_for_embedding(md: str) -> str:
    """生成「用于嵌入」的纯文本版 markdown（不改原始 md_content）。

    转换：HTML 表格 → 结构化文本；去 <img>/markdown 图片；<details> 只留正文；
    去 LaTeX 的 $ 包裹；HTML 实体反转义。保留 markdown 标题/列表/段落结构
    （切块仍按 ## 分节）。
    """
    if not md:
        return ""
    # 1. 表格 → 结构化文本
    out = render_ocr_tables(md)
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
    避免表格/段落被硬切断后丢失上下文。OvisOCR3 的原始 HTML（表格/图片）原样保留。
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

    def _post_batch(self, payload):
        if getattr(self, "_http_client", None) is not None:
            return self._http_client.post(self.base_url + "/embed", json=payload)
        return httpx.post(self.base_url + "/embed", json=payload, timeout=self._TIMEOUT)

    def _embed_raw(self, items: list[dict]) -> list[list[float]]:
        """按原生 EmbedItem 列表批量嵌入（text/image_b64/... 任选）。"""
        out: list[list[float]] = []
        for i in range(0, len(items), self._BATCH):
            batch = items[i:i + self._BATCH]
            payload: dict[str, Any] = {"inputs": batch}
            if self.dimensions:
                payload["dimension"] = self.dimensions
            r = self._post_batch(payload)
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
            r = self._post_batch(payload)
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
# 工作站共享的 EmbeddingGemma 2 服务（llama-gate，docker-compose 里的 EMBEDDING_BASE_URL，
# 即 AIGAME_GEMMA_EMBED_BASE，:18086/v1）只认一种图片条目：单一键 {"image": <裸 base64>}。
# 图文同条的 {"text": ..., "image_base64": ...} 和 image_base64 这个键名都被 400 拒绝。
# 是不是这种服务，由环境变量指明，或从那次 400 的措辞里认出。
_LLAMA_GATE_ENDPOINTS: set[str] = set()
# Some OpenAI-compatible embedding servers expect one list of chat messages
# per input. Remember this only after a successful multimodal response.
_CHAT_IMAGE_ENDPOINTS: set[tuple[str, str]] = set()
# A pydantic model keeps no plain class attribute, so the names live here.
_IMAGE_ITEM_KEYS = ("image", "image_b64", "image_base64")


def _llama_gate(base_url: str) -> bool:
    base = (base_url or "").rstrip("/")
    configured = os.environ.get("AIGAME_GEMMA_EMBED_BASE", "").rstrip("/")
    return bool(base) and (bool(configured) and base == configured or base in _LLAMA_GATE_ENDPOINTS)


def _names_image_key(exc: BaseException) -> bool:
    """A 400 whose wording names the single image key: the service refused the item's shape."""
    return getattr(exc, "status_code", None) == 400 and '{"image":' in str(exc)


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

                def _endpoint(self) -> str:
                    base = self.openai_api_base or str(getattr(self.root_client, "base_url", "") or "")
                    return base.rstrip("/")

                @classmethod
                def _is_image(cls, item: dict) -> bool:
                    return any(isinstance(item.get(key), str) for key in _IMAGE_ITEM_KEYS)

                def _single_key_images(self) -> bool:
                    """This endpoint reads an image only as the item {"image": <bare base64>}."""
                    return _llama_gate(self._endpoint())

                def _media_batch(self) -> int:
                    # An image costs far more than a passage: media requests stay small.
                    return max(1, min(8, self._batch()))

                def _create(self, items: list[dict] | list[list[dict]]) -> list[list[float]]:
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

                @classmethod
                def _its_way(cls, item: dict) -> dict:
                    """The item as llama-gate reads it: the image alone under its one key."""
                    for key in _IMAGE_ITEM_KEYS:
                        if isinstance(item.get(key), str):
                            return {"image": cls._bare_b64(item[key])}
                    return item

                @classmethod
                def _chat_input(cls, item: dict) -> list[dict]:
                    content = []
                    if item.get("text"):
                        content.append({"type": "text", "text": item["text"]})
                    if cls._is_image(item):
                        image = cls._its_way(item)["image"]
                        # The native item formats strip the MIME prefix. The image
                        # encoders used by _index_image_chunks supply JPEG, PNG or WebP.
                        mime = "png" if image.startswith("iVBOR") else "webp" if image.startswith("UklGR") else "jpeg"
                        url = f"data:image/{mime};base64,{image}"
                        content.append({"type": "image_url", "image_url": {"url": url}})
                    return [{"role": "user", "content": content}]

                def _request(self, items: list[dict]) -> list[list[float]]:
                    media = any(self._is_image(item) for item in items)
                    endpoint = (self._endpoint(), self.model)
                    if media and endpoint in _CHAT_IMAGE_ENDPOINTS:
                        return self._create([self._chat_input(item) for item in items])
                    try:
                        return self._create(items)
                    except Exception as exc:
                        # This schema rejects dictionaries in input, but accepts a
                        # batch of conversations. One conversation per image keeps
                        # the response aligned with the original chunks.
                        if media and getattr(exc, "status_code", None) == 400:
                            detail = str(exc)
                            if ("body.input.0" in detail and "list_type" in detail
                                    and ("ChatCompletion" in detail or "int_type" in detail)):
                                vectors = self._create([self._chat_input(item) for item in items])
                                _CHAT_IMAGE_ENDPOINTS.add(endpoint)
                                return vectors
                        # The refusal names the one key it reads: remember the endpoint and send the
                        # images that way, this time and from then on.
                        if self._single_key_images() or not _names_image_key(exc) or not media:
                            raise
                    _LLAMA_GATE_ENDPOINTS.add(self._endpoint())
                    return self._create([self._its_way(item) for item in items])

                def _create_batched(self, items: list[dict]) -> list[list[float]]:
                    out: list[list[float]] = []
                    media = any(self._is_image(item) for item in items)
                    n = self._media_batch() if media else self._batch()
                    for i in range(0, len(items), n):
                        out.extend(self._request(items[i:i + n]))
                    return out

                @staticmethod
                def _bare_b64(value: str) -> str:
                    # image_base64 只收裸 base64，data URL 前缀须剥掉
                    return value.split(",", 1)[-1] if value.startswith("data:") else value

                def _embed_raw(self, items: list[dict]) -> list[list[float]]:
                    """兼容 WeMM 原生条目写法（image_b64 / image / image_base64）。"""
                    image_key = "image" if self._single_key_images() else "image_base64"
                    normalized: list[dict[str, Any]] = []
                    for item in items:
                        out: dict[str, Any] = {}
                        for k, v in item.items():
                            key = image_key if k in _IMAGE_ITEM_KEYS else k
                            if key == image_key and isinstance(v, str):
                                v = self._bare_b64(v)
                            out[key] = v
                        normalized.append(out)
                    return self._create_batched(normalized)

                def embed_contents(self, inputs: list[list[dict]]) -> list[list[float]]:
                    """图文交错 content → 服务端融合条目（每条目一张图）。

                    与 WeMMEmbeddings.embed_contents 同签名，故图片块/整页块索引
                    无需区分两种服务；文本按出现顺序拼接。llama-gate 只把图片单独作为
                    一个条目来读，旁边的文字进不了这条向量（仍随块写进检索库）。
                    """
                    single = self._single_key_images()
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
                        text = "\n".join(t for t in texts if t)
                        if single and images:
                            items.append({"image": self._bare_b64(images[0])})
                            continue
                        item: dict[str, Any] = {"text": text}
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


def _embeddings(*, cached=False):
    from .personal_embedding import AccountEmbeddings
    from .personal_services import current
    e = embedding_settings()
    default = _build_embeddings(e)
    return AccountEmbeddings(default, e) if cached or current("embedding") else default


def _build_embeddings(e, http_client=None, *, timeout=None):
    native_class = _native_embedding_class(e["model"], e["base_url"])
    if native_class is not None:
        if not e["base_url"]:
            raise ValueError("向量服务未配置 Base URL。")
        native = native_class(base_url=e["base_url"], dimensions=e["dimensions"])
        native._http_client = http_client
        return native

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
        **({"http_client": http_client} if http_client is not None else {}),
        model=e["model"],
        dimensions=e["dimensions"],
        # Ollama's OpenAI-compatible API does not need authentication, but the
        # OpenAI SDK still requires a non-empty value when constructing it.
        api_key=e["api_key"] or "local-no-key",
        base_url=e["base_url"],
        check_embedding_ctx_length=False,
        chunk_size=batch_size,
        request_timeout=request_timeout if timeout is None else timeout,
        max_retries=0,
    )


def _kb_persist_dir(kb_slug: str) -> Path:
    d = Path(settings.CHROMA_ROOT) / kb_slug
    d.mkdir(parents=True, exist_ok=True)
    return d


# SharedSystemClient 的注册与最后一次 close 必须串行，包括检索缓存的淘汰。
# 先获取目录文件锁，再获取此锁。查询、复制和写入向量时不持有此锁。
CHROMA_LOCK = threading.RLock()


@contextlib.contextmanager
def closing_chroma(client):
    try:
        yield client
    finally:
        with CHROMA_LOCK:
            client.close()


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
    path = _kb_persist_dir(kb_slug)
    with CHROMA_LOCK:
        return PersistentClient(path=str(path), settings=chroma_settings())


@contextlib.contextmanager
def _chroma_writer(kb_slug: str):
    """入库用的 Chroma 句柄，用完即关。

    不关的话它的 sqlite 连接和线程一直占到进程退出：入库过多少个库，就常驻
    多少套，检索侧的客户端缓存上限也就管不住它们。
    """
    from .folder_vectors import source_write
    with source_write(kb_slug):
        embeddings = _embeddings()
        path = _kb_persist_dir(kb_slug)
        with CHROMA_LOCK:
            vs = Chroma(
                collection_name=_chroma_collection_name(kb_slug),
                embedding_function=embeddings,
                persist_directory=str(path),
                client_settings=chroma_settings(),
            )
        try:
            yield vs
        finally:
            with CHROMA_LOCK, contextlib.suppress(Exception):
                vs._client.close()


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
    上下几行（OvisOCR3 把图注渲染为图片上/下方段落）。无文本锚定的裸图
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
                  content_list: list | None = None, *, min_bytes=_IMG_MIN_BYTES) -> list[tuple[Any, Path]]:
    """提取文档图片 → (chunk, 图片文件路径) 列表。

    图片来源 = md 引用 ∪ content_list 的 image/chart 条目：OvisOCR3 对表格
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
            if not p.is_file() or p.stat().st_size < min_bytes:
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
                        source_name: str, doc_id=None, *, image_only=False) -> int:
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
        mime = {".png": "image/png", ".webp": "image/webp"}.get(p.suffix.lower(), "image/jpeg")
        return f"data:{mime};base64," + b64mod.b64encode(p.read_bytes()).decode()

    def _raw_b64(p: Path) -> str:
        # image_b64 字段只收裸 base64（服务端拒绝 data URL：Only base64 data is allowed，
        # 已对 192.168.1.10:8300 实测确认）
        return b64mod.b64encode(p.read_bytes()).decode()

    inputs: list[list[dict]] = []
    for chunk, p in img_items:
        parts = [{"type": "image", "image": _data_url(p)}]
        if not image_only:
            parts.insert(0, {"type": "text", "text": chunk.page_content})
        inputs.append(parts)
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
        write = col.upsert if image_only else col.add
        write(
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
# 视觉文档模式：整页渲染 + 页文本锚定的多模态块（适用于图纸或图片型 PDF）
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


def _page_chunks(source_name: str, content_list: list, page_count: int | None = None) -> list[tuple[Any, int]]:
    """整页块：page_content = 【第N页】+ 页面文本（锚定），metadata 带
    type=image（图片召回道可召回）与 page=N（消费端区分页面块与插图块）。"""
    from langchain_core.documents import Document as _Doc
    input_version = _embed_input_version("media")
    out: list[tuple[Any, int]] = []
    texts = page_texts(content_list)
    pages = range(page_count) if page_count is not None else sorted(texts)
    for page in pages:
        text = texts.get(page, "")
        content = f"【第{page + 1}页】{text or '页面图像'}"
        out.append((_Doc(page_content=content, metadata={
            "source": source_name, "section": f"第{page + 1}页",
            "type": "image", "image": f"page{page}", "page": page,
            "embedding_input_version": input_version,
        }), page))
    return out


def _index_page_chunks(vs, doc, kb_slug: str, content_list: list, *, page_count=None, missing_only=False) -> int:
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
    items = _page_chunks(doc.original_name, content_list, page_count)
    if missing_only:
        from .media_coverage import present
        known = present(vs._collection, (f"page-{doc.pk}-{p}" for _, p in items))
        items = [(c, p) for c, p in items if f"page-{doc.pk}-{p}" not in known]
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
            inputs = []
            for url, chunk, _page in usable:
                parts = [{"type": "image", "image": url}]
                if not doc.visual_album:
                    parts.insert(0, {"type": "text", "text": chunk.page_content})
                inputs.append(parts)
            batch_vecs = ef.embed_contents(inputs)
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
        from django.db import transaction
        from .models import Document
        with transaction.atomic():
            # Rendering and inference run without a DB lock. Publish only for
            # the same toggle revision, while holding the same row as the UI.
            if doc.page_embed and not Document.objects.select_for_update().filter(
                    pk=doc.pk, page_embed=True, media_revision=doc.media_revision).exclude(status="disabled").exists():
                return 0
            vs._collection.upsert(ids=ids, embeddings=vecs, documents=docs, metadatas=metas)
            ChunkProvenance.objects.bulk_create(prov_rows, batch_size=500, ignore_conflicts=True)
        return len(ids)
    except Exception:
        log.exception("整页块写入失败 kb=%s doc=%s", kb_slug, doc.id)
        return 0


def _remove_page_chunks(kb_slug: str, doc_id, *, revision=None) -> int:
    """删除某文档的全部整页块（关闭视觉文档模式时）。返回删除向量数。"""
    from .models import ChunkProvenance

    pages = ChunkProvenance.objects.filter(document_id=doc_id, chunk_id__startswith=f"page-{doc_id}-")
    ids = list(pages.values_list("chunk_id", flat=True))
    if ids:
        from .folder_vectors import source_write
        with source_write(kb_slug), closing_chroma(chroma_client(kb_slug)) as client:
            from .models import Document
            if revision is not None and not Document.objects.filter(
                    pk=doc_id, page_embed=False, media_revision=revision).exists():
                return 0
            collection = client.get_collection(_chroma_collection_name(kb_slug))
            for start in range(0, len(ids), 500):
                collection.delete(ids=ids[start:start + 500])
            pages.delete()
    return len(ids)


def _document_text_chunks(doc, md, source_name):
    if doc and doc.file_type == "txt" and doc.kb.purpose == "sharepoint":
        messages = list(doc.thread_messages.all())
        if messages:
            # Split at trusted boundaries before Markdown cleanup or chunk overlap.
            chunks = []
            for message in messages:
                text = md[message.start:message.start + message.length]
                section = _section_aware_chunk(_md_for_embedding(text), source_name)
                for chunk in section:
                    chunk.metadata["section"] = message.section
                chunks.extend(section)
            return chunks, None  # TXT files have no page coordinates to map.
    clean_md = _md_for_embedding(md)
    if md.strip() and not clean_md.strip():
        raise ValueError("解析内容清洗后为空，停止索引，请核对原文")
    return _section_aware_chunk(clean_md, source_name), clean_md


def run_indexing(md_content: str, kb_slug: str, source_name: str, doc_id=None,
                 content_list=None, on_progress=None) -> int:
    if doc_id is None:
        return _run_indexing(md_content, kb_slug, source_name, doc_id, content_list, on_progress)
    with document_work(doc_id) as live:
        if not live:
            raise SpreadsheetModeChanged
        return _run_indexing(md_content, kb_slug, source_name, doc_id, content_list, on_progress)


def _run_indexing(md_content: str, kb_slug: str, source_name: str, doc_id=None,
                  content_list=None, on_progress=None) -> int:
    """切块 + 向量化 → 写入该 KB 的 Chroma。返回 chunk 数。

    嵌入前先清洗：把 OvisOCR3 的原始 HTML 表格转成结构化纯文本（仅此路径清洗；
    查看页 md_to_html 仍用原始 md_content 渲染真表格）。
    doc_id 提供时，PDF 图片作为独立多模态块入同一向量库（需 WeMM），
    且 content_list（OvisOCR3 版面条目）提供时为每个 chunk 写页码/坐标溯源
    （ChunkProvenance，证据面板与「第 N 页」引用的数据源）。
    """
    source_doc = None
    if doc_id:
        from .models import Document
        from .spreadsheet_rows import uses_rows
        source_doc = Document.objects.select_related('kb__parent').filter(pk=doc_id).first()
        if source_doc is None or source_doc.status == Document.Status.DISABLED:
            raise SpreadsheetModeChanged
        if uses_rows(source_doc):
            raise ValueError('表格查询库不生成向量索引，请使用表格导入流程。')
    photo = bool(source_doc and source_doc.file_type == "image")
    gallery_photo = photo and source_doc.kb.purpose == "gallery"
    mailbox_photo = bool(photo and source_doc.kb.parent_id
                         and getattr(getattr(source_doc.kb.parent, "sharepoint_source", None), "provider", "") == "outlook")
    visual_only = gallery_photo or bool(source_doc and source_doc.visual_album)
    chunks, clean_md = ([], "") if visual_only else _document_text_chunks(source_doc, md_content, source_name)
    if not chunks and not doc_id:
        return 0
    with _chroma_writer(kb_slug) as vs:
        # A standalone photo's text is just its storage filename. Keep that link
        # separate from the pixels. Older text-only libraries still accept filenames.
        drawing_images = set()
        if source_doc and source_doc.kb.purpose == "drawings" and source_doc.file_type != "pdf":
            drawing_images = set(source_doc.drawing_sheets.exclude(data__kind="not_drawing")
                                 .exclude(image="").values_list("image", flat=True))
        require_image = (gallery_photo or mailbox_photo or bool(drawing_images)
                         or (photo and supports_image_embedding(vs._embedding_function)))
        chunk_ids: list[str] = []
        if chunks or visual_only:
            fingerprint = _embedding_fingerprint(embedding_settings())
            metadata = vs._collection.metadata or {}
            previous = metadata.get("embedding_fingerprint")
            if previous and previous != fingerprint:
                raise ValueError("向量模型配置已变化，请重建该库，不能继续混用旧模型片段")
            if not previous:
                vs._collection.modify(metadata={**metadata, "embedding_fingerprint": fingerprint})
        if chunks:
            from .index_batches import write_batches
            from . import keyword_index
            ef = vs._embedding_function
            batch_size = getattr(ef, "chunk_size", getattr(ef, "_BATCH", 4))
            chunk_ids = write_batches(vs, chunks, identity=doc_id or (kb_slug, source_name),
                                      fingerprint=fingerprint, batch_size=batch_size,
                                      progress=on_progress, document_id=doc_id)
            # Publish keyword rows only after vectors succeed.
            same_name = (source_doc and
                         source_doc.kb.documents.filter(original_name=source_name).exclude(pk=doc_id).exists())
            keyword_index.add_chunks(kb_slug, chunks, ids=chunk_ids, strict=True,
                                     shared_name=bool(same_name), document_id=doc_id)
        n_img = 0
        img_names: list[str] = []
        if doc_id:
            cl = None
            img_items = []
            try:
                from .provenance import parse_content_list as _parse_cl
                cl = _parse_cl(content_list) if content_list is not None else None
                img_items = _image_chunks(md_content, source_name, doc_id,
                                          content_list=cl, min_bytes=1 if require_image else _IMG_MIN_BYTES)
                n_img = _index_image_chunks(vs, img_items, kb_slug, source_name,
                                            doc_id=doc_id, image_only=require_image)
                img_names = [c.metadata.get("image", "") for c, _p in img_items]
            except Exception:
                logging.getLogger(__name__).exception(
                    "图片块索引失败（不影响文本块）doc=%s", doc_id)
            # chunk 溯源（页码 + 版面 bbox）：content_list 为空 → 清掉旧行即可
            # （无溯源，引用退化到原文切片页）
            try:
                from . import provenance as _prov
                _prov.persist_content_list(doc_id, content_list)
                if content_list and source_doc:
                    _prov.save_provenance(source_doc, kb_slug, chunk_ids, chunks, clean_md,
                                          content_list, image_names=img_names)
                else:
                    from .models import ChunkProvenance
                    ChunkProvenance.objects.filter(document_id=doc_id).delete()
            except Exception:
                logging.getLogger(__name__).exception("chunk 溯源写入失败（不影响向量入库）doc=%s", doc_id)
            if drawing_images and (not drawing_images.issubset(img_names) or n_img < len(drawing_images)):
                raise ValueError("图纸画面索引未完成。请检查站点的多模态向量服务后重试。")
            if require_image and not n_img:
                raise ValueError("图片向量未写入。请检查站点的多模态向量服务后重试。")
            from . import media_coverage
            page_count = rendered = 0
            if source_doc and source_doc.page_embed and source_doc.file_type == "pdf":
                page_count = media_coverage.page_count(source_doc)
                rendered = _index_page_chunks(vs, source_doc, kb_slug, cl or [], page_count=page_count)
                if (visual_only and (not page_count or rendered != page_count)
                        and Document.objects.filter(pk=doc_id, page_embed=True).exists()):
                    raise ValueError("整页视觉索引未完成。请检查站点的多模态向量服务后重试。")
            stats = media_coverage.coverage(len(img_items), n_img, page_count, rendered)
            if stats["missing"] and not supports_image_embedding(vs._embedding_function):
                stats["unsupported"] = True
            media_coverage.save(source_doc, stats)
            n_img += rendered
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
    from .feeds import _delete_vectors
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
    if not _publish_document(doc, "md_content", "html_content", "html_built_at", "chunk_count",
                             "status", "stage_detail", "error_msg"):
        return
    try:
        from .tracker import run_extraction_async
        run_extraction_async(doc.id)
    except Exception:
        logging.getLogger(__name__).exception(
            "追踪表抽取调度失败（不影响采集文档入库）doc=%s", doc.id)


def process_document(doc_id: str, *, index_lane=None) -> None:
    from .personal_services import document_routes, use_routes
    with use_routes(document_routes(doc_id)):
        _process_document(doc_id, index_lane=index_lane)


@retry_on_db_lock(base_delay=0.05)
def _save_stage(doc, *fields):
    from django.db import transaction
    from django.utils import timezone
    current = type(doc).objects.filter(pk=doc.pk).exclude(status=doc.Status.DISABLED)
    if doc.is_spreadsheet:
        current = current.filter(spreadsheet_revision=doc.spreadsheet_revision)
    if fields == ("stage_detail",):
        # Frequent OCR/index progress has no post-save consumers; fence it in one write.
        if not current.update(stage_detail=doc.stage_detail, updated_at=timezone.now()):
            raise SpreadsheetModeChanged
        return
    with transaction.atomic(savepoint=False):
        if not current.select_for_update().exists():
            raise SpreadsheetModeChanged
        doc.save(update_fields=[*fields, "updated_at"])


class SpreadsheetModeChanged(Exception):
    """The durable queue already contains a newer mode for this file."""


@retry_on_db_lock(base_delay=0.05)
def _refresh_ingestion_counts(kb):
    from django.db import transaction
    from django.db.models import Count, Sum
    from .models import Document, KnowledgeBase
    from django.utils import timezone
    with transaction.atomic():
        totals = kb.documents.filter(status=Document.Status.COMPLETED).aggregate(
            count=Count("pk"), chunks=Sum("chunk_count", default=0))
        KnowledgeBase.objects.filter(pk=kb.pk).update(doc_count=totals["count"], chunk_count=totals["chunks"],
                                                      updated_at=timezone.now())


@retry_on_db_lock(base_delay=0.05)
def _publish_document(doc, *fields):
    from django.db import transaction
    from .descriptions import enqueue_import
    from .feeds import finalize_feed_document
    with transaction.atomic():
        from .document_controls import lock_publication
        lock_publication(doc)
        _save_stage(doc, *fields)
        _refresh_ingestion_counts(doc.kb)
        if not finalize_feed_document(doc):
            return False
        from .sharepoint_sync import publish
        publish(doc)
        from .tracker_sheet_ingestion import document_ready
        document_ready(doc)
        from .archive import document_ready as archive_document_ready
        archive_document_ready(doc)
        enqueue_import(doc)
        return True


def _process_document(doc_id: str, *, index_lane=None) -> None:
    """处理一份 Document 的完整流水线（OCR → 切块 → 向量化）。

    设计为在后台线程中执行；内部捕获所有异常并更新 Document.status。
    """
    # 延迟 import 避免 AppRegistryNotReady
    import django
    django.setup()
    with document_work(doc_id) as live:
        if live:
            _process_locked(doc_id, index_lane=index_lane)


def _process_locked(doc_id, *, index_lane=None):
    from .models import Document

    doc = None
    try:
        doc = Document.objects.select_related("kb", "kb__parent").defer("html_content").get(id=doc_id)
        if doc.status == Document.Status.DISABLED:
            return
        from .spreadsheet_rows import uses_rows, import_spreadsheet_document
        if doc.is_spreadsheet and index_lane is not None:
            index_lane.wait()
            index_lane = None
        if uses_rows(doc):
            if doc.spreadsheet_revision:
                from .spreadsheet_rows import drop_vector_index
                drop_vector_index(doc)
            import_spreadsheet_document(doc)
            return
        from .feeds import is_current_feed_document, is_nonembedded_feed_document
        if not is_current_feed_document(doc):
            doc.status = Document.Status.SUPERSEDED
            doc.stage_detail = "已由更新版本替代"
            _save_stage(doc, "status", "stage_detail")
            return
        if is_nonembedded_feed_document(doc):
            if index_lane is not None:
                index_lane.wait()
            _process_nonembedded_feed_document(doc)
            return
        started = monotonic()
        file_path = Path(doc.file.path)

        # 进度回调：更新 stage_detail
        def update_stage(detail: str):
            doc.stage_detail = detail
            _save_stage(doc, "stage_detail")

        doc.error_msg = ""
        _save_stage(doc, "error_msg")
        if doc.visual_album:
            md, content_list = "", None
        elif doc.md_content:
            # Resume indexing without another OCR request or overwriting edits.
            from .provenance import load_content_list
            md, content_list = doc.md_content, load_content_list(doc.id)
        else:
            # 阶段 1: OCR（PDF 同时取回图片并落盘）
            doc.status = Document.Status.OCR
            doc.stage_detail = "开始 OCR…" if doc.file_type == "pdf" else "正在读取文件…"
            _save_stage(doc, "status", "stage_detail")
            if doc.kb.purpose == "drawings":
                from .drawing_reader import drawing_document
                if doc.chunk_count:
                    from .spreadsheet_rows import drop_vector_index
                    drop_vector_index(doc)
                md, images, content_list = drawing_document(doc, update_stage)
            else:
                md, images, content_list = run_ocr_with_images(file_path, doc.file_type, on_progress=update_stage)
            if doc.file_type == "pdf":
                from .ocr_queue import succeeded
                succeeded(doc.pk)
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
            _save_stage(doc, "md_content", "html_content", "html_built_at")
        parsed = monotonic()
        doc.status = Document.Status.INDEXING
        doc.stage_detail = "正在建立画面索引…" if doc.visual_album or doc.file_type == "image" else "正在切块 + 向量化…"
        _save_stage(doc, "status", "stage_detail")
        if index_lane is None:
            _finish_document(doc, md, content_list, started, parsed)
        else:
            from functools import partial
            from .personal_services import scoped_worker
            work = partial(_finish_document, doc, md, content_list, started, parsed)
            index_lane.submit(scoped_worker(work))
    except Exception as exc:
        outage = None
        if doc is not None and doc.file_type == "pdf" and isinstance(exc, RuntimeError):
            from .ovisocr import ServiceUnavailable
            outage = exc if isinstance(exc, ServiceUnavailable) else None
        if outage is not None:
            _ocr_waiting(doc, outage)
        elif not isinstance(exc, SpreadsheetModeChanged):
            _document_failed(doc_id, exc, doc.spreadsheet_revision if doc and doc.is_spreadsheet else None)
        from .sharepoint_sync import clean_interrupted_revision
        clean_interrupted_revision(doc)


@retry_on_db_lock(base_delay=0.05)
def _document_failed(doc_id, exc, spreadsheet_revision=None):
    from .models import Document
    from .tracker_items import source_failed
    from django.utils import timezone
    doc = Document.objects.only("pk", "tracker_item_id", "original_name").filter(pk=doc_id).first()
    if doc:
        target = Document.objects.filter(pk=doc_id).exclude(status=Document.Status.DISABLED)
        if spreadsheet_revision is not None:
            target = target.filter(spreadsheet_revision=spreadsheet_revision)
        if target.update(status=Document.Status.FAILED, error_msg=str(exc)[:2000],
                         stage_detail="处理失败", updated_at=timezone.now()):
            source_failed(doc)


@retry_on_db_lock(base_delay=0.05)
def _ocr_waiting(doc, exc):
    """The OCR service did not answer. The file stays on disk and the document keeps its place in
    the queue; the worker offers PDFs again when its next attempt is due."""
    from .models import Document
    from .ocr_queue import BLAME_LIMIT, DOC_PROBLEM, WAITING, failed, forget
    if failed(doc.pk):
        doc.status, doc.error_msg = Document.Status.PENDING, str(exc)[:2000]
        doc.stage_detail = WAITING
        _save_stage(doc, "status", "stage_detail", "error_msg")
        return
    # Other PDFs went through since this one last failed: the service works, this file does not.
    forget(doc.pk)
    _document_failed(doc.pk, RuntimeError(f"{DOC_PROBLEM}，这份文件重试 {BLAME_LIMIT} 次仍未成功：{exc}"))


def _finish_document(doc, md, content_list, started, parsed):
    # The index lane can start after the parser releases the lock. A failed
    # lock must fail this job, not propagate to the next lane submission.
    try:
        with document_work(doc.pk) as live:
            if live:
                _finish_locked(doc, md, content_list, started, parsed)
    except Exception as exc:
        _document_failed(doc.pk, exc, doc.spreadsheet_revision if doc.is_spreadsheet else None)


def _finish_locked(doc, md, content_list, started, parsed):
    from .models import Document
    doc_id = doc.pk
    index_start = monotonic()
    try:
        def index_progress(done, total):
            doc.stage_detail = f"正在向量化 {done}/{total} 个片段；已完成片段可续传"
            _save_stage(doc, "stage_detail")
        n_chunks = run_indexing(md, doc.kb.slug, doc.original_name, doc_id=doc.id,
                                content_list=content_list, on_progress=index_progress)
        doc.chunk_count = n_chunks

        from .document_outline import document_index
        try:
            document_index(doc, blocks=content_list)
        except Exception:
            logging.getLogger(__name__).exception("章节目录暂未生成，读取时重建 doc=%s", doc_id)

        # 阶段 3: 完成。个别页 OCR 未完成的文档照常入库，正文里已标注，这里点出页码。
        from .ovisocr import pages_label
        unfinished = [block["page_idx"] + 1 for block in content_list or []
                      if isinstance(block, dict) and block.get("ocr_failed")]
        doc.status = Document.Status.COMPLETED
        doc.stage_detail = f"已完成 · {n_chunks} 个片段"
        if unfinished:
            doc.stage_detail += f" · 第 {pages_label(unfinished)} 页 OCR 未完成"
            logging.getLogger(__name__).warning(
                "doc=%s 有 %d 页 OCR 未完成，已标注后入库：%s", doc_id, len(unfinished), unfinished[:50])
        # OCR 把表格标记写坏的（跨度离谱、表格里套表格、标签没闭合）已按最朴素的结构读进来，一个字不丢；
        # 这里点出有几处，核对原表时知道该看哪里。
        from .table_structure import damaged_tables
        damaged = damaged_tables(md)
        if damaged:
            doc.stage_detail += f" · {damaged} 处表格结构异常，请核对原表"
            logging.getLogger(__name__).warning(
                "doc=%s 有 %d 处表格结构异常，已按假设读取后入库", doc_id, damaged)
        if not _publish_document(doc, "status", "stage_detail", "chunk_count"):
            return

        # 追踪表：库（或其父文件夹）启用了追踪 → 后台抽取关键信息登记
        # 图谱提取由用户指定单一关注方面后启动，避免无方向的全书抽取。
        try:
            from . import tracker as _tracker
            _tracker.run_extraction_async(doc.id)
        except Exception:
            logging.getLogger(__name__).exception(
                "追踪表抽取调度失败（不影响文档入库）doc=%s", doc_id)

    except Exception as exc:
        if not isinstance(exc, SpreadsheetModeChanged):
            _document_failed(doc_id, exc, doc.spreadsheet_revision if doc.is_spreadsheet else None)
        from .sharepoint_sync import clean_interrupted_revision
        clean_interrupted_revision(doc)
    finally:
        logging.getLogger("kb.ingestion.timing").info(
            "doc=%s parse_s=%.3f index_wait_s=%.3f index_s=%.3f",
            doc_id, parsed - started, index_start - parsed, monotonic() - index_start)


def _page_embed_async(doc_id: str) -> None:
    """后台补建某文档的整页视觉块（管理页开启视觉模式时触发）。"""
    def _run():
        import django
        django.setup()
        from django.db import connections
        try:
            with document_work(doc_id) as live:
                if live:
                    _write_pages()
        except Exception:
            logging.getLogger(__name__).exception("视觉模式页面向量生成失败 doc=%s", doc_id)
        finally:
            connections.close_all()

    def _write_pages():
        from .models import Document
        from .provenance import load_content_list
        doc = Document.objects.select_related("kb").filter(id=doc_id, page_embed=True, file_type="pdf").exclude(
            status=Document.Status.DISABLED).first()
        if doc is None:
            return
        cl = load_content_list(doc.id)
        from . import media_coverage
        from .personal_services import document_routes, use_routes
        from django.db import transaction
        from django.utils import timezone
        old = doc.media_coverage
        count = 0
        try:
            with use_routes(document_routes(doc.pk)):
                try:
                    count = media_coverage.page_count(doc)
                except Exception:
                    if not cl:
                        raise
                    # Older or damaged PDFs may only have saved layout anchors.
                    count = max((b["page_idx"] for b in cl if isinstance(b, dict)
                                 and type(b.get("page_idx")) is int), default=0) + 1
                    with _chroma_writer(doc.kb.slug) as vs:
                        n = _index_page_chunks(vs, doc, doc.kb.slug, cl)
                else:
                    with _chroma_writer(doc.kb.slug) as vs:
                        n = _index_page_chunks(vs, doc, doc.kb.slug, cl or [], page_count=count)
        except Exception:
            logging.getLogger(__name__).exception("视觉索引生成失败 doc=%s", doc_id)
            n, count = 0, max(count, 1)
        stats = media_coverage.coverage(old.get("images", 0), old.get("indexed", 0), count, n)
        with transaction.atomic():
            current = Document.objects.filter(pk=doc_id, media_revision=doc.media_revision,
                                              page_embed=True).exclude(status=Document.Status.DISABLED)
            if current.update(chunk_count=max(0, doc.chunk_count - old.get("rendered", 0) + n),
                              media_coverage=stats, media_retry_at=media_coverage.due(stats),
                              updated_at=timezone.now()):
                _refresh_ingestion_counts(doc.kb)

    from .personal_services import scoped_worker
    threading.Thread(target=scoped_worker(_run), daemon=True).start()


def process_document_async(doc_id: str) -> None:
    """Persisted pending documents are processed serially by the host queue."""
    from .ingestion import enqueue
    enqueue(str(doc_id))
