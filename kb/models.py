"""数据模型：KnowledgeBase（向量库）+ Document（上传文档）。

文档模式的 KnowledgeBase 使用独立 Chroma collection；表格查询模式直接保存结构化行。
"""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from .drawing_keys import INDEX_FIELDS as DRAWING_INDEX_FIELDS, index_values as drawing_index_values

# 「通用」部门 = 所有部门可见。部门为自由文本，其余部门名由用户自定。
DEPARTMENT_GENERAL = "通用"


class DescriptionState(models.TextChoices):
    WAITING = "waiting", "等待入库"
    QUEUED = "queued", "等待生成"
    RUNNING = "running", "正在生成"
    DONE = "done", "已生成"
    MANUAL = "manual", "手动保存"
    FAILED = "failed", "生成失败"


class KnowledgeBase(models.Model):
    """知识库节点。分两种：
    - 文件夹（is_folder=True, parent=None）：分组容器，检索时可复用其子文档库的共享向量索引。
    - 文档库（is_folder=False, parent=<folder>）：对应一个 Chroma collection，
      直接挂 Document，每份文档独占一个 collection，杜绝跨文档混杂。
    顶层无 parent 的文档库（旧数据）视为独立文档库。
    """

    class Purpose(models.TextChoices):
        DOCUMENTS = "documents", "手册与参考文档"
        RECORDS = "records", "记录追踪"
        SHEETS = "spreadsheets", "电子表格"
        GALLERY = "gallery", "照片图库"
        DRAWINGS = "drawings", "工程图纸"
        SHAREPOINT = "sharepoint", "SharePoint 文件夹"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField("名称", max_length=100)
    slug = models.SlugField("标识", max_length=100, unique=True, allow_unicode=True)
    description = models.TextField("描述", blank=True, default="")
    description_state = models.CharField(max_length=8, choices=DescriptionState, default=DescriptionState.WAITING, db_index=True)
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True,
        related_name="children", verbose_name="父知识库",
    )
    is_folder = models.BooleanField("是否文件夹", default=False)
    category = models.CharField('资料分类', max_length=16,
        choices=[('manual','手册库'),('business','业务数据')], default='manual')
    table_query = models.BooleanField("主要用于表格查询", default=False)
    spreadsheet_default = models.CharField("表格默认入库方式", max_length=8, blank=True, default="")
    purpose = models.CharField("建库用途", max_length=16, choices=Purpose.choices, default="", blank=True)
    default_page_embed = models.BooleanField("默认整页视觉入库", default=False)
    # None follows the complete schema; an explicit list is presentation-only.
    active_fields = models.JSONField("展示字段", null=True, blank=True, default=None)
    # 部门可见性：「通用」= 所有部门可见；其它值 = 仅该部门可见。
    # 文件夹与其子库保持同值（改文件夹部门时级联更新子库，见 kb/access.py）。
    department = models.CharField(
        "部门", max_length=50, default=DEPARTMENT_GENERAL,
    )
    # 共享部门（多选）：主部门之外额外**可见**的部门。仅放宽读可见性；
    # 管理/上传权限仍按主部门判定（见 kb/access.py）。「通用」本就全员可见，不入此列。
    shared_departments = models.ManyToManyField(
        "accounts.Department", blank=True, related_name="shared_kbs",
        verbose_name="共享部门（多选）",
    )
    contributors = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="contribution_libraries")
    visibility = models.CharField('访问范围',max_length=16,choices=[('shared','通用/部门'),('individual','个人（仅本人）')],default='shared',db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="knowledge_bases",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # 缓存字段：已成功处理的文档数与向量数（仅文档库有实际值；文件夹聚合子库计算）
    doc_count = models.PositiveIntegerField("文档数", default=0)
    chunk_count = models.PositiveIntegerField("向量数", default=0)

    # 向量来源标记：该库当前向量是用哪个 embedding 模型灌的（run_indexing 成功后自动盖章）。
    # 换模型后未重建的库，检索质量会劣化——这个标签让管理员一眼看出哪个库需要 reindex_clean。
    embedding_model = models.CharField("向量模型", max_length=200, blank=True, default="")
    embedding_dimensions = models.PositiveIntegerField("向量维度", null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "知识库"
        verbose_name_plural = "知识库"

    def __str__(self):
        return self.name

    @property
    def access_level(self):
        root=self.parent if self.parent_id else self
        return 'individual' if root.visibility=='individual' else 'general' if root.department==DEPARTMENT_GENERAL else 'department'

    @property
    def spreadsheet_default_mode(self):
        from .spreadsheet_rows import default_mode
        return default_mode(self)

    @property
    def purpose_label(self):
        if self.purpose == self.Purpose.SHAREPOINT:
            root = self.parent if self.parent_id else self
            provider = getattr(getattr(root, "sharepoint_source", None), "provider", "")
            return {"local": "本机文件夹", "outlook": "Outlook 邮箱", "share": "共享文件夹",
                    "onedrive": "OneDrive 文件夹"}.get(provider, self.get_purpose_display())
        return self.get_purpose_display()

    @property
    def access_label(self):
        if self.access_level=='individual':return '个人（仅本人）'
        shared=self.shared_department_names
        return self.department if not shared else f"{self.department} +{len(shared)}部门"

    @property
    def shared_department_names(self) -> list[str]:
        """共享部门名列表（按名称排序；个人库恒为空）。"""
        if self.visibility=='individual':return []
        if self.parent_id and self.department == self.parent.department:
            return self.parent.shared_department_names
        prefetched = getattr(self, "_prefetched_objects_cache", {}).get("shared_departments")
        if prefetched is not None:
            return sorted(department.name for department in prefetched)
        return list(self.shared_departments.order_by("name").values_list("name", flat=True))

    @transaction.atomic
    def save(self,*args,**kwargs):
        name_update=kwargs.get('update_fields') is None or 'name' in kwargs['update_fields']
        previous_name=(type(self).objects.filter(pk=self.pk).values_list('name',flat=True).first()
                       if name_update and not self._state.adding else self.name)
        old=None
        scope_update=kwargs.get('update_fields') is None or bool(set(kwargs['update_fields'])&{'visibility','department'})
        if not self._state.adding and scope_update:
            old=type(self).objects.filter(pk=self.pk).values_list('visibility','department').first()
        if self.parent_id:
            parent=self.parent;self.visibility=parent.visibility
            if parent.visibility=='individual':self.department=parent.department
            if kwargs.get('update_fields') is not None:kwargs['update_fields']=set(kwargs['update_fields'])|{'visibility'}|({'department'} if parent.visibility=='individual' else set())
        super().save(*args,**kwargs)
        if old and old[0] == "shared" and self.visibility == "individual":
            self.contributors.clear()
        if self.is_folder and old is not None and old!=(self.visibility,self.department):
            self.children.update(visibility=self.visibility,department=self.department)
        if previous_name!=self.name:
            from .feed_names import sync_related_names
            sync_related_names(self)

    @property
    def engine_mode(self):
        """Only libraries owned by the autonomous data engine use a tracker landing page."""
        if self.category != "business":
            return None
        modes = set(self.feeds.order_by().values_list("adapter_spec__ingest_mode", flat=True))
        if "documents" in modes:
            return "documents"
        return "records" if modes else None

    def aggregate_counts(self) -> tuple[int, int]:
        """文件夹：聚合所有子文档库的 doc_count/chunk_count。文档库：返回自身值。"""
        if not self.is_folder:
            return self.doc_count, self.chunk_count
        children = self.children.filter(is_folder=False)
        totals = children.aggregate(docs=models.Sum("doc_count", default=0), chunks=models.Sum("chunk_count", default=0))
        return totals["docs"], totals["chunks"]

    def effective_embedding_model(self) -> str:
        """该节点向量的 embedding 模型名。文档库=自身；文件夹=子库一致时该模型，
        不一致=「多个模型」，无向量=空串。用于判断哪些库与当前配置脱节。"""
        if not self.is_folder:
            return self.embedding_model
        models = set(
            self.children.filter(is_folder=False).exclude(embedding_model="")
            .values_list("embedding_model", flat=True)
        )
        if len(models) == 1:
            return models.pop()
        return "多个模型" if models else ""

    def embedding_label(self) -> str:
        """管理页徽章文本：「模型名 · 维度」。"""
        if not self.is_folder:
            m, d = self.embedding_model, self.embedding_dimensions
        else:
            m = self.effective_embedding_model()
            d = None
            if m and m != "多个模型":
                d = self.children.filter(is_folder=False, embedding_model=m).values_list(
                    "embedding_dimensions", flat=True).first()
        if not m:
            return ""
        return f"{m} · {d}维" if d else m

    def child_doc_slugs(self) -> list[str]:
        """文件夹下所有文档库的 slug（用于检索扇出）。文档库返回 [self.slug]。"""
        if not self.is_folder:
            return [self.slug]
        return list(self.children.filter(is_folder=False).values_list("slug", flat=True))


class KnowledgeBasePin(models.Model):
    """A user's private shortcut to a visible top-level knowledge base."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="knowledge_base_pins")
    kb = models.ForeignKey(
        KnowledgeBase, on_delete=models.CASCADE, related_name="user_pins")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "kb"], name="unique_user_kb_pin")]


class KnowledgeBaseGroup(models.Model):
    """Personal catalog grouping. Membership does not grant access to a library."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="kb_groups")
    name = models.CharField(max_length=80)
    libraries = models.ManyToManyField(KnowledgeBase, blank=True, related_name="personal_groups")
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [models.UniqueConstraint(fields=["user", "name"], name="unique_personal_kb_group")]


class TableViewPreference(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    kb = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE)
    source_key = models.CharField(max_length=200)
    timestamp_field = models.TextField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "kb", "source_key"], name="unique_table_view_time")]


