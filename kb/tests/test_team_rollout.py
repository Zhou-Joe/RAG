import asyncio
import io
import json
import tempfile
import zipfile
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
import pypdfium2 as pdfium
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import AsyncClient, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role, assign_departments
from kb import answer_tasks
from kb.models import Document, KnowledgeBase, KnowledgeFeed, KbTracker, Message, SiteConfig, SourceVisitDay, TrackerRow


class SharedTeamTests(TestCase):
    def setUp(self):
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch("kb.pipeline.process_document_async"))
        self.owner = get_user_model().objects.create_user("owner", is_staff=True)
        self.member = get_user_model().objects.create_user("member")
        self.other = get_user_model().objects.create_user("other")
        assign_departments(self.member, ["Quality"], primary="Quality")
        self.kb = KnowledgeBase.objects.create(name="Inspection", slug="inspection", is_folder=True,
                                               department="Quality", created_by=self.owner)
        self.team = reverse("kb:team_settings", args=[self.kb.slug])
        self.detail = reverse("kb:manage_detail", args=[self.kb.slug])
        self.client.force_login(self.owner)

    def test_contributors_submit_from_web_and_desktop_and_cannot_manage_or_append(self):
        self.assertEqual(self.client.post(self.team, {"action":"grant","member":self.other.pk}).status_code, 400)
        self.assertEqual(self.client.post(self.team, {"action":"grant","member":self.member.pk}).status_code, 302)
        self.client.force_login(self.member)
        search = self.client.get(reverse('kb:search'))
        self.assertTrue(search.context['can_upload'])
        self.assertNotContains(search, '请联系管理员上传')
        page = self.client.get(self.detail)
        self.assertNotContains(page, 'name="record_mode"')
        self.assertNotContains(page, 'name="enable_tracker"')
        denied_enable = self.client.post(self.detail, {
            'record_mode': 'group', 'item_name': 'Unconfigured', 'enable_tracker': '1',
            'tracker_upload_key': str(uuid4()), 'file': SimpleUploadedFile('a.txt', b'1'),
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertFalse(denied_enable.json()['ok'])
        self.assertFalse(KbTracker.objects.filter(kb=self.kb).exists())
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label":"Batch"}])
        self.assertContains(self.client.get(self.detail), 'id="uploadForm"')
        self.assertNotContains(self.client.get(self.detail), 'id="descEditBtn"')
        self.assertEqual(self.client.post(self.team, {"action":"grant","member":self.other.pk}).status_code, 404)
        self.assertEqual(self.client.post(reverse("kb:kb_rename", args=[self.kb.slug]), {"name":"X"}).status_code, 404)
        upload = {"record_mode":"group", "item_name":"Inspection A", "tracker_upload_key":str(uuid4()),
                  "file":[SimpleUploadedFile("a.txt", b"1"), SimpleUploadedFile("b.txt", b"2")]}
        self.assertTrue(self.client.post(self.detail, upload, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()["ok"])
        row = tracker.rows.get()
        self.assertEqual(row.item.documents.count(), 2)
        denied = self.client.post(self.detail, {"record_mode":"append", "target_row":row.pk,
                                "file":SimpleUploadedFile("other.txt", b"X")}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertFalse(denied.json()["ok"])
        self.assertEqual(row.item.documents.count(), 2)
        self.assertContains(self.client.get(reverse("kb:tracker", args=[self.kb.slug])), "提交新记录")
        self.assertFalse(self.client.post(reverse("kb:tracker", args=[self.kb.slug]), {"action":"config_save"},
                                         HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()["ok"])
        self.assertIn(self.kb.slug, [kb["slug"] for kb in self.client.get(reverse("kb:desktop_libraries")).json()["libraries"]])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("one.txt", "First result")
            archive.writestr("two.txt", "Second result")
        url = reverse("kb:desktop_upload", args=[self.kb.slug, uuid4()])
        self.assertEqual(self.client.post(url, {"file":SimpleUploadedFile("Inspection-B.zip",buf.getvalue())}).status_code, 201)
        self.assertEqual(TrackerRow.objects.exclude(pk=row.pk).get().item.documents.count(), 2)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.team, {"action":"revoke","member":self.member.pk}).status_code, 302)
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get(self.detail), 'id="uploadForm"')
        self.assertEqual(self.client.get(reverse("kb:desktop_libraries")).json()["libraries"], [])
        self.assertEqual(self.client.post(url).status_code, 403)

    def test_settings_only_manage_contributors(self):
        self.kb.contributors.add(self.member)
        page = self.client.get(self.team)
        self.assertContains(page, "移除贡献者")
        self.assertNotContains(page, 'name="featured"')
        self.assertNotContains(page, 'name="question_1"')
        self.assertNotContains(page, 'value="starters"')
        self.assertEqual(self.client.post(self.team, {"action": "starters", "featured": "on"}).status_code, 400)
        self.assertTrue(self.kb.contributors.filter(pk=self.member.pk).exists())
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get("/"), self.detail)

    def test_nonowners_cannot_change_their_own_or_another_members_grant(self):
        users = get_user_model().objects
        peer = users.create_user("quality-peer")
        manager = users.create_user("quality-manager")
        site_admin = users.create_user("site-admin", is_staff=True, is_superuser=True)
        for user in (peer, self.other):
            assign_departments(user, ["Quality"], primary="Quality")
        assign_departments(manager, ["Quality"], primary="Quality", roles={"Quality": Role.DEPT_ADMIN})
        self.kb.contributors.add(self.member, peer, manager)
        expected = {self.member.pk, peer.pk, manager.pk}

        for user in (self.member, self.other, manager, site_admin):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertNotContains(self.client.get(self.detail), self.team)
                self.assertEqual(self.client.get(self.team).status_code, 404)
                for action, target in (("grant", user), ("revoke", user), ("grant", self.other), ("revoke", peer)):
                    response = self.client.post(self.team, {"action": action, "member": target.pk})
                    self.assertEqual(response.status_code, 404)
                self.assertEqual(set(self.kb.contributors.values_list("pk", flat=True)), expected)

    def test_owner_must_still_have_access_to_a_shared_root(self):
        self.owner.is_staff = False
        self.owner.save(update_fields=["is_staff"])
        assign_departments(self.owner, ["Quality"], primary="Quality")
        self.assertContains(self.client.get(self.detail), self.team)
        self.assertRedirects(self.client.post(self.team, {"action": "grant", "member": self.member.pk}), self.team)

        for slug, scope in (("owned-child", {"parent": self.kb}), ("owned-private", {"visibility": "individual"})):
            library = KnowledgeBase.objects.create(name=slug, slug=slug, created_by=self.owner, **scope)
            url = reverse("kb:team_settings", args=[library.slug])
            self.assertEqual(self.client.get(url).status_code, 404)
        assign_departments(self.owner, ["Other"], primary="Other")
        self.assertEqual(self.client.post(self.team, {"action": "revoke", "member": self.member.pk}).status_code, 404)
        self.assertTrue(self.kb.contributors.filter(pk=self.member.pk).exists())

    def test_changing_library_metadata_in_django_admin_preserves_the_owners_grants(self):
        admin = get_user_model().objects.create_user("site-editor", is_staff=True, is_superuser=True)
        self.client.force_login(admin)
        self.kb.contributors.add(self.member)
        private_folder = KnowledgeBase.objects.create(
            name="Private folder", slug="site-admin-private", created_by=admin, visibility="individual", is_folder=True,
        )
        url = reverse("admin:kb_knowledgebase_change", args=[self.kb.pk])
        page = self.client.get(url)
        self.assertNotContains(page, 'name="contributors"')
        self.assertNotContains(page, self.team)
        admin_fields = page.context["adminform"].form.fields
        self.assertTrue(admin_fields["visibility"].disabled)
        self.assertFalse(admin_fields["parent"].queryset.filter(pk=private_folder.pk).exists())
        fields = {
            "name": "Updated inspection", "slug": self.kb.slug, "department": "Quality", "is_folder": "on",
            "category": "manual", "description_state": "waiting", "visibility": "individual",
            "doc_count": 0, "chunk_count": 0, "contributors": [admin.pk],
        }
        self.assertEqual(self.client.post(url, fields).status_code, 302)
        self.kb.refresh_from_db()
        self.assertEqual(self.kb.name, fields["name"])
        self.assertEqual(self.kb.visibility, "shared")
        self.assertEqual(list(self.kb.contributors.all()), [self.member])

        owned = KnowledgeBase.objects.create(name="Owned by admin", slug="owned-by-admin", created_by=admin)
        page = self.client.get(reverse("admin:kb_knowledgebase_change", args=[owned.pk]))
        self.assertContains(page, reverse("kb:team_settings", args=[owned.slug]))
        self.assertNotContains(page, 'name="contributors"')

    def test_grant_submission_rechecks_current_ownership(self):
        self.assertContains(self.client.get(self.team), "添加贡献者")
        self.kb.contributors.add(self.other)
        self.kb.created_by = self.member
        self.kb.save(update_fields=["created_by"])
        revoke = {"action": "revoke", "member": self.other.pk}
        self.assertEqual(self.client.post(self.team, revoke).status_code, 404)
        self.client.force_login(self.member)
        self.assertContains(self.client.get(self.team), "移除贡献者")
        self.kb.created_by = None
        self.kb.save(update_fields=["created_by"])
        self.assertEqual(self.client.post(self.team, revoke).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.team, revoke).status_code, 404)
        self.assertTrue(self.kb.contributors.filter(pk=self.other.pk).exists())

    def test_existing_contributor_can_be_revoked_after_switch_to_automatic_records(self):
        self.kb.contributors.add(self.member)
        self.kb.category = "business"
        self.kb.save(update_fields=["category"])
        KnowledgeFeed.objects.create(kb=self.kb, name="Inspection feed", mode="push")
        nonowner = get_user_model().objects.create_user("feed-manager", is_staff=True)
        self.client.force_login(nonowner)
        self.assertNotContains(self.client.get(self.detail), self.team)
        self.assertEqual(self.client.post(self.team, {"action": "revoke", "member": self.member.pk}).status_code, 404)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(self.detail), self.team)
        settings = self.client.get(self.team)
        self.assertNotContains(settings, "添加贡献者")
        self.assertContains(settings, "移除贡献者")
        self.assertEqual(self.client.post(self.team, {"action": "grant", "member": self.member.pk}).status_code, 400)
        self.assertEqual(self.client.post(self.team, {"action": "revoke", "member": self.member.pk}).status_code, 302)
        self.assertFalse(self.kb.contributors.exists())
        self.assertNotContains(self.client.get(self.detail), self.team)
        self.assertRedirects(self.client.get(self.team), self.detail)

    def test_shared_source_visits_still_require_access_to_the_document(self):
        child = KnowledgeBase.objects.create(name="Manual", slug="manual", department="Quality", parent=self.kb)
        doc = Document.objects.create(kb=child, original_name="Manual.txt", file_type="txt", status="completed",
                                      md_content="Inspect every 30 days.",html_content="<p>Inspect every 30 days.</p>")
        self.client.force_login(self.member)
        link = reverse("kb:document_html", args=[doc.pk]) + "?h=every%2030%20days"
        self.assertContains(self.client.get(link), "every 30 days")
        self.assertEqual(SourceVisitDay.objects.filter(user=self.member).count(), 1)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(link).status_code, 404)
        self.client.force_login(self.member)
        KnowledgeBase.objects.filter(pk=child.pk).update(department="Restricted")
        self.assertEqual(self.client.get(link).status_code, 404)

    @override_settings(LLM_MAX_CONCURRENT_ANSWERS=2)
    def test_admin_presets_and_personal_routes_use_the_effective_endpoint_limit(self):
        from kb.config import llm_settings
        from kb.models import ConfigPreset
        from kb.personal_services import Route, use_routes
        settings_url = reverse("kb:settings")
        form = {"action":"preset_save","category":"llm","preset_name":"Company",
                "llm_concurrency":"3","llm_base_url":"https://company.test/v1"}
        response = self.client.post(settings_url,form, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(response.json()["ok"])
        self.assertEqual(llm_settings()["concurrency"], 3)
        self.assertFalse(self.client.post(settings_url, {**form, "llm_concurrency":"0"},
                                         HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()["ok"])
        ConfigPreset.objects.create(name="Team service",category="llm",data={
            "llm_base_url":"https://team.test/v1", "llm_concurrency":5})
        route = Route("llm", "https://team.test/v1/", "test", "")
        with use_routes({"llm":route}):
            self.assertEqual(answer_tasks.service_limits(llm_settings()),
                             (("https://team.test/v1",5), ("https://company.test/v1",3)))
        legacy = ConfigPreset.objects.create(name="Legacy",category="llm",data={"llm_base_url":"https://legacy.test/v1"})
        self.client.post(settings_url, {"action":"preset_load","preset_id":legacy.pk})
        self.assertEqual(llm_settings()["concurrency"], 2)

    def test_returning_usage_counts_people_once_across_weeks(self):
        from dashboard.views import _today, _weekly_usage
        today = _today()
        for days in (2, 3, 9):
            SourceVisitDay.objects.create(user=self.member, day=today.date()-timedelta(days=days))
        Document.objects.create(kb=self.kb, uploaded_by=self.member, original_name="record.txt")
        Document.objects.create(kb=self.kb, uploaded_by=self.other, original_name="record2.txt")
        stats = _weekly_usage(today)
        self.assertEqual((stats["participants"], stats["returning"], stats["previous"]), (2, 1, 1))
        self.assertIsNone(stats["p95"])


class AnswerLaneTests(TransactionTestCase):
    @override_settings(LLM_MAX_CONCURRENT_ANSWERS=2)
    def test_burst_of_distinct_users_finishes_in_order_with_queue_positions(self):
        from kb.ingestion import run_next
        from kb.tests.test_ovisocr_ingestion import LocalTestEmbeddings
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=root/"media", DATA_DIR=root/"data", CHROMA_ROOT=root/"chroma"))
        self.enterContext(patch("kb.keyword_index._SCHEMA_READY", False))
        self.enterContext(patch("kb.pipeline._embeddings", return_value=LocalTestEmbeddings()))
        self.enterContext(patch("kb.pipeline.process_document_async"))
        def ocr(request):
            if request.url.path == "/tasks":
                return httpx.Response(200, json={"tasks":["document_markdown"]})
            self.assertEqual(request.url.path, "/ocr_batch")
            pages = json.loads(request.content)["pages"]
            return httpx.Response(200, json={"texts":["# Inspection\n\nCheck the seal daily."] * len(pages)})
        self.enterContext(patch("kb.ocr_client._TRANSPORT", httpx.MockTransport(ocr)))
        config = SiteConfig.get()
        config.ocr_api_base, config.embedding_dimensions, config.embedding_model = "http://ocr.test", 4, "fixture"
        config.save()
        library = KnowledgeBase.objects.create(name="Pilot reports", slug="pilot-reports", is_folder=True)
        pdf = pdfium.PdfDocument.new()
        for _ in range(10):
            pdf.new_page(120, 120).close()
        file = io.BytesIO()
        pdf.save(file)
        pdf.close()
        clients = []
        for i in range(10):
            user = get_user_model().objects.create_user(f"pilot{i}")
            library.contributors.add(user)
            self.client.force_login(user)
            client = AsyncClient()
            client.cookies = self.client.cookies.copy()
            clients.append(client)
        async def exercise(size):
            active = peak = 0
            started = []
            waits = [asyncio.Event() for _ in range(size)]
            async def model(message, *args, **kwargs):
                nonlocal active, peak
                index = int(message)
                started.append(index)
                active += 1
                peak = max(active, peak)
                try:
                    await waits[index].wait()
                    yield "token", {"text":f"result {index}"}
                    yield "complete", {}
                finally:
                    active -= 1
            with patch("kb.agent.run_agent_stream", side_effect=model):
                responses = []
                for index in range(size):
                    response = await clients[index].post(reverse("kb:stream"),
                                   {"message":str(index),"thread_id":f"burst-{size}-{index}"})
                    self.assertEqual(response.status_code, 200)
                    responses.append(response)
                last = await clients[size-1].get(reverse("kb:conv_messages",args=[f"burst-{size}-{size-1}"]))
                self.assertEqual(last.json()["active_answer"]["queue_ahead"], size-1)
                # Submit and index two PDFs while the first two answers are still running.
                upload_url = reverse("kb:manage_detail", args=[library.slug])
                for i in range(2):
                    pdf_upload = SimpleUploadedFile(f"inspection-{size}-{i}.pdf", file.getvalue(), "application/pdf")
                    upload = await clients[i].post(upload_url, {"file":pdf_upload},
                                                    headers={"x-requested-with":"XMLHttpRequest"})
                    self.assertTrue(upload.json()["ok"])
                for _ in range(2):
                    self.assertTrue(await sync_to_async(run_next)())
                self.assertEqual(await Document.objects.filter(status="completed", original_name__startswith=f"inspection-{size}-").acount(), 2)
                self.assertEqual(active, 2)
                for event in waits:
                    event.set()
                async def read(response):
                    return b"".join([chunk async for chunk in response.streaming_content])
                bodies = await asyncio.wait_for(asyncio.gather(*map(read, responses)), 15)
            self.assertEqual(peak, 2)
            self.assertEqual(started, list(range(size)))
            self.assertTrue(all(b"event: done" in body for body in bodies))
            self.assertIn(b'"queue_ahead":', bodies[-1])
        for size in (5, 10):
            asyncio.run(exercise(size))
        self.assertEqual(Message.objects.filter(role="ai", completion_status="complete", first_token_ms__isnull=False).count(), 15)

    def test_independent_services_and_shared_fallback_follow_site_limit(self):
        from kb import personal_chat
        from kb.personal_services import Route, use_routes

        async def check(use_sync):
            site = ("http://site/v1", 1)
            personal = ("http://personal/v1", 1)
            active, other, queued = [answer_tasks.AnswerRun(i, site) for i in range(3)]
            await active.admit(site)
            await other.admit(personal)
            url = site[0] + "/chat/completions"
            payload = {"messages": []}

            def sync_completion():
                with httpx.Client(transport=personal_chat.ChatTransport()) as client:
                    return client.post(url, json=payload)

            async def async_completion():
                async with httpx.AsyncClient(transport=personal_chat.AsyncChatTransport()) as client:
                    return await client.post(url, json=payload)

            token = answer_tasks._current_run.set(other)
            site_transport = "httpx.HTTPTransport.handle_request" if use_sync else "httpx.AsyncHTTPTransport.handle_async_request"
            try:
                route = Route("llm", personal[0], "test-model", "")
                with (
                    use_routes({"llm": route}),
                    patch("kb.personal_chat.request_completion", side_effect=httpx.ConnectError("offline")),
                    patch(site_transport, return_value=httpx.Response(200)) as site_send,
                ):
                    request = asyncio.create_task(asyncio.to_thread(sync_completion) if use_sync else async_completion())
                    async with asyncio.timeout(3):
                        while other.ahead is None:
                            await asyncio.sleep(0.005)
                    self.assertEqual(other.progress["queue_ahead"], 1)
                    self.assertIsNone(personal_chat.current("llm"))
                    self.assertTrue(personal_chat.routing_active())
                    await asyncio.wait_for(queued.admit(personal), 1)
                    site_send.assert_not_called()
                    active.release()
                    self.assertEqual((await asyncio.wait_for(request, 3)).status_code, 200)
                    site_send.assert_called_once()
            finally:
                active.release()
                other.release()
                queued.release()
                answer_tasks._current_run.reset(token)
            self.assertFalse(answer_tasks._lanes[asyncio.get_running_loop()])
        for use_sync in (False, True):
            with self.subTest(use_sync=use_sync):
                asyncio.run(check(use_sync))
