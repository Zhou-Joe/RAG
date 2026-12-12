"""Per-library pinned documents for cross-library Digest plans."""
import json
from uuid import UUID

from django.db.models import Q

from . import access
from .models import Document, FeedReportPlan
from .spreadsheet_rows import row_documents_q

UNAVAILABLE = '指定文档已不可用或不属于所选知识库，请重新选择文档。'


def selectable(user, kb):
    """Keep the picker and every execution check on the same document scope."""
    from .views import _scope_docs
    # A field allowlist cannot be applied to the original file or worksheet.
    return (_scope_docs(kb, user)
            .filter(access.kb_q(user, 'kb__'), status=Document.Status.COMPLETED,
                    kb__active_fields__isnull=True, kb__parent__active_fields__isnull=True)
            .filter(~Q(md_content='') | row_documents_q()))


def batches(ids):
    # Leave room for the permission predicates on databases with small IN limits.
    for start in range(0, len(ids), 400):
        yield ids[start:start + 400]


def labels(user, kb, ids):
    """Only return names still readable by the caller, including for old drafts."""
    docs = selectable(user, kb)
    valid = set()
    for value in ids:
        try:
            valid.add(UUID(str(value)))
        except ValueError:
            continue
    return {str(pk): name for batch in batches(sorted(valid))
            for pk, name in docs.filter(pk__in=batch).order_by().values_list('pk', 'original_name')}


def posted(post, previous):
    # A missing field on an older client must not widen a fixed selection.
    ids = set(post.getlist('libraries'))
    if 'document_ids' not in post:
        return {key: value for key, value in previous.items() if key in ids}
    try:
        value = json.loads(post['document_ids'])
        if not isinstance(value, dict) or not value.keys() <= ids:
            raise ValueError()
        for key, entries in value.items():
            if not isinstance(entries, list) or not entries or not all(isinstance(pk, str) for pk in entries):
                raise ValueError()
            value[key] = list(dict.fromkeys(str(UUID(pk)) for pk in entries))
        return value
    except (ValueError, RecursionError):
        raise ValueError('指定文档无效，请重新选择。') from None


def validate(user, libraries, document_ids):
    """A missing key is automatic. An invalid or empty selection must never mean automatic."""
    sources = {str(kb.pk): kb for kb in libraries}
    if not isinstance(document_ids, dict) or document_ids.keys() - sources.keys():
        raise ValueError('指定文档的来源知识库无效。')
    result = {}
    for key, values in document_ids.items():
        if not isinstance(values, list) or not values or any(not isinstance(pk, str) for pk in values):
            raise ValueError('请为指定文档的来源选择文件，或切换为自动。')
        try:
            ids = sorted({str(UUID(pk)) for pk in values})
        except ValueError:
            raise ValueError(UNAVAILABLE) from None
        docs = selectable(user, sources[key])
        if any(docs.filter(pk__in=batch).count() != len(batch) for batch in batches(ids)):
            raise ValueError(UNAVAILABLE)
        result[key] = ids
    return result


def replace_document(library_id, old, new):
    """Follow a published revision of the same SharePoint/OneDrive item, never a filename match."""
    key = str(library_id)
    plans = FeedReportPlan.objects.select_for_update().filter(
        writes_tracker=True, spec__document_ids__has_key=key).order_by('pk')
    for plan in plans:
        selection = plan.spec['document_ids'][key]
        if str(old.pk) not in selection:
            continue
        plan.spec['document_ids'][key] = sorted((set(selection) - {str(old.pk)}) | {str(new.pk)})
        # In-flight analyses and unconfirmed revisions must recheck the changed input.
        plan.save(update_fields=['spec', 'updated_at'])
