(function () {
  const byId = id => document.getElementById(id);
  const dialog = byId('kbCreateDialog');
  const form = byId('kbCreateForm');
  const choose = byId('kbPurposeStep'), setup = byId('kbSetupStep');
  const next = byId('kbCreateNext'), back = byId('kbCreateBack'), submit = byId('kbCreateSubmit');
  const error = byId('kbCreateErr');
  const t = text => window.FOSI18n?.t(text) || text;
  let saving = false;

  function updateOptions() {
    const purpose = form.elements.purpose.value;
    next.disabled = !purpose;
    for (const group of setup.querySelectorAll('[data-purposes]')) {
      group.hidden = !group.dataset.purposes.split(' ').includes(purpose);
      if (group.tagName === 'FIELDSET') group.disabled = group.hidden;
    }
    for (const hint of setup.querySelectorAll('[data-sheet-help]')) {
      hint.hidden = hint.dataset.sheetHelp !== form.elements.sheet_mode.value;
    }
    byId('kbVisualHelp').hidden = !(purpose === 'gallery' ||
      (['documents', 'records'].includes(purpose) && form.elements.pdf_layout.value === 'visual'));
  }

  function showSetup(on) {
    choose.hidden = on;
    setup.hidden = setup.disabled = !on;
    next.hidden = on;
    submit.hidden = submit.disabled = back.hidden = !on;
    error.hidden = true;
    updateOptions();
    if (on) {
      byId('kbPurposeName').textContent = form.querySelector('[name="purpose"]:checked').closest('label').querySelector('strong').textContent;
      byId('kbCreateName').focus();
    } else {
      (choose.querySelector(':checked') || choose.querySelector('input')).focus();
    }
    dialog.scrollTop = 0;
  }

  byId('openKbCreate').addEventListener('click', () => {
    form.reset();
    byId('kbRecordFields').value = ['记录编号', '记录日期', '主题'].map(t).join(', ');
    window.KBAccessFields?.sync(form);
    dialog.showModal();
    showSetup(false);
  });
  next.addEventListener('click', () => { if (form.elements.purpose.value) showSetup(true); });
  back.addEventListener('click', () => showSetup(false));
  form.addEventListener('change', updateOptions);
  byId('kbCreateCancel').addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving || setup.hidden || !form.reportValidity()) return;
    saving = true;
    submit.disabled = back.disabled = byId('kbCreateCancel').disabled = true;
    error.hidden = true;
    let created = false;
    try {
      const response = await fetch(location.href, {
        method: 'POST', body: new FormData(form),
        headers: {'X-Requested-With':'XMLHttpRequest', 'X-CSRFToken':getCSRFToken()},
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(t(data.message || '创建失败'));
      created = true;
      dialog.close();
      await refreshLibrarySections();
      document.querySelector('.kb-list-card[data-slug="' + CSS.escape(data.slug) + '"] .kb-list-actions a')?.focus();
      window.fosToast?.(t(data.message), 'ok');
    } catch (ex) {
      if (created) location.reload();
      else { error.textContent = ex.message; error.hidden = false; }
    } finally {
      saving = false;
      submit.disabled = back.disabled = byId('kbCreateCancel').disabled = false;
    }
  });
})();
