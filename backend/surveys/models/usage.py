from django.conf import settings
from django.db import models


class AIUse(models.Model):
    """One AI action a survey owner asked for, counted in the daily usage report to bdren.ai."""

    class Task(models.TextChoices):
        QUESTION = "ai_question", "Question improved"
        REPORT = "ai_report", "Report or insight"
        CHAT = "ai_chat", "Chat message"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="ai_uses",
    )
    task_type = models.CharField(max_length=20, choices=Task.choices)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return f"{self.user_id} · {self.task_type}"
