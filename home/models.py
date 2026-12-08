from django.db import models

class Testimonial(models.Model):
    """
    Model to represent a client testimonial.
    """
    name = models.CharField(max_length=100)
    text = models.TextField()
    rating = models.PositiveIntegerField(default=5)

    def __str__(self):
        return f"Testimonial by {self.name}"


class NewsletterAudience(models.TextChoices):
    ART_PRINTS = "art_prints", "Art prints"
    REAL_ESTATE = "real_estate", "Real estate tips"


def newsletter_audience_for_source(source):
    if str(source or "").strip().lower().startswith("real_estate"):
        return NewsletterAudience.REAL_ESTATE
    return NewsletterAudience.ART_PRINTS


class NewsletterSubscriber(models.Model):
    """
    Model to store emails of users who sign up for the newsletter.
    """
    email = models.EmailField()
    audience = models.CharField(max_length=16, choices=NewsletterAudience.choices, default=NewsletterAudience.ART_PRINTS)
    first_name = models.CharField(max_length=100, blank=True, default="")
    source = models.CharField(max_length=50, blank=True, default="")
    brevo_synced_at = models.DateTimeField(null=True, blank=True)
    brevo_sync_status = models.CharField(max_length=20, blank=True, default="")
    brevo_sync_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["email", "audience"], name="home_newsletter_email_audience_uniq"),
        ]

    def save(self, *args, **kwargs):
        self.email = str(self.email or "").strip().lower()
        self.first_name = str(self.first_name or "").strip()
        self.source = str(self.source or "").strip()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.email
