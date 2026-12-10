"""随部署下发的一次性维护任务（kb/maintenance.py），以及核对结果的向量清点。"""
import contextlib
import io
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from kb import maintenance
from kb.models import ChunkProvenance, Document, KnowledgeBase
from kb.ocr_queue import WAITING

REQUEST = {"id": "reembed", "action": "reindex_library", "kb": "disney"}
UNFINISHED = [{"type": "text", "page_idx": 3, "text": "⚠️", "ocr_failed": True}]


class MaintenanceTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root))
        self.requests = root / "requests.json"
        self.enterContext(patch.object(maintenance, "REQUESTS", self.requests))
        owner = get_user_model().objects.create_user("library-owner", is_staff=True)
        self.client.force_login(owner)
        self.library = KnowledgeBase.objects.create(name="Disney Standards", slug="disney", is_folder=True,
                                                    created_by=owner)
        self.child = KnowledgeBase.objects.create(name="spfile-a", slug="spfile-a", parent=self.library,
                                                  created_by=owner)
        self.doc = Document.objects.create(kb=self.child, original_name="guide.pdf", file_type="pdf",
                                           status="completed", md_content="saved text", chunk_count=3)
        other = KnowledgeBase.objects.create(name="other", slug="other", created_by=owner)
        self.outsider = Document.objects.create(kb=other, original_name="other.pdf", file_type="pdf",
                                                status="completed", md_content="text", chunk_count=1)
        self.service = MagicMock()
        self.service.embed_query.return_value = [[0.1]]
        self.service.embed_contents.return_value = [[0.1]]
        self.enterContext(patch("kb.pipeline._embeddings", return_value=self.service))
        self.drop = self.enterContext(patch("kb.retriever.delete_doc_vectors", return_value=True))
        self.index = self.enterContext(patch("kb.pipeline.run_indexing", return_value=5))
        self.enterContext(patch("kb.provenance.load_content_list", return_value=None))

    def write(self, *requests):
        self.requests.write_text(json.dumps(list(requests)), encoding="utf-8")

    def test_only_well_formed_unrecorded_requests_are_pending(self):
        self.write(REQUEST, {"id": "two", "action": "nope"}, {"action": "reindex_library"},
                   {"id": "../escape", "action": "reindex_library"}, "text")
        self.assertEqual(maintenance.pending(), [REQUEST])
        self.requests.unlink()
        self.assertEqual(maintenance.pending(), [])

    def test_an_unknown_library_is_recorded_as_failed_and_not_repeated(self):
        self.write({**REQUEST, "kb": "missing"})
        outcome = maintenance.run_pending()[0]
        self.assertEqual((outcome["state"], outcome["error"]), ("failed", "没有名为 missing 的知识库"))
        self.drop.assert_not_called()
        self.assertEqual(maintenance.pending(),                       # 执行过一次就不再执行
                         [])
        self.assertEqual([(row["id"], row["state"]) for row in maintenance.history()], [("reembed", "failed")])
        self.assertEqual([path.name for path in (Path(settings.DATA_DIR) / "maintenance").iterdir()], ["reembed.json"])

    def test_an_option_that_is_not_understood_is_refused_before_anything_is_touched(self):
        outcome = maintenance.run_request({**REQUEST, "ocr": "sometimes"})
        self.assertEqual((outcome["state"], outcome["error"]), ("failed", "ocr 只能是 unfinished、all 或 false"))
        self.drop.assert_not_called()

    def test_the_command_carries_out_each_pending_request_once(self):
        self.write(REQUEST)
        first, second = io.StringIO(), io.StringIO()
        call_command("run_maintenance", stdout=first)
        call_command("run_maintenance", stdout=second)
        self.assertIn("done reembed: 1/1 份，5 个片段", first.getvalue())
        self.assertIn("没有待执行的维护任务", second.getvalue())
        self.assertEqual(self.drop.call_count, 1)

    def test_queue_health_shows_what_has_been_carried_out(self):
        self.write(REQUEST)
        maintenance.run_pending()
        rows = self.client.get("/health/queue/").json()["maintenance"]
        self.assertEqual([(row["id"], row["state"], row["done"], row["total"]) for row in rows],
                         [("reembed", "done", 1, 1)])
        self.assertNotIn("finished", rows[0])

    def test_the_documents_of_the_library_and_its_children_are_embedded_again_and_nothing_else(self):
        self.write(REQUEST)
        outcome = maintenance.run_pending()[0]
        self.assertEqual((outcome["state"], outcome["done"], outcome["total"], outcome["chunks"], outcome["failed"]),
                         ("done", 1, 1, 5, 0))
        self.drop.assert_called_once_with("spfile-a", "guide.pdf")
        self.index.assert_called_once_with("saved text", "spfile-a", "guide.pdf", doc_id=self.doc.pk, content_list=None)
        self.doc.refresh_from_db()
        self.outsider.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.chunk_count, self.outsider.chunk_count), ("completed", 5, 1))
        self.assertEqual(KnowledgeBase.objects.get(slug="spfile-a").chunk_count, 5)
        self.assertEqual(maintenance.pending(), [])

    def test_a_document_whose_recognition_left_pages_unfinished_is_read_again_through_the_queue(self):
        with patch("kb.provenance.load_content_list", return_value=UNFINISHED):
            outcome = maintenance.run_request(REQUEST)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.md_content, self.doc.chunk_count, self.doc.stage_detail),
                         ("pending", "", 0, "重新识别并入库"))
        self.index.assert_not_called()                               # 文件重新识别后由队列接着入库
        self.assertEqual((outcome["state"], outcome["requeued"], outcome["done"]), ("done", 1, 1))
        self.assertEqual(KnowledgeBase.objects.get(slug="spfile-a").doc_count, 0)

    def test_ocr_all_reads_every_document_again_and_ocr_false_reads_none(self):
        for name, option, saved, requeued in (("all", "all", None, 1), ("keep", False, UNFINISHED, 0)):
            with self.subTest(option=option), patch("kb.provenance.load_content_list", return_value=saved):
                Document.objects.filter(pk=self.doc.pk).update(status="completed", md_content="saved text",
                                                                chunk_count=3)
                outcome = maintenance.run_request({**REQUEST, "id": name, "ocr": option})
            self.doc.refresh_from_db()
            self.assertEqual((outcome["requeued"], self.doc.status, self.doc.chunk_count),
                             (requeued, "pending" if requeued else "completed", 0 if requeued else 5))

    def test_documents_read_again_go_back_through_the_queue_a_few_at_a_time(self):
        """一次只放一批回队列，等队列做完再放下一批：库不会整体从检索里消失，别人的上传也只等一批。"""
        for number in (2, 3, 4, 5):
            Document.objects.create(kb=self.child, original_name=f"standard-{number}.pdf", file_type="pdf",
                                    status="completed", md_content=f"text {number}", chunk_count=1)
        clock, when_dropped = [0.0], []
        def drop(slug, name):
            # 放这一份回队列时，已经有哪几份被队列重新做完
            when_dropped.append((name, {row.original_name for row in
                                        Document.objects.filter(kb=self.child, md_content="read again")}))
            return True
        def queue_works_off_one(seconds):
            # 每等一轮，队列按顺序做完一份待处理的文档
            clock[0] += seconds
            first = Document.objects.filter(status="pending").order_by("created_at", "pk").first()
            Document.objects.filter(pk=first.pk).update(status="completed", md_content="read again", chunk_count=2)
        self.drop.side_effect = drop
        with patch.object(maintenance, "_WAVE", 2), patch.object(maintenance, "sleep", side_effect=queue_works_off_one):
            outcome = maintenance.run_request({**REQUEST, "ocr": "all"})
        self.index.assert_not_called()
        self.assertEqual((outcome["state"], outcome["done"], outcome["total"], outcome["requeued"], outcome["waiting"]),
                         ("done", 5, 5, 5, 1))                                # 最后一批还在队列里
        names = [name for name, _ in when_dropped]               # 文档的处理顺序
        self.assertEqual(set(names), {"guide.pdf", "standard-2.pdf", "standard-3.pdf", "standard-4.pdf", "standard-5.pdf"})
        self.assertEqual(when_dropped[3][1], set(names[:2]))     # 放第 3 份时，第一批已由队列做完
        self.assertEqual(when_dropped[4][1], set(names[:4]))     # 放第 5 份时，第二批也做完了
        self.assertEqual(Document.objects.get(status="pending").original_name, names[-1])
        self.assertEqual(Document.objects.filter(kb=self.child, md_content="read again").count(), 4)

    def test_a_queue_that_is_held_up_is_not_waited_for_forever(self):
        """识别服务断连时队列不动（文件留着等服务）：等满时限就继续放下一批，任务不卡死。"""
        for number in (2, 3):
            Document.objects.create(kb=self.child, original_name=f"standard-{number}.pdf", file_type="pdf",
                                    status="completed", md_content=f"text {number}", chunk_count=1)
        clock = [0.0]
        def wait(seconds):
            clock[0] += seconds
        with patch.object(maintenance, "_WAVE", 2), patch.object(maintenance, "_WAVE_WAIT_S", 25), \
                patch.object(maintenance, "sleep", side_effect=wait), \
                patch.object(maintenance, "monotonic", side_effect=lambda: clock[0]):
            outcome = maintenance.run_request({**REQUEST, "ocr": "all"})
        self.assertEqual((outcome["state"], outcome["requeued"], outcome["waiting"]), ("done", 3, 3))
        self.assertTrue(all(row.status == "pending" and row.stage_detail == "重新识别并入库"
                            for row in Document.objects.filter(kb=self.child)))

    def test_the_queue_is_waited_for_as_long_as_the_ocr_service_is_down(self):
        """识别服务断连时队列里的文件只是在等服务：等多久都等，不往队列里放新文档，否则库里的文档越放越多、都搜不到。"""
        for number in (2, 3):
            Document.objects.create(kb=self.child, original_name=f"standard-{number}.pdf", file_type="pdf",
                                    status="completed", md_content=f"text {number}", chunk_count=1)
        clock, when_dropped = [0.0], []
        def drop(slug, name):
            when_dropped.append((name, {row.original_name for row in
                                        Document.objects.filter(kb=self.child, md_content="read again")}))
            return True
        def one_minute(seconds):
            clock[0] += seconds
            if clock[0] >= 3600:   # 一小时后服务恢复，队列接着做完
                Document.objects.filter(status="pending").update(status="completed", md_content="read again", chunk_count=2)
            else:                  # 服务连不上：PDF 留在队列里等服务
                Document.objects.filter(status="pending").update(stage_detail=WAITING)
        self.drop.side_effect = drop
        with patch.object(maintenance, "_WAVE", 2), patch.object(maintenance, "_WAVE_POLL_S", 60), \
                patch.object(maintenance, "_WAVE_WAIT_S", 180), \
                patch.object(maintenance, "sleep", side_effect=one_minute), \
                patch.object(maintenance, "monotonic", side_effect=lambda: clock[0]):
            outcome = maintenance.run_request({**REQUEST, "ocr": "all"})
        names = [name for name, _ in when_dropped]
        self.assertEqual((len(names), clock[0] >= 3600), (3, True))
        self.assertEqual(when_dropped[2][1], set(names[:2]))     # 服务恢复、第一批做完之后才放第 3 份
        self.assertEqual((outcome["state"], outcome["requeued"], outcome["waiting"]), ("done", 3, 1))

    def test_a_resumed_job_first_waits_for_what_the_earlier_run_left_in_line(self):
        """容器重启后接着做：先等上一次放回队列、还没做完的文档，不在它们后面再排一批。"""
        for number in (2, 3):
            Document.objects.create(kb=self.child, original_name=f"standard-{number}.pdf", file_type="pdf",
                                    status="completed", md_content=f"text {number}", chunk_count=1)
        clock, when_dropped, queue_running = [0.0], [], [False]
        def wait(seconds):
            clock[0] += seconds
            if queue_running[0]:   # 重启后队列恢复正常：每等一轮就做完待处理的文档
                Document.objects.filter(status="pending").update(status="completed", md_content="read again", chunk_count=2)
        def drop(slug, name):
            when_dropped.append((name, {row.original_name for row in
                                        Document.objects.filter(kb=self.child, md_content="read again")}))
            return True
        self.drop.side_effect = [True, True, KeyboardInterrupt]
        with patch.object(maintenance, "_WAVE", 2), patch.object(maintenance, "_WAVE_WAIT_S", 25), \
                patch.object(maintenance, "sleep", side_effect=wait), \
                patch.object(maintenance, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(KeyboardInterrupt):
                maintenance.run_request({**REQUEST, "ocr": "all"})        # 队列停着不动，第一批放回去后重启
            first = Document.objects.filter(kb=self.child, status="pending").first()
            Document.objects.filter(pk=first.pk).update(status="completed", md_content="read again", chunk_count=2)
            Document.objects.create(kb=self.child, original_name="standard-4.pdf", file_type="pdf",
                                    status="completed", md_content="text 4", chunk_count=1)
            self.drop.side_effect, queue_running[0] = drop, True
            outcome = maintenance.run_request(REQUEST)                      # 下一次启动：接着做
        self.assertEqual(self.drop.call_count, 5)                           # 重启前 3 次（最后一次被重启打断），之后 2 次
        self.assertEqual([(name, sorted(finished)) for name, finished in when_dropped],
                         [("standard-3.pdf", ["guide.pdf", "standard-2.pdf"]),
                          ("standard-4.pdf", ["guide.pdf", "standard-2.pdf"])])
        self.assertEqual((outcome["state"], outcome["resumed"], outcome["requeued"], outcome["waiting"]),
                         ("done", 1, 2, 0))

    def test_nothing_is_deleted_before_the_service_takes_a_passage_and_an_image(self):
        for refused in ("embed_query", "embed_contents"):
            with self.subTest(refused=refused):
                getattr(self.service, refused).side_effect = RuntimeError(f"{refused} refused")
                outcome = maintenance.run_request({**REQUEST, "id": refused})
                self.drop.assert_not_called()
                self.assertEqual((outcome["state"], outcome["error"]), ("failed", f"{refused} refused"))
                getattr(self.service, refused).side_effect = None

    def test_a_rebuild_failure_is_shown_on_the_document_and_named_in_the_outcome(self):
        self.index.side_effect = ValueError("向量服务超时")
        outcome = maintenance.run_request(REQUEST)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.chunk_count, self.doc.error_msg), ("failed", 0, "向量服务超时"))
        self.assertEqual((outcome["state"], outcome["done"], outcome["failed"], outcome["errors"]),
                         ("done", 1, 1, ["guide.pdf：重新入库失败"]))

    def test_a_document_whose_old_vectors_could_not_be_removed_is_left_as_it_was(self):
        self.drop.return_value = False
        outcome = maintenance.run_request(REQUEST)
        self.index.assert_not_called()
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.chunk_count), ("completed", 3))
        self.assertEqual((outcome["failed"], outcome["errors"]),
                         (1, ["guide.pdf：旧向量没有清理掉，文档保持原样"]))

    def test_a_job_cut_short_by_a_restart_goes_on_where_it_stopped(self):
        for number in (2, 3):
            Document.objects.create(kb=self.child, original_name=f"standard-{number}.pdf", file_type="pdf",
                                    status="completed", md_content=f"text {number}", chunk_count=1)
        self.index.side_effect = [5, KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            maintenance.run_request(REQUEST)
        self.index.side_effect = None
        self.index.return_value = 2
        self.index.reset_mock()
        outcome = maintenance.run_request(REQUEST)                  # 下一次启动：接着做剩下的
        self.assertEqual([call.args[0] for call in self.index.call_args_list], ["text 2", "text 3"])
        self.assertEqual((outcome["state"], outcome["done"], outcome["total"], outcome["resumed"], outcome["chunks"]),
                         ("done", 3, 3, 1, 9))
        self.assertNotIn("finished", maintenance.history()[0])
        self.assertEqual([path.name for path in (Path(settings.DATA_DIR) / "maintenance").iterdir()], ["reembed.json"])

    def test_queue_health_counts_the_vectors_of_a_folder_library_by_kind(self):
        chroma = Path(settings.DATA_DIR) / "chroma"
        self.enterContext(override_settings(CHROMA_ROOT=chroma))
        for slug in ("spfile-b", "spfile-c"):
            KnowledgeBase.objects.create(name=slug, slug=slug, parent=self.library, created_by=self.library.created_by)
        for slug, ids in (("spfile-a", ["ingest-1", "ingest-2", "img-<doc>-a.jpg"]),
                          ("spfile-b", ["page-<doc>-1", "ingest-3"])):
            (chroma / slug).mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(chroma / slug / "chroma.sqlite3")) as database:
                database.execute("CREATE TABLE embeddings (embedding_id TEXT)")
                database.executemany("INSERT INTO embeddings VALUES (?)", [(item,) for item in ids])
                database.commit()
        # 溯源表里记着识别时找到的插图（这里 b.jpg 找到了但没有向量），用来对照图片有没有都嵌进去。
        ChunkProvenance.objects.create(chunk_id=f"img-{self.doc.pk}-b.jpg", document=self.doc, kb_slug="spfile-a",
                                       page_start=1, page_end=1, blocks=[{"page": 1, "bbox": [0, 0, 1, 1], "kind": "image"}])
        counts = self.client.get("/health/queue/?vectors=disney").json()["vector_counts"]
        self.assertEqual({key: counts[key] for key in ("ok", "kb", "libraries", "without_store", "unreadable", "documents",
                                                      "recorded_chunks", "text", "image", "page", "total", "figures",
                                                      "short_of_vectors")},
                         {"ok": True, "kb": "disney", "libraries": 3, "without_store": 1, "unreadable": 0, "documents": 1,
                          "recorded_chunks": 3, "text": 3, "image": 1, "page": 1, "total": 5, "figures": 1,
                          "short_of_vectors": [{"name": "guide.pdf", "figures": 1, "vectors": 0}]})
        self.assertEqual(self.client.get("/health/queue/?vectors=no-such-library").json()["vector_counts"],
                         {"ok": False, "error": "没有该知识库"})
        self.assertNotIn("vector_counts", self.client.get("/health/queue/").json())
