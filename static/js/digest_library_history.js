(() => {
  let history = document.getElementById('digestHistory');
  if (history?.dataset.pending !== 'true') return;
  const url = new URL(location.href);
  url.searchParams.set('history', '1');

  async function refresh() {
    if (!document.hidden) {
      try {
        const response = await fetch(url, {cache: 'no-store'});
        if (response.redirected || response.status === 404 || response.status === 403) return;
        if (response.ok) {
          const html = new DOMParser().parseFromString(await response.text(), 'text/html');
          const latest = html.getElementById('digestHistory');
          if (!latest) return;
          history.replaceWith(latest);
          history = latest;
        }
      } catch {
        // Retry transient network errors while this page has a queued run.
      }
    }
    if (history.dataset.pending === 'true') setTimeout(refresh, 5000);
  }
  setTimeout(refresh, 3000);
})();