class SourceVisitDay(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    day = models.DateField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "day"], name="one_source_visit_per_day")]


class DocumentFolder(models.Model):
    """A display directory in a library. Moving it never changes the physical document KB."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kb = models.ForeignKey(KnowledgeBase, related_name="document_folders", on_delete=models.CASCADE)
    parent = models.ForeignKey("self", null=True, blank=True, related_name="children", on_delete=models.CASCADE)
    name = models.CharField(max_length=160)
    name_key = models.CharField(max_length=480, editable=False)

    def save(self, *args, **kwargs):
        self.name_key = self.name.casefold()
        super().save(*args, **kwargs)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("kb", "parent", "name_key"), name="unique_nested_doc_folder"),
            models.UniqueConstraint(fields=("kb", "name_key"), condition=models.Q(parent__isnull=True),
                                    name="unique_root_doc_folder"),
        ]


class DocumentPlacement(models.Model):
    """An entry has one home, independent of changing upload counts and synced document revisions."""
    folder = models.ForeignKey(DocumentFolder, related_name="placements", on_delete=models.CASCADE)
    document = models.OneToOneField("Document", null=True, on_delete=models.CASCADE, related_name="+")
    item = models.OneToOneField("TrackerItem", null=True, on_delete=models.CASCADE, related_name="+")
    sync_file = models.OneToOneField("SharePointFile", null=True, on_delete=models.CASCADE, related_name="+")
    feed_record = models.OneToOneField("FeedRecord", null=True, on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(document__isnull=False, item=None, sync_file=None, feed_record=None)
                           | models.Q(document=None, item__isnull=False, sync_file=None, feed_record=None)
                           | models.Q(document=None, item=None, sync_file__isnull=False, feed_record=None)
                           | models.Q(document=None, item=None, sync_file=None, feed_record__isnull=False)),
                name="one_document_placement_target",
            )
        ]


class DocumentCleanup(models.Model):
    """Transactional deletion outbox; deliberately independent of Document/KB cascades."""
    document_id = models.UUIDField(primary_key=True)
    kb_slug = models.CharField(max_length=200, db_index=True)
    source = models.CharField(max_length=255)
    parent_id = models.UUIDField(null=True)
    file_name = models.TextField(blank=True)
    empty_child = models.BooleanField(default=False)
    index_cleaned = models.BooleanField(default=False)
    chunk_hashes = models.JSONField(default=list)
    chunk_ids = models.JSONField(default=list)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    completed_at = models.DateTimeField(null=True, db_index=True)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["kb_slug", "source"], condition=models.Q(completed_at__isnull=True),
                         name="pending_cleanup_source"),
        ]


class Document(models.Model):
    """用户上传到某个知识库的一份文档。"""

    class Status(models.TextChoices):
        PENDING = "pending", "待处理"
        OCR = "ocr", "OCR 中"
        INDEXING = "indexing", "向量化中"
        COMPLETED = "completed", "已完成"
        FAILED = "failed", "失败"
        SUPERSEDED = "superseded", "历史版本"
        DISABLED = "disabled", "已停用"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tracker_item = models.ForeignKey("TrackerItem", null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="documents")
    tracker_upload_key = models.UUIDField(null=True, blank=True, unique=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="+")
    kb = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name="documents")
    original_name = models.CharField("原始文件名", max_length=255)
    description = models.TextField(
        "描述", blank=True, default="",
        help_text="可选；会展示给 AI 帮其判断该文档与问题的相关性")
    description_state = models.CharField(max_length=8, choices=DescriptionState, default=DescriptionState.WAITING, db_index=True)
    description_requested_at = models.DateTimeField(null=True, blank=True)
    description_template = models.CharField(max_length=1000, blank=True, default="")
    resume_status = models.CharField(max_length=20, blank=True, default="")
    file = models.FileField("文件", upload_to="documents/")
    file_type = models.CharField("类型", max_length=10, default="pdf")
    md_content = models.TextField("OCR/提取的 Markdown", blank=True, default="")
    html_content = models.TextField("HTML 正文", blank=True, default="")
    html_built_at = models.DateTimeField("HTML 构建时间", null=True, blank=True)
    # 视觉文档模式（用户按文档勾选，适用于图纸或图片型 PDF）：PDF 每页渲染成图 +
    # 页面文本锚定作为多模态块入库（WeMM VisDoc 强项）。纯 CAD 图纸页 OCR
    # 文本弱，整页视觉表示才能被文本查询命中；普通文本手册无需开启。
    page_embed = models.BooleanField("整页视觉入库", default=False)
    media_revision = models.PositiveIntegerField(default=0, db_default=0)
    media_coverage = models.JSONField(default=dict, blank=True, db_default={})
    media_retry_at = models.DateTimeField(null=True, blank=True, db_index=True)
    split_pdf_reports = models.BooleanField("PDF 按报告分别登记", default=False)
    pdf_report_map = models.JSONField("已识别的报告边界", default=dict, blank=True)
    spreadsheet_mode = models.CharField("表格入库方式", max_length=8, blank=True, default="")
    spreadsheet_revision = models.PositiveIntegerField(default=0)
    status = models.CharField(
        "状态", max_length=20, choices=Status.choices, default=Status.PENDING,
    )
    stage_detail = models.CharField("阶段详情", max_length=200, blank=True, default="")
    error_msg = models.TextField("错误信息", blank=True, default="")
    chunk_count = models.PositiveIntegerField("向量数", default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "created_at"], name="kb_doc_queue_idx")]
        verbose_name = "文档"
        verbose_name_plural = "文档"

    @property
    def is_spreadsheet(self):
        from .spreadsheet_rows import SPREADSHEET_TYPES
        return self.file_type in SPREADSHEET_TYPES

    @property
    def uses_spreadsheet_rows(self):
        from .spreadsheet_rows import uses_rows
        return uses_rows(self)

    @property
    def visual_album(self):
        return (self.file_type == "pdf" and self.page_embed and not self.md_content
                and self.kb.purpose == KnowledgeBase.Purpose.GALLERY)

    @property
    def waiting_reason(self):
        """Why a queued document is being held back; empty while it only waits for its turn."""
        from .ocr_queue import WAITING
        detail = self.stage_detail or ""
        return detail if self.status == self.Status.PENDING and detail.startswith(WAITING) else ""

    @property
    def gallery_preview_url(self):
        from django.urls import reverse
        import re
        if self.status == self.Status.COMPLETED:
            if self.file_type == "pdf":
                return reverse("kb:document_page", args=[self.pk, 0])
            if self.file_type == "image":
                match = re.search(r"/([0-9a-f]{64}\.jpg)\)", self.md_content or "")
                if match:
                    return reverse("kb:doc_image", args=[self.pk, match[1]])
        return ""

    def __str__(self):
        return f"{self.original_name} ({self.get_status_display()})"

    # 文件类型徽章：按扩展名归类（pdf 红 / doc 蓝 / xls 绿 / txt 灰 / img 紫 / 其它 琥珀）
    _BADGE_KINDS = {
        "pdf": "pdf", "doc": "doc", "docx": "doc", "ppt": "ppt", "pptx": "ppt",
        "xls": "xls", "xlsx": "xls", "xlsm": "xls", "csv": "xls", "tsv": "xls",
        "md": "txt", "markdown": "txt", "txt": "txt",
        "eml": "mail", "msg": "mail",
        "jpg": "img", "jpeg": "img", "png": "img", "webp": "img",
    }

    @property
    def badge_kind(self) -> str:
        name = self.original_name or ""
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else (self.file_type or "").lower()
        return self._BADGE_KINDS.get(ext, "file")

    @property
    def badge_label(self) -> str:
        return {"pdf": "PDF", "doc": "DOC", "ppt": "PPT", "xls": "XLS", "txt": "TXT",
                "img": "IMG", "mail": "MAIL"}.get(self.badge_kind, "FILE")


class DrawingSheetQuerySet(models.QuerySet):
    """Maintain derived search columns on writes that skip Model.save()."""

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, update_conflicts=False,
                    update_fields=None, unique_fields=None):
        objs = list(objs)
        for obj in objs:
            obj.sync_keys()
        if update_fields and "data" in update_fields:
            update_fields = set(update_fields).union(DRAWING_INDEX_FIELDS)
        return super().bulk_create(objs, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields)

    def bulk_update(self, objs, fields, batch_size=None):
        if "data" in fields:
            objs = list(objs)
            for obj in objs:
                obj.sync_keys()
            fields = set(fields).union(DRAWING_INDEX_FIELDS)
        return super().bulk_update(objs, fields, batch_size)

    def update(self, **kwargs):
        if "data" in kwargs:
            if isinstance(kwargs["data"], dict):
                kwargs.update(drawing_index_values(kwargs["data"]))
            elif not all(k in kwargs for k in DRAWING_INDEX_FIELDS):
                # Arbitrary SQL expressions cannot be normalized in Python.
                # NULL means the reader must verify the original title.
                kwargs.update(dict.fromkeys(DRAWING_INDEX_FIELDS))
        return super().update(**kwargs)


class DrawingSheet(models.Model):
    """One physical sheet or embedded picture. Never merge revision variants by number."""
    objects = DrawingSheetQuerySet.as_manager()
    document = models.ForeignKey(Document, related_name="drawing_sheets", on_delete=models.CASCADE)
    page = models.PositiveIntegerField()  # 1-based PDF page or PPT slide
    image = models.CharField(max_length=80, blank=True, default="")
    data = models.JSONField()
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                    null=True, blank=True, related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    key_drawing = models.CharField(max_length=160, null=True, editable=False)
    key_vendor_no = models.CharField(max_length=160, null=True, editable=False)
    key_article = models.CharField(max_length=160, null=True, editable=False)
    key_wdc = models.CharField(max_length=160, null=True, editable=False)
    key_group = models.CharField(max_length=160, null=True, editable=False)
    key_revision = models.CharField(max_length=160, null=True, editable=False)

    def sync_keys(self):
        for name, value in drawing_index_values(self.data).items():
            setattr(self, name, value)

    def save(self, *, update_fields=None, **kwargs):
        if update_fields is None and "data" not in self.get_deferred_fields() or (
                update_fields is not None and "data" in update_fields):
            self.sync_keys()
            if update_fields is not None:
                update_fields = set(update_fields).union(DRAWING_INDEX_FIELDS)
        return super().save(update_fields=update_fields, **kwargs)

    class Meta:
        ordering = ["document_id", "page", "pk"]
        indexes = [models.Index(fields=[key], name="kb_drawing_" + key) for key in DRAWING_INDEX_FIELDS]
        constraints = [
            models.UniqueConstraint(fields=["document", "page", "image"], name="drawing_sheet_source")
        ]


class DocumentSearchLine(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="search_lines", db_index=False)
    number = models.PositiveIntegerField()
    text = models.TextField()
    folded = models.TextField()
    section = models.TextField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["document", "number"], name="kb_search_doc_line")
        ]


class PersonalEntraConnection(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE,
                                related_name="personal_entra_connection")
    tenant_id = models.UUIDField()
    client_id = models.UUIDField()
    encrypted_secret = models.TextField()


class SharePointSource(models.Model):
    # Pin the identity to the user who authorized it, including while their profile is cleared.
    entra_owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="+")
    kb = models.OneToOneField(KnowledgeBase, on_delete=models.CASCADE, related_name="sharepoint_source")
    provider = models.CharField(max_length=12, default="sharepoint")
    folder = models.CharField(max_length=500, blank=True)
    auth_mode = models.CharField(max_length=12, default="application")
    # Flow URLs can contain signed query parameters. Encrypt them alongside credentials.
    connection = models.TextField(blank=True)
    interval_minutes = models.PositiveIntegerField(default=60)
    mirror_deletes = models.BooleanField(default=False)
    enabled = models.BooleanField(default=False)
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    requested = models.CharField(max_length=12, blank=True)
    lease = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)

    @property
    def uses_library_entra(self):
        return self.auth_mode == "application" and self.entra_owner_id is None


class SharePointFile(models.Model):
    source = models.ForeignKey(SharePointSource, on_delete=models.CASCADE, related_name="files")
    remote_id = models.CharField(max_length=64)  # SHA-256 of the provider's stable identifier
    current = models.OneToOneField(Document, null=True, on_delete=models.SET_NULL, related_name="+")
    pending = models.OneToOneField(Document, null=True, on_delete=models.SET_NULL, related_name="+")
    current_version = models.CharField(max_length=64, blank=True)
    pending_version = models.CharField(max_length=64, blank=True)
    paused = models.BooleanField(default=False)
    excluded_name = models.CharField("已从本库移除的文件", max_length=255, blank=True, default="")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "remote_id"], name="unique_sp_folder_file")]


class OutlookThreadMessage(models.Model):
    """One message in a specific TXT revision. The content lives only in the document."""
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="thread_messages")
    key = models.CharField(max_length=64)  # Scoped hash used by the original per-message sync.
    received = models.DateTimeField(db_index=True)
    start = models.PositiveIntegerField()
    length = models.PositiveIntegerField()
    # During consolidation the original stays live until this revision is indexed.
    legacy_id = models.UUIDField(null=True)

    class Meta:
        ordering = ["start"]
        constraints = [models.UniqueConstraint(fields=["document", "key"], name="unique_thread_message")]

    @property
    def section(self):
        # The index must distinguish even messages delivered at the same instant.
        return f"{self.received:%Y-%m-%d %H:%M:%S} UTC · Outlook #{self.pk}"


class SharePointRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.ForeignKey(SharePointSource, on_delete=models.CASCADE, related_name="runs")
    trigger = models.CharField(max_length=12)
    status = models.CharField(max_length=12, default="running")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    counts = models.JSONField(default=dict)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-started_at"]


class ChunkProvenance(models.Model):
    """chunk 溯源：入库时从 OvisOCR3 content_list 解析出的版面定位（页码 + bbox）。

    每个向量块一行，chunk_id = Chroma 里的向量 id（文本块为 uuid，图片块为
    img-<doc_id>-<hash>）。引用点击后据此打开证据面板：渲染原 PDF 页并把
    bbox 画成红圈，实现「定位到第几页」。

    blocks 结构：[{"page": 43, "bbox": [x0, y0, x1, y1], "kind": "text|table|image",
                   "rows": [起行, 止行]  (仅表格)}]
    bbox 为 OvisOCR3 content_list 原生归一化坐标（0-1000，左上原点，整数），
    前端按渲染尺寸等比缩放即可，无需知道 PDF 页面物理大小。
    文档重跑入库时 chunk_id 全部重新生成 → 先删该文档旧行再写新行。
    """

    chunk_id = models.CharField("Chroma 向量 ID", max_length=160, unique=True)
    document = models.ForeignKey(
        Document, on_delete=models.CASCADE, related_name="provenance",
    )
    kb_slug = models.CharField("所属库 slug", max_length=100, blank=True, default="",
                               db_index=True)
    page_start = models.PositiveIntegerField("起始页（0 基）", default=0)
    page_end = models.PositiveIntegerField("结束页（0 基）", default=0)
    blocks = models.JSONField("定位块列表", default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "chunk 溯源"
        verbose_name_plural = "chunk 溯源"
        indexes = [models.Index(fields=["document", "page_start"])]

    def __str__(self):
        return f"{self.document.original_name} p{self.page_start}-{self.page_end}"

    def page_label(self) -> str:
        """人读页码（1 基；跨页显示区间）。"""
        if self.page_end > self.page_start:
            return f"第 {self.page_start + 1}-{self.page_end + 1} 页"
        return f"第 {self.page_start + 1} 页"


class KnowledgeBaseLink(models.Model):
    """每对顶层库共用一条关系；端点按主键存放，业务方向独立保存。"""

    class Kind(models.TextChoices):
        RELATED = "related", "相关"
        REFERENCES = "references", "引用"
        DEPENDS_ON = "depends_on", "依赖"
        SUPPLEMENTS = "supplements", "补充"
        SHARED_KEY = "shared_key", "共用标识"

    left = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name='links_as_left')
    right = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name='links_as_right')
    kind = models.CharField("关系类型", max_length=16, choices=Kind, default=Kind.RELATED)
    source_is_left = models.BooleanField("左端为关系起点", default=True)
    digest_plan = models.ForeignKey('FeedReportPlan', null=True, blank=True, on_delete=models.CASCADE,
                                    related_name='source_links')
    evidence_stamp = models.CharField("确认建议时的依据指纹", max_length=64, blank=True, default="")
    summary = models.CharField('关系说明', max_length=1000, blank=True, default='')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['pk']
        constraints = [
            models.UniqueConstraint(fields=['left', 'right'], name='unique_kb_link_pair'),
            models.CheckConstraint(condition=models.Q(left__lt=models.F('right')), name='ordered_distinct_kb_link'),
        ]
        verbose_name = '知识库关联'
        verbose_name_plural = '知识库关联'


class KbTracker(models.Model):
    """知识库追踪表配置（一库一表）：文档入库完成后由 AI 按字段抽取关键信息登记。

    适用场景：定检报告、月度走账等同构工作流文档的持续登记与追溯。
    fields = [{"label": "检验日期"}, ...]（label 即列名即 JSON 键，所见即所得）。
    """

    INSTRUCTION_LIMIT = 20_000

    kb = models.OneToOneField(
        KnowledgeBase, on_delete=models.CASCADE, related_name="tracker",
        verbose_name="知识库",
    )
    enabled = models.BooleanField("启用", default=False)
    fields = models.JSONField("追踪字段", default=list, blank=True)
    instruction = models.TextField(
        "补充提示", blank=True, default="",
        help_text="追加到抽取提示词，例如：结论只填 合格/不合格",
    )
    reference_config = models.JSONField("登记参考设置", default=dict, blank=True)
    reference_user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name="+")
    reference_version = models.PositiveIntegerField(default=0)
    # 字段结构版本：配置里字段有任何增删改 → +1；行记录抽取时的版本，
    # 落后即说明该行是旧结构抽的（页面打「字段已变更」标，提示可重试补齐）
    schema_version = models.PositiveIntegerField("字段结构版本", default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "追踪表"
        verbose_name_plural = "追踪表"

    def __str__(self):
        return f"{self.kb.name} 追踪表（{len(self.fields)} 字段）"

    @property
    def has_fields_or_items(self):
        return bool(self.fields) or self.items.exists()


    @transaction.atomic
    def set_enabled(self, enabled: bool) -> None:
        """关闭追踪表时一并暂停它的投递计划。"""
        newly_enabled = enabled and not self.enabled
        self.enabled = enabled
        self.save(update_fields=["enabled", "updated_at"])
        if newly_enabled:
            from .tracker import backfill_async
            transaction.on_commit(lambda: backfill_async(self, reports_only=True), robust=True)
        if not enabled:
            from django.utils import timezone
            self.report_plans.filter(enabled=True, document_based=False).update(enabled=False, next_run_at=None, updated_at=timezone.now())


class TrackerReferenceLink(models.Model):
    """Derived graph edges are separate from manually curated links and Digest plans."""
    tracker = models.ForeignKey(KbTracker, on_delete=models.CASCADE, related_name="reference_links")
    library = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name="referencing_trackers")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["tracker", "library"], name="one_tracker_reference_library")]


class TrackerLayoutPreference(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    tracker = models.ForeignKey(KbTracker, on_delete=models.CASCADE)
    layout = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "tracker"], name="one_tracker_layout_per_user")]


class TrackerSheet(models.Model):
    """A shared, independently queryable table designed from source files or live tracker rows."""
    tracker = models.ForeignKey(KbTracker, on_delete=models.CASCADE, related_name="sheets")
    definition = models.JSONField()
    auto_include = models.BooleanField(default=True)
    revision = models.PositiveIntegerField(default=1)


class TrackerSheetSource(models.Model):
    sheet = models.ForeignKey(TrackerSheet, on_delete=models.CASCADE, related_name="sources")
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="designed_sources")
    is_reference = models.BooleanField(default=False)
    status = models.CharField(max_length=10, default="pending", db_index=True)
    error = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["sheet", "document"], name="unique_designed_sheet_source")]


class TrackerSheetEntry(models.Model):
    source = models.ForeignKey(TrackerSheetSource, on_delete=models.CASCADE, related_name="entries")
    reference_sources = models.JSONField(default=dict, blank=True)
    position = models.PositiveIntegerField()
    values = models.JSONField(default=dict)
    quote = models.TextField(blank=True)
    report_source = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "position"], name="unique_designed_sheet_position")]


class TrackerChange(models.Model):
    """A counter the database itself raises on any write to one tracker or one designed table, see tracker_counters.py."""
    name = models.CharField(max_length=24, primary_key=True)
    version = models.BigIntegerField(default=0)


class TrackerItem(models.Model):
    """A named set of original documents registered together on one tracksheet."""
    tracker = models.ForeignKey(KbTracker, on_delete=models.CASCADE, related_name="items")
    name = models.CharField(max_length=200)
    # Archive membership is many-to-many. Leave the original upload groups intact.
    project = models.ForeignKey("ArchiveProject", null=True, blank=True, on_delete=models.CASCADE,
                                related_name="tracker_items")
    # The hash survives row deletion and file-revision replacement. Manual groups leave it null.
    outlook_key = models.CharField(max_length=64, null=True, editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["tracker", "outlook_key"], condition=models.Q(outlook_key__isnull=False),
            name="unique_outlook_tracker_item"),
            models.UniqueConstraint(fields=["project"], condition=models.Q(project__isnull=False),
                                    name="unique_archive_tracker_item")]


class TrackerRow(models.Model):
    """一行可登记一份文档、一组材料、表格中的一行或一条采集记录。

    AI 摘录同库同文档唯一；表格行按工作表与来源行号唯一，导入时整体原子替换。

    重试带旧值重抽（提示词要求保旧）：结果有变化 → 状态 proposed 挂起，
    proposed_values 存新值，等管理员在改前/改后对比弹窗里逐字段采纳；
    首次抽取或结果与旧值一致 → 直接 done。显式追加文档自动更新原行，保留手改和缺失的字段。
    """

    class Status(models.TextChoices):
        PENDING = "pending", "待抽取"
        RUNNING = "running", "抽取中"
        PROPOSED = "proposed", "待确认"
        DONE = "done", "已完成"
        FAILED = "failed", "失败"

    tracker = models.ForeignKey(
        KbTracker, on_delete=models.CASCADE, related_name="rows",
    )
    item = models.OneToOneField(TrackerItem, null=True, blank=True, on_delete=models.CASCADE,
                                related_name="row")
    document = models.ForeignKey(
        Document, on_delete=models.CASCADE, related_name="tracker_rows", null=True, blank=True,
    )
    source_sheet = models.CharField("来源工作表", max_length=255, blank=True, default="")
    source_row = models.PositiveIntegerField("来源行号", null=True, blank=True)
    report_number = models.PositiveIntegerField("合订报告序号", default=0)
    report_source = models.JSONField("报告原文范围", default=dict, blank=True)
    feed = models.ForeignKey('KnowledgeFeed',null=True,blank=True,on_delete=models.CASCADE,related_name='tracker_rows')
    feed_run = models.ForeignKey('FeedRun',null=True,blank=True,on_delete=models.RESTRICT,related_name='tracker_rows')
    external_id = models.CharField(max_length=200,blank=True,default='')
    event_at = models.DateTimeField('业务时间', null=True, blank=True, db_index=True)
    event_time_text = models.CharField('业务时间显示值', max_length=160, null=True, blank=True)
    event_time_rule = models.JSONField('本行采用的业务时间规则', default=dict, blank=True)
    values = models.JSONField("抽取值", default=dict, blank=True)
    proposed_values = models.JSONField("待确认的新值", default=dict, blank=True)
    field_sources = models.JSONField("已登记字段的来源", default=dict, blank=True)
    proposed_sources = models.JSONField("待确认字段的来源", default=dict, blank=True)
    # Keep the explicit append request across ingestion, worker restarts and retries.
    append_requested_at = models.DateTimeField("待更新的追加时间", null=True, editable=False)
    schema_version = models.PositiveIntegerField("抽取时的字段结构版本", default=0)
    status = models.CharField(
        "状态", max_length=12, choices=Status.choices, default=Status.PENDING,
    )
    error = models.CharField("错误", max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-document__created_at"]
        # Pages are read newest first: business time where a row has one, update time otherwise.
        # The document and the item are in the index too, so that counting rows does not read the table.
        indexes = [models.Index(fields=["tracker", "status", "event_at", "document", "item"], name="tracker_row_order_event"),
                   models.Index(fields=["tracker", "status", "updated_at", "document", "item"], name="tracker_row_order_updated")]
        constraints = [
            models.UniqueConstraint(fields=['tracker', 'document', 'report_number'], condition=models.Q(source_row__isnull=True), name='unique_tracker_document_report'),
            models.UniqueConstraint(fields=['tracker', 'document', 'source_sheet', 'source_row'], condition=models.Q(source_row__isnull=False), name='unique_tracker_spreadsheet_row'),
            models.UniqueConstraint(fields=['tracker','feed','external_id'],condition=models.Q(feed_run__isnull=True),name='unique_tracker_feed_current'),
            models.UniqueConstraint(fields=['tracker','feed','external_id','feed_run'],name='unique_tracker_feed_snapshot'),
        ]
        verbose_name = "追踪记录"
        verbose_name_plural = "追踪记录"

    def __str__(self):
        return f"{self.record_name} → {self.get_status_display()}"

    @property
    def record_name(self):
        if self.item_id:
            return self.item.name
        if self.report_number and self.document_id:
            return f"{self.document.original_name} · 报告 {self.report_number}"
        if self.document_id and self.source_row is not None:
            return f'{self.document.original_name} · {self.source_sheet}!{self.source_row}'
        if self.is_digest_result and self.event_at:
            return f'Digest · {timezone.localtime(self.event_at):%Y-%m-%d %H:%M} · {self.external_id.rsplit(":", 1)[-1]}'
        return self.document.original_name if self.document_id else str(self.values.get('标题') or self.external_id or '数据记录')

    @property
    def is_digest_result(self):
        return not self.feed_id and not self.document_id and not self.item_id and self.external_id.startswith('digest:')


class FeedRowExtraction(models.Model):
    """Keep published collection snapshots available to Digest while deriving extra fields."""
    row = models.OneToOneField(TrackerRow, on_delete=models.CASCADE, primary_key=True,
                               related_name="feed_extraction")
    derived_fields = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=12, choices=TrackerRow.Status.choices)
    updated_at = models.DateTimeField(default=timezone.now)
    error = models.CharField(max_length=300, blank=True)


class TrackerDetail(models.Model):
    """Queryable projection of one entry in a repeating field of a tracker record."""
    row = models.ForeignKey(TrackerRow, related_name="details", on_delete=models.CASCADE)
    label = models.CharField(max_length=40)
    position = models.PositiveIntegerField()
    values = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["row", "label", "position"], name="unique_tracker_detail")]


class PersonalService(models.Model):
    class Kind(models.TextChoices):
        OCR = "ocr", "OCR"
        EMBEDDING = "embedding", "向量服务"
        LLM = "llm", "回答模型"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    base_url = models.CharField(max_length=512)
    model = models.CharField(max_length=200)
    dimensions = models.PositiveIntegerField(null=True, blank=True)
    encrypted_key = models.TextField(blank=True, default="")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "kind"], name="one_personal_service_per_kind")]


# Values accepted by OpenAI-compatible Chat Completions reasoning models.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


class SiteConfig(models.Model):
    """站点服务配置（单行）。空字段回退到 .env / settings 默认值。

    通过前端设置页编辑；agent/检索/OCR 流水线通过 kb.config 读取「有效值」。
    """

    # ---- LLM ----
    llm_concurrency = models.PositiveIntegerField("同时回答数", null=True, blank=True)
    llm_base_url = models.CharField("LLM Base URL", max_length=255, blank=True, default="")
    llm_api_key = models.CharField("LLM API Key", max_length=255, blank=True, default="")
    llm_model = models.CharField("LLM 模型", max_length=120, blank=True, default="")
    llm_reasoning_effort = models.CharField("推理强度", max_length=8, blank=True, default="",
                                            choices=[(value, value) for value in REASONING_EFFORTS])
    llm_temperature = models.FloatField("LLM 温度", null=True, blank=True)
    # 模型是否支持图片输入（视觉）。开启后 kb_search 命中图片时把图以
    # LangChain 多模态内容块随工具结果返回，模型可真正「看图」回答。
    all_remote_apis_enabled = models.BooleanField("允许全部远程 API", default=False)
    wechat_enabled = models.BooleanField("开启微信接入", default=False)
    wechat_enabled_since = models.DateTimeField("微信最近开启时间", null=True, editable=False)
    llm_remote_enabled = models.BooleanField("允许远程回答 API", default=False)
    llm_vision = models.BooleanField("LLM 支持图片输入", default=False)
    # 问答管线增强：回答前先做「问题理解/改写」（query_plan），回答后用
    # 第二次 LLM 调用对照检索证据核实结论（answer_verification），核实不过
    # 拒答。代价 = 每个问题多两次 LLM 调用。
    qa_enhance = models.BooleanField("问答管线增强（规划 + 核实）", default=False)

    # ---- Embedding ----
    embedding_base_url = models.CharField("Embedding Base URL", max_length=255, blank=True, default="")
    embedding_api_key = models.CharField("Embedding API Key", max_length=255, blank=True, default="")
    embedding_model = models.CharField("Embedding 模型", max_length=120, blank=True, default="")
    embedding_dimensions = models.PositiveIntegerField("Embedding 维度", null=True, blank=True)

    # ---- 检索参数 ----
    kb_chunk_size = models.PositiveIntegerField("分块大小", null=True, blank=True)
    kb_chunk_overlap = models.PositiveIntegerField("分块重叠", null=True, blank=True)
    kb_top_k = models.PositiveIntegerField("Top K", null=True, blank=True)

    # ---- OvisOCR3 ----
    ocr_api_base = models.CharField("OvisOCR3 API Base", max_length=255, blank=True, default="")
    ocr_api_key = models.CharField("OvisOCR3 API Key", max_length=255, blank=True, default="")
    ocr_model = models.CharField("OvisOCR3 模型", max_length=200, blank=True, default="")
    ocr_concurrency = models.PositiveSmallIntegerField("OCR 并发请求数", blank=True, null=True)

    # ---- 重排序（混合召回后的精排，OpenAI/Jina 兼容 /v1/rerank 端点）----
    rerank_enabled = models.BooleanField("启用重排序", default=False)
    rerank_base_url = models.CharField("Rerank Base URL", max_length=255, blank=True, default="")
    rerank_api_key = models.CharField("Rerank API Key", max_length=255, blank=True, default="")
    rerank_model = models.CharField("Rerank 模型", max_length=200, blank=True, default="")

    # ---- 当前激活的预设名（展示用：配置页摘要卡显示「是哪个保存的配置」；
    #      手动编辑后清空，表示「自定义」；不属于预设快照字段） ----
    active_preset_llm = models.CharField(max_length=100, blank=True, default="")
    active_preset_embedding = models.CharField(max_length=100, blank=True, default="")
    active_preset_retrieval = models.CharField(max_length=100, blank=True, default="")
    active_preset_ocr = models.CharField(max_length=100, blank=True, default="")
    active_preset_rerank = models.CharField(max_length=100, blank=True, default="")

    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "站点配置"
        verbose_name_plural = "站点配置"

    def __str__(self):
        return "站点配置"

    def save(self, *args, **kwargs):
        """强制单行：保存前删除其它所有行。"""
        SiteConfig.objects.exclude(pk=self.pk).delete()
        super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "SiteConfig":
        obj = cls.objects.first()
        return obj if obj else cls.objects.create()

    def snapshot(self, fields: list[str] | None = None) -> dict:
        """把指定字段（默认全部）导出为 dict（用于存入预设）。"""
        fl = fields or [f for f, _t in _SITECONFIG_FIELDS]
        return {f: getattr(self, f) for f in fl}

    def apply(self, data: dict, fields: list[str] | None = None) -> None:
        """从 dict 批量写入指定字段（默认全部）（用于从预设加载）。"""
        fl = fields or [f for f, _t in _SITECONFIG_FIELDS]
        if "ocr_concurrency" in fl and "ocr_concurrency" not in data:
            self.ocr_concurrency = None
        if "llm_remote_enabled" in fl and "llm_remote_enabled" not in data:
            self.llm_remote_enabled = False
        if "llm_reasoning_effort" in fl and "llm_reasoning_effort" not in data:
            self.llm_reasoning_effort = ""  # Old model presets inherit the deployment setting.
        for f in fl:
            if f in data:
                setattr(self, f, data[f])


# SiteConfig 的 (字段名, 类型) 列表，供 snapshot/apply 与预设共用
_SITECONFIG_FIELDS = [
    ("llm_remote_enabled", "bool"),
    ("llm_base_url", "text"), ("llm_api_key", "text"), ("llm_model", "text"), ("llm_reasoning_effort", "text"), ("llm_temperature", "float"), ("llm_concurrency", "int"),
    ("embedding_base_url", "text"), ("embedding_api_key", "text"), ("embedding_model", "text"), ("embedding_dimensions", "int"),
    ("kb_chunk_size", "int"), ("kb_chunk_overlap", "int"), ("kb_top_k", "int"),
    ("ocr_api_base", "text"), ("ocr_api_key", "text"), ("ocr_model", "text"), ("ocr_concurrency", "int"),
]

# 分类 → 该分类包含的 SiteConfig 字段名。预设按分类独立保存/加载。
PRESET_CATEGORIES = {
    "llm": ["llm_remote_enabled", "llm_base_url", "llm_api_key", "llm_model", "llm_reasoning_effort", "llm_temperature", "llm_concurrency", "llm_vision", "qa_enhance"],
    "embedding": ["embedding_base_url", "embedding_api_key", "embedding_model", "embedding_dimensions"],
    "retrieval": ["kb_chunk_size", "kb_chunk_overlap", "kb_top_k"],
    "ocr": ["ocr_api_base", "ocr_api_key", "ocr_model", "ocr_concurrency"],
    "rerank": ["rerank_enabled", "rerank_base_url", "rerank_api_key", "rerank_model"],
}


class EvalQuestion(models.Model):
    """检索质量回归问题集（评估面板用）。

    换 embedding 模型 / 改分块 / 调检索参数前后各跑一次评估，对比命中情况，
    防止「改了配置检索悄悄变差」（2026-09 换 WeMM 时只能手工抽查的教训）。
    """

    question = models.TextField("问题", help_text="模拟真实检索的问法")
    # 期望命中的文档文件名（可选；命中 = 结果片段的 source 含此子串）
    expected_source = models.CharField("期望文档", max_length=255, blank=True, default="")
    # 期望命中片段正文需包含的关键词（可选）
    expected_keyword = models.CharField("期望关键词", max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "评估问题"
        verbose_name_plural = "评估问题"
        ordering = ["-created_at"]

    def __str__(self):
        return self.question[:40]


class ConfigPreset(models.Model):
    """分类配置预设：按服务分类（LLM/Embedding/检索/OvisOCR3）各自保存命名预设。

    加载预设时只覆盖该分类的字段，不影响其它服务。
    """

    class Category(models.TextChoices):
        LLM = "llm", "LLM"
        EMBEDDING = "embedding", "向量模型"
        RETRIEVAL = "retrieval", "检索参数"
        OCR = "ocr", "OvisOCR3"
        RERANK = "rerank", "重排序"

    name = models.CharField("名称", max_length=80)
    category = models.CharField("分类", max_length=20, choices=Category.choices, default=Category.LLM)
    # 仅存该分类的字段快照
    data = models.JSONField("配置快照", default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["category", "name"]
        verbose_name = "配置预设"
        verbose_name_plural = "配置预设"

    def __str__(self):
        return f"[{self.get_category_display()}] {self.name}"


class Conversation(models.Model):
    """一次问答会话（多轮上下文）。

    thread_id 标识会话；agent_context 保存最近完成的完整模型消息和工具上下文。
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="conversations",
    )
    # Scoped chats and legacy restricted threads carry a KB. General chats leave it empty.
    kb = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name="conversations",null=True,blank=True)
    scope_kind = models.CharField(max_length=6, blank=True, default="", choices=[("kb", "知识库"), ("record", "记录")])
    scope_row = models.ForeignKey(TrackerRow, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    title = models.CharField("标题", max_length=120, default="新对话")
    thread_id = models.CharField("会话线程", max_length=80, unique=True)
    last_read_answer_id = models.PositiveBigIntegerField(default=0)
    relationship_origin = models.UUIDField('关联检索起点', null=True, blank=True, editable=False)
    agent_context = models.JSONField("模型会话上下文", default=dict, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "会话"
        verbose_name_plural = "会话"

    def __str__(self):
        return f"{self.title} ({self.user.username})"


class Message(models.Model):
    """会话内的一条消息（用户/助手），用于 UI 渲染历史。
    完成的模型消息和工具结果保存在 Conversation.agent_context；这里保留界面消息。
    """

    class Role(models.TextChoices):
        USER = "user", "用户"
        AI = "ai", "助手"

    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="messages",
    )
    role = models.CharField("角色", max_length=10, choices=Role.choices)
    content = models.TextField("内容")
    memory_command = models.BooleanField("个人记忆操作", default=False)
    personal_memory_refs = models.JSONField("回答使用的个人记忆版本", default=dict, blank=True)
    # AI 消息引用的来源出处（每条含 doc_id/source/highlights），供前端渲染可点击链接
    citations = models.JSONField("来源出处", default=list, blank=True)
    first_token_ms = models.PositiveIntegerField(null=True, blank=True)
    verified = models.BooleanField("已核对发布", default=False)
    completion_status = models.CharField("回答状态", max_length=12, default="complete", choices=[("complete", "完整"), ("incomplete", "未完成"), ("queued", "排队中"), ("running", "生成中")])
    failure_reason = models.CharField("未完成原因", max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [models.UniqueConstraint(fields=["conversation"], condition=models.Q(completion_status__in=["queued", "running"]), name="one_active_answer_per_conversation")]
        verbose_name = "消息"
        verbose_name_plural = "消息"

    def __str__(self):
        return f"[{self.role}] {self.content[:30]}"


class PersonalMemoryEntry(models.Model):
    """用户 agent.md 中的一条当前记忆，由网页、桌面和聊天共同维护。"""

    class Kind(models.TextChoices):
        KNOWLEDGE = "knowledge", "个人知识"
        PREFERENCE = "preference", "回答偏好"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="agent_memories")
    kind = models.CharField("类别", max_length=12, choices=Kind, default=Kind.KNOWLEDGE)
    text = models.TextField("内容")
    key = models.CharField("记忆标识", max_length=64)
    revision = models.UUIDField("版本", default=uuid.uuid4, editable=False)
    embedding = models.BinaryField(null=True, editable=False)
    embedding_stamp = models.CharField(max_length=64, blank=True, default="", editable=False)
    source_message = models.ForeignKey(Message, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="unique_personal_memory_key")]
        ordering = ["-updated_at", "pk"]


