(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const panel = $('docFolders'), list = $('docList');
  if (!panel || !list) return;
  const signal = window.FosLibrary?.signal;
  const t = text => window.FOSI18n?.t(text) || text;
  const path = $('docFolderPath'), folderList = $('docFolderList'), template = $('docFolderRow');
  const dialog = $('docFolderDialog'), selectAll = $('selectAllDocEntries');
  const selected = {folders: new Set(), entries: new Set(), documents: new Set()};
  let folders = new Map(), current = '', filing = JSON.parse($('documentFiling').textContent);
  let boxes = [], version = '';

  function ancestors(id) {
    const result = [];
    while (id && folders.has(id)) {
      const node = folders.get(id);
      result.unshift(node);
      id = node.parent;
    }
    return result;
  }
  function fullName(id) {
    return [t('根目录'), ...ancestors(id).map(node => node.name)].join(' / ');
  }
  function drawPath() {
    path.replaceChildren();
    for (const node of [{id:'', name:t('根目录')}, ...ancestors(current)]) {
      if (node.id) path.append(template.content.querySelector('.ic').cloneNode(true));
      const active = node.id === current;
      const link = document.createElement(active ? 'span' : 'button');
      if (active) link.setAttribute('aria-current', 'page');
      else { link.type = 'button'; link.dataset.parentFolder = node.id; }
      link.translate = false;
      link.textContent = node.name;
      path.append(link);
    }
  }
  function checkbox(box, category, id, name) {
    box.value = id;
    box.dataset.selection = category;
    box.setAttribute('aria-label', t('选择') + ' ' + name);
    boxes.push(box);
  }
  function fileBox(row, category, cls, id) {
    let box = row.querySelector(':scope > .' + cls);
    if (!box) {
      box = document.createElement('input');
      box.type = 'checkbox';
      box.className = cls;
      row.prepend(box);
    }
    checkbox(box, category, id, row.querySelector('.doc-name-text').textContent.trim());
  }
  function drawFolders(children, counts) {
    const next = JSON.stringify([current, children, children.map(child => counts.get(child.id))]);
    if (next !== version) {
      version = next;
      folderList.replaceChildren();
      for (const folder of children) {
        const row = template.content.firstElementChild.cloneNode(true);
        const open = row.querySelector('button');
        open.dataset.openFolder = folder.id;
        open.translate = false;
        open.title = open.querySelector('span').textContent = folder.name;
        row.querySelector('small').textContent = (counts.get(folder.id) || 0) + ' ' + t('项');
        folderList.append(row);
      }
    }
    if (dialog) [...folderList.children].forEach((row, i) =>
      checkbox(row.querySelector('input'), 'folders', children[i].id, children[i].name));
  }
  function clearSelection() {
    Object.values(selected).forEach(set => set.clear());
    for (const box of boxes) box.checked = box.indeterminate = false;
  }
  function selectedCount() {
    return selected.folders.size + selected.entries.size + selected.documents.size;
  }
  function updateSelection() {
    if (!dialog) return;
    const count = selectedCount();
    const whole = selected.folders.size + selected.entries.size;
    let total = 0;
    for (const box of boxes) {
      const kind = box.dataset.selection;
      if (kind !== 'documents') total++;
      box.checked = selected[kind].has(box.value);
      if (kind === 'entries') box.indeterminate = false;
      if (kind === 'documents') {
        const entry = box.closest('[data-entry-id]');
        if (selected.entries.has(entry.dataset.entryId)) box.checked = true;
        else if (box.checked) entry.querySelector('.doc-entry-select').indeterminate = true;
      }
    }
    selectAll.checked = total > 0 && whole === total;
    selectAll.indeterminate = !!count && !selectAll.checked;
    $('docFolderSelection').hidden = !total;
    $('docFolderCount').textContent = count ? t('已选择') + ' ' + count : '';
    $('renameDocFolder').hidden = count !== 1 || !selected.folders.size;
    $('moveDocSelection').hidden = !count || !!selected.documents.size;
    $('deleteDocSelection').hidden = !count;
    $('docFolderGroupHint').hidden = !selected.documents.size;
  }
  function select(event) {
    const box = event.target;
    if (box === selectAll) {
      clearSelection();
      if (box.checked) for (const item of boxes) {
        const kind = item.dataset.selection;
        if (kind !== 'documents') selected[kind].add(item.value);
      }
    } else if (box.dataset.selection) {
      const kind = box.dataset.selection;
      if (kind === 'folders') {
        if (box.checked) selected.folders.add(box.value);
        else selected.folders.delete(box.value);
      } else {
        const row = box.closest('[data-entry-id]'), key = row.dataset.entryId;
        const sources = [...row.querySelectorAll('.doc-source-select')];
        const whole = kind === 'entries' ? box.checked : sources.every(input => input.checked);
        if (whole) selected.entries.add(key);
        else selected.entries.delete(key);
        for (const source of sources) {
          if (kind === 'documents' && !whole && source.checked) selected.documents.add(source.value);
          else selected.documents.delete(source.value);
        }
      }
    } else return;
    updateSelection();
  }
  function setLocation(id, replace = false) {
    const url = new URL(location.href);
    if (id) url.searchParams.set('folder', id);
    else url.searchParams.delete('folder');
    history[replace ? 'replaceState' : 'pushState'](history.state, '', url);
  }
  function render() {
    folders = new Map(filing.folders.map(folder => [folder.id, folder]));
    let id = new URL(location.href).searchParams.get('folder') || '';
    if (id && !folders.has(id)) {
      id = '';
      setLocation('', true);
    }
    if (id !== current) clearSelection();
    current = list.dataset.folder = id;
    panel.hidden = !dialog && !folders.size;
    drawPath();
    const counts = new Map();
    const increment = id => counts.set(id, (counts.get(id) || 0) + 1);
    const children = [];
    for (const folder of folders.values()) {
      increment(folder.parent);
      if (folder.parent === current) children.push(folder);
    }
    boxes = [];
    let visible = 0;
    for (const row of list.querySelectorAll(':scope > [data-entry-id]')) {
      const key = row.dataset.entryId, owner = filing.placements[key] || '';
      increment(owner);
      row.hidden = owner !== current;
      if (row.hidden) continue;
      visible++;
      if (!dialog) continue;
      fileBox(row, 'entries', 'doc-entry-select', key);
      for (const source of row.querySelectorAll('.record-source-row[data-doc-id]')) {
        fileBox(source, 'documents', 'doc-source-select', source.dataset.docId);
      }
    }
    drawFolders(children, counts);
    if (selectedCount()) {
      const live = new Set(boxes.map(box => box.value));
      for (const set of Object.values(selected)) for (const key of set) if (!live.has(key)) set.delete(key);
    }
    list.hidden = !visible && !!(current || children.length);
    $('docFolderEmpty').hidden = !current || visible > 0 || children.length > 0;
    updateSelection();
  }

  panel.addEventListener('click', event => {
    const link = event.target.closest('[data-open-folder],[data-parent-folder]');
    if (!link) return;
    if (document.querySelector('[data-uploading]')) return window.fosToast?.(t('上传中…'), 'info');
    setLocation(link.dataset.openFolder ?? link.dataset.parentFolder);
    render();
    path.querySelector('[aria-current]').tabIndex = -1;
    path.querySelector('[aria-current]').focus();
  });
  window.addEventListener('popstate', render, {signal});
  document.addEventListener('fos:languagechange', () => { version = ''; render(); }, {signal});
  document.addEventListener('kb:filing', event => {
    if (event.detail) filing = event.detail;
    render();
  }, {signal});
  render();
  if (!dialog) return;
  panel.addEventListener('change', select);
  list.addEventListener('change', select);

  const name = $('docFolderName'), destination = $('docFolderDestination');
  const warning = $('docFolderWarning'), save = $('docFolderSave'), cancel = $('docFolderCancel');
  const error = $('docFolderError');
  let command;
  function selection() {
    return {folders:[...selected.folders], entries:[...selected.entries], documents:[...selected.documents]};
  }
  async function post(payload) {
    const response = await fetch(panel.dataset.url, {
      method:'POST', signal, body:JSON.stringify(payload),
      headers:{'Content-Type':'application/json', 'X-Requested-With':'XMLHttpRequest',
        'X-CSRFToken':dialog.querySelector('[name=csrfmiddlewaretoken]').value},
    });
    if (response.redirected || response.status === 401) throw new Error(t('登录已过期，请刷新页面重新登录'));
    const data = await response.json().catch(() => null);
    if (!response.ok || !data?.ok) throw new Error(t(data?.message || '操作失败，请刷新后重试。'));
    return data;
  }
  function open(action, title, label, values = {}) {
    command = {action, ...values};
    $('docFolderTitle').textContent = t(title);
    const names = boxes.filter(box => selected[box.dataset.selection].has(box.value))
      .map(box => box.getAttribute('aria-label').slice(t('选择').length + 1));
    $('docFolderContext').textContent = action === 'move' || action === 'delete'
      ? names.slice(0, 3).join(' · ') + (names.length > 3 ? ' …' : '')
      : fullName(current);
    name.closest('.field').hidden = name.disabled = !['create', 'rename'].includes(action);
    name.value = action === 'rename' ? folders.get(values.folder).name : '';
    destination.closest('.field').hidden = destination.disabled = action !== 'move';
    warning.hidden = error.hidden = true;
    save.textContent = t(label);
    save.className = action === 'delete' ? 'btn danger' : 'btn primary';
    save.disabled = action === 'delete';
    dialog.showModal();
    if (!name.disabled) name.select();
    else if (!destination.disabled) destination.focus();
    else cancel.focus();
  }
  $('newDocFolder').onclick = () => open('create', '新建文件夹', '新建', {destination:current});
  $('renameDocFolder').onclick = () => open('rename', '重命名文件夹', '保存', {folder:[...selected.folders][0]});
  $('moveDocSelection').onclick = () => {
    const choices = ['', ...folders.keys()].filter(id =>
      id !== current && !ancestors(id).some(parent => selected.folders.has(parent.id))
    ).map(id => new Option(fullName(id), id));
    if (!choices.length) return window.fosToast?.(t('请先新建一个可移入的文件夹。'), 'info');
    choices.sort((a,b) => a.text.localeCompare(b.text));
    destination.replaceChildren(...choices);
    open('move', '移动所选项目', '移动', {folders:[...selected.folders], entries:[...selected.entries]});
  };
  $('deleteDocSelection').onclick = async () => {
    const items = selection();
    open('delete', '删除所选项目', '确认删除', items);
    const pending = command;
    warning.hidden = false;
    warning.textContent = t('正在统计所选内容…');
    try {
      const data = await post({action:'preview_delete', ...items});
      if (signal?.aborted || pending !== command || !dialog.open) return;
      command.token = data.token;
      warning.textContent = [
        t('文件夹') + ' × ' + data.folder_count + '　' + t('文件') + ' × ' + data.document_count,
        t('将删除所选内容及其子目录中的全部文档和索引。此操作不可撤销。'),
        data.synced_count ? t('同步文件') + ' × ' + data.synced_count + ' · ' + t('仅从本库移除并跳过后续同步，来源中的原件会保留。') : '',
      ].filter(Boolean).join('\n');
      save.disabled = false;
    } catch (err) {
      if (signal?.aborted || pending !== command) return;
      warning.hidden = true;
      error.hidden = false;
      error.textContent = err.message;
    }
  };
  cancel.onclick = () => dialog.close();
  dialog.addEventListener('cancel', event => { if (cancel.disabled) event.preventDefault(); });
  dialog.querySelector('form').addEventListener('submit', async event => {
    event.preventDefault();
    if (save.disabled) return;
    if (!name.disabled) command.name = name.value.trim();
    if (!destination.disabled) command.destination = destination.value;
    save.disabled = cancel.disabled = true;
    error.hidden = true;
    try {
      const data = await post(command);
      if (signal?.aborted) return;
      dialog.close();
      if (command.action === 'delete') {
        // Don't flash deleted subtrees as root documents while waiting for the next list delta.
        const remaining = new Set(data.filing.folders.map(folder => folder.id));
        const removed = new Set(command.entries);
        for (const row of list.querySelectorAll(':scope > [data-entry-id]')) {
          const key = row.dataset.entryId, owner = filing.placements[key];
          if (removed.has(key) || (owner && !remaining.has(owner))) row.remove();
        }
      }
      clearSelection();
      filing = data.filing || {...filing, folders:data.folders};
      render();
      if (data.message) window.fosToast?.(t(data.message), 'ok');
      // Only deletion changes document rows. Invalidate any stale poll already in flight.
      window.schedulePoll?.(0, {onlyIfPolling:command.action !== 'delete'});
    } catch (err) {
      if (!signal?.aborted) {
        error.hidden = false;
        error.textContent = err.message;
      }
    } finally {
      save.disabled = cancel.disabled = false;
    }
  });
})();
