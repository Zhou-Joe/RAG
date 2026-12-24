(() => {
  const t = text => window.FOSI18n?.t(text) || text;
  const sources = [...document.querySelectorAll('[data-sp-fields]')];
  const outlookDraft = document.getElementById('outlookSetup')?.content.firstElementChild;
  if (outlookDraft) sources.push(outlookDraft);
  for (const fields of sources) {
    const form = fields.closest('form') || document.getElementById('kbCreateForm');
    const mail = fields.hasAttribute('data-outlook-fields');
    const control = name => fields.querySelector('[name="' + name + '"]');
    const result = fields.querySelector('[data-sp-result]');
    const test = fields.querySelector('[data-sp-test]');
    const personalStatus = fields.querySelector('[data-sp-personal]');
    const profile = fields.querySelector('[data-sp-profile]');
    const appInputs = fields.querySelector('[data-sp-app-inputs]');
    let revision = 0;
    let refreshingProfile = false;
    function update() {
      revision++;
      result.textContent = '';
      if (mail) {
        const grouping = control('ol_grouping').value;
        fields.querySelector('[data-ol-thread]').hidden = grouping !== 'thread';
        fields.querySelector('[data-ol-grouped]').hidden = grouping === 'separate';
      }
      // A shared folder has no workflow and no Entra identity: its own fields replace the cloud ones.
      const share = control('sp_provider')?.value === 'share';
      const choices = [control('sp_auth').value, control('sp_layout').value];
      for (const group of fields.querySelectorAll('[data-sp-when]')) {
        group.hidden = group.disabled = share || !choices.includes(group.dataset.spWhen);
      }
      for (const cloud of fields.querySelectorAll('[data-sp-cloud]')) {
        cloud.hidden = share;
        if (cloud.tagName === 'FIELDSET') cloud.disabled = share;
      }
      for (const shared of fields.querySelectorAll('[data-sp-share]')) {
        shared.hidden = shared.disabled = !share;
      }
      const personal = control('sp_entra_scope')?.value !== 'library';
      const saved = fields.dataset.hasEntra === 'true';
      personalStatus.hidden = !personal;
      fields.querySelector('[data-sp-saved]').hidden = !saved;
      profile.hidden = saved;
      if (appInputs) appInputs.hidden = appInputs.disabled = personal;
    }
    fields.addEventListener('input', update);
    for (const button of fields.querySelectorAll('[data-ol-copy]')) {
      button.addEventListener('click', async () => {
        const expression = button.previousElementSibling;
        try {
          await navigator.clipboard.writeText(expression.textContent);
          button.textContent = t('已复制');
        } catch {
          // Plain HTTP intranet pages may lack the clipboard API.
          const range = document.createRange();
          range.selectNodeContents(expression);
          const selection = window.getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          button.textContent = t('请手动复制');
        }
        setTimeout(() => { button.textContent = t('复制'); }, 1800);
      });
    }
    async function refreshProfile() {
      if (refreshingProfile || document.hidden || !personalStatus.getClientRects().length) return;
      refreshingProfile = true;
      try {
        const response = await fetch(fields.dataset.entraStatusUrl, {headers: {'Accept': 'application/json'}});
        if (!response.ok) return;
        const {configured} = await response.json();
        if (typeof configured === 'boolean' && String(configured) !== fields.dataset.hasEntra) {
          fields.dataset.hasEntra = String(configured);
          update();
        }
      } catch { /* Saving also verifies the current profile on the server. */ }
      finally { refreshingProfile = false; }
    }
    fields.addEventListener('source:activated', refreshProfile);
    window.addEventListener('focus', refreshProfile);
    document.addEventListener('visibilitychange', refreshProfile);
    form.addEventListener('reset', () => {
      for (const details of fields.querySelectorAll('details')) details.open = false;
      queueMicrotask(update);
    });
    update();
    test.addEventListener('click', async () => {
      const version = revision;
      test.disabled = true;
      result.dataset.error = '0';
      result.textContent = t(mail ? '正在测试邮箱连接…' : '正在读取目录和示例文件…');
      try {
        const response = await fetch(fields.dataset.previewUrl, {method: 'POST', body: new FormData(form)});
        const data = await response.json();
        if (version !== revision) return;
        result.dataset.error = data.ok ? '0' : '1';
        const parts = [];
        if (mail && Number.isInteger(data.messages)) parts.push(t('匹配邮件') + ' ' + data.messages);
        if (Number.isInteger(data.listed)) parts.push(t(mail ? '可导入文档' : '目录文件数') + ' ' + data.listed);
        if (data.sample && !mail) parts.push(data.sample);
        // The listing itself is the only place file names and folders can be seen before a sync.
        const english = window.FOSI18n?.language === 'en';
        const lines = [[...parts, t(data.message)].join(' · ')];
        if (Array.isArray(data.first) && data.first.length) {
          lines.push(t(mail ? '示例' : '清单最前') + (english ? ': ' : '：') + data.first.join(english ? ', ' : '、'));
        }
        if (!mail && Array.isArray(data.folders) && data.folders.length) {
          lines.push(t('文件夹') + (english ? ': ' : '：') + data.folders.map(([name, count]) => name + ' (' + count + ')').join(' · '));
        }
        result.textContent = lines.join('\n');
      } catch {
        if (version === revision) {
          result.dataset.error = '1';
          result.textContent = t('连接测试未完成，请重试。');
        }
      } finally { test.disabled = false; }
    });
  }

  const settings = document.querySelector('[data-sp-settings]');
  settings?.addEventListener('submit', async event => {
    event.preventDefault();
    const error = settings.querySelector('[data-sp-save-error]');
    const submit = settings.querySelector('[type=submit]');
    submit.disabled = true;
    error.hidden = true;
    try {
      const response = await fetch(location.href, {method: 'POST', body: new FormData(settings),
        headers: {'X-Requested-With': 'XMLHttpRequest'}});
      const data = await response.json();
      if (!response.ok) throw new Error(t(data.message));
      if (settings.querySelector('[data-local-folder]')) {
        window.fosToast?.(t('连接配置已保存。'), 'ok');
        document.dispatchEvent(new Event('local-folder:check'));
        document.dispatchEvent(new Event('local-folder:refresh'));
      } else location.reload();
    } catch (exception) {
      error.textContent = exception.message;
      error.hidden = false;
      submit.disabled = false;
    }
  });

  const activity = document.querySelector('[data-sp-activity]');
  if (activity) {
    const workspace = activity.closest('.sp-workspace');
    document.addEventListener('local-folder:refresh', () => schedule(100));
    const save = settings.querySelector('[type=submit]');
    let timer, poll;
    function renderActivity(html, focusAction) {
      const focused = activity.contains(document.activeElement) ? document.activeElement.value : focusAction;
      activity.innerHTML = html;
      const enabled = activity.querySelector('[data-sp-enabled]').dataset.spEnabled === '1';
      const start = settings.elements.sp_start;
      // A later configuration save should respect pause/resume unless the user
      // has already edited the checkbox as part of their draft.
      if (start.checked === start.defaultChecked) start.checked = enabled;
      start.defaultChecked = enabled;
      if (focused && document.activeElement === document.body) {
        const buttons = activity.querySelectorAll('button:enabled');
        const next = Array.from(buttons).find(button => button.value === focused ||
          (focused !== 'sync' && button.value !== 'sync'));
        (next || buttons[0])?.focus({preventScroll: true});
      }
    }
    function schedule(delay = activity.querySelector('[data-sp-busy="1"]') ? 3000 : 30000) {
      clearTimeout(timer);
      timer = setTimeout(refresh, delay);
    }
    async function refresh() {
      if (document.hidden) { schedule(); return; }
      const request = new AbortController();
      poll = request;
      try {
        const response = await fetch(activity.dataset.spActivity, {signal: request.signal});
        if (!response.ok || response.redirected) return;
        const html = await response.text();
        if (!request.signal.aborted) renderActivity(html);
      } catch { /* Keep the last visible run until the connection returns. */ }
      finally { if (!request.signal.aborted) schedule(); }
    }
    workspace.addEventListener('submit', async event => {
      const form = event.target;
      if (!form.matches('.sp-actions') || !event.submitter) return;
      event.preventDefault();
      if (save.disabled) return;
      const action = event.submitter.value;
      const focusAction = form.contains(document.activeElement) ? action : null;
      // These controls submit only their own action, CSRF token and optional
      // remote ID. Unsaved connection settings never leave their separate form.
      const body = new FormData(form);
      body.set('action', action);
      clearTimeout(timer);
      poll?.abort();
      const controls = workspace.querySelectorAll('.sp-actions button:enabled, [data-sp-settings] [type=submit]:enabled');
      controls.forEach(button => { button.disabled = true; });
      try {
        const response = await fetch(form.getAttribute('action') || location.pathname, {method: 'POST', body,
          headers: {'X-Requested-With': 'XMLHttpRequest'}});
        const data = await response.json();
        if (!response.ok || !data.ok) {
          window.fosToast?.(t(data.message || '请求失败，请重试。'), 'err');
          return;
        }
        renderActivity(data.activity_html, action === 'restore_file' ? null : focusAction);
        if (action === 'sync' || action === 'resume') document.dispatchEvent(new Event('local-folder:check'));
        if (action === 'restore_file') {
          const panel = form.closest('[data-sp-excluded]');
          form.remove();
          if (!panel.querySelector('form')) panel.remove();
          else if (focusAction && document.activeElement === document.body) panel.querySelector('summary').focus({preventScroll:true});
        }
        window.fosToast?.(t(data.message), 'ok');
      } catch {
        window.fosToast?.(t('请求失败，请重试。'), 'err');
      } finally {
        controls.forEach(button => { button.disabled = false; });
        if (focusAction && form.isConnected && document.activeElement === document.body) {
          event.submitter.focus({preventScroll: true});
        }
        schedule(3000);
      }
    });
    schedule(3000);
  }
})();
