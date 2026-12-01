(() => {
  'use strict';
  const html = document.documentElement;
  const system = matchMedia('(prefers-color-scheme: dark)');
  const reduce = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  function applyTheme(theme) {
    html.dataset.theme = theme;
    document.querySelectorAll('#themeBtn,[data-theme-toggle]').forEach(button => button.setAttribute('aria-pressed', String(theme === 'dark')));
  }
  function readTheme() {
    let saved;
    try { saved = localStorage.getItem('fos-theme'); } catch {}
    return ['dark','light'].includes(saved) ? saved : system.matches ? 'dark' : 'light';
  }
  function toggleTheme(origin) {
    const next = html.dataset.theme === 'dark' ? 'light' : 'dark';
    const apply = () => { applyTheme(next); try { localStorage.setItem('fos-theme', next); } catch {} };
    if (!document.startViewTransition || reduce()) { apply(); return; }
    const box = origin?.isConnected && origin.getClientRects().length ? origin.getBoundingClientRect() : null;
    const x = box ? box.left + box.width / 2 : innerWidth / 2, y = box ? box.top + box.height / 2 : innerHeight / 3;
    const radius = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    html.classList.add('fx-theme-vt');
    const vt = document.startViewTransition(apply);
    vt.ready.then(() => html.animate(
      {clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${radius}px at ${x}px ${y}px)`]},
      {duration: 560, easing: 'cubic-bezier(.4,0,.2,1)', pseudoElement: '::view-transition-new(root)'})).catch(() => {});
    vt.finished.finally(() => html.classList.remove('fx-theme-vt'));
  }
  window.fosToggleTheme = toggleTheme;
  document.addEventListener('click', event => {
    const button = event.target.closest('#themeBtn,[data-theme-toggle]');
    if (button) toggleTheme(button);
  });
  addEventListener('storage', event => { if (event.key === 'fos-theme' || event.key === null) applyTheme(readTheme()); });
  system.addEventListener('change', () => applyTheme(readTheme()));
  applyTheme(readTheme());
})();
