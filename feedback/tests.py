from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Role, assign_departments
from .models import FeedbackComment, FeedbackPost
from .views import COMMENTS_PER_PAGE, POSTS_PER_PAGE


class FeedbackTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.author = users.create_user("casey", first_name="Casey")
        cls.reader = users.create_user("riley", first_name="Riley")
        cls.admin = users.create_user("staff-member", is_staff=True)
        assign_departments(cls.author, ["运营"], primary="运营")
        assign_departments(cls.reader, ["工程"], primary="工程", roles={"工程": Role.DEPT_ADMIN})
        cls.post = FeedbackPost.objects.create(author=cls.author, kind="request", title="新需求示例", body="需要按日期筛选。")
        cls.board = reverse("feedback:board")
        cls.create = reverse("feedback:create")
        cls.detail = reverse("feedback:detail", args=[cls.post.pk])
        cls.complete = reverse("feedback:complete", args=[cls.post.pk])

    def test_private_to_signed_in_users_and_csrf_protected(self):
        for url in (self.board, self.create, self.detail):
            response = self.client.get(url)
            self.assertRedirects(response, reverse("accounts:login") + "?next=" + url, fetch_redirect_response=False)
        self.assertEqual(self.client.post(self.complete).status_code, 302)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.admin)
        for url in (self.create, self.detail, self.complete):
            self.assertEqual(csrf.post(url, {"body": "未经提交"}).status_code, 403)
        self.assertEqual(self.client.get(self.board, follow=True).resolver_match.url_name, "login")
        self.assertFalse(FeedbackComment.objects.exists())
        self.assertIsNone(FeedbackPost.objects.get(pk=self.post.pk).completed_at)

    def test_submission_and_comments_belong_to_the_signed_in_user_and_retry_once(self):
        self.client.force_login(self.author)
        form = self.client.get(self.create).context["form"]
        key = form["submission_key"].value()
        self.assertTrue(key)
        payload = {"kind":"suggestion", "title":"更易查找的栏目", "body":"第一行\n第二行", "submission_key":key,
                   "author":self.admin.pk, "completed_by":self.admin.pk, "completed_at":"2026-12-03"}
        response = self.client.post(self.create, payload)
        post = FeedbackPost.objects.get(title=payload["title"])
        url = reverse("feedback:detail", args=[post.pk])
        self.assertRedirects(response, url)
        self.assertRedirects(self.client.post(self.create, payload), url)
        self.assertEqual(post.author, self.author)
        self.assertIsNone(post.completed_at)
        self.assertContains(self.client.get(self.board), post.title)
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(self.board), post.title)
        body = "<strong>原样显示</strong>"
        payload = {"body":body, "submission_key":uuid4(), "author":self.author.pk}
        response = self.client.post(url, payload)
        comment = post.comments.get()
        self.assertEqual(comment.author, self.reader)
        self.assertRedirects(response, f"{url}#comment-{comment.pk}")
        self.assertEqual(self.client.post(url, payload).url, response.url)
        self.assertEqual(post.comments.count(), 1)
        html = self.client.get(url)
        self.assertContains(html, "&lt;strong&gt;原样显示&lt;/strong&gt;")
        self.assertNotContains(html, body)
        self.assertContains(self.client.get(self.board), "1 条评论")

    def test_only_site_admin_can_complete_and_duplicate_actions_preserve_first_admin(self):
        for user in (self.author, self.reader):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(self.detail), "标记已完成")
            self.assertEqual(self.client.post(self.complete).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.complete).status_code, 405)
        self.assertContains(self.client.get(self.detail), "标记已完成")
        self.assertRedirects(self.client.post(self.complete), self.detail)
        post = FeedbackPost.objects.get(pk=self.post.pk)
        self.assertIsNotNone(post.completed_at)
        self.assertEqual(post.completed_by, self.admin)
        second = get_user_model().objects.create_user("second-admin", is_superuser=True)
        self.client.force_login(second)
        self.assertRedirects(self.client.post(self.complete), self.detail)
        stored = FeedbackPost.objects.get(pk=post.pk)
        self.assertEqual((stored.completed_by, stored.completed_at), (self.admin, post.completed_at))
        self.client.force_login(self.reader)
        self.assertNotContains(self.client.get(self.board, {"status":"open"}), post.title)
        self.assertContains(self.client.get(self.board, {"status":"completed"}), post.title)
        self.assertEqual(self.client.post(self.detail, {"body":"已验证"}).status_code, 302)
        self.assertEqual(post.comments.get().body, "已验证")

    def test_validation_keeps_draft_and_rejects_invalid_content(self):
        self.client.force_login(self.author)
        for kind, title, body, invalid_field in [
            ("made-up","草稿","描述","kind"), ("issue","   ","描述","title"),
            ("request","长"*161,"描述","title"), ("suggestion","草稿"," ","body"),
            ("issue","草稿","长"*5001,"body"),
        ]:
            with self.subTest(field=invalid_field):
                response = self.client.post(self.create, {"kind":kind, "title":title, "body":body})
                self.assertIn(invalid_field, response.context["form"].errors)
                self.assertEqual(response.context["form"]["title"].value(), title)
        for body in ("   ", "字"*3001):
            response = self.client.post(self.detail, {"body":body})
            self.assertIn("body", response.context["form"].errors)
        self.assertEqual(FeedbackPost.objects.count(), 1)
        self.assertFalse(FeedbackComment.objects.exists())
        self.assertEqual(self.client.post(reverse("feedback:detail", args=[999]), {"body":"测试"}).status_code, 404)

    def test_pagination_and_deleted_account_keep_the_discussion_readable(self):
        FeedbackPost.objects.bulk_create([FeedbackPost(author=self.author, kind="issue", title=f"记录 {i}", body="说明")
                                          for i in range(POSTS_PER_PAGE)])
        FeedbackComment.objects.bulk_create([FeedbackComment(post=self.post, author=self.author, body=f"讨论 {i}")
                                             for i in range(COMMENTS_PER_PAGE)])
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(self.board, {"page":2,"status":"open"}), self.post.title)
        response = self.client.post(self.detail, {"body":"最后一条评论"})
        last = FeedbackComment.objects.get(body="最后一条评论")
        self.assertRedirects(response, f"{self.detail}?page=2#comment-{last.pk}")
        self.assertContains(self.client.get(self.detail, {"page":2}), last.body)
        self.author.delete()
        self.assertContains(self.client.get(self.detail), "已注销用户")
        self.assertEqual(self.post.comments.count(), COMMENTS_PER_PAGE + 1)


