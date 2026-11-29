// Refresh extraction results without navigating away from the user's work.
(() => {
  const root = document.getElementById('trkRecords');
  if (!root) return;
  let cursor = root.dataset.cursor;
  let processing = root.dataset.processing === 'true';
  let timer, inFlight, held, requested = false, suspended = false, generation = 0;
  let delay = 1500;
  const forced = new Set();
  const rowFor = id => root.querySelector('tr.trk-row[data-row-id="' + id + '"]');
  const translate = text => window.FOSI18n?.t(text) || text;

  function selectionTouches(data) {
    const selection = window.getSelection();
    if (!selection?.rangeCount || selection.isCollapsed) return false;
    const range = selection.getRangeAt(0);
    if (data.records_html !== undefined) return range.intersectsNode(root);
    return (data.changed || []).some(id => {
      const row = rowFor(id);
      return row && (range.intersectsNode(row) || range.intersectsNode(row.nextElementSibling));
    });
  }

  function patch(data) {
    const wrap = root.querySelector('.trk-table-wrap');
    const left = wrap?.scrollLeft, top = wrap?.scrollTop;
    const full = data.records_html !== undefined;
    if (full) {
      const manageOpen = root.querySelector('.tracker-manage')?.open;
      const expanded = new Set(), checked = new Set();
      root.querySelectorAll('tr.trk-row').forEach(row => {
        if (!row.nextElementSibling.hidden) expanded.add(row.dataset.rowId);
        if (row.querySelector('.trk-row-select:checked')) checked.add(row.dataset.rowId);
      });
      const template = document.createElement('template');
      template.innerHTML = data.records_html;
      root.replaceChildren(template.content);
      const manage = root.querySelector('.tracker-manage');
      if (manage && manageOpen) manage.open = true;
      root.querySelectorAll('tr.trk-row').forEach(row => {
        if (expanded.has(row.dataset.rowId)) row.nextElementSibling.hidden = false;
        const box = row.querySelector('.trk-row-select');
        if (box) box.checked = checked.has(row.dataset.rowId);
      });
      const raw = document.getElementById('trkRawCount');
      if (raw) raw.textContent = translate('全部 ' + data.total + ' 条采集记录 · 展开查看明细');
    } else if (data.rows_html) {
      const body = document.createElement('tbody');
      body.innerHTML = data.rows_html;
      body.querySelectorAll('tr.trk-row').forEach(row => {
        const old = rowFor(row.dataset.rowId);
        if (!old) return;
        const detail = row.nextElementSibling, oldDetail = old.nextElementSibling;
        detail.hidden = oldDetail.hidden;
        const box = row.querySelector('.trk-row-select');
        if (box && old.querySelector('.trk-row-select:checked')) box.checked = true;
        oldDetail.replaceWith(detail);
        old.replaceWith(row);
      });
      const missing = document.getElementById('trkMissing');
      if (missing) {
        missing.hidden = !data.missing;
        missing.textContent = translate('· ' + data.missing + ' 份已完成文档待补录');
      }
    }
    if (data.counts) root.querySelectorAll('[data-status-filter]').forEach(link => {
      link.querySelector('b').textContent = data.counts[link.dataset.statusFilter];
    });
    if (full || data.rows_html) {
      root.querySelectorAll('.trk-expand').forEach(button => {
        button.setAttribute('aria-expanded', String(!button.closest('tr').nextElementSibling.hidden));
      });
      const current = root.querySelector('.trk-table-wrap');
      if (current && wrap) {
        current.scrollLeft = left;
        current.scrollTop = top;
      }
      trkUpdateSelection();
    }
    if (data.versions) {
      for (const [id, stamp] of Object.entries(data.versions)) {
        if (rowFor(id)?.dataset.stamp !== stamp) forced.add(id);
      }
      requested = forced.size > 0;
    }
    cursor = data.cursor;
    processing = data.processing || Boolean(root.querySelector('tr[data-status="pending"],tr[data-status="running"]'));
    delay = full || data.rows_html ? 1500 : Math.min(6000, delay * 1.5);
  }

  function schedule(wait) {
    clearTimeout(timer);
    if (!suspended && !document.hidden && navigator.onLine && !held && !inFlight && (processing || requested)) {
      timer = setTimeout(check, wait);
    }
  }

  async function check() {
    if (inFlight || document.hidden || !navigator.onLine) return;
    const requestGeneration = generation;
    const rows = [...forced];
    requested = false;
    inFlight = new AbortController();
    const timeout = setTimeout(() => inFlight.abort(), 10000);
    let resync = false;
    const url = new URL(location.href);
    url.hash = '';
    url.searchParams.set('updates', '1');
    url.searchParams.set('cursor', cursor || '');
    if (rows.length) url.searchParams.set('rows', rows.join(','));
    try {
      const response = await fetch(url, {signal: inFlight.signal, cache: 'no-store'});
      if (response.redirected || response.status === 403 || response.status === 404) {
        root.textContent = translate('追踪表已不可用，请重新打开页面。');
        processing = requested = false;
        forced.clear();
        return;
      }
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      if (requestGeneration !== generation) return;
      rows.forEach(id => forced.delete(id));
      if (selectionTouches(data)) held = data;
      else {
        patch(data);
        resync = Boolean(data.versions && requested);
      }
    } catch {
      if (!suspended) {
        requested = true;
        delay = Math.min(30000, Math.max(3000, delay * 2));
      }
    } finally {
      clearTimeout(timeout);
      inFlight = null;
      schedule(resync || generation !== requestGeneration ? 0 : delay);
    }
  }

  function refresh(id) {
    if (id) forced.add(String(id));
    generation++;
    requested = true;
    held = null;
    schedule(0);
  }
  window.trackerLive = {refresh};
  document.addEventListener('selectionchange', () => {
    if (held && !selectionTouches(held)) {
      patch(held);
      held = null;
      schedule(delay);
    }
  });
  document.addEventListener('visibilitychange', () => schedule(0));
  window.addEventListener('online', () => schedule(0));
  window.addEventListener('offline', () => clearTimeout(timer));
  window.addEventListener('pagehide', () => {
    suspended = true;
    clearTimeout(timer);
    inFlight?.abort();
  });
  window.addEventListener('pageshow', event => {
    suspended = false;
    if (event.persisted) refresh();
  });
  schedule(delay);
})();
