// The document list, tracker and spreadsheet tracker share a single editor.
(() => {
  'use strict';
  const opener = document.getElementById('descEditBtn');
  const dialog = document.getElementById('kbEditDialog');
  if (!opener || !dialog) return;
  const form = dialog.querySelector('#descForm');
  const name = form.elements.namedItem('name');
  const description = form.elements.description;
  const save = document.getElementById('descSaveBtn');
  const error = document.getElementById('kbEditErr');
  const signal = window.FosLibrary?.signal;
  const trackerTab = document.getElementById('trkEntry')?.hasAttribute('aria-current');
  const fields = () => JSON.stringify([
    form.elements.active_fields_mode?.value,
    ...Array.from(form.querySelectorAll('[name=active_field]:checked'), item => item.value),
  ]);
  let originalFields;

  opener.addEventListener('click', event => {
    if (opener.tagName === 'A' && (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey)) return;
    event.preventDefault();
    form.reset();
    window.KBAccessFields.sync(form);
    originalFields = fields();
    error.hidden = true;
    dialog.showModal();
    name.focus();
  });
  document.getElementById('descCancelBtn').addEventListener('click', () => dialog.close());

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (save.disabled) return;
    const body = new FormData(form);
    if (description.value === description.defaultValue) body.delete('description');
    const toggle = form.elements.tracker_enabled;
    const trackerChanged = toggle && toggle.checked !== toggle.defaultChecked;
    const fieldsChanged = fields() !== originalFields;
    if (!trackerChanged && trackerTab) body.delete('tracker_present');
    if (!fieldsChanged) {
      body.delete('active_fields_mode');
      body.delete('active_field');
    }
    error.hidden = true;
    form.inert = true;
    save.disabled = true;
    save.textContent = '保存中…';
    try {
      const response = await fetch(form.action, {
        method:'POST', body, headers:{'X-Requested-With':'XMLHttpRequest'},
      });
      const data = await response.json().catch(() => ({}));
      if (signal?.aborted) return;
      if (!response.ok || !data.ok) throw new Error(data.message || '保存失败');

      const oldName = name.defaultValue;
      name.defaultValue = name.value = data.name;
      description.defaultValue = description.value = data.description;
      document.querySelector('[data-editor-name]').textContent = data.name;
      if (document.title.startsWith(oldName)) document.title = data.name + document.title.slice(oldName.length);
      if (toggle && typeof data.tracker_enabled === 'boolean') toggle.checked = data.tracker_enabled;
      // A cancelled edit should restore all settings from the last successful save.
      for (const input of form.querySelectorAll('input[type=checkbox]')) input.defaultChecked = input.checked;
      for (const select of form.querySelectorAll('select')) {
        const selected = select.value;
        for (const option of select.options) option.defaultSelected = selected === option.value;
      }
      form.dispatchEvent(new CustomEvent('kb:updated', {detail:data}));
      dialog.close();
      window.fosToast('已保存', 'ok');
      if (trackerTab && (trackerChanged || fieldsChanged || data.spreadsheet_changed)) {
        window.FosLibrary.refresh();
      }
    } catch (reason) {
      if (signal?.aborted) return;
      error.textContent = reason.message || '保存失败';
      error.hidden = false;
    } finally {
      form.inert = false;
      save.disabled = false;
      save.textContent = '保存';
    }
  });
  if (opener.hasAttribute('data-open-management')) opener.click();
})();
