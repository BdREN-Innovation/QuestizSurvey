from django.apps import AppConfig
from django.core.checks import Tags, Warning, register


class SubscriptionsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "subscriptions"

    def ready(self):
        register(bdren_billing_check, Tags.compatibility, deploy=False)


def bdren_billing_check(app_configs, **kwargs):
    from . import bdren

    if not bdren.is_bdren_mode() or bdren.is_connected():
        return []
    return [
        Warning(
            "In-app payments are off (BILLING_MODE=bdren) but bdren.ai is not connected, "
            "so every user gets the Free plan's limits.",
            hint="Set " + ", ".join(bdren.missing_settings())
            + ", or set BILLING_MODE=local to sell plans in Questiz again.",
            id="subscriptions.W001",
        )
    ]