class FeedbackBrowserTests(StaticLiveServerTestCase):
    def test_mobile_sidebar_to_discussion_and_admin_completion(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options

        users = get_user_model().objects
        board = self.live_server_url + reverse("feedback:board")
        sessions = []
        for user in (users.create_user("submitter"), users.create_user("commenter"),
                     users.create_user("moderator", is_staff=True)):
            client = Client()
            client.force_login(user)
            sessions.append({"name":settings.SESSION_COOKIE_NAME, "url":self.live_server_url,
                             "value":client.cookies[settings.SESSION_COOKIE_NAME].value})
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_options())
            try:
                pages = []
                for i, cookie in enumerate(sessions):
                    page = browser.new_page(viewport={"width":390 if i < 2 else 1280,"height":820})
                    page.context.add_cookies([cookie])
                    pages.append(page)
                author, reader, admin = pages
                author.goto(self.live_server_url + reverse("home"))
                author.locator("#navToggle").click()
                author.locator("#nav").get_by_role("link", name="反馈与建议", exact=True).click()
                expect(author).to_have_url(board)
                author.get_by_role("link", name="提交反馈").click()
                author.get_by_label("类型", exact=True).select_option("request")
                author.get_by_label("标题", exact=True).fill("希望支持按月份筛选")
                author.get_by_label("详细说明", exact=True).fill("方便检查多个团队当月的记录。")
                author.get_by_role("button", name="发布反馈").click()
                expect(author.get_by_role("heading", name="希望支持按月份筛选")).to_be_visible()
                url = author.url
                reader.goto(board)
                reader.get_by_role("link", name="希望支持按月份筛选").click()
                reader.get_by_label("写评论").fill("我们团队也需要。")
                reader.get_by_role("button", name="发表评论").click()
                expect(reader.locator(".fb-comments")).to_contain_text("我们团队也需要。")
                expect(reader.get_by_role("button", name="标记已完成")).to_have_count(0)
                self.assertLessEqual(reader.evaluate("document.documentElement.scrollWidth"), 390)
                admin.goto(url)
                expect(admin.locator("#nav a[aria-current=page]")).to_have_attribute("href", reverse("feedback:board"))
                admin.get_by_role("button", name="标记已完成").click()
                expect(admin.locator(".fb-resolution")).to_contain_text("moderator")
                reader.goto(board)
                reader.get_by_role("navigation", name="反馈状态").get_by_role("link", name="已完成").click()
                expect(reader.locator(".fb-row .fb-done")).to_have_text("已完成")
                expect(reader.get_by_role("link", name="1 条评论")).to_be_visible()
            finally:
                browser.close()
