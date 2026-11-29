const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const scriptPath = path.join(__dirname, '../../static/js/doc_pages.js');
const script = fs.readFileSync(scriptPath, 'utf8');
const template = fs.readFileSync(path.join(__dirname, '../../templates/kb/document_html.html'), 'utf8');
const i18n = path.join(__dirname, '../../static/i18n');
const catalogues = fs.readdirSync(i18n).filter(name => name.endsWith('.json'))
  .map(name => JSON.parse(fs.readFileSync(path.join(i18n, name), 'utf8')));
const messages = Object.assign({}, ...catalogues.map(file => file.messages));
const patterns = catalogues.flatMap(file => file.patterns || []);

// 页面上没有对照栏：只拿到函数，不触发自动挂载
const api = require(scriptPath);

function element(extra) {
  const listeners = {};
  const names = new Set();
  return Object.assign({
    dataset: {}, style: {}, attrs: {}, listeners, hidden: false, disabled: false, textContent: '', scrollTop: 0,
    offsetTop: 400, offsetHeight: 100, clientHeight: 500,
    classList: {
      add: (...added) => added.forEach(name => names.add(name)),
      remove: (...removed) => removed.forEach(name => names.delete(name)),
      contains: name => names.has(name),
      toggle(name, force) { if (force === undefined ? !names.has(name) : force) names.add(name); else names.delete(name); },
    },
    addEventListener(type, handler) { (listeners[type] = listeners[type] || []).push(handler); },
    fire(type, event) { for (const handler of listeners[type] || []) handler(Object.assign({preventDefault() {}}, event)); },
    setAttribute(name, value) { this.attrs[name] = String(value); },
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; },
    removeAttribute(name) { delete this.attrs[name]; delete this[name]; },
  }, extra);
}

function surface() {
  return {
    image: element(), box: element(), note: element(), scroll: element(), current: element(),
    prev: element(), next: element(), follow: element(),
  };
}
const URL_ = '/uc12/kb/doc/0d0c0000-0000-0000-0000-000000000001/page/';

test('pageAt returns the last anchor at or before the reading position', () => {
  const anchors = [{id: 0}, {id: 1}, {id: 2}, {id: 3}];
  for (let position = 0; position < anchors.length; position += 1) {
    assert.equal(api.pageAt(anchors, anchor => anchor.id <= position), anchors[position]);
  }
  assert.equal(api.pageAt(anchors, () => false), null);
  assert.equal(api.pageAt([], () => true), null);
});

test('parseBox accepts only well-formed 0-1000 rectangles', () => {
  assert.deepEqual(api.parseBox('100,50,300,90'), [100, 50, 300, 90]);
  assert.deepEqual(api.parseBox('0, 0,1000,1000'), [0, 0, 1000, 1000]);
  for (const bad of ['', null, '1,2,3', '0,0,0,10', '10,0,5,10', '-1,0,10,10', '0,0,1001,10', 'a,0,10,10', '0,0,10,Infinity']) {
    assert.equal(api.parseBox(bad), null, String(bad));
  }
  assert.deepEqual(api.boxStyle([100, 50, 300, 250]), {left: '10%', top: '5%', width: '20%', height: '20%'});
});

