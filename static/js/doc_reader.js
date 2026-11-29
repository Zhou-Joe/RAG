// Controls for the OCR text and, when present, its original PDF.
(() => {
  'use strict';
  const root = document.querySelector('[data-doc-reader]');
  if (!root) return;
  const viewer = root.querySelector('.doc-viewer');
  const toolbar = root.querySelector('[data-reader-tools]');
  const divider = root.querySelector('[data-doc-divider]');
  const pagePane = root.querySelector('.doc-pages');
  const outline = root.querySelector('[data-doc-outline]');
  function jump(target, occurrence = 0) {
    if (!target || target.stale) return;
    const page = Number(target.page) || 0;
    const physical = page ? Array.from(viewer.querySelectorAll('.doc-pg[data-page="' + (page - 1) + '"]')) : [];
    const exact = physical.find(a => target.block != null && a.dataset.sourceBlock === String(target.block));
    const norm = text => (text || '').replace(/\s+/g, '').toLowerCase();
    const title = norm(target.title);
    const headings = title ? Array.from(viewer.querySelectorAll('h1,h2,h3,h4,h5,h6')).filter(
      h => norm(h.textContent) === title) : [];
    const heading = headings.find(h => physical.some(a => h.contains(a))) || headings[occurrence];
    const firstHit = viewer.querySelector('mark.cite-hit');
    const anchor = exact || physical[0];
    let element = exact || heading || (!page && firstHit) || anchor;
    if (!element && target.sample) {
      const sample = norm(target.sample);
      element = Array.from(viewer.querySelectorAll('p,li,td,pre,h1,h2,h3,h4,h5,h6')).find(
        node => sample && norm(node.textContent).includes(sample));
    }
    if (page) viewer.dispatchEvent(new CustomEvent('doc-outline-page', {detail: {page, anchor: exact}}));
    if (element) element.scrollIntoView({block: 'center', behavior: 'instant'});
  }
  if (outline) outline.addEventListener('change', () => {
    const option = outline.selectedOptions[0];
    if (!option.value) return;
    const occurrence = Array.from(outline.options).slice(0, outline.selectedIndex).filter(
      item => item.dataset.title === option.dataset.title).length;
    jump({title: option.dataset.title, page: option.dataset.page, block: option.dataset.block || null}, occurrence);
  });
  const initial = document.getElementById('doc-passage-target');
  if (initial) {
    const target = JSON.parse(initial.textContent);
    if (target && !target.stale) {
      if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => jump(target));
      else jump(target);
    }
  }
  const store = 'doc-reader-preferences';
  const readPrefs = () => {
    try { return JSON.parse(localStorage.getItem(store)) || {}; } catch { return {}; }
  };
  function remember(key, value) {
    try { localStorage.setItem(store, JSON.stringify({...readPrefs(), [key]: value})); } catch {}
  }
  const prefs = readPrefs();
  const clamp = (n, min, max) => Math.max(min, Math.min(max, n));

  if (divider) {
    let width = Number.isFinite(prefs.width) ? prefs.width : 60;
    function setWidth(value) {
      width = clamp(value, 25, 75);
      root.style.setProperty('--doc-text-track', width + 'fr');
      root.style.setProperty('--doc-page-track', (100 - width) + 'fr');
      divider.setAttribute('aria-valuenow', Math.round(width));
      divider.setAttribute('aria-valuetext', Math.round(width) + '%');
    }
    setWidth(width);
    let drag = null;
    divider.addEventListener('pointerdown', event => {
      if (!event.isPrimary || event.button !== 0) return;
      const bounds = root.getBoundingClientRect();
      const handle = divider.getBoundingClientRect();
      drag = {id: event.pointerId, origin: bounds.left + event.clientX - handle.left, span: bounds.width - handle.width};
      divider.setPointerCapture(event.pointerId);
      root.classList.add('is-resizing');
    });
    divider.addEventListener('pointermove', event => {
      if (drag && drag.id === event.pointerId && drag.span > 0) setWidth(100 * (event.clientX - drag.origin) / drag.span);
    });
    divider.addEventListener('lostpointercapture', () => {
      drag = null;
      root.classList.remove('is-resizing');
      remember('width', width);
    });
    divider.addEventListener('keydown', event => {
      const positions = {ArrowLeft: width - 2, ArrowRight: width + 2, Home: 25, End: 75};
      if (!Object.hasOwn(positions, event.key)) return;
      event.preventDefault();
      setWidth(positions[event.key]);
      remember('width', width);
    });
    divider.addEventListener('dblclick', () => { setWidth(60); remember('width', width); });
  }

  for (const group of root.querySelectorAll('[data-zoom]')) {
    const key = group.dataset.zoom;
    const out = group.querySelector('output');
    const buttons = group.querySelectorAll('[data-step]');
    let percent = Number.isFinite(prefs[key]) ? prefs[key] : 100;
    function setZoom(value) {
      percent = clamp(value, 50, 250);
      if (key === 'text') root.style.setProperty('--doc-text-scale', percent / 100);
      else root.style.setProperty('--doc-page-zoom', percent + '%');
      out.value = percent + '%';
      for (const button of buttons) {
        button.disabled = Number(button.dataset.step) < 0 ? percent === 50 : percent === 250;
      }
    }
    setZoom(percent);
    group.addEventListener('click', event => {
      const button = event.target.closest('[data-step]');
      if (!button) return;
      setZoom(percent + Number(button.dataset.step) * 25);
      remember(key, percent);
    });
  }

  if (pagePane) {
    const measure = () => root.style.setProperty('--doc-tools-height', toolbar.offsetHeight + 'px');
    measure();
    if (window.ResizeObserver) new ResizeObserver(measure).observe(toolbar);
    else window.addEventListener('resize', measure);
  }

  const input = root.querySelector('[data-doc-find]');
  const count = root.querySelector('[data-find-count]');
  const prev = root.querySelector('[data-find-prev]');
  const next = root.querySelector('[data-find-next]');
  const boundaries = /^(?:ADDRESS|ARTICLE|ASIDE|BLOCKQUOTE|BR|CAPTION|DD|DETAILS|DIV|DL|DT|FIGCAPTION|FIGURE|H[1-6]|HR|LI|OL|P|PRE|SECTION|SUMMARY|TABLE|TD|TH|UL)$/;

  // Inline markup and citation marks can divide one word. Keep their text nodes together
  // for matching, while treating separate paragraphs and table cells as separate text.
  function textBlocks() {
    const blocks = [];
    let nodes = [];
    function flush() {
      if (!nodes.length) return;
      blocks.push({nodes, text: nodes.map(node => node.data).join('')});
      nodes = [];
    }
    function visit(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        if (node.length) nodes.push(node);
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE || node.hidden || node.matches('script,style,.doc-pg')) return;
      const boundary = boundaries.test(node.tagName);
      if (boundary) flush();
      node.childNodes.forEach(visit);
      if (boundary) flush();
    }
    visit(viewer);
    return blocks;
  }

  let hits = [], active = -1, term = '', timer = 0, composing = false;
  function clearHits() {
    const parents = new Set();
    for (const group of hits) {
      for (const mark of group) {
        parents.add(mark.parentNode);
        mark.replaceWith(mark.firstChild);
      }
    }
    parents.forEach(parent => parent.normalize());
    hits = [];
    active = -1;
  }

  function highlightBlock(block, regex) {
    const pieces = new Map();
    let index = 0, start = 0;
    for (const match of block.text.matchAll(regex)) {
      const end = match.index + match[0].length;
      const group = [];
      hits.push(group);
      while (start < end) {
        const node = block.nodes[index];
        const nextStart = start + node.length;
        if (match.index < nextStart) {
          if (!pieces.has(node)) pieces.set(node, []);
          pieces.get(node).push({from: Math.max(0, match.index - start), to: Math.min(node.length, end - start), group});
        }
        if (end < nextStart) break;
        start = nextStart;
        index++;
      }
    }
    for (const [node, slices] of pieces) {
      const fragment = document.createDocumentFragment();
      let at = 0;
      for (const {from, to, group} of slices) {
        if (from > at) fragment.append(node.data.slice(at, from));
        const mark = document.createElement('mark');
        mark.className = 'doc-find-hit';
        mark.textContent = node.data.slice(from, to);
        fragment.append(mark);
        group.push(mark);
        at = to;
      }
      if (at < node.length) fragment.append(node.data.slice(at));
      node.replaceWith(fragment);
    }
  }

  function select(index) {
    if (!hits.length) return;
    if (active >= 0) hits[active].forEach(mark => mark.classList.remove('doc-find-active'));
    active = (index + hits.length) % hits.length;
    const group = hits[active];
    group.forEach(mark => mark.classList.add('doc-find-active'));
    count.textContent = (active + 1) + ' / ' + hits.length;

    const first = group[0];
    for (let parent = first.parentElement; parent && parent !== viewer; parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
    viewer.dispatchEvent(new CustomEvent('doc-find-select', {detail: first}));
    first.scrollIntoView({behavior:'instant', block:'center', inline:'nearest'});
    // On phones the original page and search bar can occupy more than half the screen.
    let top = toolbar.getBoundingClientRect().bottom;
    if (pagePane && window.matchMedia('(max-width:760px)').matches) top = Math.max(top, pagePane.getBoundingClientRect().bottom);
    const rect = first.getBoundingClientRect();
    if (rect.top < top + 6) window.scrollBy({top: rect.top - (top + window.innerHeight) / 2, behavior: 'instant'});
  }

  function search() {
    clearTimeout(timer);
    const value = input.value.trim();
    if (value === term) return false;
    term = value;
    clearHits();
    if (term) {
      const escaped = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const regex = new RegExp(escaped, 'giu');
      for (const block of textBlocks()) highlightBlock(block, regex);
    }
    prev.disabled = next.disabled = hits.length < 2;
    count.textContent = term && !hits.length ? '无匹配' : '';
    select(0);
    return true;
  }
  function navigate(step) {
    if (!search()) select(active + step);
  }
  function schedule() {
    clearTimeout(timer);
    if (!composing) timer = setTimeout(search, 150);
  }
  input.addEventListener('input', schedule);
  input.addEventListener('compositionstart', () => { composing = true; clearTimeout(timer); });
  input.addEventListener('compositionend', () => { composing = false; schedule(); });
  input.addEventListener('keydown', event => {
    if (composing || event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Enter') { event.preventDefault(); navigate(event.shiftKey ? -1 : 1); }
    if (event.key === 'Escape') { event.preventDefault(); input.value = ''; search(); }
  });
  prev.addEventListener('click', () => navigate(-1));
  next.addEventListener('click', () => navigate(1));
})();
