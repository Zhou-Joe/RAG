export function initAnalysis(root, signal) {
  const $ = id => root.querySelector('#' + id);
  const panel = $('feedKbAggregate');
  if (!panel) return;
  const endpoint = panel.dataset.url;
  const trackerMode = panel.dataset.mode === 'tracker';
  const documentMode = panel.dataset.mode === 'documents';
  const origin = new URLSearchParams(location.search);
  const batchScope = origin.get('scope') === 'latest' && panel.dataset.mode === 'feed';
  const inherited = origin.get('field') && origin.get('value') ? {
    field:origin.get('field'), op:origin.get('match') || 'contains',
    value:origin.get('match') === 'between' ? [origin.get('value'), origin.get('end')] : origin.get('value'),
    type:origin.get('type') || 'text'
  } : null;
  const fromList = origin.get('from') || origin.get('to');
  function applyContext() {
    const labels = [];
    if (batchScope) labels.push(uiText('最新成功采集'));
    if (origin.get('feed')) {
      const feed = $('feedKbFeed');
      feed.value = origin.get('feed');
      if (feed.value !== origin.get('feed')) {
        $('analysisContextText').textContent=uiText('所选数据源不可用，请重新选择。');
        $('analysisContext').hidden=false;
        return false;
      }
      if (feed.selectedOptions?.length) labels.push(feed.selectedOptions[0].textContent);
    }
    $('feedKbSearch').value = origin.get('q') || '';
    if (inherited) {
      const operators = {contains:'包含',eq:'=',gte:'≥',lte:'≤',between:'介于'};
      labels.push([inherited.field,uiText(operators[inherited.op] || inherited.op),
        [inherited.value].flat().join(' – ')].join(' '));
    }
    if (fromList || batchScope) {
      const range = fromList ? [origin.get('from')||'…',origin.get('to')||'…'].join(' – ') : uiText('最新成功采集');
      for (const control of panel.querySelectorAll('[data-fkd-range="all"], #feedKbAnalysisPreset option[value="all"]')) {
        control.textContent = range;
      }
    }
    if (origin.get('matrixDate')) labels.push(origin.get('matrixDate'));
    if (origin.get('fromMatrix')) labels.push(uiText('统计明细记录，包含同日重复项。'));
    const status=origin.get('recordStatus');
    if(status && status!=='done') labels.push(uiText('仅统计已完成记录'));
    if (labels.length || origin.get('q')) {
      $('analysisContext').hidden = false;
      $('analysisContextText').textContent = [uiText('来自追踪表'),...labels].join(' · ');
    }
    return true;
  }
  const state = {summaryOffset: 0, summaryToken: 0, fields: [], objects: [], trendSeries: [], trendMeta: {},
    hiddenObjects: new Set(), numericFields: [], temporalFields: [], objectChoices: [], objectOffset: 0,
    optionsToken: 0, optionsLoading: false, analysisLoading: false, optionsError: false};
  const MAX_SERIES = 8;
  const SERIES_COLORS = ['#2f6f9f', '#c2410c', '#3d7a3f', '#7b3fa0', '#a16207', '#0f766e', '#b91c1c', '#334155'];
  const uiText = source => window.FOSI18n?.t(source) || source;
  const periodMode = () => $('feedKbAnalysisMode').value === 'trend';
  const periodUnit = () => $('feedKbGroup').value.slice('$period:'.length);
  const periodSpan = () => Math.max(1, parseInt($('feedKbPeriodSpan').value, 10) || 1);
  const periodScopeNote = documentMode ? '按文档入库时间比较。' : '按分析时间范围比较已保存历史；对象精确匹配，空周期不补零。覆盖更新仅保留当前快照。';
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
  // 对象值多选：一个对象一条曲线，图例按颜色对应
  function renderChips() {
    const host = $('feedKbTrendChips');
    host.hidden = !state.objects.length;
    clear(host);
    state.objects.forEach((name, index) => {
      const chip = element('span', 'fkd-chip notranslate');
      const swatch = element('i', 'fkd-chip-color');
      swatch.style.background = SERIES_COLORS[index % SERIES_COLORS.length];
      const label = element('span', 'fkd-chip-name', name);
      label.title = name;
      const drop = element('button', 'fkd-chip-x');
      drop.type = 'button'; drop.textContent = '×'; drop.dataset.object = name;
      drop.setAttribute('aria-label', `${uiText('移除对象')}：${name}`);
      chip.append(swatch, label, drop);
      host.append(chip);
    });
    $('feedKbObjectCount').textContent = state.objects.length ? uiText(`已选 ${state.objects.length} / 8 个对象`) : uiText('选择对象');
    $('feedKbObjectClear').disabled = !state.objects.length;
    $('feedKbObjectStatus').textContent = state.objects.length === MAX_SERIES
      ? uiText('已达到 8 个对象上限，可取消已选项后继续选择。') : uiText('从已保存历史中选择对象。');
    updateApplyState();
  }
  function clearObjects() {
    state.objects = []; state.hiddenObjects.clear(); $('feedKbTrendValue').value = '';
    renderChips();
  }
  function toggleObject(name, selected) {
    if (selected && !state.objects.includes(name) && state.objects.length < MAX_SERIES) state.objects.push(name);
    else if (!selected) state.objects = state.objects.filter(value => value !== name);
    markAnalysisChanged(); renderChips(); renderObjectChoices(name);
  }
  const optionSync = (select, fields, blankLabel) => {
    const selected = select.value;
    clear(select);
    if (blankLabel !== null) select.append(new Option(blankLabel, ''));
    fields.forEach(field => { const option = new Option(field, field); if (!documentMode) option.setAttribute('translate', 'no'); select.append(option); });
    if (fields.includes(selected)) select.value = selected;
  };

  function syncMeasures() {
    const operation = $('feedKbOperation').value;
    let fields = state.numericFields;
    let hint = '仅列出时间范围内含有效数字的字段；数字字符串也可参与统计。';
    if (operation === 'distinct_count') {
      fields = state.fields;
      hint = '统计字段中不同的非空值。';
    } else if (!periodMode() && ['min', 'max'].includes(operation) && state.temporalFields.length) {
      fields = state.fields.filter(field => state.numericFields.includes(field) || state.temporalFields.includes(field));
      hint = '可比较数值、日期或时刻。';
    }
    const select = $('feedKbMeasure'), previous = select.value;
    optionSync(select, fields, fields.length ? null : '没有可用的统计字段');
    select.disabled = !fields.length;
    $('feedKbNumericNote').textContent = uiText(fields.length ? hint : '当前范围没有适用的字段，可调整时间范围或使用记录数。');
    return previous && select.value !== previous;
  }

  function syncFields(fields) {
    if (JSON.stringify(state.fields) === JSON.stringify(fields)) return false;
    markAnalysisChanged();
    state.fields = fields;
    optionSync($('feedKbFilterField'), fields, '不限字段');
    optionSync($('feedKbSummaryGroup'), fields, '不分组（总体）');
    const selectedMeasure = $('feedKbMeasure').value;
    const trendField = $('feedKbTrendField');
    const selectedTrendField = trendField.value;
    clear(trendField);
    const sourceField = trackerMode ? '$document_name' : '$source_id';
    const allowSourceField = panel.dataset.sourceField !== 'false';
    if (allowSourceField) trendField.append(new Option(trackerMode ? '文档名' : '来源 ID', sourceField));
    fields.forEach(field => { const option = new Option(field, field); if (!documentMode) option.setAttribute('translate', 'no'); trendField.append(option); });
    trendField.value = [...(allowSourceField ? [sourceField] : []), ...fields].includes(selectedTrendField)
      ? selectedTrendField : (['景点', '设备', '标题'].find(field => fields.includes(field)) || trendField.options[0]?.value || '');
    if (trendField.value !== selectedTrendField) {
      clearObjects();
    }
    syncPeriodControls();
    return (periodMode() && trendField.value !== selectedTrendField)
      || ($('feedKbOperation').value !== 'count' && $('feedKbMeasure').value !== selectedMeasure);
  }

  function params(kind, offset) {
    const q = new URLSearchParams({kind, offset: String(offset), scope: batchScope ? 'latest' : 'history', feed: $('feedKbFeed').value,
      from: $('feedKbAnalysisFrom').value, to: $('feedKbAnalysisTo').value});
    if (panel.dataset.source) q.set('source', panel.dataset.querySheet ? 'sheet:' + panel.dataset.querySheet : panel.dataset.source);
    if (kind !== 'trend' && $('feedKbAnalysisPreset').value === 'all') { q.delete('from'); q.delete('to'); }
    const field = $('feedKbFilterField').value, value = $('feedKbSearch').value.trim();
    if (batchScope && origin.get('batch')) q.set('batch',origin.get('batch'));
    const matrixDate = origin.get('matrixDate');
    if (!matrixDate && fromList && $('feedKbAnalysisPreset').value === 'all') {
      for (const key of ['from','to']) {
        if (origin.get(key)) q.set(key,origin.get(key)); else if (kind !== 'trend') q.delete(key);
      }
    }
    const conditions = inherited ? [inherited] : [];
    if (matrixDate && $('feedKbAnalysisPreset').value === 'all') {
      conditions.push({field:matrixDate, op:'between', type:'date', value:[origin.get('from'), origin.get('to')]});
    }
    if (value && field) conditions.push({field, op:'contains', value});
    else if (value) q.set('analysis_search', value);
    if (conditions.length) q.set('analysis_filters',JSON.stringify(conditions));
    if (kind === 'summary') {
      q.set('group', $('feedKbSummaryGroup').value);
      q.set('op', $('feedKbOperation').value);
      if ($('feedKbOperation').value !== 'count') q.set('measure', $('feedKbMeasure').value);
    } else if (kind === 'options') {
      q.set('object_field', periodMode() ? $('feedKbTrendField').value : '');
      q.set('object_query', $('feedKbTrendValue').value.trim());
      q.set('object_offset', String(offset));
    } else if (kind === 'trend') {
      q.set('object_field', $('feedKbTrendField').value);
      // 对象可多选：重复同名参数，值里的逗号不会被误拆
      state.objects.forEach(name => q.append('object_value', name));
      q.set('period', periodUnit());
      q.set('span', String(periodSpan()));
      q.set('op', $('feedKbOperation').value);
      if ($('feedKbOperation').value !== 'count') q.set('measure', $('feedKbMeasure').value);
    }
    return q;
  }

  async function request(kind, offset) {
    const response = await fetch(`${endpoint}?${params(kind, offset)}`, {signal, headers: {'Accept': 'application/json'}});
    if (!response.headers.get('Content-Type')?.includes('application/json')) {
      throw new Error(uiText('未能加载分析数据，请重试。'));
    }
    const data = await response.json();
    if (!response.ok || !data.ok) throw new Error(data.message || `HTTP ${response.status}`);
    return data;
  }

  function setAnalysisControls(open) {
    const controls = $('feedKbAnalysisControls'), toggle = $('feedKbAnalysisControlsToggle');
    if (!controls || !toggle) return;
    controls.hidden = !open; toggle.setAttribute('aria-expanded', String(open));
    if (!open) setObjectOpen(false);
  }

  function initCompactAnalysis() {
    const form = $('feedKbAnalysisForm');
    if (!form || $('feedKbAnalysisToolbar')) return;
    const modes = form.querySelector('.fkd-mode-switch'), footer = form.querySelector('.fkd-analysis-footer');
    const apply = $('feedKbApply'), exportButton = $('feedKbExport');
    const toolbar = element('div', 'fkd-analysis-toolbar'); toolbar.id = 'feedKbAnalysisToolbar';
    const query = element('div', 'fkd-query-summary'); query.id = 'feedKbQuerySummary';
    query.setAttribute('aria-live', 'polite');
    const toggle = element('button', 'btn outline fkd-analysis-configure', uiText('筛选与设置'));
    toggle.id = 'feedKbAnalysisControlsToggle'; toggle.type = 'button';
    toggle.setAttribute('aria-controls', 'feedKbAnalysisControls'); toggle.setAttribute('aria-expanded', 'false');
    const controls = element('div', 'fkd-analysis-controls'); controls.id = 'feedKbAnalysisControls'; controls.hidden = true;
    if (footer) footer.remove();
    toolbar.append(modes, query, toggle, apply);
    while (form.firstChild) controls.appendChild(form.firstChild);
    form.append(toolbar, controls);
    const header = $('feedKbAggregate').querySelector('.fkd-analysis-heading');
    if (header) header.appendChild(exportButton);
    toggle.addEventListener('click', () => setAnalysisControls(controls.hidden));
    form.addEventListener('invalid', () => setAnalysisControls(true), true);
  }

  function updateApplyState() {
    const needsNumber = $('feedKbOperation').value !== 'count';
    $('feedKbApply').disabled = state.analysisLoading || state.optionsLoading || state.optionsError
      || !$('feedKbAnalysisFrom').value || !$('feedKbAnalysisTo').value
      || (needsNumber && !$('feedKbMeasure').value) || (periodMode() && !state.objects.length);
    $('feedKbExport').disabled = state.exporting || state.analysisLoading || state.analysisDirty
      || !state.analysisValid || !state.appliedSignature;
    syncCompactSummary();
  }

  function markAnalysisChanged() {
    ++state.summaryToken; state.analysisLoading = false;
    state.analysisDirty = true;
    $('feedKbSummaryMore').hidden = true; $('feedKbSummaryMore').disabled = true;
    $('feedKbAggregateNote').textContent = uiText('设置已修改，点击“应用分析”更新结果。');
    updateApplyState();
  }

  function renderObjectChoices(focusName) {
    const host = $('feedKbObjectOptions'); clear(host);
    state.objectChoices.forEach(name => {
      const row = element('label', 'fkd-object-option');
      const check = element('input'); check.type = 'checkbox'; check.checked = state.objects.includes(name);
      check.dataset.object = name;
      check.disabled = state.optionsLoading || state.optionsError
        || (!check.checked && state.objects.length >= MAX_SERIES);
      check.addEventListener('change', () => toggleObject(name, check.checked));
      const label = element('span', 'notranslate', name); label.title = name;
      row.append(check, label); host.append(row);
      if (name === focusName) check.focus();
    });
    if (!state.objectChoices.length) host.append(element('p', 'fkd-object-empty',
      uiText(state.optionsLoading ? '正在读取对象…' : '没有匹配对象，请调整搜索或时间范围。')));
  }

  function setObjectOpen(open, restoreFocus = false) {
    $('feedKbObjectPopover').hidden = !open;
    $('feedKbObjectToggle').setAttribute('aria-expanded', String(open));
    if (open) { $('feedKbTrendValue').focus(); void loadOptions(); }
    else if (restoreFocus) $('feedKbObjectToggle').focus();
  }

  async function loadOptions(append = false) {
    const token = ++state.optionsToken;
    $('feedKbOptionsRetry').hidden = true;
    const first = $('feedKbAnalysisFrom').value, last = $('feedKbAnalysisTo').value;
    state.optionsError = false;
    if (!append) state.objectChoices = [];
    if (first && last && first >= last) {
      state.optionsError = true; state.optionsLoading = false;
      $('feedKbAggregateNote').textContent = uiText('开始时间必须早于结束时间。'); renderObjectChoices(); updateApplyState(); return false;
    }
    state.optionsLoading = true; updateApplyState();
    renderObjectChoices();
    $('feedKbObjectOptions').setAttribute('aria-busy', 'true'); $('feedKbObjectMore').disabled = true;
    try {
      const data = await request('options', append ? state.objectOffset : 0);
      if (token !== state.optionsToken) return false;
      syncFields(data.fields || []);
      state.timezone = data.timezone;
      state.dataFrom = data.data_from; state.dataTo = data.data_to;
      state.numericFields = data.numeric_fields || [];
      state.temporalFields = data.temporal_fields || [];
      if (syncMeasures() && $('feedKbOperation').value !== 'count') markAnalysisChanged();
      $('feedKbNumericNote').hidden = $('feedKbOperation').value === 'count';
      $('feedKbRangeNote').replaceChildren(element('span', 'notranslate', data.timezone),
        document.createTextNode(' · '), element('span', '', data.date_field ? uiText('日期字段') + ' · ' + data.date_field : uiText(documentMode ? '按文档入库时间统计。' : '按记录时间筛选，结束时间不包含在内。')));
      const scopeNote = $('feedKbAnalysisScope');
      scopeNote.hidden = data.all_files_ready !== false;
      scopeNote.textContent = scopeNote.hidden ? '' : uiText('部分文件仍在整理，本次仅统计已完成的记录。');
      state.objectChoices = [...new Set([...(append ? state.objectChoices : []), ...(data.object_values || [])])];
      state.objectOffset = data.object_next_offset;
      $('feedKbObjectMore').hidden = !data.object_has_more;
      renderObjectChoices(); return true;
    } catch (error) {
      if (token === state.optionsToken) {
        state.optionsError = true; $('feedKbAggregateNote').textContent = error.message;
        $('feedKbOptionsRetry').hidden = false;
        clear($('feedKbObjectOptions')); $('feedKbObjectOptions').append(element('p', 'fkd-object-empty', error.message));
      }
      return false;
    } finally {
      if (token === state.optionsToken) {
        state.optionsLoading = false; $('feedKbObjectOptions').setAttribute('aria-busy', 'false');
        $('feedKbObjectMore').disabled = false;
        if (!state.optionsError) renderObjectChoices();
        updateApplyState();
      }
    }
  }

  function dateInput(value) {
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
      timeZone: state.timezone, year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    }).formatToParts(value).map(part => [part.type, part.value]));
    return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
  }

  function setRangePreset(preset) {
    $('feedKbAnalysisPreset').value = preset;
    syncPeriodControls();
    if (preset === 'custom') return;
    if (preset === 'all' && state.dataFrom && state.dataTo) {
      $('feedKbAnalysisFrom').value = dateInput(new Date(Math.floor(new Date(state.dataFrom).getTime() / 60000) * 60000));
      $('feedKbAnalysisTo').value = dateInput(new Date(Math.floor(new Date(state.dataTo).getTime() / 60000) * 60000 + 60000));
      return;
    }
    const now = new Date(), to = dateInput(new Date(Math.floor(now.getTime() / 60000) * 60000 + 60000));
    const ago = new Date(now.getTime() - ({'24h': 1, '7d': 7, '30d': 30, 'all': 7}[preset] || 0) * 86400000);
    $('feedKbAnalysisFrom').value = preset === 'today' ? to.slice(0, 10) + 'T00:00' : dateInput(ago);
    $('feedKbAnalysisTo').value = to;
  }

  function chart(groups, groupName, totalGroups) {
    const host = $('feedKbChart'); clear(host);
    const values = groups.map(group => number(group.metrics?.value));
    const max = Math.max(0, ...values.filter(value => value !== null).map(Math.abs));
    if (!groups.length || !values.some(value => value !== null)) { host.append(element('p', 'fkd-empty', '当前范围没有可绘制的数值。')); return; }
    for (const group of groups) {
      const numeric = number(group.metrics?.value);
      const label = groupName ? valueText(group.by?.[groupName]) : '总体';
      const item = element('div', 'fkd-chart-row');
      item.append(element('span', 'fkd-chart-label notranslate', label));
      const rail = element('div', 'fkd-chart-rail');
      const bar = element('div', 'fkd-chart-bar');
      bar.style.width = `${numeric === null || numeric === 0 ? 0 : Math.max(1, Math.abs(numeric) / max * 100)}%`;
      rail.append(bar); item.append(rail, element('strong', '', numeric !== null ? valueText(group.metrics.value) : '—'));
      host.append(item);
    }
    if (totalGroups > groups.length) host.append(element('p', 'fkd-subnote', '图表显示已加载的分组；点击“显示更多分组”继续查看。'));
  }

  function renderSummary(data, append, snapshot) {
    const groupName = snapshot.group;
    const numeric = !snapshot.temporal && ['sum', 'avg', 'min', 'max'].includes(snapshot.operation);
    state.renderedMode = 'summary'; state.trendSeries = []; $('feedKbLegend').hidden = true;
    const body = $('feedKbSummaryBody');
    $('feedKbSummaryTableWrap').setAttribute('aria-label', '汇总表，可横向滚动');
    $('feedKbChart').setAttribute('aria-label', '汇总统计图');
    if (!append) {
      clear(body);
      const line = element('tr');
      const headers = [groupName || '范围', '统计值'];
      if (numeric) headers.push('参与计算的数值条数');
      headers.forEach(label => line.append(element('th', '', label)));
      $('feedKbSummaryHead').replaceChildren(line);
    }
    for (const group of data.groups || []) {
      const line = element('tr');
      const valid = group.valid_numeric_values?.value;
      const values = [groupName ? valueText(group.by?.[groupName]) : '总体', valueText(group.metrics?.value)];
      if (numeric) values.push(valueText(valid));
      values.forEach((value, index) => line.append(element('td', index === 0 && groupName ? 'notranslate' : '', value)));
      body.append(line);
    }
    if (!body.children.length) {
      const line = element('tr'); const cell = element('td', 'fkd-empty', '当前范围没有可汇总的记录。');
      cell.colSpan = numeric ? 3 : 2; line.append(cell); body.append(line);
    }
    const groups = state.summaryGroups = append ? [...(state.summaryGroups || []), ...(data.groups || [])] : (data.groups || []);
    if (snapshot.temporal) {
      $('feedKbChart').replaceChildren(element('p', 'fkd-empty', uiText('日期和时刻的结果可在表格中查看。')));
    } else {
      chart(groups, groupName, data.total_groups || 0);
    }
    $('feedKbSummaryInfo').textContent = `匹配 ${data.total_matched} 条 · 已显示 ${groups.length} / ${data.total_groups || 0} 组`;
    const note = numeric ? '数值统计排除空值和无法解析的内容；表格列出实际参与计算的条数。'
      : snapshot.temporal ? '按有效的日期或时刻比较。'
      : snapshot.operation === 'distinct_count' ? '统计字段中不同的非空值。'
      : documentMode ? '按文档入库时间统计。' : '记录数基于全部匹配记录。';
    $('feedKbAggregateNote').textContent = uiText(note);
    $('feedKbSummaryMore').hidden = !data.has_more || data.next_offset === null;
    state.summaryOffset = data.next_offset;
  }

  const numberText = value => value === null || value === undefined ? '—'
    : new Intl.NumberFormat(document.documentElement.lang || 'zh-CN', {maximumFractionDigits: 8}).format(value);

  const chartField = () => $('feedKbChartMode').value;
  const modeNames = {value: '数值', change: '较上期变化', change_pct: '变化率（%）'};
  const pointMetric = point => {
    const mode = chartField();
    if (mode === 'change') return point.change;
    if (mode === 'change_pct') return point.change_pct;
    return point.value;
  };
  const number = value => (value === null || value === undefined || !Number.isFinite(Number(value))
    ? null : Number(value));

  function renderLegend() {
    const legend = $('feedKbLegend');
    clear(legend);
    const series = state.trendSeries || [];
    legend.hidden = state.renderedMode !== 'trend' || !series.length || $('feedKbChart').hidden;
    if (legend.hidden) return;
    series.forEach((item, index) => {
      const off = state.hiddenObjects.has(item.object_value);
      const chip = element('button', `fkd-legend-item${off ? ' is-off' : ''}`);
      chip.type = 'button';
      chip.dataset.object = item.object_value;
      chip.setAttribute('aria-pressed', String(!off));
      chip.title = off ? uiText('点击在图里显示该对象') : uiText('点击从图里隐藏该对象');
      const swatch = element('i', 'fkd-legend-color');
      swatch.style.background = SERIES_COLORS[index % SERIES_COLORS.length];
      const last = [...item.points].reverse().find(point => point.value !== null);
      chip.append(swatch, element('span', 'fkd-legend-name notranslate', item.object_value),
                  element('span', 'fkd-legend-value', last ? numberText(last.value) : '—'));
      legend.append(chip);
    });
  }

  function drawTrend() {
    const host = $('feedKbChart'); clear(host);
    renderLegend();
    const all = state.trendSeries || [];
    const shown = all.filter(item => !state.hiddenObjects.has(item.object_value));
    const labels = all.length ? all[0].points.map(point => point.label) : [];
    const lines = shown.map(item => item.points.map(point => number(pointMetric(point))));
    const values = lines.flat().filter(value => value !== null);
    if (!labels.length || !values.length) {
      host.append(element('p', 'fkd-empty', uiText('当前范围或口径没有可绘制的数值。')));
      return;
    }
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 900 260');
    svg.setAttribute('role', 'group');
    svg.setAttribute('aria-label', uiText('周期趋势图'));
    const tooltip = window.FosChartTooltip?.create(host);
    const add = (tag, attrs, parent = svg) => {
      const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
      Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, String(value)));
      parent.append(node);
      return node;
    };
    const minValue = Math.min(...values), maxValue = Math.max(...values);
    const padding = maxValue === minValue ? Math.max(1, Math.abs(maxValue) * 0.1) : 0;
    const low = minValue - padding, high = maxValue + padding;
    const x = index => 52 + index / Math.max(1, labels.length - 1) * 822;
    const y = value => 216 - (value - low) / Math.max(1e-9, high - low) * 182;
    [0, 0.5, 1].forEach(fraction => {
      const ordinate = 216 - fraction * 182;
      add('line', {x1: 52, y1: ordinate, x2: 874, y2: ordinate, class: 'fkd-trend-grid'});
      const tick = add('text', {x: 47, y: ordinate + 4, 'text-anchor': 'end', class: 'fkd-trend-axis'});
      tick.textContent = numberText(low + (high - low) * fraction);
    });
    if (low < 0 && high > 0) {
      add('line', {x1: 52, y1: y(0), x2: 874, y2: y(0), class: 'fkd-trend-zero'});
    }
    lines.forEach((points, seriesIndex) => {
      const color = SERIES_COLORS[(all.findIndex(item => item === shown[seriesIndex])) % SERIES_COLORS.length];
      let segment = [];
      const flush = () => {
        if (segment.length > 1) {
          const line = add('polyline', {points: segment.join(' '), class: 'fkd-trend-line'});
          line.style.stroke = color;          // 类里的 stroke 优先级比表现属性高，写进 style
        }
        segment = [];
      };
      points.forEach((value, index) => {
        if (value === null) { flush(); return; }
        segment.push(`${x(index)},${y(value)}`);
      });
      flush();
      points.forEach((value, index) => {
        if (value === null) return;
        const dot = add('circle', {cx: x(index), cy: y(value), r: labels.length > 150 ? 1.6 : 2.2,
          class: 'fkd-trend-dot', 'aria-hidden': 'true', 'vector-effect': 'non-scaling-stroke'});
        dot.style.fill = color; dot.style.stroke = color;
        const label = `${labels[index]} · ${shown[seriesIndex].object_value}: ${numberText(value)}`;
        const hit = add('circle', {cx: x(index), cy: y(value), r: 9, class: 'fkd-trend-hit',
          tabindex: '0', role: 'img', 'aria-label': label});
        if (tooltip) tooltip.bind(hit, () => [shown[seriesIndex].object_value, labels[index],
          `${uiText(modeNames[chartField()] || '')}: ${numberText(value)}`], {marker: dot});
        else add('title', {}, hit).textContent = label;
      });
    });
    [...new Set([0, Math.floor((labels.length - 1) / 2), labels.length - 1])].forEach(index => {
      const label = add('text', {x: x(index), y: 248,
        'text-anchor': index === 0 ? 'start' : index === labels.length - 1 ? 'end' : 'middle',
        class: 'fkd-trend-axis'});
      label.textContent = labels[index];
    });
    host.append(svg);
    const note = element('p', 'fkd-subnote');
    note.append(element('span', '', uiText('图表口径')), document.createTextNode(': '),
      element('span', '', uiText(modeNames[chartField()] || '')), document.createTextNode(' · '),
      element('span', '', uiText('点击图例可显示或隐藏某个对象。')));
    host.append(note);
  }

  function changeText(point) {
    if (point.change === null) return '—';
    const rate = point.change_pct === null ? '' : ` (${point.change_pct > 0 ? '+' : ''}${numberText(point.change_pct)}%)`;
    return `${point.change > 0 ? '+' : ''}${numberText(point.change)}${rate}`;
  }

  function renderTrend(data) {
    state.renderedMode = 'trend';
    state.trendSeries = data.series && data.series.length
      ? data.series : [{object_value: data.object_value || '对象', points: data.points || []}];
    state.trendMeta = data;
    state.hiddenObjects = new Set([...state.hiddenObjects]
      .filter(name => state.trendSeries.some(item => item.object_value === name)));
    const series = state.trendSeries;
    const single = series.length === 1;
    const points = series[0].points;
    const body = $('feedKbSummaryBody'); clear(body);
    const headings = element('tr');
    headings.append(element('th', '', '周期'));
    series.forEach(item => {
      for (const label of ['统计值', '较上期变化']) {
        const heading = element('th');
        if (!single) heading.append(element('span', 'notranslate', item.object_value), document.createTextNode(' · '));
        heading.append(element('span', '', uiText(label)));
        headings.append(heading);
      }
    });
    if (single) ['变化率', '记录数', '有效数值'].forEach(label => headings.append(element('th', '', label)));
    $('feedKbSummaryHead').replaceChildren(headings);
    for (const [index, point] of points.entries()) {
      const row = element('tr');
      row.append(element('td', '', point.label));
      series.forEach(item => {
        const current = item.points[index] || {};
        row.append(element('td', 'fkd-trend-number', numberText(current.value)));
        row.append(element('td', 'fkd-trend-number', changeText(current)));
      });
      if (single) {
        let rate = point.change_pct === null ? '—' : `${point.change_pct > 0 ? '+' : ''}${numberText(point.change_pct)}%`;
        if (point.comparison === 'zero_baseline') rate = '—（上期为 0）';
        else if (point.comparison === 'no_previous_value' && index > 0) rate = '—（上期无数据）';
        row.append(element('td', 'fkd-trend-number', rate));
        row.append(element('td', 'fkd-trend-number', String(point.records)));
        row.append(element('td', 'fkd-trend-number',
          point.valid_numeric_values === null ? '—' : String(point.valid_numeric_values)));
      }
      body.append(row);
    }
    if (!points.length) {
      const row = element('tr'), cell = element('td', 'fkd-empty',
        uiText('这些对象在当前日期范围内没有已完成记录。'));
      cell.colSpan = single ? 6 : 1 + series.length * 2; row.append(cell); body.append(row);
    }
    drawTrend();
    const records = series.reduce((sum, item) => sum + item.points.reduce((total, point) => total + point.records, 0), 0);
    const info = [data.period_label || '', `${series.length} 个对象`, `${points.length} 个周期`,
      `${records} 条记录`, data.timezone];
    if (data.measure_unit) info.push(data.measure_unit);
    $('feedKbSummaryInfo').replaceChildren(...info.flatMap((part, index) =>
      [...(index ? [document.createTextNode(' · ')] : []), element('span', '', uiText(part))]));
    $('feedKbAggregateNote').textContent = periodScopeNote;
    $('feedKbSummaryMore').hidden = true;
    $('feedKbSummaryTableWrap').setAttribute('aria-label', '周期对比表，可横向滚动');
    $('feedKbChart').setAttribute('aria-label', '周期趋势图');
  }

  function syncPeriodControls() {
    const period = periodMode();
    $('feedKbObjectControls').hidden = !period;
    $('feedKbSummaryGroupWrap').hidden = period;
    $('feedKbPeriodWrap').hidden = !period;
    if ($('feedKbCustomPeriod')) $('feedKbCustomPeriod').hidden = !period;
    $('feedKbMeasureWrap').hidden = $('feedKbOperation').value === 'count';
    $('feedKbNumericNote').hidden = $('feedKbOperation').value === 'count';
    $('feedKbChartModeWrap').hidden = !period || $('feedKbChart').hidden;
    if ($('feedKbCustomRange')) $('feedKbCustomRange').hidden = $('feedKbAnalysisPreset').value !== 'custom';
    const maximum = {minute: 180, hour: 72, day: 92, week: 26, month: 60, year: 20}[periodUnit()];
    $('feedKbPeriodSpan').max = maximum;
    if (periodSpan() > maximum) $('feedKbPeriodSpan').value = maximum;
    document.querySelectorAll('[data-fkd-mode]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.fkdMode === $('feedKbAnalysisMode').value)));
    document.querySelectorAll('[data-fkd-operation]').forEach(button => {
      button.hidden = period && button.dataset.fkdOperation === 'distinct_count';
      button.setAttribute('aria-pressed', String(button.dataset.fkdOperation === $('feedKbOperation').value));
    });
    document.querySelectorAll('[data-fkd-range]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.fkdRange === $('feedKbAnalysisPreset').value)));
    const customPeriod = state.customPeriod || periodSpan() !== 1 || !['day', 'week', 'month'].includes(periodUnit());
    document.querySelectorAll('[data-fkd-period]').forEach(button => {
      button.disabled = !period;
      button.setAttribute('aria-pressed', String(button.dataset.fkdPeriod === (customPeriod ? 'custom' : periodUnit())));
    });
    if (!period) setObjectOpen(false);
    syncAdvancedSummary();
    updateApplyState();
  }

  function syncAdvancedSummary() {
    const host = $('feedKbAdvancedSummary');
    if (!host) return;
    const entries = [];
    const choiceLabel = id => {
      const choice = $(id).selectedOptions?.[0];
      return choice ? uiText(window.FOSI18n?.originalText?.(choice) || choice.textContent) : $(id).value;
    };
    if (!periodMode() && $('feedKbSummaryGroup').value) entries.push(['分组字段', $('feedKbSummaryGroup').value, true]);
    if (['min', 'max', 'distinct_count'].includes($('feedKbOperation').value)) entries.push(['统计方式', choiceLabel('feedKbOperation'), false]);
    if (periodMode() && (state.customPeriod || periodSpan() !== 1 || !['day', 'week', 'month'].includes(periodUnit()))) {
      entries.push(['对比周期', `${periodSpan()} × ${choiceLabel('feedKbGroup')}`, false]);
    }
    if (periodMode() && !$('feedKbChart').hidden && $('feedKbChartMode').value !== 'value') {
      entries.push(['图表口径', choiceLabel('feedKbChartMode'), false]);
    }
    clear(host);
    entries.forEach(([label, value, preserve], index) => {
      if (index) host.append(document.createTextNode(' · '));
      host.append(element('span', '', uiText(label)), document.createTextNode(': '),
        element('span', preserve ? 'notranslate' : '', value));
    });
    host.hidden = !entries.length;
  }

  function syncCompactSummary() {
    const host = $('feedKbQuerySummary');
    if (!host) return;
    const label = id => {
      const node = $(id), option = node.selectedOptions?.[0];
      return option ? uiText(window.FOSI18n?.originalText?.(option) || option.textContent) : node.value;
    };
    const entries = [[label('feedKbOperation'), false]];
    if ($('feedKbOperation').value !== 'count' && $('feedKbMeasure').value) entries.push([$('feedKbMeasure').value, true]);
    if ($('feedKbAnalysisPreset').value === 'custom') {
      entries.push([`${$('feedKbAnalysisFrom').value.replace('T', ' ')} – ${$('feedKbAnalysisTo').value.replace('T', ' ')}`, true]);
    } else if ($('feedKbAnalysisPreset').value !== 'all' || !(batchScope || fromList)) {
      entries.push([label('feedKbAnalysisPreset'), false]);
    }
    if (periodMode()) {
      entries.push([`${periodSpan()} × ${label('feedKbGroup')}`, false]);
      entries.push([state.objects.length ? uiText(`已选 ${state.objects.length} / 8 个对象`) : uiText('选择对象'), false, !state.objects.length]);
    } else if ($('feedKbSummaryGroup').value) entries.push([`${uiText('分组字段')}: ${$('feedKbSummaryGroup').value}`, true]);
    const search = $('feedKbSearch').value.trim();
    if (search) entries.push([[$('feedKbFilterField').value, search].filter(Boolean).join(' · '), true]);
    clear(host);
    entries.forEach(([text, preserve, chooseItems], index) => {
      if (index) host.append(document.createTextNode(' · '));
      const node = element(chooseItems ? 'button' : 'span', chooseItems ? 'fkd-query-pick' : preserve ? 'notranslate' : '', text);
      if (chooseItems) {
        node.type = 'button';
        node.addEventListener('click', () => { setAnalysisControls(true); setObjectOpen(true); });
      }
      host.append(node);
    });
  }

  function bindAnalysisChips() {
    document.querySelectorAll('[data-fkd-operation]').forEach(button => button.addEventListener('click', () => {
      if (button.hidden) return;
      $('feedKbOperation').value = button.dataset.fkdOperation;
      $('feedKbOperation').dispatchEvent(new Event('change', {bubbles: true}));
    }));
    document.querySelectorAll('[data-fkd-range]').forEach(button => button.addEventListener('click', () => {
      if (!['24h', '7d', '30d', 'today', 'all', 'custom'].includes(button.dataset.fkdRange)) return;
      $('feedKbAnalysisPreset').value = button.dataset.fkdRange;
      $('feedKbAnalysisPreset').dispatchEvent(new Event('change', {bubbles: true}));
      if (button.dataset.fkdRange === 'custom') $('feedKbAnalysisFrom').focus();
    }));
    document.querySelectorAll('[data-fkd-period]').forEach(button => button.addEventListener('click', () => {
      if (button.dataset.fkdPeriod === 'custom') {
        state.customPeriod = true;
        if ($('feedKbAdvanced')) $('feedKbAdvanced').open = true;
        syncPeriodControls(); $('feedKbPeriodSpan').focus();
      } else if (['day', 'week', 'month'].includes(button.dataset.fkdPeriod)) {
        state.customPeriod = false;
        $('feedKbGroup').value = '$period:' + button.dataset.fkdPeriod;
        $('feedKbPeriodSpan').value = '1';
        syncPeriodControls(); markAnalysisChanged();
      }
    }));
    $('feedKbAdvanced')?.addEventListener('toggle', syncAdvancedSummary);
  }

  function promptForObject() {
    const headings = element('tr');
    ['周期', '统计值', '较上期变化', '变化率', '记录数', '有效数值']
      .forEach(label => headings.append(element('th', '', label)));
    $('feedKbSummaryHead').replaceChildren(headings);
    const row = element('tr'), cell = element('td', 'fkd-empty',
      uiText('输入或点选至少一个对象值，再应用分析。'));
    cell.colSpan = 6; row.append(cell); $('feedKbSummaryBody').replaceChildren(row);
    clear($('feedKbChart'));
    $('feedKbChart').append(element('p', 'fkd-empty', '输入对象值后应用分析。'));
    $('feedKbSummaryInfo').textContent = '';
    $('feedKbSummaryMore').hidden = true;
    $('feedKbAggregateNote').textContent = periodScopeNote;
    $('feedKbSummaryTableWrap').setAttribute('aria-label', '周期对比表，可横向滚动');
    $('feedKbChart').setAttribute('aria-label', '周期趋势图');
  }

  async function loadAnalysis(append = false) {
    const period = periodMode();
    const signature = params(period ? 'trend' : 'summary', 0).toString();
    if (append && (state.analysisDirty || state.appliedSignature !== signature)) return;
    if (!$('feedKbAnalysisForm').reportValidity() || state.optionsLoading || state.optionsError) return;
    if (period && !state.objects.length) { promptForObject(); updateApplyState(); return; }
    if ($('feedKbOperation').value !== 'count' && !$('feedKbMeasure').value) { updateApplyState(); return; }
    const operation = $('feedKbOperation').value;
    const snapshot = {group: $('feedKbSummaryGroup').value, operation,
      temporal: ['min', 'max'].includes(operation) && state.temporalFields.includes($('feedKbMeasure').value)};
    const token = ++state.summaryToken;
    state.analysisLoading = true; updateApplyState();
    $('feedKbSummaryMore').disabled = true;
    $('feedKbAggregateNote').textContent = period ? '正在计算周期趋势…' : '正在计算汇总…';
    try {
      const data = await request(period ? 'trend' : 'summary', period ? 0 : append ? state.summaryOffset : 0);
      if (token !== state.summaryToken) return;
      if (period) renderTrend(data);
      else renderSummary(data, append, snapshot);
      const criteria = [$('feedKbSearch').value.trim()];
      if (!period && Number.isInteger(data.total_matched)) criteria.push(String(data.total_matched) + ' ' + uiText('条记录'));
      $('analysisContextResults').textContent = criteria.filter(Boolean).map(v => ' · ' + v).join('');
      state.analysisDirty = false; state.appliedSignature = signature;
      state.analysisValid = true;
    } catch (error) {
      if (token === state.summaryToken) {
        state.analysisValid = false;
        $('feedKbAggregateNote').textContent = error.message;
        $('feedKbSummaryInfo').textContent = '';
        $('feedKbSummaryMore').hidden = true;
        clear($('feedKbSummaryBody')); clear($('feedKbChart'));
        const headings = element('tr');
        (period ? ['周期', '统计值', '较上期变化', '变化率', '记录数', '有效数值']
          : [snapshot.group || '范围', '统计值', '参与计算的数值条数'])
          .forEach(label => headings.append(element('th', '', label)));
        $('feedKbSummaryHead').replaceChildren(headings);
        const row = element('tr'), cell = element('td', 'fkd-empty', '分析暂不可用，请检查上方提示。');
        cell.colSpan = period ? 6 : 3; row.append(cell); $('feedKbSummaryBody').append(row);
        $('feedKbChart').append(element('p', 'fkd-empty', '分析暂不可用，请检查上方提示。'));
      }
    } finally {
      if (token === state.summaryToken) {
        state.analysisLoading = false; updateApplyState();
        $('feedKbSummaryMore').disabled = false;
      }
    }
  }

  async function exportAnalysis() {
    if ($('feedKbExport').disabled) return;
    const query = new URLSearchParams(state.appliedSignature);
    query.set('export', 'xlsx'); query.set('offset', '0');
    state.exporting = true; updateApplyState();
    $('feedKbExport').textContent = uiText('正在导出…');
    try {
      const response = await fetch(`${endpoint}?${query}`);
      if (!response.ok || !response.headers.get('Content-Type')?.includes('spreadsheetml')) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.message || uiText('导出失败，请重新登录后重试。'));
      }
      const disposition = response.headers.get('Content-Disposition') || '';
      const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
      const plainName = disposition.match(/filename="([^"]+)"/i)?.[1];
      const name = encodedName ? decodeURIComponent(encodedName) : plainName || 'EnGenie-analysis.xlsx';
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a'); link.href = url; link.download = name;
      document.body.append(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    } catch (error) {
      $('feedKbAggregateNote').textContent = error.message;
    } finally {
      state.exporting = false; $('feedKbExport').textContent = uiText('导出 Excel'); updateApplyState();
    }
  }

  initCompactAnalysis();
  $('feedKbSummaryMore').addEventListener('click', () => void loadAnalysis(true));
  $('feedKbExport').addEventListener('click', () => void exportAnalysis());
  $('feedKbOptionsRetry').addEventListener('click', async () => {
    if (!await loadOptions()) return;
    if ($('feedKbAnalysisPreset').value === 'all') setRangePreset('all');
    await loadAnalysis();
  });
  document.querySelectorAll('[data-fkd-mode]').forEach(button => button.addEventListener('click', () => {
    $('feedKbAnalysisMode').value = button.dataset.fkdMode;
    if (periodMode() && $('feedKbOperation').value === 'distinct_count') $('feedKbOperation').value = 'count';
    syncMeasures();
    syncPeriodControls(); markAnalysisChanged();
  }));
  ['feedKbGroup', 'feedKbPeriodSpan', 'feedKbSummaryGroup', 'feedKbOperation', 'feedKbMeasure']
    .forEach(id => $(id).addEventListener('change', () => {
      if (id === 'feedKbGroup' || id === 'feedKbPeriodSpan') state.customPeriod = true;
      if (id === 'feedKbOperation') syncMeasures();
      syncPeriodControls(); markAnalysisChanged();
    }));
  bindAnalysisChips();
  $('feedKbChartMode').addEventListener('change', () => { syncPeriodControls(); if (state.renderedMode === 'trend') drawTrend(); });
  $('feedKbTrendChips').addEventListener('click', event => {
    const drop = event.target.closest('.fkd-chip-x');
    if (drop) toggleObject(drop.dataset.object, false);
  });
  $('feedKbObjectToggle').addEventListener('click', () => setObjectOpen($('feedKbObjectPopover').hidden));
  $('feedKbObjectDone').addEventListener('click', () => setObjectOpen(false, true));
  $('feedKbObjectClear').addEventListener('click', () => {
    clearObjects(); markAnalysisChanged(); renderObjectChoices(); $('feedKbTrendValue').focus();
  });
  $('feedKbObjectMore').addEventListener('click', () => void loadOptions(true));
  let searchTimer;
  $('feedKbTrendValue').addEventListener('input', () => {
    clearTimeout(searchTimer); ++state.optionsToken;
    searchTimer = setTimeout(() => void loadOptions(), 250);
  });
  $('feedKbTrendValue').addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); return; }
    if (event.key === 'ArrowDown') { event.preventDefault(); $('feedKbObjectOptions').querySelector('input:not(:disabled)')?.focus(); }
  });
  $('feedKbObjectOptions').addEventListener('keydown', event => {
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    const checks = [...$('feedKbObjectOptions').querySelectorAll('input:not(:disabled)')];
    const index = checks.indexOf(document.activeElement);
    const next = index + (event.key === 'ArrowDown' ? 1 : -1);
    if (next < 0) $('feedKbTrendValue').focus(); else checks[Math.min(next, checks.length - 1)]?.focus();
  });
  document.addEventListener('pointerdown', event => {
    if (!$('feedKbTrendValueWrap').contains(event.target)) setObjectOpen(false);
  }, {signal});
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !$('feedKbObjectPopover').hidden) { event.preventDefault(); setObjectOpen(false, true); }
  }, {signal});
  $('feedKbTrendField').addEventListener('change', () => {
    clearObjects(); markAnalysisChanged(); void loadOptions();
  });
  $('feedKbFeed').addEventListener('change', async () => {
    clearObjects(); markAnalysisChanged();
    if (await loadOptions() && $('feedKbAnalysisPreset').value !== 'custom') {
      const preset = $('feedKbAnalysisPreset').value;
      setRangePreset(preset);
      if (preset !== 'all') void loadOptions();
    }
  });
  $('feedKbAnalysisPreset').addEventListener('change', () => {
    setRangePreset($('feedKbAnalysisPreset').value); syncPeriodControls(); markAnalysisChanged(); void loadOptions();
  });
  ['feedKbAnalysisFrom', 'feedKbAnalysisTo'].forEach(id => $(id).addEventListener('change', () => {
    $('feedKbAnalysisPreset').value = 'custom'; syncPeriodControls(); markAnalysisChanged(); void loadOptions();
  }));
  $('feedKbAnalysisForm').addEventListener('submit', async event => {
    event.preventDefault();
    setObjectOpen(false);
    // Apply can beat the filter debounce. Finish that refresh now so it cannot
    // replace the next selection or disable Apply under a second click.
    if (filterTimer) {
      clearTimeout(filterTimer);
      filterTimer = null;
      if (!await loadOptions()) return;
    }
    if (!signal.aborted) await loadAnalysis();
  });
  $('feedKbLegend').addEventListener('click', event => {
    const chip = event.target.closest('.fkd-legend-item');
    if (!chip) return;
    const name = chip.dataset.object;
    if (state.hiddenObjects.has(name)) state.hiddenObjects.delete(name); else state.hiddenObjects.add(name);
    drawTrend();
  });
  document.addEventListener('fos:languagechange', () => { syncPeriodControls(); renderChips(); renderObjectChoices(); }, {signal});
  document.querySelectorAll('[data-fkd-view]').forEach(button => button.addEventListener('click', () => {
    const chartView = button.dataset.fkdView === 'chart';
    $('feedKbChart').hidden = !chartView;
    $('feedKbSummaryTableWrap').hidden = chartView;
    syncPeriodControls();
    renderLegend();
    document.querySelectorAll('[data-fkd-view]').forEach(item => item.setAttribute('aria-pressed', String(item === button)));
  }));

  let filterTimer;
  function filterChanged() {
    markAnalysisChanged();
    ++state.optionsToken;
    clearTimeout(filterTimer);
    filterTimer = setTimeout(() => {
      filterTimer = null;
      void loadOptions();
    }, 240);
  }
  $('feedKbSearch').addEventListener('input', filterChanged);
  $('feedKbFilterField').addEventListener('change', filterChanged);
  async function initialize() {
    if (!applyContext()) return;
    if (batchScope) $('feedKbFeed').disabled=true;
    // The first count needs only the fields already rendered by the server.
    state.fields = Array.from($('feedKbFilterField').options, option => option.value).filter(Boolean);
    setRangePreset($('feedKbAnalysisPreset').value);
    renderChips();
    await loadAnalysis();
    if (!signal.aborted && await loadOptions() && $('feedKbAnalysisPreset').value === 'all') {
      // Many detail histories span years. Avoid opening them with more than 500 daily buckets.
      if (panel.dataset.source?.startsWith('subtable:') && !periodMode() && !state.customPeriod) {
        const days = (Date.parse(state.dataTo) - Date.parse(state.dataFrom)) / 86400000;
        if (days >= 499) $('feedKbGroup').value = days > 14900 ? '$period:year' : '$period:month';
      }
      setRangePreset('all');
    }
  }
  signal.addEventListener('abort', () => {
    ++state.summaryToken;
    ++state.optionsToken;
    clearTimeout(searchTimer);
    clearTimeout(filterTimer);
    $('feedKbChart')._fosChartTooltip?.destroy();
  }, {once: true});
  void initialize();
}
