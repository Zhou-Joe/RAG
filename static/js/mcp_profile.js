(() => {
  const t = text => window.FOSI18n?.t(text) || text;
  for (const form of document.querySelectorAll('.mcp-form')) {
    const output = form.querySelector('output');
    const tools = form.querySelector('.mcp-tools');
    const choices = form.querySelector('fieldset');
    const confirm = form.elements.confirm_readonly;
    const save = form.querySelector('[value="save"]');
    const discover = form.querySelector('[value="discover"]');
    const previous = new Set(Array.from(form.querySelectorAll('.mcp-saved li'), el => el.textContent));
    const dialog = form.closest('dialog[data-mcp-inline]');
    const close = dialog?.querySelector('[data-mcp-close]');
    let pending = null;
    function resetTools() {
      pending?.abort();
      pending = null;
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
    form.addEventListener('input', event => {
      if (event.target.name === 'name') return;
      if (choices.contains(event.target)) {
        if (event.target.matches('[data-unverified]')) confirm.checked = false;
        selectionChanged();
        return;
      }
      resetTools();
    });
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (pending) return;
      const action = event.submitter?.value || 'discover';
      const controller = new AbortController();
      pending = controller;
      const body = new FormData(form);
      body.set('action', action);
      output.dataset.error = 'false';
      output.textContent = t(action === 'discover' ? '正在读取工具列表…' : '正在保存连接…');
      discover.disabled = save.disabled = true;
      const saving = action === 'save';
      const fields = saving ? form.querySelectorAll('input:not(:disabled)') : [];
      for (const field of fields) field.disabled = true;
      if (close) close.disabled = saving;
      try {
        const response = await fetch(form.getAttribute('action'), {
          method: 'POST', body, signal: controller.signal, headers: {'X-Requested-With': 'XMLHttpRequest'},
        });
        const data = await response.json();
        if (pending !== controller) return;
        if (!response.ok || !data.ok) throw new Error(t(data.message || '无法连接 MCP 服务。'));
        if (action === 'discover') {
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
          selectionChanged();
        }
      }
    });
  }
})();
