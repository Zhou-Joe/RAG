(() => {
  const t = text => window.FOSI18n?.t(text) || text;
  for (const fields of document.querySelectorAll('[data-sp-fields]')) {
    const form = fields.closest('form');
    const result = fields.querySelector('[data-sp-result]');
    const test = fields.querySelector('[data-sp-test]');
    const profile = fields.querySelector('[data-sp-profile]');
    const appInputs = fields.querySelector('[data-sp-app-inputs]');
    let revision = 0;
    let checkingProfile = false;
    function update() {
      revision++;
      result.textContent = '';
      const choices = [form.elements.sp_auth.value, form.elements.sp_layout.value];
      for (const group of fields.querySelectorAll('[data-sp-when]')) {
        group.hidden = group.disabled = !choices.includes(group.dataset.spWhen);
      }
      const personal = form.elements.sp_entra_scope.value === 'personal';
      const saved = fields.dataset.hasEntra === 'true';
      fields.querySelector('[data-sp-personal]').hidden = !personal;
      fields.querySelector('[data-sp-saved]').hidden = !saved;
      fields.querySelector('[data-sp-first]').hidden = saved;
      appInputs.hidden = appInputs.disabled = personal && saved;
      const secret = form.elements.sp_secret;
      secret.placeholder = !personal && secret.dataset.hasLocalSecret === 'true' ? t('已保存，留空保留') : '';
    }
    fields.addEventListener('input', update);
    profile.addEventListener('click', () => { checkingProfile = true; });
    async function refreshProfile() {
      if (!checkingProfile || document.hidden) return;
      checkingProfile = false;
      try {
        const response = await fetch(fields.dataset.entraStatusUrl, {headers: {'Accept': 'application/json'}});
        if (!response.ok) return;
        const {configured} = await response.json();
        if (typeof configured === 'boolean' && String(configured) !== fields.dataset.hasEntra) {
          fields.dataset.hasEntra = String(configured);
          update();
        }
      } catch { /* Saving also verifies the current profile on the server. */ }
    }
    window.addEventListener('focus', refreshProfile);
    document.addEventListener('visibilitychange', refreshProfile);
    form.addEventListener('reset', () => {
      const identity = fields.querySelector('[data-sp-identity]');
      if (identity) identity.open = false;
      queueMicrotask(update);
    });
    update();
    test.addEventListener('click', async () => {
      const version = revision;
      test.disabled = true;
      result.dataset.error = '0';
      result.textContent = t('正在读取目录和示例文件…');
      try {
        const response = await fetch(fields.dataset.previewUrl, {method: 'POST', body: new FormData(form)});
        const data = await response.json();
        if (version !== revision) return;
        result.dataset.error = data.ok ? '0' : '1';
        const parts = [];
        if (Number.isInteger(data.listed)) parts.push(t('目录文件数') + ' ' + data.listed);
        if (data.sample) parts.push(data.sample);
        result.textContent = [...parts, t(data.message)].join(' · ');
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
      location.reload();
    } catch (exception) {
      error.textContent = exception.message;
      error.hidden = false;
      submit.disabled = false;
    }
  });

  const activity = document.querySelector('[data-sp-activity]');
  if (activity) {
    async function refresh() {
      if (!document.hidden) {
        try {
          const response = await fetch(activity.dataset.spActivity);
          if (response.ok && !response.redirected) activity.innerHTML = await response.text();
        } catch { /* Keep the last visible run until the connection returns. */ }
      }
      setTimeout(refresh, activity.querySelector('[data-sp-busy="1"]') ? 3000 : 30000);
    }
    setTimeout(refresh, 3000);
  }
})();
