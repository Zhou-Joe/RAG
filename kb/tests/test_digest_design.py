import json
import uuid
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import get_script_prefix, reverse, set_script_prefix
from django.utils import timezone

from kb import digest_design, feed_reports
from kb.digest_libraries import RUN_TIME
from kb.models import DigestDesignDraft, FeedReportPlan, KbTracker, KnowledgeBase, TrackerRow


def proposal(**changes):
    return {'name': '项目经营追踪', 'fields': ['项目', '净额'], 'instructions': '按同一项目匹配收入和支出，计算净额。',
            'row_grain': '每个项目一行', 'days': 7, 'tracker_window': 'added', 'totals_only': False,
            'cron': '0 8 * * *', 'zone': 'Asia/Shanghai', **changes}


def answer(config, reply='已按项目分别计算。'):
    return json.dumps({'reply': reply, 'proposal': config}, ensure_ascii=False), 'fixture'


class DigestDesignTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('owner')
        self.peer = get_user_model().objects.create_user('peer')
        self.client.force_login(self.user)
        self.a, self.b, self.c = [KnowledgeBase.objects.create(name=name, slug=key, created_by=self.user,
            visibility='individual') for name, key in [('收入库', 'income'), ('支出库', 'cost'), ('预算库', 'budget')]]
        self.hidden = KnowledgeBase.objects.create(name='其他人的秘密', slug='secret', created_by=self.peer,
                                                  visibility='individual')
        for kb in [self.a, self.b, self.c]:
            tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label': '项目'}, {'label': '金额'}])
            for label, n in [('A', 15), ('B', 10)]:
                tracker.rows.create(status='done', values={'项目': label, '金额': n if kb == self.a else n-3})
        self.new = reverse('kb:digest_design_new')
        self.key = uuid.uuid4()
        self.draft_url = reverse('kb:digest_design_draft', args=[self.key])

    def talk(self, config, revision=0, url=None, ids=None, reply='已按项目分别计算。', **extra):
        url = url or (self.new if not revision else self.draft_url)
        with patch('kb.digest_design.infer_digest', return_value=answer(config, reply)) as model:
            response = self.client.post(url, {'action': 'talk', 'revision': revision, 'token': self.key,
                'libraries': ids or [self.a.pk, self.b.pk], 'message': '按项目分别计算', **extra})
        return response, model

    def action(self, which, revision=1, **extra):
        return self.client.post(self.draft_url, {'action': which, 'revision': revision, **extra})

    @override_settings(FORCE_SCRIPT_NAME='/uc12')
    def test_designer_posts_to_public_paths_when_asgi_proxy_strips_mount(self):
        # The gateway removes the mount before Django receives the request.
        plan = digest_design.engine.create_plan(self.user, [self.a, self.b], '已有方案', '旧规则',
                                                ['项目'], 5, '5 7 * * *', 'Asia/Shanghai')
        edit = reverse('kb:digest_design_edit', args=[plan.pk])
        self.async_client.cookies = self.client.cookies
        get = async_to_sync(self.async_client.get)
        post = async_to_sync(self.async_client.post)
        mount = '/uc12'
        self.addCleanup(set_script_prefix, get_script_prefix())
        set_script_prefix(mount)
        for path in (self.new, edit):
            with self.subTest(path=path):
                page = get(path)
                self.assertEqual(page.asgi_request.path, path)
                self.assertEqual(page.context['draft_url'], mount + path)
                self.assertContains(page, f'id="dgCompose" method="post" action="{mount}{path}"')

        data = {'action': 'talk', 'revision': 0, 'token': self.key,
                'libraries': [self.a.pk, self.b.pk], 'message': '按项目汇总'}
        with patch('kb.digest_design.infer_digest', return_value=answer(proposal())):
            result = post(self.new, data)
        self.assertEqual(result.url, mount + self.draft_url)
        page = get(self.draft_url)
        self.assertContains(page, f'action="{mount}{self.draft_url}"', count=3)
        saved = post(self.draft_url, {**data, **proposal(), 'action': 'manual', 'revision': 1,
                                    'frequency': '* * *', 'clock': '08:15', 'fields': '项目,净额'})
        self.assertEqual(saved.url, mount + self.draft_url)
        self.assertEqual(DigestDesignDraft.objects.get(pk=self.key).revision, 2)

    def test_manual_edits_are_reviewable_revisions_of_the_same_draft(self):
        self.talk(proposal())
        values = {**proposal(), 'libraries':[self.a.pk, self.b.pk], 'token':self.key,
                  'frequency':'* * *', 'clock':'09:15', 'fields':'项目，净收入', 'action':'manual', 'revision':1}
        response = self.client.post(self.draft_url, values)
        self.assertRedirects(response, self.draft_url)
        draft = DigestDesignDraft.objects.get(pk=self.key)
        self.assertEqual((draft.revision, draft.applied_revision, len(draft.turns)), (2, 0, 2))
        self.assertEqual(draft.proposal['fields'], ['项目', '净收入'])
        self.assertEqual(draft.proposal['cron'], '15 9 * * *')
        self.assertFalse(FeedReportPlan.objects.exists())
        self.assertEqual(self.client.post(self.draft_url, values).status_code, 409)
        self.assertEqual(self.client.post(self.draft_url, {**values, 'revision':2,
                         'libraries':[self.a.pk, self.hidden.pk]}).status_code, 400)
        _, model = self.talk(proposal(), revision=2)
        sent = json.loads(model.call_args.args[0][1]['content'])
        self.assertEqual(sent['draft']['fields'], ['项目', '净收入'])

    def test_create_refine_preview_confirm_then_write_multiple_rows_once(self):
        self.assertContains(self.client.get(reverse('kb:manage_list')), self.new)
        self.assertNotContains(self.client.get(self.new), self.hidden.name)
        resp, model = self.talk(proposal())
        self.assertRedirects(resp, self.draft_url)
        metadata = json.loads(model.call_args.args[0][-1]['content'])['sources']
        self.assertEqual({source['name'] for source in metadata}, {self.a.name, self.b.name})
        self.assertEqual(metadata[0]['fields'], ['项目', '金额'])
        self.assertFalse(FeedReportPlan.objects.exists())
        cfg = proposal(instructions='项目净额不足 4 元时列出，无则不写入。', cron='*/30 8-18 * * mon-fri')
        updated, model = self.talk(cfg, 1, message='只看净额小于 4 元的项目，每半小时执行。')
        self.assertEqual(updated.status_code, 302)
        payload = json.loads(model.call_args.args[0][-1]['content'])
        self.assertEqual(payload['draft'], proposal())
        self.assertEqual(len(payload['conversation']), 1)
        rows = [{'项目': 'A', '净额': 3}, {'项目': 'B', '净额': 3}]
        def run(messages, **kwargs):
            data = json.loads(messages[-1]['content'])
            self.assertEqual(data['row_grain'], cfg['row_grain'])
            self.assertEqual(data['instructions'], cfg['instructions'])
            self.assertEqual([s['count'] for s in data['sources']], [2, 2])
            return json.dumps({'rows': rows}), 'fixture'
        with patch('kb.digest_libraries.infer_digest', side_effect=run):
            preview = self.action('preview', 2)
            self.assertEqual(preview.context['preview'], {'count': 2, 'rows': [['A', 3], ['B', 3]]})
            self.assertFalse(FeedReportPlan.objects.exists())
            self.assertEqual(TrackerRow.objects.count(), 6)
            self.assertEqual(self.action('apply', 1).status_code, 409)
            response = self.action('apply', 2, fields='伪造', cron='* * * * *')
            plan = FeedReportPlan.objects.get()
            self.assertRedirects(response, reverse('kb:digest_library_plan', args=[plan.pk]))
            self.assertEqual(plan.cron, cfg['cron'])
            self.assertEqual(plan.spec['row_grain'], cfg['row_grain'])
            self.assertRedirects(self.action('apply', 2), response.url)
            self.assertEqual(plan.source_links.count(), 2)
            due = timezone.now()
            FeedReportPlan.objects.filter(pk=plan.pk).update(next_run_at=due)
            delivery, = feed_reports.run_due(due)
            self.assertEqual(delivery.status, 'accepted', delivery.error)
            self.assertEqual(delivery.digest, {'written': 2})
            self.assertEqual(feed_reports.run_due(due), [])
            feed_reports.send(plan, delivery=delivery, as_of=due)
            self.assertEqual(plan.tracker.rows.count(), 2)
            self.assertEqual({r.values['项目'] for r in plan.tracker.rows.all()}, {'A', 'B'})
            self.assertEqual(len(set(plan.tracker.rows.values_list('external_id', flat=True))), 2)
        self.assertContains(self.client.get(response.url), '与 EnGenie 调整方案')

    def test_saved_plan_updates_only_on_confirmation_and_preserves_paused_state_and_history(self):
        self.talk(proposal())
        self.action('apply')
        plan = FeedReportPlan.objects.get()
        old_row = plan.tracker.rows.create(values={'项目': '历史', '净额': 8}, status='done')
        detail = reverse('kb:digest_library_plan', args=[plan.pk])
        self.client.post(detail, {'action':'pause'})
        cfg = proposal(fields=['项目', '结余'], name='项目预算追踪', cron='0 9 * * wed')
        edit = reverse('kb:digest_design_edit', args=[plan.pk])
        response, _ = self.talk(cfg, 1, edit, ids=[self.a.pk, self.c.pk])
        self.assertEqual(response.status_code, 302)
        plan.refresh_from_db()
        self.assertEqual(plan.cron, '0 8 * * *')
        self.assertEqual(plan.tracker.fields[-1]['label'], '净额')
        self.assertEqual(self.action('apply', 2).status_code, 302)
        plan.refresh_from_db()
        self.assertEqual(plan.tracker.kb.name, '项目预算追踪')
        self.assertEqual(plan.tracker.fields, [{'label': k} for k in [RUN_TIME, '项目', '结余']])
        self.assertFalse(plan.enabled)
        self.assertIsNone(plan.next_run_at)
        self.assertEqual(set(plan.spec['sources']), {str(self.a.pk), str(self.c.pk)})
        self.assertEqual({lk.right_id if lk.left_id == plan.tracker.kb_id else lk.left_id for lk in plan.source_links.all()},
                         {self.a.pk, self.c.pk})
        old_row.refresh_from_db()
        self.assertEqual(old_row.values['净额'], 8)
        form = self.client.get(detail).context['form']
        self.assertEqual(form.initial['custom_cron'], cfg['cron'])

    def test_clarification_stale_changes_and_access(self):
        self.talk(proposal())
        self.talk(None, 1, reply='按项目还是按项目和日期？')
        self.assertEqual(self.action('apply', 2).status_code, 400)
        self.assertContains(self.client.get(self.draft_url), '按项目还是按项目和日期？')
        self.assertContains(self.client.get(self.new), self.draft_url)
        response, model = self.talk(proposal(), 2, ids=[self.hidden.pk, self.a.pk])
        self.assertEqual(response.status_code, 400); model.assert_not_called()
        self.talk(proposal(), 2)
        self.client.force_login(self.peer)
        self.assertEqual(self.client.get(self.draft_url).status_code, 404)
        self.assertEqual(self.action('apply', 3).status_code, 404)
        self.client.force_login(self.user)
        self.b.created_by = self.peer; self.b.save()
        page = self.client.get(self.draft_url)
        self.assertNotContains(page, '已按项目分别计算。')
        self.assertNotContains(page, '用当前数据预览')
        with patch('kb.digest_libraries.infer_digest') as model:
            self.assertEqual(self.action('preview', 3).status_code, 400)
            model.assert_not_called()
        self.assertEqual(self.action('apply', 3).status_code, 400)
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_invalid_or_late_model_output_does_not_replace_proposal(self):
        self.talk(proposal())
        for config in (proposal(fields=['金额','金额']), proposal(fields=[RUN_TIME]), proposal(days=True),
                       proposal(zone='Mars/Unknown'), proposal(cron='0 8 31 2 *')):
            resp, _ = self.talk(config, 1)
            self.assertEqual(resp.status_code, 400)
        stale, model = self.talk(proposal(), 0, self.draft_url)
        self.assertEqual(stale.status_code, 409); model.assert_not_called()
        self.action('apply')
        plan = FeedReportPlan.objects.get()
        self.talk(proposal(instructions='新规则'), 1)
        self.client.post(reverse('kb:digest_library_plan', args=[plan.pk]), {'action':'pause'})
        self.assertEqual(self.action('apply', 2).status_code, 409)
        plan.refresh_from_db()
        self.assertFalse(plan.enabled)
        self.assertEqual(plan.spec['instructions'], proposal()['instructions'])

    def test_preview_never_displays_data_after_source_access_changes(self):
        self.talk(proposal())
        def revoke(*args, **kwargs):
            self.b.created_by = self.peer; self.b.save()
            return '{"rows":[{"项目":"私有结果","净额":3}]}', 'fixture'
        with patch('kb.digest_libraries.infer_digest', side_effect=revoke):
            response = self.action('preview')
        self.assertNotContains(response, '私有结果', status_code=400)
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_cycles_are_rejected_without_changing_the_graph(self):
        self.talk(proposal()); self.action('apply')
        first = FeedReportPlan.objects.get()
        other = digest_design.engine.create_plan(self.user, [self.a, first.tracker.kb], '下游', '按项目计算',
                                                  ['项目'], 7, '0 8 * * *', 'UTC')
        self.talk(proposal(), 1, ids=[self.a.pk, other.tracker.kb_id])
        self.assertContains(self.action('apply', 2), '循环依赖', status_code=400)
        first.refresh_from_db()
        self.assertEqual(set(first.spec['sources']), {str(self.a.pk), str(self.b.pk)})

    def test_preview_limits_only_display_and_invalid_batch_is_all_or_nothing(self):
        self.talk(proposal())
        rows = [{'项目': str(i), '净额': i} for i in range(15)]
        with patch('kb.digest_libraries.infer_digest', return_value=(json.dumps({'rows': rows}), 'fixture')):
            sample = self.action('preview').context['preview']
            self.assertEqual((sample['count'], len(sample['rows'])), (15, 10))
            self.action('apply')
            plan = FeedReportPlan.objects.get()
            self.assertEqual(feed_reports.send(plan).digest['written'], 15)
        with patch('kb.digest_libraries.infer_digest', return_value=(json.dumps({'rows': rows + [{'wrong': 1}]}), 'fixture')):
            self.assertEqual(feed_reports.send(plan).status, 'failed')
        self.assertEqual(plan.tracker.rows.count(), 15)

    def test_editor_can_adopt_an_existing_form_plan_and_preserve_other_settings_when_sources_change(self):
        legacy = digest_design.engine.create_plan(self.user, [self.a, self.b], '已有方案', '旧规则',
                                                  ['项目'], 5, '5 7 * * *', 'UTC')
        legacy.spec.pop('row_grain')
        legacy.save()
        edit = reverse('kb:digest_design_edit', args=[legacy.pk])
        response, model = self.talk(proposal(), url=edit)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(json.loads(model.call_args.args[0][-1]['content'])['current_plan']['cron'], legacy.cron)
        response, model = self.talk(proposal(instructions='新来源'), 1, ids=[self.a.pk, self.c.pk])
        payload = json.loads(model.call_args.args[0][-1]['content'])
        self.assertTrue(payload['sources_changed'])
        self.assertEqual(payload['draft']['name'], proposal()['name'])
        self.assertNotIn(self.b.name, {s['name'] for s in payload['sources']})
        self.action('apply', 2)
        self.assertEqual(FeedReportPlan.objects.count(), 1)
        self.assertEqual(DigestDesignDraft.objects.get().plan_id, legacy.pk)

    def test_repairs_invalid_model_format_once_before_saving_a_single_turn(self):
        instructions = ['按项目汇总', '收入减成本']
        with patch('kb.digest_design.infer_digest', side_effect=[('not JSON', 'fixture'),
                  answer(proposal(instructions=instructions))]) as model:
            response = self.client.post(self.new, {'action':'talk','revision':0,'token':self.key,
                'libraries':[self.a.pk,self.b.pk],'message':'按项目比较'})
        self.assertEqual(response.status_code,302)
        draft = DigestDesignDraft.objects.get()
        self.assertEqual((model.call_count,len(draft.turns),draft.revision),(2,1,1))
        self.assertEqual(draft.proposal['instructions'],'\n'.join(instructions))
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_temporary_provider_failure_does_not_expose_the_endpoint_or_disable_confirmation(self):
        from httpx import ReadTimeout
        self.talk(proposal())
        with patch('kb.digest_libraries._analyze', side_effect=ReadTimeout('private-endpoint.example')):
            response = self.action('preview')
        self.assertContains(response, '本次没有写入', status_code=400)
        self.assertNotContains(response, 'private-endpoint.example', status_code=400)
        self.assertTrue(response.context['can_apply'])
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_tool_results_history_and_preview_metadata_survive_new_requests(self):
        for revision in range(8):
            self.talk(proposal(name=f'经营方案 {revision}'), revision=revision, message=f'要求 {revision}')
        responses = [
            ('{"tool":"compare_source_fields"}', 'fixture'),
            ('{"tool":"read_design_turn","turn":1}', 'fixture'),
            ('{"tool":"preview_schedule","cron":"0 7 * * *","zone":"Asia/Shanghai"}', 'fixture'),
            answer(proposal()),
        ]
        prompts = []

        def respond(messages, **kwargs):
            prompts.append(json.loads(messages[-1]['content']))
            return responses[len(prompts)-1]

        with patch('kb.digest_design.infer_digest', side_effect=respond):
            page = self.client.post(self.draft_url, {'revision': 8, 'action': 'talk', 'libraries': [self.a.pk, self.b.pk],
                                                     'message': '回看第一轮，比较关联字段，检查运行时间'})
        self.assertEqual(page.status_code, 302)
        self.assertEqual(len(prompts[0]['conversation']), 8)
        self.assertEqual(prompts[0]['conversation'][0]['user'], '要求 0')
        self.assertEqual(prompts[0]['conversation'][0]['tool_results'][-1]['tool'], 'validate_digest_design')
        self.assertEqual(prompts[2]['tool_result']['tool_results'][0]['tool'], 'inspect_digest_sources')
        self.assertEqual(set(prompts[1]['tool_result']['shared_fields']), {'项目','金额'})
        self.assertEqual(prompts[2]['tool_result']['proposal']['name'], '经营方案 0')
        self.assertEqual(len(prompts[3]['tool_result']['next_runs']), 3)
        with patch('kb.digest_libraries.infer_digest', return_value=('{"rows":[{"项目":"private-preview","净额":1}]}','fixture')):
            self.assertEqual(self.action('preview', 9).status_code, 200)
        draft = DigestDesignDraft.objects.get(pk=self.key)
        latest = draft.turns[-1]
        self.assertEqual(latest['preview_count'], 1)
        self.assertNotIn('private-preview', repr(draft.turns))
        self.assertEqual([event['tool'] for event in latest['events'] if event['kind']=='tool_end'],
                         ['inspect_digest_sources', 'compare_source_fields', 'read_design_turn', 'preview_schedule',
                          'validate_digest_design', 'read_digest_sources', 'preview_engenie_digest'])
        self.assertEqual(self.client.get(self.draft_url).context['activity_log'][-1], latest['events'])
        self.assertFalse(FeedReportPlan.objects.exists())
        self.action('apply', 9)
        self.assertContains(self.client.get(self.new), self.draft_url)
        self.assertEqual(self.action('clear', 9).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual((draft.turns,draft.active_turn,draft.proposal), ([],{},{}))
        self.assertTrue(FeedReportPlan.objects.get().enabled)
        self.assertEqual(self.action('apply', 9).status_code, 409)

    def test_private_activity_recovers_and_cancel_prevents_late_writes(self):
        from kb import digest_design_activity as activity
        self.talk(proposal())
        data = {'revision': 1, 'action':'talk', 'libraries':[self.a.pk,self.b.pk], 'message':'private change'}
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.post(self.draft_url, data, HTTP_X_DIGEST_BACKGROUND='1')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(self.client.post(self.draft_url, data, HTTP_X_DIGEST_BACKGROUND='1').status_code, 409)
        run = self.client.get(self.draft_url + '?activity=1').json()['turn']
        self.assertEqual(run['user'], data['message'])
        self.assertEqual(self.action('apply').status_code, 409)
        self.client.force_login(self.peer)
        self.assertEqual(self.client.get(self.draft_url + '?activity=1').status_code, 404)
        self.assertEqual(self.action('cancel', run=run['id']).status_code, 404)
        self.client.force_login(self.user)
        self.b.created_by = self.peer
        self.b.save()
        self.assertEqual(self.client.get(self.draft_url + '?activity=1').json()['turn'], {})
        self.assertNotContains(self.client.get(self.new), 'private change')
        self.b.created_by = self.user
        self.b.save()
        self.assertEqual(self.action('cancel', run='different').status_code, 409)
        draft = DigestDesignDraft.objects.get(pk=self.key)
        self.assertEqual(self.action('cancel', run=run['id']).status_code, 302)
        with self.assertRaises(activity.Cancelled):
            digest_design._save_turn(draft, 1, run['sources'], run['user'], 'late', proposal(), '',
                                     progress=activity.Progress(draft,run))
        draft.refresh_from_db()
        self.assertEqual(draft.revision, 1)
        self.assertEqual(draft.active_turn['status'], 'cancelled')
        self.assertEqual(len(draft.turns), 1)
        self.assertFalse(FeedReportPlan.objects.exists())
