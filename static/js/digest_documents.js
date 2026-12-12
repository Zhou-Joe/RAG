// Only committed scopes belong to the draft. Searching and paging edit a local selection.
window.bindDigestDocuments = (page, checkboxes, onChange) => {
  'use strict';
  const get = id => page.querySelector('#' + id);
  const dialog = get('dgDocuments');
  const field = get('dgCompose').elements.document_ids;
  const scopes = JSON.parse(field.value);
  const labels = JSON.parse(get('dgFileLabels').textContent);
  const proposal = JSON.parse(get('dgProposalFiles').textContent);
  const saved = JSON.parse(get('dgSavedFiles').textContent);
  const search = get('dgDocumentSearch'), list = get('dgDocumentList');
  const all = get('dgDocumentsPage'), selected = get('dgDocumentsSelected');
  const prev = get('dgDocumentsPrev'), next = get('dgDocumentsNext'), retry = get('dgDocumentsRetry');
  const status = get('dgDocumentStatus'), confirm = get('dgDocumentsConfirm');
  let source, picked, names, selectedOnly, current, nextPage, request, timer;

  function counts() {
    const rows = list.querySelectorAll('input');
    const checked = list.querySelectorAll('input:checked').length;
    all.disabled = rows.length === 0;
    all.checked = checked > 0 && checked === rows.length;
    all.indeterminate = checked > 0 && checked < rows.length;
    const missing = [...picked].some(id => !names[id]);
    get('dgDocumentMissing').hidden = !missing;
    confirm.disabled = !picked.size || missing;
    selected.querySelector('b').textContent = picked.size;
  }

  function display(rows, more) {
    const fragment = document.createDocumentFragment();
    for (const {id, name, added} of rows) {
      if (name) names[id] = name;
      const label = document.createElement('label');
      const box = document.createElement('input');
      box.type = 'checkbox';
      box.value = id;
      box.checked = picked.has(id);
      const title = document.createElement('span');
      title.translate = !name;
      title.textContent = name || '文档已不可用';
      label.append(box, title);
      if (added) {
        const date = document.createElement('time');
        date.dateTime = added;
        date.textContent = new Date(added).toLocaleDateString();
        label.append(date);
      }
      fragment.append(label);
    }
    list.replaceChildren(fragment);
    list.scrollTop = 0;
    nextPage = more;
    prev.disabled = current === 1;
    next.disabled = !more;
    status.textContent = rows.length ? String(current) : selectedOnly && !picked.size ? '尚未选择文档' : '没有匹配的已入库文档。';
    counts();
  }

  function stop() {
    clearTimeout(timer);
    request?.abort();
  }
  function load(number = 1, debounce = false) {
    stop();
    const query = search.value.trim();
    current = number;
    retry.hidden = true;
    if (selectedOnly) {
      const ids = [...picked].filter(id => !query || names[id]?.toLocaleLowerCase().includes(query.toLocaleLowerCase()));
      const size = 30;
      current = Math.min(current, Math.ceil(ids.length / size) || 1);
      return display(ids.slice((current-1)*size, current*size).map(id => ({id, name:names[id]})),
        ids.length > current*size ? current + 1 : null);
    }
    list.replaceChildren();
    prev.disabled = next.disabled = true;
    status.textContent = '加载中…';
    counts();
    request = new AbortController();
    const {signal} = request;
    timer = setTimeout(async () => {
      const url = new URL(dialog.dataset.url, location.href);
      url.search = new URLSearchParams({library:source.value, q:query, page:current});
      try {
        const response = await fetch(url, {signal, cache:'no-store', headers:{Accept:'application/json'}});
        const data = await response.json();
        if (signal.aborted) return;
        if (!response.ok) {
          status.textContent = data.error || '无法读取文档，请重试。';
          retry.hidden = false;
          prev.disabled = current === 1;
          return;
        }
        display(data.documents, data.next_page);
      } catch {
        if (signal.aborted) return;
        status.textContent = '无法读取文档，请重试。';
        retry.hidden = false;
        prev.disabled = current === 1;
      }
    }, debounce ? 220 : 0);
  }

  function open(input) {
    source = input;
    names = labels[input.value] ||= {};
    picked = new Set(scopes[input.value]);
    selectedOnly = false;
    selected.setAttribute('aria-pressed', 'false');
    get('dgDocumentLibrary').textContent = input.closest('label').textContent.trim();
    get('dgDocumentsAuto').disabled = picked.size === 0;
    search.value = '';
    dialog.showModal();
    load();
  }

  search.oninput = () => load(1, true);
  selected.onclick = () => {
    selectedOnly = !selectedOnly;
    selected.setAttribute('aria-pressed', String(selectedOnly));
    search.value = '';
    load();
  };
  prev.onclick = () => load(current - 1);
  next.onclick = () => load(nextPage);
  retry.onclick = () => load(current);
  function choose(inputs, checked) {
    for (const input of inputs) {
      input.checked = checked;
      if (checked) picked.add(input.value);
      else picked.delete(input.value);
    }
    if (selectedOnly) load(current);
    else counts();
  }
  all.onchange = () => choose(list.querySelectorAll('input'), all.checked);
  list.onchange = event => choose([event.target], event.target.checked);
  dialog.addEventListener('close', () => { if (!dialog.open) stop(); });
  get('dgDocumentsCancel').onclick = () => dialog.close();
  function commit(ids) {
    if (ids) scopes[source.value] = ids;
    else delete scopes[source.value];
    dialog.close();
    sync(source);
  }
  confirm.onclick = () => commit([...picked]);
  get('dgDocumentsAuto').onclick = () => commit(null);

  // Keep file IDs out of individual form controls, including when thousands are selected.
  const triggers = new Map();
  function update(input) {
    const button = triggers.get(input);
    const count = scopes[input.value]?.length || 0;
    button.hidden = !input.checked;
    button.classList.toggle('is-scoped', !!count);
    button.querySelector('b').textContent = count || '';
  }
  function serialize() {
    field.value = JSON.stringify(Object.fromEntries(checkboxes.filter(box => box.checked && scopes[box.value])
      .map(box => [box.value, scopes[box.value]])));
  }
  function sync(input) {
    update(input);
    serialize();
    onChange(input);
  }
  for (const input of checkboxes) {
    const label = input.closest('label');
    label.translate = false;
    label.id = input.id + '_label';
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'dg-file-trigger';
    button.dataset.dgDocuments = input.value;
    button.setAttribute('aria-haspopup', 'dialog');
    button.setAttribute('aria-describedby', label.id);
    button.append('指定文档', document.createElement('b'));
    button.onclick = () => open(input);
    label.after(button);
    triggers.set(input, button);
    update(input);
    input.addEventListener('change', () => sync(input));
  }
  page.querySelector('.dg-sources').removeAttribute('translate');
  serialize();
  function differs(id, original) {
    const ids = scopes[id] || [];
    const initial = new Set(original[id]);
    return ids.length !== initial.size || ids.some(key => !initial.has(key));
  }
  return {
    count: id => scopes[id]?.length || 0,
    changed: id => differs(id, proposal),
    modified: id => differs(id, saved),
  };
};
