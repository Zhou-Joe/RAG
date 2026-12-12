/* Keep the analysis link in step with the data actually rendered on screen. */
function bindAnalysisLink() {
  'use strict';
  const signal = window.FosLibrary?.signal;
  const link = document.querySelector('[data-analysis-link]');
  if (link) {
    const href = link.href;
    const scopes = {rows: {}, matrix: {}, sheet: {}};
    let selected = null;
    function update() {
      const target = new URL(href);
      const params = target.searchParams;
      const matrix = document.documentElement.dataset.trackerMode === 'matrix';
      const view = selected ? scopes.sheet : matrix ? scopes.matrix : scopes.rows;
      const prefix = document.querySelector('#trackerDesigner [data-tabs] button') ? 'raw:' : 'tracker:';
      params.set('source', selected ? 'sheet:' + selected : prefix + link.dataset.library);
      for (const [k,v] of Object.entries(view)) {
        if (v !== '' && v != null) params.set(k, v);
      }
      link.href = target.href;
    }
    document.addEventListener('tracker:scope', ({detail}) => {
      if (detail.kind === 'sheet') selected = detail.sheet;
      if (detail.kind === 'sheet' && !detail.sheet && !document.querySelector('#trackerDesigner [data-tabs] button')
          && !document.getElementById('feedKbData')) { link.href=href; return; }
      scopes[detail.kind] = detail.filters || {};
      update();
    }, {signal});
    const observer = new MutationObserver(update);
    observer.observe(document.documentElement, {attributes:true, attributeFilter:['data-tracker-mode']});
    signal?.addEventListener('abort', () => observer.disconnect());
  }
}
bindAnalysisLink();
document.addEventListener('library:mount', bindAnalysisLink);

(() => {
  const form = document.querySelector('#catalogFilter');
  if (!form) return;
  const search = form.querySelector('input');
  const selects = [...form.querySelectorAll('select')];
  const clear = form.querySelector('button');
  const fields = [['q', search], ...selects.map(select => [select.dataset.by, select])];
  function restoreFilters() {
    const params = new URL(location.href).searchParams;
    for (const [key, input] of fields) {
      const value = key === 'permission' && params.get('upload') === '1' ? 'upload' : params.get(key);
      input.value = value || '';
      if (input.selectedIndex === -1) input.value = '';
    }
    filter();
  }
  function saveFilters() {
    const url = new URL(location.href);
    for (const [key, input] of fields) {
      if (key === 'permission' && url.searchParams.get('upload') === '1') {
        if (input.value === 'upload') continue;
        url.searchParams.delete('upload');
      }
      if (input.value) url.searchParams.set(key, input.value);
      else url.searchParams.delete(key);
    }
    if (url.href !== location.href) history.replaceState(history.state, '', url);
    filter();
  }
  function filter() {
    const text = search.value.toLocaleLowerCase().trim();
    const active = !!text || selects.some(s => !!s.value);
    clear.hidden = !active;
    let matches = 0;
    for (const section of document.querySelectorAll('[data-kb-category]')) {
      if (section.id === 'kbBusinessSection') {
        section.hidden = active || section.dataset.kbEmpty === 'true';
        continue;
      }
      const cards = section.querySelectorAll('[data-title][data-permission]');
      let count = 0;
      for (const row of cards) {
        row.hidden = !row.dataset.title.toLocaleLowerCase().includes(text) ||
          selects.some(s => {
            if (s.dataset.by === 'permission' && s.value === 'upload') return row.dataset.uploadable !== 'yes';
            return s.value && row.dataset[s.dataset.by] !== s.value;
          });
        if (!row.hidden) count++;
      }
      matches += count;
      const countBadge = section.querySelector('[data-match-count]');
      if (countBadge) countBadge.textContent = String(count);
      section.hidden = !count && (active || (section.id !== 'kbGroupSection' && (section.id !== 'kbManualSection' || !!document.querySelector('#kbReadSection [data-permission]'))));
      const panel=section.querySelector('.kb-library-panel');
      if (panel && active && count) {
        if (!panel.hasAttribute('data-before-filter')) panel.dataset.beforeFilter=String(panel.open);
        panel.open=true;
      } else if (panel && !active && panel.hasAttribute('data-before-filter')) {
        panel.open=panel.dataset.beforeFilter==='true';
        delete panel.dataset.beforeFilter;
      }
    }
    document.getElementById('catalogNoMatch').hidden = !active || !!matches;
  }
  search.addEventListener('input', saveFilters);
  for (const select of selects) select.addEventListener('change', saveFilters);
  clear.addEventListener('click',() => {
    search.value='';
    selects.forEach(s=>s.value='');
    saveFilters(); search.focus();
  });
  document.addEventListener('kb-libraries-changed',filter);
  document.addEventListener('DOMContentLoaded', restoreFilters);
  window.addEventListener('popstate', restoreFilters);
})();
