from django import template

register = template.Library()


@register.filter
def get_item(dictionary, key):
    return dictionary.get(key)


@register.filter(name="percent_complete")
def percent_complete(value, arg):
    try:
        return int(value / arg * 100)
    except (TypeError, ZeroDivisionError):
        return ""


@register.filter
def absolute_url(value):
    """Make a site-relative URL ('/static/x.png') absolute for meta tags."""
    from django.conf import settings

    value = str(value or "")
    if not value or value.startswith(("http://", "https://")):
        return value
    if value.startswith("//"):
        return "https:" + value
    domain = getattr(settings, "SITEMAP_DOMAIN", "xpreading.com")
    return f"https://{domain}/{value.lstrip('/')}"
