"""One-shot jobs that arrive with a deployment.

Whoever can deploy can already change anything the application does, so a request committed in
``maintenance_requests.json`` is authority enough. ``manage.py run_maintenance`` carries each
request out once and records the outcome under the data directory, where a later start sees it
is done. A request only re-embeds or re-queues documents that are already indexed; nothing here
reads a credential or shows a document.
"""
import json
import logging
import re
import threading
from pathlib import Path
from time import monotonic, sleep

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

REQUESTS = Path(__file__).resolve().parent / "maintenance_requests.json"
ACTIONS: dict = {}
_REPORTED = ("id", "action", "kb", "state", "done", "total", "failed", "requeued", "chunks", "resumed", "waiting",
             "errors", "error", "started_at", "finished_at")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
_WAVE = 8            # documents sent back through the queue before the job waits for them
_WAVE_POLL_S = 10
_WAVE_WAIT_S = 1800  # a queue that is held up, say by an OCR service that is down, is not waited for longer
_logger = logging.getLogger(__name__)
_run_lock = threading.Lock()


def _records() -> Path:
    return Path(settings.DATA_DIR) / "maintenance"


def _write(name: str, body: dict) -> None:
    folder = _records()
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / (name + ".tmp")
    temporary.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(folder / name)


def _read(name: str) -> dict:
    try:
        body = json.loads((_records() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _valid(request) -> bool:
    return (isinstance(request, dict) and bool(_ID.fullmatch(str(request.get("id", ""))))
            and request.get("action") in ACTIONS)


def pending() -> list[dict]:
    """Requests not yet carried out on this deployment, in file order."""
    try:
        requests = json.loads(REQUESTS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    records = _records()
    return [request for request in requests
            if _valid(request) and not (records / (request["id"] + ".json")).exists()]


def history(limit: int = 6) -> list[dict]:
    """Outcomes so far and the job in progress, newest first."""
    folder = _records()
    if not folder.is_dir():
        return []
    rows = []
    for path in sorted(folder.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True)[:limit]:
        body = _read(path.name)
        if body:
            rows.append({key: body[key] for key in _REPORTED if key in body})
    return rows


def run_pending(notify=None) -> list[dict]:
    """Carry out the pending requests one after another and return their outcomes."""
    with _run_lock:
        return [run_request(request, notify) for request in pending()]


def run_request(request: dict, notify=None) -> dict:
    outcome = {"id": request["id"], "action": request["action"], "kb": str(request.get("kb", ""))[:120],
               "state": "running", "done": 0, "total": 0, "failed": 0, "started_at": timezone.now().isoformat()}

    def note():
        _write(request["id"] + ".progress.json", outcome)
        if notify:
            notify(outcome)

    earlier = _read(request["id"] + ".progress.json")   # Before the first note() replaces it.
    note()
    try:
        close_old_connections()
        ACTIONS[request["action"]](request, outcome, note, earlier)
        outcome["state"] = "done"
    except Exception as exc:
        _logger.exception("维护任务未完成 %s", request["id"])
        outcome.update(state="failed", error=str(exc)[:300])
    outcome["finished_at"] = timezone.now().isoformat()
    _write(request["id"] + ".json", outcome)   # Its existence is what says the request was carried out.
    (_records() / (request["id"] + ".progress.json")).unlink(missing_ok=True)
    return outcome


def _probe_image() -> str:
    import base64
    import io
    from PIL import Image
    picture = io.BytesIO()
    with Image.new("RGB", (64, 64), (200, 30, 30)) as canvas:
        canvas.save(picture, format="PNG")
    return "data:image/png;base64," + base64.b64encode(picture.getvalue()).decode()


def _unfinished(content_list) -> bool:
    return isinstance(content_list, list) and any(
        isinstance(block, dict) and block.get("ocr_failed") for block in content_list)


def _cut_short(request: dict, earlier) -> dict:
    """The progress of an earlier run of this request that a container restart cut short."""
    earlier = earlier if isinstance(earlier, dict) else {}
    if (earlier.get("action") != request["action"]
            or earlier.get("kb") != str(request.get("kb", ""))[:120]):
        return {}
    return earlier


def _with_queue(ids: list) -> tuple[list, bool]:
    """The documents of these the queue has not finished with, and whether all of them are only
    waiting for the OCR service to come back."""
    from .models import Document
    from .ocr_queue import WAITING
    close_old_connections()
    rows = list(Document.objects.filter(pk__in=ids, status__in=(
        Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING)).values_list("pk", "stage_detail"))
    return [pk for pk, _ in rows], bool(rows) and all(stage == WAITING for _, stage in rows)


def _settle(ids: list) -> None:
    """Wait until the queue has finished with these documents, or is clearly stuck.

    Half an hour without that is a queue held up for its own reasons and is not waited for
    longer. A queue that is only waiting for the OCR service to come back is waited for however
    long it takes: those documents keep their files and their place, and handing over more would
    only take more of the library out of search while nothing can be read.
    """
    deadline = monotonic() + _WAVE_WAIT_S
    while True:
        left, held = _with_queue(ids)
        if not left or (not held and monotonic() >= deadline):
            return
        sleep(_WAVE_POLL_S)
        if held:
            deadline += _WAVE_POLL_S


def reindex_library(request: dict, outcome: dict, note, earlier=None) -> None:
    """Embed every indexed document of a library again from its saved text, figures included.

    A folder library keeps each synced file in a child library of its own; both are covered.
    ``ocr`` decides what is read once more before that: "unfinished" (the default) sends back
    only documents whose recognition left pages unfinished, "all" every document, false none.
    Those go back through the queue a few at a time, waiting for each batch, so the library
    keeps all but a few documents searchable and other people's uploads do not wait behind
    hours of re-recognition; the rest are rebuilt here, one document at a time. After a restart
    the job first waits for what an earlier run left in line. A document whose old vectors
    cannot be removed is left as it is and one whose rebuild fails is marked failed; either way
    it is named in the outcome.
    """
    from django.db.models import Q
    from . import provenance
    from .models import Document, KnowledgeBase
    from .pipeline import _embeddings, _refresh_ingestion_counts, run_indexing, supports_image_embedding
    from .retriever import delete_doc_vectors
    from .spreadsheet_rows import row_documents_q

    again = request.get("ocr", "unfinished")
    if again not in ("unfinished", "all", False):
        raise ValueError("ocr 只能是 unfinished、all 或 false")
    library = KnowledgeBase.objects.filter(slug=str(request.get("kb", ""))[:120]).first()
    if library is None:
        raise ValueError(f"没有名为 {request.get('kb')} 的知识库")
    inside = Q(kb=library) | Q(kb__parent=library)
    readable = ~Q(md_content="") | Q(file_type="pdf", page_embed=True, kb__purpose=KnowledgeBase.Purpose.GALLERY)
    docs = list(Document.objects.filter(inside, readable, status=Document.Status.COMPLETED)
                .exclude(row_documents_q()).select_related("kb").order_by("created_at", "pk"))

    # 上一次执行被容器重启打断：做完的文档不重做，份数接着记。
    earlier = _cut_short(request, earlier)
    carried = {str(item) for item in earlier.get("finished", [])} if isinstance(earlier.get("finished"), list) else set()
    finished = [str(doc.pk) for doc in docs if str(doc.pk) in carried]
    outcome.update(total=len(docs), done=len(finished), resumed=len(finished), finished=finished,
                   **{key: int(earlier.get(key) or 0) for key in ("failed", "requeued", "chunks")})
    if isinstance(earlier.get("errors"), list):
        outcome["errors"] = [str(item) for item in earlier["errors"]]

    # Nothing is deleted before the service has shown it takes a passage and an image.
    client = _embeddings()
    client.embed_query("重建预检")
    if supports_image_embedding(client):
        client.embed_contents([[{"type": "image", "image": _probe_image()}]])

    def missed(doc, reason: str) -> None:
        _logger.error("重新入库未完成 doc=%s：%s", doc.pk, reason)
        outcome["failed"] += 1
        errors = outcome.setdefault("errors", [])
        if len(errors) < 8:
            errors.append(f"{doc.original_name}：{reason}"[:160])

    sent: list = []      # Everything sent back through the queue, earlier runs included
    inflight: list = []  # ... and still in line now
    if carried:
        # What an earlier run sent back and the queue has not finished with goes first, so that
        # a restart does not put a second batch in line behind the first.
        inflight, _ = _with_queue(list(carried))
    if inflight:
        outcome["waiting"] = len(inflight)
        note()
        _settle(inflight)
        sent, inflight = inflight, []
    for doc in docs:
        if str(doc.pk) in carried:
            continue
        close_old_connections()
        content_list = provenance.load_content_list(doc.id)
        if not delete_doc_vectors(doc.kb.slug, doc.original_name):
            missed(doc, "旧向量没有清理掉，文档保持原样")
        elif again == "all" or (again == "unfinished" and _unfinished(content_list)):
            # Back through the queue, which picks it up on its own: the file is read once more
            # and the indexing follows it.
            Document.objects.filter(pk=doc.pk).update(
                status=Document.Status.PENDING, md_content="", html_content="", chunk_count=0, error_msg="",
                stage_detail="重新识别并入库", updated_at=timezone.now())
            outcome["requeued"] += 1
            inflight.append(doc.pk)
            sent.append(doc.pk)
        else:
            try:
                count = run_indexing(doc.md_content, doc.kb.slug, doc.original_name,
                                     doc_id=doc.id, content_list=content_list)
                Document.objects.filter(pk=doc.pk).update(chunk_count=count, updated_at=timezone.now())
                outcome["chunks"] += count
            except Exception as exc:
                _logger.exception("重新入库失败 doc=%s", doc.pk)
                Document.objects.filter(pk=doc.pk).update(
                    status=Document.Status.FAILED, chunk_count=0, error_msg=str(exc)[:2000], stage_detail="处理失败",
                    updated_at=timezone.now())
                missed(doc, "重新入库失败")
        _refresh_ingestion_counts(doc.kb)
        finished.append(str(doc.pk))
        outcome["done"] += 1
        note()
        if len(inflight) >= _WAVE:
            outcome["waiting"] = len(inflight)
            note()
            _settle(inflight)
            inflight = []
    outcome["waiting"] = len(_with_queue(sent)[0]) if sent else 0
    if not library.is_folder:   # A folder's counts are the sum of its children's.
        _refresh_ingestion_counts(library)


ACTIONS["reindex_library"] = reindex_library
