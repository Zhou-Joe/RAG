"""One durable document queue per deployment host.

Document.status is the queue; Chroma IDs are the embedding checkpoints.
A host file lock prevents two web workers from processing it concurrently
（Linux/macOS 用 fcntl，Windows 用 msvcrt）.
"""
import re
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from .db_retry import retry_on_db_lock

try:
    import fcntl

    def _try_lock(fh) -> bool:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:  # 含 BlockingIOError：锁被其它 worker 持有
            return False
except ImportError:  # Windows 无 fcntl：锁文件首字节，进程退出自动释放
    import msvcrt

    def _try_lock(fh) -> bool:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

_guard = threading.Lock()
_thread = None
_wake = threading.Event()
logger = logging.getLogger(__name__)


# status → progress 百分比映射
_PROGRESS = {
    "pending": 0, "ocr": 25, "indexing": 75,
    "completed": 100, "failed": 100,
}


def document_progress(doc):
    if doc.status == "indexing":
        match = re.search(r"正在向量化 (\d+)/(\d+)", doc.stage_detail or "")
        if match and int(match[2]):
            return min(95, 30 + int(65 * int(match[1]) / int(match[2])))
    return _PROGRESS.get(doc.status, 0)


def recover_interrupted():
    from .models import Document
    return Document.objects.filter(status__in=[Document.Status.OCR, Document.Status.INDEXING]).update(
        status=Document.Status.PENDING, stage_detail="服务重启，等待从保存进度继续", updated_at=timezone.now())


def _resume_extractions(jobs):
    """Only start two recovery workers. Database claims stay pending until a worker is free."""
    from collections import deque
    from django.db import connections
    from .models import TrackerRow
    from .tracker import run_extraction

    waiting = deque(jobs)

    def work():
        while True:
            try:
                doc_id, tracker_id = waiting.popleft()
            except IndexError:
                return
            try:
                # A queued row might have been deleted, completed or disabled in the meantime.
                pending = TrackerRow.objects.filter(status="pending", tracker__enabled=True)
                if tracker_id is None:
                    pending = pending.filter(item__documents__pk=doc_id)
                else:
                    pending = pending.filter(document_id=doc_id, tracker_id=tracker_id, source_row__isnull=True)
                if pending.exists():
                    run_extraction(doc_id, tracker_id)
            except Exception:
                logger.exception("追踪表恢复抽取失败 doc=%s", doc_id)
            finally:
                connections.close_all()

    workers = [threading.Thread(target=work, name="tracker-recovery", daemon=True)
               for _ in range(min(len(waiting), 2))]
    for worker in workers:
        worker.start()
    return workers


def _recover_logged():
    """退回处理中断的文档。这一步抛异常会让线程整个退出：队列从此停摆，
    处理中的文件永远停在原阶段，直到有人再上传一份才会把线程重新拉起。"""
    jobs = []

    def enqueue(doc_id, tracker_id=None):
        jobs.append((doc_id, tracker_id))

    try:
        from .tracker_items import resume_ready_items
        from .descriptions import recover_descriptions
        recovered = recover_interrupted()
        from .archive import recover as recover_archive
        recover_archive()   # 分析中断的回到 pending；项目信息表对照中断的回到 matching
        recover_descriptions()
        from .tracker import recover_interrupted_rows
        recover_interrupted_rows(enqueue=enqueue)
        from .ocr_queue import reset
        reset()
        if requeue_ocr_outages():
            logger.warning("OCR 服务曾断连，当时失败的文档退回队列重试")
        from .models import TrackerSheetSource
        TrackerSheetSource.objects.filter(status="running").update(status="pending", updated_at=timezone.now())
        if recovered:
            logger.warning("服务重启，%d 份处理中的文档退回队列继续", recovered)
        resume_ready_items(enqueue=enqueue)
        from .models import TrackerRow
        reports = TrackerRow.objects.filter(document__split_pdf_reports=True, document__status="completed",
                                           tracker__enabled=True)
        reports.filter(status="running").update(status="pending", updated_at=timezone.now())
        for doc_id, tracker_id in reports.filter(status="pending").order_by().values_list("document_id", "tracker_id").distinct():
            enqueue(doc_id, tracker_id)
    except Exception:
        logger.exception("重启恢复失败，直接开始处理队列")
    if jobs:
        try:
            _resume_extractions(jobs)
        except Exception:
            logger.exception("追踪表恢复未能启动，继续处理文档队列")


def requeue_ocr_outages():
    """Documents that failed only because the OCR service was down go back in line; their files
    are still on disk. A document the service kept refusing while others went through stays
    failed, and feed documents keep to their own retry path."""
    from django.db.models import Exists, OuterRef, Q
    from .models import Document, FeedRecord
    from .ocr_queue import DOC_PROBLEM, OUTAGE_MARKERS, WAITING
    outage = Q()
    for marker in OUTAGE_MARKERS:
        outage |= Q(error_msg__contains=marker)
    fed = FeedRecord.objects.filter(kb_id=OuterRef("kb_id"))
    return (Document.objects.filter(status=Document.Status.FAILED).filter(outage)
            .exclude(error_msg__contains=DOC_PROBLEM).exclude(kb__slug__startswith="syncitem-").exclude(Exists(fed))
            .update(status=Document.Status.PENDING, error_msg="", stage_detail=WAITING, updated_at=timezone.now()))


