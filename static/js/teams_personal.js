(() => {
  const root = document.querySelector('.teams-personal');
  if (!root) return;
  const t = text => window.FOSI18n?.t(text) || text;
  const q = selector => root.querySelector(selector);
  const area = q('[data-chats]');
  const recent = q('[data-recent]');
  const result = q('[data-result]');
  let state = {}, busy = false, timer;
  const choices = new Map();
  const selection = () => new Set(area.value.split('\n').map(id => id.trim()).filter(Boolean));

  function controls() {
    const selected = selection(), saved = state.chats || [];
    const dirty = saved.length !== selected.size || saved.some(id => !selected.has(id));
    q('[data-count]').textContent = selected.size;
    root.querySelectorAll('button, input, textarea').forEach(el => { el.disabled = busy; });
    q('[data-act=chats]').disabled = busy || !dirty;
    q('[data-act=check]').disabled = busy || dirty || !saved.length;
  }

  function renderChats() {
    const selected = selection();
    const rows = document.createDocumentFragment();
    for (const id of new Set([...selected, ...choices.keys()])) {
      const row = choices.get(id);
      const label = document.createElement('label');
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.value = id;
      box.checked = selected.has(id);
      const name = document.createElement('span');
      name.translate = false;
      name.textContent = row?.name && row.name !== '（无名称）' ? row.name : id;
      label.append(box, name);
      const kind = {group: '群聊', oneonone: '私聊', meeting: '会议'}[row?.type?.toLowerCase()];
      if (kind) {
        const tag = document.createElement('small');
        tag.textContent = t(kind);
        label.append(tag);
      }
      rows.append(label);
    }
    recent.replaceChildren(rows);
  }

  recent.addEventListener('change', event => {
    const ids = selection(), box = event.target;
    if (box.checked) ids.add(box.value);
    else ids.delete(box.value);
    area.value = [...ids].join('\n');
    result.textContent = '';
    controls();
  });
  area.addEventListener('input', () => {
    result.textContent = '';
    renderChats();
    controls();
  });

  function display(data, action) {
    const pending = data.signin, signed = data.signed_in && !pending;
    const connected = data.connected || signed;
    q('[data-status]').textContent = t(pending ? '等待登录…' : signed ? '已登录' :
      data.installed ? '未登录' : '服务器尚未安装 Teams 命令行工具，请联系管理员。');
    q('[data-account]').textContent = connected ? data.account : '';
    q('[data-act=start]').hidden = !data.installed || !!connected || !!pending;
    const signout = q('[data-act=signout]');
    signout.hidden = !pending && !connected;
    signout.textContent = t(pending ? '取消登录' : '退出登录');
    q('[data-code]').hidden = !pending;
    q('[data-user-code]').textContent = pending?.user_code || '';
    const link = q('[data-url]');
    link.removeAttribute('href');
    if (/^https:\/\/([a-z0-9-]+\.)*(microsoft\.com|microsoftonline\.com)\//i.test(pending?.verification_uri)) {
      link.href = pending.verification_uri;
    }
    if (!pending && (data.error || data.last?.ok === false)) {
      q('[data-error]').textContent = t(data.error || data.last.message);
    }

    q('[data-act=list]').hidden = !signed;
    q('[data-picker]').hidden = !signed;
    if (!signed || state.account !== data.account || !state.signed_in) {
      choices.clear();
      q('[data-empty]').hidden = true;
      q('details').open = false;
      area.value = signed ? data.chats.join('\n') : '';
      result.textContent = '';
    }
    if (signed && action === 'chats') {
      area.value = data.chats.join('\n');
      result.textContent = t(data.chats.length ? '已保存聊天选择。' : '已停止所有聊天中的唤起。');
      result.classList.remove('tp-error');
    }
    if (signed && data.recent) {
      choices.clear();
      data.recent.forEach(row => choices.set(row.id, row));
      q('[data-empty]').hidden = !!data.recent.length;
    }
    if (signed && data.unreadable) {
      result.classList.toggle('tp-error', !!data.unreadable.length);
      result.textContent = data.unreadable.length
        ? t('以下聊天无法读取。') + ' ' + data.unreadable.map(id => choices.get(id)?.name || id).join(', ')
        : t('已确认可读取所有选中的聊天。');
    }
    state = data;
    renderChats();
  }

  async function update(action = 'refresh') {
    if (busy) return;
    busy = true;
    clearTimeout(timer);
    controls();
    q('[data-error]').textContent = '';
    q('[data-act=refresh]').hidden = true;
    const options = {cache: 'no-store'};
    if (action !== 'refresh') {
      options.method = 'POST';
      options.body = new FormData();
      options.body.set('csrfmiddlewaretoken', root.dataset.csrf);
      options.body.set('action', action);
      if (action === 'chats') options.body.set('chats', [...selection()].join('\n'));
    }
    try {
      const response = await fetch(root.dataset.api, options);
      const data = await response.json();
      if (!response.ok || !data.ok) {
        if (response.status === 409 && state.signin) {
          display({ok: true, installed: true, signed_in: false, chats: []}, 'refresh');
        }
        throw new Error(t(data.message || '操作失败，请重试。'));
      }
      display(data, action);
    } catch (err) {
      const message = err instanceof SyntaxError || err instanceof TypeError
        ? t('无法连接到服务器，请检查登录状态并重试。') : err.message;
      if (state.signed_in && ['list', 'chats', 'check'].includes(action)) {
        result.classList.add('tp-error');
        result.textContent = message;
      } else {
        q('[data-error]').textContent = message;
        q('[data-act=refresh]').hidden = false;
        if (!state.ok) q('[data-status]').textContent = '';
      }
    } finally {
      busy = false;
      controls();
      if (state.signin && !document.hidden) timer = setTimeout(() => update(), 3000);
    }
  }

  root.querySelectorAll('[data-act]').forEach(button => {
    button.addEventListener('click', () => {
      const action = button.dataset.act;
      if (action === 'signout' && !state.signin && (state.signed_in || state.connected) &&
          !confirm(t('退出后，所有选中的聊天将停止响应。确定退出 Teams 吗？'))) return;
      update(action);
    });
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) clearTimeout(timer);
    else if (state.signin) update();
  });
  update();
})();
