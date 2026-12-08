import logging
from typing import Optional, Tuple

import requests
from django.conf import settings
from django.utils import timezone


logger = logging.getLogger(__name__)


def brevo_newsletter_enabled() -> bool:
    return bool(getattr(settings, "BREVO_ENABLED", False))


def brevo_newsletter_configured() -> bool:
    return bool(
        brevo_newsletter_enabled()
        and getattr(settings, "BREVO_API_KEY", "")
        and getattr(settings, "BREVO_NEWSLETTER_LIST_ID", None) is not None
    )


REAL_ESTATE_SOURCE_PREFIX = "real_estate"


def is_real_estate_source(source: Optional[str]) -> bool:
    return str(source or "").strip().lower().startswith(REAL_ESTATE_SOURCE_PREFIX)


def newsletter_list_id_for_source(source: Optional[str]):
    """Real-estate sign-ups go to their own Brevo list so agents and sellers
    never receive art-print offers. If that list isn't configured, return None
    so the subscriber is kept locally (status "disabled") and can be pushed
    later with sync_newsletter_subscribers_to_brevo, rather than landing on
    the art-print list."""
    if is_real_estate_source(source):
        return getattr(settings, "BREVO_REAL_ESTATE_LIST_ID", None)
    return getattr(settings, "BREVO_NEWSLETTER_LIST_ID", None)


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
    list_id = newsletter_list_id_for_source(subscriber.source)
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

    try:
        response = requests.post(
            "https://api.brevo.com/v3/contacts",
            headers={
                "accept": "application/json",
                "content-type": "application/json",
                "api-key": api_key,
            },
            json=payload,
            timeout=brevo_timeout(),
        )
        if _is_duplicate_contact_response(response):
            subscriber.brevo_synced_at = timezone.now()
            subscriber.brevo_sync_status = "synced"
            subscriber.brevo_sync_error = ""
            subscriber.save(
                update_fields=["brevo_synced_at", "brevo_sync_status", "brevo_sync_error"]
            )
            return True, "synced"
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
