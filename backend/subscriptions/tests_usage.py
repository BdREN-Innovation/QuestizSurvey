"""Survey usage for bdren.ai: the daily report, the hourly task and the snapshot endpoint."""

import json
from datetime import date, datetime, time, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import responses
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ExternalIdentity
from surveys.models import AIUse, Page, Question, Survey, SurveyResponse

from . import usage_report
from .tasks import report_usage_to_bdren
from .tests_bdren import API, BDREN_SETTINGS, ISSUER

User = get_user_model()

DAILY_URL = f"{API}/api/v1/usage/daily/"
SUMMARY_PATH = "/api/billing/bdren/usage-summary/"
DHAKA = ZoneInfo("Asia/Dhaka")
DAY = date(2026, 12, 6)


def at(day, hour):
    return datetime.combine(day, time(hour), tzinfo=DHAKA)


def stored(members):
    return {"day": "x", "members_stored": len(members), "unknown_members": []}


@override_settings(**BDREN_SETTINGS, BDREN_USAGE_TIMEZONE="Asia/Dhaka")
class UsageReportTests(TestCase):
    def setUp(self):
        self.owner = self.member("owner", "sub-owner")
        self.other = self.member("other", "sub-other")
        self.local = User.objects.create_user(username="local", email="local@example.com", password="TestPass123!")

    def member(self, name, subject):
        user = User.objects.create_user(username=name, email=f"{name}@example.com", password="TestPass123!")
        ExternalIdentity.objects.create(
            user=user, issuer=ISSUER, subject=subject, linked_via=ExternalIdentity.LinkedVia.SIGNUP
        )
        return user

    def survey(self, user, when, status=Survey.Status.ACTIVE, title="Course feedback"):
        survey = Survey.objects.create(user=user, title=title, status=status)
        Survey.objects.filter(pk=survey.pk).update(created_at=when)
        return survey

    def answer(self, survey, started, completed=None):
        response = SurveyResponse.objects.create(
            survey=survey,
            status=SurveyResponse.Status.COMPLETED if completed else SurveyResponse.Status.IN_PROGRESS,
            completed_at=completed,
        )
        SurveyResponse.objects.filter(pk=response.pk).update(started_at=started)
        return response

    def ai(self, user, task, when):
        use = AIUse.objects.create(user=user, task_type=task)
        AIUse.objects.filter(pk=use.pk).update(created_at=when)

    def tasks_of(self, members, subject):
        member = next(m for m in members if m["zitadel_subject"] == subject)
        return {t["task_type"]: t["requests"] for t in member["tasks"]}

    # ------------------------------------------------------------ daily counts

    def test_a_day_counts_surveys_responses_and_ai_per_owner(self):
        survey = self.survey(self.owner, at(DAY, 9))
        self.answer(survey, at(DAY, 10), at(DAY, 10))
        self.answer(survey, at(DAY, 11))
        self.ai(self.owner, AIUse.Task.QUESTION, at(DAY, 12))
        self.ai(self.owner, AIUse.Task.CHAT, at(DAY, 12))
        self.ai(self.owner, AIUse.Task.CHAT, at(DAY, 13))

        members = usage_report.day_members(DAY)
        self.assertEqual(
            self.tasks_of(members, "sub-owner"),
            {"survey_created": 1, "response_started": 2, "response_submitted": 1, "ai_question": 1, "ai_chat": 2},
        )
        self.assertTrue(all(t["credits"] == 0 for t in members[0]["tasks"]))

    def test_days_follow_dhaka_time_not_utc(self):
        # 23:30 Dhaka on the 6th is 17:30 UTC on the 6th; 00:30 Dhaka on the 7th is 18:30 UTC on the 6th.
        self.survey(self.owner, at(DAY, 23).replace(minute=30))
        self.survey(self.owner, at(DAY + timedelta(days=1), 0).replace(minute=30))
        self.assertEqual(self.tasks_of(usage_report.day_members(DAY), "sub-owner"), {"survey_created": 1})

    def test_responses_count_for_the_survey_owner_and_unlinked_owners_are_left_out(self):
        survey = self.survey(self.other, at(DAY - timedelta(days=3), 9))
        self.answer(survey, at(DAY, 8), at(DAY, 9))
        local_survey = self.survey(self.local, at(DAY, 9))
        self.answer(local_survey, at(DAY, 10), at(DAY, 10))

        members = usage_report.day_members(DAY)
        self.assertEqual([m["zitadel_subject"] for m in members], ["sub-other"])
        self.assertEqual(self.tasks_of(members, "sub-other"), {"response_started": 1, "response_submitted": 1})
        self.assertEqual(members[0]["issuer"], ISSUER)

    def test_a_quiet_day_sends_nothing(self):
        self.assertEqual(usage_report.day_members(DAY), [])

    # ------------------------------------------------------------ sending

    @responses.activate
    def test_report_day_posts_with_the_product_key_in_batches(self):
        for i in range(3):
            self.survey(self.member(f"m{i}", f"sub-{i}"), at(DAY, 9))
        responses.add_callback(
            responses.POST, DAILY_URL,
            callback=lambda r: (200, {}, json.dumps(stored(json.loads(r.body)["members"]))),
        )
        with self.settings(BDREN_PRODUCT_API_KEY="bdren_prod_questiz_test"):
            usage_report.MAX_MEMBERS_PER_REQUEST, old = 2, usage_report.MAX_MEMBERS_PER_REQUEST
            try:
                result = usage_report.report_day(DAY)
            finally:
                usage_report.MAX_MEMBERS_PER_REQUEST = old

        self.assertEqual(result, {"day": "2026-12-06", "members": 3, "stored": 3, "unknown": 0})
        self.assertEqual(len(responses.calls), 2)
        first = responses.calls[0].request
        self.assertEqual(first.headers["X-Product-Api-Key"], "bdren_prod_questiz_test")
        self.assertEqual(json.loads(first.body)["day"], "2026-12-06")

    @responses.activate
    def test_the_task_sends_yesterday_and_today_and_survives_a_refusal(self):
        today = timezone.now().astimezone(DHAKA).date()
        self.survey(self.owner, at(today - timedelta(days=1), 12))
        self.survey(self.owner, at(today, 0).replace(minute=1))
        responses.add(responses.POST, DAILY_URL, json={"members_stored": 0, "unknown_members": []}, status=200)
        responses.add(responses.POST, DAILY_URL, status=400, json={"error": "invalid_request"})

        result = report_usage_to_bdren()

        self.assertFalse(result["skipped"])
        self.assertEqual([d["day"] for d in result["days"]], [(today - timedelta(days=1)).isoformat(), today.isoformat()])
        self.assertTrue(result["days"][1]["failed"])

    @override_settings(BILLING_MODE="local")
    def test_the_task_does_nothing_outside_bdren_mode(self):
        self.assertEqual(report_usage_to_bdren(), {"skipped": True})

    # ------------------------------------------------------------ snapshot

    def test_snapshot_needs_the_product_key(self):
        self.assertEqual(self.client.get(SUMMARY_PATH).status_code, 403)
        self.assertEqual(self.client.get(SUMMARY_PATH, HTTP_X_PRODUCT_KEY="wrong").status_code, 403)
        with self.settings(BILLING_MODE="local"):
            self.assertEqual(
                self.client.get(SUMMARY_PATH, HTTP_X_PRODUCT_KEY="bdren_prod_questiz_test").status_code, 404
            )

    def test_snapshot_lists_states_per_owner_and_the_most_answered_surveys(self):
        busy = self.survey(self.owner, at(DAY, 9), title="Exit survey")
        self.survey(self.owner, at(DAY, 9), status=Survey.Status.DRAFT)
        quiet = self.survey(self.other, at(DAY, 9), status=Survey.Status.CLOSED, title="Old poll")
        for _ in range(3):
            self.answer(busy, at(DAY, 10), at(DAY, 10))
        self.answer(busy, at(DAY, 10))
        self.answer(quiet, at(DAY, 10), at(DAY, 10))
        self.answer(self.survey(self.local, at(DAY, 9)), at(DAY, 10), at(DAY, 10))

        response = self.client.get(SUMMARY_PATH, HTTP_X_PRODUCT_KEY="bdren_prod_questiz_test")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        owners = {m["zitadel_subject"]: m for m in body["members"]}
        self.assertEqual(set(owners), {"sub-owner", "sub-other"})
        self.assertEqual(owners["sub-owner"]["surveys"], {"active": 1, "draft": 1})
        self.assertEqual(owners["sub-owner"]["responses"], 3)
        self.assertEqual(owners["sub-other"]["surveys"], {"closed": 1})
        self.assertEqual([(s["title"], s["responses"]) for s in body["top_surveys"]], [("Exit survey", 3), ("Old poll", 1)])
        self.assertEqual(body["statuses"], ["draft", "active", "paused", "closed"])


@override_settings(**BDREN_SETTINGS)
class AIUseRecordingTests(TestCase):
    def test_improving_a_question_is_recorded_for_the_owner(self):
        user = User.objects.create_user(username="o", email="o@example.com", password="TestPass123!")
        survey = Survey.objects.create(user=user, title="S")
        page = Page.objects.create(survey=survey, order=1)
        question = Question.objects.create(page=page, question_type="short_text", text="How was it", order=1)
        client = APIClient()
        client.force_authenticate(user)
        with mock.patch("surveys.views.question_views.AIService.improve_question", return_value="How was it?"):
            response = client.post(
                f"/api/surveys/{survey.pk}/pages/{page.pk}/questions/{question.pk}/improve/", {}, format="json"
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(list(AIUse.objects.values_list("user_id", "task_type")), [(user.pk, "ai_question")])
