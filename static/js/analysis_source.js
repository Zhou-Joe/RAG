import {initAnalysis} from './kb_analysis.js?v=20261212-detail';
import {initTrackerAnalysis} from './tracker_analysis.js?v=20261212';
import {initOriginalTables} from './original_tables.js?v=20261212';

// ES modules run once, while the server can mount this tab multiple times.
document.addEventListener('library:mount', openAnalysis);
openAnalysis();

function openAnalysis() {
  const source = document.getElementById('kbAnalysisSource');
  const status = document.getElementById('kbAnalysisStatus');
  let panel = document.getElementById('kbAnalysisPanel');
  if (!panel?.querySelector('#feedKbAggregate')) return;
  let mounted, pending;
  const signal = window.FosLibrary?.signal;
  signal?.addEventListener('abort', () => {
    pending?.abort();
    pending = null;
    mounted?.abort();
  });
  let shown = location.search;

  function mount() {
    mounted = new AbortController();
    const {signal} = mounted;
    if (source) source.value = panel.dataset.source;
    const original = panel.querySelector('#originalTables');
    if (original) initOriginalTables(original, signal);
    const tracker = panel.querySelector('#trackerAnalysis');
    if (tracker) initTrackerAnalysis(tracker, signal);
    initAnalysis(panel, signal);
  }

  async function navigate(target, push) {
    pending?.abort();
    const request = pending = new AbortController();
    const url = new URL(target);
    url.searchParams.set('_fragment', 'analysis');
    const timer = setTimeout(() => request.abort(), 60000);
    status.textContent = '正在加载…';
    panel.inert = true;
    panel.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, {cache: 'no-store', signal: request.signal});
      const fragment = document.createElement('template');
      if (response.ok && !response.redirected) fragment.innerHTML = await response.text();
      if (request !== pending) return;
      const next = fragment.content.querySelector('#kbAnalysisPanel');
      if (response.redirected || [401, 403].includes(response.status) ||
          (next && next.dataset.user !== panel.dataset.user)) {
        mounted.abort();
        panel.hidden = true;
        status.textContent = '会话已失效，请重新登录。';
        return;
      }
      if (!next) throw new Error('Invalid analysis response');
      if (push && target.href !== location.href) history.pushState(history.state, '', target);
      shown = target.search;
      mounted.abort();
      panel.replaceWith(next);
      panel = next;
      status.textContent = '';
      mount();
    } catch {
      if (request !== pending) return;
      if (source) source.value = panel.dataset.source;
      // A failed Back or Forward must not present another source's results under this URL.
      if (shown !== location.search) panel.hidden = true;
      status.textContent = request.signal.aborted ? '请求超时，请稍后重试。' : '加载失败，请重试。';
      const retry = document.createElement('button');
      retry.className = 'btn sm outline';
      retry.textContent = '重试';
      retry.addEventListener('click', () => navigate(target, push));
      status.append(retry);
    } finally {
      clearTimeout(timer);
      if (pending === request) {
        pending = null;
        panel.inert = false;
        panel.removeAttribute('aria-busy');
      }
    }
  }

  source?.addEventListener('change', () => {
    const url = new URL(location.pathname, location.origin);
    url.searchParams.set('source', source.value);
    navigate(url, true);
  });
  document.addEventListener('click', event => {
    const link = event.target.closest('#analysisContext a');
    if (!link || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    navigate(new URL(link.href), true);
    (source || document.getElementById('pageContent')).focus();
  }, {signal});
  window.addEventListener('popstate', () => {
    if (pending || shown !== location.search || panel.hidden) navigate(new URL(location.href), false);
  }, {signal});
  mount();
}
