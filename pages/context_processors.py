from django.conf import settings
from django.utils.encoding import iri_to_uri

from .seo import DEFAULT_DESCRIPTION, DEFAULT_TITLE, STATIC_PAGE_SEO


def seo(request):
    """Canonical URL plus default title/description for every template.

    Values a view puts in its own context (meta_title, meta_description, ...)
    win over these, because view context is layered on top of context
    processor output.
    """
    domain = getattr(settings, "SITEMAP_DOMAIN", "xpreading.com")
    site_url = f"https://{domain}"
    match = getattr(request, "resolver_match", None)
    title, description = STATIC_PAGE_SEO.get(
        match.url_name if match else None, (DEFAULT_TITLE, DEFAULT_DESCRIPTION)
    )
    return {
        "site_url": site_url,
        # Query strings (?page=, ?next=) are dropped on purpose.
        "canonical_url": site_url + iri_to_uri(request.path),
        "meta_title": title,
        "meta_description": description,
    }
