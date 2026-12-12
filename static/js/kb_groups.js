(() => {
  let panel = document.getElementById('kbCatalogPanel');
  if (!panel) return;
  const t = text => window.FOSI18n?.t(text) || text;
  const error = document.getElementById('catalogError');
  const create = document.getElementById('openKbCreate');
  const createForm = document.getElementById('kbCreateForm');
  const headers = {'X-Requested-With': 'XMLHttpRequest'};
  const groupOf = href => new URL(href).searchParams.get('group') || '';
  let pending = null;

  function sessionExpired() {
    panel.hidden = true;
    error.querySelector('span').textContent = t('会话已失效，请重新登录。');
    error.querySelector('button').hidden = true;
    error.querySelector('a').hidden = false;
    error.hidden = false;
    return false;
  }

  function updateURL(group, mode) {
    const url = new URL(location.href);
    if (group) url.searchParams.set('group', group);
    else url.searchParams.delete('group');
    if (url.href !== location.href) history[mode](history.state, '', url);
  }

  function install(fresh) {
    const focusTab = panel.querySelector('.kb-groups :focus');
    panel.replaceWith(fresh);
    panel = fresh;
    initDialog();
    const groupField = createForm.elements.namedItem('catalog_group');
    groupField.defaultValue = groupField.value = panel.dataset.group;
    const ready = panel.querySelectorAll('[name=libraries]').length >= 2;
    createForm.querySelector('[data-design-url]').disabled = !ready;
    createForm.querySelector('[data-cross-ready]').hidden = !ready;
    createForm.querySelector('[data-cross-unavailable]').hidden = ready;
    window.FOSI18n?.render(panel);
    window.KBAccessFields?.initSections();
    document.dispatchEvent(new CustomEvent('kb-libraries-changed'));
    if (focusTab) panel.querySelector('.kb-group-tab[aria-current]')?.focus({preventScroll: true});
  }

  async function navigate(group, mode = 'pushState', saved = false) {
    pending?.controller.abort();
    const request = pending = {group, mode, controller: new AbortController()};
    const timeout = setTimeout(() => request.controller.abort(), 30000);
    const url = new URL(location.pathname, location.origin);
    url.searchParams.set('_fragment', 'catalog');
    if (group) url.searchParams.set('group', group);
    error.hidden = true;
    create.disabled = true;
    panel.setAttribute('aria-busy', 'true');
    const target = [...panel.querySelectorAll('.kb-group-tab')].find(a => groupOf(a.href) === group);
    target?.setAttribute('data-loading', '');
    try {
      const response = await fetch(url, {headers, cache: 'no-store', signal: request.controller.signal});
      if (pending !== request) return false;
      if (response.redirected || response.status === 401 || response.status === 403) return sessionExpired();
      if (response.status === 404 && group) {
        if (await navigate('', 'replaceState')) {
          window.fosToast?.(t('该分组已不可用，已返回全部知识库。'), 'info');
        }
        return false;
      }
      if (!response.ok) throw new Error();
      const html = await response.text();
      if (pending !== request) return false;
      const fresh = new DOMParser().parseFromString(html, 'text/html').getElementById('kbCatalogPanel');
      if (!fresh || fresh.dataset.group !== group) throw new Error();
      if (fresh.dataset.owner !== panel.dataset.owner) return sessionExpired();
      updateURL(group, mode);
      install(fresh);
      return true;
    } catch (e) {
      if (pending !== request) return false;
      // Keep the existing list and its URL together even if a history navigation failed.
      updateURL(panel.dataset.group, 'replaceState');
      error.querySelector('span').textContent = t(saved ? '已保存，但未能刷新知识库列表。' : '刷新知识库列表失败');
      error.querySelector('button').hidden = false;
      error.querySelector('a').hidden = true;
      error.querySelector('button').onclick = () => navigate(group, mode, saved);
      error.hidden = false;
      return false;
    } finally {
      clearTimeout(timeout);
      target?.removeAttribute('data-loading');
      if (pending === request) {
        pending = null;
        create.disabled = panel.hidden;
        panel.removeAttribute('aria-busy');
      }
    }
  }

  // A pin can finish while another tab is loading. Refresh the latest requested tab.
  window.refreshLibrarySections = () =>
    navigate(pending?.group ?? groupOf(location.href), pending?.mode || 'replaceState', true);
  document.addEventListener('click', event => {
    const tab = event.target.closest('.kb-group-tab');
    if (!tab || !panel.contains(tab) || event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || tab.target) return;
    event.preventDefault();
    const group = groupOf(tab.href);
    if (group !== panel.dataset.group || pending || !error.hidden) navigate(group);
  });
  window.addEventListener('popstate', () => {
    const group = groupOf(location.href);
    if (pending || group !== panel.dataset.group) navigate(group, 'replaceState');
  });

  function initDialog() {
    const dialog = panel.querySelector('#kbGroupDialog');
    const form = dialog.querySelector('form');
    const name = form.elements.namedItem('name');
    const boxes = [...form.querySelectorAll('[name=libraries]')];
    const search = form.querySelector('[type=search]');
    const remove = form.querySelector('[data-delete-group]');
    const alert = form.querySelector('[role=alert]');
    let saving = false;
    for (const button of panel.querySelectorAll('[data-group-open]')) {
      button.addEventListener('click', () => {
        if (pending) return;
        const edit = button.dataset.groupOpen === 'edit';
        form.action = edit ? form.dataset.edit : form.dataset.new;
        name.value = edit ? form.dataset.name : '';
        search.value = '';
        remove.hidden = !edit;
        alert.hidden = true;
        boxes.forEach(box => {
          box.checked = edit && box.hasAttribute('data-member');
          box.closest('label').hidden = false;
        });
        dialog.showModal();
        name.focus();
      });
    }
    search.addEventListener('input', () => {
      const query = search.value.trim().toLocaleLowerCase();
      boxes.forEach(box => {
        const label = box.closest('label');
        label.hidden = !label.textContent.toLocaleLowerCase().includes(query);
      });
    });
    async function save(target) {
      if (saving) return;
      saving = true;
      alert.hidden = true;
      const body = new FormData(target);
      if (target === form) {
        body.set('library_ids', JSON.stringify(body.getAll('libraries')));
        body.delete('libraries');
      }
      form.inert = true;
      try {
        const action = target.getAttribute('action');
        const response = await fetch(action, {method: 'POST', headers, body});
        const data = await response.json();
        if (!dialog.isConnected) return;
        if (!response.ok || !data.ok) {
          alert.textContent = t(data.message || '保存失败');
          alert.hidden = false;
          return;
        }
        dialog.close();
        await navigate(data.group, action === form.dataset.new ? 'pushState' : 'replaceState', true);
      } catch {
        alert.textContent = t('保存失败');
        alert.hidden = false;
      } finally {
        form.inert = false;
        saving = false;
      }
    }
    dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
    form.addEventListener('submit', event => {
      event.preventDefault();
      save(form);
    });
    remove.addEventListener('click', async () => {
      const deletion = dialog.querySelector('[data-group-delete-form]');
      if (deletion && await window.fosConfirm({title: t('删除分组'), message: t(deletion.dataset.confirm),
                                              confirmText: t('删除'), danger: true})) save(deletion);
    });
    form.querySelector('[data-close-group]').addEventListener('click', () => dialog.close());
  }
  initDialog();
})();
