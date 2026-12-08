from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .models import NewsletterAudience, NewsletterSubscriber


PREVIEW_ORIGIN = "https://openeire-next-pr-240.onrender.com"
LIVE_ORIGIN = "https://openeire.ie"


@override_settings(
    CORS_ALLOWED_ORIGINS=[LIVE_ORIGIN],
    NEWSLETTER_PREVIEW_ORIGIN=PREVIEW_ORIGIN,
)
class NewsletterPreviewPreflightTests(SimpleTestCase):
    def preflight(self, url="newsletter_signup", origin=PREVIEW_ORIGIN, method="POST"):
        return self.client.options(
            reverse(url),
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD=method,
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type",
        )

    def test_exact_preview_origin_can_preflight_newsletter_post(self):
        response = self.preflight()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Access-Control-Allow-Origin"], PREVIEW_ORIGIN)
        self.assertIn("content-type", response.headers["Access-Control-Allow-Headers"])

    def test_other_preview_origins_are_not_allowed(self):
        self.assertNotIn(
            "Access-Control-Allow-Origin",
            self.preflight(origin="https://openeire-next-pr-241.onrender.com").headers,
        )

    def test_preview_origin_cannot_preflight_other_endpoints_or_methods(self):
        self.assertNotIn("Access-Control-Allow-Origin", self.preflight(url="contact_form").headers)
        self.assertNotIn("Access-Control-Allow-Origin", self.preflight(method="PUT").headers)

    def test_live_origin_retains_access_to_the_contact_form(self):
        response = self.preflight(url="contact_form", origin=LIVE_ORIGIN)
        self.assertEqual(response.headers["Access-Control-Allow-Origin"], LIVE_ORIGIN)

    @override_settings(NEWSLETTER_PREVIEW_ORIGIN="")
    def test_preview_is_not_allowed_when_setting_is_empty(self):
        self.assertNotIn("Access-Control-Allow-Origin", self.preflight().headers)


@override_settings(
    CORS_ALLOWED_ORIGINS=[LIVE_ORIGIN],
    NEWSLETTER_PREVIEW_ORIGIN=PREVIEW_ORIGIN,
    BREVO_ENABLED=False,
)
class NewsletterPreviewPostTests(TestCase):
    def test_signup_response_allows_preview_and_retains_property_audience(self):
        response = self.client.post(
            reverse("newsletter_signup"),
            data={"email": "preview-test@example.com", "source": "real_estate_tips"},
            content_type="application/json",
            HTTP_ORIGIN=PREVIEW_ORIGIN,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers["Access-Control-Allow-Origin"], PREVIEW_ORIGIN)
        subscriber = NewsletterSubscriber.objects.get(email="preview-test@example.com")
        self.assertEqual(subscriber.audience, NewsletterAudience.REAL_ESTATE)
