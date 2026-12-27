"""Source snapshots for enhanced answers. No generated draft is a fact source."""
from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from copy import copy
from pathlib import Path
from uuid import UUID

_FILES = OrderedDict()
_FILES_LIMIT = 2048
_FILES_LOCK = threading.Lock()


def digest(text):
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


def _active_reader(user_id):
    # User objects retain department memberships for a request. A slow answer
    # can outlive those grants, including the user's active/staff flags.
    from django.contrib.auth import get_user_model
    return get_user_model().objects.select_related('profile').filter(pk=user_id, is_active=True).first()


def _completed_sources():
    from .deletion_visibility import available_documents
    from .models import Document
    return available_documents().filter(status=Document.Status.COMPLETED)


def documents_readable(document_ids, user_id):
    """Check the whole set against live library grants and cleanup state at publication."""
    from .access import kb_q, shared_q
    try:
        ids = {UUID(str(value)) for value in document_ids}
    except ValueError:
        return False
    if not ids:
        return True
    # Internal agent calls without a principal only operate on shared libraries.
    scope = shared_q('kb__') if user_id is None else kb_q(_active_reader(user_id), 'kb__')
    return _completed_sources().filter(scope, pk__in=ids).count() == len(ids)


def _source_metadata():
    from django.db.models.functions import SHA256
    return (_completed_sources().select_related('kb__parent')
            .defer('md_content', 'html_content', 'pdf_report_map', 'description', 'error_msg')
            .annotate(citation_digest=SHA256('md_content')))


def _cited_documents(document_ids, user, cache):
    """Batch metadata reads. Only metadata can be reused, never an earlier access decision."""
    from .access import kb_q
    try:
        ids = {repr(value): UUID(str(value)) for value in document_ids}
    except ValueError:
        return {}
    if not ids:
        return {}
    scope = kb_q(user, 'kb__')
    cached = {pk for key, pk in ids.items() if ('document', key) in cache}
    if cached and _completed_sources().filter(scope, pk__in=cached).count() != len(cached):
        return {}
    missing = {pk for key, pk in ids.items() if ('document', key) not in cache}
    found = _source_metadata().filter(scope).in_bulk(missing) if missing else {}
    checked = {}
    for key, pk in ids.items():
        doc = cache.setdefault(('document', key), found.get(pk))
        if doc is not None:
            checked[key] = copy(doc)
    return checked


def completed_document(document_id, cache=None):
    """A document that has finished processing, by id; anything else is None.

    The citations of one request name the same documents again and again: with a `cache` each is read once.
    """
    from django.core.exceptions import ValidationError
    from .deletion_visibility import document_visible
    key = ('document', repr(document_id))
    if cache is None or key not in cache:
        try:
            found = _source_metadata().filter(pk=document_id).first()
        except (ValueError, TypeError, ValidationError):
            found = None
        if cache is None:
            return found
        cache[key] = found
        return copy(found) if found is not None else None
    # Outline and excerpt checks may load a deferred body. Keep it on the current
    # citation's instance so the history-wide cache only holds metadata.
    return copy(cache[key]) if cache[key] is not None and document_visible(cache[key]) else None


def citation_key(citation):
    """文档和图谱引用使用独立身份，多个结构化来源不能因缺少 doc_id 被折叠。"""
    if citation.get('kind') == 'graph':
        return ('graph', str(citation.get('relation_id')), citation.get('fact_digest'))
    if citation.get('kind') == 'tracker':
        return ('tracker', citation.get('result_digest'))
    if citation.get('source_focus'):
        return ('document', citation.get('doc_id'), citation['source_focus']['id'])
    return ('document', citation.get('doc_id'))


def bind_evidence(results, kb_slug):
    from .deletion_visibility import resolve_documents
    from .models import ChunkProvenance
    bound = []
    chunk_ids = {r["chunk_id"] for r in results if r.get("chunk_id")}
    provenance = dict(ChunkProvenance.objects.filter(chunk_id__in=chunk_ids)
                      .values_list("chunk_id", "document_id"))
    for row, doc in zip(results, resolve_documents(results, [kb_slug])):
        cid = row.get('chunk_id') or ''
        # Conflicting UUIDs must not be joined by the filename or chunk ID.
        if doc is None or cid in provenance and provenance[cid] != doc.pk:
            continue
        text = row.get('text') or ''
        bound.append({
            'source': row.get('source', ''), 'page': row.get('page_label', ''),
            'text': text, 'chunk_id': cid,
            'doc_id': str(doc.id),
            'kb_slug': doc.kb.slug,
            'document_digest': digest(doc.md_content),
            'chunk_digest': digest(text),
            'kind': 'image' if row.get('type') == 'image' else 'text',
        })
    return bound


