(() => {
  const tabSignal = window.FosLibrary?.signal;
  const $ = id => document.getElementById(id);
  const edit = $('feedKbEdit');
  if (edit) {
    const dialog = $('feedKbEditDialog'), form = $('feedKbEditForm');
    edit.addEventListener('click', () => {
      form.description.value = form.description.defaultValue;
      dialog.showModal();
    });
    $('feedKbEditCancel').addEventListener('click', () => dialog.close());
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const save = $('feedKbEditSave'); save.disabled = true; $('feedKbEditError').hidden = true;
      try {
        const body = new FormData(form);
        if (form.description.value === form.description.defaultValue) body.delete('description');
        const response = await fetch(form.dataset.url, {
          method: 'POST', body,
          headers: {'X-Requested-With': 'XMLHttpRequest'},
        });
        const data = await response.json();
        if (tabSignal?.aborted) return;
        if (!response.ok || !data.ok) throw new Error(data.message || '保存失败');
        $('feedKbName').textContent = data.name;
        if (data.description) $('feedKbDescription').setAttribute('translate', 'no');
        else $('feedKbDescription').removeAttribute('translate');
        $('feedKbDescription').textContent = data.description || '自动采集的数据会在这里持续更新。';
        form.description.defaultValue = form.description.value = data.description;
        $('feedKbAccess').textContent = data.access_label || data.department;
        Array.from($('feedKbFeed')?.options || []).filter(option => option.value).forEach(option => { option.textContent = data.name; });
        document.title = `${data.name} · 自动采集知识库`;
        dialog.close();
        document.dispatchEvent(new CustomEvent('fos:activefieldschange'));
        if (window.fosToast) fosToast('已保存', 'ok');
      } catch (error) { if (tabSignal?.aborted) return; $('feedKbEditError').textContent = error.message; $('feedKbEditError').hidden = false; }
      finally { save.disabled = false; }
    });
  }
  const panel = $('feedKbData');
  if (!panel) return;
  const endpoint = panel.dataset.url;
  const trackerMode = panel.dataset.mode === 'tracker';
  const state = {rowOffset: 0, rowToken: 0, fields: [], subtables: [], visibleRows: [], selectedRows: new Set()};
  const statusNav = panel.querySelector('.tracker-status-filters');
  let selectedStatus = statusNav?.querySelector('[aria-current]')?.dataset.statusFilter || 'all';
  let queueRevision = '', queueTimer, queueHasWork = false, queueDelay = 2200, rowQuery = '';
  tabSignal?.addEventListener('abort', () => {
    state.rowToken++;
    clearTimeout(queueTimer);
  });
  const editable = Boolean($('feedKbRecordActions') && window.trackerRecordEditor);
  const retrySelected = $('feedKbRetrySelected');
  const uiText = source => window.FOSI18n?.t(source) || source;
  const formatTime = value => value ? new Date(value).toLocaleString(document.documentElement.lang || 'zh-CN') : '—';
  const valueText = value => {
    if (value === null || value === undefined || value === '') return '—';
    if (typeof value === 'object' && value.truncated) return `${value.text}…（原文 ${value.original_chars} 字）`;
    if (typeof value === 'object') return JSON.stringify(value);
    return String(value);
  };
  const element = (tag, className, content) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined) node.textContent = content;
    return node;
  };
  const clear = node => {node._fosChartTooltip?.destroy(); node.replaceChildren();};
  const optionSync = (select, fields, blankLabel) => {
    const selected = select.value;
    clear(select);
    if (blankLabel !== null) select.append(new Option(blankLabel, ''));
    fields.forEach(field => { const option = new Option(field, field); option.setAttribute('translate', 'no'); select.append(option); });
    if (fields.includes(selected)) select.value = selected;
  };

  function syncFields(fields) {
    if (JSON.stringify(state.fields) === JSON.stringify(fields)) return;
    state.fields = fields;
    optionSync($('feedKbFilterField'), fields, '不限字段');
    const columnSelect = $('feedKbColumns');
    const selected = Number(columnSelect.value) || 0;
    clear(columnSelect);
    for (let start = 0; start < fields.length; start += 12) {
      columnSelect.append(new Option(`字段 ${start + 1}–${Math.min(start + 12, fields.length)} / ${fields.length}`, String(start)));
    }
    columnSelect.value = String(selected < fields.length ? selected : 0);
    $('feedKbColumnWrap').hidden = fields.length <= 12;
  }

  function params(kind, offset) {
    const q = new URLSearchParams({
      kind, offset: String(offset), scope: $('feedKbScope').value,
      column_offset: $('feedKbColumns').value || '0',
      feed: $('feedKbFeed').value, q: $('feedKbSearch').value.trim(),
      field: $('feedKbFilterField').value, value: $('feedKbFilterValue').value.trim(),
      from: $('feedKbFrom').value, to: $('feedKbTo').value,
    });
    if (kind === 'rows' && state.sort) {q.set('sort',state.sort);q.set('desc',state.desc?'1':'0');}
    if (kind === 'rows' && statusNav) q.set('status', selectedStatus);
    return q;
  }

  async function readRows(query, token) {
    const url = `${endpoint}?${query}`;
    const get = () => fetch(url, {headers: {'Accept': 'application/json'}, cache: 'no-store', signal: tabSignal});
    // Retry a transient read once. Never retry permissions, redirects or writes.
    let response = await get();
    if (!response.redirected && [500, 502, 503, 504].includes(response.status)) {
      await new Promise(resolve => setTimeout(resolve, 350));
      if (token !== state.rowToken) return;
      response = await get();
    }
    if (response.redirected || response.status === 401) throw new Error(uiText('登录已过期，请刷新页面重新登录'));
    const data = await response.json().catch(() => null);
    if (!response.ok || !data?.ok) {
      const message = response.status === 403 ? '你没有权限查看这些记录。' : '暂时无法读取记录，请稍后重试。';
      throw new Error(data?.message || uiText(message));
    }
    return data;
  }

  function showRun(data) {
    if (trackerMode) return;
    const run = data.latest_run;
    const success = data.latest_success;
    const labels = {completed: '采集成功', failed: '采集失败', running: '正在采集'};
    $('feedKbStatusHeading').textContent = run ? (labels[run.status] || run.status) : '尚未运行采集任务';
    $('feedKbRunMeta').textContent = run ? `${run.feed_name} · ${formatTime(run.finished_at || run.started_at)}${run.error ? ` · ${run.error}` : ''}` : '任务运行后，这里会显示最近一次状态。';
    const counts = run?.counts || {};
    const amount = Number(counts.created || 0) + Number(counts.updated || 0);
    $('feedKbRunCount').textContent = run?.status === 'completed' ? `本次写入 ${amount} 条` : '';
    $('feedKbLastSuccess').hidden = !success || run?.id === success.id;
    if (success && run?.id !== success.id) $('feedKbLastSuccess').textContent = `下方展示最近一次成功采集：${formatTime(success.finished_at)}。`;
    $('feedKbScopeNote').textContent = data.scope === 'latest'
      ? (success ? (data.latest_is_current ? '显示该数据源的当前记录（覆盖更新模式）。' : '显示最近一次成功采集的批次记录。') : '尚无成功采集记录。')
      : '显示已保存的全部历史记录，按记录时间筛选。';
  }

  function updateSelection() {
    if (!editable) return;
    const checks = [...document.querySelectorAll('.fkd-row-select')];
    const count = checks.filter(check => check.checked).length;
    $('feedKbSelectedCount').textContent = uiText(`已选 ${count} 条`);
    $('feedKbSelectedCount').hidden = !count;
    $('feedKbDeleteSelected').hidden = $('feedKbDeleteSelected').disabled = !count;
    if (retrySelected) {
      retrySelected.hidden = retrySelected.disabled = !count || checks.some(c => c.checked && !c.hasAttribute('data-retryable'));
    }
    $('feedKbRecordActions').hidden = !checks.length;
    $('feedKbSelectLoaded').checked = checks.length > 0 && count === checks.length;
    $('feedKbSelectLoaded').indeterminate = count > 0 && count < checks.length;
  }

  const config = $('trkConfigForm');
  let configRevision = 0, savedRevision = 0;
  const openConfig = () => {
    config.dispatchEvent(new Event('tracker:open-config', {bubbles:true}));
    config.closest('details').open = true;
    $('trackerFields').focus();
  };
  document.querySelector('[data-open-extraction]')?.addEventListener('click', openConfig);
  config?.addEventListener('input', () => configRevision++);
  config?.addEventListener('click', event => {
    if (event.target.closest('[data-sub-add], [data-sub-remove]')) configRevision++;
  });
  config?.addEventListener('submit', event => {
    event.preventDefault();
    const save = config.querySelector('[type=submit]');
    if (!save.disabled) void postTracker(save, new FormData(config), configRevision);
  });

  async function postTracker(button, params, savingRevision = null) {
    if (savingRevision === null && configRevision !== savedRevision) {
      window.fosToast?.(uiText('抽取要求尚未保存，请先保存配置。'), 'err');
      openConfig();
      return;
    }
    const editor = $('trackerCellDialog');
    button.disabled = true;
    try {
      const response = await fetch(editor.dataset.url, {
        method: 'POST', signal: tabSignal, body: new URLSearchParams(params),
        headers: {'X-CSRFToken': editor.querySelector('[name=csrfmiddlewaretoken]').value,
                  'X-Requested-With': 'XMLHttpRequest'},
      });
      const data = await response.json();
      if (tabSignal?.aborted) return;
      if (!response.ok || !data.ok) throw new Error(data.message || uiText('操作失败'));
      window.fosToast?.(data.message, 'ok');
      if (savingRevision !== null) savedRevision = savingRevision;
      await loadRows();
    } catch (error) {
      if (!tabSignal?.aborted) window.fosToast?.(error.message, 'err');
    } finally {
      button.disabled = false;
      if (!tabSignal?.aborted) updateSelection();
    }
  }

  function retryButton(record) {
    const button = element('button', 'btn sm outline trk-retry', uiText(record.status === 'failed' ? '重试' : '重新抽取'));
    button.type = 'button';
    button.addEventListener('click', () => postTracker(button, {action: 'row_retry', row_id: record.row_id}));
    return button;
  }

  function recordName(record) {
    const name = record.document_name || record.values?.标题 || record.source_id || '数据记录';
    if (Number.isSafeInteger(record.source_row) && record.source_row > 0) {
      const sheet = record.source_sheet ? `${valueText(record.source_sheet)} · ` : '';
      return `${valueText(name)} · ${sheet}#${record.source_row}`;
    }
    return name;
  }

  async function readRecord(rowId, label) {
    const url = new URL(recordUrl(rowId), location.href);
    if (label) url.searchParams.set('detail', label);
    const response = await fetch(url, {signal: tabSignal});
    const full = await response.json();
    if (!response.ok || !full.ok) throw new Error(full.message || 'HTTP ' + response.status);
    return full;
  }

  let detailRequest = 0;
  function detailButton(record, label) {
    const count = record.detail_counts?.[label];
    if (!count) return document.createTextNode('—');
    const button = element('button', 'trk-detail-open', uiText('查看 ' + count + ' 项'));
    button.type = 'button';
    button.title = label;
    button.setAttribute('aria-haspopup', 'dialog');
    button.setAttribute('aria-controls', 'trackerDetailDialog');
    button.addEventListener('click', async () => {
      const request = ++detailRequest;
      button.disabled = true;
      try {
        const {detail} = await readRecord(record.row_id, label);
        if (request !== detailRequest || tabSignal?.aborted || !button.isConnected) return;
        if (detail.error) throw new Error(detail.error);
        $('trackerDetailDialog').dispatchEvent(new CustomEvent('tracker:show-detail', {
          detail: {label, parent: valueText(recordName(record)), detail},
        }));
      } catch (error) {
        if (request !== detailRequest || tabSignal?.aborted || !button.isConnected) return;
        $('feedKbError').textContent = uiText(error.message);
        $('feedKbError').hidden = false;
      } finally { button.disabled = false; }
    });
    return button;
  }

  function detailFields(record, values, list, fullRecord = false, sources = {}) {
    clear(list);
    Object.entries(values || {}).forEach(([label, value]) => {
      const pair = element('div');
      const subtable = state.subtables.includes(label);
      const head = element('div', 'fkd-detail-field-head');
      head.append(element('dt', 'notranslate', label));
      // Scalar fields accept 2,000 characters. A shortened preview must never
      // become the replacement for a longer value imported from a spreadsheet.
      const completeValue = !(value && typeof value === 'object' && value.truncated);
      const editText = value === null || value === undefined ? ''
        : typeof value === 'object' ? JSON.stringify(value) : String(value);
      if (editable && record.status === 'done' && fullRecord &&
          (subtable || (completeValue && editText.length <= 2000 && state.fields.includes(label)))) {
        const edit = element('button', 'fkd-field-edit', '编辑');
        edit.type = 'button'; edit.setAttribute('aria-label', uiText(`编辑字段：${label}`));
        edit.addEventListener('click', async () => {
          const changed = await window.trackerRecordEditor.open({
            rowId: record.row_id, recordName: recordName(record),
            fields: [{name: label, value, detail: subtable}], selectedField: label,
            expectedUpdatedAt: record.updated_at,
          });
          if (changed) loadRows();
        });
        head.append(edit);
      }
      const description = element('dd', subtable ? '' : 'notranslate');
      if (subtable) description.append(detailButton(record, label));
      else description.textContent = valueText(value);
      for (const source of Array.isArray(sources[label]) ? sources[label] : []) {
        const link = element('a', 'trk-field-source', source.name);
        link.href = source.url; link.target = '_blank'; link.rel = 'noopener';
        description.append(link);
      }
      pair.append(head, description);
      list.append(pair);
    });
  }

  function rowDetail(record, columnCount) {
    const detail = element('tr', 'fkd-detail');
    detail.hidden = true;
    const cell = element('td'); cell.colSpan = columnCount;
    const list = element('dl');
    detailFields(record, record.values, list);
    cell.append(list);
    if (panel.dataset.askUrl) {
      const url = new URL(panel.dataset.askUrl, location.origin);
      url.search = new URLSearchParams({scope_kb: panel.dataset.kb, scope_row: record.row_id});
      const ask = element('a', 'btn sm outline', '询问此记录');
      ask.href = url.href;
      cell.append(ask);
    }
    if (editable && !['running', 'pending'].includes(record.status)) {
      const actions = element('div', 'fkd-detail-actions');
      if (retrySelected && record.source_row == null && record.status !== 'failed') actions.append(retryButton(record));
      const remove = element('button', 'btn sm danger', '删除记录');
      remove.type = 'button';
      remove.addEventListener('click', async () => {
        remove.disabled = true;
        const deleted = await window.trackerRecordEditor.remove([record.row_id], recordName(record));
        if (deleted) loadRows();
        else remove.disabled = false;
      });
      actions.append(remove); cell.append(actions);
    }
    detail.append(cell);
    return detail;
  }

  function renderRowHead(columns) {
    const line = element('tr');
    [trackerMode ? '文档' : '采集对象', ...columns, '记录时间'].forEach((label, index) => {
      const field = index > 0 && index <= columns.length, key = field ? 'field:'+label : index === 0 ? 'title' : 'time';
      const th=element('th',field?'notranslate':'',label); th.scope='col'; line.append(th);
      if (field && state.subtables.includes(label)) return;
      window.KBTableSort(th,field?label:(window.FOSI18n?.t(label)||label),state.sort===key,!!state.desc,()=>{
        state.desc=state.sort===key?!state.desc:false;state.sort=key;loadRows();
      });
    });
    $('feedKbRowsHead').replaceChildren(line);
  }

  function recordUrl(rowId) {
    const query = new URLSearchParams({kind: 'record', row: rowId});
    if (statusNav) query.set('status', 'all');
    return endpoint + '?' + query;
  }

  function setQueueCounts(counts) {
    statusNav.querySelectorAll('[data-status-filter]').forEach(link => {
      link.querySelector('b').textContent = counts[link.dataset.statusFilter];
    });
  }

  function scheduleQueue() {
    clearTimeout(queueTimer);
    if (!tabSignal?.aborted && queueHasWork && !document.hidden && navigator.onLine) queueTimer = setTimeout(checkQueue, queueDelay);
  }

  async function checkQueue() {
    const token = state.rowToken;
    try {
      const response = await fetch(endpoint + '?' + params('progress', 0), {cache: 'no-store', signal: AbortSignal.timeout(10000)});
      if (token !== state.rowToken) return;
      if (response.redirected || [403, 404].includes(response.status)) { queueHasWork = false; return; }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (token !== state.rowToken) return;
      queueHasWork = data.status_counts.processing > 0;
      setQueueCounts(data.status_counts);
      const changed = queueRevision !== data.status_revision;
      queueDelay = changed ? 2200 : Math.min(6500, queueDelay * 1.5);
      if (changed) {
        const inUse = state.selectedRows.size || state.visibleRows.length > 25 || window.getSelection()?.isCollapsed === false
          || panel.querySelector('button[aria-expanded="true"]') || document.querySelector('dialog[open]')
          || rowQuery !== params('rows', 0).toString();
        if (inUse) $('refreshTrackerRows').hidden = false;
        else await loadRows();
      }
    } catch { queueDelay = Math.min(30000, queueDelay * 2); }
    finally { scheduleQueue(); }
  }

  function renderRows(data, append) {
    if (statusNav && data.status_counts) {
      setQueueCounts(data.status_counts);
      queueHasWork = data.status_counts.processing > 0;
      if (!append) {
        queueRevision = data.status_revision;
        rowQuery = params('rows', 0).toString();
        $('refreshTrackerRows').hidden = true;
      }
      scheduleQueue();
    }
    const body = $('feedKbRowsBody');
    const columns = data.columns || data.fields || [];
    state.subtables = data.subtables || [];
    const columnCount = columns.length + state.subtables.length + 2;
    if (!append) { clear(body); renderRowHead([...columns, ...state.subtables]); state.selectedRows.clear(); }
    state.visibleRows = append ? [...state.visibleRows, ...(data.rows || [])] : (data.rows || []);
    for (const record of data.rows || []) {
      const line = element('tr');
      const title = recordName(record);
      const nameCell = element('td', 'fkd-name-cell');
      if (editable && !['running', 'pending'].includes(record.status)) {
        const select = element('input', 'fkd-row-select');
        select.type = 'checkbox'; select.value = String(record.row_id);
        if (retrySelected && record.source_row == null) select.dataset.retryable = '';
        select.setAttribute('aria-label', uiText(`选择记录：${valueText(title)}`));
        select.addEventListener('change', () => {
          if (select.checked) state.selectedRows.add(record.row_id);
          else state.selectedRows.delete(record.row_id);
          updateSelection();
        });
        nameCell.append(select);
      }
      const toggle = element('button', 'fkd-expand notranslate', valueText(title));
      toggle.type = 'button'; toggle.setAttribute('aria-expanded', 'false');
      nameCell.append(toggle); line.append(nameCell);
      if (statusNav) {
        const statuses = {done: ['completed','已完成'], failed: ['failed','失败'], proposed: ['proposed','待确认'],
          pending: ['pending','待抽取'], running: ['pending','抽取中']};
        const [style, label] = statuses[record.status];
        const status = element('div', 'tracker-row-state');
        status.append(element('span', 'doc-badge badge-' + style, uiText(label)));
        const dialog = $('trkConfirmDialog');
        if (dialog && record.status === 'proposed') {
          const review = element('button', 'btn sm outline trk-confirm', uiText('确认变更'));
          review.type = 'button';
          review.dataset.reviewUrl = recordUrl(record.row_id);
          status.append(review);
        } else if (retrySelected && record.status === 'failed' && record.source_row == null) {
          if (record.error) status.title = record.error;
          status.append(retryButton(record));
        }
        nameCell.append(status);
      }
      for (const field of columns) line.append(element('td', 'notranslate', valueText(record.values?.[field])));
      for (const label of state.subtables) {
        const cell = element('td');
        cell.append(detailButton(record, label));
        line.append(cell);
      }
      line.append(element('td', 'fkd-time', record.record_time == null ? formatTime(record.updated_at) : record.record_time || '—'));
      const detail = rowDetail(record, columnCount);
      toggle.addEventListener('click', async () => {
        detail.hidden = !detail.hidden;
        toggle.setAttribute('aria-expanded', String(!detail.hidden));
        if (detail.hidden || detail.dataset.loaded) return;
        detail.dataset.loaded = 'loading';
        try {
          const full = await readRecord(record.row_id);
          const list = detail.querySelector('dl');
          detailFields(record, full.values, list, true, full.field_sources);
          if (full.sources?.length) {
            const files = element('div');
            files.append(element('dt', '', '来源文件'));
            for (const source of full.sources) {
              const link = element('a', 'notranslate', source.name);
              link.href = source.url; link.target = '_blank'; link.rel = 'noopener';
              const item = element('dd'); item.append(link); files.append(item);
            }
            list.append(files);
          }
          detail.dataset.loaded = 'true';
        } catch (error) {
          delete detail.dataset.loaded;
          const list = detail.querySelector('dl'); clear(list);
          const pair = element('div'); pair.append(element('dt', '', '完整字段读取失败'), element('dd', '', error.message));
          list.append(pair);
        }
      });
      body.append(line, detail);
    }
    if (!body.children.length) {
      const line = element('tr'); const cell = element('td', 'fkd-empty', trackerMode ? '当前范围没有追踪记录。' : '当前范围没有采集记录。');
      cell.colSpan = columnCount; line.append(cell); body.append(line);
    }
    $('feedKbMatchCount').textContent = `${data.total_matched} 条匹配`;
    $('feedKbPageInfo').textContent = `已显示 ${Math.min(data.total_matched, data.next_offset ?? data.total_matched)} / ${data.total_matched} 条`;
    $('feedKbMore').hidden = !data.has_more || data.next_offset === null;
    state.rowOffset = data.next_offset;
    updateSelection();
  }

  async function loadRows(append = false) {
    if (tabSignal?.aborted) return;
    const token = ++state.rowToken;
    $('feedKbError').hidden = true;
    $('feedKbMore').disabled = true;
    try {
      const query = params('rows', append ? state.rowOffset : 0);
      const data = await readRows(query, token);
      if (token !== state.rowToken) return;
      if (typeof data.active_fields_all === 'boolean') panel.dataset.sourceField = String(data.active_fields_all);
      if (Array.isArray(data.fields)) syncFields(data.fields);
      if (Array.isArray(data.extraction_fields)) {
        document.dispatchEvent(new CustomEvent('tracker:extraction-fields', {detail:data.extraction_fields}));
      }
      if (data.detail_columns) document.dispatchEvent(new CustomEvent('tracker:detail-columns', {detail:data.detail_columns}));
      showRun(data); renderRows(data, append);
      panel.querySelector('[data-tracker-filter-toggle]').classList.toggle('has-filters',
        ['field','value','from','to'].some(key => query.get(key)));
      const filters = Object.fromEntries(['scope','feed','q','field','value','from','to'].map(k => [k, query.get(k)]));
      if (filters.scope === 'latest') filters.batch = data.latest_success?.id;
      if (query.has('status')) filters.recordStatus = query.get('status');
      document.dispatchEvent(new CustomEvent('tracker:scope', {detail:{kind:'rows', filters}}));
    } catch (error) {
      if (token === state.rowToken) { $('feedKbError').textContent = error.message; $('feedKbError').hidden = false; }
    } finally { if (token === state.rowToken) $('feedKbMore').disabled = false; }
  }

  if (statusNav) {
    $('refreshTrackerRows').addEventListener('click', () => void loadRows());
    document.addEventListener('visibilitychange', scheduleQueue, {signal: tabSignal});
    window.addEventListener('online', scheduleQueue, {signal: tabSignal});
    window.addEventListener('offline', scheduleQueue, {signal: tabSignal});
    window.addEventListener('pagehide', () => clearTimeout(queueTimer), {signal: tabSignal});
    window.addEventListener('pageshow', scheduleQueue, {signal: tabSignal});
  }
  statusNav?.addEventListener('click', event => {
    const link = event.target.closest('[data-status-filter]');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    selectedStatus = link.dataset.statusFilter;
    statusNav.querySelector('[aria-current]')?.removeAttribute('aria-current');
    link.setAttribute('aria-current', 'true');
    const url = new URL(location.href);
    url.searchParams.set('status', selectedStatus);
    history.replaceState(history.state, '', url);
    void loadRows();
  });
  document.addEventListener('tracker:reviewed', () => void loadRows(), {signal: tabSignal});
  $('feedKbFilters').addEventListener('submit', event => { event.preventDefault(); void loadRows(); });
  $('feedKbReset').addEventListener('click', () => {
    $('feedKbFilters').reset(); void loadRows();
  });
  $('feedKbRefresh')?.addEventListener('click', () => void loadRows());
  $('feedKbMore').addEventListener('click', () => void loadRows(true));
  if (editable) {
    $('trkBackfill')?.addEventListener('click', event => postTracker(event.currentTarget, {action: 'backfill'}));
    retrySelected?.addEventListener('click', () => postTracker(retrySelected, {
      action: 'rows_retry', row_ids: JSON.stringify([...state.selectedRows]),
    }));
    $('feedKbSelectLoaded').addEventListener('change', event => {
      document.querySelectorAll('.fkd-row-select').forEach(check => {
        check.checked = event.target.checked;
        if (check.checked) state.selectedRows.add(Number(check.value));
        else state.selectedRows.delete(Number(check.value));
      });
      updateSelection();
    });
    $('feedKbDeleteSelected').addEventListener('click', async () => {
      $('feedKbDeleteSelected').disabled = true;
      const deleted = await window.trackerRecordEditor.remove([...state.selectedRows]);
      if (tabSignal?.aborted) return;
      if (deleted) void loadRows(); else updateSelection();
    });
  }
  $('feedKbScope').addEventListener('change', () => void loadRows());
  $('feedKbColumns').addEventListener('change', () => void loadRows());
  $('feedKbFeed').addEventListener('change', () => void loadRows());
  document.addEventListener('fos:activefieldschange', () => {
    syncFields([]);
    state.sort = '';
    $('feedKbFilterField').value = '';
    $('feedKbColumns').value = '0';
    void loadRows();
  }, {signal: tabSignal});
  void loadRows();
})();
