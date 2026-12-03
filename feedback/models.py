from uuid import uuid4

from django.conf import settings
from django.db import models


class FeedbackPost(models.Model):
    class Kind(models.TextChoices):
        ISSUE = "issue", "问题反馈"
        SUGGESTION = "suggestion", "改进建议"
        REQUEST = "request", "新需求"

    kind = models.CharField("类型", max_length=12, choices=Kind)
    title = models.CharField("标题", max_length=160)
    body = models.TextField("详细说明", max_length=5000)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name="+")
    submission_key = models.UUIDField(default=uuid4, editable=False)

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(fields=["author", "submission_key"], name="feedback_post_submission")
        ]

    def __str__(self):
        return self.title


class FeedbackComment(models.Model):
    post = models.ForeignKey(FeedbackPost, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    body = models.TextField("评论内容", max_length=3000)
    created_at = models.DateTimeField(auto_now_add=True)
    submission_key = models.UUIDField(default=uuid4, editable=False)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["post", "author", "submission_key"], name="feedback_comment_submission")
        ]
