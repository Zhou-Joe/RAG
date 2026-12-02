(() => {
  const t = text => window.FOSI18n?.t(text) || text;
  for (const fields of document.querySelectorAll('[data-sp-fields]')) {
    const form = fields.closest('form');
    const result = fields.querySelector('[data-sp-result]');
    const test = fields.querySelector('[data-sp-test]');
    const guide = fields.querySelector('[data-sp-guide]');
    let revision = 0;
    function update() {
      revision++;
      result.textContent = '';
      guide.search = '?provider=' + form.elements.sp_provider.value;
      const choices = [form.elements.sp_auth.value, form.elements.sp_layout.value];
      for (const group of fields.querySelectorAll('[data-sp-when]')) {
        group.hidden = group.disabled = !choices.includes(group.dataset.spWhen);
      }
    }
    fields.addEventListener('input', update);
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

  const builder = document.querySelector('[data-sp-package]');
  if (builder) {
    const provider = builder.querySelector('[name=provider]');
    const back = document.querySelector('[data-sp-return]');
    function showProvider() {
      back.search = '?template=sharepoint&provider=' + provider.value;
      for (const group of builder.querySelectorAll('[data-provider]')) {
        group.hidden = group.disabled = group.dataset.provider !== provider.value;
      }
    }
    provider.addEventListener('change', showProvider);
    showProvider();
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
