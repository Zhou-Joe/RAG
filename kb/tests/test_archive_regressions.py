"""Register visibility, automatic filing, comparison retries and reversibility."""
import json
from unittest.mock import patch

from accounts.models import UserProfile, ensure_profile
from django.contrib.auth import get_user_model
from kb.document_controls import set_enabled
from kb import access, archive, archive_reader, personal_services
from kb.models import ArchivePolicy, ArchiveProject, ArchiveRecord, Document, KbTracker, KnowledgeBase, TrackerItem
from kb.tests import test_archive as a
from kb.tests.pdf_samples import build_pdf
from kb.tracker import parse_llm_json


class ArchiveRegressionTests(a.RegisterCase):
    def file(self, name='first.txt', text='Project No. GP-33', reply=None):
        self.compared(reply if reply is not None else self.reply('One'))
        doc = self.upload(name, text)
        self.assertTrue(archive.run_next())
        return doc

    def mixed_readership(self):
        self.enable(registry='on')
        private = self.file('private.txt', text='Project No. GP-33\nSupplier: RestrictedVendor',
            reply=self.reply('One', fields={'Supplier': 'RestrictedVendor'}))
        visible = self.file('public.txt', reply=self.reply('One', match=private.archive_record.projects.get().pk))
        self.assertNotEqual(visible.kb_id, private.kb_id)
        self.kb.visibility = 'shared'
        self.kb.save()
        private.refresh_from_db()
        private.kb.department = 'Restricted'
        private.kb.save(update_fields=['department'])
        self.client.force_login(self.other)
        visible.refresh_from_db()
        private.refresh_from_db()
        self.assertFalse(access.kb_accessible(self.other, private.kb))
        self.assertTrue(access.kb_accessible(self.other, visible.kb))
        return (private, visible)

    def test_project_visibility(self):
        self.mixed_readership()
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('private.txt', page.content.decode())
        self.assertIn('public.txt', page.content.decode())
        self.assertFalse('RestrictedVendor' in page.content.decode(),
            'private document field displayed in public archive')

    def test_chat_visibility(self):
        private, visible = self.mixed_readership()
        libraries = KnowledgeBase.objects.filter(access.kb_q(self.other))
        self.assertFalse(libraries.filter(pk=private.kb_id).exists())
        selection = a.RagSelection(lambda k: True, [], [])
        result = json.loads(a.lookup_tool(libraries, lambda k: True, selection)('ref', query='RestrictedVendor'))
        self.assertFalse(result.get('records'), str([(x['source'],
            x['project_info']) for x in result.get('records', [])]))

    def test_personal_inference(self):
        _, visible = self.mixed_readership()
        Document.objects.filter(pk=visible.pk).update(uploaded_by=self.other)
        archive.queue_register(Document.objects.filter(pk=visible.pk))
        marker = object()
        self.compared(self.reply('One'))
        invoke = self.ai.side_effect
        observations = []

        def capture(system, data, **kwargs):
            if personal_services.current('llm') is marker:
                observations.append(data['register'])
            return invoke(system, data, **kwargs)
        self.ai.side_effect = capture
        with patch('kb.personal_services.load_routes',
            side_effect=lambda uid: {'llm': marker} if uid == self.other.pk else {}):
            self.assertTrue(archive.run_next())
        self.assertTrue(any(system == archive_reader.PROJECT for system, _ in self.calls))
        self.assertNotIn("private.txt", str(self.calls))
        self.assertNotIn("RestrictedVendor", str(self.calls))
        self.assertNotIn('private.txt', str(observations))
        self.assertNotIn('RestrictedVendor', str(observations))

    def test_manager_corrected_code(self):
        self.enable(registry='on')
        old = self.file()
        p = old.archive_record.projects.get()
        self.assertEqual(p.code, 'GP-33')
        self.assertEqual(self.client.post(self.url,
            dict(action='project', project=p.pk, name='Other project',
            code='GP-99')).status_code, 302)
        p.refresh_from_db()
        self.assertEqual(p.code, 'GP-99')
        new = self.file('new.txt', text='Project No. GP-33', reply=self.reply('GP-33 only'))
        self.assertEqual(new.archive_record.projects.get().code, "GP-33")
        self.assertFalse(new.archive_record.projects.filter(pk=p.pk).exists(),
            str((p.key, p.code, new.archive_record.result['warnings'])))

    def test_seed_unread(self):
        doc = self.upload()
        self.assertFalse(ArchiveRecord.objects.exists())
        item = TrackerItem.objects.create(tracker=KbTracker.objects.create(kb=self.kb), name='Phase 3')
        Document.objects.filter(pk=doc.pk).update(tracker_item=item)
        self.enable(registry='on')
        self.assertEqual(self.client.post(self.url,
            dict(action='history', scope='projects', seed='on')).status_code, 302)
        with patch('kb.archive_reader.analyze', wraps=archive_reader.analyze) as fn:
            archive.run_next()
        self.assertEqual(fn.call_count, 0, 'full analysis called from register-only job')

    def test_malformed_decision_not_unfiled(self):
        self.enable(registry='on')
        doc = self.file(text='Phase 3 description', reply=self.reply('Phase 3'))
        old = doc.archive_record.projects.get()
        self.compared({})
        archive.queue_register(Document.objects.filter(pk=doc.pk))
        archive.run_next()
        current = ArchiveRecord.objects.get(document=doc)
        self.assertTrue(current.projects.filter(pk=old.pk).exists(),
            str((current.status, current.result['warnings'])))

    def test_success_after_timeout(self):
        self.enable(registry='on')
        doc = self.file(reply=ValueError('timeout'))
        self.assertIn(archive.UNMATCHED, doc.archive_record.result['warnings'])
        self.compared(self.reply('One'))
        archive.queue_register(Document.objects.filter(pk=doc.pk))
        archive.run_next()
        current = ArchiveRecord.objects.get(document=doc)
        self.assertTrue(current.projects.exists())
        self.assertNotIn(archive.UNMATCHED, current.result['warnings'])

    def test_multiple_projects(self):
        self.enable(registry='on')
        doc = self.file(reply=self.reply('Alpha'))
        other = ArchiveProject.objects.create(kb=self.kb,
            name='Zulu', key='zulu', fields={'Supplier': 'SecondSupplier'})
        doc.archive_record.projects.add(other)
        selection = a.RagSelection(lambda k: True, [], [])
        tool = a.lookup_tool(KnowledgeBase.objects.all(), lambda k: True, selection)
        self.assertTrue(json.loads(tool('ref', query='SecondSupplier'))['records'], 'no match on second project')

    def test_multi_id(self):
        self.enable(registry='on')
        doc = self.file(text='Project No. GP-33\nOne\nProject No. GP-99\nTwo', reply=self.reply('One'))
        self.assertTrue(doc.archive_record.result['suggestion']['ambiguous'])
        self.assertFalse(doc.archive_record.projects.exists(), 'filed a document containing two explicit project IDs')

    def named_differently(self, *replies):
        """Eleven pages: the classifier runs two batches and names the project differently in each."""
        names = iter(['610 - PROJECT ADMINISTRATION BUILDING', '项目行政楼'])
        self.compared(*replies)
        answer = self.ai.side_effect

        def classified(system, data, **options):
            if system != archive_reader.CLASSIFY:
                return answer(system, data, **options)
            self.calls.append((system, data))
            return {'pages': [{'page': page['page'], 'kind': 'manual'} for page in data['pages']],
                    'code': 'GP-33', 'project': next(names, '项目行政楼'), 'reason': 'Printed on the cover'}
        self.ai.side_effect = classified
        return self.upload('as-built.pdf', raw=build_pdf([{'text': [(10, 20, f'Page {p}', 15)]} for p in range(1, 12)]))

    def test_one_project_named_differently_by_page_batches_is_compared(self):
        self.enable(registry='on')
        row = self.file().archive_record.projects.get()
        doc = self.named_differently(self.reply('610 - PROJECT ADMINISTRATION BUILDING', match=row.pk))
        archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(list(record.projects.values_list('pk', flat=True)), [row.pk],
                         str((record.result['warnings'], record.result['suggestion'])))
        row.refresh_from_db()
        self.assertEqual(row.aliases, ['610 - PROJECT ADMINISTRATION BUILDING'])
        self.assertFalse(record.result['suggestion'].get('ambiguous'))
        self.assertFalse(any(system == archive_reader.archive_matching.VERIFY for system, _ in self.calls),
                         'a confident comparison was verified again')

    def test_differing_names_still_hold_a_document_without_the_register(self):
        self.enable()
        doc = self.named_differently()
        archive.run_next()
        self.assertTrue(doc.archive_record.result['suggestion']['ambiguous'])
        self.assertFalse(doc.archive_record.projects.exists())

    def test_a_reading_held_for_differing_names_is_settled_when_compared_again(self):
        self.enable(registry='on')
        row = self.file().archive_record.projects.get()
        doc = self.file('held.txt', text='Project No. GP-33\nAs-built drawings',
                        reply=self.reply('610 - PROJECT ADMINISTRATION BUILDING', match=row.pk))
        record = ArchiveRecord.objects.get(document=doc)
        # What a comparison published while the flag of the page batches still held the document back.
        record.result = {**record.result, 'suggestion': {'ambiguous': True, 'codes': ['GP-33'],
                                                         'reason': archive.AMBIGUOUS, 'equipment': ''},
                         'registry': {**record.result['registry'], 'pending_evidence': True}}
        record.projects.clear()
        record.save()
        self.compared(self.reply('610 - PROJECT ADMINISTRATION BUILDING', match=row.pk))
        archive.queue_register(Document.objects.filter(pk=doc.pk))
        archive.run_next()
        record.refresh_from_db()
        self.assertEqual(list(record.projects.values_list('pk', flat=True)), [row.pk], str(record.result['registry']))
        self.assertEqual((record.result['suggestion'].get('ambiguous'), record.result['suggestion']['code']),
                         (None, 'GP-33'))
        self.assertNotIn(archive.AMBIGUOUS, record.result['warnings'])

    def test_example_before_real_answer(self):
        raw = 'Here is a sample: {"supplier":"example"}. Actual: {"supplier":"Acme"}'
        try:
            parsed = parse_llm_json(raw)
        except ValueError:
            return
        self.assertEqual(parsed, {'supplier': 'Acme'})

    def test_preserve_lists(self):
        self.enable(registry='on')
        p = self.file(reply=self.reply('One', fields={'Suppliers': ['Acme', 'Bid']})).archive_record.projects.get()
        self.file('second.txt', reply=self.reply('One', match=p.pk, correct={'Suppliers': ['Bid', 'New']}))
        p.refresh_from_db()
        self.assertIn('Acme', p.fields['Suppliers'])

    def test_conflict_existing_code(self):
        self.enable(registry='on')
        row = self.file().archive_record.projects.get()
        second = self.file('second.txt', text='Project No. GP-44',
            reply=self.reply('Two', fields={'Location': 'Original'}))
        project = second.archive_record.projects.get()
        self.assertNotEqual(project.pk, row.pk)
        doc = self.file('third.txt', text='Project No. GP-44',
            reply=self.reply('One', match=row.pk, correct={'Location': 'Changed'}))
        project.refresh_from_db()
        self.assertEqual(project.fields['Location'],
            'Original', str((doc.archive_record.result['registry']['match'],
            doc.archive_record.result['registry']['project'], doc.archive_record.result['warnings'])))

    def test_evidence_budget(self):
        pages = {n: 'a' * 2600 for n in range(1, 7)}
        pages.update({7: 'b' * 309, 8: 'c' * 50000})
        evidence = archive_reader._evidence(pages)
        self.assertLessEqual(sum((len(page['text']) for page in evidence)), 16000)