class ChatAttachment(models.Model):
    """Private files supplied with a user message; never knowledge-base uploads."""

    from .chat_attachments import ChatAttachmentStorage, attachment_upload_path

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='attachments')
    original_name = models.CharField(max_length=255)
    file = models.FileField(storage=ChatAttachmentStorage(), upload_to=attachment_upload_path)
    kind = models.CharField(max_length=12, choices=[('image', 'Image'), ('document', 'Document')])
    content_type = models.CharField(max_length=100)
    size = models.PositiveIntegerField()
    digest = models.CharField(max_length=64)
    extracted_text = models.TextField(blank=True, default='')
    visual_pages = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']


class StructuredDataset(models.Model):
    """一次 CSV/XLSX 导入。

    同一类型、同一文件名的新导入会把旧版本标为非活动，保留历史但只查询最新版。
    """

    class Kind(models.TextChoices):
        DOWNTIME = "downtime", "Downtime 停机"
        APEX = "apex", "APEX"
        PARTS = "parts", "部件信息"
        DRAWING = "drawing", "图纸 / G-code / SCP"
        OTHER = "other", "其它关联表"

    name = models.CharField("数据集名称", max_length=160)
    kind = models.CharField("数据类型", max_length=20, choices=Kind.choices)
    source_name = models.CharField("来源文件", max_length=255)
    checksum = models.CharField("文件校验值", max_length=64, db_index=True)
    row_count = models.PositiveIntegerField("数据行数", default=0)
    mapping = models.JSONField("识别到的字段映射", default=dict, blank=True)
    active = models.BooleanField("当前版本", default=True, db_index=True)
    kb = models.ForeignKey(
        KnowledgeBase, on_delete=models.CASCADE, null=True, blank=True,
        related_name="structured_datasets", verbose_name="所属知识库",
    )
    imported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="structured_datasets",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["kind", "active"])]
        verbose_name = "结构化数据集"
        verbose_name_plural = "结构化数据集"

    def __str__(self):
        return f"{self.get_kind_display()} · {self.source_name}"


