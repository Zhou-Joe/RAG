import tempfile
from unittest.mock import patch
from django.test import SimpleTestCase, override_settings


class ChromaSettingsTests(SimpleTestCase):
    """同一个 persist 目录上的所有客户端必须用同一份 Settings。

    chromadb 按目录缓存 System；langchain 默认 Settings()（telemetry 开）与原生
    调用传的 anonymized_telemetry=False 开同一目录会报错。实际事故：先删文档、
    再删知识库，manage_delete 直接 500 ——
    「An instance of Chroma already exists for <dir> with different settings」。
    """

    def test_document_delete_then_kb_reset_share_one_system(self):
        from pathlib import Path
        from unittest.mock import patch
        from kb.retriever import delete_doc_vectors, reset_kb_collection, close_chroma_handles
        with tempfile.TemporaryDirectory() as root, override_settings(CHROMA_ROOT=Path(root)):
            slug = "settings-clash"
            try:
                with patch('kb.keyword_index.delete_doc', return_value=True):
                    delete_doc_vectors(slug, 'drawing.xlsx')   # 原生客户端（telemetry 关）
                    reset_kb_collection(slug)                   # 曾在这一行抛 ValueError
                    reset_kb_collection(slug)                   # 重复删除仍需幂等
            finally:
                close_chroma_handles()

    def test_langchain_vectorstore_and_native_client_coexist_on_same_directory(self):
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        from langchain_chroma import Chroma
        from kb.pipeline import chroma_settings, chroma_client, _chroma_collection_name
        from kb.retriever import close_chroma_handles
        with tempfile.TemporaryDirectory() as root:
            slug = "settings-clash-lc"
            try:
                self.assertFalse(chroma_settings().anonymized_telemetry,
                                 "langchain 侧必须复用同一份关闭 telemetry 的 Settings")
                Chroma(collection_name=_chroma_collection_name(slug),
                       embedding_function=MagicMock(),
                       persist_directory=str(Path(root) / slug),
                       client_settings=chroma_settings())._client.list_collections()
                with patch('kb.pipeline._kb_persist_dir', return_value=Path(root) / slug):
                    chroma_client(slug).list_collections()   # 旧代码在这里报 settings 冲突
            finally:
                close_chroma_handles()


class ChromaResetTests(SimpleTestCase):
    def test_reset_preserves_database_and_allows_new_dimension_with_open_client(self):
        from pathlib import Path
        from kb.retriever import reset_kb_collection, _VS_CACHE, close_chroma_handles
        from kb.pipeline import _chroma_collection_name, chroma_client
        with tempfile.TemporaryDirectory() as root, override_settings(CHROMA_ROOT=Path(root)):
            slug = "reset-regression"
            # 必须走 chroma_client：裸 PersistentClient 的默认 Settings 与 reset 路径
            # 不一致，chromadb 会当成同一目录上的冲突实例。
            client = chroma_client(slug)
            name = _chroma_collection_name(slug)
            collection = client.get_or_create_collection(name)
            collection.add(ids=["old"], embeddings=[[1., 2.]])
            other = client.get_or_create_collection("keep-collection")
            other.add(ids=["keep"], embeddings=[[1., 2.]])
            db = Path(root) / slug / "chroma.sqlite3"
            inode = db.stat().st_ino
            reset_kb_collection(slug)
            reset_kb_collection(slug)  # missing collection is safe
            fresh = client.get_or_create_collection(name)
            fresh.add(ids=["new"], embeddings=[[1., 2., 3.]])
            self.assertEqual(fresh.count(), 1)
            self.assertEqual(other.count(), 1)
            self.assertEqual(db.stat().st_ino, inode)
            self.assertNotIn(slug, _VS_CACHE)
            # Windows：先释放 Chroma 句柄，临时目录才能删除（否则 WinError 32）
            close_chroma_handles()
