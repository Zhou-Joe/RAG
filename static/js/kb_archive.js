(() => {
  const root = document.querySelector('[data-archive]');
  if (!root) return;
  const signal = window.FosLibrary?.signal;
  const options = {signal};
  const boxes = () => [...root.querySelectorAll('input[type=checkbox][name=document]')];

  function sync() {
    // First filing can create the tracker after the library tabs were mounted.
    const tab = root.querySelector('template[data-tracker-tab]');
    if (tab && !document.getElementById('trkEntry')) {
      const link = tab.content.firstElementChild.cloneNode(true);
      document.getElementById('libraryNavAnalysis')?.before(link);
      window.FOSI18n?.render(link);
    }
    const all = root.querySelector('[data-select-page]');
    if (!all) return;
    const checkboxes = boxes();
    const chosen = checkboxes.filter(box => box.checked);
    all.checked = chosen.length > 0 && chosen.length === checkboxes.length;
    all.indeterminate = chosen.length > 0 && !all.checked;
    root.querySelector('[data-count]').textContent = chosen.length ? chosen.length + ' / ' + checkboxes.length : '';
    for (const button of root.querySelectorAll('#arc-batch button')) {
      button.disabled = !chosen.length || (button.value === 'accept' &&
        chosen.some(box => !box.form.elements.namedItem(box.value)));
    }
  }
  root.addEventListener('change', event => {
    if (event.target.matches('[data-select-page]')) {
      boxes().forEach(box => { box.checked = event.target.checked; });
    }
    sync();
  }, options);
  // Preserve each choice while its line is edited or temporarily removed.
  const fieldLocks = new WeakMap();
  root.addEventListener('formdata', event => {
    const form = event.target;
    if (!form.querySelector('[data-lock-choices]')) return;
    // The editor may have stayed open across several background updates.
    // Send the starting values for changed lines, and omit untouched inputs.
    const data = event.formData;
    for (const key of ['name', 'code', 'fields']) {
      const control = form.elements.namedItem(key);
      if (control.value === control.defaultValue) data.delete(key);
      else if (key === 'fields') data.set('original_fields', control.defaultValue);
    }
    data.set('original_locks_present', '1');
    for (const box of form.querySelectorAll('input[name=locked]')) {
      if (box.defaultChecked) data.append('original_locked', box.value);
    }
  }, options);
  root.addEventListener('click', event => {
    const button = event.target.closest('[data-unlock-all]');
    if (!button) return;
    for (const box of button.form.querySelectorAll('input[name=locked]')) box.checked = false;
  }, options);
  function updateLocks(editor) {
    const group = editor.form.querySelector('[data-lock-choices]');
    const labels = fieldLocks.get(editor) || new Map(
      [...group.querySelectorAll('input')].map(box => [box.value, box.parentElement])
    );
    fieldLocks.set(editor, labels);
    const keys = new Set(['name', 'code']);
    for (const line of editor.value.split('\n')) {
      const key = line.match(/^([^=＝:：]+)[=＝:：]/)?.[1].trim();
      if (!key || keys.has(key)) continue;
      keys.add(key);
      if (!labels.has(key)) {
        const label = document.createElement('label');
        const box = document.createElement('input');
        const text = document.createElement('span');
        box.type = 'checkbox';
        box.name = 'locked';
        box.value = text.textContent = key;
        text.translate = false;
        label.append(box, text);
        labels.set(key, label);
      }
    }
    group.replaceChildren(...[...keys].map(key => labels.get(key)));
  }
  function loadEditor(dialog) {
    const form = dialog.querySelector('form');
    const project = JSON.parse(dialog.querySelector('#arc-editor-data').textContent)[form.elements.project.value];
    for (const key of ['name', 'code', 'fields']) {
      const input = form.elements.namedItem(key);
      input.defaultValue = input.value = project[key];
    }
    const editor = form.elements.fields;
    fieldLocks.delete(editor);
    updateLocks(editor);
    for (const box of form.querySelectorAll('input[name=locked]')) {
      box.defaultChecked = box.checked = project.locked.includes(box.value);
    }
    form.querySelector('[role=alert]').hidden = true;
  }
  root.addEventListener('change', event => {
    if (event.target.matches('[data-project-choice]')) loadEditor(event.target.closest('dialog'));
  }, options);
  root.addEventListener('click', event => {
    if (event.target.closest('[data-edit-register]')) {
      const dialog = root.querySelector('#arc-editor');
      loadEditor(dialog);
      dialog.showModal();
    }
    if (event.target.closest('[data-cancel]')) event.target.closest('dialog').close();
  }, options);
  sync();

  // Only replace server-owned pieces. Search, settings, the batch form and
  // active editors keep their original DOM, including focus and selection.
  let deferred, timer, running = false, delay = 4000;
  const path = location.pathname;
  let generation = 0, saving = false, navigating = false;
  const mounted = () => root.isConnected && !signal?.aborted && location.pathname === path;
  const editing = node => node.contains(document.activeElement) ||
    node.querySelector('details[open], dialog[open], [data-draft]') || node.hasAttribute('data-draft');
  const fresh = node => {
    const clone = document.importNode(node, true);
    window.FOSI18n?.render(clone);
    return clone;
  };
  function apply(next) {
    if (!mounted()) return;
    deferred = null;
    const cards = [...root.querySelectorAll('[data-document]')];
    const anchor = document.activeElement?.closest('[data-document]') || cards.find(card => card.getBoundingClientRect().bottom > 0 &&
      card.getBoundingClientRect().top < innerHeight);
    const before = anchor?.getBoundingClientRect().top;
    const incoming = new Map([...next.querySelectorAll('[data-document]')].map(card => [card.dataset.document, card]));
    const previous = new Map(cards.map(card => [card.dataset.document, card]));
    const pager = root.querySelector('[data-live="pages"]');

    for (const section of root.querySelectorAll('[data-live]')) {
      const key = section.dataset.live;
      if (key === 'pages') continue;
      const updated = next.querySelector('[data-live="' + key + '"]');
      if (editing(section)) { deferred = next; continue; }
      if (!updated) { section.remove(); continue; }
      const replacement = fresh(updated);
      keepScroll(section, replacement);
      section.replaceWith(replacement);
      restoreScroll(replacement);
    }

    for (const [id, card] of previous) {
      const updated = incoming.get(id);
      const selected = card.querySelector('input[name=document]:checked');
      if (editing(card) || (!updated && selected)) {
        if (updated) card.querySelector('[data-status]').replaceWith(fresh(updated.querySelector('[data-status]')));
        deferred = next;
        continue;
      }
      if (!updated) { card.remove(); continue; }
      if (updated.dataset.update !== card.dataset.update) {
        const replacement = fresh(updated);
        const checkbox = replacement.querySelector('input[name=document][type=checkbox]');
        if (checkbox && selected) checkbox.checked = true;
        card.replaceWith(replacement);
        previous.set(id, replacement);
      }
    }
    // A filtered list may gain or lose documents as analysis finishes.
    let cursor = pager;
    for (const [id, updated] of [...incoming].reverse()) {
      if (previous.has(id)) cursor = previous.get(id);
      else {
        const card = fresh(updated);
        cursor.before(card);
        cursor = card;
      }
    }
    const empty = root.querySelector('.arc-empty');
    if (incoming.size) empty?.remove();
    if (!empty && !root.querySelector('[data-document]') && next.querySelector('.arc-empty')) {
      pager.before(fresh(next.querySelector('.arc-empty')));
    }
    if (!editing(pager)) pager.replaceWith(fresh(next.querySelector('[data-live="pages"]')));
    const batch = root.querySelector('#arc-batch');
    if (batch && !root.querySelector('[data-document]') && !editing(batch)) batch.remove();
    if (!batch && next.querySelector('#arc-batch')) root.querySelector('.arc-search').after(fresh(next.querySelector('#arc-batch')));
    const notes = root.querySelector('textarea[name=notes]');
    const learned = next.querySelector('textarea[name=notes]');
    if (notes && learned && !editing(notes)) notes.defaultValue = notes.value = learned.value;
    if (notes && !learned) notes.closest('label').remove();
    root.dataset.revision = next.dataset.revision;
    root.toggleAttribute('data-busy', next.hasAttribute('data-busy'));
    sync();
    const after = anchor && previous.get(anchor.dataset.document);
    if (after?.isConnected) {
      const delta = after.getBoundingClientRect().top - before;
      const main = document.getElementById('pageContent');
      if (main?.scrollTop) main.scrollTop += delta;
      else if (delta) window.scrollBy({top:delta, behavior:'instant'});
    }
  }

  const positions = new WeakMap();
  function keepScroll(from, to) {
    for (const selector of ['.arc-table-wrap', '.arc-projects']) {
      const node = from.matches(selector) ? from : from.querySelector(selector);
      const next = to.matches(selector) ? to : to.querySelector(selector);
      if (node && next) positions.set(next, [node.scrollLeft, node.scrollTop]);
    }
  }
  function restoreScroll(parent) {
    for (const node of [parent, ...parent.querySelectorAll('.arc-table-wrap,.arc-projects')]) {
      const point = positions.get(node);
      if (point) node.scrollTo(...point);
    }
  }
  function replaceArchive(next, action) {
    const fragment = fresh(next);
    keepScroll(root, fragment);
    // Retain settings drafts and document selections during unrelated saves.
    for (const key of ['settings', 'history']) {
      const selector = '[data-' + key + ']';
      const current = root.querySelector(selector);
      const updated = fragment.querySelector(selector);
      if (!current || !updated) continue;
      if (action !== 'settings' && action !== key && current.querySelector('[data-draft]')) {
        updated.replaceWith(current);
      } else updated.open = current.open && action !== key;
    }
    if (action === 'project') {
      const selected = new Set(boxes().filter(b => b.checked).map(b => b.value));
      fragment.querySelectorAll('input[name=document][type=checkbox]').forEach(b => {
        b.checked = selected.has(b.value);
      });
    }
    root.querySelector('dialog[open]')?.close();
    root.replaceChildren(...fragment.childNodes);
    root.dataset.revision = next.dataset.revision;
    root.toggleAttribute('data-busy', next.hasAttribute('data-busy'));
    restoreScroll(root);
    sync();
    if (action === 'project') root.querySelector('[data-edit-register]')?.focus({preventScroll:true});
  }
  async function navigate(url, mode, action) {
    const id = ++generation;
    navigating = true;
    deferred = null;
    clearTimeout(timer);
    root.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, {signal, cache:'no-store', headers:{'X-Archive-Revision':'navigate'}});
      if (!response.ok || response.redirected) throw new Error();
      const next = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-archive]');
      if (id !== generation || !mounted()) return;
      if (!next || next.dataset.user !== root.dataset.user || next.dataset.archive !== root.dataset.archive) throw new Error();
      if (mode === 'push' && url.href !== location.href) history.pushState({...history.state}, '', url);
      if (mode === 'replace') history.replaceState({...history.state}, '', url);
      replaceArchive(next, action);
      if (mode === 'push' && (url.searchParams.has('project') || url.searchParams.has('page'))) {
        const main = root.querySelector('.arc-main');
        const top = main.getBoundingClientRect().top;
        if (top < 0 || top > innerHeight * 0.75) main.scrollIntoView({block:'start'});
      }
    } catch {
      if (mounted() && id === generation) window.fosToast('无法更新归档列表，请重试。', 'err');
    } finally {
      if (id === generation) {
        navigating = false;
        root.removeAttribute('aria-busy');
        schedule();
      }
    }
  }
  root.addEventListener('click', event => {
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey || link.target || link.hasAttribute('download')) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || url.pathname !== path || url.hash) return;
    event.preventDefault();
    if (!saving) navigate(url, 'push');
  }, options);
  window.addEventListener('popstate', () => {
    if (mounted()) navigate(new URL(location.href), 'pop');
  }, options);
  root.addEventListener('submit', async event => {
    event.preventDefault();
    event.stopPropagation();
    if (saving) return;
    const form = event.target;
    const url = new URL(location.href);
    const data = new URLSearchParams(new FormData(form, event.submitter));
    if (form.method === 'get') {
      url.search = data;
      return navigate(url, 'push');
    }
    if (form.dataset.confirm && !await window.fosConfirm({
      title:form.dataset.confirmTitle, message:form.dataset.confirm, confirmText:form.dataset.confirmOk
    })) return;
    if (saving || navigating || !mounted() || !form.isConnected) return;
    saving = true;
    ++generation;
    deferred = null;
    clearTimeout(timer);
    if (event.submitter) event.submitter.disabled = true;
    try {
      const response = await fetch(url, {method:'POST', signal, body:data, headers:{'X-Archive-Action':'1'}});
      if (!response.ok || response.redirected) {
        const reason = response.status === 400 && response.headers.get('content-type')?.startsWith('text/plain');
        throw new Error(reason ? await response.text() : '保存失败，请重试。');
      }
      const result = await response.json();
      if (!mounted()) return;
      window.fosToast(result.message);
      const action = data.get('action');
      const destination = new URL(location.href);
      if (action === 'reset' || action === 'settings') destination.search = '';
      await navigate(destination, 'replace', action);
    } catch (error) {
      if (!mounted()) return;
      const alert = form.querySelector('[role=alert]');
      if (alert) {
        alert.textContent = error.message;
        alert.hidden = false;
      } else window.fosToast(error.message, 'err');
    } finally {
      saving = false;
      if (event.submitter) event.submitter.disabled = false;
      schedule();
    }
  }, options);

  function schedule() {
    clearTimeout(timer);
    if (mounted() && !document.hidden && root.hasAttribute('data-busy')) timer = setTimeout(poll, delay);
  }
  async function poll() {
    if (saving || navigating || running || !mounted() || document.hidden) return;
    running = true;
    const id = generation;
    try {
      const response = await fetch(location.href, {signal, cache:'no-store',
        headers:{'X-Archive-Revision':root.dataset.revision}});
      if (id !== generation) return;
      if (response.redirected || [401,403,404].includes(response.status)) {
        root.removeAttribute('data-busy');
        return;
      }
      if (!response.ok) throw new Error('Archive status unavailable');
      delay = 4000;
      if (response.status === 204) return;
      const next = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-archive]');
      if (!next || next.dataset.user !== root.dataset.user || next.dataset.archive !== root.dataset.archive) {
        root.removeAttribute('data-busy');
        return;
      }
      if (id === generation) apply(next);
    } catch {
      delay = Math.min(delay * 2, 30000);
    } finally {
      running = false;
      schedule();
    }
  }

  root.addEventListener('input', event => {
    if (event.target.matches('textarea[name=fields]')) updateLocks(event.target);
    if (!event.target.closest('dialog') && !event.target.matches('[name=document],[data-select-page]')) {
      event.target.dataset.draft = '';
    }
  }, options);
  function resume() {
    if (deferred) requestAnimationFrame(() => { if (deferred) apply(deferred); });
  }
  root.addEventListener('close', resume, {signal, capture:true});
  root.addEventListener('toggle', resume, {signal, capture:true});
  root.addEventListener('focusout', resume, options);
  root.addEventListener('change', resume, options);
  document.addEventListener('visibilitychange', schedule, options);
  signal?.addEventListener('abort', () => clearTimeout(timer), {once:true});
  schedule();
})();
