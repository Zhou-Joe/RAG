"""回填关键词检索索引（混合检索 P0 的存量数据迁移）。

从每个文档库的 Chroma collection 读出全部 chunk 文本，写入 keyword.db。
不重新向量化、不重新 OCR；幂等可重跑。

用法：
    python manage.py keyword_backfill            # 所有已完成的文档库
    python manage.py keyword_backfill --kb SLUG  # 只回填指定库
"""
from django.core.management.base import BaseCommand
from langchain_core.documents import Document as Chunk

from kb import keyword_index
from kb.deletion_visibility import available_documents
from kb.folder_vectors import source_write
from kb.models import Document, DocumentCleanup
from kb.retriever import kb_vectorstore


class Command(BaseCommand):
    help = "从 Chroma 现有向量回填关键词检索（混合检索的文本路）"

    def add_arguments(self, parser):
        parser.add_argument("--kb", default="", help="只回填指定 slug 的文档库")

    def handle(self, *args, **options):
        only_slug = options["kb"]
        qs = available_documents().filter(status=Document.Status.COMPLETED).exclude(md_content="")
        if only_slug:
            qs = qs.filter(kb__slug=only_slug)

        libraries = list(qs.order_by().values_list("kb_id", "kb__slug").distinct())
        if not libraries:
            self.stdout.write(self.style.WARNING("没有已完成的文档可回填。"))
            return

        total_rows = 0
        for kb_id, kb_slug in libraries:
            # 与删除共用写锁，不能在清理完成后回写锁外读出的旧切片。
            with source_write(kb_slug):
                live = qs.filter(kb_id=kb_id, kb__slug=kb_slug)
                docs = list(live.values_list("pk", "original_name"))
                if not docs:
                    continue
                # 清库会连同等待清理的同名文档一起删除，须等其归属明确后再重建。
                if DocumentCleanup.objects.filter(kb_slug=kb_slug, completed_at__isnull=True).exists():
                    self.stderr.write(self.style.WARNING(f"库 {kb_slug} 有待清理文档，请稍后重试。"))
                    continue
                if not keyword_index.delete_kb(kb_slug):
                    self.stderr.write(self.style.ERROR(f"库 {kb_slug} 清空关键词索引失败。"))
                    continue
                n = 0
                for pk, source in docs:
                    try:
                        with kb_vectorstore(kb_slug) as vs:
                            res = vs._collection.get(
                                where={"source": source}, include=["documents", "metadatas"],
                            )
                        if not live.filter(pk=pk, original_name=source).exists():
                            continue
                        ids = res.get("ids") or []
                        texts = res.get("documents") or []
                        metas = res.get("metadatas") or []
                        if not len(ids) == len(texts) == len(metas) or not all(ids):
                            raise ValueError("Chroma 切片 ID、文本或元数据不完整")
                        chunks = [Chunk(page_content=t, metadata={**(m or {}), "source": source})
                                  for t, m in zip(texts, metas)]
                        keyword_index.add_chunks(kb_slug, chunks, ids=ids, strict=True)
                        n += len(chunks)
                    except Exception as e:
                        self.stderr.write(self.style.ERROR(f"  ✗ {source}: {e}"))
            total_rows += n
            self.stdout.write(self.style.SUCCESS(f"  ✓ 库 {kb_slug}：回填 {n} 条（{len(docs)} 份文档）"))

        self.stdout.write(self.style.SUCCESS(f"\n完成：共回填 {total_rows} 条 chunk 到关键词索引。"))
