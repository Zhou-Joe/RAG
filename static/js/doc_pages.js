/* 文档对照阅读：左边是识别出的正文，右边是原 PDF 页。
 *
 * 正文里每个版面块的开头有一个空的 span.doc-pg（服务端插入，见 kb/doc_pages.py）：
 * data-page 是 0 基页码，data-bbox 是原页的归一化框（0-1000，左上原点），
 * data-kind 是 text / table / image。点正文 → 阅读位置前面最近的锚点 →
 * 右侧翻到那一页，按框标出位置。「跟随」开着时，滚动正文也按这个办法翻页（不标框）。
 * 页图地址是 data-page-url + 页码 + .jpg。 */
(function (global) {
  'use strict';

  // 点在这些元素里才算点正文（table 也算：点在表格线上时没有更近的块）
  const CONTENT = 'p,h1,h2,h3,h4,h5,h6,li,td,th,blockquote,pre,img,figcaption,dt,dd,summary,table';
  const STORE = 'doc-pages';
  // 页图等这么久还没回来就当它没打开（连接挂住了），不让后面的页都卡在这一张上
  const LOAD_TIMEOUT = 10000;

  // 二分：anchors 按文档顺序排好，atOrBefore(anchor) 回答「这个锚点在阅读位置之前，或正好在那儿」。
  // 返回阅读位置之前最后一个锚点；前面没有锚点（或这篇文档没有定位数据）返回 null。
  function pageAt(anchors, atOrBefore) {
    let low = 0, high = anchors.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (atOrBefore(anchors[middle])) low = middle + 1; else high = middle;
    }
    return low ? anchors[low - 1] : null;
  }

  function parseBox(value) {
    const box = String(value || '').split(',').map(Number);
    return box.length === 4 && box.every(Number.isFinite) && box[0] >= 0 && box[1] >= 0 &&
      box[2] <= 1000 && box[3] <= 1000 && box[2] > box[0] && box[3] > box[1] ? box : null;
  }

  // 归一化框 → 百分比定位，和页图渲染多大无关
  function boxStyle(box) {
    return {left: (box[0] / 10) + '%', top: (box[1] / 10) + '%',
            width: ((box[2] - box[0]) / 10) + '%', height: ((box[3] - box[1]) / 10) + '%'};
  }

  // 页面逻辑，不碰全局 DOM：surface 是各个元素，options 里是页数和页图地址。
  function create(surface, options) {
    const total = Math.max(1, options.total | 0);
    const url = options.pageUrl;
    const state = {page: -1, sequence: 0, box: null, kind: '', pendingScroll: false,
                   loading: false, failed: false, timer: 0};
    const pressed = element => element.getAttribute('aria-pressed') !== 'false';
    const setPressed = (element, on) => element.setAttribute('aria-pressed', on ? 'true' : 'false');

    function scrollBoxIntoView() {
      if (!state.box || surface.box.hidden) return;
      surface.scroll.scrollTop = surface.box.offsetTop - surface.scroll.clientHeight / 2 + surface.box.offsetHeight / 2;
      const left = surface.box.offsetLeft, right = left + surface.box.offsetWidth;
      if (left < surface.scroll.scrollLeft || right > surface.scroll.scrollLeft + surface.scroll.clientWidth) {
        surface.scroll.scrollLeft = (left + right - surface.scroll.clientWidth) / 2;
      }
    }
    function drawBox() {
      const box = state.box;
      surface.box.hidden = !box;
      if (!box) return;
      Object.assign(surface.box.style, boxStyle(box));
      surface.box.classList.toggle('is-table', state.kind === 'table');
    }
    // page 是 0 基页码；box 是该块的归一化框（没有就传 null：只翻页，不标位置）
    function show(page, box, kind) {
      page = Math.max(0, Math.min(total - 1, page | 0));
      const changed = page !== state.page;
      state.page = page;
      state.box = parseBox(box);
      state.kind = kind || '';
      if (surface.location) surface.location.hidden = true;
      surface.current.textContent = String(page + 1);
      surface.prev.disabled = page === 0;
      surface.next.disabled = page === total - 1;
      drawBox();
      state.pendingScroll = true;
      if (!changed && !state.failed) { scrollBoxIntoView(); return; }   // 没打开过的那页再点一次会重取
      surface.note.hidden = false;
      surface.note.textContent = '正在打开原文页…';
      if (state.loading) return;   // 手上还有一张没回来：先记着这一页，回来再取
      load();
    }
    // 页图一次只取一张。发出去的请求服务端取消不了：快速滚动时每换一页发一个，服务端就得挨个
    // 渲染一遍。所以等手上这张回来，再取最新要的那页。
    function load() {
      const page = state.page, sequence = ++state.sequence;
      state.loading = true;
      state.failed = false;
      surface.image.dataset.page = String(page);
      surface.image.alt = '原文第 ' + (page + 1) + ' 页';
      const finish = ok => {
        if (sequence !== state.sequence) return;   // 这一张已经被放弃（超时）了
        clearTimeout(state.timer);
        state.loading = false;
        if (page !== state.page) { load(); return; }   // 等着它的那页
        state.failed = !ok;
        surface.note.hidden = ok;
        if (!ok) surface.note.textContent = '原文页没有打开（文件已删除或渲染失败）';
        if (state.pendingScroll) { state.pendingScroll = false; scrollBoxIntoView(); }
      };
      surface.image.onload = () => finish(true);
      surface.image.onerror = () => finish(false);
      state.timer = setTimeout(() => {
        surface.image.onload = surface.image.onerror = null;
        surface.image.removeAttribute('src');
        finish(false);
      }, LOAD_TIMEOUT);
      surface.image.src = url + page + '.jpg';
    }

    return {
      show,
      page: () => state.page,
      prev: () => show(state.page - 1, null),
      next: () => show(state.page + 1, null),
      isFollowing: () => pressed(surface.follow),
      toggleFollow: () => setPressed(surface.follow, !pressed(surface.follow)),
    };
  }

  // 屏幕上的一个点 → 阅读位置（一个折叠的 Range）。点在文字上就落在那个字上；点在标题、单元格的空白处，
  // 浏览器给的是所在元素里的子节点下标——两种都是文档顺序里的一个位置，Range 能直接比。
  function positionAt(doc, x, y) {
    const caret = doc.caretRangeFromPoint ? doc.caretRangeFromPoint(x, y)
      : doc.caretPositionFromPoint ? doc.caretPositionFromPoint(x, y) : null;
    if (!caret) return null;
    const range = doc.createRange();
    range.setStart(caret.startContainer || caret.offsetNode,
                   caret.startContainer ? caret.startOffset : caret.offset);
    return range;
  }

  // 阅读位置所在页的锚点。位置落在正文外（被浮层挡住、浏览器给不出来）时，改用点到的那个块的开头
  // （块里面、第一个字之前：这一块自己的锚点正好在这儿）。
  function anchorAt(anchors, position, block, viewer) {
    if (position && viewer.contains(position.startContainer)) {
      return pageAt(anchors, anchor => position.comparePoint(anchor, 0) <= 0);
    }
    if (!block || !viewer.contains(block)) return null;
    const range = block.ownerDocument.createRange();
    range.setStart(block, 0);
    return pageAt(anchors, anchor => range.comparePoint(anchor, 0) <= 0);
  }

  function mount(root) {
    if (!root) return null;
    const doc = global.document;
    const find = selector => root.querySelector(selector);
    const viewer = find('.doc-viewer');
    const surface = {
      image: find('[data-page-image]'), box: find('[data-page-box]'), note: find('[data-page-note]'),
      location: find('[data-page-location]'),
      scroll: find('[data-page-scroll]'), current: find('[data-page-current]'),
      prev: find('[data-page-prev]'), next: find('[data-page-next]'), follow: find('[data-page-follow]'),
    };
    if (!viewer || !surface.image || !surface.scroll || !surface.prev || !surface.next) return null;
    const toggle = doc.querySelector('[data-doc-pages-toggle]');
    const hide = find('[data-doc-pages-hide]');
    const anchors = Array.from(root.querySelectorAll('.doc-pg'));
    const pages = create(surface, {
      total: Number(root.dataset.pageCount) || 1,
      pageUrl: root.dataset.pageUrl,   // 模板里已经带了挂载前缀（APP_BASE_PATH）
    });
    let selection = 0;
    const pending = new Map();
    function hint(text) {
      if (surface.location) {
        surface.location.textContent = text;
        surface.location.hidden = !text;
      }
    }
    function fetchBoxes(number) {
      if (pending.has(number)) return pending.get(number);
      const version = root.dataset.layoutRevision;
      const request = global.fetch(root.dataset.pageUrl + number + '/boxes/', {
        method: 'POST', mode: 'same-origin', credentials: 'same-origin',
        headers: {'X-CSRFToken': root.dataset.csrfToken, 'X-Layout-Revision': version},
      }).then(async response => {
        if (!response.ok) throw new Error(String(response.status));
        const data = await response.json();
        if (data.revision !== version || !data.boxes) throw new Error('409');
        for (const node of anchors) {
          if (Number(node.dataset.page) !== number || node.dataset.layoutBlock === undefined) continue;
          const box = parseBox(data.boxes[node.dataset.layoutBlock]);
          if (box) node.dataset.bbox = box.join(',');
          delete node.dataset.layoutBlock;
        }
      }).finally(() => pending.delete(number));
      pending.set(number, request);
      return request;
    }
    const collapsed = () => root.classList.contains('is-collapsed');
    const readStore = () => {
      try { return JSON.parse(global.localStorage.getItem(STORE) || '{}') || {}; } catch (_) { return {}; }
    };
    const writeStore = () => {
      try {
        global.localStorage.setItem(STORE, JSON.stringify({collapsed: collapsed(), follow: pages.isFollowing()}));
      } catch (_) { /* 隐私模式下存不了，不影响本次使用 */ }
    };
    const setPressed = (element, on) => { if (element) element.setAttribute('aria-pressed', on ? 'true' : 'false'); };
    function setCollapsed(value) {
      root.classList.toggle('is-collapsed', value);
      setPressed(toggle, !value);
      writeStore();
    }

    // 上次的「收起 / 跟随」选择，各篇文档通用
    const stored = readStore();
    setPressed(surface.follow, stored.follow !== false);
    if (stored.collapsed === true) setCollapsed(true); else setPressed(toggle, true);

    if (toggle) toggle.addEventListener('click', () => setCollapsed(!collapsed()));
    if (hide) hide.addEventListener('click', () => setCollapsed(true));
    surface.prev.addEventListener('click', () => { selection++; pages.prev(); });
    surface.next.addEventListener('click', () => { selection++; pages.next(); });
    surface.follow.addEventListener('click', () => { pages.toggleFollow(); writeStore(); });
    surface.scroll.addEventListener('keydown', event => {
      if (event.key === 'ArrowLeft') { event.preventDefault(); selection++; pages.prev(); }
      else if (event.key === 'ArrowRight') { event.preventDefault(); selection++; pages.next(); }
    });

    // 点正文：翻到点到的这块所在的原文页，框出它在页上的位置，正文里这块闪一下
    let hitBlock = null, hitTimer = 0, holdUntil = 0;
    function showAnchor(anchor) {
      const number = Number(anchor.dataset.page), selected = ++selection;
      pages.show(number, anchor.dataset.bbox, anchor.dataset.kind);
      if (!parseBox(anchor.dataset.bbox)) {
        if (anchor.dataset.layoutBlock !== undefined && root.dataset.layoutRevision) {
          hint('正在定位这段内容…');
          fetchBoxes(number).then(() => {
            if (selected !== selection || number !== pages.page()) return;
            if (anchor.dataset.bbox) pages.show(number, anchor.dataset.bbox, anchor.dataset.kind);
            else hint('已定位到原文页，暂无这段内容的精确位置。');
          }).catch(err => {
            if (selected === selection && number === pages.page()) {
              hint(err.message === '409' ? '文档已更新，请刷新后重新定位。' : '原文定位暂时不可用，点击文字可重试。');
            }
          });
        } else hint('已定位到原文页，暂无这段内容的精确位置。');
      }
    }
    function selectPassage(hit) {
      if (collapsed() || !pages.isFollowing()) return;
      const range = doc.createRange();
      range.selectNodeContents(hit);
      const anchor = anchorAt(anchors, range, hit, viewer);
      if (!anchor) return;
      holdUntil = Date.now() + 600;
      showAnchor(anchor);
    }
    viewer.addEventListener('doc-outline-page', event => {
      if (collapsed()) setCollapsed(false);
      holdUntil = Date.now() + 800;
      if (event.detail.anchor) showAnchor(event.detail.anchor);
      else { selection++; pages.show(event.detail.page - 1, null); }
    });
    viewer.addEventListener('doc-find-select', event => selectPassage(event.detail));
    viewer.addEventListener('click', event => {
      if (event.target.closest('a,button,input,textarea,select,[contenteditable]')) return;
      const block = event.target.closest(CONTENT);
      const anchor = anchorAt(anchors, positionAt(doc, event.clientX, event.clientY), block, viewer);
      if (!anchor) return;
      if (collapsed()) setCollapsed(false);
      showAnchor(anchor);
      // 点完这一下先不跟随：同一次操作里带的滚动（触屏、触控板惯性）不该把刚翻到的页又翻回去
      holdUntil = Date.now() + 600;
      if (!block) return;
      if (hitBlock && hitBlock !== block) hitBlock.classList.remove('doc-pg-hit');
      clearTimeout(hitTimer);
      hitBlock = block;
      void block.offsetWidth;   // 接着再点同一块时重新触发一次闪烁
      block.classList.add('doc-pg-hit');
      hitTimer = setTimeout(() => block.classList.remove('doc-pg-hit'), 1200);
    });

    // 跟随：正文滚到哪儿，原文页就翻到正在看的那一行所在的页
    let frame = 0, timer = 0;
    function follow() {
      frame = 0;
      if (Date.now() < holdUntil || !pages.isFollowing() || collapsed()) return;
      const rect = viewer.getBoundingClientRect();
      // 手机上原文栏贴在屏幕上方，正文是从它下面开始看的
      const y = global.innerWidth <= 760 ? global.innerHeight * 0.7 : Math.max(rect.top + 8, global.innerHeight * 0.28);
      const anchor = anchorAt(anchors, positionAt(doc, rect.left + 24, y), null, viewer);
      if (anchor && Number(anchor.dataset.page) !== pages.page()) {
        selection++;
        pages.show(Number(anchor.dataset.page), null);
      }
    }
    global.addEventListener('scroll', () => {
      if (!frame) frame = global.requestAnimationFrame(follow);
      clearTimeout(timer); timer = setTimeout(follow, 180);   // 停下来再对一次，快速滚动时少换页图
    }, {passive: true});

    // ?page=N（1 基）指定先看哪一页；没指定就从正在看的位置对一次（带滚动位置打开、?h= 定位），
    // 对不出页码（没有定位数据、不跟随、原文栏收起）就看第一页。先对再取，免得白取一张第一页。
    const wanted = Number(new URLSearchParams(global.location.search).get('page'));
    if (wanted >= 1) pages.show(wanted - 1, null);
    else {
      const cited = viewer.querySelector?.('mark.cite-hit');
      if (cited) selectPassage(cited);
      if (pages.page() < 0) follow();
      if (pages.page() < 0) pages.show(0, null);
    }
    return pages;
  }

  const api = {pageAt, parseBox, boxStyle, create, positionAt, anchorAt, mount};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  global.fosDocPages = api;
  // 页面上有对照栏就自动接上（脚本带 defer，文档已解析完）
  if (global.document && typeof global.document.querySelector === 'function') {
    const start = () => mount(global.document.querySelector('[data-doc-pages]'));
    if (global.document.readyState === 'loading') global.document.addEventListener('DOMContentLoaded', start); else start();
  }
})(typeof window !== 'undefined' ? window : globalThis);
