import logging
from typing import Optional, Tuple

import requests
from django.conf import settings
from django.utils import timezone


from .models import NewsletterAudience


logger = logging.getLogger(__name__)


def brevo_newsletter_enabled() -> bool:
    return bool(getattr(settings, "BREVO_ENABLED", False))


def brevo_newsletter_configured(audience) -> bool:
    return bool(
        brevo_newsletter_enabled()
        and str(getattr(settings, "BREVO_API_KEY", "") or "").strip()
        and newsletter_list_id_for_audience(audience) is not None
    )


def newsletter_list_id_for_audience(audience):
    print_list = getattr(settings, "BREVO_NEWSLETTER_LIST_ID", None)
    if audience == NewsletterAudience.ART_PRINTS:
        return print_list or None
    if audience == NewsletterAudience.REAL_ESTATE:
        tips_list = getattr(settings, "BREVO_REAL_ESTATE_LIST_ID", None)
        # A misconfigured shared ID must not subscribe property leads to print offers.
        return tips_list if tips_list and tips_list != print_list else None
    return None


def brevo_timeout() -> tuple[float, float]:
    connect_timeout = float(getattr(settings, "BREVO_CONNECT_TIMEOUT_SECONDS", 3) or 3)
    read_timeout = float(getattr(settings, "BREVO_READ_TIMEOUT_SECONDS", 8) or 8)
    return connect_timeout, read_timeout


def _response_text(response) -> str:
    try:
        return str(response.text or "")
    except Exception:
        return ""


def _response_json(response):
    try:
        return response.json()
    except Exception:
        return {}


def _is_duplicate_contact_response(response) -> bool:
    if getattr(response, "status_code", None) not in {400, 409}:
        return False

    payload = _response_json(response)
    error_code = str(payload.get("code") or "").strip().lower()
    return error_code in {"duplicate_parameter", "duplicate_request"}


def sync_subscriber_to_brevo(subscriber, *, allow_disabled: bool = True) -> Tuple[bool, str]:
    if not brevo_newsletter_enabled():
        if allow_disabled:
            subscriber.brevo_sync_status = "disabled"
            subscriber.brevo_sync_error = ""
            subscriber.save(update_fields=["brevo_sync_status", "brevo_sync_error"])
            return False, "disabled"
        raise RuntimeError("Brevo newsletter sync is disabled.")

    api_key = str(getattr(settings, "BREVO_API_KEY", "") or "").strip()
    list_id = newsletter_list_id_for_audience(subscriber.audience)
    if not api_key or list_id in {None, ""}:
        if allow_disabled:
            subscriber.brevo_sync_status = "disabled"
            subscriber.brevo_sync_error = "Brevo configuration is incomplete."
            subscriber.save(update_fields=["brevo_sync_status", "brevo_sync_error"])
            return False, "disabled"
        raise RuntimeError("Brevo newsletter configuration is incomplete.")

    payload = {
        "email": subscriber.email,
        "listIds": [int(list_id)],
        "updateEnabled": True,
        "attributes": {
            "EMAIL": subscriber.email,
            "source": subscriber.source or "unknown",
        },
    }
    if subscriber.first_name:
        payload["attributes"]["FIRSTNAME"] = subscriber.first_name

    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "api-key": api_key,
    }
    try:
        response = requests.post(
            "https://api.brevo.com/v3/contacts",
            headers=headers,
            json=payload,
            timeout=brevo_timeout(),
        )
        if _is_duplicate_contact_response(response):
            # A global Brevo contact is not proof of membership in this audience.
            membership = requests.post(
                f"https://api.brevo.com/v3/contacts/lists/{int(list_id)}/contacts/add",
                headers=headers,
                json={"emails": [subscriber.email]},
                timeout=brevo_timeout(),
            )
            membership.raise_for_status()
            result = _response_json(membership)
            contacts = result.get("contacts") or result
            if subscriber.email not in (contacts.get("success") or []):
                raise RuntimeError("Brevo did not confirm the intended list membership.")
        else:
            response.raise_for_status()
    except Exception as exc:
        logger.exception("Brevo newsletter sync failed for subscriber=%s", subscriber.email)
        subscriber.brevo_sync_status = "failed"
        subscriber.brevo_sync_error = f"{exc.__class__.__name__}: {exc}"
        subscriber.save(update_fields=["brevo_sync_status", "brevo_sync_error"])
        return False, "failed"

    subscriber.brevo_synced_at = timezone.now()
    subscriber.brevo_sync_status = "synced"
    subscriber.brevo_sync_error = ""
    subscriber.save(update_fields=["brevo_synced_at", "brevo_sync_status", "brevo_sync_error"])
    return True, "synced"
