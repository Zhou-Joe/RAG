(() => {
  'use strict';
  const options = {signal:window.FosLibrary?.signal};
  const trigger = document.querySelector('[data-tracker-settings]');
  if (trigger) {
    const settings = document.getElementById('trackerSettings');
    const tabs = [...settings.querySelectorAll('[data-config-tab]')];
    const refs = settings.querySelector('[data-tracker-references]');
    const fields = settings.querySelector('#trackerFields');
    let current = tabs[0];
    function select(tab) {
      current = tab;
      for (const button of tabs) {
        button.setAttribute('aria-selected', String(button === tab));
        button.tabIndex = button === tab ? 0 : -1;
        document.getElementById(button.getAttribute('aria-controls')).hidden = button !== tab;
      }
      // Reference data stays private to its manual editor. Its existing toggle
      // handler fetches available libraries only when the user visits this tab.
      refs.open = !settings.hidden && tab.dataset.configTab === 'references';
    }
    function open(tab) {
      settings.hidden = false;
      trigger.setAttribute('aria-expanded', 'true');
      select(tab);
      (tab.dataset.configTab === 'fields' ? fields : tab).focus({preventScroll:true});
    }
    function close() {
      settings.hidden = true;
      refs.open = false;
      trigger.setAttribute('aria-expanded', 'false');
      trigger.focus();
    }
    trigger.addEventListener('click', () => settings.hidden ? open(current) : close());
    settings.querySelector('[data-config-close]').addEventListener('click', close);
    settings.addEventListener('tracker:open-config', () => open(tabs[0]));
    settings.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !event.defaultPrevented) close();
    });
    tabs.forEach((tab, i) => {
      tab.addEventListener('click', () => { select(tab); tab.focus({preventScroll:true}); });
      tab.addEventListener('keydown', event => {
        const target = {Home:0, End:tabs.length - 1, ArrowLeft:(i + tabs.length - 1) % tabs.length,
                        ArrowRight:(i + 1) % tabs.length}[event.key];
        if (target === undefined) return;
        event.preventDefault();
        select(tabs[target]);
        current.focus();
      });
    });
    select(current);
    trigger.setAttribute('aria-expanded', String(!settings.hidden));
    if (fields && ['#trackerConfiguration', '#trkConfigForm'].includes(location.hash)) open(tabs[0]);
  }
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
    }, options);
    menu.addEventListener('keydown', event => {
      if (event.key !== 'Escape') return;
      menu.open = false;
      trigger.focus();
    });
    document.addEventListener('focusin', event => {
      // On WebKit, pressing a menu item can focus #pageContent before the
      // click. Keep the item under the pointer until the click can run.
      if (menu.open && !menu.contains(event.target) && !event.target.contains(menu)) menu.open = false;
    }, options);
  }

  for (const toggle of document.querySelectorAll('[data-tracker-filter-toggle]')) {
    const panel = document.getElementById(toggle.getAttribute('aria-controls'));
    toggle.addEventListener('click', () => {
      panel.hidden = !panel.hidden;
      toggle.setAttribute('aria-expanded', String(!panel.hidden));
    });
  }
})();
