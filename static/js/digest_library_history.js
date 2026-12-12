(() => {
  const root = document.querySelector('[data-report-history]');
  if (!root) return;
  let timer, inFlight, displayedSearch = location.search;

  function schedule(delay = 5000) {
    clearTimeout(timer);
    if (!inFlight && !document.hidden && root.dataset.pending === 'true') timer = setTimeout(refresh, delay);
  }

  async function refresh(target, push = false) {
    clearTimeout(timer);
    inFlight?.abort();
    const controller = new AbortController();
    inFlight = controller;
    const timeout = setTimeout(() => controller.abort(), 10000);
    const url = new URL(target || location.href);
    url.searchParams.set('history', '1');
    if (target) root.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(url, {cache: 'no-store', signal: controller.signal});
      if (controller !== inFlight) return;
      if (response.redirected || response.status === 404 || response.status === 403) {
        root.dataset.pending = 'false';
        root.textContent = window.FOSI18n?.t('读取失败，请重试。') || '读取失败，请重试。';
        return;
      }
      if (!response.ok) throw new Error(String(response.status));
      const html = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (controller !== inFlight) return;
      const latest = html.getElementById(root.id);
      if (!latest) throw new Error('Missing history');
      if (latest.dataset.user !== root.dataset.user) {
        root.dataset.pending = 'false';
        root.textContent = window.FOSI18n?.t('会话已失效，请重新登录。') || '会话已失效，请重新登录。';
        return;
      }
      const focus = root.contains(document.activeElement);
      root.replaceChildren(...latest.childNodes);
      root.dataset.pending = latest.dataset.pending || 'false';
      window.FOSI18n?.render(root);
      if (push && target.href !== location.href) history.pushState(history.state, '', target);
      displayedSearch = location.search;
      if (push && root.id === 'reportInbox') {
        root.scrollIntoView({block: 'start'});
        if (focus) (root.querySelector('.inbox-title') || root).focus({preventScroll: true});
      } else if (focus) root.querySelector('nav a')?.focus({preventScroll: true});
    } catch {
      if (controller !== inFlight || !target) return;
      if (location.search !== displayedSearch) history.replaceState(history.state, '', location.pathname + displayedSearch);
      window.fosToast?.('读取失败，请重试。', 'err');
    } finally {
      clearTimeout(timeout);
      if (inFlight === controller) {
        inFlight = null;
        root.removeAttribute('aria-busy');
        schedule();
      }
    }
  }

  root.addEventListener('click', event => {
    const link = event.target.closest('nav a[href]');
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey || link.target || link.hasAttribute('download')) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || url.pathname !== location.pathname) return;
    event.preventDefault();
    refresh(url, true);
  });
  window.addEventListener('popstate', () => {
    if (location.search !== displayedSearch || root.hasAttribute('aria-busy')) refresh(new URL(location.href));
  });
  document.addEventListener('visibilitychange', () => schedule(0));
  window.addEventListener('pagehide', () => {
    clearTimeout(timer);
    inFlight?.abort();
    inFlight = null;
    root.removeAttribute('aria-busy');
  });
  window.addEventListener('pageshow', event => { if (event.persisted) schedule(0); });
  schedule(3000);
})();