class StructuredRecord(models.Model):
    """结构化表格中的一行；常用关联键单独索引，其余原列完整保存在 raw_data。"""

    dataset = models.ForeignKey(
        StructuredDataset, on_delete=models.CASCADE, related_name="records",
    )
    sheet_name = models.CharField("工作表", max_length=120, blank=True, default="")
    row_number = models.PositiveIntegerField("原始行号", default=0)
    drawing_no = models.CharField("图纸号", max_length=160, blank=True, default="")
    drawing_no_norm = models.CharField(max_length=160, blank=True, default="", db_index=True)
    part_no = models.CharField("部件号", max_length=160, blank=True, default="")
    part_no_norm = models.CharField(max_length=160, blank=True, default="", db_index=True)
    part_name = models.CharField("部件名称", max_length=255, blank=True, default="")
    part_name_norm = models.CharField(max_length=255, blank=True, default="", db_index=True)
    g_code = models.CharField("G-code", max_length=160, blank=True, default="")
    g_code_norm = models.CharField(max_length=160, blank=True, default="", db_index=True)
    scp_level = models.CharField("SCP 等级", max_length=80, blank=True, default="")
    equipment = models.CharField("设备/资产", max_length=200, blank=True, default="")
    equipment_norm = models.CharField(max_length=200, blank=True, default="", db_index=True)
    apex_no = models.CharField("APEX 编号", max_length=160, blank=True, default="")
    apex_no_norm = models.CharField(max_length=160, blank=True, default="", db_index=True)
    raw_data = models.JSONField("原始行数据", default=dict)

    class Meta:
        ordering = ["dataset_id", "sheet_name", "row_number"]
        indexes = [models.Index(fields=["dataset", "row_number"])]
        verbose_name = "结构化数据记录"
        verbose_name_plural = "结构化数据记录"

    def __str__(self):
        key = self.drawing_no or self.part_no or self.g_code or self.equipment
        return key or f"{self.dataset.source_name}:{self.row_number}"