test('the page controller turns pages inside the document and says when a page is loading', () => {
  const parts = surface();
  const pages = api.create(parts, {total: 6, pageUrl: URL_});
  pages.show(1, '100,50,300,90', 'text');
  assert.equal(parts.image.src, URL_ + '1.jpg');
  assert.equal(parts.image.dataset.page, '1');
  assert.equal(parts.image.alt, '原文第 2 页');
  assert.equal(parts.current.textContent, '2');
  assert.equal(parts.note.textContent, '正在打开原文页…');
  assert.equal(parts.note.hidden, false);
  assert.deepEqual([parts.prev.disabled, parts.next.disabled], [false, false]);
  assert.deepEqual(parts.box.style, {left: '10%', top: '5%', width: '20%', height: '4%'});
  assert.equal(parts.box.hidden, false);

  // 第一页还没打开就翻走了：页码先变，页图不重发（上一个请求服务端取消不了），等它回来再取这一页
  pages.show(4, null);
  assert.equal(parts.image.src, URL_ + '1.jpg');
  assert.deepEqual([parts.current.textContent, parts.box.hidden, parts.note.hidden], ['5', true, false]);
  parts.image.onload();
  assert.equal(parts.image.src, URL_ + '4.jpg');
  assert.equal(parts.note.hidden, false);
  parts.image.onload();
  assert.equal(parts.note.hidden, true);

  pages.show(-3, '40,200,900,600', 'table');
  assert.deepEqual([pages.page(), parts.current.textContent, parts.prev.disabled], [0, '1', true]);
  assert.equal(parts.box.classList.contains('is-table'), true);
  assert.equal(parts.box.style.width, '86%');
  // 页图打开后，框滚到原文栏中间
  parts.image.onload();
  assert.equal(parts.scroll.scrollTop, 400 - 250 + 50);
  // 同一页上换一个框：不重取页图（不出「正在打开」），框直接滚过来
  pages.show(0, '0,600,900,900', 'text');
  assert.deepEqual([parts.note.hidden, parts.box.style.top], [true, '60%']);

  pages.next(); parts.image.onload();
  pages.next(); parts.image.onload();
  assert.deepEqual([pages.page(), parts.current.textContent, parts.image.src], [2, '3', URL_ + '2.jpg']);
  pages.prev(); parts.image.onload();
  assert.equal(pages.page(), 1);
  pages.show(99, null);
  assert.deepEqual([pages.page(), parts.next.disabled, parts.current.textContent], [5, true, '6']);
  parts.image.onerror();
  assert.equal(parts.note.hidden, false);
  assert.equal(parts.note.textContent, '原文页没有打开（文件已删除或渲染失败）');
  // 没打开的页再要一次会重取
  pages.show(5, null);
  assert.equal(parts.note.textContent, '正在打开原文页…');
  parts.image.onload();
  assert.equal(parts.note.hidden, true);
});

test('a page picture that hangs does not hold up the pages asked for after it', t => {
  // 第一页一直没回来（连接挂住）：10 秒后放弃它，提示没打开，取消这一张
  const stalled = page(t);
  assert.equal(stalled.parts.image.src, URL_ + '0.jpg');
  stalled.stall();
  assert.equal(stalled.parts.note.hidden, false);
  assert.equal(stalled.parts.note.textContent, '原文页没有打开（文件已删除或渲染失败）');
  assert.equal([stalled.parts.image.src, stalled.parts.image.onload, stalled.parts.image.onerror].join(), ',,');
  // 之后的页照常取
  stalled.mounted.show(2, null);
  assert.equal(stalled.parts.image.src, URL_ + '2.jpg');
  stalled.land();
  assert.equal(stalled.parts.note.hidden, true);
  // 挂住的那张后面还等着一页：放弃之后马上取等着的那页
  const waiting = page(t);
  waiting.mounted.show(3, null);
  assert.equal(waiting.parts.image.src, URL_ + '0.jpg');
  waiting.stall();
  assert.equal(waiting.parts.image.src, URL_ + '3.jpg');
  assert.equal(waiting.parts.note.textContent, '正在打开原文页…');
  // 等的时间不到 10 秒：页图的定时器不被「过了一小会儿」触发
  const patient = page(t);
  patient.lapse();
  assert.equal(patient.parts.note.textContent, '正在打开原文页…');
});

test('follow is a switch that the page controller only reads', () => {
  const parts = surface();
  const pages = api.create(parts, {total: 2, pageUrl: URL_});
  assert.equal(parts.follow.getAttribute('aria-pressed'), null);
  assert.equal(pages.isFollowing(), true);
  pages.toggleFollow();
  assert.equal(pages.isFollowing(), false);
  pages.toggleFollow();
  assert.equal(parts.follow.getAttribute('aria-pressed'), 'true');
});