class RegisterRollback(a.TransactionTestCase):

    def test_rollback_preserves_legacy_fields_or_refuses(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from django.db.migrations.exceptions import IrreversibleError
        original = MigrationExecutor(connection).loader.graph.leaf_nodes("kb")
        previous = [('kb', '0115_archiveproject_contractors')]
        kb = KnowledgeBase.objects.create(name='Register', slug='rollback', purpose='documents')
        project = ArchiveProject.objects.create(kb=kb,
            key='test', name='Test', fields={'施工地点': 'BOH', '施工方': ['Team A']},
            locked=['施工地点'])
        executor = MigrationExecutor(connection)
        try:
            try:
                executor.migrate(previous)
            except IrreversibleError:
                return
            old = executor.loader.project_state(previous).apps
            row = old.get_model('kb', 'ArchiveProject').objects.get(pk=project.pk)
            self.assertEqual((row.location, row.contractors, row.locked), ('BOH', ['Team A'], ['location']))
        finally:
            MigrationExecutor(connection).migrate(original)


class AutomaticFilingTests(a.RegisterCase):
    def setUp(self):
        super().setUp()
        self.enable(registry="on")

    def test_alias_beyond_first_hundred_and_incremental_skip(self):
        ArchiveProject.objects.bulk_create([
            ArchiveProject(kb=self.kb, key=str(i), name=f"Facility {i}") for i in range(105)])
        project = ArchiveProject.objects.create(kb=self.kb, key="refurb", name="轨道改造",
                                                aliases=["轨道工程", "Track refurbishment"])
        self.compared(self.reply("Track refurbishment"))
        doc = self.upload("design.txt", "Project: Track refurbishment")
        archive.run_next()
        self.assertEqual(doc.archive_record.projects.get(), project)
        rows = self.calls[-1][1]["register"]
        self.assertLessEqual(len(rows), 12)
        self.assertEqual(rows[0]["id"], project.pk)
        self.ai.reset_mock()
        self.client.post(self.url, {"action": "history", "scope": "incremental"})
        self.assertFalse(archive.run_next())
        self.ai.assert_not_called()

    def test_multi_project_auto_retries_without_mixing_fields(self):
        self.compared(self.reply("One", fields={"phase": "I"}), self.reply("Two", fields={"phase": "II"}))
        shared = self.upload("both.txt", "Project No. GP-33\nProject No. GP-55")
        archive.run_next()
        self.assertEqual(shared.archive_record.result["registry"]["filed_by_kind"], shared.archive_record.kind)
        for name, code in (("one", "GP-33"), ("two", "GP-55")):
            self.upload(name + ".txt", f"Project No. {code}")
            while archive.run_next():
                pass
        shared.refresh_from_db()
        self.assertEqual(set(shared.archive_record.projects.values_list("code", flat=True)), {"GP-33", "GP-55"})
        self.assertNotIn("pending_evidence", shared.archive_record.result["registry"])
        self.assertEqual(sum(prompt == archive_reader.PROJECT for prompt, _ in self.calls), 2)

    def test_different_phase_never_merges_by_name_even_with_a_quote(self):
        project = ArchiveProject.objects.create(kb=self.kb, name="Rail", key="rail", fields={"阶段": "一期"})
        self.compared(self.reply("Rail", match=project.pk, fields={"阶段": "二期"}, correct={"阶段": "二期"}))
        answer = self.ai.side_effect
        def verify(prompt, data, **kwargs):
            if prompt == archive_reader.archive_matching.VERIFY:
                return {"action": "existing", "id": project.pk, "page": 1, "quote": "Rail 一期"}
            return answer(prompt, data, **kwargs)
        self.ai.side_effect = verify
        doc = self.upload("rail.txt", "Project: Rail 二期")
        archive.run_next()
        self.assertEqual(doc.archive_record.result["registry"]["filed_by_kind"], doc.archive_record.kind)
        self.assertFalse(doc.archive_record.projects.exists())
        project.refresh_from_db()
        self.assertEqual(project.fields["阶段"], "一期")

    def test_same_name_different_phases_file_separately_then_reuse_alias(self):
        self.compared(self.reply("Rail", fields={"阶段": "一期"}), self.reply("Rail", fields={"Phase": "二期"}),
                      self.reply("Rail", fields={"阶段": "二期"}))
        projects = []
        for n, phase in enumerate(["一期", "二期", "二期"]):
            doc = self.upload(f"rail-{n}.txt", f"Project: Rail {phase}")
            archive.run_next()
            projects.append(doc.archive_record.projects.get())
        self.assertNotEqual(projects[0], projects[1])
        self.assertEqual(projects[1], projects[2])
        self.assertEqual(projects[1].name, "Rail · 二期")
        self.assertIn("Rail", projects[1].aliases)

    def test_second_read_files_by_quoted_identity_without_correction(self):
        project = ArchiveProject.objects.create(kb=self.kb, name="Rail", key="rail", fields={"Area": "A"})
        self.compared(self.reply("Rail", candidate=project.pk, correct={"Area": "B"}))
        answer = self.ai.side_effect
        def verify(prompt, data, **kwargs):
            if prompt == archive_reader.archive_matching.VERIFY:
                return {"action": "existing", "id": project.pk, "page": 1, "quote": "Project: Rail"}
            return answer(prompt, data, **kwargs)
        self.ai.side_effect = verify
        doc = self.upload("rail.txt", "Project: Rail")
        archive.run_next()
        self.assertEqual(doc.archive_record.projects.get(), project)
        project.refresh_from_db()
        self.assertEqual(project.fields["Area"], "A")

    def test_removing_source_revokes_project_and_citation(self):
        self.compared(self.reply("Rail", fields={"supplier": "ABC"}), self.reply("Rail"))
        private = self.upload("one.txt")
        archive.run_next()
        public = self.upload("two.txt")
        archive.run_next()
        selection = a.RagSelection(lambda k: True, [], [])
        result = json.loads(a.lookup_tool(KnowledgeBase.objects.all(), lambda k: True, selection)("ref", query="two.txt ABC"))
        self.assertEqual(len(result["records"]), 1)
        self.assertTrue(a.validate_sources(selection.evidence, self.owner.pk))
        private.delete()
        self.assertFalse(a.validate_sources(selection.evidence, self.owner.pk))
        self.assertFalse(a.visible_citations(selection.citations, self.owner))
        self.assertContains(self.client.get(self.url), public.original_name)
        self.assertNotContains(self.client.get(self.url), "ABC")

    def test_unchanged_poll_does_not_rebuild_document_list(self):
        doc = self.upload()
        response = self.client.get(self.url)
        revision = response.context["revision"]
        self.assertEqual(self.client.get(self.url, HTTP_X_ARCHIVE_REVISION=revision).status_code, 204)
        self.compared(self.reply("Rail"))
        archive.run_next()
        response = self.client.get(self.url, HTTP_X_ARCHIVE_REVISION=revision)
        self.assertContains(response, doc.original_name)
        self.assertNotContains(response, "data-busy")
        self.assertNotContains(response, "<html")


class RegisterSafetyTests(a.RegisterCase):
    def restricted_source(self):
        self.enable(registry="on")
        note = "RestrictedVendor supplies North Wing"
        self.compared(self.reply("North Wing", fields={"Supplier": "RestrictedVendor"}, remember=[note]))
        private = self.upload("supplier.txt", "Project No. GP-33\nNorth Wing\nSupplier: RestrictedVendor")
        self.assertTrue(archive.run_next())
        self.assertIn(note, ArchivePolicy.objects.get(kb=self.kb).notes)
        item = ArchiveRecord.objects.get(document=private)
        target = item.projects.get()
        item.project_locked = True
        item.save(update_fields=["project_locked"])
        visible = self.upload("overview.txt", "South Wing")
        other = archive.project_for(self.kb, "South Wing", "GP-34")
        visible.archive_record.projects.add(other)
        ArchiveRecord.objects.filter(document=visible).update(status="ready", kind="manual")
        self.kb.visibility = "shared"
        self.kb.save()
        private.refresh_from_db()
        private.kb.department = "Restricted"
        private.kb.save(update_fields=["department"])
        profile = ensure_profile(self.other)
        profile.role = UserProfile.Role.DEPT_ADMIN
        profile.save()
        self.other = get_user_model().objects.get(pk=self.other.pk)
        self.assertTrue(access.can_manage_kb(self.other, self.kb))
        self.assertFalse(access.kb_accessible(self.other, private.kb))
        self.assertFalse(access.can_manage_kb(self.other, private.kb))
        self.client.force_login(self.other)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("South Wing", response.content.decode())
        self.assertNotContains(response, note)
        self.assertNotContains(response, 'value="reset"')
        return target, item, note

    def test_partial_manager_cannot_erase_restricted_filing(self):
        row, record, _ = self.restricted_source()
        response = self.client.post(self.url, {"action": "reset"})
        record.refresh_from_db()
        self.assertEqual((ArchiveProject.objects.filter(pk=row.pk).exists(), record.project_locked,
                          record.projects.filter(pk=row.pk).exists()), (True, True, True),
                         f"HTTP {response.status_code}, hidden project or manual assignment was removed")

    def test_authorized_reset_keeps_restricted_notes_private(self):
        _, _, note = self.restricted_source()
        self.owner.is_staff = True
        self.owner.save()
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.url, {"action": "reset"}).status_code, 302)
        self.client.force_login(self.other)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, note)
        self.assertEqual(self.client.post(self.url, {"action": "settings", "notes": ""}).status_code, 404)
        public = Document.objects.get(original_name="overview.txt")
        Document.objects.filter(pk=public.pk).update(uploaded_by=self.other)
        public.refresh_from_db()
        self.compared(self.reply("South Wing"))
        archive_reader.registry(public.archive_record, public, ArchivePolicy.objects.get(kb=self.kb))
        self.assertEqual(self.calls[-1][1]["notes"], [])
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(self.url), note)

    def test_reset_invalidates_pre_reset_comparison_in_full_analysis(self):
        self.enable(registry="on")
        archive.project_for(self.kb, "Earlier", "GP-88")
        self.compared(self.reply("Rail", remember=["GP-33 identifies Rail"]))
        self.upload("rail.txt", "Project No. GP-33\nRail")
        original = archive_reader.analyze
        observed = []

        def interleaved(*args, **kwargs):
            result = original(*args, **kwargs)
            observed.append((result[0]["registry"]["facts"]["name"],
                             self.client.post(self.url, {"action": "reset"}).status_code,
                             ArchiveProject.objects.filter(kb=self.kb).count()))
            return result

        with patch.object(archive_reader, "analyze", side_effect=interleaved):
            self.assertTrue(archive.run_next())
        self.assertEqual(observed, [("Rail", 302, 0)])
        rows = list(ArchiveProject.objects.filter(kb=self.kb).values_list("name", flat=True))
        self.assertEqual((rows, ArchivePolicy.objects.get(kb=self.kb).notes), ([], []))

    def test_same_name_different_phases_stay_separate(self):
        self.enable(registry="on")
        records = []
        for index, phase in enumerate(("施工阶段 Phase I", "施工阶段 Phase II")):
            self.compared({**self.reply("Rail", fields={"阶段": phase}), "quote": phase})
            answer = self.ai.side_effect

            def classify(system, data, **opts):
                if system == archive_reader.CLASSIFY:
                    return {"pages": [{"page": 1, "kind": "manual"}], "project": "Rail", "code": ""}
                return answer(system, data, **opts)
            self.ai.side_effect = classify
            doc = self.upload(f"phase-{index}.txt", "Project: Rail\n阶段 " + phase)
            self.assertTrue(archive.run_next())
            records.append(ArchiveRecord.objects.get(document=doc, status="ready"))
        first = records[0].projects.get()
        self.assertFalse(records[1].projects.filter(pk=first.pk).exists(),
                         f"Phase II filed under Phase I, stored fields {first.fields}")

    def test_disabled_source_can_rejoin_incremental_rebuild(self):
        self.enable(registry="on")
        self.compared(self.reply("North Wing"))
        doc = self.upload("wing.txt", "Project No. GP-33\nNorth Wing")
        self.assertTrue(archive.run_next())
        record = ArchiveRecord.objects.get(document=doc)
        self.assertTrue(record.projects.exists())
        record.project_locked = True
        record.save(update_fields=["project_locked"])
        set_enabled(self.owner, self.kb, doc.pk, False)
        response = self.client.post(self.url, {"action": "reset"})
        self.assertEqual(response.status_code, 302)
        set_enabled(self.owner, self.kb, doc.pk, True)
        record.refresh_from_db()
        scope = archive.documents(self.kb, KnowledgeBase.objects.all()).filter(pk=doc.pk)
        self.assertEqual(scope.count(), 1)
        queued = archive.queue_incremental(scope, ArchivePolicy.objects.get(kb=self.kb))
        self.assertEqual((record.projects.exists(), record.project_locked, "registry" in record.result, queued),
                         (False, False, False, (0, 1)))

    def test_manual_engineering_values_round_trip(self):
        self.enable(registry="on")
        row = archive.project_for(self.kb, "Rail", "GP-33")
        fields = {"材料": "螺栓 ASTM A325", "版本": "图号 SDLROARMT4311 REV B"}
        row.fields = fields
        row.locked = list(fields)
        row.save()
        response = self.client.post(self.url, {"action": "project", "project": row.pk, "name": "Rail New",
                                               "code": "GP-33", "fields": "\n".join(
                                                   f"{k} = {v}" for k, v in fields.items())})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.fields, fields)

    def test_multi_project_pdf_uses_both_batches_before_filing(self):
        self.enable(registry="on")
        first = archive.project_for(self.kb, "North Wing")
        pages = {p: ("Project: North Wing\n" + "content " * 340) for p in range(1, 11)}
        pages[11] = "Project: South Wing\nMaintenance"
        doc = self.upload("combined.pdf", text="\n".join(pages.values()), raw=build_pdf([
            {"text": [(10, 20, f"Page {p}", 15)]} for p in pages]))
        # Several names and no printed ID: the model is asked once whether the file serves several projects,
        # and again when a matching row appears.
        reply = {**self.reply("North Wing"), "multiple_projects": True}
        self.compared(reply, reply)
        with patch.object(archive_reader, "page_texts", return_value=pages):
            self.assertTrue(archive.run_next())
        record = ArchiveRecord.objects.get(document=doc, status="ready")
        self.assertEqual(record.result["project_mentions"],
                         [{"page": 1, "name": "North Wing"}, {"page": 11, "name": "South Wing"}])
        self.assertFalse(record.projects.exists())
        self.assertEqual(record.result["registry"]["link_names"], ["North Wing", "South Wing"])
        self.assertEqual(record.result["registry"]["filed_by_kind"], record.kind)
        second = archive.project_for(self.kb, "South Wing")
        archive.retry_related(second)
        self.assertTrue(archive.run_next())
        self.assertEqual(set(record.projects.all()), {first, second})
        self.assertEqual(self.ai.call_count, 2)

    def test_two_printed_ids_apart_from_their_marks_are_one(self):
        from kb.archive_matching import ocr_variant, same_code
        self.assertTrue(same_code("IFP 2030", "IFP-2030"))
        self.assertTrue(same_code("IFP-19FAM-03", "IFP19FAM03"))
        self.assertTrue(ocr_variant("IFP-2030", "IFP-2030610"), "OCR may have glued a building code behind it")
        self.assertFalse(same_code("IFP-2030", "IFP-2030610"), "a possible OCR error cannot merge rows by itself")
        self.assertFalse(same_code("IFP-2030", "IFP-2030A"), "a letter behind it belongs to another ID")
        self.assertFalse(same_code("GP-33", "GP-330"), "a short ID is taken as printed")
        self.assertFalse(same_code("SDL-610-00-00", "610"))
        self.assertFalse(same_code("", "610"))
        row = archive.project_for(self.kb, "Renovation", "IFP 2030")
        self.assertEqual(archive.project_for(self.kb, "Renovation again", "IFP-2030").pk, row.pk)
        self.assertNotEqual(archive.project_for(self.kb, "Separate contract", "IFP-2030610").pk, row.pk)