class GraphExtraction(models.Model):
    """文档自动抽取的进度与版本；失败可重试，已有审核结论保留。"""

    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="graph_extractions")
    focus = models.TextField("本次关注方面", blank=True, default="")
    source_digest = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=20, default="pending")
    done = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    created_relations = models.PositiveIntegerField(default=0)
    rejected = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    coverage = models.JSONField("正文扫描覆盖情况", default=dict, blank=True)
    schema_version = models.PositiveSmallIntegerField("知识结构版本", default=1)
    target_object = models.ForeignKey('KnowledgeObject', on_delete=models.SET_NULL, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class GraphExtractionEvent(models.Model):
    """自动抽取的可重放活动记录；模型文本仅作未审核输出展示。"""

    extraction = models.ForeignKey(GraphExtraction, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField("事件类型", max_length=24)
    payload = models.JSONField("事件内容", default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["extraction", "id"], name="graph_event_cursor")]
        verbose_name = "图谱抽取活动"
        verbose_name_plural = "图谱抽取活动"


class GraphEntity(models.Model):
    """领域无关实体；知识库、类型和业务作用域共同限定身份。"""

    kb = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name="graph_entities")
    kind = models.CharField("实体类型", max_length=60)
    namespace = models.CharField("业务作用域", max_length=255, default="")
    key = models.CharField("规范编号", max_length=255)
    label = models.CharField("显示名称", max_length=255)
    aliases = models.JSONField("别名", default=list, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["kb", "kind", "namespace", "key"], name="graph_entity_identity")]
        verbose_name = "图谱实体"
        verbose_name_plural = "图谱实体"

    def __str__(self):
        return self.label


