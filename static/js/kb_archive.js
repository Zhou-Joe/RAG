(() => {
  const root = document.querySelector('[data-archive]');
  if (!root) return;
  const signal = window.FosLibrary?.signal;
  const options = {signal};
  const boxes = () => [...root.querySelectorAll('input[type=checkbox][name=document]')];

  function sync() {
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
  root.addEventListener('input', event => {
    const editor = event.target;
    if (!editor.matches('textarea[name=fields]')) return;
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
  }, options);
  sync();
  if (!root.hasAttribute('data-busy')) return;

  // Only replace server-owned pieces. Search, settings, the batch form and
  // active editors keep their original DOM, including focus and selection.
  let deferred, timer, running = false, delay = 4000;
  const url = location.href;
  const mounted = () => root.isConnected && !signal?.aborted && location.href === url;
  const editing = node => node.contains(document.activeElement) ||
    node.querySelector('details[open], [data-draft]') || node.hasAttribute('data-draft');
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
      const left = section.querySelector('.arc-table-wrap')?.scrollLeft;
      const top = section.scrollTop;
      section.replaceWith(replacement);
      replacement.scrollTop = top;
      if (left && replacement.querySelector('.arc-table-wrap')) replacement.querySelector('.arc-table-wrap').scrollLeft = left;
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

  function schedule() {
    clearTimeout(timer);
    if (mounted() && !document.hidden && root.hasAttribute('data-busy')) timer = setTimeout(poll, delay);
  }
  async function poll() {
    if (running || !mounted() || document.hidden) return;
    running = true;
    try {
      const response = await fetch(url, {signal, cache:'no-store',
        headers:{'X-Archive-Revision':root.dataset.revision}});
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
      apply(next);
    } catch {
      delay = Math.min(delay * 2, 30000);
    } finally {
      running = false;
      schedule();
    }
  }

  root.addEventListener('input', event => {
    if (!event.target.matches('input[type=checkbox]')) event.target.dataset.draft = '';
  }, options);
  function resume() {
    if (deferred) requestAnimationFrame(() => { if (deferred) apply(deferred); });
  }
  root.addEventListener('toggle', resume, {signal, capture:true});
  root.addEventListener('focusout', resume, options);
  root.addEventListener('change', resume, options);
  document.addEventListener('visibilitychange', schedule, options);
  signal?.addEventListener('abort', () => clearTimeout(timer), {once:true});
  schedule();
})();
