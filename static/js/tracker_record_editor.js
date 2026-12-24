(() => {
  const dialog = document.getElementById('trackerCellDialog');
  if (!dialog) return;
  const tabSignal = window.FosLibrary?.signal;
  const form = document.getElementById('trackerCellForm');
  const field = document.getElementById('trackerCellField');
  const value = document.getElementById('trackerCellValue');
  const error = document.getElementById('trackerCellError');
  const warning = document.getElementById('trackerCellWarning');
  const save = document.getElementById('trackerCellSave');
  const cancel = document.getElementById('trackerCellCancel');
  let editing = null;
  let resolveEdit = null;
  const t = source => window.FOSI18n?.t(source) || source;

  const asText = item => item === null || item === undefined ? ''
    : typeof item === 'object' ? (item.truncated ? item.text : JSON.stringify(item)) : String(item);
  const csrf = () => form.querySelector('input[name=csrfmiddlewaretoken]').value;
  async function post(payload) {
    const response = await fetch(dialog.dataset.url, {
      method: 'POST',
      body: new URLSearchParams(payload),
      headers: {'X-CSRFToken': csrf(), 'X-Requested-With': 'XMLHttpRequest'},
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ok) throw new Error(data.message || `请求失败（HTTP ${response.status}）`);
    return data;
  }

  function showValue() {
    if (!editing) return;
    const item = editing.values[field.value];
    const text = asText(item);
    const detail = editing.details.has(field.value);
    if (detail) value.removeAttribute('maxlength');
    else value.maxLength = 2000;
    value.rows = detail ? 10 : 5;
    value.value = detail ? text : text.slice(0, 2000);
    document.getElementById('trackerCellHint').hidden = detail;
    document.getElementById('trackerDetailHint').hidden = !detail;
    warning.hidden = detail || !(item?.truncated || text.length > 2000);
  }
  field.addEventListener('change', showValue);
  cancel.addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', event => { if (save.disabled) event.preventDefault(); });
  dialog.addEventListener('close', () => {
    const done = resolveEdit;
    resolveEdit = null;
    editing = null;
    if (done) done(null);
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!editing) return;
    save.disabled = true;
    cancel.disabled = true;
    error.hidden = true;
    try {
      const payload = {action: 'cell_edit', row_id: String(editing.rowId), field: field.value,
        value: value.value, expected_value: JSON.stringify(editing.values[field.value] ?? null)};
      if (editing.expectedUpdatedAt) payload.expected_updated_at = editing.expectedUpdatedAt;
      const data = await post(payload);
      if (tabSignal?.aborted) return;
      const done = resolveEdit;
      resolveEdit = null;
      dialog.close();
      if (window.fosToast) window.fosToast(t(data.message || '字段已保存'), 'ok');
      if (done) done(data);
    } catch (reason) {
      error.textContent = t(reason.message);
      error.hidden = false;
    } finally {
      save.disabled = false;
      cancel.disabled = false;
    }
  });

  tabSignal?.addEventListener('abort', () => {
    resolveEdit?.(null);
    resolveEdit = null;
    delete window.trackerRecordEditor;
  });
  window.trackerRecordEditor = {
    open({rowId, recordName, fields, selectedField, expectedUpdatedAt}) {
      if (dialog.open || !Number.isSafeInteger(Number(rowId))) return Promise.resolve(null);
      const entries = (fields || []).filter(item => item && typeof item.name === 'string');
      if (!entries.length) return Promise.resolve(null);
      const values = Object.fromEntries(entries.map(item => [item.name, item.value]));
      const details = new Set(entries.filter(item=>item.detail).map(item=>item.name));
      editing = {rowId, values, expectedUpdatedAt, details};
      field.replaceChildren(...entries.map(item => new Option(item.name, item.name)));
      field.value = entries.some(item => item.name === selectedField) ? selectedField : entries[0].name;
      showValue();
      document.getElementById('trackerCellRecord').textContent = recordName || '';
      error.hidden = true;
      dialog.showModal();
      value.focus();
      return new Promise(resolve => { resolveEdit = resolve; });
    },
    async remove(rowIds, recordName = '', projectTable = false) {
      const ids = [...new Set((rowIds || []).map(Number))].filter(id => Number.isSafeInteger(id) && id > 0);
      if (!ids.length) return null;
      if (ids.length > 500) {
        if (window.fosToast) window.fosToast(t('一次最多删除 500 条，请缩小选择范围。'), 'err');
        return null;
      }
      const message = projectTable
        ? '仅删除选中的追踪记录和明细。项目信息、归档关联和原文档都会保留。'
        : ids.length === 1
        ? `删除「${recordName || '此记录'}」的追踪表记录？原始文档或采集源不会删除；后续采集可能再次生成这条记录。`
        : `删除选中的 ${ids.length} 条追踪表记录？原始文档或采集源不会删除；后续采集可能再次生成记录。`;
      const accepted = window.fosConfirm
        ? await window.fosConfirm({title: t('删除追踪表记录'), message: t(message), confirmText: t('删除记录'), danger: true})
        : window.confirm(t(message));
      if (!accepted || tabSignal?.aborted) return null;
      try {
        const data = await post({action: 'rows_delete', row_ids: JSON.stringify(ids)});
        if (tabSignal?.aborted) return null;
        if (window.fosToast) window.fosToast(t(data.message || '记录已删除'), 'ok');
        return data;
      } catch (reason) {
        if (!tabSignal?.aborted && window.fosToast) window.fosToast(t(reason.message), 'err');
        return null;
      }
    },
  };
})();
