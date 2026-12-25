(() => {
  'use strict';
  const t = text => window.FOSI18n?.t(text) || text;
  const signal = window.FosLibrary?.signal;

  function configure(root) {
    const parent = document.getElementById(root.dataset.parentInput);
    const form = parent.form;
    const create = parent.name === 'record_fields';
    const value = root.querySelector('[name=subtable_specs]');
    const get = (name, scope=root) => scope.querySelector('[data-sub-' + name + ']');
    const cards = () => [...get('list').children];
    const initial = document.getElementById('trackerSubtableSpecs');
    const saved = new Map((initial ? JSON.parse(initial.textContent) : []).map(spec => [spec.label, spec]));
    const detected = new Map([...saved].map(([label, spec]) => [label, spec.fields.map(f => f.caption || f.label)]));
    const labels = () => [...new Set(parent.value.split(create ? /[,，\r\n]+/ : /[\r\n]+/).map(text => {
      text = text.trim();
      return create ? text : text.replace(/^[:：]+|[:：]+$/g,'').trim().replace(/[<>]/g,'').slice(0,40);
    }).filter(Boolean))];

    function choices(select, items) {
      const current = select.value;
      const options = [new Option(t('选择追踪字段'), '')];
      // Keep a missing reference visible until the user reassigns or removes it.
      for (const item of new Set([...items, ...(current ? [current] : [])])) {
        const option = new Option(item, item);
        option.translate = false;
        options.push(option);
      }
      select.replaceChildren(...options);
      select.value = current;
    }
    function updateChoices() {
      const tables = cards(), names = labels();
      const used = new Set(tables.map(card => get('name', card).value));
      const remaining = names.filter(name => !used.has(name));
      for (const card of tables) {
        choices(get('name', card), remaining);
      }
    }

    function showColumns(card) {
      const fields = detected.get(get('name', card).value) || [];
      get('labels', card).textContent = fields.join(' · ');
      get('detected', card).hidden = !fields.length;
    }
    if (!create) document.addEventListener('tracker:detail-columns', event => {
      detected.clear();
      for (const [name, fields] of Object.entries(event.detail)) detected.set(name, fields);
      cards().forEach(showColumns);
    }, {signal});

    function addTable(spec = {}) {
      const card = get('template').content.firstElementChild.cloneNode(true);
      const name = get('name', card), instruction = get('instruction', card);
      if (spec.label) name.add(new Option(spec.label, spec.label));
      get('list').append(card);
      updateChoices();
      if (!name.value && name.options.length === 2) {
        name.selectedIndex = 1;
        updateChoices();
      }
      instruction.value = spec.instruction || '';
      showColumns(card);
      name.onchange = () => {
        updateChoices();
        showColumns(card);
      };
      get('remove', card).onclick = () => {
        card.remove();
        updateChoices();
        get('error').hidden = true;
        get('add').focus();
      };
      window.FOSI18n?.render(card);
      return name;
    }

    function showError(input, message) {
      const error = get('error');
      error.textContent = t(message);
      error.hidden = false;
      const panel = root.closest('details');
      if (panel) panel.open = true;
      input.setAttribute('aria-invalid','true');
      input.focus();
    }
    function clearError() {
      get('error').hidden = true;
      root.querySelector('[aria-invalid]')?.removeAttribute('aria-invalid');
      parent.removeAttribute('aria-invalid');
    }
    function collect() {
      const names = labels(), result = [];
      for (const card of cards()) {
        const name = get('name', card);
        if (!names.includes(name.value)) return showError(name, '请为子表选择已填写的追踪字段。');
        if (result.some(spec => spec.label === name.value)) return showError(name, '同一字段只能设置一张子表。');
        result.push({label:name.value, type:'subtable', auto:true, instruction:get('instruction', card).value.trim()});
      }
      return result;
    }
    function reset() {
      clearError();
      get('list').replaceChildren();
      for (const spec of saved.values()) addTable(spec);
      value.disabled = false;
    }
    get('add').onclick = () => {
      clearError();
      const used = new Set(cards().map(card => get('name', card).value));
      if (!labels().some(label => !used.has(label))) {
        showError(parent, '请先在上方填写一个可用于子表的追踪字段。');
      } else addTable().focus();
    };
    parent.addEventListener('input', () => { clearError(); updateChoices(); });
    root.addEventListener('input', clearError);
    form.addEventListener('reset', () => queueMicrotask(reset));
    form.addEventListener('submit', event => {
      if (value.matches(':disabled')) return;
      clearError();
      const specs = collect();
      if (specs) value.value = JSON.stringify(specs);
      else {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }, true);
    reset();
  }

  function viewer(dialog) {
    const header = dialog.querySelector('thead tr'), body = dialog.querySelector('tbody');
    const search = dialog.querySelector('[data-detail-filter]');
    const count = dialog.querySelector('[data-detail-count]');
    function filter() {
      const query = search.value.trim().toLowerCase();
      let shown = 0;
      for (const row of body.rows) {
        row.hidden = !!query && !row.textContent.toLowerCase().includes(query);
        if (!row.hidden) shown++;
      }
      count.textContent = shown + ' / ' + body.rows.length;
      dialog.querySelector('[data-detail-empty]').hidden = !!shown;
    }
    search.oninput = filter;
    dialog.querySelector('[data-detail-close]').onclick = () => dialog.close();
    let active;
    dialog.onclose = () => { active = null; body.replaceChildren(); };
    function render(row, cell) {
      const raw = cell?.querySelector('script[type="application/json"]')?.textContent;
      if (!raw) return dialog.close();
      if (active?.raw === raw) return;
      active = {id:row.id, field:cell.dataset.detailField, raw};
      draw(cell.dataset.detailField, row.querySelector('.trk-expand').textContent, JSON.parse(raw));
    }
    function draw(label, parent, detail) {
      dialog.querySelector('#trackerDetailName').textContent = label;
      dialog.querySelector('[data-detail-parent]').textContent = parent;
      header.replaceChildren(...detail.columns.map(name => {
        const th = document.createElement('th');
        th.scope = 'col';
        th.textContent = name;
        return th;
      }));
      const rows = document.createDocumentFragment();
      for (const values of detail.rows) {
        const tr = document.createElement('tr');
        for (const value of values) tr.insertCell().textContent = value == null || value === '' ? '—' : value;
        rows.append(tr);
      }
      body.replaceChildren(rows);
      filter();
    }
    function open() {
      dialog.showModal();
      dialog.querySelector('.trk-detail-data').scrollTo(0,0);
      search.focus();
    }
    dialog.addEventListener('tracker:show-detail', event => {
      const {label, parent, detail} = event.detail;
      search.value = '';
      draw(label, parent, detail);
      open();
    }, {signal});
    const records = document.getElementById('trkRecords');
    if (!records) return;
    records.addEventListener('tracker:rows-updated', () => {
      if (!dialog.open || !active) return;
      const row = document.getElementById(active.id);
      if (!row) return dialog.close();
      render(row, [...row.querySelectorAll('[data-detail-field]')].find(cell => cell.dataset.detailField === active.field));
    }, {signal});
    records.addEventListener('click', event => {
      const button = event.target.closest('[data-detail-index]');
      if (!button) return;
      const tr = button.closest('tr');
      const row = tr.matches('.trk-row') ? tr : tr.previousElementSibling;
      search.value = '';
      render(row, row.querySelectorAll('.c-val')[Number(button.dataset.detailIndex)]);
      open();
    }, {signal});
  }

  const editor = document.querySelector('[data-subtables]');
  if (editor) configure(editor);
  const dialog = document.getElementById('trackerDetailDialog');
  if (dialog) viewer(dialog);
})();