class GraphRelation(models.Model):
    """带审核状态的有向关系；独立于 embedding 和 chunk 身份。"""

    class Status(models.TextChoices):
        CANDIDATE = "candidate", "待核对"
        VERIFIED = "verified", "已核对"
        REJECTED = "rejected", "已拒绝"

    subject = models.ForeignKey(GraphEntity, on_delete=models.CASCADE, related_name="outgoing")
    predicate = models.CharField("关系类型", max_length=60)
    object = models.ForeignKey(GraphEntity, on_delete=models.CASCADE, related_name="incoming")
    identity = models.CharField("来源身份", max_length=64, unique=True)
    extraction = models.ForeignKey(GraphExtraction, on_delete=models.SET_NULL, null=True, blank=True)
    qualifiers = models.JSONField("适用条件", default=dict, blank=True)
    origin_record = models.ForeignKey(StructuredRecord, on_delete=models.CASCADE, null=True, blank=True)
    status = models.CharField("审核状态", max_length=20, choices=Status.choices, default=Status.CANDIDATE)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["status", "subject"])]
        verbose_name = "图谱关系"
        verbose_name_plural = "图谱关系"


class GraphEvidence(models.Model):
    """关系的原始证据；重建向量无需重建事实，来源变更则失效。"""

    relation = models.ForeignKey(GraphRelation, on_delete=models.CASCADE, related_name="evidence")
    record = models.ForeignKey(StructuredRecord, on_delete=models.CASCADE, null=True, blank=True)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, null=True, blank=True)
    quote = models.TextField("原文证据")
    chunks = models.JSONField("原文定位", default=list, blank=True)
    source_digest = models.CharField("来源版本", max_length=64)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=(models.Q(record__isnull=False, document__isnull=True)
                       | models.Q(record__isnull=True, document__isnull=False)),
            name="graph_evidence_one_source")]
        verbose_name = "图谱证据"
        verbose_name_plural = "图谱证据"


