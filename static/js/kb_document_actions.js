(() => {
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
  window.addEventListener('resize', () => { const menu = opened(); if (menu) position(menu); });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const menu = opened();
    if (menu) {
      event.preventDefault();
      close(menu, true);
    }
  });
  function dismissOutside(event) {
    const menu = opened();
    if (menu && !menu.contains(event.target)) close(menu);
  }
  document.addEventListener('click', dismissOutside, true);
  document.addEventListener('focusin', dismissOutside);
  // Return focus to the row action before one of the individual dialogs opens.
  list.addEventListener('click', event => {
    const button = event.target.closest('.desc-edit-btn,.page-embed-btn,.doc-del-btn');
    if (button) close(button.closest('.doc-more'), true);
  }, true);
  const batch = document.getElementById('bulkDescriptionsDialog');
  batch.addEventListener('close', () => {
    batch.querySelector('[value=missing]').checked = true;
  });
})();
