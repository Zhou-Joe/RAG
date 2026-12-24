(() => {
  const t = text => window.FOSI18n?.t(text) || text;
  for (const form of document.querySelectorAll('.mcp-form')) {
    const output = form.querySelector('output');
    const tools = form.querySelector('.mcp-tools');
    const choices = form.querySelector('fieldset');
    const confirm = form.elements.confirm_readonly;
    const save = form.querySelector('[value="save"]');
    const discover = form.querySelector('[value="discover"]');
    const login = form.querySelector('[value="oauth_start"]');
    const cancel = form.querySelector('[data-cancel-oauth]');
    const auth = form.elements.mcp_auth;
    const grant = form.elements.oauth_grant;
    const callback = form.querySelector('[data-callback]');
    callback.textContent = new URL(callback.dataset.callback, location.origin).href;
    function updateMode() {
      const oauth = auth.value === 'oauth';
      const manual = form.querySelector('[data-manual]');
      manual.hidden = oauth;
      for (const input of manual.querySelectorAll('input')) input.disabled = oauth;
      form.querySelector('[data-oauth]').hidden = !oauth;
      form.querySelector('[data-plaud-hint]').hidden = form.elements.url.value.trim() !== 'https://mcp.plaud.ai/mcp';
      login.hidden = !oauth;
      login.disabled = !!pending;
      discover.hidden = oauth && !grant.value && !form.hasAttribute('data-linked-oauth');
      cancel.hidden = true;
    }
    const previous = new Set(Array.from(form.querySelectorAll('.mcp-saved li'), el => el.textContent));
    const dialog = form.closest('dialog[data-mcp-inline]');
    const close = dialog?.querySelector('[data-mcp-close]');
    let pending = null;
    updateMode();
    function resetTools() {
      pending?.abort();
      pending = null;
      grant.value = '';
      updateMode();
      discover.disabled = false;
      tools.replaceChildren();
      choices.hidden = true;
      output.textContent = '';
      confirm.checked = false;
      selectionChanged();
    }
    function closeDialog() {
      resetTools();
      form.reset();
      updateMode();
      close.disabled = false;
      dialog.close();
    }
    if (dialog) {
      close.addEventListener('click', closeDialog);
      dialog.addEventListener('cancel', event => {
        event.preventDefault();
        if (!close.disabled) closeDialog();
      });
      window.addEventListener('pagehide', () => {
        if (dialog.open) closeDialog();
      }, {signal:window.FosLibrary?.signal});
    }
    function selectionChanged() {
      const needsConfirmation = !!tools.querySelector('[data-unverified]:checked');
      confirm.parentElement.hidden = !needsConfirmation;
      confirm.required = needsConfirmation;
      save.disabled = !!pending || !tools.querySelector(':checked') || (needsConfirmation && !confirm.checked);
    }
    function showTools(available) {
      tools.replaceChildren();
      for (const tool of available) {
        const row = document.createElement('label');
        row.className = 'mcp-check';
        const input = document.createElement('input');
        input.type = 'checkbox';
        input.name = 'tools';
        input.value = tool.name;
        input.checked = previous.has(tool.name);
        const info = document.createElement('span');
        const name = document.createElement('strong');
        name.translate = false;
        name.textContent = tool.name;
        info.append(name);
        if (!tool.read_only) {
          input.dataset.unverified = '';
          const warning = document.createElement('em');
          warning.textContent = t('未标注权限');
          info.append(warning);
        }
        if (tool.description) {
          const description = document.createElement('small');
          description.translate = false;
          description.textContent = tool.description;
          info.append(description);
        }
        row.append(input, info);
        tools.append(row);
      }
      choices.hidden = false;
      confirm.checked = false;
      selectionChanged();
    }
    form.querySelector('[data-plaud]')?.addEventListener('click', () => {
      form.elements.url.value = 'https://mcp.plaud.ai/mcp';
      if (!form.elements.name.value.trim()) form.elements.name.value = 'PLAUD';
      auth.value = 'oauth';
      form.elements.oauth_client_id.value = form.elements.oauth_scope.value = '';
      form.elements.mcp_token.value = '';
      if (form.elements.allow_private) form.elements.allow_private.checked = false;
      resetTools();
      login.focus();
    });
    cancel.addEventListener('click', resetTools);
    form.addEventListener('input', event => {
      if (event.target.name === 'name') return;
      if (choices.contains(event.target)) {
        if (event.target.matches('[data-unverified]')) confirm.checked = false;
        selectionChanged();
        return;
      }
      resetTools();
    });
    async function post(body, signal) {
      const response = await fetch(form.getAttribute('action'), {
        method: 'POST', body, signal, headers: {'X-Requested-With': 'XMLHttpRequest'},
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(t(data.message || '无法连接 MCP 服务。'));
      return data;
    }
    async function authorize(body, signal) {
      // Open on the user's click. Poll only this site's session so the provider
      // never gets a handle to the parent tab, even across COOP redirects.
      const tab = window.open('about:blank', '_blank');
      if (!tab) throw new Error(t('请允许浏览器打开授权窗口。'));
      tab.opener = null;
      cancel.hidden = false;
      output.textContent = t('正在连接授权服务…');
      try {
        const data = await post(body, signal);
        signal.throwIfAborted();
        const destination = new URL(data.authorize);
        if (destination.protocol !== 'https:' || !data.grant) throw new Error(t('无法连接 MCP 服务。'));
        tab.location.replace(destination.href);
        output.textContent = t('请在新窗口中完成授权。');
        const check = new FormData();
        check.set('csrfmiddlewaretoken', body.get('csrfmiddlewaretoken'));
        check.set('action', 'oauth_status');
        check.set('oauth_grant', data.grant);
        const until = Date.now() + 600000;
        while (Date.now() < until) {
          await new Promise(resolve => setTimeout(resolve, 1500));
          signal.throwIfAborted();
          const status = await post(check, signal);
          signal.throwIfAborted();
          if (status.ready) {
            grant.value = data.grant;
            body.set('oauth_grant', data.grant);
            body.set('action', 'discover');
            output.textContent = t('正在读取工具列表…');
            return;
          }
        }
        throw new Error(t('OAuth 授权已失效，请重新授权。'));
      } finally {
        if (!tab.closed) tab.close();
      }
    }
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (pending) return;
      const action = discover.hidden || event.submitter === login ? 'oauth_start' : event.submitter?.value || 'discover';
      if (action === 'oauth_start') resetTools();
      const controller = new AbortController();
      pending = controller;
      const body = new FormData(form);
      body.set('action', action);
      output.dataset.error = 'false';
      output.textContent = t(action === 'discover' ? '正在读取工具列表…' : '正在保存连接…');
      discover.disabled = save.disabled = login.disabled = true;
      const saving = action === 'save';
      const fields = saving ? form.querySelectorAll('input:not(:disabled),select:not(:disabled),[data-plaud]') : [];
      for (const field of fields) field.disabled = true;
      if (close) close.disabled = saving;
      try {
        if (action === 'oauth_start') await authorize(body, controller.signal);
        const data = await post(body, controller.signal);
        if (pending !== controller) return;
        if (!saving) {
          showTools(data.tools);
          output.textContent = t('连接成功');
        } else if (dialog) {
          if (!data.connection?.id) throw new Error(t('无法连接 MCP 服务。'));
          closeDialog();
          dialog.dispatchEvent(new CustomEvent('mcp:saved', {detail:data.connection}));
        } else {
          form.elements.mcp_token.value = '';
          history.replaceState(null, '', '#mcp-connections');
          location.reload();
        }
      } catch (error) {
        if (pending !== controller) return;
        output.dataset.error = 'true';
        output.textContent = error instanceof SyntaxError ? t('无法连接 MCP 服务。') : error.message;
      } finally {
        for (const field of fields) field.disabled = false;
        if (pending === controller) {
          pending = null;
          if (close) close.disabled = false;
          discover.disabled = false;
          updateMode();
          selectionChanged();
        }
      }
    });
  }
})();