class KnowledgeObject(models.Model):
    """集合内稳定的对象身份；断言仍按原始知识库权限独立隔离。"""
    space = models.ForeignKey(KnowledgeBase, on_delete=models.SET_NULL, null=True, related_name='knowledge_objects')
    kind = models.CharField('对象类型', max_length=60)
    key = models.CharField('规范身份', max_length=255)
    label = models.CharField('对象名称', max_length=255)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['space', 'kind', 'key'], name='knowledge_object_identity')]


class KnowledgeNode(models.Model):
    """可递归的属性、分类项和组织分组，节点也可同时承载内容。"""
    object = models.ForeignKey(KnowledgeObject, on_delete=models.CASCADE, related_name='nodes')
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='children')
    kind = models.CharField('节点角色', max_length=16, choices=[('property','属性'),('entry','分类项'),('group','分组')])
    label = models.CharField('节点名称', max_length=255)
    key = models.CharField('规范名称', max_length=255)
    scope = models.JSONField('适用上下文', default=dict)
    identity = models.CharField('路径身份', max_length=64, unique=True)


class KnowledgeAssertion(models.Model):
    """某一对象路径下的内容断言；新来源和新解释始终需要独立审核。"""
    node = models.ForeignKey(KnowledgeNode, on_delete=models.CASCADE, related_name='assertions')
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='knowledge_assertions')
    extraction = models.ForeignKey(GraphExtraction, on_delete=models.SET_NULL, null=True, blank=True)
    origin_relation = models.ForeignKey(GraphRelation, on_delete=models.SET_NULL, null=True, blank=True)
    identity = models.CharField(max_length=64, unique=True)
    subject_label = models.CharField('原文对象名称', max_length=255)
    path = models.JSONField('原文属性路径', default=list)
    value = models.JSONField('内容或取值')
    conditions = models.JSONField('条件与逻辑', default=dict)
    status = models.CharField(max_length=20, choices=GraphRelation.Status.choices, default=GraphRelation.Status.CANDIDATE)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['status','document'], name='knowledge_status_document')]


class KnowledgeEvidence(models.Model):
    assertion = models.ForeignKey(KnowledgeAssertion, on_delete=models.CASCADE, related_name='evidence')
    document = models.ForeignKey(Document, on_delete=models.CASCADE)
    quote = models.TextField('逐字证据')
    chunks = models.JSONField('原文定位', default=list)
    source_digest = models.CharField('来源版本', max_length=64)


class FeedCredential(models.Model):
    """页面录入的 API 凭据；数据库只留密文，密钥由部署自动保管。"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    kind = models.CharField('认证方式', max_length=20)
    api_origin = models.CharField('凭据接收主机', max_length=2000)
    header_names = models.JSONField('请求头名称', default=list)
    encrypted_value = models.TextField('加密凭据')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class KnowledgeFeed(models.Model):
    """向资料集合持续更新报告的数据源；调度与写入权限随创建者重验。"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kb = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name='feeds')
    name = models.CharField('数据源名称', max_length=100)
    mode = models.CharField('接入方式', max_length=10, choices=[('pull','定时拉取 API'),('push','脚本推送')], default='pull')
    write_mode = models.CharField('写入模式', max_length=10,
        choices=[('append','追加新记录（保留历史）'),('upsert','覆盖更新相同 ID')], default='append')
    url = models.URLField('API 地址', max_length=2000, blank=True)
    header_env = models.JSONField('请求头环境变量', default=dict, blank=True)
    credential = models.ForeignKey(FeedCredential, null=True, blank=True, on_delete=models.SET_NULL, related_name='feeds')
    adapter_spec = models.JSONField('API 转换配置', default=dict, blank=True)
    report_fields = models.JSONField('已采集的报告字段', default=list, blank=True)
    timestamp_rule = models.JSONField('记录时间字段和格式', default=dict, blank=True)
    allow_private = models.BooleanField('允许内网 API', default=False)
    cron = models.CharField('Cron 表达式', max_length=100, default='0 * * * *')
    timezone = models.CharField('时区', max_length=100, default='Asia/Shanghai')
    enabled = models.BooleanField('启用', default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    token_digest = models.CharField('推送令牌摘要', max_length=64, blank=True)
    cursor = models.CharField('已提交游标', max_length=2048, blank=True)
    etag = models.CharField('HTTP 缓存标识', max_length=500, blank=True)
    next_run_at = models.DateTimeField('下次运行', null=True, blank=True, db_index=True)
    lease_token = models.CharField('执行锁', max_length=64, blank=True)
    lease_until = models.DateTimeField('锁有效期', null=True, blank=True)
    last_run_at = models.DateTimeField('最近运行', null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self,*args,**kwargs):
        from .feed_names import current_name,named_spec
        fields=kwargs.get('update_fields')
        if fields is None or set(fields)&{'name','adapter_spec','kb','kb_id'}:
            self.name=current_name(self);self.adapter_spec=named_spec(self.adapter_spec,self.name)
            if fields is not None:kwargs['update_fields']=set(fields)|{'name','adapter_spec'}
        super().save(*args,**kwargs)


class FeedRecord(models.Model):
    """上游稳定 ID 的最近状态；追踪表可按采集批次保留多个历史快照。"""
    feed = models.ForeignKey(KnowledgeFeed, on_delete=models.CASCADE, related_name='records')
    paused = models.BooleanField(default=False)
    external_id = models.CharField('上游 ID', max_length=200)
    kb = models.OneToOneField(KnowledgeBase, null=True, on_delete=models.SET_NULL, related_name='feed_record')
    document = models.ForeignKey(Document, null=True, on_delete=models.SET_NULL, related_name='+')
    pending_document = models.ForeignKey(Document, null=True, on_delete=models.SET_NULL, related_name='+')
    pending_digest = models.CharField(max_length=64, blank=True)
    content_digest = models.CharField(max_length=64, blank=True)
    title = models.CharField(max_length=200, blank=True)
    source_url = models.URLField(max_length=2000, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    upstream_updated_at = models.DateTimeField(null=True, blank=True)
    deleted = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['feed','external_id'], name='unique_feed_external_id')]


class FeedRun(models.Model):
    """可重放运行记录；只在整批发布成功后提交游标。"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    feed = models.ForeignKey(KnowledgeFeed, on_delete=models.CASCADE, related_name='runs')
    trigger = models.CharField(max_length=12, default='manual')
    status = models.CharField(max_length=15, default='running')
    request_key = models.CharField(max_length=180, blank=True)
    payload_digest = models.CharField(max_length=64, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    lease_token = models.CharField(max_length=64)
    counts = models.JSONField(default=dict, blank=True)
    error = models.CharField(max_length=1000, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-started_at']
        constraints = [models.UniqueConstraint(fields=['feed','request_key'], condition=~models.Q(request_key=''), name='unique_feed_request_key')]


class FeedSchedulerState(models.Model):
    """调度器心跳，用于显示运行状态，并将 MCP 任务交给在线的专用进程。"""
    key = models.CharField(primary_key=True, max_length=50, default='default')
    heartbeat_at = models.DateTimeField()


class ConnectorDraft(models.Model):
    """有工具和调用预算的连接器生成草稿；审核启用前不执行定时更新。"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    kb = models.ForeignKey(KnowledgeBase, null=True, blank=True, on_delete=models.CASCADE)
    feed = models.ForeignKey(KnowledgeFeed, null=True, blank=True, on_delete=models.SET_NULL)
    tracker_plan = models.ForeignKey('FeedReportPlan', null=True, blank=True, on_delete=models.CASCADE,
                                     related_name='tracker_drafts')
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='revisions')
    feedback = models.TextField('预览调整要求', blank=True)
    collect_then_deliver = models.BooleanField(default=False, db_default=False)
    report_only = models.BooleanField(default=False, db_default=False)
    digest_requested = models.BooleanField('本轮选择 EnGenie Digest', default=False, db_default=False)
    response_language = models.CharField('回复语言',max_length=10,choices=[('zh-hans','简体中文'),('en','English')],default='zh-hans')
    prompt = models.TextField()
    api_url = models.URLField(max_length=2000, blank=True)
    header_env = models.JSONField(default=dict, blank=True)
    credential = models.ForeignKey(FeedCredential, null=True, blank=True, on_delete=models.SET_NULL, related_name='drafts')
    # Keep the id after a connection is removed so a draft cannot switch to unauthenticated HTTP.
    mcp_connection_id = models.UUIDField(null=True, blank=True, editable=False)
    allow_private = models.BooleanField(default=False)
    sample = models.JSONField(null=True, blank=True)
    status = models.CharField(max_length=20, default='running')
    spec = models.JSONField(default=dict, blank=True)
    preview = models.JSONField(default=dict, blank=True)
    events = models.JSONField(default=list, blank=True)
    sources = models.JSONField(default=list, blank=True)
    questions = models.JSONField(default=list, blank=True)
    metrics = models.JSONField(default=dict, blank=True)
    browser_state = models.JSONField('浏览器取数状态', default=dict, blank=True)
    retain_context = models.BooleanField('随定时任务保留对话', default=False)
    created_via = models.CharField('创建入口', max_length=10, default='web', choices=[
        ('web', '采集助手页面'), ('chat', 'AI 助手对话'), ('api', '外部接口'), ('cli', '命令行')])
    context_snapshot = models.TextField('加密代理上下文', blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class ChatAutomation(models.Model):
    """A proposed action in a Q&A turn. The builder owns the actual task and its history."""
    answer = models.OneToOneField(Message, primary_key=True, on_delete=models.CASCADE)
    kind = models.CharField(max_length=16)
    inline = models.BooleanField(default=False, db_default=False)
    draft = models.ForeignKey(ConnectorDraft, null=True, on_delete=models.SET_NULL, related_name="+")
    design = models.ForeignKey("DigestDesignDraft", null=True, on_delete=models.SET_NULL, related_name="+")


class ConnectorEvent(models.Model):
    """采集活动的追加式日志，保留工具参数、耗时与结果，支持游标增量读取。"""
    job = models.ForeignKey(ConnectorDraft,on_delete=models.CASCADE,related_name='activity')
    kind = models.CharField(max_length=40)
    turn = models.PositiveIntegerField(default=0)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']


class FeedReportPlan(models.Model):
    # Document deliveries can use an inactive tracker as their KB association.
    document_based = models.BooleanField(default=False, db_default=False)
    writes_tracker = models.BooleanField(default=False, db_default=False)

    @property
    def source_enabled(self):
        return self.document_based or self.tracker.enabled

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    feed = models.OneToOneField(KnowledgeFeed, null=True, blank=True, on_delete=models.CASCADE, related_name='report_plan')
    tracker = models.ForeignKey(KbTracker, null=True, blank=True, on_delete=models.CASCADE, related_name='report_plans')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    spec = models.JSONField(default=dict, blank=True)
    trigger_state = models.JSONField(default=dict, blank=True)
    destination = models.TextField(blank=True)
    schedule_mode = models.CharField(max_length=20, default='manual', choices=[('cron','独立定时'),('manual','按需发送'),('after_collection','采集后发送（兼容）')])
    cron = models.CharField(max_length=100, blank=True)
    timezone = models.CharField(max_length=64, default='Asia/Shanghai')
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    enabled = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self,*args,**kwargs):
        fields=kwargs.get('update_fields')
        if fields is None or 'spec' in fields:
            if isinstance(self.spec,dict) and self.spec.get('kind')=='report':
                from .feed_names import current_name,named_spec
                self.spec=named_spec(self.spec,current_name(self.tracker if self.tracker_id else self.feed))
        super().save(*args,**kwargs)


    class Meta:
        constraints = [models.CheckConstraint(
            condition=(models.Q(feed__isnull=False, tracker__isnull=True)
                       | models.Q(feed__isnull=True, tracker__isnull=False)),
            name="report_exactly_one_source",
        )]


