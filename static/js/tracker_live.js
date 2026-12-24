// Refresh extraction results without navigating away from the user's work.
(() => {
  const root = document.getElementById('trkRecords');
  if (!root) return;
  const tabSignal = window.FosLibrary?.signal;
  let cursor = root.dataset.cursor;
  let processing = root.dataset.processing === 'true';
  let timer, inFlight, held, requested = false, suspended = false, generation = 0;
  let displayedSearch = location.search;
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

  function patch(data, navigating = false) {
    const wrap = root.querySelector('.trk-table-wrap');
    const left = wrap?.scrollLeft, top = wrap?.scrollTop;
    const full = data.records_html !== undefined;
    if (full) {
      const expanded = new Set(), checked = new Set();
      root.querySelectorAll('tr.trk-row').forEach(row => {
        if (!row.nextElementSibling.hidden) expanded.add(row.dataset.rowId);
        if (row.querySelector('.trk-row-select:checked')) checked.add(row.dataset.rowId);
      });
      const template = document.createElement('template');
      template.innerHTML = data.records_html;
      root.replaceChildren(template.content);
      if (Array.isArray(data.extraction_fields)) {
        document.dispatchEvent(new CustomEvent('tracker:extraction-fields', {detail:data.extraction_fields}));
      }
      if (data.detail_columns) {
        document.dispatchEvent(new CustomEvent('tracker:detail-columns', {detail:data.detail_columns}));
      }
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
        current.scrollTop = navigating ? 0 : top;
      }
      trkUpdateSelection();
      root.dispatchEvent(new CustomEvent('tracker:rows-updated'));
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

  function unavailable() {
    root.textContent = translate('追踪表已不可用，请重新打开页面。');
    processing = requested = false;
    held = null;
    forced.clear();
  }

  // Both paging and polling use the same response format. A navigation always
  // supersedes any queued or in-flight updates for the previous page.
  async function check(target, push = false) {
    if (target) {
      clearTimeout(timer);
      inFlight?.abort();
      held = null;
      root.setAttribute('aria-busy', 'true');
    } else if (inFlight || document.hidden || !navigator.onLine) return;
    const requestGeneration = generation;
    const rows = [...forced];
    if (!target) requested = false;
    const controller = new AbortController();
    inFlight = controller;
    const timeout = setTimeout(() => controller.abort(), 10000);
    let resync = false;
    const url = new URL(target || location.href);
    url.hash = '';
    url.searchParams.set('updates', '1');
    if (target) {
      url.searchParams.delete('cursor');
      url.searchParams.delete('rows');
    } else {
      url.searchParams.set('cursor', cursor || '');
      if (rows.length) url.searchParams.set('rows', rows.join(','));
    }
    try {
      const response = await fetch(url, {signal: controller.signal, cache: 'no-store'});
      if (inFlight !== controller || suspended) return;
      if (response.redirected || [401, 403, 404].includes(response.status)) return unavailable();
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      if (inFlight !== controller || suspended) return;
      if (data.user && root.dataset.user && data.user !== root.dataset.user) return unavailable();
      if (target && typeof data.records_html !== 'string') throw new Error('Missing records');
      if (requestGeneration === generation) {
        rows.forEach(id => forced.delete(id));
        requested = false;
      } else if (!target) return;
      if (target) {
        const focus = root.contains(document.activeElement);
        patch(data, true);
        if (push && target.href !== location.href) history.pushState(history.state, '', target);
        if (focus) {
          const control = root.querySelector(target.searchParams.has('sort')
            ? 'th:is([aria-sort=ascending],[aria-sort=descending]) a' : '[data-status-filter][aria-current]');
          (control || root.querySelector('.trk-table-wrap'))?.focus({preventScroll: true});
        }
      } else if (selectionTouches(data)) {
        held = data;
      } else {
        patch(data);
        resync = Boolean(data.versions && requested);
      }
      displayedSearch = location.search;
    } catch {
      if (inFlight !== controller || suspended) return;
      requested = true;
      if (target) {
        if (location.search !== displayedSearch) history.replaceState(history.state, '', location.pathname + displayedSearch);
        window.fosToast?.(translate('读取失败，请重试。'), 'err');
      } else {
        delay = Math.min(30000, Math.max(3000, delay * 2));
      }
    } finally {
      clearTimeout(timeout);
      if (inFlight === controller) {
        inFlight = null;
        root.removeAttribute('aria-busy');
        schedule(resync || generation !== requestGeneration ? 0 : delay);
      }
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
  root.addEventListener('click', event => {
    const link = event.target.closest('a[data-status-filter], a.kb-sort-link, .trk-pager a[href]');
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || link.target || link.hasAttribute('download')) return;
    const target = new URL(link.href);
    if (target.origin !== location.origin || target.pathname !== location.pathname) return;
    event.preventDefault();
    check(target, true);
  });
  window.addEventListener('popstate', () => {
    if (document.documentElement.dataset.designedSheet === 'active') return;
    if (location.search !== displayedSearch || root.hasAttribute('aria-busy')) check(new URL(location.href));
  }, {signal: tabSignal});
  document.addEventListener('tracker:scope', ({detail}) => {
    if (detail.kind !== 'sheet' || detail.filters) return;
    if (detail.sheet) {
      // The designer updates its URL with replaceState. A pending archive request
      // must not overwrite that URL after the user has switched to a sheet.
      inFlight?.abort();
      inFlight = held = null;
      root.removeAttribute('aria-busy');
      clearTimeout(timer);
    } else if (displayedSearch !== location.search) {
      refresh();
    } else schedule(0);
  }, {signal: tabSignal});
  document.addEventListener('selectionchange', () => {
    if (held && !selectionTouches(held)) {
      patch(held);
      held = null;
      schedule(delay);
    }
  }, {signal: tabSignal});
  document.addEventListener('visibilitychange', () => schedule(0), {signal: tabSignal});
  window.addEventListener('online', () => schedule(0), {signal: tabSignal});
  window.addEventListener('offline', () => clearTimeout(timer), {signal: tabSignal});
  function suspend() {
    suspended = true;
    clearTimeout(timer);
    inFlight?.abort();
  }
  tabSignal?.addEventListener('abort', () => {
    suspend();
    delete window.trackerLive;
  });
  window.addEventListener('pagehide', suspend, {signal: tabSignal});
  window.addEventListener('pageshow', event => {
    suspended = false;
    if (event.persisted) refresh();
  }, {signal: tabSignal});
  schedule(delay);
})();
