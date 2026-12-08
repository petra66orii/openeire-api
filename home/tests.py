from django.conf import settings
from django.core.cache import caches
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from io import StringIO
from unittest.mock import Mock, patch

from .models import NewsletterAudience, NewsletterSubscriber


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="noreply@example.com",
)
class PublicLeadCaptureThrottleTests(TestCase):
    def setUp(self):
        caches[getattr(settings, "THROTTLE_CACHE_ALIAS", "throttle")].clear()
        self.contact_url = reverse("contact_form")
        self.newsletter_url = reverse("newsletter_signup")

    def test_contact_form_allows_normal_submission(self):
        response = self.client.post(
            self.contact_url,
            data={
                "name": "Launch Tester",
                "email": "launchtester@example.com",
                "subject": "Hello",
                "message": "Checking the contact form before launch.",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"message": "Email sent successfully"})
        self.assertEqual(len(mail.outbox), 1)

    def test_contact_form_accepts_real_estate_subject_without_changing_workflow(self):
        response = self.client.post(
            self.contact_url,
            data={
                "name": "Property Owner",
                "email": "owner@example.com",
                "subject": "Real Estate",
                "message": "I have a quick property-media question.",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"message": "Email sent successfully"})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Contact Form: Real Estate")
        self.assertIn("Subject: Real Estate", mail.outbox[0].body)
        self.assertIn("I have a quick property-media question.", mail.outbox[0].body)

    def test_contact_form_throttles(self):
        for _ in range(5):
            response = self.client.post(
                self.contact_url,
                data={
                    "name": "Throttle Tester",
                    "email": "throttle@example.com",
                    "subject": "Rate limit",
                    "message": "Trying repeated contact submissions.",
                },
            )
            self.assertEqual(response.status_code, 200)

        blocked = self.client.post(
            self.contact_url,
            data={
                "name": "Throttle Tester",
                "email": "throttle@example.com",
                "subject": "Rate limit",
                "message": "Trying repeated contact submissions.",
            },
        )

        self.assertEqual(blocked.status_code, 429)

    def test_newsletter_signup_throttles(self):
        for idx in range(10):
            response = self.client.post(
                self.newsletter_url,
                data={"email": f"newsletter{idx}@example.com"},
            )
            self.assertEqual(response.status_code, 201)

        blocked = self.client.post(
            self.newsletter_url,
            data={"email": "newsletter-final@example.com"},
        )

        self.assertEqual(blocked.status_code, 429)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="noreply@example.com",
    BREVO_ENABLED=False,
)
class NewsletterBrevoSyncTests(TestCase):
    def setUp(self):
        caches[getattr(settings, "THROTTLE_CACHE_ALIAS", "throttle")].clear()
        self.newsletter_url = reverse("newsletter_signup")

    def test_newsletter_signup_succeeds_when_brevo_disabled(self):
        response = self.client.post(
            self.newsletter_url,
            data={"email": "launch@example.com", "source": "footer"},
        )

        self.assertEqual(response.status_code, 201)
        subscriber = NewsletterSubscriber.objects.get(email="launch@example.com")
        self.assertEqual(subscriber.brevo_sync_status, "disabled")

    @override_settings(BREVO_ENABLED=True, BREVO_API_KEY="brevo-key", BREVO_NEWSLETTER_LIST_ID=7)
    @patch("home.brevo.requests.post")
    def test_newsletter_signup_still_succeeds_when_brevo_api_fails(self, mock_post):
        mock_post.side_effect = RuntimeError("brevo offline")

        response = self.client.post(
            self.newsletter_url,
            data={"email": "syncfail@example.com", "source": "footer"},
        )

        self.assertEqual(response.status_code, 201)
        subscriber = NewsletterSubscriber.objects.get(email="syncfail@example.com")
        self.assertEqual(subscriber.brevo_sync_status, "failed")
        self.assertIn("brevo offline", subscriber.brevo_sync_error)

    def test_duplicate_newsletter_subscriber_does_not_crash(self):
        NewsletterSubscriber.objects.create(email="repeat@example.com")

        response = self.client.post(
            self.newsletter_url,
            data={"email": "repeat@example.com", "source": "newsletter_modal"},
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(NewsletterSubscriber.objects.filter(email="repeat@example.com").count(), 1)

    @override_settings(BREVO_ENABLED=True, BREVO_API_KEY="brevo-key", BREVO_NEWSLETTER_LIST_ID=7)
    @patch("home.brevo.requests.post")
    def test_newsletter_backfill_syncs_unsynced_subscriber(self, mock_post):
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response
        NewsletterSubscriber.objects.create(email="backfill@example.com", brevo_sync_status="")
        stdout = StringIO()

        call_command("sync_newsletter_subscribers_to_brevo", stdout=stdout)

        subscriber = NewsletterSubscriber.objects.get(email="backfill@example.com")
        self.assertEqual(subscriber.brevo_sync_status, "synced")
        self.assertIsNotNone(subscriber.brevo_synced_at)

    @override_settings(BREVO_ENABLED=True, BREVO_API_KEY="brevo-key", BREVO_NEWSLETTER_LIST_ID=7)
    @patch("home.brevo.requests.post")
    def test_newsletter_backfill_treats_duplicate_brevo_contact_as_synced(self, mock_post):
        mock_response = Mock(status_code=400)
        mock_response.json.return_value = {
            "code": "duplicate_parameter",
            "message": "Contact already exists",
        }
        mock_response.raise_for_status.side_effect = RuntimeError("should not be raised")
        membership_response = Mock(status_code=201)
        membership_response.json.return_value = {"contacts": {"success": ["existing@example.com"], "failure": []}}
        mock_post.side_effect = [mock_response, membership_response]
        NewsletterSubscriber.objects.create(email="existing@example.com", brevo_sync_status="")

        call_command("sync_newsletter_subscribers_to_brevo", stdout=StringIO())

        subscriber = NewsletterSubscriber.objects.get(email="existing@example.com")
        self.assertEqual(mock_post.call_args.args[0], "https://api.brevo.com/v3/contacts/lists/7/contacts/add")
        self.assertEqual(mock_post.call_args.kwargs["json"], {"emails": ["existing@example.com"]})
        self.assertEqual(subscriber.brevo_sync_status, "synced")
        self.assertIsNotNone(subscriber.brevo_synced_at)

    @override_settings(
        BREVO_ENABLED=True,
        BREVO_API_KEY="brevo-key",
        BREVO_NEWSLETTER_LIST_ID=7,
        BREVO_REAL_ESTATE_LIST_ID=12,
    )
    @patch("home.brevo.requests.post")
    def test_real_estate_signup_goes_to_real_estate_list(self, mock_post):
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        response = self.client.post(
            self.newsletter_url,
            data={"email": "agent@example.com", "source": "real_estate_tips"},
        )

        self.assertEqual(response.status_code, 201)
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["listIds"], [12])
        self.assertEqual(payload["attributes"]["source"], "real_estate_tips")
        subscriber = NewsletterSubscriber.objects.get(email="agent@example.com")
        self.assertEqual(subscriber.brevo_sync_status, "synced")

    @override_settings(
        BREVO_ENABLED=True,
        BREVO_API_KEY="brevo-key",
        BREVO_NEWSLETTER_LIST_ID=7,
        BREVO_REAL_ESTATE_LIST_ID=12,
    )
    @patch("home.brevo.requests.post")
    def test_art_print_signup_still_goes_to_main_list(self, mock_post):
        mock_response = Mock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        self.client.post(
            self.newsletter_url,
            data={"email": "collector@example.com", "source": "newsletter_modal"},
        )

        self.assertEqual(mock_post.call_args.kwargs["json"]["listIds"], [7])

    @override_settings(
        BREVO_ENABLED=True,
        BREVO_API_KEY="brevo-key",
        BREVO_NEWSLETTER_LIST_ID=7,
        BREVO_REAL_ESTATE_LIST_ID=None,
    )
    @patch("home.brevo.requests.post")
    def test_real_estate_signup_is_held_back_when_its_list_is_not_configured(self, mock_post):
        response = self.client.post(
            self.newsletter_url,
            data={"email": "seller@example.com", "source": "real_estate_tips"},
        )

        self.assertEqual(response.status_code, 201)
        mock_post.assert_not_called()
        subscriber = NewsletterSubscriber.objects.get(email="seller@example.com")
        self.assertEqual(subscriber.brevo_sync_status, "disabled")

    @override_settings(BREVO_ENABLED=True, BREVO_API_KEY="brevo-key", BREVO_NEWSLETTER_LIST_ID=7)
    @patch("home.brevo.requests.post")
    def test_newsletter_backfill_dry_run_does_not_sync(self, mock_post):
        NewsletterSubscriber.objects.create(email="dryrun@example.com", brevo_sync_status="")
        stdout = StringIO()

        call_command("sync_newsletter_subscribers_to_brevo", "--dry-run", stdout=stdout)

        subscriber = NewsletterSubscriber.objects.get(email="dryrun@example.com")
        self.assertEqual(subscriber.brevo_sync_status, "")
        mock_post.assert_not_called()

    @override_settings(BREVO_ENABLED=True, BREVO_API_KEY="", BREVO_NEWSLETTER_LIST_ID=None)
    @patch("home.brevo.requests.post")
    def test_newsletter_backfill_exits_cleanly_when_brevo_config_is_incomplete(self, mock_post):
        NewsletterSubscriber.objects.create(email="pending@example.com", brevo_sync_status="")
        stdout = StringIO()

        call_command("sync_newsletter_subscribers_to_brevo", stdout=stdout)

        self.assertIn("not fully configured", stdout.getvalue())
        mock_post.assert_not_called()

    @override_settings(BREVO_ENABLED=True, BREVO_API_KEY="brevo-key", BREVO_NEWSLETTER_LIST_ID=7)
    @patch("home.brevo.requests.post")
    def test_newsletter_backfill_handles_brevo_failure_without_damaging_local_subscriber(self, mock_post):
        mock_post.side_effect = RuntimeError("brevo failure")
        NewsletterSubscriber.objects.create(email="keepme@example.com", brevo_sync_status="")

        call_command("sync_newsletter_subscribers_to_brevo", stdout=StringIO())

        subscriber = NewsletterSubscriber.objects.get(email="keepme@example.com")
        self.assertEqual(subscriber.email, "keepme@example.com")
        self.assertEqual(subscriber.brevo_sync_status, "failed")

    @override_settings(
        BREVO_ENABLED=True,
        BREVO_API_KEY="brevo-key",
        BREVO_NEWSLETTER_LIST_ID=7,
        BREVO_REAL_ESTATE_LIST_ID=None,
    )
    @patch("home.brevo.requests.post")
    def test_same_email_keeps_both_audiences_independently_before_tips_list_is_set(self, mock_post):
        mock_post.return_value = Mock(status_code=204)
        for i, sources in enumerate((
            ("newsletter_modal", "real_estate_tips"),
            ("real_estate_tips", "newsletter_modal"),
        )):
            email = f"both-{i}@example.com"
            for source in sources:
                response = self.client.post(self.newsletter_url, data={"email": email, "source": source})
                self.assertEqual(response.status_code, 201)
            subscriptions = NewsletterSubscriber.objects.filter(email=email)
            self.assertEqual(subscriptions.count(), 2)
            self.assertEqual(subscriptions.get(audience=NewsletterAudience.ART_PRINTS).brevo_sync_status, "synced")
            self.assertEqual(subscriptions.get(audience=NewsletterAudience.REAL_ESTATE).brevo_sync_status, "disabled")

        self.assertEqual([call.kwargs["json"]["listIds"] for call in mock_post.call_args_list], [[7], [7]])
        mock_post.reset_mock()
        with override_settings(BREVO_REAL_ESTATE_LIST_ID=12, BREVO_NEWSLETTER_LIST_ID=None):
            pending_print = NewsletterSubscriber.objects.create(email="pending-print@example.com")
            stdout = StringIO()
            call_command("sync_newsletter_subscribers_to_brevo", "--dry-run", stdout=stdout)
            self.assertIn("both-0@example.com", stdout.getvalue())
            self.assertNotIn(pending_print.email, stdout.getvalue())
            mock_post.assert_not_called()
            call_command("sync_newsletter_subscribers_to_brevo", stdout=StringIO())

        self.assertEqual([call.kwargs["json"]["listIds"] for call in mock_post.call_args_list], [[12], [12]])
        self.assertEqual(
            NewsletterSubscriber.objects.filter(audience=NewsletterAudience.REAL_ESTATE, brevo_sync_status="synced").count(),
            2,
        )
        pending_print.refresh_from_db()
        self.assertEqual(pending_print.brevo_sync_status, "")

    @override_settings(
        BREVO_ENABLED=True,
        BREVO_API_KEY="brevo-key",
        BREVO_NEWSLETTER_LIST_ID=7,
        BREVO_REAL_ESTATE_LIST_ID=7,
    )
    @patch("home.brevo.requests.post")
    def test_tips_signup_is_not_sent_to_the_print_list_even_if_ids_match(self, mock_post):
        result = self.client.post(
            self.newsletter_url, data={"email": "tips@example.com", "source": "real_estate_tips"},
        )
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.data["brevo_sync_status"], "disabled")
        mock_post.assert_not_called()

    @override_settings(
        BREVO_ENABLED=True,
        BREVO_API_KEY="brevo-key",
        BREVO_NEWSLETTER_LIST_ID=7,
        BREVO_REAL_ESTATE_LIST_ID=12,
    )
    @patch("home.brevo.requests.post")
    def test_duplicate_contact_without_confirmed_membership_stays_pending(self, mock_post):
        duplicate = Mock(status_code=400)
        duplicate.json.return_value = {"code": "duplicate_parameter"}
        membership = Mock(status_code=201)
        membership.json.return_value = {"contacts": {"success": [], "failure": ["tips@example.com"]}}
        mock_post.side_effect = [duplicate, membership]
        result = self.client.post(
            self.newsletter_url, data={"email": "tips@example.com", "source": "real_estate_tips"},
        )
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.data["brevo_sync_status"], "failed")
        self.assertEqual(mock_post.call_args.args[0], "https://api.brevo.com/v3/contacts/lists/12/contacts/add")
