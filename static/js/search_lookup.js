/* Keep the search box, sidebar and chat mounted while replacing only server-rendered hits. */
(() => {
  const input = document.getElementById('drawingQuery');
  if (!input || !window.fetch || !window.AbortController) return;
  const form = input.form;
  const clear = document.getElementById('clearSearch');
  const results = document.getElementById('searchResults');
  const status = document.getElementById('searchStatus');
  const currentQuery = () => (new URL(location.href).searchParams.get('q') || '').trim();
  let active;
  let lastQuery = currentQuery();

  function announce(text, hidden = false) {
    status.classList.toggle('sr-only', hidden);
    status.textContent = text;
  }

  function remember(q) {
    if (q === lastQuery) return;
    const url = new URL(form.action);
    if (q) url.searchParams.set('q', q);
    history.pushState(history.state, '', url);
    lastQuery = q;
  }

  async function search(q, push = true) {
    active?.abort();
    active = null;
    input.value = q;
    clear.hidden = !q;
    if (!q) {
      results.replaceChildren();
      results.removeAttribute('aria-busy');
      announce('');
      if (push) remember('');
      return;
    }

    const url = new URL(form.action);
    url.searchParams.set('q', q);
    url.searchParams.set('_fragment', 'results');
    const request = active = new AbortController();
    const timeout = setTimeout(() => request.abort(), 90000);
    results.setAttribute('aria-busy', 'true');
    announce('搜索中…');
    try {
      const response = await fetch(url, {signal: request.signal, cache: 'no-store'});
      const fragment = document.createElement('template');
      if (response.ok && !response.redirected) fragment.innerHTML = await response.text();
      if (request.signal.aborted) return;
      const next = fragment.content.querySelector('#searchResults');
      if (response.redirected || [401, 403].includes(response.status) ||
          (next && next.dataset.user !== results.dataset.user)) {
        results.replaceChildren();
        announce('会话已失效，请重新登录。');
        return;
      }
      if (!next) throw new Error('Invalid search response');
      if (push) remember(q);
      results.replaceChildren(...next.childNodes);
      announce(results.querySelector('.result-summary strong')?.textContent || '', true);
    } catch {
      if (active !== request) return;
      if (!push) results.replaceChildren();
      announce(request.signal.aborted ? '请求超时，请稍后重试。' : '加载失败，请重试。');
    } finally {
      clearTimeout(timeout);
      if (active === request) results.removeAttribute('aria-busy');
    }
  }

  form.addEventListener('submit', event => {
    event.preventDefault();
    search(input.value.trim());
  });
  document.addEventListener('fos:search', event => {
    event.preventDefault();
    search(event.detail.query.trim());
    input.focus();
  });
  clear.addEventListener('click', event => {
    if (event.button || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    event.preventDefault();
    search('');
    input.focus();
  });
  window.addEventListener('popstate', () => {
    const q = currentQuery();
    if (q === lastQuery) return;
    lastQuery = q;
    search(q, false);
  });
})();
