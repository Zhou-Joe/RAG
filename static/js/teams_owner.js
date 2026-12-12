(() => {
  const root = document.querySelector('.teams-owner');
  if (!root) return;
  const t = text => window.FOSI18n?.t(text) || text;
  const api = root.dataset.api;
  const csrf = root.dataset.csrf;
  const q = selector => root.querySelector(selector);
  const out = q('[data-out]');
  const area = q('[data-chats]');
  let poll, revision = 0;

  const say = text => { out.textContent = text; };

  async function call(action, fields = {}) {
    const body = new FormData();
    body.set('csrfmiddlewaretoken', csrf);
    if (action) body.set('action', action);
    for (const [key, value] of Object.entries(fields)) body.set(key, value);
    const response = await fetch(api, {method: action ? 'POST' : 'GET', body: action ? body : undefined, cache: 'no-store'});
    const data = await response.json();
    if (!response.ok) throw new Error(t(data.message || '操作没有完成，请稍后重试。'));
    return data;
  }

  function link(node, url) {
    // The server only ever names a Microsoft sign-in page; never follow anything else from an answer.
    if (/^https:\/\/([a-z0-9-]+\.)*(microsoft\.com|microsoftonline\.com)\//i.test(url || '')) node.href = url;
    else node.removeAttribute('href');
    node.textContent = url;
  }

  function show(rows, listed) {
    const table = q('[data-recent]');
    const body = table.tBodies[0];
    table.hidden = !rows.length;
    body.replaceChildren();
    for (const row of rows.slice(0, 50)) {
      const tr = document.createElement('tr');
      for (const value of [row.name, row.type]) {
        const cell = document.createElement('td');
        cell.textContent = value;
        tr.append(cell);
      }
      const cell = document.createElement('td');
      const code = document.createElement('code');
      code.translate = 'no';
      code.textContent = row.id;
      cell.append(code);
      tr.append(cell);
      const action = document.createElement('td');
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn outline sm';
      button.textContent = t(listed.has(row.id) ? '已在清单中' : '加入清单');
      button.disabled = listed.has(row.id);
      button.addEventListener('click', () => {
        area.value = [...area.value.split('\n').filter(Boolean), row.id].join('\n');
        button.textContent = t('加入清单后请保存');
        button.disabled = true;
      });
      action.append(button);
      tr.append(action);
      body.append(tr);
    }
  }

  function display(data) {
    q('[data-owner]').textContent = data.owner || t('未设置。请在工作站的应用设置页添加 FOS_TEAMS_OWNER_EMAIL，然后重新部署。');
    q('[data-cli]').textContent = data.installed ? (data.version || t('已安装')) : t('未安装。镜像构建时没能下载，本人账号通道用不了。');
    q('[data-signed]').textContent = data.signin ? t('等待登录…') : data.signed_in ? t('已登录为') + ' ' + data.account : data.error || t('未登录');
    q('[data-act=signout]').hidden = !(data.signed_in || data.signin);
    q('[data-act=bind]').disabled = !data.signed_in;
    q('[data-bound]').textContent = data.bound || t('未绑定');
    q('[data-code]').hidden = !data.signin;
    if (data.signin) {
      link(q('[data-url]'), data.signin.verification_uri);
      q('[data-user-code]').textContent = data.signin.user_code;
    }
    const last = q('[data-last]');
    last.hidden = !data.last || !!data.signin;
    last.textContent = data.last ? t('上次登录') + '：' + data.last.message : '';
    if (document.activeElement !== area) area.value = (data.chats || []).join('\n');
    if (data.recent) show(data.recent, new Set(data.chats || []));
    // What the last check found stays until the list is saved again.
    if (data.unreadable !== undefined) {
      const check = q('[data-check]');
      check.hidden = false;
      check.textContent = data.unreadable.length
        ? t('读不到这些聊天，请从清单里删掉：') + data.unreadable.join('，')
        : t('清单里的聊天都能读。');
    }
    return data;
  }

  function schedule(delay) {
    clearTimeout(poll);
    poll = setTimeout(refresh, delay);
  }

  async function refresh() {
    if (document.hidden) return;
    try {
      schedule(display(await call()).signin ? 3000 : 15000);
    } catch (error) {
      say(error.message);
      schedule(5000);
    }
  }

  async function run(action, fields) {
    const version = ++revision;
    clearTimeout(poll);
    const buttons = [...root.querySelectorAll('button[data-act]')];
    for (const button of buttons) if (!button.disabled) button.disabled = true;
    try {
      const data = await call(action, fields);
      if (version !== revision) return;
      display(data);
      if (action === 'chats') q('[data-check]').hidden = true;
      say(action === 'chats' ? t('清单已保存。') : action === 'bind' ? t('已绑定。') : '');
    } catch (error) {
      if (version === revision) say(error.message);
    } finally {
      if (version === revision) {
        for (const button of buttons) button.disabled = false;
        schedule(5000);
      }
    }
  }

  root.addEventListener('click', event => {
    const button = event.target.closest('[data-act]');
    if (!button) return;
    const action = button.dataset.act;
    if (action === 'signout' && !confirm(t('退出后，监听清单里的聊天将不再回答，直到重新登录。确定退出？'))) return;
    run(action, action === 'chats' ? {chats: area.value} : {});
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
  refresh();
})();
