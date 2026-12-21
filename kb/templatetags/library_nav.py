"""URL choices for the library sections, including alternate tracker landing pages."""

from django import template
from django.urls import reverse

from kb import access

register = template.Library()


@register.simple_tag(takes_context=True)
def library_navigation(context, kb, current_tab):
    can_manage = context.get("can_manage")
    if can_manage is None:
        can_manage = access.can_manage_kb(context["request"].user, kb)

    engine = kb.engine_mode
    home = reverse("kb:manage_detail", args=[kb.slug])
    documents_url = home
    if engine == "records":
        documents_url = None
    elif engine == "documents" or kb.category == "business":
        # Automatic document feeds and Digest outputs open on the tracker by default.
        documents_url += "?view=documents"

    source = context.get("source") if current_tab == "analysis" else None
    tracker_url = None
    if source and source.tracker:
        # Return to the selected table, even if it belongs to a child of this library.
        owner = source.kb
        engine = engine if owner.pk == kb.pk else owner.engine_mode
        tracker_url = reverse("kb:manage_detail" if engine else "kb:tracker", args=[owner.slug])
        if source.archived:
            tracker_url += f"?tracker_view={source.sheet.pk if source.sheet else 'archive'}"
    elif engine:
        tracker_url = home
    elif (current_tab == "tracker" or (kb.table_query and can_manage)
          or getattr(getattr(kb, "tracker", None), "enabled", False)):
        tracker_url = reverse("kb:tracker", args=[kb.slug])

    from kb.archive import supported
    archive = supported(kb)
    configured = archive and hasattr(kb, "archive_policy")
    return {"archive": archive and (can_manage or configured),
            "drawings": kb.purpose == "drawings" or configured,
            "documents": documents_url, "tracker": tracker_url, "can_manage": can_manage}
