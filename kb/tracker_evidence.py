"""Resolve saved tracker evidence for readers, including citations from older registrations."""
from urllib.parse import urlencode

from django.urls import reverse

from .document_outline import source_query


def registered_sources(records, user):
    from . import access
    from .models import Document
    from .tracker_sheets import permitted_docs
    from uuid import UUID
    docs, tables, libraries = set(), set(), set()
    for row in records:
        for saved in (row.field_sources, row.proposed_sources):
            for entries in (saved or {}).values():
                for ref in entries or []:
                    if not isinstance(ref, dict) or not ref.get("reference"):
                        continue
                    try:
                        if ref.get("kind") == "tracker":
                            tables.add(UUID(ref["library"]))
                        elif ref.get("kind") == "library":
                            libraries.add(UUID(ref["library"]))
                        else:
                            docs.add(UUID(ref["doc_id"]))
                    except (KeyError, TypeError, ValueError, AttributeError):
                        continue
    allowed = {}
    if docs:
        qs = permitted_docs(Document.objects.filter(access.kb_q(user, "kb__"), pk__in=docs))
        allowed.update((str(pk), (name, reverse("kb:document_html", args=[pk])))
                       for pk, name in qs.values_list("pk", "original_name"))
    if tables:
        allowed.update((str(pk), (name, reverse("kb:kb_analysis", args=[slug])))
                       for pk, name, slug in access.accessible_kbs(user).filter(pk__in=tables, tracker__enabled=True)
                       .values_list("pk", "name", "slug"))
    if libraries:
        allowed.update((("library",str(pk)), (name,reverse("kb:manage_detail", args=[slug])))
                       for pk,name,slug in access.accessible_kbs(user).filter(pk__in=libraries).values_list("pk","name","slug"))
    return allowed


def field_links(saved, members, labels, registered=None):
    """Resolve references through the row's visible members; stored data never supplies a URL."""
    result = {}
    for label in labels:
        links = []
        for ref in (saved or {}).get(label) or []:
            if not isinstance(ref, dict):
                continue
            if ref.get("reference"):
                identifier = (("library",ref.get("library")) if ref.get("kind") == "library" else
                              ref.get("library") or ref.get("doc_id"))
                source = (registered or {}).get(identifier)
                if source:
                    name, url = source
                    page = ref.get("page") if ref.get("kind") in ("pdf_page","passage") else None
                    quote = str(ref.get("quote") or "")[:420]
                    if ref.get("kind")=="passage" and type(ref.get("unit")) is int and ref.get("revision"):
                        url = reverse("kb:document_html",args=[ref["doc_id"]]) + "?" + source_query(ref)
                    elif type(page) is int and page > 0:
                        url = reverse("kb:document_page", args=[ref["doc_id"], page - 1])
                    elif quote and ref.get("kind")=="passage":
                        url += "?" + urlencode({"h":quote})
                    links.append({"name":name, "url":url, "page":page, "quote":quote})
                continue
            doc = members.get(ref.get("doc_id"))
            if doc is None or type(ref.get("unit")) is not int or not ref.get("revision"):
                continue
            links.append({"name": doc.original_name, "page": ref.get("page"), "quote": ref.get("quote", ""),
                          "url": reverse("kb:document_html", args=[doc.pk]) + "?" + source_query(ref)})
        if links:
            result[label] = links
    return result
