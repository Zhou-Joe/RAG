/* Read-only projections share one grid and never submit extraction changes. */
(() => {
  'use strict';
  const t = value => window.FOSI18n?.t(value) || value;
  const node = (tag, value) => {
    const n = document.createElement(tag);
    if (value !== undefined) n.textContent = value;
    return n;
  };
  function drawTable(target, data, sorting) {
    target.replaceChildren();
    if (!data || !data.rows.length) {target.append(node('p', t('没有匹配的记录'))); return;}
    const table = node('table'), head = table.createTHead(), body = table.createTBody();
    const header = head.insertRow(), bands = data.headers.some(col => col.group);
    const labels = bands ? head.insertRow() : header;
    const th = (parent, value, scope) => {const cell = node('th', value); cell.scope = scope; cell.translate=false; parent.append(cell); return cell;};
    const sortable = (parent, col) => {
      const cell=th(parent,col.label,'col');
      if(sorting && col.sort !== undefined) {
        const key=JSON.stringify(col.sort);
        window.KBTableSort(cell,col.label,key===sorting.key,sorting.desc,()=>sorting.select(col.sort));
      }
      return cell;
    };
    for (let i=0;i<data.headers.length;) {
      const col = data.headers[i];
      if (bands && col.group) {
        let end = i+1;
        while (end<data.headers.length && data.headers[end].group === col.group) end++;
        th(header, col.group, 'colgroup').colSpan = end-i;
        while (i<end) sortable(labels, data.headers[i++]);
      } else {
        const cell = sortable(header,col); if (bands) cell.rowSpan = 2; i++;
      }
    }
    for (const row of data.rows) {
      const tr = body.insertRow();
      row.cells.forEach((value, index) => {
        const cell = index === 0 ? th(tr, undefined, 'row') : tr.insertCell();
        const label = value ?? '—';
        cell.translate = false;
        if (index === 0 && row.url) {
          const link = node('a', label);
          const source = [t('查看原文'), row.source].filter(Boolean).join(' · ');
          link.href = row.url;
          link.title = [source, row.quote].filter(Boolean).join('\n');
          link.setAttribute('aria-label', [label, source].join(' · '));
          cell.append(link);
        } else {
          cell.textContent = label;
        }
      });
    }
    target.append(table);
  }

  function controls(root, reload) {
    const get = name => root.querySelector('[data-' + name + ']');
    const host = get('view-fields'), axis = get('axis'), across = get('across');
    const reduce = get('reduce'), metric = get('metric');
    let fields = [], mode = '';
    function choices(select, allowed, preferred) {
      select.replaceChildren(...allowed.map(field => {
        const item = new Option(field.label, field.label);
        item.translate = false;
        return item;
      }));
      if (allowed.some(f => f.label === preferred)) select.value = preferred;
    }
    function update() {
      host.hidden = !['group','pivot','date'].includes(mode);
      if (host.hidden) return;
      const numeric = ['sum','avg'].includes(reduce.value);
      get('across-label').hidden = mode === 'group';
      get('metric-label').hidden = reduce.value === 'count';
      const dates = fields.filter(f => f.type === 'date');
      choices(across, (mode === 'date' ? dates : fields).filter(f => f.label !== axis.value), across.value);
      choices(metric, fields.filter(f => !numeric || ['number','auto'].includes(f.type)), metric.value);
    }
    host.addEventListener('change', () => { update(); reload(); });
    return {
      reset(columns) {
        fields = columns; reduce.value = 'count';
        for (const op of ['sum','avg']) reduce.querySelector('[value=' + op + ']').disabled =
          !fields.some(f => ['number','auto'].includes(f.type));
        for (const b of root.querySelectorAll('[data-view=pivot],[data-mode=pivot]')) b.hidden = fields.length < 2;
        if (get('view=date')) get('view=date').hidden = fields.length < 2 || !fields.some(f => f.type === 'date');
        axis.replaceChildren(); across.replaceChildren(); metric.replaceChildren();
      },
      set(value) {
        mode = value;
        const allowed = fields.filter(f => mode !== 'date' || fields.some(d => d.type === 'date' && d !== f));
        choices(axis, allowed, axis.value || allowed.find(f => f.type === 'text')?.label);
        update();
      },
      params() {
        return host.hidden ? {} : {project:mode === 'date' ? 'pivot' : mode, axis:axis.value,
          across:across.value, reduce:reduce.value, metric:metric.value};
      }
    };
  }
  window.TrackerViews = {drawTable, controls};
})();
