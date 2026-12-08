from django.conf import settings
from django.urls import reverse


def allow_newsletter_preview_request(sender, request, **kwargs):
    """Allow one temporary frontend preview to submit the public newsletter form."""
    origin = settings.NEWSLETTER_PREVIEW_ORIGIN
    if not origin.startswith("https://") or request.headers.get("Origin") != origin:
        return False

    method = (
        request.headers.get("Access-Control-Request-Method")
        if request.method == "OPTIONS"
        else request.method
    )
    return method == "POST" and request.path_info == reverse("newsletter_signup")
