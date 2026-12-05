"""投递计划读取采集任务或知识库追踪表的授权记录。"""
from __future__ import annotations

from django.db.models import Q
from django.urls import reverse

from . import access
from .models import Document, FeedReportPlan, KnowledgeBase, KnowledgeFeed
from .tracker_items import visible_items


class TrackerReportSource:
    """把库内可见的追踪记录和这一条计划自己的投递设置绑定在一起。"""

    def __init__(self, plan: FeedReportPlan):
        self.plan = plan
        self.tracker = plan.tracker
        self.kb = self.tracker.kb
        self.kb_id = self.kb.pk
        self.created_by_id = plan.created_by_id
        self.timezone = plan.timezone
        self.write_mode = "tracker"

    @property
    def tracker_rows(self):
        return readable_tracker_rows(self.tracker, self.plan.created_by)

    @property
    def settings_url(self) -> str:
        return reverse("kb:tracker_delivery", args=[self.kb.slug]) + "?plan=" + str(self.plan.pk) + "#deliverySettings"


def readable_tracker_rows(tracker, user):
    from .views import _scope_docs
    if not tracker.enabled:
        return tracker.rows.none()
    docs = _scope_docs(tracker.kb, user)
    manual = (Q(document__in=docs, item__isnull=True) | visible_items(docs)
              | Q(document__isnull=True, item__isnull=True))
    return tracker.rows.filter(Q(feed__kb=tracker.kb, document__isnull=True, item__isnull=True)
                               | (Q(feed__isnull=True) & manual))


def plan_source(plan: FeedReportPlan) -> KnowledgeFeed | TrackerReportSource:
    return TrackerReportSource(plan) if plan.tracker_id else plan.feed


def report_plan(source, *, lock=False, create_for=None):
    plans = FeedReportPlan.objects.select_for_update() if lock else FeedReportPlan.objects
    if isinstance(source, TrackerReportSource):
        return plans.get(pk=source.plan.pk, tracker=source.tracker)
    if create_for is not None:
        return plans.get_or_create(feed=source, defaults={"created_by": create_for})[0]
    return plans.filter(feed=source).first()


def require_tracker_owner(user, plan: FeedReportPlan) -> None:
    if not (plan.tracker_id and plan.created_by_id == getattr(user, "pk", None)
            and plan.source_enabled and access.can_manage_kb(user, plan.tracker.kb)):
        raise ValueError("当前账号无法管理此追踪表投递计划。")


class TrackerReportScope:
    """保留本次结果实际用到的来源和字段，以便发出和下载时重验。"""

    def __init__(self, source):
        self.source = source
        self.library_ids = {source.kb_id}
        self.item_ids = set()
        self.document_ids = set()

    def record(self, row):
        if row.document_id:
            self.library_ids.add(row.document.kb_id)
        if row.item_id:
            self.item_ids.add(row.item_id)

    def snapshot(self, spec):
        if 'documents' in spec:
            return {"libraries": sorted(map(str, self.library_ids)), "fields": [],
                    "documents": sorted(self.document_ids)}
        if self.item_ids:
            self.library_ids.update(Document.objects.filter(tracker_item_id__in=self.item_ids)
                                    .order_by().values_list("kb_id", flat=True).distinct())
        from .active_fields import visible_fields
        # 整行计算以及基于值生成的记录名称都能间接引用整套可见字段。
        columns = spec.get("columns", [])
        whole_record = (any(column.get("field") in ("_record", "_record_time") or "computed" in column for column in columns)
                        or spec['range']['field'] == '_record_time' or any(item['field'] == '_record_time' for item in spec.get('filters', [])))
        return {"libraries": sorted(map(str, self.library_ids)),
                "fields": visible_fields(self.source.kb, self.source.tracker) if whole_record else
                    sorted({column["field"] for column in columns} | {spec["range"]["field"]}
                           | {item["field"] for item in spec.get("filters", [])})}


def scope_accessible(source, scope, *, public_viewer=None, download=False) -> bool:
    from .active_fields import visible_fields
    if not isinstance(scope, dict):
        return False
    fields, library_ids = scope.get("fields"), scope.get("libraries")
    if not isinstance(fields, list) or not isinstance(library_ids, list) or not library_ids:
        return False
    allowed = set(visible_fields(source.kb, source.tracker)) | {"_record", "_source_id", "_collected_at", "_record_time"}
    if not all(isinstance(field, str) and field in allowed for field in fields):
        return False
    from django.core.exceptions import ValidationError
    try:
        libraries = KnowledgeBase.objects.filter(pk__in=library_ids)
        if "documents" in scope:
            from .report_documents import readable
            ids = scope["documents"]
            if not isinstance(ids, list) or readable(source).filter(pk__in=ids, kb__in=libraries).count() != len(ids):
                return False
    except (ValidationError, TypeError, ValueError):
        return False
    if libraries.filter(access.visible_q(source.plan.created_by)).count() != len(library_ids):
        return False
    if download:
        if not source.tracker.enabled and "documents" not in scope:
            return False
        private = libraries.filter(Q(visibility="individual") | Q(parent__visibility="individual"))
        if private.exclude(access.kb_q(public_viewer)).exists():
            return False
    return True


def latest_tracker_rows(rows):
    """最新登记按来源分组，一次导入的整份表格或采集批次一起返回。"""
    last = rows.order_by("-created_at", "-pk").values("pk", "feed_run_id", "document_id", "item_id").first()
    if last is None:
        return rows.none()
    for field in ("feed_run_id", "document_id", "item_id"):
        if last[field] is not None:
            return rows.filter(**{field: last[field]})
    return rows.filter(pk=last["pk"])
