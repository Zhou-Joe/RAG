(() => {
  const t = value => window.FOSI18n?.t(value) || value;
  function submissionError(response) {
    if (!response) return t('未能取得最新方案，请检查网络后重试。');
    const status = response.status;
    if (response.ok) return t('未收到方案页面，请检查登录状态和应用地址。');
    let reason = '方案服务暂时无法响应，请稍后重试。';
    if (status === 401 || status === 403) reason = '请检查登录状态和跨库分析权限。';
    if (status === 404 || status === 405) reason = '找不到方案提交地址，请重新打开跨库分析页面。';
    if (status === 408 || status === 504) reason = '请求超时，请先查看草稿，避免重复提交。';
    return t(reason) + ' (HTTP ' + status + ')';
  }
  function bind(page) {
    const compose = page.querySelector('#dgCompose');
    const checkboxes = [...compose.querySelectorAll('[name=libraries]')];
    const message = compose.elements.message;
    const review = [...page.querySelectorAll('#dgReviewActions button')];
    const original = JSON.parse(page.querySelector('#dgSourceIds').textContent);
    const hint = page.querySelector('#dgWork');
    let busy = false;
    const manual = page.querySelector('#dgManual'), chat = page.querySelector('#dgChat');
    const mode = page.querySelector('#dgMode');
    function edit(open) {
      manual.hidden = manual.disabled = !open;
      chat.hidden = chat.disabled = open;
      compose.elements.namedItem('action').value = open ? 'manual' : 'talk';
      mode.setAttribute('aria-expanded', String(open));
      mode.textContent = t(open ? '返回设计对话' : '手动编辑方案');
      changed();
      (open ? manual.querySelector('input') : message).focus();
    }
    mode.addEventListener('click', () => edit(manual.hidden));
    function changed() {
      const selected = checkboxes.filter(input => input.checked);
      page.querySelector('#dgSelected').textContent = ' · ' + selected.length;
      const dirty = !manual.hidden || message.value.trim() || selected.length !== original.length ||
        selected.some(input => !original.includes(input.value));
      for (const button of review) button.disabled = busy || !!dirty;
    }
    compose.addEventListener('input', changed);
    page.querySelector('#dgFilter').addEventListener('input', event => {
      const text = event.target.value.trim().toLocaleLowerCase();
      for (const input of checkboxes) {
        const label = input.closest('label');
        label.parentElement.hidden = !label.textContent.toLocaleLowerCase().includes(text);
      }
    });
    page.querySelector('[data-dg-example]')?.addEventListener('click', () => {
      message.value = t('每天早上八点对比收入库和成本库，按项目各写一行，列出收入、成本和差额。');
      message.focus(); changed();
    });
    page.querySelector('#dgCorrect')?.addEventListener('click', event => {
      event.preventDefault(); edit(false);
    });
    message.addEventListener('keydown', event => {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') compose.requestSubmit();
    });
    function ready() {
      busy = false; page.removeAttribute('aria-busy');
      for (const button of page.querySelectorAll('form button')) button.disabled = false;
      changed();
    }
    for (const form of page.querySelectorAll('form')) form.addEventListener('submit', async event => {
      if (busy) { event.preventDefault(); return; }
      const action = form.elements.namedItem('action').value;
      const data = new FormData(form);
      busy = true; page.setAttribute('aria-busy','true');
      for (const button of page.querySelectorAll('form button')) button.disabled = true;
      hint.classList.remove('dg-error');
      hint.textContent = t({manual:'正在保存方案…',talk:'EnGenie 正在设计方案…',preview:'正在读取来源并预览，不会写入记录…',apply:'正在保存方案…'}[action]);
      form.append(hint);
      if (action === 'apply' || !window.fetch) return;
      event.preventDefault();
      // Keep the message visible while the model is working; the server owns the revision and transcript.
      const editables = [...compose.querySelectorAll('textarea,input:not([type=hidden]),select')];
      for (const field of editables) field.disabled = true;
      let response;
      try {
        response = await fetch(form.getAttribute('action'), {method:'POST', body:data, credentials:'same-origin'});
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        const fresh = doc.querySelector('.dg-designer');
        const resultForm = fresh?.querySelector('#dgCompose');
        if (!resultForm) throw new Error('Missing design form');
        // Also retain the canonical draft URL when a failed first turn has already allocated a draft.
        const canonical = new URL(resultForm.getAttribute('action'),location.href);
        if (canonical.origin === location.origin) history.replaceState(null,'',canonical.pathname+canonical.search);
        page.replaceWith(fresh); bind(fresh); window.FOSI18n?.render(fresh);
        const focus = fresh.querySelector('.dg-error,[aria-invalid=true]') ||
          fresh.querySelector(action === 'preview' ? '#dgPreviewTitle' : '.dg-proposal:has(#dgReviewActions) h2') ||
          fresh.querySelector('#id_message');
        focus?.focus();
      } catch {
        for (const field of editables) field.disabled = false;
        ready();
        hint.classList.add('dg-error');
        hint.textContent = submissionError(response);
        hint.scrollIntoView({block:'nearest'});
      }
    });
    ready();
  }
  const page = document.querySelector('.dg-designer');
  if (page) bind(page);
  window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
})();
