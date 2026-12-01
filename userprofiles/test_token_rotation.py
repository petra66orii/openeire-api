from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from rest_framework_simplejwt.tokens import RefreshToken


class TokenRotationTests(TestCase):
    def test_access_lifetime_is_twenty_minutes(self):
        self.assertEqual(settings.SIMPLE_JWT["ACCESS_TOKEN_LIFETIME"], timedelta(minutes=20))

    def test_rotated_refresh_token_cannot_be_replayed(self):
        user = User.objects.create_user(username="rotation", email="rotation@example.com")
        original = str(RefreshToken.for_user(user))
        response = self.client.post(reverse("token_refresh"), {"refresh": original})
        self.assertEqual(response.status_code, 200)
        rotated = response.json()["refresh"]
        self.assertNotEqual(rotated, original)
        self.assertEqual(self.client.post(reverse("token_refresh"), {"refresh": original}).status_code, 401)
        self.assertEqual(self.client.post(reverse("token_refresh"), {"refresh": rotated}).status_code, 200)
