from django.apps import AppConfig


class HomeConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'home'

    def ready(self):
        from corsheaders.signals import check_request_enabled

        from .cors import allow_newsletter_preview_request

        check_request_enabled.connect(
            allow_newsletter_preview_request,
            dispatch_uid="home.newsletter_preview_cors",
        )