class _IndexLane:
    """One writer, and at most one parsed group member waiting for it."""
    def __init__(self, executor):
        self.executor = executor
        self.pending = None

    def wait(self):
        if self.pending is not None:
            future, self.pending = self.pending, None
            future.result()

    def submit(self, work):
        self.wait()
        def run():
            from django.db import connections
            try:
                work()
            finally:
                connections.close_all()
        self.pending = self.executor.submit(run)


@retry_on_db_lock(base_delay=0.1, message="文档队列繁忙，稍后重试。")
def _claim_document(doc_id):
    from .models import Document
    return Document.objects.filter(pk=doc_id, status=Document.Status.PENDING).update(
        status=Document.Status.OCR, stage_detail="开始处理", updated_at=timezone.now())


def run_next(index_lane=None):
    from django.db.models import Q
    from .models import Document, KnowledgeBase
    from .ocr_queue import new_round, tried, waiting
    from .pipeline import process_document
    # A PDF still waiting for its text needs the OCR service; anything else goes on without it.
    needs_ocr = Q(file_type="pdf", md_content="") & ~Q(page_embed=True, kb__purpose=KnowledgeBase.Purpose.GALLERY)

    def line():
        # A document that is ready to index goes ahead of a PDF still waiting for its text, so a long
        # OCR or vector pass never holds back a small text file.
        return (Document.objects.filter(status=Document.Status.PENDING)
                .only("pk", "tracker_item_id", "updated_at", "file_type")
                .annotate(waiting_for_text=needs_ocr).order_by("waiting_for_text", "created_at"))

    queued = line()
    seen, held = tried(), waiting()
    if seen:   # Had its attempt this round: the next PDF in line goes before it comes again.
        queued = queued.exclude(pk__in=seen)
    if held:   # The service is down: PDFs keep their place and their file until it answers.
        queued = queued.exclude(needs_ocr)
    doc = queued.first()
    if doc is None and seen and not held:
        # Every waiting PDF had its turn this round: the first in line goes again, now.
        new_round()
        doc = line().first()
    if doc is None:
        return False
    if index_lane is not None and not doc.tracker_item_id:
        index_lane.wait()
    if _claim_document(doc.pk):
        try:
            logging.getLogger("kb.ingestion.timing").info("doc=%s queue_s=%.3f", doc.pk,
                                                        (timezone.now() - doc.updated_at).total_seconds())
            if index_lane is not None and doc.tracker_item_id:
                process_document(str(doc.id), index_lane=index_lane)
            else:
                process_document(str(doc.id))
        except Exception:
            logger.exception("文档任务异常 doc=%s", doc.id)
            Document.objects.filter(id=doc.id).exclude(status=Document.Status.DISABLED).update(status=Document.Status.FAILED,
                error_msg="文档处理异常，可点击重试继续", stage_detail="处理失败", updated_at=timezone.now())
            from .tracker_items import source_failed
            source_failed(doc)
    return True


@contextmanager
def _cleanup_worker():
    """Retry durable deletions even during long OCR requests and slow index operations."""
    from time import monotonic
    from django.db import connections
    from .document_cleanup import drain
    from .record_uploads import expire
    shutdown = threading.Event()

    def poll():
        next_expiry = 0
        while not shutdown.is_set():
            try:
                drain()
                if monotonic() >= next_expiry:
                    next_expiry = monotonic() + 3600
                    expire()
            except Exception:
                logger.exception("文档清理队列异常，稍后重试")
            finally:
                connections.close_all()
            shutdown.wait(3)

    # The ingestion thread is a daemon and may have no stop event. Keeping
    # the poller on another daemon avoids blocking interpreter shutdown.
    worker = threading.Thread(target=poll, name="document-cleanup", daemon=True)
    worker.start()
    try:
        yield
    finally:
        shutdown.set()
        worker.join()


def _loop(stop=None):
    # Hold this lock until process exit; a replacement worker can then resume.
    root = Path(settings.DATA_DIR)
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'ingestion.lock').open('a+') as lock:
        while stop is None or not stop.is_set():
            if _try_lock(lock):
                break
            _wake.wait(3)
            _wake.clear()
        else:
            return
        close_old_connections()
        _recover_logged()
        from .descriptions import drain_descriptions
        from .tracker_sheet_ingestion import drain as drain_sheets
        from .archive import drain as drain_archive
        from .media_coverage import drain as drain_media
        with (_cleanup_worker(),
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-index") as executor,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="document-descriptions") as descriptions,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="reference-archive") as archive,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-repair") as media,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix="tracker-sheets") as sheets):
            index_lane = _IndexLane(executor)
            background = None
            sheet_work = archive_work = media_work = None
            next_media_check = timezone.now()
            while stop is None or not stop.is_set():
                try:
                    close_old_connections()
                    if background is None or background.done():
                        background = descriptions.submit(drain_descriptions)
                    if sheet_work is None or sheet_work.done():
                        sheet_work = sheets.submit(drain_sheets)
                    if archive_work is None or archive_work.done():
                        archive_work = archive.submit(drain_archive)
                    if timezone.now() >= next_media_check and (media_work is None or media_work.done()):
                        from datetime import timedelta
                        next_media_check = timezone.now() + timedelta(seconds=15)
                        media_work = media.submit(drain_media)
                    if run_next(index_lane):
                        continue
                except Exception:
                    logger.exception("文档队列异常，稍后重试")
                finally:
                    close_old_connections()
                _wake.wait(3)
                _wake.clear()


def start():
    global _thread
    with _guard:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_loop, daemon=True, name='document-ingestion')
            _thread.start()
    _wake.set()


def enqueue(doc_id):
    # Uploaded/retried documents already have persistent pending status.
    start()
