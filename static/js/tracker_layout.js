(() => {
  'use strict';
  const root = document.getElementById('trackerLayout');
  if (!root) return;
  const el = selector => root.querySelector(selector);
  const modes = [...root.querySelectorAll('[data-mode]')];
  const settings = el('#tlSettings'), matrix = el('[data-matrix]'), metrics = el('[data-metrics]');
  const obj = el('[data-object]'), date = el('[data-date]'), start = el('[data-start]'), span = el('[data-span]');
  const error = el('[data-error]'), status = el('[data-status]');
  const t = text => globalThis.FOSI18n?.t(text) || text;
  let fields = [], layout, draftMode, result, page = 1, busy = false, pending, findTimer;
  span.value = window.matchMedia('(max-width:600px)').matches ? '1' : '3';

  function message(node, text = '') {
    node.textContent = t(text);
    node.hidden = !text;
  }
  function node(tag, text) {
    const item = document.createElement(tag);
    if (text != null) item.textContent = text;
    return item;
  }
  async function request(url, data, signal) {
    const options = {signal, headers:{Accept:'application/json'}};
    if (data) {
      options.method = 'POST';
      options.headers['Content-Type'] = 'application/json';
      options.headers['X-CSRFToken'] = el('[name=csrfmiddlewaretoken]').value;
      options.body = JSON.stringify(data);
    }
    const response = await fetch(url, options);
    const json = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(json.error || json.message || t('读取失败，请重试。'));
    return json;
  }
  function setBusy(value) {
    busy = value;
    root.setAttribute('aria-busy', String(value));
    [...modes, el('[data-ai]'), el('[data-apply]'), el('[data-edit]')].forEach(button => {button.disabled = value;});
  }
  function openSettings(open) {
    settings.hidden = !open;
    el('[data-edit]').setAttribute('aria-expanded', String(open));
  }
  function options(select, names, current, extra) {
    select.replaceChildren();
    if (extra) select.add(new Option(t(extra), ''));
    for (const name of names) {
      const option = new Option(name, name); option.translate = false; select.add(option);
    }
    select.value = current;
  }
  function checked() {
    return [...metrics.querySelectorAll('input:checked')].map(input => input.value);
  }
  function fillMetrics(selected) {
    metrics.replaceChildren();
    for (const field of fields.filter(f => f !== obj.value && f !== date.value)) {
      const label = node('label'), input = node('input');
      input.type = 'checkbox'; input.value = field; input.checked = selected.includes(field);
      const text = node('span', field); text.translate = false;
      label.append(input, text); metrics.append(label);
    }
  }
  function draft(value) {
    draftMode = value.mode;
    options(obj, fields, value.object);
    options(date, fields.filter(f => f !== obj.value), value.date, '记录时间');
    fillMetrics(value.metrics);
  }
  function display() {
    const mode = layout.mode;
    document.documentElement.dataset.trackerMode = mode;
    for (const b of modes) b.setAttribute('aria-pressed', String(b.dataset.mode === mode));
    matrix.hidden = mode !== 'matrix';
    pending?.abort();
    if (!matrix.hidden) load();
  }
  function render(data) {
    result = data;
    start.value = data.days[0];
    const dates = node('tr'), labels = node('tr'), corner = node('th', data.object);
    corner.scope = 'col'; corner.rowSpan = 2; corner.translate = false; dates.append(corner);
    const groups = document.createDocumentFragment();
    groups.append(node('colgroup'));
    for (const day of data.days) {
      const group = node('colgroup'); group.span = data.metrics.length; groups.append(group);
      const th = node('th', day); th.colSpan = data.metrics.length; th.scope = 'colgroup'; th.className = 'tl-group'; dates.append(th);
      data.metrics.forEach((name, i) => {
        const field = node('th', name); field.scope = 'col'; field.translate = false;
        if (i === 0) field.className = 'tl-group';
        labels.append(field);
      });
    }
    el('table').querySelectorAll('colgroup').forEach(group => group.remove());
    el('table').prepend(groups);
    el('thead').replaceChildren(dates, labels);
    const body = document.createDocumentFragment();
    let duplicates = false;
    for (const row of data.rows) {
      const tr = node('tr'), name = node('th', row.name);
      name.scope = 'row'; name.translate = false; tr.append(name);
      for (const day of row.days) {
        data.metrics.forEach((field, i) => {
          const cell = node('td', day?.values[i] ?? '—');
          cell.translate = false;
          if (i === 0) cell.className = 'tl-group';
          if (day?.count > 1) {
            duplicates = true;
            cell.title = String(day.count) + ' ' + t('条记录');
          }
          tr.append(cell);
        });
      }
      body.append(tr);
    }
    if (!data.rows.length) {
      const row = node('tr'), cell = node('td', t('没有匹配的项目'));
      cell.colSpan = 1 + data.metrics.length * data.days.length; row.append(cell); body.append(row);
    }
    el('tbody').replaceChildren(body);
    el('[data-duplicate]').hidden = !duplicates;
    el('[data-pages]').textContent = data.total + ' ' + t('个项目') + ' · ' + data.page + ' / ' + data.pages;
    el('[data-back]').disabled = data.page <= 1;
    el('[data-more]').disabled = data.page >= data.pages;
  }
  async function load() {
    if (matrix.hidden) return;
    pending?.abort();
    const controller = new AbortController(); pending = controller;
    message(error);
    const url = new URL(root.dataset.source || root.dataset.url, location.href);
    const params = url.searchParams;
    for (const [key,value] of Object.entries({kind:'matrix', scope:'history', object:layout.object, date:layout.date,
      start:start.value, days:span.value, q:el('[data-find]').value, page})) params.set(key, value);
    for (const field of layout.metrics) params.append('metric', field);
    const feed = document.getElementById('feedKbFeed')?.value;
    if (feed) params.set('feed', feed);
    matrix.setAttribute('aria-busy', 'true');
    try {
      const data = await request(url, null, controller.signal);
      if (!controller.signal.aborted) render(data);
    } catch (err) {
      if (err.name !== 'AbortError') {
        result = null; el('thead').replaceChildren(); el('tbody').replaceChildren();
        el('[data-pages]').textContent = ''; message(error, err.message);
      }
    } finally {if (pending === controller) matrix.setAttribute('aria-busy', 'false');}
  }
  async function save(next) {
    if (busy) return;
    message(error); message(status); setBusy(true);
    try {
      const response = await request(root.dataset.url, {action:'save', layout:next});
      layout = response.layout; page = 1; start.value = ''; draft(layout); openSettings(false); display();
    } catch (err) {message(error, err.message); openSettings(true);}
    finally {setBusy(false);}
  }
  for (const button of modes) button.addEventListener('click', () => {
    if (!layout || layout.mode === button.dataset.mode) return;
    draft({...layout, mode:button.dataset.mode});
    if (draftMode === 'matrix' && (!obj.value || !checked().length)) {openSettings(true); return;}
    save({...layout, mode:button.dataset.mode});
  });
  el('[data-edit]').addEventListener('click', () => {if(settings.hidden) draft(layout); openSettings(settings.hidden);});
  obj.addEventListener('change', () => {
    const selected = checked(); options(date, fields.filter(f => f !== obj.value), date.value === obj.value ? '' : date.value, '记录时间');
    fillMetrics(selected); draftMode = 'matrix';
  });
  date.addEventListener('change', () => {fillMetrics(checked()); draftMode = 'matrix';});
  metrics.addEventListener('change', () => {draftMode = 'matrix';});
  el('[data-apply]').addEventListener('click', () => save({mode:draftMode, object:obj.value, date:date.value, metrics:checked()}));
  el('[data-ai]').addEventListener('click', async () => {
    if (busy) return;
    setBusy(true); message(error); message(status, 'EnGenie 正在推荐布局…');
    try {
      const data = await request(root.dataset.url, {action:'suggest', instruction:el('[data-instruction]').value});
      draft(data.layout); message(status, data.layout.mode === 'matrix' ? '建议按项目看日期，点击应用布局保存。' : '建议使用记录明细，点击应用布局保存。');
    } catch (err) {message(status); message(error,err.message);}
    finally {setBusy(false);}
  });
  for (const control of [start,span]) control.addEventListener('change', () => {page = 1; load();});
  el('[data-find]').addEventListener('input', () => {clearTimeout(findTimer); findTimer = setTimeout(() => {page=1;load();},200);});
  for (const [key,prop] of [['prev','previous'],['next','following']]) {
    el('[data-'+key+']').addEventListener('click', () => {if(result){start.value=result[prop];load();}});
  }
  el('[data-back]').addEventListener('click', () => {if(result && result.page>1){page=result.page-1;load();}});
  el('[data-more]').addEventListener('click', () => {if(result && result.page<result.pages){page=result.page+1;load();}});
  document.addEventListener('tracker:reviewed', load);
  setBusy(true);
  request(root.dataset.url).then(data => {
    fields = data.fields; layout = data.layout;
    if (new URL(location.href).searchParams.has('record')) layout = {...layout, mode:'records'};
    draft(layout); display(); setBusy(false);
  }).catch(err => {message(error,err.message);});
})();
