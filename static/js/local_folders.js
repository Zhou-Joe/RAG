// Only the browser holds the read-only directory grant. The server leases
// each round, so multiple open tabs cannot publish competing revisions.
(() => {
  'use strict';
  const {localSync: url, user} = document.currentScript.dataset;
  const scope = 'engenie.localFolders.' + url + '.' + user;
  const panel = document.querySelector('[data-local-folder][data-source]');
  const t = text => window.FOSI18n?.t(text) || text;
  const supported = window.isSecureContext && typeof window.showDirectoryPicker === 'function';
  const unsupported = '请使用桌面版 Chrome 或 Edge，通过 HTTPS 或 localhost 打开 EnGenie。';
  const reconnect = '请在此浏览器重新连接原文件夹。';
  const active = new Map();
  let dbPromise, current, needsPermission = false, scanning = false, leaving = false;

  function show(root, message, error = false) {
    const output = root.querySelector('[data-local-state]');
    output.textContent = t(message);
    output.toggleAttribute('data-error', error);
  }
  function status(record, message, error = false) {
    if (panel && record.source === Number(panel.dataset.source)) show(panel, message, error);
  }
  function store(operation, key) {
    dbPromise ||= new Promise((resolve, reject) => {
      const request = indexedDB.open(scope, 1);
      request.onupgradeneeded = () => request.result.createObjectStore('folders', {keyPath:'source'});
      request.onerror = () => reject(request.error);
      request.onsuccess = () => resolve(request.result);
    });
    return dbPromise.then(db => new Promise((resolve, reject) => {
      const tx = db.transaction('folders', operation === 'getAll' ? 'readonly' : 'readwrite');
      const records = tx.objectStore('folders');
      const request = operation === 'forget' ? records.get(key.source) : records[operation](key);
      if (operation === 'forget') request.onsuccess = () => {
        if (request.result?.binding === key.binding) records.delete(key.source);
      };
      tx.oncomplete = () => resolve(request.result);
      tx.onabort = () => reject(tx.error);
    }));
  }
  async function remember(record) {
    await store('put', record);
    localStorage.setItem(scope, '1');
  }
  function picker(root) {
    const button = root.querySelector('[data-local-pick]');
    const name = root.querySelector('[data-local-name]');
    let selection, pending;
    function reset() {
      selection = pending = null;
      name.textContent = '';
      button.disabled = !supported;
      show(root, supported ? '尚未选择文件夹' : unsupported, !supported);
    }
    button.addEventListener('click', async () => {
      try {
        const handle = await window.showDirectoryPicker({mode:'read'});
        selection = {handle, binding:crypto.randomUUID()};
        name.textContent = handle.name;
        document.getElementById('kbCreateErr').hidden = true;
        show(root, '已授权只读访问');
      } catch (error) {
        if (error.name !== 'AbortError') show(root, '无法读取文件夹，请重新选择。', true);
      }
    });
    reset();
    return {
      reset,
      prepare(body) {
        if (!selection) {
          button.focus();
          throw new Error(t(supported ? '请选择本机文件夹。' : unsupported));
        }
        pending = selection;
        body.set('local_folder', pending.handle.name);
        body.set('local_binding', pending.binding);
      },
      async remember(source) {
        // The KB already exists. Redirect to its reconnect controls even if
        // browser storage was denied, rather than inviting a duplicate create.
        try { await remember({...pending, source}); } catch { /* Reconnect on the settings page. */ }
      }
    };
  }
  window.EnGenieLocal = {picker};

  function form(record, action, fields = {}) {
    const body = new FormData();
    body.set('csrfmiddlewaretoken', document.querySelector('#logoutForm [name=csrfmiddlewaretoken]').value);
    body.set('source', record.source);
    body.set('account', user);
    body.set('binding', record.binding);
    body.set('action', action);
    for (const [key, value] of Object.entries(fields)) body.set(key, value);
    return body;
  }
  async function send(record, action, fields) {
    const response = await fetch(url, {method:'POST', body:form(record, action, fields), redirect:'error'});
    if (response.status === 404 && action === 'begin') throw new Error(reconnect);
    const data = await response.json();
    if (!data.ok) throw new Error(data.disconnected ? reconnect : data.message || '同步未完成，下次扫描会重试。');
    return data;
  }
  async function* walk(directory, stats, prefix = '') {
    for await (const [name, entry] of directory.entries()) {
      if (leaving) throw new Error('interrupted');
      if (name.startsWith('.') || name.startsWith('~$')) continue;
      if (/[:\\\x00-\x1f]/.test(name) || (prefix + name).length > 4096) { stats.skipped++; continue; }
      if (entry.kind === 'directory') {
        try { yield* walk(entry, stats, prefix + name + '/'); }
        catch (error) { if (leaving || error.name === 'NotAllowedError') throw error; stats.failed++; }
      } else if (/\.(pdf|md|markdown|txt|csv|tsv|xlsx|xlsm|docx|eml|msg|ppt|pptx|jpe?g|png|webp)$/i.test(name)) {
        let file;
        try { file = await entry.getFile(); }
        catch (error) { if (error.name === 'NotAllowedError') throw error; stats.failed++; continue; }
        const limit = /\.pptx?$/i.test(name) ? 100 : 50;
        if (!file.size || file.size > limit * 1024 * 1024) { stats.failed++; continue; }
        yield {file, meta:{path:prefix + name, size:file.size, modified:file.lastModified}};
      } else stats.skipped++;
    }
  }
  async function uploadBatch(record, run, batch, stats) {
    const files = JSON.stringify(batch.map(item => item.meta));
    const {needed} = await send(record, 'plan', {run, files});
    for (const index of needed) {
      if (leaving) return;
      const {file, meta} = batch[index];
      try {
        await send(record, 'upload', {run, entry:JSON.stringify(meta), file});
      } catch (error) {
        // A file can disappear or change after getFile(). Leave the last good
        // version in place and continue with other independent files.
        if (error.name !== 'TypeError' || !navigator.onLine) throw error;
        stats.failed++;
      }
    }
  }
  function refresh() { document.dispatchEvent(new Event('local-folder:refresh')); }
  async function scan(record) {
    const {handle, source} = record;
    const granted = await handle.queryPermission({mode:'read'}) === 'granted';
    if (panel && source === Number(panel.dataset.source)) {
      current = record;
      needsPermission = !granted;
    }
    if (!granted) {
      status(record, '读取权限已失效，请点击重新连接。', true);
      return;
    }
    const {run} = await send(record, 'begin');
    if (!run) { status(record, '已连接此浏览器'); return; }
    active.set(source, {record, run});
    status(record, '正在扫描本机文件夹…');
    refresh();
    try {
      const stats = {failed:0, skipped:0};
      const batch = [];
      for await (const item of walk(handle, stats)) {
        batch.push(item);
        if (batch.length >= 100) await uploadBatch(record, run, batch.splice(0), stats);
      }
      if (batch.length) await uploadBatch(record, run, batch, stats);
      const {counts} = await send(record, 'finish', {run, ...stats});
      status(record, counts.failed ? '部分文件未能同步，下次扫描会重试。' : '已连接此浏览器', !!counts.failed);
    } catch (error) {
      if (!leaving) await send(record, 'interrupt', {run}).catch(() => {});
      throw error;
    } finally {
      active.delete(source);
      refresh();
    }
  }

  async function check() {
    if (scanning || leaving || !navigator.onLine || !supported) return;
    scanning = true;
    try {
      if (!panel && !localStorage.getItem(scope)) return;
      const records = await store('getAll');
      if (panel && !records.some(row => row.source === Number(panel.dataset.source))) show(panel, reconnect);
      for (const record of records) {
        if (leaving) break;
        try { await scan(record); }
        catch (error) {
          if (error.message === reconnect) {
            // Another browser may have taken over or the owner deleted this library.
            if (current === record) current = null;
            await store('forget', record);
          }
          status(record, error.message === reconnect ? reconnect : '同步未完成，下次扫描会重试。', true);
        }
      }
    } catch {
      if (panel) show(panel, '无法保存目录授权，请允许此站点使用浏览器存储。', true);
    } finally { scanning = false; }
  }
  if (panel) {
    const button = panel.querySelector('[data-local-pick]');
    button.disabled = !supported;
    if (!supported) show(panel, unsupported, true);
    button.addEventListener('click', async () => {
      try {
        if (current && needsPermission) {
          if (await current.handle.requestPermission({mode:'read'}) !== 'granted') {
            return show(panel, '请在浏览器的站点设置中允许读取文件夹。', true);
          }
          show(panel, '已授权只读访问');
        } else {
          const handle = await window.showDirectoryPicker({mode:'read'});
          if (handle.name !== panel.dataset.name) return show(panel, '请选择同名文件夹。', true);
          if (!await window.fosConfirm({title:t('重新连接'), message:t('连接后将由此浏览器同步。原浏览器会停止上传，同路径文件将按新版本更新。'),
                                        confirmText:t('重新连接')})) return;
          const record = {source:Number(panel.dataset.source), handle, binding:crypto.randomUUID()};
          await send(record, 'connect', {folder:handle.name});
          await remember(record);
          current = record;
        }
        check();
      } catch (error) {
        if (error.name !== 'AbortError') show(panel, '无法连接，请检查目录权限或在本轮同步结束后重试。', true);
      }
    });
  }
  document.addEventListener('local-folder:check', check);
  window.addEventListener('online', check);
  window.addEventListener('pageshow', () => { leaving = false; check(); });
  window.addEventListener('pagehide', () => {
    leaving = true;
    for (const {record, run} of active.values()) navigator.sendBeacon(url, form(record, 'interrupt', {run}));
  });
  if (supported) {
    setInterval(check, 30000);
    check();
  }
})();