// 假页面：三个段落，每段开头一个锚点、后面一段文字。pos 是前序编号——start 是元素自己，
// inner 是块里面第一个字之前——Range 的位置（容器, 偏移）按这个比大小，和真实文档顺序一致。
function plant(nodes) {
  let counter = 0;
  for (let index = 0; index < nodes.length; index += 3) {
    const [block, anchor, text] = nodes.slice(index, index + 3);
    block.pos = {start: counter++};
    anchor.pos = {start: counter};
    block.pos.inner = counter++;
    text.pos = {start: counter, inner: counter};
    counter += 2;
    block.pos.end = counter++;
  }
  return nodes;
}
function ranges() {
  return {
    createRange() {
      return {
        startContainer: null,
        setStart(node, offset) { this.startContainer = node; this.position = offset === 0 ? node.pos.inner : node.pos.start + offset; },
        comparePoint(node) { return Math.sign(node.pos.start - this.position); },
      };
    },
  };
}

test('anchorAt compares by reading position; without one it uses the start of the block that was clicked', () => {
  const [p0, a0, t0, p1, a1, t1, p2, a2, t2] = plant(Array.from({length: 9}, (_, id) => ({id})));
  const order = [p0, a0, t0, p1, a1, t1, p2, a2, t2];
  const anchors = [a0, a1, a2];
  const viewer = {contains: node => order.includes(node)};
  const doc = ranges();
  for (const block of [p0, p1, p2]) block.ownerDocument = doc;
  const at = node => { const range = doc.createRange(); range.setStart(node, 0); return range; };
  // 点在文字上
  assert.equal(api.anchorAt(anchors, at(t2), p2, viewer), a2);
  assert.equal(api.anchorAt(anchors, at(t0), p0, viewer), a0);
  // 点在标题、单元格的空白处：位置落在块元素自己的开头，这一块的锚点正好在那儿，算它的
  assert.equal(api.anchorAt(anchors, at(p1), p1, viewer), a1);
  // 浏览器给不出位置：按点到的块的开头算
  assert.equal(api.anchorAt(anchors, null, p1, viewer), a1);
  assert.equal(api.anchorAt(anchors, null, p0, viewer), a0);
  // 位置被浮层挡住（落在正文外）：也按点到的块算；没点到块就算了
  const outside = doc.createRange();
  outside.setStart({pos: {start: 99, inner: 99}}, 0);
  assert.equal(api.anchorAt(anchors, outside, p2, viewer), a2);
  assert.equal(api.anchorAt(anchors, outside, null, viewer), null);
  assert.equal(api.anchorAt([], at(t1), p1, viewer), null);

  // positionAt：两种浏览器接口都认，都给不出就返回 null
  assert.equal(api.positionAt({caretRangeFromPoint: () => ({startContainer: t1, startOffset: 3}), ...doc}, 1, 0).startContainer, t1);
  assert.equal(api.positionAt({caretPositionFromPoint: () => ({offsetNode: t2, offset: 0}), ...doc}, 0, 0).startContainer, t2);
  assert.equal(api.positionAt(doc, 0, 0), null);
});

