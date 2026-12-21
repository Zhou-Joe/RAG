(() => {
  const root = document.querySelector('[data-archive]');
  if (!root) return;
  const signal = window.FosLibrary?.signal;
  const options = { signal };
  const all = root.querySelector('[data-select-page]');
  const checkboxes = [...root.querySelectorAll('input[type=checkbox][name=document]')];
  function sync() {
    const chosen = checkboxes.filter(box => box.checked);
    all.checked = chosen.length > 0 && chosen.length === checkboxes.length;
    all.indeterminate = chosen.length > 0 && !all.checked;
    root.querySelector('[data-count]').textContent = chosen.length ? chosen.length + ' / ' + checkboxes.length : '';
    for (const button of root.querySelectorAll('#arc-batch button')) {
      button.disabled = !chosen.length || (button.value === 'accept' &&
        chosen.some(box => !box.form.elements.namedItem(box.value)));
    }
  }
  if (all) {
    all.addEventListener('change', () => {
      checkboxes.forEach(box => { box.checked = all.checked; });
      sync();
    }, options);
    checkboxes.forEach(box => box.addEventListener('change', sync, options));
    sync();
  }
  if (!root.hasAttribute('data-busy')) return;
  // Stop refreshing as soon as the user starts reviewing or editing.
  const timer = setTimeout(() => {
    if (root.isConnected && !document.hidden && !root.contains(document.activeElement) &&
        !root.querySelector('details[open]') && !checkboxes.some(box => box.checked)) {
      window.FosLibrary?.refresh();
    }
  }, 12000);
  const cancel = () => clearTimeout(timer);
  signal?.addEventListener('abort', cancel, { once:true });
  root.addEventListener('input', cancel, options);
  root.addEventListener('change', cancel, options);
})();
