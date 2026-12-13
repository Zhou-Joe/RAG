from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"

    def ready(self):
        from django.db.models.signals import post_delete
        from .models import PersonalTeamsConnection
        from .teams_personal import revoke_session

        post_delete.connect(revoke_session, sender=PersonalTeamsConnection)
