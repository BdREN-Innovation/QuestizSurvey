"""Survey usage for bdren.ai: the daily report it stores, and the snapshot its platform Usage page reads.

Daily report (``POST {BDREN_API_URL}/api/v1/usage/daily/``, bdren.ai ``docs/USAGE_REPORTING.md``): per survey owner
linked to bdren.ai SSO, per calendar day in ``BDREN_USAGE_TIMEZONE``, how many surveys they created, responses their
surveys got (started and submitted) and AI actions they asked for. Counts go in ``requests``; Survey has no AI spend
meter, so ``credits`` is 0. bdren.ai replaces a member's day on every report, so a re-send never adds.

Snapshot (``usage_snapshot``): surveys per state and submitted responses per owner, plus the most answered surveys.
Both name people only by their bdren.ai identity (issuer, subject); bdren.ai maps them to institutions.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.db.models import Count, F, Q
from django.utils import timezone

from accounts.models import ExternalIdentity
from surveys.models import AIUse, Survey, SurveyResponse

logger = logging.getLogger(__name__)

MAX_MEMBERS_PER_REQUEST = 1000
TOP_SURVEYS = 50
TASK_SURVEY_CREATED = "survey_created"
TASK_RESPONSE_STARTED = "response_started"
TASK_RESPONSE_SUBMITTED = "response_submitted"


class ReportFailed(Exception):
    pass


def usage_timezone():
    return ZoneInfo(getattr(settings, "BDREN_USAGE_TIMEZONE", "Asia/Dhaka"))


def today():
    return timezone.now().astimezone(usage_timezone()).date()


def _day_bounds(day):
    start = datetime.combine(day, time.min, tzinfo=usage_timezone())
    return start, start + timedelta(days=1)


def _identities(user_ids):
    """``{user_id: (issuer, subject)}`` of these users' bdren.ai SSO identities."""
    return {
        user_id: (issuer, subject)
        for user_id, issuer, subject in ExternalIdentity.objects.filter(
            user_id__in=user_ids, issuer=settings.SSO_ISSUER
        ).values_list("user_id", "issuer", "subject")
    }


def _add(counts, rows, task_type=None):
    for row in rows:
        task = task_type or row["task_type"]
        counts.setdefault(row["owner"], {})[task] = row["n"]


def day_counts(day):
    """``{user_id: {task_type: count}}`` of what each survey owner did or received on ``day``."""
    start, end = _day_bounds(day)
    counts = {}
    _add(
        counts,
        Survey.objects.filter(created_at__gte=start, created_at__lt=end)
        .values(owner=F("user_id")).annotate(n=Count("id")).order_by(),
        TASK_SURVEY_CREATED,
    )
    _add(
        counts,
        SurveyResponse.objects.filter(started_at__gte=start, started_at__lt=end)
        .values(owner=F("survey__user_id")).annotate(n=Count("id")).order_by(),
        TASK_RESPONSE_STARTED,
    )
    _add(
        counts,
        SurveyResponse.objects.filter(
            status=SurveyResponse.Status.COMPLETED, completed_at__gte=start, completed_at__lt=end
        ).values(owner=F("survey__user_id")).annotate(n=Count("id")).order_by(),
        TASK_RESPONSE_SUBMITTED,
    )
    _add(
        counts,
        AIUse.objects.filter(created_at__gte=start, created_at__lt=end)
        .values("task_type", owner=F("user_id")).annotate(n=Count("id")).order_by(),
    )
    return counts


def day_members(day):
    """The ``members`` list of the daily report for ``day``: linked owners only, each task once."""
    counts = day_counts(day)
    identities = _identities(counts.keys())
    return [
        {
            "issuer": identities[user_id][0],
            "zitadel_subject": identities[user_id][1],
            "tasks": [
                {"task_type": task, "credits": 0, "requests": n, "pages": 0}
                for task, n in sorted(tasks.items())
            ],
        }
        for user_id, tasks in counts.items()
        if user_id in identities
    ]


def _post(day, members):
    response = requests.post(
        f"{settings.BDREN_API_URL}/api/v1/usage/daily/",
        json={"day": day.isoformat(), "members": members, "as_of": timezone.now().isoformat()},
        headers={"X-Product-Api-Key": settings.BDREN_PRODUCT_API_KEY, "Accept": "application/json"},
        timeout=settings.BDREN_HTTP_TIMEOUT,
        allow_redirects=False,
    )
    if response.status_code != 200:
        raise ReportFailed(f"bdren.ai answered HTTP {response.status_code} for {day.isoformat()}")
    return response.json()


def report_day(day):
    """Send ``day`` to bdren.ai in batches; returns ``{"day", "members", "stored", "unknown"}``."""
    members = day_members(day)
    stored = unknown = 0
    for i in range(0, len(members), MAX_MEMBERS_PER_REQUEST):
        body = _post(day, members[i:i + MAX_MEMBERS_PER_REQUEST])
        stored += int(body.get("members_stored") or 0)
        unknown += len(body.get("unknown_members") or [])
    return {"day": day.isoformat(), "members": len(members), "stored": stored, "unknown": unknown}


def usage_snapshot():
    """Surveys per state and submitted responses per linked owner, and the most answered surveys."""
    linked = ExternalIdentity.objects.filter(issuer=settings.SSO_ISSUER).values("user_id")
    surveys = Survey.objects.filter(user_id__in=linked)
    identities = _identities(surveys.values("user_id"))

    members = {}
    for row in surveys.values("user_id", "status").annotate(n=Count("id")).order_by():
        members.setdefault(row["user_id"], {"surveys": {}, "responses": 0})["surveys"][row["status"]] = row["n"]
    submitted = (
        SurveyResponse.objects.filter(survey__in=surveys, status=SurveyResponse.Status.COMPLETED)
        .values(owner=F("survey__user_id")).annotate(n=Count("id")).order_by()
    )
    for row in submitted:
        members.setdefault(row["owner"], {"surveys": {}, "responses": 0})["responses"] = row["n"]

    top = (
        surveys.annotate(submitted=Count("responses", filter=Q(responses__status=SurveyResponse.Status.COMPLETED)))
        .filter(submitted__gt=0)
        .order_by("-submitted", "-created_at")
        .values("user_id", "title", "status", "submitted", "created_at")[:TOP_SURVEYS]
    )
    def who(user_id):
        issuer, subject = identities[user_id]
        return {"issuer": issuer, "zitadel_subject": subject}

    return {
        "as_of": timezone.now().isoformat(),
        "statuses": [choice for choice, _ in Survey.Status.choices],
        "members": [{**who(user_id), **data} for user_id, data in members.items() if user_id in identities],
        "top_surveys": [
            {
                **who(row["user_id"]),
                "title": row["title"],
                "status": row["status"],
                "responses": row["submitted"],
                "created_at": row["created_at"].isoformat(),
            }
            for row in top
            if row["user_id"] in identities
        ],
    }