class DigestDesignDraft(models.Model):
    """Private design conversation. Only a confirmed revision changes a scheduled plan."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    plan = models.OneToOneField(FeedReportPlan, null=True, blank=True, on_delete=models.CASCADE,
                                related_name="design_draft")
    source_ids = models.JSONField(default=list)
    turns = models.JSONField(default=list)
    # Transient until the run commits its message, events and proposed revision together.
    active_turn = models.JSONField(default=dict, blank=True)
    proposal = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=0)
    applied_revision = models.PositiveIntegerField(default=0)
    base_stamp = models.CharField(max_length=64, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)


class FeedReportDelivery(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    plan = models.ForeignKey(FeedReportPlan, on_delete=models.CASCADE, related_name='deliveries')
    run = models.ForeignKey(FeedRun, null=True, blank=True, on_delete=models.SET_NULL)
    request_key = models.CharField(max_length=180)
    scheduled_for = models.DateTimeField(null=True, blank=True, db_index=True)
    plan_revision = models.DateTimeField(null=True, blank=True)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, default='pending')
    error = models.CharField(max_length=400, blank=True)
    filename = models.CharField(max_length=100, blank=True)
    content = models.BinaryField(default=bytes)
    digest = models.JSONField(default=dict, blank=True)
    html_content = models.BinaryField(default=bytes)
    tracker_scope = models.JSONField("报告使用的追踪表来源", default=dict, blank=True)
    token_digest = models.CharField(max_length=64, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['plan', 'request_key'], name='unique_feed_report_delivery')]
        indexes = [models.Index(fields=['status', 'scheduled_for'], name='report_delivery_queue')]


class DesktopReportNotice(models.Model):
    """One durable inbox entry for the owner of each dispatched report."""
    delivery = models.OneToOneField(FeedReportDelivery, on_delete=models.CASCADE, related_name="desktop_notice")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    title = models.CharField(max_length=200)
    conditional = models.BooleanField(default=False)
    has_html = models.BooleanField(default=False)
    field_scope = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["recipient", "id"], name="desktop_report_cursor")]


class DesktopUpload(models.Model):
    """Durable acknowledgement for one confirmed desktop drop, including ZIP members."""
    id = models.UUIDField(primary_key=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    kb = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE)
    document_ids = models.JSONField(default=list)


class PersonalMCPConnection(models.Model):
    """A fixed remote endpoint and the specific tools its owner has approved for reading."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mcp_connections")
    name = models.CharField(max_length=80)
    url = models.URLField(max_length=2000)
    encrypted_token = models.TextField(blank=True)
    allowed_tools = models.JSONField(default=list)
    allow_private = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "name"], name="unique_personal_mcp_name")]


class MCPOAuthGrant(models.Model):
    """A short-lived browser grant until the owner saves the tool allowlist."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    connection = models.OneToOneField(PersonalMCPConnection, null=True, related_name="oauth",
                                      on_delete=models.CASCADE)
    session_digest = models.CharField(max_length=64, blank=True)
    state_digest = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=16, default="waiting")
    encrypted = models.TextField()
    expires_at = models.DateTimeField(null=True, db_index=True)
    refresh_until = models.DateTimeField(null=True)


class ArchivePolicy(models.Model):
    """Opt-in enrichment for a top-level reference library."""
    kb = models.OneToOneField(KnowledgeBase, on_delete=models.CASCADE, related_name="archive_policy")
    enabled = models.BooleanField(default=False)
    suggest = models.BooleanField(default=True)
    pre_read = models.BooleanField(default=True)
    auto_file = models.BooleanField(default=False)
    instructions = models.CharField(max_length=800, blank=True, default="")
    registry = models.BooleanField(default=False)
    # With the register on: read every page in detail once a new document has been filed, without being asked.
    auto_deep = models.BooleanField(default=False)
    # What earlier documents taught about recognising the projects of this library; every comparison reads it.
    notes = models.JSONField(default=list, blank=True)


class ArchiveNoteSource(models.Model):
    """A source of library-wide notes that must outlive a register reset or file deletion."""
    policy = models.ForeignKey(ArchivePolicy, on_delete=models.CASCADE, related_name="note_sources")
    document_id = models.UUIDField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("policy", "document_id"), name="archive_note_source")]


class ArchiveProject(models.Model):
    kb = models.ForeignKey(KnowledgeBase, on_delete=models.CASCADE, related_name="archive_projects")
    key = models.CharField(max_length=180)
    name = models.CharField(max_length=180)
    # What the filed documents say about the project: labelled values the manager asks for or the documents share.
    # `locked` names the entries (name, code or a label) the analysis leaves alone.
    code = models.CharField(max_length=80, blank=True, default="")
    fields = models.JSONField(default=dict, blank=True)
    aliases = models.JSONField(default=list, blank=True)
    locked = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [models.UniqueConstraint(fields=("kb", "key"), name="archive_project_key")]


class ArchiveProjectSource(models.Model):
    """Contributors to merged project data, independent of current filing.

    Keep the UUID even after removal of the document. Deletion must not grant
    access to facts that came from a previously restricted source.
    """
    project = models.ForeignKey(ArchiveProject, on_delete=models.CASCADE, related_name="sources")
    document_id = models.UUIDField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("project", "document_id"), name="archive_project_source")]


class ArchiveProjectChange(models.Model):
    """AI updates belong to the merged project and share its source visibility rules."""
    project = models.ForeignKey(ArchiveProject, on_delete=models.CASCADE, related_name="changes")
    document_id = models.UUIDField()
    changes = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)


class ArchiveRecord(models.Model):
    """Durable sidecar. A source can be referenced by several projects without copying files."""
    document = models.OneToOneField(Document, on_delete=models.CASCADE, related_name="archive_record")
    sheets = models.ManyToManyField(DrawingSheet, related_name="archive_members", blank=True)
    projects = models.ManyToManyField(ArchiveProject, related_name="records", blank=True)
    source_path = models.CharField(max_length=600, blank=True, default="")
    project_locked = models.BooleanField(default=False)
    override = models.CharField(max_length=24, blank=True, default="")
    drawing_pages = models.CharField(max_length=300, blank=True, default="")
    kind = models.CharField(max_length=24, blank=True, default="")
    result = models.JSONField(default=dict, blank=True)
    # Only additional, owner-configured extraction fields. Keyed by source and schema.
    tracker_data = models.JSONField(null=True, blank=True)
    tracker_state = models.CharField(max_length=12, null=True, blank=True, db_index=True)
    source_digest = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=16, default="pending", db_index=True)
    attempt = models.UUIDField(default=uuid.uuid4)
    updated_at = models.DateTimeField(auto_now=True)
