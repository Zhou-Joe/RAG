(() => {
  'use strict';
  const page = document.querySelector('#connectorPage[data-tracker-plan]');
  if (!page) return;
  const selector = document.getElementById('trackerPlanSelect');
  const toggle = document.getElementById('trackerDeliveryToggle');
  const form = document.getElementById('trackerDeliveryForm');
  const feedback = document.getElementById('trackerDeliveryMessage');
  const status = document.getElementById('trackerDeliveryStatus');
  const settings = document.getElementById('deliverySettings');
  const planId = page.dataset.trackerPlan;
  const t = text => window.FOSI18n?.t(text) || text;
  const outcome = {accepted: '工作流已接收', skipped: '本次检查已跳过', failed: '投递失败', unknown: '投递结果待确认'};
  let state = JSON.parse(document.getElementById('trackerDeliveryInitial').textContent);
  function draw() {
    toggle.hidden = !state.has_report || state.schedule?.mode === 'manual';
    toggle.dataset.action = state.enabled ? 'pause' : 'resume';
    toggle.textContent = t(state.enabled ? '暂停投递' : '恢复投递');
    status.hidden = !state.has_report;
    const parts = [t(state.enabled ? '已启用' : state.schedule?.mode === 'manual' ? '仅按需发送' : '已暂停')];
    if (state.next_run_at) {
      parts.push(t(state.trigger ? '下次条件检查' : '下次发送') + ' ' +
        new Intl.DateTimeFormat(window.FOSI18n?.locale || document.documentElement.lang, {
          dateStyle: 'medium', timeStyle: 'short', timeZone: state.schedule.timezone,
        }).format(new Date(state.next_run_at)) + ' (' + state.schedule.timezone + ')');
    }
    if (outcome[state.last_status]) parts.push(t(outcome[state.last_status]));
    if (state.last_decision?.reason) parts.push(state.last_decision.reason);
    if (state.last_status === 'failed' && state.last_error) parts.push(t(state.last_error));
    status.textContent = parts.join(' · ');
    for (const node of form.querySelectorAll('[data-workflow-state]')) {
      node.textContent = state.saved_workflow_types?.includes(node.dataset.workflowState) ? t('已保存') : '';
    }
  }
  function sync(next) {
    state = next;
    const url = new URL(location.href);
    if (url.searchParams.get('plan') !== planId) {
      url.searchParams.delete('new'); url.searchParams.set('plan', planId);
      history.replaceState(null, '', url);
    }
    let option = [...selector.options].find(option => option.value === planId);
    if (!option) { option = new Option('', planId); selector.add(option); }
    option.textContent = state.has_report && state.title ? state.title : t('投递草稿');
    selector.value = planId;
    draw();
  }
  window.TrackerDelivery = {sync};
  selector.addEventListener('change', () => {
    location.assign(location.pathname + (selector.value ? '?plan=' + encodeURIComponent(selector.value) : '?new=1'));
  });
  async function change(payload, button) {
    button.disabled = true; feedback.textContent = '';
    try {
      const response = await fetch(page.dataset.createUrl, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'Accept': 'application/json',
          'X-CSRFToken': form.elements.csrfmiddlewaretoken.value, 'X-Requested-With': 'XMLHttpRequest'},
        body: JSON.stringify(payload),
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
  toggle.addEventListener('click', () => change({action: toggle.dataset.action}, toggle));
  form.addEventListener('submit', event => {
    event.preventDefault();
    change({action: 'settings', email_workflow_url: form.elements.email_workflow_url.value,
      teams_workflow_url: form.elements.teams_workflow_url.value,
      html_attachments_supported: form.elements.html_attachments_supported.checked}, form.querySelector('[type=submit]'));
  });
  document.addEventListener('click', event => {
    if (event.target.closest('a[href="#deliverySettings"]')) {
      settings.open = true; form.elements.email_workflow_url.focus();
    }
  });
  if (location.hash === '#deliverySettings') settings.open = true;
  document.addEventListener('fos:languagechange', draw);
  draw();
})();