// 装出一页：正文三个段落（各带锚点），右侧原文栏的各个部件。页面全局对象（document、
// localStorage、定时器……）换成假的，测试结束后还原。
function page(t, options = {}) {
  const [p0, a0, t0, p1, a1, t1, p2, a2, t2] = plant(Array.from({length: 9}, () => element()));
  a0.dataset = {page: '0', bbox: '100,50,300,90', kind: 'text'};
  a1.dataset = {page: '2', bbox: '40,200,900,600', kind: 'table'};
  a2.dataset = {page: '3'};
  const order = [p0, a0, t0, p1, a1, t1, p2, a2, t2];
  const parts = surface();
  const nodes = Object.assign({
    '.doc-viewer': element({contains: node => order.includes(node)}),
    '[data-doc-pages-hide]': element(),
  }, {
    '[data-page-image]': parts.image, '[data-page-box]': parts.box, '[data-page-note]': parts.note,
    '[data-page-scroll]': parts.scroll, '[data-page-current]': parts.current,
    '[data-page-prev]': parts.prev, '[data-page-next]': parts.next, '[data-page-follow]': parts.follow,
  });
  const texts = [t0, t1, t2];
  const toggle = element();
  const doc = Object.assign(ranges(), {
    querySelector: () => toggle,
    caretRangeFromPoint: (x, y) => {
      const node = options.at ? options.at(x, y, texts) : null;
      return node ? {startContainer: node, startOffset: 0} : null;
    },
  });
  for (const block of [p0, p1, p2]) block.ownerDocument = doc;
  const root = element({
    dataset: {pageCount: '6', pageUrl: URL_},
    querySelector: selector => nodes[selector],
    querySelectorAll: selector => selector === '.doc-pg' ? [a0, a1, a2] : [],
  });
  nodes['.doc-viewer'].getBoundingClientRect = () => ({left: 100, top: options.top === undefined ? 40 : options.top});
  const store = Object.assign({}, options.store);
  const frames = [], timers = new Map();
  let serial = 0;
  const globals = {
    document: doc,
    localStorage: {getItem: key => (key in store ? JSON.stringify(store[key]) : null),
      setItem: (key, value) => { store[key] = JSON.parse(value); }},
    location: {search: options.search || ''}, innerWidth: options.innerWidth || 1400, innerHeight: options.innerHeight || 900,
    addEventListener: (type, handler) => { if (type === 'scroll') globals.scroll = handler; },
    requestAnimationFrame: callback => { frames.push(callback); return frames.length; },
    setTimeout: (callback, delay) => { timers.set(++serial, {callback, delay}); return serial; },
    clearTimeout: id => { timers.delete(id); },
  };
  // 新版 Node 自带 localStorage（只读的全局属性），直接赋值换不掉：按属性描述符换，测完原样还原
  const saved = {};
  for (const name of Object.keys(globals)) {
    saved[name] = Object.getOwnPropertyDescriptor(global, name);
    Object.defineProperty(global, name, {value: globals[name], writable: true, configurable: true, enumerable: true});
  }
  t.after(() => {
    for (const name of Object.keys(saved)) {
      if (saved[name]) Object.defineProperty(global, name, saved[name]); else delete global[name];
    }
  });
  const mounted = api.mount(root);
  const viewer = nodes['.doc-viewer'];
  return {
    root, toggle, parts, hide: nodes['[data-doc-pages-hide]'], blocks: [p0, p1, p2], texts, store, mounted, globals,
    settle: () => { for (const callback of frames.splice(0)) callback(); },
    // 过一小会儿：闪烁、防抖这类短定时器到期（页图的 10 秒超时不算）。只跑此刻排着的：
    // 回调里排上的新定时器有它自己的时间
    lapse: () => { for (const [id, timer] of [...timers]) if (timer.delay < 5000) { timers.delete(id); timer.callback(); } },
    // 页图等了 10 秒还没回来
    stall: () => { for (const [id, timer] of [...timers]) if (timer.delay >= 5000) { timers.delete(id); timer.callback(); } },
    // 取着的页图到了
    land: () => parts.image.onload(),
    click: (block, link) => viewer.fire('click', {target: {closest: selector => (selector.startsWith('a,button') ? link : block) || null}, clientX: 0, clientY: 0}),
  };
}

test('opening a document shows the first page, or the one named by ?page=', t => {
  const first = page(t);
  assert.equal(first.parts.image.src, URL_ + '0.jpg');
  const third = page(t, {search: '?page=3'});
  assert.equal(third.parts.image.src, URL_ + '2.jpg');
  assert.equal(third.parts.current.textContent, '3');
  assert.equal(api.mount(null), null);
});

