"""投递计划读取采集任务或知识库追踪表的授权记录。"""
from __future__ import annotations

from django.db.models import Q
from django.urls import reverse

from . import access
from .models import Document, FeedReportPlan, KnowledgeBase, KnowledgeFeed
from .tracker_items import active_record_rows, visible_items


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
    return active_record_rows(tracker.rows.filter(Q(feed__kb=tracker.kb, document__isnull=True, item__isnull=True)
                               | (Q(feed__isnull=True) & manual)))


def report_detail(source, spec):
    """Resolve this plan's optional detail table against the current approved schema."""
    from .tracker_subtables import available_details, inherited_fields
    if not isinstance(source, TrackerReportSource) or "documents" in spec:
        raise ValueError("明细子表只能用于追踪表投递，不能与文档提取同时使用。")
    table = next((f for f in available_details(source.tracker) if f["label"] == spec["subtable"]), None)
    if not table:
        raise ValueError("所选明细子表已不可用。")
    return table, set(inherited_fields(source.tracker)) | {c["label"] for c in table["fields"]}


def detail_records(source, parents, name):
    from .tracker_query import TrackerQuery
    user = source.plan.created_by
    query = TrackerQuery(lambda kb: access.kb_accessible(user, kb),
                         source_libraries=KnowledgeBase.objects.filter(access.kb_q(user)))
    rows, labels, _ = query.detail_data(source.kb.slug, name)
    rows = rows.filter(row_id__in=parents.order_by().values('pk')).order_by("updated_at", "row_id", "position")
    # Child rows already contain inherited fields. Never re-read each parent's entire JSON/PDF.
    rows = rows.select_related("row__document", "row__item").only(
        "values", "row__updated_at", "row__external_id", "row__event_time_rule", "row__event_time_text",
        "row__document__kb_id", "row__document__original_name", "row__item__name",
        "row__report_number", "row__source_row", "row__source_sheet", "row__feed_id")
    for detail in rows.iterator(chunk_size=500):
        yield detail.row, {key: detail.values.get(key) for key in labels}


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
            from .models import ArchiveProjectSource
            sources = ArchiveProjectSource.objects.filter(project__tracker_items__in=self.item_ids)
            self.library_ids.update(Document.objects.filter(
                Q(tracker_item_id__in=self.item_ids) | Q(archive_record__projects__tracker_items__in=self.item_ids)
                | Q(pk__in=sources.values("document_id")))
                                    .order_by().values_list("kb_id", flat=True).distinct())
        from .active_fields import visible_fields
        if 'subtable' in spec:
            from .tracker_subtables import inherited_fields
            schema, _ = report_detail(self.source, spec)
            return {"libraries": sorted(map(str, self.library_ids)), "subtable": schema,
                    "fields": [schema["label"], *inherited_fields(self.source.tracker)]}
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
        if "subtable" in scope:
            from .tracker_subtables import available_details
            if (scope["subtable"] not in available_details(source.tracker) or
                    libraries.exclude(pk=source.kb_id).filter(active_fields__isnull=False).exists()):
                return False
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
