/* Keep the shell and chat mounted. Only the active library tab owns listeners and timers. */
(() => {
  'use strict';
  const main = document.getElementById('pageContent');
  const navigation = () => main.querySelector('.library-nav[data-section]');
  if (!navigation() || window.FosLibrary) return;
  const user = navigation().dataset.user;
  let lifetime = new AbortController(), request, mounting = Promise.resolve();
  window.FosLibrary = {
    get signal() { return lifetime.signal; },
    refresh() { return navigate(new URL(location.href), false); },
  };
  history.replaceState({...history.state, libraryTab:navigation().dataset.section}, '');

  function applyStyles(doc, signal) {
    const styles = Array.from(doc.head.querySelectorAll('link[data-library-style]'));
    const old = Array.from(document.head.querySelectorAll('link[data-library-style]'));
    const added = styles.filter(link => !old.some(node => node.href === link.href));
    const remove = () => added.forEach(link => {
      link.onerror?.();
      link.remove();
    });
    signal.addEventListener('abort', remove, {once:true});
    return Promise.all(added.map(link => new Promise((resolve, reject) => {
      link.media = 'print';
      link.onload = resolve;
      link.onerror = reject;
      document.head.append(link);
    }))).then(() => () => {
      signal.removeEventListener('abort', remove);
      old.filter(link => !styles.some(node => node.href === link.href)).forEach(link => link.remove());
      added.forEach(link => link.media = 'all');
    });
  }

  function run(script) {
    const node = document.createElement('script');
    if (script.type) node.type = script.type;
    node.async = false;
    const loaded = new Promise((resolve, reject) => {
      if (script.src) {
        node.src = script.src;
        node.onload = resolve;
        node.onerror = reject;
      } else {
        node.textContent = script.textContent;
        resolve();
      }
      document.body.append(node);
    });
    return loaded.finally(() => node.remove());
  }

  async function navigate(url, push) {
    request?.abort();
    const controller = request = new AbortController();
    const {signal} = controller;
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, 30000);
    const current = navigation();
    current.setAttribute('aria-busy', 'true');
    const link = [...current.querySelectorAll('a')].find(a => a.href === url.href);
    link?.classList.add('is-loading');
    signal.addEventListener('abort', () => {
      current.removeAttribute('aria-busy');
      link?.classList.remove('is-loading');
    }, {once:true});
    let committed = false;
    try {
      const response = await fetch(url, {signal, cache:'no-store'});
      if (signal.aborted) return;
      if ([401,403,404].includes(response.status) || response.redirected) {
        location.assign(url);
        return;
      }
      if (!response.ok) throw new Error('Library tab unavailable');
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const content = doc.getElementById('pageContent');
      const next = content?.querySelector('.library-nav[data-section]');
      if (signal.aborted) return;
      if (!next || next.dataset.user !== user) {
        location.assign(url);
        return;
      }
      // Never replay the shell, conversation widget or JSON data blocks.
      const scripts = [...doc.querySelectorAll('script[data-library-script]')];
      scripts.forEach(script => script.remove());
      const [commitStyles] = await Promise.all([applyStyles(doc, signal), mounting]);
      if (signal.aborted) return;
      clearTimeout(timer);
      lifetime.abort();
      lifetime = new AbortController();
      delete document.documentElement.dataset.trackerMode;
      commitStyles();
      if (push) history.pushState({libraryTab:next.dataset.section}, '', url);
      committed = true;
      main.inert = true;
      main.replaceChildren(...content.childNodes);
      document.title = doc.title;
      document.dispatchEvent(new Event('library:mount'));
      // Run the template's inline bootstrap first, then ordered deferred scripts.
      // A module is cached, so analysis also listens for later mounts.
      const ordered = scripts.filter(s => !s.src).concat(scripts.filter(s => s.src));
      mounting = Promise.all(ordered.map(run));
      await mounting;
      window.FOSI18n?.render(main);
      main.inert = false;
      if (signal.aborted) return;
      main.scrollTop = 0;
      window.scrollTo({top:0, behavior:'instant'});
      next.querySelector('[aria-current=page]')?.focus({preventScroll:true});
    } catch {
      if (request !== controller || (signal.aborted && !timedOut)) return;
      if (committed || !push) location.replace(url);
      else window.fosToast('页面加载失败，请重试。', 'err');
    } finally {
      clearTimeout(timer);
      controller.abort();
      if (request === controller) request = null;
    }
  }

  main.addEventListener('click', event => {
    const link = event.target.closest('.library-nav a[href], a[data-library-link][href]');
    if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey || link.target || link.hasAttribute('download')) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin) return;
    event.preventDefault();
    if (main.querySelector('[data-uploading]')) {
      window.fosToast('上传中…', 'info');
      return;
    }
    if (link.hasAttribute('aria-current') && history.state?.libraryTab === navigation().dataset.section) {
      request?.abort();
      return;
    }
    navigate(url, true);
  });

  // A native in-page anchor creates a history entry without our tab identity.
  window.addEventListener('hashchange', () => {
    if (!history.state?.libraryTab) {
      history.replaceState({...history.state, libraryTab:navigation().dataset.section}, '');
    }
  });
  // Leave changes inside one tab (e.g. analysis filters) to its own history handler.
  window.addEventListener('popstate', event => {
    if (event.state?.libraryTab && event.state.libraryTab !== navigation().dataset.section) {
      event.stopImmediatePropagation();
      navigate(new URL(location.href), false);
    } else request?.abort();
  }, true);
})();