test('clicking a passage turns the source page to the page that passage is on and marks the page position', t => {
  const site = page(t, {store: {'doc-pages': {collapsed: true}}});
  assert.equal(site.root.classList.contains('is-collapsed'), true);
  assert.equal(site.toggle.getAttribute('aria-pressed'), 'false');
  site.land();   // 第一页的页图到了；没到之前翻页要等它（页图一次只取一张）
  site.click(site.blocks[1], null);
  assert.equal(site.parts.image.src, URL_ + '2.jpg');
  assert.equal(site.parts.current.textContent, '3');
  assert.equal(site.parts.box.hidden, false);
  assert.equal(site.parts.box.classList.contains('is-table'), true);
  assert.equal(site.parts.box.style.top, '20%');
  // 正文里点到的这段闪一下，一会儿自己灭
  assert.equal(site.blocks[1].classList.contains('doc-pg-hit'), true);
  site.land();
  site.click(site.blocks[2], null);
  assert.equal(site.parts.image.src, URL_ + '3.jpg');
  assert.equal(site.blocks[1].classList.contains('doc-pg-hit'), false);
  assert.equal(site.blocks[2].classList.contains('doc-pg-hit'), true);
  site.lapse();
  assert.equal(site.blocks[2].classList.contains('doc-pg-hit'), false);
  // 原文栏收起时点正文：自动展开
  assert.equal(site.root.classList.contains('is-collapsed'), false);
  assert.equal(site.store['doc-pages'].collapsed, false);
  // 链接、按钮上的点击不翻页
  site.click(site.blocks[0], {});
  assert.equal(site.parts.image.src, URL_ + '3.jpg');
  // 点完这一下先不跟随：同一次操作里带的滚动不该把刚翻到的页又翻回去
  //（点在第一段上 → 第 1 页；滚动时看的那一行在第三段 → 第 4 页）
  const scrolled = page(t, {at: (x, y, texts) => (y === 0 ? texts[0] : texts[2])});
  assert.equal(scrolled.parts.image.src, URL_ + '3.jpg');
  scrolled.click(scrolled.blocks[0], null);
  // 第一页还在取：点到的这一页先等着，它回来就取
  assert.equal(scrolled.parts.image.src, URL_ + '3.jpg');
  scrolled.land();
  assert.equal(scrolled.parts.image.src, URL_ + '0.jpg');
  scrolled.globals.scroll();
  scrolled.settle();
  scrolled.lapse();
  assert.equal(scrolled.parts.image.src, URL_ + '0.jpg');
});

