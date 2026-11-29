"""Exercise the native embedding protocol, owner scope, and read-before-write behavior."""
import hashlib
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from kb.memory_search import search_memories
from kb.memory_tools import make_memory_tools
from kb.models import Conversation, Message, PersonalMemoryEntry as Entry, SiteConfig
from kb.personal_memory import edit_entries, recall


ARCHIVE = "闭环工单的纸本统一归档在北楼蓝柜。"
QUESTION = "维修单办完后，那张纸要收在哪里？"
EQUIPMENT = "QX-207 的交接钥匙由夜班领班保管。"
OTHER_NOTES = [
    "早班巡检先去东侧装卸口，再去游客入口。", "备件采购每月十五日汇总给库管。",
    "培训签到表由领班在周五收齐。", "维修排班在每周四的例会上确认。", "手推车用完后停回二楼器材间。",
    "当日气温由值班员填入交接台账。", "设备借用证按编号放在服务台的抽屉里。",
    "巡检照片存到团队的共享相册。", "会议纪要由记录员发给设施组。", "耗材包装统一送到南侧回收点。",
]


@contextmanager
def native_embedding_fixture():
    """Deterministic vectors over real HTTP. These tests measure the pipeline, not model accuracy."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/embed":
                self.send_error(404)
                return
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.inputs.extend(payload["inputs"])
            if self.server.offline:
                self.send_error(503)
                return
            vectors = []
            for item in payload["inputs"]:
                text = item["text"].casefold()
                if any(word in text for word in ("工单", "维修单", "纸本", "归档", "那张纸", "派工单", "archive", "结案")):
                    index = 0
                elif "qx-207" in text:
                    index = 1
                else:
                    index = 2 + hashlib.sha256(text.encode()).digest()[0] % 120
                vector = [0.0] * payload["dimension"]
                vector[index] = 2.0
                vectors.append(vector)
            content = json.dumps({"embeddings": vectors}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.inputs, server.offline = [], False
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.04}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def configure_fixture(server):
    site = SiteConfig.get()
    site.embedding_base_url = f"http://127.0.0.1:{server.server_port}"
    site.embedding_model, site.embedding_dimensions = "embeddinggemma2", 128
    site.save(update_fields=["embedding_base_url", "embedding_model", "embedding_dimensions"])
    return site


def add_note(owner, text):
    edit_entries(owner.pk, "add", {"text": text, "kind": "knowledge"})
    return Entry.objects.get(user=owner, text=text)


class MemorySearchTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("private-memory-search")
        self.peer = get_user_model().objects.create_user("other-memory-search")
        self.server = self.enterContext(native_embedding_fixture())
        self.site = configure_fixture(self.server)

    def documents(self):
        return [x["text"] for x in self.server.inputs if x["prompt_name"] == "Document"]

    def turn_tools(self, text):
        chat = Conversation.objects.create(user=self.owner, thread_id="memory-"+hashlib.sha1(text.encode()).hexdigest())
        msg = Message.objects.create(conversation=chat, role="user", content=text)
        return make_memory_tools(self.owner.pk, chat.pk, msg.pk, text, [])

    def test_older_paraphrase_exact_id_cache_and_owner_scope(self):
        for text in [ARCHIVE, EQUIPMENT, *OTHER_NOTES]:
            add_note(self.owner, text)
        secret = "同事私有工单放在西楼。"
        add_note(self.peer, secret)
        self.assertNotIn(ARCHIVE, [n["text"] for n in recall(self.owner.pk, QUESTION)])
        matches = search_memories(self.owner.pk, QUESTION)
        self.assertEqual((matches.mode, matches.notes[0]["text"]), ("hybrid", ARCHIVE))
        self.assertCountEqual(self.documents(), [ARCHIVE, EQUIPMENT, *OTHER_NOTES])
        self.assertEqual(self.server.inputs[0], {"text": QUESTION, "prompt_name": "SearchQuery"})
        # Even a very strong vector match for archiving must yield to an exact equipment identifier.
        matches = search_memories(self.owner.pk, "QX-207 维修单归档在哪里？")
        self.assertEqual(matches.notes[0]["text"], EQUIPMENT)
        self.assertEqual(len(self.documents()), 12)
        self.assertFalse(any(secret in item["text"] for item in self.server.inputs))
        self.assertIsNone(Entry.objects.get(user=self.peer).embedding)
        self.site.embedding_dimensions = 256
        self.site.save(update_fields=["embedding_dimensions"])
        self.assertEqual(search_memories(self.owner.pk, QUESTION).mode, "hybrid")
        self.assertEqual(len(self.documents()), 24)

    def test_editor_invalidates_cached_vectors_and_late_results_cannot_resurrect_notes(self):
        archive = add_note(self.owner, ARCHIVE)
        old = add_note(self.owner, EQUIPMENT)
        search_memories(self.owner.pk, QUESTION)
        archive.refresh_from_db()
        self.assertTrue(archive.embedding)
        edit_entries(self.owner.pk, "edit", {"id": str(archive.pk), "revision": str(archive.revision),
                                             "kind": "knowledge", "text": "新归档地点在西楼。"})
        archive.refresh_from_db()
        self.assertIsNone(archive.embedding)
        from kb.memory_search import _cache_vector
        def edit_during_network(user_id, entry, stamp, vector):
            edit_entries(user_id, "delete", {"id": str(entry.pk), "revision": str(entry.revision)})
            _cache_vector(user_id, entry, stamp, vector)
        with patch("kb.memory_search._cache_vector", side_effect=edit_during_network):
            result = search_memories(self.owner.pk, QUESTION)
        self.assertNotIn(str(archive.pk), [note["entry_id"] for note in result.notes])
        self.assertEqual(list(Entry.objects.filter(user=self.owner).values_list("pk", flat=True)), [old.pk])

    def test_backfill_resumes_after_the_interactive_time_budget(self):
        for text in [ARCHIVE, EQUIPMENT, *OTHER_NOTES]:
            add_note(self.owner, text)
        with patch("kb.memory_search.monotonic", side_effect=[0, 6]):
            first = search_memories(self.owner.pk, QUESTION)
        self.assertEqual(first.mode, "hybrid_partial")
        self.assertGreater(len(self.documents()), 0)
        self.assertLess(len(self.documents()), 12)
        self.assertEqual(search_memories(self.owner.pk, QUESTION).notes[0]["text"], ARCHIVE)
        self.assertCountEqual(self.documents(), [ARCHIVE, EQUIPMENT, *OTHER_NOTES])

    def test_concurrent_insert_appearing_after_lookup_is_reviewed_before_commit(self):
        from kb.personal_memory import save_taught_excerpt
        fact = "派工单结案后存到档案室。"
        _, writer = self.turn_tools(fact)
        def competing_write(*args, **kwargs):
            add_note(self.owner, ARCHIVE)
            return save_taught_excerpt(*args, **kwargs)
        with patch("kb.memory_tools.save_taught_excerpt", side_effect=competing_write):
            result = json.loads(writer.invoke({"quote": fact}))
        self.assertTrue(result["review_required"])
        self.assertFalse(result["saved"])
        self.assertEqual(result["memories"][0]["text"], ARCHIVE)
        self.assertEqual(Entry.objects.get(user=self.owner).text, ARCHIVE)

    def test_unavailable_service_retains_exact_lookup_and_recovers(self):
        add_note(self.owner, EQUIPMENT)
        self.server.offline = True
        result = search_memories(self.owner.pk, "QX-207")
        self.assertEqual((result.mode, result.notes[0]["text"]), ("keyword", EQUIPMENT))
        count = len(self.server.inputs)
        self.server.offline = False
        self.assertEqual(search_memories(self.owner.pk, "QX-207").mode, "keyword")
        self.assertEqual(len(self.server.inputs), count)
        with patch("django.core.cache.backends.locmem.time.time", return_value=time()+25):
            self.assertEqual(search_memories(self.owner.pk, "QX-207").mode, "hybrid")

    def test_personal_replica_is_selected_for_the_owner_and_falls_back_to_admin(self):
        from kb.models import PersonalService
        own = add_note(self.owner, ARCHIVE)
        peer_secret = add_note(self.peer, "同事的工单归档在东楼。")
        with native_embedding_fixture() as replica:
            self.owner.is_staff = True
            self.owner.save(update_fields=["is_staff"])
            PersonalService.objects.create(user=self.owner, kind="embedding", model="embeddinggemma2",
                                           base_url=f"http://127.0.0.1:{replica.server_port}", dimensions=128)
            self.assertEqual(search_memories(self.owner.pk, QUESTION).notes[0]["entry_id"], str(own.pk))
            self.assertTrue(replica.inputs)
            self.assertFalse(self.server.inputs)
            self.assertEqual(search_memories(self.peer.pk, QUESTION).notes[0]["entry_id"], str(peer_secret.pk))
            self.assertFalse(any(item["text"] == peer_secret.text for item in replica.inputs))
            replica.offline = True
            self.assertEqual(search_memories(self.owner.pk, QUESTION).mode, "hybrid")
            self.assertEqual(self.server.inputs[-1]["prompt_name"], "SearchQuery")

    def test_candidate_review_first_then_correct_or_deliberately_create(self):
        row = add_note(self.owner, ARCHIVE)
        change = "派工单结案后纸张改送南楼红柜。"
        _, writer = self.turn_tools(change)
        def save(tool, **data):
            return json.loads(tool.invoke(data))
        review = save(writer, quote=change, separate=True)
        self.assertFalse(review["saved"])
        self.assertTrue(review["review_required"])
        self.assertEqual(review["memories"][0]["text"], ARCHIVE)
        self.assertEqual(Entry.objects.get().revision, row.revision)
        ref = review["memories"][0]["ref"]
        self.assertTrue(save(writer, quote=change, replaces=ref)["saved"])
        row.refresh_from_db()
        self.assertEqual(row.text, change)
        distinct = "归档后的扫描件由资料组备份。"
        _, writer = self.turn_tools(distinct)
        self.assertTrue(save(writer, quote=distinct)["review_required"])
        self.assertTrue(save(writer, quote=distinct, separate=True)["saved"])
        self.assertEqual(Entry.objects.filter(user=self.owner).count(), 2)

    def test_lookup_bound_to_authenticated_source_and_rechecked_after_concurrent_edit(self):
        row = add_note(self.owner, ARCHIVE)
        fact = "归档后的备份送资料室。"
        _, writer = self.turn_tools(fact)
        self.assertFalse(json.loads(writer.invoke({"quote": "未提供的内容"}))["saved"])
        self.assertFalse(self.server.inputs)
        self.assertTrue(json.loads(writer.invoke({"quote": fact}))["review_required"])
        edit_entries(self.owner.pk, "edit", {"id": str(row.pk), "revision": str(row.revision),
                                              "kind": "knowledge", "text": "归档改交行政组。"})
        second = json.loads(writer.invoke({"quote": fact, "separate": True}))
        self.assertTrue(second["review_required"])
        self.assertIn("行政组", second["memories"][0]["text"])
        chat = Conversation.objects.get(user=self.owner)
        wrong_reader, wrong_writer = make_memory_tools(self.peer.pk, chat.pk, chat.messages.get().pk, fact, [])
        count = len(self.server.inputs)
        self.assertEqual(json.loads(wrong_reader.invoke({"query": QUESTION}))["memories"], [])
        self.assertFalse(json.loads(wrong_writer.invoke({"quote": fact}))["saved"])
        self.assertEqual(len(self.server.inputs), count)
