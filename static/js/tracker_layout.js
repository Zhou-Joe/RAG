(() => {
  'use strict';
  const root = document.getElementById('trackerLayout');
  if (!root) return;
  const tabSignal = window.FosLibrary?.signal;
  const el = selector => root.querySelector(selector);
  const picker = el('[data-mode-picker]');
  const settings = el('#tlSettings'), matrix = el('[data-matrix]'), metrics = el('[data-metrics]');
  const obj = el('[data-object]'), date = el('[data-date]'), start = el('[data-start]'), span = el('[data-span]');
  const error = el('[data-error]'), status = el('[data-status]');
  const t = text => globalThis.FOSI18n?.t(text) || text;
  let fields = [], layout, draftMode, result, page = 1, busy = false, pending, findTimer;
  tabSignal?.addEventListener('abort', () => {
    clearTimeout(findTimer);
    pending?.abort();
  });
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
    tabSignal?.throwIfAborted();
    if (!response.ok) throw new Error(json.error || json.message || t('读取失败，请重试。'));
    return json;
  }
  function setBusy(value) {
    busy = value;
    root.setAttribute('aria-busy', String(value));
    [picker, el('[data-apply]'), el('[data-edit]')].forEach(button => {button.disabled = value;});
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
  const projected=el('[data-projected]');
  let viewPage=1, viewColumn=1, applied={}, groupedSort='',groupedDesc=false,matrixSort=null,matrixDesc=false;
  const projection=window.TrackerViews.controls(root, () => {groupedSort='';viewPage=viewColumn=1; loadProjection();});
  document.addEventListener('tracker:scope', event => {
    if (event.detail.kind!=='rows') return;
    applied=event.detail.filters;
    if(!projected.hidden) {viewPage=viewColumn=1; loadProjection();}
  }, {signal: tabSignal});
  async function loadProjection(){
    if (projected.hidden) return;
    pending?.abort();
    const controller=new AbortController(); pending=controller;
    const url=new URL(root.dataset.source || root.dataset.url,location.href);
    const query=url.searchParams;
    const filters={...applied};
    for(const [key,value] of Object.entries({...projection.params(), kind:'projection', page:viewPage, column_page:viewColumn,header_sort:groupedSort,header_desc:groupedDesc?'1':'0',
      scope:filters.scope||'history',batch:filters.batch,feed:filters.feed,from:filters.from,to:filters.to,
      analysis_search:filters.q})) if(value) query.set(key,value);
    if(filters.field && filters.value) query.set('analysis_filters',JSON.stringify([{field:filters.field,op:'contains',value:filters.value}]));
    message(error); projected.setAttribute('aria-busy','true');
    try{
      const grid=await request(url,null,controller.signal);
      if(controller.signal.aborted)return;
      window.TrackerViews.drawTable(el('[data-view-table]'),grid,{key:groupedSort,desc:groupedDesc,select:key=>{
        const next=JSON.stringify(key);groupedDesc=groupedSort===next?!groupedDesc:false;groupedSort=next;viewPage=1;loadProjection();}});
      viewPage=grid.page; viewColumn=grid.column_page;
      el('[data-view-count]').textContent=grid.total+' '+t('个分组')+' · '+viewPage+' / '+grid.pages;
      el('[data-view-prev]').disabled=viewPage<=1; el('[data-view-next]').disabled=viewPage>=grid.pages;
      el('[data-view-left]').hidden=el('[data-view-right]').hidden=grid.column_pages<=1;
      el('[data-view-left]').disabled=viewColumn<=1; el('[data-view-right]').disabled=viewColumn>=grid.column_pages;
    }catch(err){
      if(err.name!=='AbortError'){el('[data-view-table]').replaceChildren();message(error,err.message);}
    }finally{if(pending===controller)projected.removeAttribute('aria-busy');}
  }
  for(const [name,dx,dy] of [['prev',0,-1],['next',0,1],['left',-1,0],['right',1,0]]){
    el('[data-view-'+name+']').addEventListener('click',()=>{viewColumn+=dx;viewPage+=dy;loadProjection();});
  }
  function display() {
    groupedSort='';matrixSort=null;
    const mode = layout.mode;
    document.documentElement.dataset.trackerMode = mode;
    picker.value = mode;
    matrix.hidden = mode !== 'matrix';
    projected.hidden = !['group','pivot'].includes(mode);
    projection.set(mode); message(error);
    pending?.abort();
    el('[data-edit]').hidden = matrix.hidden;
    if(!projected.hidden){viewPage=viewColumn=1;loadProjection();}
    if (!matrix.hidden) load();
  }
  function render(data) {
    result = data;
    start.value = data.days[0];
    const dates = node('tr'), labels = node('tr'), corner = node('th', data.object);
    corner.scope = 'col'; corner.rowSpan = 2; corner.translate = false; dates.append(corner);
    const enableSort=(cell,label,key)=>window.KBTableSort(cell,label,matrixSort===key,matrixDesc,()=>{
      matrixDesc=matrixSort===key?!matrixDesc:false;matrixSort=key;page=1;load();});
    enableSort(corner,data.object,'object');
    const groups = document.createDocumentFragment();
    groups.append(node('colgroup'));
    for (const day of data.days) {
      const group = node('colgroup'); group.span = data.metrics.length; groups.append(group);
      const th = node('th', day); th.colSpan = data.metrics.length; th.scope = 'colgroup'; th.className = 'tl-group'; dates.append(th);
      data.metrics.forEach((name, i) => {
        const field = node('th', name); field.scope = 'col'; field.translate = false;
        if (i === 0) field.className = 'tl-group';
        enableSort(field,name,day+'|'+i);labels.append(field);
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
    if(matrixSort && matrixSort!=='object' && !((result?.days||[]).includes(matrixSort.split('|')[0]) && start.value===result?.days[0]))matrixSort=null;
    if(matrixSort){params.set('matrix_sort',matrixSort);params.set('desc',matrixDesc?'1':'0');}
    for (const field of layout.metrics) params.append('metric', field);
    const feed = document.getElementById('feedKbFeed')?.value;
    if (feed) params.set('feed', feed);
    matrix.setAttribute('aria-busy', 'true');
    try {
      const data = await request(url, null, controller.signal);
      if (!controller.signal.aborted) {
        render(data);
        const filters = {feed, fromMatrix:'1', field:layout.object, value:params.get('q'),
          from:data.days[0], to:data.days[data.days.length - 1], matrixDate:layout.date};
        document.dispatchEvent(new CustomEvent('tracker:scope', {detail:{kind:'matrix', filters}}));
      }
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
    } catch (err) {picker.value = layout.mode; message(error, err.message); openSettings(true);}
    finally {setBusy(false);}
  }
  picker.addEventListener('change', () => {
    const mode = picker.value;
    if (!layout || layout.mode === mode) { openSettings(false); return; }
    if (mode === 'group' || mode === 'pivot') {
      layout = {...layout, mode}; openSettings(false); display(); return;
    }
    draft({...layout, mode});
    if (mode === 'matrix' && (!obj.value || !checked().length)) { openSettings(true); return; }
    save({...layout, mode});
  });
  el('[data-edit]').addEventListener('click', () => {if(settings.hidden) draft(layout); openSettings(settings.hidden);});
  obj.addEventListener('change', () => {
    const selected = checked(); options(date, fields.filter(f => f !== obj.value), date.value === obj.value ? '' : date.value, '记录时间');
    fillMetrics(selected); draftMode = 'matrix';
  });
  date.addEventListener('change', () => {fillMetrics(checked()); draftMode = 'matrix';});
  metrics.addEventListener('change', () => {draftMode = 'matrix';});
  el('[data-apply]').addEventListener('click', () => save({mode:draftMode, object:obj.value, date:date.value, metrics:checked()}));
  for (const control of [start,span]) control.addEventListener('change', () => {page = 1; load();});
  el('[data-find]').addEventListener('input', () => {clearTimeout(findTimer); findTimer = setTimeout(() => {page=1;load();},200);});
  for (const [key,prop] of [['prev','previous'],['next','following']]) {
    el('[data-'+key+']').addEventListener('click', () => {if(result){start.value=result[prop];load();}});
  }
  el('[data-back]').addEventListener('click', () => {if(result && result.page>1){page=result.page-1;load();}});
  el('[data-more]').addEventListener('click', () => {if(result && result.page<result.pages){page=result.page+1;load();}});
  document.addEventListener('tracker:reviewed', load, {signal: tabSignal});
  setBusy(true);
  request(root.dataset.url, null, tabSignal).then(data => {
    fields = data.fields; layout = data.layout;
    projection.reset(fields.map(label=>({label, type:'auto'})));
    if (new URL(location.href).searchParams.has('record')) layout = {...layout, mode:'records'};
    draft(layout); display(); setBusy(false);
  }).catch(err => {message(error,err.message);});
})();
