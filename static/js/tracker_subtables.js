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
    const columns = card => [...get('columns', card).children];
    const labels = () => [...new Set(parent.value.split(create ? /[,，\r\n]+/ : /[\r\n]+/).map(text => {
      text = text.trim();
      return create ? text : text.replace(/^[:：]+|[:：]+$/g,'').trim().replace(/[<>]/g,'').slice(0,40);
    }).filter(Boolean))];

    function choices(select, items, prompt) {
      const current = select.value;
      const options = [new Option(t(prompt), '')];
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
        choices(get('name', card), remaining, '选择追踪字段');
        choices(get('date', card), remaining, '登记时间');
      }
    }
    function addColumn(card, field) {
      const row = get('column-template').content.firstElementChild.cloneNode(true);
      const input = get('column-name', row);
      input.value = field?.label || '';
      get('column-type', row).value = field?.type || 'text';
      get('remove-column', row).onclick = () => {
        row.remove();
        if (!columns(card).length) addColumn(card).focus();
      };
      get('columns', card).append(row);
      window.FOSI18n?.render(row);
      return input;
    }

    function showPrompt(card, open) {
      get('prompt', card).hidden = !open;
      get('design', card).setAttribute('aria-expanded', String(open));
      if (open) get('instruction', card).focus();
    }
    async function suggest(card, design = false) {
      const name = get('name', card), field = name.value;
      const box = get('instruction', card), instruction = box.value.trim();
      const notice = get('notice', card), parents = labels();
      clearError();
      if (!parents.includes(field)) return showError(name, '请为子表选择已填写的追踪字段。');
      if (design && !instruction) return showError(box, '请描述每行要记录的内容。');
      const headers = {'X-Requested-With':'XMLHttpRequest', 'X-CSRFToken':form.elements.csrfmiddlewaretoken.value};
      const payload = {label:field, instruction, parents};
      if (!create) payload.kb_slug = root.dataset.subSlug;
      if (design) headers['Content-Type'] = 'application/json';
      const controls = [name, box, get('suggest', card), get('design', card), get('generate', card)].filter(Boolean);
      card.setAttribute('aria-busy', 'true');
      for (const control of controls) control.disabled = true;
      notice.hidden = false;
      notice.textContent = t(design ? '正在设计明细列…' : '正在读取已有记录…');
      const failure = design ? '明细列生成失败，请重试。' : '无法识别明细列，请手动添加。';
      try {
        const response = await fetch(design ? root.dataset.subUrl : form.getAttribute('action'), {
          method: 'POST', signal, headers,
          body: design ? JSON.stringify(payload) : new URLSearchParams({action:'subtable_suggest', field}),
        });
        const result = await response.json().catch(() => ({}));
        if (!card.isConnected || signal?.aborted) return;
        if (!response.ok || !result.ok || !Array.isArray(result.fields)) throw new Error(result.message || failure);
        if (field !== name.value || JSON.stringify(parents) !== JSON.stringify(labels())) {
          throw new Error('主表字段已更改，请重新生成建议。');
        }
        // A suggestion never overwrites columns the user has already edited.
        const existing = new Set(columns(card).map(row => get('column-name', row).value.trim()));
        const additions = result.fields.filter(column => !existing.has(column.label));
        if (additions.length) {
          for (const row of columns(card)) if (!get('column-name', row).value.trim()) row.remove();
          for (const column of additions) addColumn(card, column);
        }
        if (design) showPrompt(card, false);
        const success = design ? '已补充建议列，请核对后保存。' : '已补充识别到的列，请核对名称和类型。';
        notice.textContent = t(additions.length ? success : '没有发现新列。');
      } catch (error) {
        if (!signal?.aborted) notice.textContent = t(error instanceof TypeError ? failure : error.message);
      } finally {
        card.removeAttribute('aria-busy');
        for (const control of controls) control.disabled = false;
      }
    }

    function addTable(spec = {}) {
      const card = get('template').content.firstElementChild.cloneNode(true);
      const name = get('name', card), date = get('date', card);
      const suggestButton = get('suggest', card), design = get('design', card);
      if (spec.label) name.add(new Option(spec.label, spec.label));
      if (spec.date_field) date.add(new Option(spec.date_field, spec.date_field));
      get('list').append(card);
      updateChoices();
      if (!name.value && name.options.length === 2) {
        name.selectedIndex = 1;
        updateChoices();
      }
      if (suggestButton) {
        suggestButton.disabled = !name.value;
        suggestButton.onclick = () => suggest(card);
      }
      design.disabled = !name.value;
      design.onclick = () => showPrompt(card, get('prompt', card).hidden);
      get('generate', card).onclick = () => suggest(card, true);
      name.onchange = () => {
        updateChoices();
        design.disabled = !name.value;
        if (!name.value) showPrompt(card, false);
        if (suggestButton) suggestButton.disabled = !name.value;
        get('notice', card).hidden = true;
      };
      get('remove', card).onclick = () => {
        card.remove();
        updateChoices();
        get('error').hidden = true;
        get('add').focus();
      };
      get('add-column', card).onclick = () => addColumn(card).focus();
      for (const column of spec.fields?.length ? spec.fields : [{}]) addColumn(card, column);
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
      const names = labels(), tables = cards();
      const selected = new Set(tables.map(card => get('name', card).value));
      const result = [];
      for (const card of tables) {
        const name = get('name', card), date = get('date', card);
        if (card.hasAttribute('aria-busy')) {
          get('notice', card).textContent = t('请等明细列生成后再核对并保存。');
          get('notice', card).scrollIntoView({block:'center'});
          return;
        }
        if (!names.includes(name.value)) return showError(name, '请为子表选择已填写的追踪字段。');
        if (result.some(spec => spec.label === name.value)) return showError(name, '同一字段只能设置一张子表。');
        if (date.value && (!names.includes(date.value) || selected.has(date.value))) {
          return showError(date, '请选择主表日期字段或登记时间。');
        }
        const fields = [];
        for (const row of columns(card)) {
          const input = get('column-name', row), label = input.value.trim();
          if (!label || label.length > 80 || /^\$|[<>]/.test(label)) {
            return showError(input, '请填写不超过 80 字的列名，不能以 $ 开头或含尖括号。');
          }
          if (names.includes(label) || fields.some(field => field.label === label)) {
            return showError(input, '列名不能与主表字段或本子表其他列重名。');
          }
          fields.push({label, type:get('column-type', row).value});
        }
        result.push({label:name.value, type:'subtable', date_field:date.value, fields});
      }
      return result;
    }
    const initial = document.getElementById('trackerSubtableSpecs');
    function reset() {
      clearError();
      get('list').replaceChildren();
      for (const spec of (initial && JSON.parse(initial.textContent)) || []) addTable(spec);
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
    dialog.onclose = () => body.replaceChildren();
    document.getElementById('trkRecords').addEventListener('click', event => {
      const button = event.target.closest('[data-detail-index]');
      if (!button) return;
      const tr = button.closest('tr');
      const row = tr.matches('.trk-row') ? tr : tr.previousElementSibling;
      const cell = row.querySelectorAll('.c-val')[Number(button.dataset.detailIndex)];
      const detail = JSON.parse(cell.querySelector('script[type="application/json"]').textContent);
      dialog.querySelector('#trackerDetailName').textContent = cell.dataset.detailField;
      dialog.querySelector('[data-detail-parent]').textContent = row.querySelector('.trk-expand').textContent;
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
      search.value = '';
      filter();
      dialog.showModal();
      dialog.querySelector('.trk-detail-data').scrollTo(0,0);
      search.focus();
    }, {signal});
  }

  const editor = document.querySelector('[data-subtables]');
  if (editor) configure(editor);
  const dialog = document.getElementById('trackerDetailDialog');
  if (dialog) viewer(dialog);
})();
