import logging
from datetime import timedelta

import requests
from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from dateutil.relativedelta import relativedelta

from . import bdren, usage_report
from .bkash_service import BkashService, BkashServiceError
from .models import BkashTransaction, UserSubscription
from .services import LicenseService

logger = logging.getLogger(__name__)

REMINDER_CACHE_PREFIX = "subscriptions:bkash:renewal-reminder"


def _build_profile_url():
    base_url = (getattr(settings, "PUBLIC_APP_URL", "") or "").rstrip("/")
    if not base_url:
        return ""
    return f"{base_url}/profile"


def _send_email(subject, message, recipient_email):
    if not recipient_email:
        return

    send_mail(
        subject=subject,
        message=message,
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@mindspear.local"),
        recipient_list=[recipient_email],
        fail_silently=False,
    )


def _should_send_reminder(subscription):
    cache_key = f"{REMINDER_CACHE_PREFIX}:{subscription.id}:{subscription.current_period_end:%Y%m%d}"
    try:
        return cache.add(cache_key, 1, timeout=4 * 24 * 60 * 60)
    except Exception:  # pragma: no cover - cache failures should not break billing
        return True


@shared_task
def check_expiring_subscriptions():
    if bdren.is_bdren_mode():
        return 0  # bdren.ai sends its own renewal reminders
    now = timezone.now()
    cutoff = now + relativedelta(days=LicenseService.BKASH_REMINDER_WINDOW_DAYS)
    renew_url = _build_profile_url()

    subscriptions = UserSubscription.objects.select_related("user", "plan").filter(
        payment_provider=UserSubscription.PaymentProvider.BKASH,
        status=UserSubscription.Status.ACTIVE,
        cancel_at_period_end=False,
        current_period_end__gt=now,
        current_period_end__lte=cutoff,
    )

    sent_count = 0
    for subscription in subscriptions:
        if not _should_send_reminder(subscription):
            continue

        renewal_line = (
            f"Renew now from your MindSpear profile: {renew_url}"
            if renew_url
            else "Log in to MindSpear and renew from your profile."
        )
        _send_email(
            subject=f"Your MindSpear {subscription.plan.name} plan expires soon",
            message=(
                f"Your MindSpear {subscription.plan.name} subscription expires on "
                f"{timezone.localtime(subscription.current_period_end).strftime('%B %d, %Y %H:%M %Z')}.\n\n"
                f"{renewal_line}\n"
            ),
            recipient_email=subscription.user.email,
        )
        sent_count += 1

    return sent_count


@shared_task
def check_expired_subscriptions():
    if bdren.is_bdren_mode():
        return 0  # local subscriptions are not used while bdren.ai manages plans
    grace_cutoff = timezone.now() - relativedelta(
        days=LicenseService.BKASH_GRACE_PERIOD_DAYS
    )
    profile_url = _build_profile_url()

    subscriptions = (
        UserSubscription.objects.select_related("user", "plan")
        .filter(
            payment_provider=UserSubscription.PaymentProvider.BKASH,
            current_period_end__isnull=False,
            current_period_end__lte=grace_cutoff,
        )
        .exclude(plan__slug=LicenseService.FREE_PLAN_SLUG)
    )

    downgraded_count = 0
    for subscription in subscriptions:
        with transaction.atomic():
            locked_subscription = (
                UserSubscription.objects.select_related("user", "plan")
                .select_for_update()
                .get(pk=subscription.pk)
            )
            if (
                locked_subscription.plan.slug == LicenseService.FREE_PLAN_SLUG
                or locked_subscription.payment_provider
                != UserSubscription.PaymentProvider.BKASH
                or not locked_subscription.current_period_end
                or locked_subscription.current_period_end > grace_cutoff
            ):
                continue

            previous_plan_name = locked_subscription.plan.name
            previous_state = LicenseService.serialize_subscription_state(
                locked_subscription
            )
            LicenseService.downgrade_to_free(
                locked_subscription,
                event_metadata={"previous_state": previous_state},
            )

        _send_email(
            subject="Your MindSpear subscription has expired",
            message=(
                f"Your MindSpear {previous_plan_name} subscription was downgraded to Free after "
                f"the {LicenseService.BKASH_GRACE_PERIOD_DAYS}-day grace period ended.\n\n"
                f"{f'You can renew from your profile: {profile_url}' if profile_url else 'Log in to MindSpear to renew at any time.'}\n"
            ),
            recipient_email=subscription.user.email,
        )
        downgraded_count += 1

    return downgraded_count


@shared_task
def process_bkash_webhook_notification(
    *,
    payment_id,
    status_hint=None,
    response_data=None,
):
    BkashService.sync_transaction(
        payment_id,
        status_hint=status_hint,
        response_data=response_data or None,
    )


@shared_task
def expire_stale_bkash_transactions():
    cutoff = timezone.now() - relativedelta(hours=24)
    stale_transactions = BkashTransaction.objects.filter(
        status=BkashTransaction.Status.INITIATED,
        created_at__lte=cutoff,
    ).order_by("created_at")

    expired_count = 0
    for transaction_record in stale_transactions:
        try:
            provider_status = BkashService.query_payment(transaction_record.payment_id)
            normalized_status = BkashService._normalize_remote_status(provider_status)
            if normalized_status == BkashTransaction.Status.COMPLETED:
                BkashService.sync_transaction(
                    transaction_record.payment_id,
                    status_hint=normalized_status,
                    response_data=provider_status,
                )
                continue

            BkashService.sync_transaction(
                transaction_record.payment_id,
                status_hint=normalized_status or BkashTransaction.Status.EXPIRED,
                response_data=provider_status,
            )
        except BkashServiceError:
            BkashTransaction.objects.filter(
                pk=transaction_record.pk,
                status=BkashTransaction.Status.INITIATED,
            ).update(
                status=BkashTransaction.Status.EXPIRED,
                updated_at=timezone.now(),
            )
        expired_count += 1

    return expired_count


@shared_task
def report_usage_to_bdren():
    """Hourly: send yesterday and today to bdren.ai's daily usage report (both replace, so repeats are safe)."""
    if not (bdren.is_bdren_mode() and bdren.is_connected()):
        return {"skipped": True}
    day = usage_report.today()
    results = []
    for each in (day - timedelta(days=1), day):
        try:
            results.append(usage_report.report_day(each))
        except (requests.RequestException, usage_report.ReportFailed, ValueError) as exc:
            logger.warning("Survey usage report for %s failed: %s", each.isoformat(), exc)
            results.append({"day": each.isoformat(), "failed": True})
    return {"skipped": False, "days": results}
