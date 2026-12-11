(() => {
  'use strict';
  for (const menu of document.querySelectorAll('.tracker-toolbar details')) {
    const trigger = menu.querySelector('summary');
    document.addEventListener('click', event => {
      if (!menu.open) return;
      const item = event.target.closest('button, a');
      if (!menu.contains(event.target)) { menu.open = false; return; }
      if (!item) return;
      menu.open = false;
      if (item.matches('[data-open-references]')) {
        const panel = document.querySelector('.tracker-toolbar-panel [data-tracker-references]');
        panel.open = true;
        panel.querySelector('[data-ref-query]').focus();
      } else if (item.matches('#trkBackfill,#trkDisable')) trigger.focus();
    });
    menu.addEventListener('keydown', event => {
      if (event.key !== 'Escape') return;
      menu.open = false;
      trigger.focus();
    });
    document.addEventListener('focusin', event => {
      if (!menu.contains(event.target)) menu.open = false;
    });
  }

  for (const toggle of document.querySelectorAll('[data-tracker-filter-toggle]')) {
    const panel = document.getElementById(toggle.getAttribute('aria-controls'));
    toggle.addEventListener('click', () => {
      panel.hidden = !panel.hidden;
      toggle.setAttribute('aria-expanded', String(!panel.hidden));
    });
  }
})();