test('an outstanding page lookup is shared and cannot overwrite a newer selection', async t => {
  const site = page(t);
  const [first] = site.root.querySelectorAll('.doc-pg');
  delete first.dataset.bbox;
  first.dataset.layoutBlock = '5';
  site.root.dataset.layoutRevision = 'v2';
  site.root.dataset.csrfToken = 'token';
  let finish;
  const fetch = t.mock.method(global, 'fetch', () => new Promise(resolve => { finish = resolve; }));
  assert.equal(fetch.mock.callCount(), 0);
  site.click(site.blocks[0]);
  site.click(site.blocks[0]);
  assert.equal(fetch.mock.callCount(), 1);
  const [url, options] = fetch.mock.calls[0].arguments;
  assert.equal(url, URL_ + '0/boxes/');
  assert.equal(options.method, 'POST');
  assert.deepEqual(options.headers, {'X-CSRFToken': 'token', 'X-Layout-Revision': 'v2'});
  site.click(site.blocks[1]);
  finish({ok: true, json: async () => ({revision: 'v2', boxes: {'5': [30, 40, 110, 80]}})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(site.parts.current.textContent, '3');
  assert.equal(site.parts.box.style.top, '20%');
  assert.equal(first.dataset.bbox, '30,40,110,80');
  site.click(site.blocks[0]);
  assert.equal(site.parts.box.hidden, false);
  assert.equal(site.parts.box.style.top, '4%');
  assert.equal(fetch.mock.callCount(), 1);
});

test('collapsing, expanding and follow are remembered for the next document', t => {
  const site = page(t);
  assert.deepEqual(site.store['doc-pages'], undefined);
  site.hide.fire('click');
  assert.deepEqual(site.store['doc-pages'], {collapsed: true, follow: true});
  site.toggle.fire('click');
  assert.deepEqual(site.store['doc-pages'], {collapsed: false, follow: true});
  site.parts.follow.fire('click');
  assert.deepEqual(site.store['doc-pages'], {collapsed: false, follow: false});
  const next = page(t, {store: {'doc-pages': {collapsed: true, follow: false}}});
  assert.equal(next.root.classList.contains('is-collapsed'), true);
  assert.equal(next.parts.follow.getAttribute('aria-pressed'), 'false');
  // 原文栏里：按钮和左右方向键翻页
  site.land();
  site.parts.next.fire('click');
  assert.equal(site.parts.image.src, URL_ + '1.jpg');
  site.land();
  site.parts.scroll.fire('keydown', {key: 'ArrowRight'});
  assert.equal(site.parts.image.src, URL_ + '2.jpg');
  site.land();
  site.parts.scroll.fire('keydown', {key: 'ArrowLeft'});
  assert.equal(site.parts.image.src, URL_ + '1.jpg');
});

test('while scrolling the text, the source page follows the line being read', t => {
  let reads = 0;
  const scrolling = texts => (reads++ === 0 ? texts[2] : texts[0]);
  // 页面带着滚动位置打开：直接对到正在看的那一页，不标框
  const site = page(t, {top: -600, at: (x, y, texts) => scrolling(texts)});
  // 打开就直接取正在看的那一页，不先取一张用不上的第一页
  assert.equal(site.parts.image.src, URL_ + '3.jpg');
  assert.equal(site.parts.box.hidden, true);
  site.land();
  // 往上滚：回到第一页所在的段落
  site.globals.scroll();
  site.settle();
  assert.equal(site.parts.image.src, URL_ + '0.jpg');
  // 不跟随时滚动不翻页
  const manual = page(t, {top: -600, at: (x, y, texts) => scrolling(texts), store: {'doc-pages': {follow: false}}});
  assert.equal(manual.parts.image.src, URL_ + '0.jpg');
  manual.globals.scroll();
  manual.settle();
  assert.equal(manual.parts.image.src, URL_ + '0.jpg');
  // 手机上原文栏贴在屏幕上方：看的是屏幕偏下的那一行
  const phone = page(t, {top: -600, innerWidth: 390, innerHeight: 800,
    at: (x, y, texts) => (y === 560 ? texts[2] : null)});
  assert.equal(phone.parts.image.src, URL_ + '3.jpg');
});

test('the document page wires the pane to the script, with the mount prefix and English strings', () => {
  assert.match(template, /data-doc-pages data-page-url="\{\{ APP_BASE_PATH \}\}\/kb\/doc\/\{\{ doc\.id \}\}\/page\/" data-page-count="\{\{ page_count \}\}"/);
  for (const name of ['data-page-image', 'data-page-box', 'data-page-note', 'data-page-scroll', 'data-page-current',
    'data-page-prev', 'data-page-next', 'data-page-follow', 'data-doc-pages-hide', 'data-doc-pages-toggle']) {
    assert.ok(template.includes(name + ' ') || template.includes(name + '>'), name);
  }
  for (const name of ['data-page-image', 'data-page-box', 'data-page-note', 'data-page-scroll', 'data-page-current',
    'data-page-prev', 'data-page-next', 'data-page-follow', 'data-doc-pages-hide', 'data-doc-pages-toggle', 'data-doc-pages']) {
    assert.ok(script.includes('[' + name + ']'), name);
  }
  assert.match(template, /<script src="\{% static 'js\/doc_pages\.js' %\}\?v=[\w-]+" defer><\/script>/);
  for (const text of ['原文页', '跟随', '收起', '收起原文页', '正在打开原文页…', '上一页', '下一页',
    '原文页没有打开（文件已删除或渲染失败）', '显示或收起右侧的原文页', '滚动正文时，原文页跟着翻到正在看的那一页',
    '原文页，可用左右方向键翻页']) {
    assert.ok(script.includes(text) || template.includes(text), text);
    assert.ok(messages[text], text);
  }
  assert.ok(script.includes("alt = '原文第 ' + (page + 1) + ' 页'"));
  assert.ok(patterns.some(rule => rule.source === '原文第 {page} 页'));
});
