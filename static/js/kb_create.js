(function () {
  const byId = id => document.getElementById(id);
  const dialog = byId('kbCreateDialog');
  const form = byId('kbCreateForm');
  const choose = byId('kbPurposeStep'), setup = byId('kbSetupStep');
  const next = byId('kbCreateNext'), back = byId('kbCreateBack'), submit = byId('kbCreateSubmit');
  const error = byId('kbCreateErr');
  const t = text => window.FOSI18n?.t(text) || text;
  let saving = false;
  let lastPurpose = '';
  const accessField = form.elements.access_level;
  const defaultAccess = accessField.value;
  // Keep each connection draft separate. Only the active source belongs to the form.
  const sourceSlot = form.querySelector('[data-sp-container]');
  const folder = sourceSlot.firstElementChild;
  const outlook = byId('outlookSetup').content.firstElementChild;
  const local = byId('localSetup').content.firstElementChild;
  const localPicker = window.EnGenieLocal.picker(local);
  const connected = purpose => ['sharepoint', 'outlook', 'local'].includes(purpose);

  function updateOptions() {
    const purpose = form.elements.purpose.value;
    next.disabled = !purpose;
    for (const group of setup.querySelectorAll('[data-purposes]')) {
      group.hidden = !group.dataset.purposes.split(' ').includes(purpose);
      if (group.tagName === 'FIELDSET') group.disabled = group.hidden;
    }
  }

  function showSetup(on) {
    choose.hidden = on;
    setup.hidden = setup.disabled = !on;
    next.hidden = on;
    submit.hidden = submit.disabled = back.hidden = !on;
    error.hidden = true;
    updateOptions();
    if (on) {
      const purpose = form.elements.purpose.value;
      if (connected(purpose)) {
        const fields = purpose === 'outlook' ? outlook : purpose === 'local' ? local : folder;
        if (fields !== sourceSlot.firstElementChild) {
          sourceSlot.replaceChildren(fields);
          window.FOSI18n?.render(fields);
          fields.dispatchEvent(new Event('source:activated'));
        }
      }
      if (purpose !== lastPurpose && (connected(purpose) || connected(lastPurpose))) {
        accessField.value = connected(purpose) ? 'individual' : defaultAccess;
        window.KBAccessFields?.sync(form);
      }
      lastPurpose = purpose;
      byId('kbPurposeName').textContent = form.querySelector('[name="purpose"]:checked').closest('label').querySelector('strong').textContent;
      byId('kbCreateName').focus();
    } else {
      (choose.querySelector(':checked') || choose.querySelector('input')).focus();
    }
    dialog.scrollTop = 0;
  }

  byId('openKbCreate').addEventListener('click', () => {
    // Reset all drafts, including detached sources.
    sourceSlot.replaceChildren(folder, outlook, local);
    form.reset();
    outlook.remove();
    local.remove();
    localPicker.reset();
    lastPurpose = '';
    window.KBAccessFields?.sync(form);
    dialog.showModal();
    showSetup(false);
  });
  next.addEventListener('click', () => {
    const selected = choose.querySelector('input:checked');
    if (selected?.dataset.designUrl) {
      if (window.fosAssistant?.automation) {
        dialog.close();
        window.fosAssistant.automation(selected.dataset.designUrl);
      } else location.assign(selected.dataset.designUrl);
      return;
    }
    if (selected) showSetup(true);
  });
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
    try {
      const body = new FormData(form);
      const isLocal = body.get('purpose') === 'local';
      if (isLocal) localPicker.prepare(body);
      const response = await fetch(location.href, {
        method: 'POST', body,
        headers: {'X-Requested-With':'XMLHttpRequest', 'X-CSRFToken':getCSRFToken()},
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(t(data.message || '创建失败'));
      if (isLocal) await localPicker.remember(data.local_source);
      if (data.url) { location.assign(data.url); return; }
      dialog.close();
      if (!await refreshLibrarySections()) return;
      const entry = document.querySelector('.kb-list-card[data-slug="' + CSS.escape(data.slug) + '"] .kb-name-link');
      const section = entry?.closest('details');
      if (section) section.open = true;
      entry?.focus();
      window.fosToast?.(t(data.message), 'ok');
    } catch (ex) {
      error.textContent = ex.message;
      error.hidden = false;
    } finally {
      saving = false;
      submit.disabled = back.disabled = byId('kbCreateCancel').disabled = false;
    }
  });
  const entry = new URL(location.href);
  const source = entry.searchParams.get('template');
  const openFolder = connected(source);
  if (openFolder || entry.hash === '#new') {
    if (openFolder) entry.searchParams.delete('template');
    if (entry.hash === '#new') entry.hash = '';
    history.replaceState(null, '', entry.pathname + entry.search + entry.hash);
    byId('openKbCreate').click();
    if (openFolder) {
      choose.querySelector('[value="' + source + '"]').checked = true;
      showSetup(true);
    }
  }
})();