def _file_version(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def image_source_digest(document,name):
    """Fingerprint the actual image, or the source PDF for a rendered page. A file that did not change is not read again."""
    import re
    from django.core.exceptions import SuspiciousFileOperation
    from .pipeline import doc_image_dir,_DOC_IMG_NAME_RE
    if not isinstance(name,str):return None
    try:
        if re.fullmatch(r'page[1-9][0-9]*',name):
            if not document.file:return None
            path=Path(document.file.path)
        elif _DOC_IMG_NAME_RE.fullmatch(name):path=doc_image_dir(document.pk)/name
        else:return None
        with path.open('rb') as source:
            status = os.fstat(source.fileno())
            version = _file_version(status)
            key = (path, version)
            # Windows ctime can denote creation time. Hash there on each check.
            cacheable = os.name == 'posix' and bool(status.st_ino)
            if cacheable:
                with _FILES_LOCK:
                    if key in _FILES:
                        _FILES.move_to_end(key)
                        return _FILES[key]
            checksum = hashlib.sha256()
            for block in iter(lambda: source.read(1024 * 1024), b''):
                checksum.update(block)
            if _file_version(os.fstat(source.fileno())) != version or _file_version(path.stat()) != version:
                return None
            fingerprint = checksum.hexdigest()
        if cacheable:
            with _FILES_LOCK:
                _FILES[key] = fingerprint
                while len(_FILES) > _FILES_LIMIT:
                    _FILES.popitem(last=False)
        return fingerprint
    except (OSError,ValueError,SuspiciousFileOperation,NotImplementedError):return None


def image_snapshot_current(snapshot, user, cache=None):
    return _image_matches(snapshot, user, completed_document(snapshot.get('doc_id'), cache))


def _image_matches(snapshot, user, doc):
    from .access import kb_accessible
    current = bool(doc and kb_accessible(user,doc.kb) and doc.kb.slug==snapshot.get('kb_slug')
        and doc.citation_digest==snapshot.get('document_digest') and snapshot.get('image_digest')
        and image_source_digest(doc,snapshot.get('image'))==snapshot['image_digest'])
    if current and 'image_metadata_digest' in snapshot:
        from .chunk_images import image_metadata_current
        current = image_metadata_current(doc, snapshot)
    return current


def validate_sources(evidence, user_id):
    """Re-read current permissions, original text and chunk identity before release."""
    from .keyword_index import get_chunks
    user = _active_reader(user_id)
    if user is None or not evidence:
        return False
    personal = [ev for ev in evidence if ev.get('kind') == 'personal_memory']
    if personal:
        from .personal_memory import snapshots_current
        if not snapshots_current(user_id, personal):
            return False
    checked = _cited_documents((ev.get('doc_id') for ev in evidence if ev.get('kind') in ('text', 'image')), user, {})
    chunks = {}
    wanted = {item['chunk_id'] for item in evidence if isinstance(item.get('chunk_id'), str)}
    for ev in evidence:
        if ev.get('kind') == 'personal_memory':
            continue
        if ev.get('kind') == 'chat_attachment':
            from .chat_attachments import snapshot_current
            if not snapshot_current(ev, user.pk):
                return False
            continue
        if ev.get('kind') == 'tracker':
            from .tracker_query import validate_snapshot
            if not validate_snapshot(ev, user):
                return False
            continue
        if ev.get('kind') == 'graph':
            from .knowledge_graph import validate_fact
            if not validate_fact(ev, user):
                return False
            continue
        if not ev.get('doc_id') or ev.get('kind') not in ('text', 'image'):
            return False
        doc = checked.get(repr(ev['doc_id']))
        if ev['kind'] == 'image':
            if not _image_matches(ev, user, doc):
                return False
            continue
        if doc is None or doc.citation_digest != ev.get('document_digest'):
            return False
        if ev.get('archive_source'):
            from .archive_tools import current
            if (ev.get('source') != doc.original_name or ev.get('kb_slug') != doc.kb.slug
                    or not ev.get('text') or digest(ev['text']) != ev.get('chunk_digest')
                    or not current(doc, ev['archive_source'], ev['text'], user=user)):
                return False
            continue
        if ev.get('outline_source'):
            from .document_outline import passage_current
            if (not _outline_visible(doc, user, ev) or ev.get('source') != doc.original_name
                    or ev.get('kb_slug') != doc.kb.slug or digest(ev.get('text') or '') != ev.get('chunk_digest')
                    or not passage_current(doc, ev['outline_source'], ev.get('text') or '')):
                return False
            from .value_cards import grounded_card_current
            if any(not grounded_card_current(card, ev) for card in ev.get('value_cards', [])):
                return False
            continue
        if not ev.get('chunk_id'):
            # Exact passages from the selected record and cron-published files
            # may have no index ID. Verify their current source and text.
            from .models import FeedRecord
            from .chat_scope import contains_source
            excerpt = ev.get("record_excerpt")
            text = ev.get('text')
            if (not isinstance(text, str) or not text
                    or digest(text) != ev.get('chunk_digest')
                    or ev.get('source') != doc.original_name
                    or ev.get('kb_slug') != doc.kb.slug):
                return False
            if excerpt is not None:
                if not contains_source(user, excerpt, doc, text=text):
                    return False
            elif (text not in (doc.md_content or '') or not FeedRecord.objects.filter(
                    document=doc, deleted=False, feed__adapter_spec__ingest_mode="documents").exists()):
                return False
            continue
        if doc.pk not in chunks:
            rows = get_chunks(doc.kb.slug, doc.original_name, document_id=doc.pk)
            chunks[doc.pk] = {row['chunk_id']: digest(row['text']) for row in rows
                              if row.get('chunk_id') in wanted}
        if (not isinstance(ev['chunk_id'], str) or ev['chunk_id'] not in chunks[doc.pk]
                or chunks[doc.pk][ev['chunk_id']] != ev.get('chunk_digest')):
            return False
        if ev.get('value_cards'):
            from .value_cards import grounded_card_current
            if not isinstance(ev['value_cards'], list) or any(not grounded_card_current(card, ev) for card in ev['value_cards']):
                return False
    # Image decoding and index reads can finish after deletion, especially with open Windows handles.
    return documents_readable((doc.pk for doc in checked.values()), user_id)


def _outline_visible(doc, user, entry):
    from .active_fields import field_selection_owner
    from .chat_scope import contains_source
    from .feeds import is_current_feed_document
    from .spreadsheet_rows import uses_rows
    owner = field_selection_owner(doc.kb)
    return (is_current_feed_document(doc) and not uses_rows(doc) and (owner is None or owner.active_fields is None)
            and (not entry.get('record_excerpt') or contains_source(user, entry['record_excerpt'], doc)))


def visible_citations(citations, user, cache=None):
    """Citations a reader may still see: permissions, original text and chunk identity are read again.

    A caller checking many messages hands one `cache` so that a document named in all of them is read once.
    """
    from .access import can_use_kbs
    from .keyword_index import get_chunks
    if cache is None:
        cache = {}
    citations = list(citations)
    ids = [c.get('doc_id') for c in citations if c.get('kind') not in ('tracker', 'graph')]
    if ids:
        if not can_use_kbs(user):
            return False
        user = _active_reader(user.pk)
        if not user:
            return False
    checked = _cited_documents(ids, user, cache)
    for citation in citations:
        if citation.get('kind') == 'tracker':
            from .tracker_query import validate_snapshot
            snapshot = citation.get('tracker_snapshot')
            if (not isinstance(snapshot,dict) or citation.get('result_digest')!=snapshot.get('result_digest')
                    or citation.get('kb_slug')!=snapshot.get('query',{}).get('kb_slug')
                    or not validate_snapshot(snapshot,user)):
                return False
            continue
        if citation.get('kind') == 'graph':
            from .knowledge_graph import validate_fact
            snapshot = citation.get('graph_snapshot')
            if (not isinstance(snapshot, dict)
                    or str(citation.get('relation_id')) != str(snapshot.get('relation_id'))
                    or citation.get('fact_digest') != snapshot.get('fact_digest')
                    or not validate_fact(snapshot, user)):
                return False
            continue
        doc = checked.get(repr(citation.get('doc_id')))
        if doc is None:
            return False
        if 'outlook_version' in citation:
            from .active_fields import shows_all_fields
            from .models import SharePointFile
            from .spreadsheet_rows import is_table_query_kb
            if (not shows_all_fields(doc.kb) or is_table_query_kb(doc.kb) or
                    not SharePointFile.objects.filter(current=doc, source__kb_id=doc.kb.parent_id,
                        source__provider="outlook", current_version=citation["outlook_version"]).exists()):
                return False
        if citation.get("record_excerpt"):
            from .chat_scope import contains_source
            if not contains_source(user, citation["record_excerpt"], doc):
                return False
        if citation.get('document_digest') and doc.citation_digest != citation['document_digest']:
            return False
        outline = None
        if citation.get('archive_sources'):
            from .archive_tools import current
            for ref in citation['archive_sources']:
                key = ('archive', doc.pk, repr(ref))
                if key not in cache:
                    cache[key] = current(doc, ref, user=user)
                if not cache[key]:
                    return False
        if citation.get('page_sources'):
            from .document_outline import document_index, passage_current
            if not _outline_visible(doc, user, citation):
                return False
            outline = document_index(doc)
            if any(not passage_current(doc, source, index=outline) for source in citation['page_sources']):
                return False
        if 'value_cards' in citation:
            from .value_cards import grounded_card_current
            cards = citation['value_cards']
            if not isinstance(cards, list) or len(cards) > 8:
                return False
            rows = get_chunks(doc.kb.slug, doc.original_name, document_id=doc.pk)
            for card in cards:
                if not isinstance(card, dict):
                    return False
                if card.get('outline_source'):
                    ref = card['outline_source']
                    if (not outline or not any(all(s.get(k) == ref.get(k) for k in ('revision', 'unit', 'page'))
                                               for s in citation['page_sources'])):
                        return False
                    text = outline['units'][ref['unit']]['text']
                    if not grounded_card_current(card, {'kind': 'text', 'text': text, 'doc_id': str(doc.pk),
                            'outline_source': ref, 'document_digest': doc.citation_digest, 'chunk_digest': digest(text)}):
                        return False
                    continue
                row = next((row for row in rows if row.get('chunk_id') == card.get('chunk_id')), None)
                if row is None or not grounded_card_current(card, {'kind': 'text', 'doc_id': str(doc.pk),
                    'chunk_id': row['chunk_id'], 'document_digest': doc.citation_digest,
                    'chunk_digest': digest(row['text']), 'text': row['text']}):
                    return False
        image_snapshots=citation.get('image_snapshots',[])
        if not isinstance(image_snapshots,list) or any(not isinstance(ev,dict) or ev.get('doc_id')!=str(doc.pk)
                or not _image_matches(ev, user, doc) for ev in image_snapshots):return False
        if citation.get('chunks') or citation.get('selected_chunk_ids'):
            key = ('chunk_ids', doc.pk)
            if key not in cache:
                cache[key] = {row['chunk_id'] for row in get_chunks(doc.kb.slug, doc.original_name, document_id=doc.pk)}
            live_ids = cache[key].copy()
            live_ids.update(ev['chunk_id'] for ev in image_snapshots if ev.get('chunk_id'))
            if (any(chunk.get('chunk_id') not in live_ids for chunk in citation.get('chunks',[]))
                    or any(cid not in live_ids for cid in citation.get('selected_chunk_ids',[]))):
                return False
    # A plain digest comparison does no I/O after the metadata query. Other
    # citations can spend time reading files or executing structured queries.
    plain = {'kind', 'doc_id', 'document_digest', 'source', 'kb_slug'}
    return not ids or all(c.keys() <= plain for c in citations) or documents_readable(ids, user.pk)


def verified_table_export(answer, filename='verified.csv'):
    """Fixed CSV writer from the exact table that was verified; never model code."""
    import re
    tables = []
    current = []
    for line in answer.splitlines() + ['']:
        if line.strip().startswith('|') and line.strip().endswith('|'):
            current.append([cell.strip().replace(r'\|', '|') for cell in re.split(r'(?<!\\)\|', line.strip()[1:-1])])
        else:
            if len(current) >= 3 and all(re.fullmatch(r':?-{3,}:?', cell) for cell in current[1]):
                rows = [current[0]] + current[2:]
                if all(len(row) == len(rows[0]) for row in rows):
                    tables.append(rows)
            current = []
    if len(tables) != 1:
        return None
    # Avoid spreadsheet formula execution on opening the generated CSV.
    rows = [["'" + cell if cell.lstrip().startswith(('=', '+', '-', '@')) else cell for cell in row] for row in tables[0]]
    filename = re.sub(r'[^\w.-]', '_', filename.rsplit('/', 1)[-1])[:80]
    filename = (filename.rsplit('.', 1)[0] or 'verified') + '.csv'
    return {'filename': filename, 'code': 'import csv\nwith open(' + repr(filename) + ', "w", encoding="utf-8-sig", newline="") as output:\n    csv.writer(output).writerows(' + repr(rows) + ')\n'}
