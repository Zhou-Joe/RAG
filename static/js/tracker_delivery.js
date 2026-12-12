(() => {
  'use strict';
  const page = document.querySelector('#connectorPage[data-tracker-plan]');
  if (!page) return;
  const tabSignal = window.FosLibrary?.signal;
  const get = id => document.getElementById(id);
  const selector = get('trackerPlanSelect'), toggle = get('trackerDeliveryToggle');
  const deleteForm = get('trackerPlanDelete');
  const form = get('trackerDeliveryForm'), feedback = get('trackerDeliveryMessage'), settings = get('deliverySettings');
  const refreshButton = get('trackerRunsRefresh'), more = get('trackerRunsMore');
  const planId = page.dataset.trackerPlan;
  const t = value => window.FOSI18n?.t(value) || value;
  const parse = id => JSON.parse(get(id).textContent);
  const outcome = {pending:'排队中', preparing:'正在准备', sending:'正在发送', accepted:'已投递',
    skipped:'本次检查已跳过', failed:'投递失败', unknown:'投递结果待确认'};
  const reasons = {condition_not_met:'未满足触发条件', already_notified:'本轮条件已提醒', cooldown:'处于通知冷却期',
    stale_check:'已有更新的检查结果', check_in_progress:'前一次检查仍在运行', check_cancelled:'本次检查已取消'};
  const origins = {scheduled:'定时运行', test:'测试发送', manual:'手动运行'};
  let state = parse('trackerDeliveryInitial'), overview = parse('trackerPlanInitial'), runs = parse('trackerRunsInitial');
  let saved = Boolean(selector.value), olderLoaded = false, busy = false, sequence = 0, lastPreview = '';
  const element = (tag, value, raw = false) => {
    const node = document.createElement(tag);
    if (value !== undefined) node.textContent = raw ? value : t(value);
    if (raw) node.translate = false;
    return node;
  };
  function stamp(iso, zone, precise = false) {
    const date = new Date(iso);
    if (!Number.isFinite(date.getTime())) return '';
    try {
      return new Intl.DateTimeFormat(window.FOSI18n?.locale || document.documentElement.lang || 'zh-CN', {
        dateStyle:'medium', timeStyle:precise ? 'medium' : 'short', timeZone:zone || 'Asia/Shanghai',
      }).format(date);
    } catch { return date.toISOString(); }
  }
  function rangeText(scope) {
    const labels = {all:'全部历史', latest:'最近一次登记', today:'今天', yesterday:'昨天', last_week:'上周', last_month:'上月'};
    if (scope.mode === 'latest' && overview.uses_documents) return t('按入库时间取最新匹配文档');
    if (scope.mode === 'dates') return scope.start + ' – ' + scope.end;
    if (scope.mode === 'days') return t('最近天数') + ' · ' + scope.days + ' · ' + t(scope.include_today === false ? '不含今天' : '含今天');
    return t(labels[scope.mode] || scope.mode);
  }
  const teamsChoice = get('trackerTeamsSource');
  const showOverride = () => {
    if (!teamsChoice) return;
    const custom = teamsChoice.value === 'task';
    get('trackerTeamsOverride').hidden = !custom;
    get('trackerTeamsWorkflow').disabled = !custom;
  };
  form?.elements.email_workflow_url.addEventListener('input', () => {
    form.elements.html_attachments_supported.checked = false;
  });
  teamsChoice?.addEventListener('change', showOverride);
  showOverride();
  function drawPlan() {
    if (get('creatingDelivery')) get('creatingDelivery').hidden = saved;
    page.querySelector('.tracker-plan-panels').hidden = !saved;
    if (get('connectorNew')) get('connectorNew').hidden = !saved;
    selector.hidden = ![...selector.options].some(option => option.value);
    const panel = get('trackerPlanDefinition'), badge = get('trackerPlanPhase'), status = get('trackerDeliveryStatus');
    panel.replaceChildren();
    const approved = overview.phase === 'approved', preview = overview.phase === 'preview';
    const label = approved ? (state.enabled ? '已启用' : overview.schedule?.mode === 'manual' ? '仅按需发送' : '已暂停') :
      preview ? '待确认' : saved ? '草稿' : '';
    const mode = overview.conditional ? '条件投递' : overview.schedule?.mode === 'manual' ? '按需投递' : '定时投递';
    badge.textContent = t(approved ? mode : label); badge.dataset.tone = approved && state.enabled ? 'active' : '';
    if (toggle) {
      toggle.hidden = !state.has_report || state.schedule?.mode === 'manual';
      toggle.dataset.action = state.enabled ? 'pause' : 'resume';
      toggle.textContent = t(state.enabled ? '暂停投递' : '恢复投递');
    }
    deleteForm.hidden = !saved;
    deleteForm.dataset.confirm = [overview.title || selector.selectedOptions[0]?.textContent,
      t('计划对话、运行历史和桌面报告将永久删除，报告下载链接也会失效。')].filter(Boolean).join('\n\n');
    status.hidden = !approved;
    const parts = [t(label)];
    if (state.next_run_at && approved) {
      parts.push(t(overview.conditional ? '下次条件检查' : '下次发送') + ' ' + stamp(state.next_run_at, overview.schedule.timezone));
    }
    status.textContent = parts.join(' · ');
    if (overview.title) panel.append(element('h3', overview.title, true));
    if (approved || preview) {
      const facts = element('dl'); facts.className = 'tracker-plan-facts';
      const fact = (name, value) => { if (value) facts.append(element('dt', name), element('dd', value, true)); };
      const schedule = overview.schedule;
      if (schedule?.mode) fact(overview.conditional ? '检查频率' : '投递频率',
        window.FeedReportControls.scheduleText(schedule) + ' · ' + schedule.timezone);
      if (overview.kind) fact('投递方式', [t('桌面 EnGenie'), overview.kind === 'email' ? [t('邮件'), overview.recipient].filter(Boolean).join(' · ') : overview.kind === 'teams' ? 'Teams' : ''].filter(Boolean).join(' + '));
      if (overview.uses_documents) fact('数据来源', t('知识库文档'));
      if (overview.range?.mode) {
        const field = overview.range.field;
        fact('数据范围', rangeText(overview.range) + (field && !field.startsWith('_') ? ' · ' + field : ''));
      }
      if (overview.fields?.length) fact('报告字段', overview.fields.join(' · '));
      if (overview.digest_enabled) fact('报告摘要', 'EnGenie Digest');
      panel.append(facts);
      if (overview.trigger) panel.append(window.ReportTriggerUI.render(overview.trigger));
      if (overview.restricted) panel.append(element('p', '追踪表可见数据已变更，请重新生成报告。'));
      if (overview.pending_changes) panel.append(element('p','有一份修改待确认，当前仍按已确认的计划执行。'));
    } else {
      panel.append(element('p', saved ? '此草稿尚未生成可确认的投递计划。' : '尚未创建投递计划。'));
    }
    for (const node of form?.querySelectorAll('[data-workflow-state]') || []) {
      const type = node.dataset.workflowState;
      const configured = type === 'teams' ? state.task_teams_workflow_saved : state.saved_workflow_types?.includes(type);
      node.textContent = configured ? t('已保存') : '';
    }
  }
  function drawRuns() {
    const list = get('trackerRunsList'), zone = state.schedule?.timezone || overview.schedule?.timezone;
    list.replaceChildren();
    for (const run of runs.items) {
      const row = element('li'), head = element('div'), when = element('span');
      head.className = 'tracker-run-heading';
      const time = element('time', stamp(run.created_at, zone), true); time.dateTime = run.created_at;
      time.title = stamp(run.created_at, zone, true) + ' · ' + (zone || 'Asia/Shanghai');
      const origin = element('span', origins[run.origin]); origin.className = 'tracker-run-origin';
      const badge = element('span', outcome[run.status] || run.status); badge.className = 'tracker-run-status'; badge.dataset.state = run.status;
      when.append(time, origin); head.append(when, badge); row.append(head);
      const note = value => { const p = element('p', value, true); p.className = 'tracker-run-reason'; row.append(p); };
      if (run.scheduled_for && stamp(run.scheduled_for, zone) !== stamp(run.created_at, zone)) {
        note(t('计划时间') + ' · ' + stamp(run.scheduled_for, zone));
      }
      if (run.error) note(t(reasons[run.error] || run.error));
      if (run.reason) note(run.reason);
      if (run.inbox_url) { const link = element('a','打开桌面报告'); link.href = run.inbox_url; row.append(link); }
      if (run.restricted) note(t('追踪表可见数据已变更，运行详情已隐藏。'));
      else if (run.detail_unavailable) note(t('该次运行未保留可展示的详情。'));
      list.append(row);
    }
    get('trackerRunsEmpty').hidden = runs.items.length > 0;
    more.hidden = !runs.next; more.disabled = busy;
    refreshButton.disabled = !saved || busy;
  }
  function setOption() {
    const url = new URL(location.href);
    if (url.searchParams.get('plan') !== planId) {
      url.searchParams.delete('new'); url.searchParams.set('plan', planId); history.replaceState(history.state, '', url);
    }
    let option = [...selector.options].find(item => item.value === planId);
    if (!option) { option = new Option('', planId); selector.add(option); }
    option.textContent = overview.title || (state.has_report && state.title) || t('投递草稿');
    selector.value = planId;
  }
  async function refresh(before = null) {
    if (tabSignal?.aborted || !saved || (before && busy)) return;
    const ticket = ++sequence;
    busy = true; more.disabled = refreshButton.disabled = true; get('trackerRunsFeedback').textContent = '';
    try {
      const url = new URL(page.dataset.activityUrl, location.href);
      if (before) url.searchParams.set('before', before);
      const response = await fetch(url, {cache:'no-store', headers:{Accept:'application/json'}, signal:tabSignal});
      if (!response.ok) throw Error(t('无法读取投递记录，请重试。'));
      const data = await response.json();
      if (ticket !== sequence) return;
      if (typeof data.plan_editable === 'boolean' && data.plan_editable === (page.dataset.readonly === 'true')) {
        location.reload(); return;
      }
      if (data.report) { state = data.report; overview = data.overview; setOption(); drawPlan(); }
      runs = {items: before ? runs.items.concat(data.runs.items) : data.runs.items, next: data.runs.next};
      olderLoaded = Boolean(before);
    } catch (error) {
      if (ticket === sequence) get('trackerRunsFeedback').textContent = t('无法读取投递记录，请重试。');
    } finally {
      if (ticket === sequence) { busy = false; drawRuns(); }
    }
  }
  const version = data => [data.plan_revision, data.next_run_at, data.last_run_id, data.last_status].join('|');
  function sync(next, job) {
    if (tabSignal?.aborted) return;
    const changed = !saved || version(state) !== version(next);
    const preview = job?.spec?.kind === 'report' ? job.id + ':' + job.status : '';
    const newPreview = preview && preview !== lastPreview;
    if (preview) lastPreview = preview;
    if (!changed && !newPreview) return;
    saved = true; state = next; setOption(); drawPlan(); drawRuns();
    void refresh();
  }
  function openPlan(id) {
    const url = new URL(location.pathname, location.origin);
    url.searchParams.set(id ? 'plan' : 'new', id || '1');
    if (document.querySelector('#reportMode [value="digest"]')?.checked) url.searchParams.set('edit', 'digest');
    if (document.body.classList.contains('automation-embedded')) url.searchParams.set('embed', '1');
    location.assign(url);
  }
  window.TrackerDelivery = {sync, refresh, openPlan};
  selector.addEventListener('change', () => openPlan(selector.value));
  more.addEventListener('click', () => refresh(runs.next));
  refreshButton.addEventListener('click', () => refresh());
  function checkWhenVisible() {
    const running = runs.items.some(run => ['pending','preparing','sending'].includes(run.status));
    if (!document.hidden && saved && !busy && !olderLoaded && (state.enabled || running)) void refresh();
  }
  document.addEventListener('visibilitychange', checkWhenVisible, {signal:tabSignal});
  const timer = setInterval(checkWhenVisible, 60000);
  window.addEventListener('pagehide', event => { if (!event.persisted) clearInterval(timer); }, {signal:tabSignal});
  tabSignal?.addEventListener('abort', () => {
    sequence++;
    clearInterval(timer);
    if (window.TrackerDelivery?.sync === sync) delete window.TrackerDelivery;
  }, {once:true});
  async function change(payload, button) {
    button.disabled = true; feedback.textContent = '';
    try {
      const response = await fetch(page.dataset.createUrl, {
        method:'POST', headers:{'Content-Type':'application/json', Accept:'application/json',
          'X-CSRFToken':form.elements.csrfmiddlewaretoken.value, 'X-Requested-With':'XMLHttpRequest'}, body:JSON.stringify({...payload, existing_plan:saved}),
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw Error(data.error || t('保存失败'));
      sync(data.report);
      if (payload.action === 'settings') {
        form.elements.email_workflow_url.value = ''; form.elements.teams_workflow_url.value = '';
      }
      feedback.textContent = t('已保存');
    } catch (error) { feedback.textContent = error.message; }
    finally { button.disabled = false; }
  }
  toggle?.addEventListener('click', () => change({action:toggle.dataset.action}, toggle));
  form?.addEventListener('submit', event => {
    event.preventDefault();
    change({action:'settings', email_workflow_url:form.elements.email_workflow_url.value,
      teams_workflow_source:teamsChoice.value,
      teams_workflow_url:teamsChoice.value === 'task' ? form.elements.teams_workflow_url.value : '',
      html_attachments_supported:form.elements.html_attachments_supported.checked}, form.querySelector('[type=submit]'));
  });
  document.addEventListener('click', event => {
    if (settings && event.target.closest('a[href="#deliverySettings"]')) { settings.open = true; form.elements.email_workflow_url.focus(); }
  }, {signal:tabSignal});
  if (settings && location.hash === '#deliverySettings') settings.open = true;
  document.addEventListener('fos:languagechange', () => { drawPlan(); drawRuns(); }, {signal:tabSignal});
  drawPlan(); drawRuns();
})();
