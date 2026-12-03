from uuid import uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from kb.access import is_global_admin
from .forms import CommentForm, PostForm
from .models import FeedbackComment, FeedbackPost


POSTS_PER_PAGE = 20
COMMENTS_PER_PAGE = 25


@login_required
@require_GET
def board(request):
    status = request.GET.get("status", "all")
    posts = FeedbackPost.objects.select_related("author").annotate(comment_count=Count("comments"))
    if status in ("open", "completed"):
        posts = posts.filter(completed_at__isnull=status == "open")
    else:
        status = "all"
    page = Paginator(posts.order_by("-pk"), POSTS_PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "feedback/board.html", {"page": page, "status": status})


@login_required
@require_http_methods(["GET", "POST"])
def create(request):
    form = PostForm(request.POST if request.method == "POST" else None,
                    initial={"kind": FeedbackPost.Kind.ISSUE})
    if request.method == "POST" and form.is_valid():
        post, created = FeedbackPost.objects.get_or_create(
            author=request.user, submission_key=form.cleaned_data["submission_key"] or uuid4(),
            defaults={field: form.cleaned_data[field] for field in ("kind", "title", "body")},
        )
        if created:
            messages.success(request, "反馈已发布。")
        return redirect("feedback:detail", pk=post.pk)
    return render(request, "feedback/create.html", {"form": form})


@login_required
@require_http_methods(["GET", "POST"])
def detail(request, pk):
    post = get_object_or_404(FeedbackPost.objects.select_related("author", "completed_by"), pk=pk)
    form = CommentForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        comment, created = FeedbackComment.objects.get_or_create(
            post=post, author=request.user, submission_key=form.cleaned_data["submission_key"] or uuid4(),
            defaults={"body": form.cleaned_data["body"]},
        )
        if created:
            messages.success(request, "评论已发表。")
        number = post.comments.filter(pk__lt=comment.pk).count() // COMMENTS_PER_PAGE + 1
        return redirect(reverse("feedback:detail", args=[pk], query={"page": number} if number > 1 else None,
                                fragment=f"comment-{comment.pk}"))
    page = Paginator(post.comments.select_related("author"), COMMENTS_PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "feedback/detail.html", {"post": post, "form": form, "page": page,
                                                   "can_complete": is_global_admin(request.user)})


@login_required
@require_POST
def complete(request, pk):
    if not is_global_admin(request.user):
        raise PermissionDenied
    post = get_object_or_404(FeedbackPost, pk=pk)
    changed = FeedbackPost.objects.filter(pk=post.pk, completed_at__isnull=True).update(
        completed_at=timezone.now(), completed_by=request.user)
    if changed:
        messages.success(request, "已将反馈标记为完成。")
    return redirect("feedback:detail", pk=post.pk)
