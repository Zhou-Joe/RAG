(() => {
  const signal = window.FosLibrary?.signal;
  const list = document.getElementById('docList');
  if (!list) return;
  const opened = () => list.querySelector('.doc-more[open]');
  function close(menu, restoreFocus = false) {
    menu.open = false;
    if (restoreFocus) menu.querySelector('summary').focus({preventScroll:true});
  }
  function position(menu) {
    const panel = menu.querySelector('.doc-actions-panel');
    const rect = menu.querySelector('summary').getBoundingClientRect();
    const below = window.innerHeight - rect.bottom - 16, above = rect.top - 16;
    const flip = panel.scrollHeight > below && above > below;
    panel.classList.toggle('above', flip);
    panel.style.maxHeight = Math.max(100, flip ? above : below) + 'px';
    panel.style.right = Math.min(0, rect.right - panel.offsetWidth - 12) + 'px';
  }
  list.addEventListener('toggle', event => {
    const menu = event.target;
    if (!menu.matches('.doc-more[open]')) return;
    for (const previous of list.querySelectorAll('.doc-more[open]')) {
      if (previous !== menu) close(previous);
    }
    position(menu);
  }, true);
  window.addEventListener('resize', () => { const menu = opened(); if (menu) position(menu); }, {signal});
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const menu = opened();
    if (menu) {
      event.preventDefault();
      close(menu, true);
    }
  }, {signal});
  function dismissOutside(event) {
    const menu = opened();
    if (event.type === 'focusin' && menu && event.target.contains(menu)) return;
    if (menu && !menu.contains(event.target)) close(menu);
  }
  document.addEventListener('click', dismissOutside, {capture:true, signal});
  document.addEventListener('focusin', dismissOutside, {signal});
  // Return focus to the row action before one of the individual dialogs opens.
  list.addEventListener('click', event => {
    const button = event.target.closest('.desc-edit-btn,.page-embed-btn,.doc-del-btn');
    if (button) close(button.closest('.doc-more'), true);
  }, true);
  const batch = document.getElementById('bulkDescriptionsDialog');
  document.getElementById('openBulkDescriptions').addEventListener('click', () => batch.showModal());
  batch.querySelector('[data-bulk-cancel]').addEventListener('click', () => batch.close());
  batch.addEventListener('close', () => {
    batch.querySelector('[value=missing]').checked = true;
    batch.querySelector('[role=alert]').textContent = '';
  });

  // Rows are replaced by the document status poll. Delegate to the stable list.
  async function submitAction(event) {
    const form = event.target;
    if (!form.matches('.doc-sheet-mode,.doc-availability,.doc-retry-form,#retryMailIndex,#bulkDescriptionsDialog form')) return;
    event.preventDefault();
    const button = event.submitter || form.querySelector('[type=submit]');
    if (button.disabled) return;
    const body = new FormData(form);
    if (button.name) body.set(button.name, button.value);
    const errorField = form.querySelector('[role=alert]');
    if (errorField) errorField.textContent = '';
    const hadFocus = form.contains(document.activeElement);
    button.disabled = true;
    try {
      const response = await fetch(form.getAttribute('action'), {
        method: 'POST', body, headers: {'X-Requested-With': 'XMLHttpRequest'},
      });
      const data = await response.json().catch(() => ({}));
      if (signal?.aborted) return;
      if (!response.ok || !data.ok) {
        if (form.id === 'retryMailIndex' || [403, 404, 409].includes(response.status)) window.schedulePoll(0);
        throw new Error(data.message || data.error || '保存失败');
      }
      const menu = form.closest('.doc-more');
      const restoreFocus = hadFocus && document.activeElement === document.body;
      if (menu?.open) close(menu, restoreFocus || menu.contains(document.activeElement));
      if (restoreFocus && form.matches('.doc-retry-form')) {
        form.closest('.doc-actions')?.querySelector('.doc-more summary')?.focus({preventScroll:true});
      }
      if (batch.contains(form)) batch.close();
      window.schedulePoll(0);
      window.fosToast?.(data.message || '已保存', 'ok');
    } catch (error) {
      if (errorField?.isConnected) errorField.textContent = window.FOSI18n?.t(error.message) || error.message;
      else window.fosToast?.(error.message, 'err');
    } finally {
      button.disabled = false;
      if (hadFocus && document.activeElement === document.body && button.isConnected) {
        button.focus({preventScroll:true});
      }
    }
  }
  list.addEventListener('submit', submitAction);
  batch.addEventListener('submit', submitAction);
  document.getElementById('retryMailIndex')?.addEventListener('submit', submitAction);
})();
