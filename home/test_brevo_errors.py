from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from .brevo import _is_duplicate_contact_response, sync_subscriber_to_brevo
from .models import NewsletterSubscriber


class BrevoDuplicateBoundaryTests(TestCase):
    def test_only_documented_duplicate_codes_are_accepted(self):
        for status in (400, 409):
            for code in ("duplicate_parameter", "duplicate_request"):
                response = Mock(status_code=status)
                response.json.return_value = {"code": code}
                self.assertTrue(_is_duplicate_contact_response(response))
            response.json.return_value = {
                "code": "invalid_parameter", "message": "Duplicate list already exists"
            }
            self.assertFalse(_is_duplicate_contact_response(response))

    @override_settings(BREVO_ENABLED=True, BREVO_API_KEY="test", BREVO_NEWSLETTER_LIST_ID=7)
    @patch("home.brevo.requests.post")
    def test_generic_duplicate_error_is_persisted_as_failure(self, post):
        response = Mock(status_code=400)
        response.json.return_value = {"code": "invalid_parameter", "message": "duplicate list"}
        response.raise_for_status.side_effect = RuntimeError("invalid list")
        post.return_value = response
        subscriber = NewsletterSubscriber.objects.create(email="test@example.com")
        self.assertEqual(sync_subscriber_to_brevo(subscriber), (False, "failed"))
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.brevo_sync_status, "failed")
        self.assertIsNone(subscriber.brevo_synced_at)
