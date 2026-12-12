/* EnGenie 壳层交互（kb/_base.html 加载）：
   主题切换 · 侧栏收起为图标栏 · 账号菜单 · 提示气泡 · 命令面板（Ctrl/⌘ K）· 键盘快捷键。
   嵌入式助手页（iframe）里只把 Ctrl/⌘ K 转发给父页面。
   对外：window.fosToggleTheme(origin) · window.fosCommand.open(query) / close() · window.fosShortcuts() */
(() => {
  'use strict';
  const html = document.documentElement, body = document.body, base = window.APP_BASE || '';
  const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const t = s => window.FOSI18n?.t(s) || s;
  const en = () => html.dataset.language === 'en';
  const reduce = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  const wide = () => matchMedia('(min-width: 1081px)').matches;
  const mac = /mac|iphone|ipad|ipod/i.test(navigator.userAgentData?.platform || navigator.platform || '');
  const modKey = mac ? '⌘' : 'Ctrl';
  const typing = el => !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  const save = (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* 隐私模式 */ } };
  const load = k => { try { return localStorage.getItem(k); } catch (e) { return null; } };
  const url = path => base + path;
  const svgUse = name => {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    svg.setAttribute('class', 'ic'); svg.setAttribute('aria-hidden', 'true');
    use.setAttribute('href', '#i-' + name); svg.appendChild(use);
    return svg;
  };

  if (body.classList.contains('rag-chat-embedded')) {
    addEventListener('keydown', e => {
      if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'k' && window.parent !== window) {
        e.preventDefault();
        window.parent.postMessage({type: 'rag-chat:palette'}, location.origin);
      }
    });
    return;
  }

  $$('[data-kbd-mod]').forEach(k => { k.textContent = modKey + (mac ? '' : ' ') + k.dataset.kbdMod; });

  const sidebar = $('#sidebar'), drawerButton = $('#navToggle'), closeDrawer = $('#drawerClose');
  const narrow = matchMedia('(max-width:1080px)');
  const background = new Set();
  function setDrawer(open, returnFocus = true) {
    if (!sidebar) return;
    const wasOpen = body.classList.contains('nav-open');
    open = narrow.matches && open;
    sidebar.inert = narrow.matches && !open;
    body.classList.toggle('nav-open', open);
    $('#navScrim').hidden = !open;
    drawerButton.setAttribute('aria-expanded', String(open));
    if (open) {
      sidebar.setAttribute('role', 'dialog');
      sidebar.setAttribute('aria-modal', 'true');
      closeDrawer.focus();
      for (const el of $$('.fos-container,.fos-topbar,#ragAssistant,.skip-content')) {
        if (!el.inert) { el.inert = true; background.add(el); }
      }
    } else {
      sidebar.removeAttribute('role');
      sidebar.removeAttribute('aria-modal');
      for (const el of background) el.inert = false;
      background.clear();
      if (wasOpen && narrow.matches && returnFocus) drawerButton.focus();
    }
  }
  drawerButton?.addEventListener('click', () => setDrawer(true));
  closeDrawer?.addEventListener('click', () => setDrawer(false));
  $('#navScrim')?.addEventListener('click', () => setDrawer(false));
  sidebar?.addEventListener('click', e => { if (e.target.closest('.nav-item')) setDrawer(false); });
  document.addEventListener('keydown', e => {
    if (!body.classList.contains('nav-open') || $('dialog[open]') || $('#userMenuBtn')?.getAttribute('aria-expanded') === 'true') return;
    if (e.key === 'Escape') { e.preventDefault(); setDrawer(false); }
    if (e.key === 'Tab') {
      const nodes = $$('a[href],button:not(:disabled)', sidebar).filter(el => el.getClientRects().length);
      const edge = e.shiftKey ? nodes[0] : nodes.at(-1);
      if (document.activeElement === edge) { e.preventDefault(); (e.shiftKey ? nodes.at(-1) : nodes[0]).focus(); }
    }
  });
  narrow.addEventListener('change', () => setDrawer(false, false));
  window.fosCloseDrawer = () => setDrawer(false);
  setDrawer(false, false);

  /* ── 侧栏收起为图标栏（仅宽屏；窄屏是抽屉） ── */
  const collapse = $('#sideCollapse');
  function syncRail() {
    if (!collapse) return;
    const on = html.classList.contains('side-rail'), label = on ? '展开侧栏' : '收起侧栏';
    collapse.setAttribute('aria-pressed', String(on));
    collapse.setAttribute('aria-label', label);
    collapse.dataset.tip = label;
  }
  function toggleRail() {
    if (!wide()) return;
    hideTip();
    const run = () => {
      html.classList.toggle('side-rail');
      save('fos-side', html.classList.contains('side-rail') ? 'rail' : 'full');
      syncRail();
    };
    if (document.startViewTransition && !reduce()) document.startViewTransition(run); else run();
  }
  collapse?.addEventListener('click', toggleRail);
  syncRail();

  /* ── 提示气泡：带 data-tip 的图标按钮；图标栏模式下的导航项显示其名称 ── */
  const TIP_TARGET = '[data-tip],.fos-sidebar :is(.nav-item,.side-search,.side-user)';
  let tip = null, tipFor = null, tipTimer = 0, tipHiddenAt = 0;
  function tipText(el) {
    if (el.dataset.tip) return t(el.dataset.tip);
    if (!(html.classList.contains('side-rail') && wide())) return '';
    const label = el.querySelector('.side-who b') || el.querySelector(':scope > span:not(.side-ava,.side-logo)');
    return (label?.textContent || el.getAttribute('aria-label') || '').trim();
  }
  function shortcutLabel(el) {
    const spec = el.getAttribute('aria-keyshortcuts') || '';
    const m = spec.match(/(?:Control|Meta)\+(\w)/);
    if (m) return modKey + (mac ? '' : ' ') + m[1];
    return spec.length === 1 ? spec : '';
  }
  function showTip(el) {
    const text = tipText(el);
    if (!text || !el.isConnected) return;
    if (!tip) {
      tip = document.createElement('div');
      tip.className = 'fos-tip';
      tip.setAttribute('aria-hidden', 'true');
      tip.setAttribute('data-i18n-ignore', '');
      if ('popover' in tip) tip.popover = 'manual';
      body.appendChild(tip);
    }
    tip.textContent = text;
    const keys = shortcutLabel(el);
    if (keys) { const k = document.createElement('kbd'); k.textContent = keys; tip.appendChild(k); }
    tip.style.left = '0px'; tip.style.top = '0px';
    if (tip.popover) { try { tip.showPopover(); } catch (e) { /* 已显示 */ } } else tip.hidden = false;
    const r = el.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight;
    let x, y;
    if (el.closest('.fos-sidebar')) { x = r.right + 10; y = r.top + r.height / 2 - h / 2; }
    else { x = r.left + r.width / 2 - w / 2; y = r.top - h - 8; if (y < 6) y = r.bottom + 8; }
    tip.style.left = Math.round(Math.max(6, Math.min(x, innerWidth - w - 6))) + 'px';
    tip.style.top = Math.round(Math.max(6, Math.min(y, innerHeight - h - 6))) + 'px';
    tipFor = el;
  }
  function hideTip() {
    clearTimeout(tipTimer);
    if (!tip || !tipFor) return;
    tipFor = null; tipHiddenAt = Date.now();
    if (tip.popover) { try { tip.hidePopover(); } catch (e) { /* 已隐藏 */ } } else tip.hidden = true;
  }
  document.addEventListener('pointerover', e => {
    if (e.pointerType && e.pointerType !== 'mouse') return;
    const el = e.target.closest?.(TIP_TARGET);
    if (el === tipFor) return;
    hideTip();
    if (!el || el.matches('[aria-expanded="true"]')) return;
    tipTimer = setTimeout(() => showTip(el), Date.now() - tipHiddenAt < 400 ? 0 : 420);
  });
  document.addEventListener('pointerout', e => {
    const el = e.target.closest?.(TIP_TARGET);
    if (el && !el.contains(e.relatedTarget)) hideTip();
  });
  document.addEventListener('focusin', e => {
    const el = e.target.closest?.(TIP_TARGET);
    if (el && el.matches(':focus-visible')) showTip(el);
  });
  document.addEventListener('focusout', hideTip);
  document.addEventListener('pointerdown', hideTip, true);
  addEventListener('scroll', hideTip, {capture: true, passive: true});

  /* ── 账号菜单（popover）：方向键 / Home / End 在菜单项间移动 ── */
  const menu = $('#userMenu'), menuBtn = $('#userMenuBtn');
  if (menu && menuBtn && typeof menu.showPopover === 'function') {
    const group = menu.querySelector('[focusgroup]');
    const items = () => $$(':scope > a, :scope > button', group).filter(el => !el.hidden && !el.disabled);
    let viaKeyboard = false;
    if (!('focusgroup' in HTMLElement.prototype)) {
      group.setAttribute('role', 'menu');
      items().forEach(el => el.setAttribute('role', 'menuitem'));
      $$('hr', group).forEach(el => el.setAttribute('role', 'separator'));
      group.addEventListener('keydown', e => {
        const list = items(), i = list.indexOf(document.activeElement);
        const n = {ArrowDown: (i + 1) % list.length, ArrowUp: (i - 1 + list.length) % list.length, Home: 0, End: list.length - 1}[e.key];
        if (n === undefined) { if (e.key === 'Tab') menu.hidePopover(); return; }
        e.preventDefault();
        list[n].focus();
      });
    }
    menuBtn.addEventListener('pointerdown', () => { viaKeyboard = false; });
    menuBtn.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') viaKeyboard = true;
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      e.preventDefault();
      viaKeyboard = true;
      if (!menu.matches(':popover-open')) menu.showPopover();
      else items().at(e.key === 'ArrowUp' ? -1 : 0)?.focus();
    });
    const anchored = CSS.supports('position-area: block-end');
    menu.addEventListener('toggle', e => {
      const open = e.newState === 'open';
      menuBtn.setAttribute('aria-expanded', String(open));
      if (!open) return;
      hideTip();
      if (!anchored) {
        const r = menuBtn.getBoundingClientRect(), w = menu.offsetWidth, h = menu.offsetHeight;
        let y = r.top - h - 8;
        if (y < 8) y = Math.min(r.bottom + 8, innerHeight - h - 8);
        menu.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + 'px';
        menu.style.top = Math.max(8, y) + 'px';
      }
      if (viaKeyboard) items()[0]?.focus();
      viaKeyboard = false;
    });
    menu.addEventListener('click', e => { if (e.target.closest('a,button')) menu.hidePopover(); });
  }

  if (menu && menuBtn && typeof menu.showPopover !== 'function') {
    menu.hidden = true;
    const toggle = open => { menu.hidden = !open; menuBtn.setAttribute('aria-expanded', String(open)); };
    menuBtn.addEventListener('click', () => toggle(menu.hidden));
    document.addEventListener('click', e => { if (!menuBtn.contains(e.target)) toggle(false); });
    document.addEventListener('keydown', e => { if (!menu.hidden && e.key === 'Escape') { toggle(false); menuBtn.focus(); } });
  }

  /* ── 快捷键速查 ── */
  const SHORTCUTS = [
    ['打开命令面板', [[modKey, 'K'], ['/']]],
    ['打开 / 收起 EnGenie', [[modKey, 'J']]],
    ['收起或展开侧栏', [['[']]],
    ['显示快捷键', [['?']]],
    ['前往首页', [['G', 'H']], true],
    ['前往知识库中心', [['G', 'K']], true],
    ['前往自主数据引擎', [['G', 'F']], true],
    ['前往综合搜索', [['G', 'S']], true],
    ['前往知识图谱', [['G', 'G']], true],
    ...($('[data-nav-dashboard]') ? [['前往运行概览', [['G', 'D']], true]] : []),
  ];
  function showShortcuts() {
    let d = $('#kbdDialog');
    if (!d) {
      d = document.createElement('dialog');
      d.id = 'kbdDialog';
      d.className = 'fos-dialog kbd-dialog';
      d.setAttribute('aria-labelledby', 'kbdDialogTitle');
      const form = document.createElement('form'), title = document.createElement('div'), list = document.createElement('dl');
      form.method = 'dialog';
      title.className = 'dialog-title'; title.id = 'kbdDialogTitle'; title.textContent = '键盘快捷键';
      list.className = 'kbd-list';
      SHORTCUTS.forEach(([label, combos, sequence]) => {
        const dt = document.createElement('dt'), dd = document.createElement('dd');
        dt.textContent = label;
        combos.forEach((keys, i) => {
          if (i) { const or = document.createElement('span'); or.textContent = '或'; dd.appendChild(or); }
          keys.forEach((key, j) => {
            if (j && sequence) { const then = document.createElement('span'); then.textContent = '然后'; dd.appendChild(then); }
            const k = document.createElement('kbd'); k.textContent = key; dd.appendChild(k);
          });
        });
        list.append(dt, dd);
      });
      const row = document.createElement('div'), ok = document.createElement('button');
      row.className = 'dialog-actions';
      ok.className = 'btn primary'; ok.value = 'close'; ok.textContent = '知道了';
      row.appendChild(ok);
      form.append(title, list, row);
      d.appendChild(form);
      d.addEventListener('click', e => { if (e.target === d) d.close(); });
      body.appendChild(d);
    }
    if (!d.open) d.showModal();
  }
  window.fosShortcuts = showShortcuts;
  document.addEventListener('click', e => { if (e.target.closest('[data-shortcuts-open]')) showShortcuts(); });

  /* ── 命令面板 ── */
  const assistant = opts => {
    if (window.fosAssistant) window.fosAssistant.open(opts);
    else $('[data-rag-chat-open]')?.click();
  };
  const go = href => { location.href = href; };
  const PAGE_KEYS = {
    '/': 'home dashboard shouye', '/kb/manage/': 'knowledge base library kb upload 资料 上传 文档',
    '/kb/feeds/': 'data engine feeds collect automation 采集 自动', '/kb/search/': 'search find assets 检索 图纸',
    '/kb/graph/': 'knowledge graph relation 关系', '/dashboard/': 'dashboard logs activity 日志 统计',
    '/feedback/': 'feedback suggestions feature requests 反馈 建议 需求',
    '/accounts/users/': 'users departments 部门 账号', '/kb/settings/': 'site settings config 配置 模型',
    '/kb/eval/': 'evaluation eval 评估', '/admin/': 'django admin 后台',
  };
  const ACTIONS = [
    {id: 'a:ask', label: '向 EnGenie 提问', hint: '打开助手，基于知识库回答', icon: 'sparkles', tone: 'indigo', keys: 'ai ask chat assistant 问答 助手', kbd: [modKey, 'J'], run: () => assistant(), quick: true},
    {id: 'a:new-chat', label: '新建对话', hint: '清空上下文，重新开始', icon: 'message-square-text', tone: 'indigo', keys: 'new chat conversation 会话', run: () => assistant({fresh: true}), quick: true},
    {id: 'a:new-kb', label: '新建知识库', icon: 'folder-plus', tone: 'blue', keys: 'create new knowledge base library', run: () => { const b = $('#openKbCreate'); if (b) b.click(); else go(url('/kb/manage/#new')); }, quick: true},
    {id: 'a:feed', label: '新建自动采集', hint: '用对话描述要采集的数据源', icon: 'workflow', tone: 'teal', keys: 'feed collect connector builder automation 采集 数据源', href: url('/kb/feeds/builder/')},
    {id: 'a:theme', label: '切换亮暗主题', icon: 'moon', tone: 'slate', keys: 'theme dark light mode 暗色 亮色', run: () => window.fosToggleTheme($('#themeBtn')), quick: true},
    {id: 'a:lang', label: '切换界面语言', hint: '中文 / English', icon: 'languages', tone: 'slate', keys: 'language english chinese 中文 英文', run: () => $('[data-language-toggle]')?.click()},
    {id: 'a:rail', label: '收起或展开侧栏', icon: 'panel-left-close', tone: 'slate', keys: 'sidebar collapse expand rail', kbd: ['['], run: toggleRail, when: wide},
    {id: 'a:keys', label: '键盘快捷键', icon: 'keyboard', tone: 'slate', keys: 'keyboard shortcuts help hotkeys', kbd: ['?'], run: showShortcuts},
    {id: 'a:profile', label: '个人信息', icon: 'user', tone: 'slate', keys: 'profile account me', href: url('/accounts/profile/')},
    {id: 'a:services', label: '个人 AI 服务', icon: 'plug', tone: 'slate', keys: 'services ai api model', href: url('/accounts/services/')},
    {id: 'a:memory', label: '我的记忆', icon: 'brain', tone: 'slate', keys: 'memory agent', href: url('/accounts/memory/')},
    {id: 'a:pwd', label: '修改密码', icon: 'key-round', tone: 'slate', keys: 'password change', run: () => window.fosPasswordDialog?.(), when: () => !!window.fosPasswordDialog},
    {id: 'a:logout', label: '退出登录', icon: 'log-out', tone: 'rose', keys: 'logout sign out exit', run: () => $('#logoutForm')?.requestSubmit(), when: () => !!$('#logoutForm')},
  ];
  const norm = s => String(s || '').toLowerCase().replace(/\s+/g, ' ').trim();

  const recentKey = 'fos-cmdk-recent-' + ($('#ragAssistant')?.dataset.user || 'guest');
  let dialog = null, input = null, list = null, options = [], active = 0, data = null, loading = null, searchTimer = null, loadFailed = false, seq = 0;

  function pages() {
    return $$('#nav .nav-item').map(el => {
      const href = el.getAttribute('href'), path = href && base && href.startsWith(base + '/') ? href.slice(base.length) : href;
      return {
        id: 'p:' + (path || 'engenie'), label: el.querySelector(':scope > span')?.textContent.trim() || '',
        hint: el.closest('.nav-group')?.querySelector('.nav-label')?.textContent.trim() || '',
        iconNode: el.querySelector('.ni'), tone: el.dataset.tone, keys: PAGE_KEYS[path] || 'engenie assistant ai',
        href, run: href ? null : () => assistant(),
      };
    });
  }
  function libraries() {
    return (data?.libraries || []).map(row => ({
      id: 'kb:' + row.href, label: row.name, hint: row.hint || (row.pinned ? t('已置顶') : ''), user: true,
      icon: row.pinned ? 'pin' : 'library-big', tone: 'blue', keys: row.hint || '', href: row.href,
    }));
  }
  function conversations() {
    return (data?.conversations || []).map(row => ({
      id: 'c:' + row.thread, label: row.title, hint: [row.library, relTime(row.updated)].filter(Boolean).join(' · '), user: true,
      icon: 'history', tone: 'indigo', keys: row.library || '', run: () => assistant({thread: row.thread}),
    }));
  }
  function relTime(iso) {
    const d = new Date(iso);
    if (isNaN(d)) return '';
    const rtf = new Intl.RelativeTimeFormat(en() ? 'en' : 'zh-CN', {numeric: 'auto'}), s = (d - Date.now()) / 1000;
    for (const [unit, size] of [['minute', 60], ['hour', 3600], ['day', 86400]]) {
      const next = {minute: 3600, hour: 86400, day: 86400 * 7}[unit];
      if (Math.abs(s) < next) return rtf.format(Math.round(s / size), unit);
    }
    return d.toLocaleDateString(en() ? 'en-US' : 'zh-CN', {month: 'short', day: 'numeric'});
  }

  function score(item, q, words) {
    const label = norm(item.display), source = norm(item.label);
    if (label.startsWith(q) || source.startsWith(q)) return 100;
    const i = Math.min(...[label.indexOf(q), source.indexOf(q)].filter(n => n >= 0), 99);
    if (i < 99) return Math.max(1, 80 - i);
    const hay = norm([item.display, item.label, item.hint, item.keys].join(' '));
    if (hay.includes(q)) return 50;
    if (words.length > 1 && words.every(w => hay.includes(w))) return 40;
    if (/^[a-z0-9]+$/.test(q)) {
      let j = 0;
      for (const ch of label) if (ch === q[j] && ++j === q.length) return 20;
    }
    return 0;
  }

  async function fetchData(query = '') {
    loading?.abort();
    const controller = new AbortController();
    loading = controller;
    loadFailed = false;
    const endpoint = new URL(url('/kb/palette/'), location.origin);
    if (query) endpoint.searchParams.set('q', query);
    try {
      const response = await fetch(endpoint, {signal:controller.signal, headers:{Accept:'application/json'}, cache:'no-store'});
      if (!response.ok) throw new Error();
      const result = await response.json();
      if (loading === controller && query === input.value.trim()) data = result;
    } catch {
      if (!controller.signal.aborted) { data = null; loadFailed = true; }
    } finally {
      if (loading === controller) { loading = null; if (dialog?.open) render(true); }
    }
  }

  function build() {
    dialog = document.createElement('dialog');
    dialog.className = 'cmdk';
    dialog.setAttribute('aria-label', '命令面板');
    dialog.setAttribute('closedby', 'any');
    const search = document.createElement('div');
    search.className = 'cmdk-search';
    input = document.createElement('input');
    Object.assign(input, {type: 'text', autocomplete: 'off', spellcheck: false, enterKeyHint: 'go',
      placeholder: '搜索页面、知识库、对话，或直接向 EnGenie 提问…'});
    input.setAttribute('role', 'combobox');
    input.setAttribute('aria-label', '搜索或跳转');
    input.setAttribute('aria-expanded', 'true');
    input.setAttribute('aria-controls', 'cmdkList');
    input.setAttribute('aria-autocomplete', 'list');
    const esc = document.createElement('button');
    esc.type = 'button'; esc.className = 'cmdk-close';
    esc.setAttribute('aria-label', '关闭命令面板');
    esc.append(svgUse('x'));
    esc.addEventListener('click', close);
    search.append(svgUse('search'), input, esc);
    list = document.createElement('div');
    list.className = 'cmdk-list'; list.id = 'cmdkList';
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', t('搜索结果'));
    list.setAttribute('data-i18n-ignore', '');
    const foot = document.createElement('div');
    foot.className = 'cmdk-foot';
    foot.innerHTML = '<span><kbd>↑</kbd><kbd>↓</kbd>选择</span><span><kbd>↵</kbd>打开</span><span class="sp"></span><button type="button"><kbd>?</kbd>全部快捷键</button>';
    dialog.append(search, list, foot);
    body.appendChild(dialog);

    input.addEventListener('input', () => {
      clearTimeout(searchTimer);
      loading?.abort();
      render();
      searchTimer = setTimeout(() => fetchData(input.value.trim()), 160);
    });
    dialog.addEventListener('close', () => {
      if (dialog.open) return;
      clearTimeout(searchTimer);
      loading?.abort(); loading = null; data = null;
    });
    input.addEventListener('keydown', e => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === 'ArrowDown' || (e.ctrlKey && e.key === 'n')) { e.preventDefault(); select(active + 1); }
      else if (e.key === 'ArrowUp' || (e.ctrlKey && e.key === 'p')) { e.preventDefault(); select(active - 1); }
      else if (e.key === 'Enter') { e.preventDefault(); if (options[active]) activate(options[active].item, e); }
      else if (e.key === '?' && !input.value) { e.preventDefault(); close(); showShortcuts(); }
    });
    dialog.addEventListener('click', e => { if (e.target === dialog) close(); });
    foot.querySelector('button').addEventListener('click', () => { close(); showShortcuts(); });
  }

  function section(title, items) {
    if (!items.length) return;
    const head = document.createElement('div'), id = 'cmdk-g' + (++seq);
    head.className = 'cmdk-group'; head.id = id; head.textContent = t(title);
    const group = document.createElement('div');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-labelledby', id);
    items.forEach(item => group.appendChild(row(item)));
    list.append(head, group);
  }
  function highlight(el, text, q) {
    const i = q ? text.toLowerCase().indexOf(q) : -1;
    if (i < 0) { el.textContent = text; return; }
    const mark = document.createElement('mark');
    mark.textContent = text.slice(i, i + q.length);
    el.append(text.slice(0, i), mark, text.slice(i + q.length));
  }
  function row(item) {
    const el = document.createElement('div'), index = options.length;
    el.className = 'cmdk-item'; el.id = 'cmdk-o' + (++seq);
    el.setAttribute('role', 'option'); el.setAttribute('aria-selected', 'false');
    const ico = document.createElement('span');
    ico.className = 'cmdk-ico';
    if (item.tone) ico.dataset.tone = item.tone;
    ico.appendChild(item.iconNode ? item.iconNode.cloneNode(true) : svgUse(item.icon || 'arrow-right'));
    const label = document.createElement('span'), name = document.createElement('b');
    label.className = 'cmdk-label';
    if (item.user) name.setAttribute('translate', 'no');
    highlight(name, item.display, norm(input.value));
    label.appendChild(name);
    if (item.hint) { const s = document.createElement('small'); s.textContent = item.user ? item.hint : t(item.hint); label.appendChild(s); }
    const hint = document.createElement('span'), enter = document.createElement('span');
    hint.className = 'cmdk-hint';
    (item.kbd || []).forEach(key => { const k = document.createElement('kbd'); k.textContent = key; hint.appendChild(k); });
    enter.className = 'cmdk-enter'; enter.appendChild(svgUse('corner-down-left'));
    hint.appendChild(enter);
    el.append(ico, label, hint);
    el.addEventListener('pointermove', () => { if (active !== index) select(index, false); });
    el.addEventListener('click', e => activate(item, e));
    options.push({el, item});
    return el;
  }
  function select(i, scroll = true) {
    if (!options.length) return;
    active = (i + options.length) % options.length;
    options.forEach((o, n) => o.el.setAttribute('aria-selected', String(n === active)));
    const el = options[active].el;
    input.setAttribute('aria-activedescendant', el.id);
    if (scroll) el.scrollIntoView({block: 'nearest'});
  }

  function render(keepSelection) {
    const raw = input.value.trim(), q = norm(raw), words = q.split(' ').filter(Boolean);
    const previous = keepSelection ? options[active]?.item.id : null;
    const previousScroll = list.scrollTop;
    list.replaceChildren(); options = [];
    const prep = items => items.filter(item => !item.when || item.when()).map(item => Object.assign(item, {display: item.user ? item.label : t(item.label)}));
    const actions = prep(ACTIONS), nav = prep(pages()), libs = prep(libraries()), convs = prep(conversations());
    if (!q) {
      const all = new Map([...actions, ...nav, ...libs, ...convs].map(item => [item.id, item]));
      let recent = [];
      try { recent = JSON.parse(load(recentKey) || '[]'); } catch (e) { recent = []; }
      section('最近使用', recent.map(id => all.get(id)).filter(Boolean).slice(0, 4));
      section('快捷操作', actions.filter(a => a.quick));
      section('页面', nav);
      if (!data && loading) {
        const box = document.createElement('div');
        box.className = 'cmdk-loading';
        box.innerHTML = '<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div>';
        list.appendChild(box);
      }
      section('知识库', libs.slice(0, 6));
      section('最近对话', convs.slice(0, 5));
    } else {
      const ranked = items => items.map(item => [score(item, q, words), item]).filter(([s]) => s > 0)
        .sort((a, b) => b[0] - a[0]).slice(0, 7).map(([, item]) => item);
      section('页面', ranked(nav));
      section('知识库', ranked(libs));
      section('最近对话', ranked(convs));
      section('操作', ranked(actions));
      section('继续', [
        {id: 'q:ask', label: raw, display: (en() ? 'Ask EnGenie: ' : '向 EnGenie 提问：') + raw, user: true, hint: '在助手中提问，回答会附上原文出处',
          icon: 'sparkles', tone: 'indigo', run: () => assistant({prompt: raw}), transient: true},
        {id: 'q:search', label: raw, display: (en() ? 'Search for: ' : '综合搜索：') + raw, user: true, hint: '在手册全文与业务数据中查找',
          icon: 'search', tone: 'cyan', href: url('/kb/search/?q=' + encodeURIComponent(raw)), transient: true},
      ].map(item => Object.assign(item, {hint: t(item.hint), user: true})));
    }
    if (loadFailed) {
      const notice = document.createElement('div');
      notice.className = 'cmdk-group'; notice.setAttribute('role','status');
      notice.textContent = t('知识库和对话暂时无法载入');
      list.appendChild(notice);
      section('操作', [{id:'retry', display:t('重试'), icon:'refresh-cw', transient:true, retry:true}]);
    }
    const keep = previous ? options.findIndex(o => o.item.id === previous) : -1;
    select(keep >= 0 ? keep : 0, false);
    list.scrollTop = keep >= 0 ? previousScroll : 0;
  }

  function remember(item) {
    if (item.transient) return;
    let recent = [];
    try { recent = JSON.parse(load(recentKey) || '[]'); } catch (e) { recent = []; }
    save(recentKey, JSON.stringify([item.id, ...recent.filter(id => id !== item.id)].slice(0, 8)));
  }
  function activate(item, e) {
    if (item.retry) { fetchData(input.value.trim()); return; }
    remember(item);
    close();
    if (item.run) { item.run(); return; }
    if (!item.href) return;
    if (e && (e.metaKey || e.ctrlKey)) { window.open(item.href, '_blank', 'noopener'); return; }
    if (item.id === 'q:search') {
      const event = new CustomEvent('fos:search', {cancelable: true, detail: {query: item.label}});
      if (!document.dispatchEvent(event)) return;
    }
    go(item.href);
  }
  let deferredQuery = '';
  document.addEventListener('fos:question-result', ({detail}) => {
    if (detail.source === 'command') deferredQuery = detail.accepted ? '' : detail.text;
  });
  function open(query = deferredQuery) {
    deferredQuery = '';
    if (!$('[data-cmdk-open]')) return;
    if (!dialog) build();
    hideTip();
    if (menu && typeof menu.hidePopover === 'function') menu.hidePopover();
    window.fosCloseDrawer?.();
    input.value = query;
    fetchData(input.value.trim());
    render();
    if (!dialog.open) dialog.showModal();
    input.focus();
    input.select();
  }
  function close() { if (dialog?.open) dialog.close(); }
  document.addEventListener('fos:languagechange', () => {
    if (list) list.setAttribute('aria-label', t('搜索结果'));
    if (dialog?.open) render(true);
  });
  window.fosCommand = {open, close, toggle: () => (dialog?.open ? close() : open())};
  document.addEventListener('click', e => { if (e.target.closest('[data-cmdk-open]')) { e.preventDefault(); open(); } });
  addEventListener('message', e => { if (e.origin === location.origin && e.source === $('#ragChatFrame')?.contentWindow && e.data?.type === 'rag-chat:palette') window.fosCommand.toggle(); });

  /* ── 全局快捷键 ── */
  const GOTO = {h: '/', k: '/kb/manage/', f: '/kb/feeds/', s: '/kb/search/', g: '/kb/graph/', d: $('[data-nav-dashboard]') && '/dashboard/'};
  let pendingG = 0;
  document.addEventListener('keydown', e => {
    if (e.defaultPrevented || e.isComposing) return;
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && (key === 'k' || key === 'j')) {
      if (!$('[data-cmdk-open]')) return;
      e.preventDefault();
      if ($('dialog[open]') && !dialog?.open) return;
      if (key === 'k') window.fosCommand.toggle();
      else if (window.fosAssistant) window.fosAssistant.toggle();
      else assistant();
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey || typing(e.target) || $('dialog[open]')) return;
    if (pendingG && Date.now() - pendingG < 1200) {
      pendingG = 0;
      if (key === 'a') { e.preventDefault(); assistant(); }
      else if (GOTO[key]) { e.preventDefault(); go(url(GOTO[key])); }
      return;
    }
    pendingG = 0;
    if (key === 'g' && !e.shiftKey) pendingG = Date.now();
    else if (e.key === '/') { e.preventDefault(); open(); }
    else if (e.key === '?') { e.preventDefault(); showShortcuts(); }
    else if (e.key === '[') { e.preventDefault(); toggleRail(); }
  });

})();
