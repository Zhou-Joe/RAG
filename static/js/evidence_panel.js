/* 证据面板：chunk 级定位视图（引用芯片 / 综合搜索命中点击打开）。
 *
 * 数据 GET /kb/evidence/<chunk_id>/preview/ →
 *   {source, pages:[s,e], page_label, blocks:[{page,bbox:[x0,y0,x1,y1],kind,rows}], has_pdf, quote}
 * 页图 GET /kb/evidence/<chunk_id>/page.png?page=N（PDFium 2x 渲染）
 * bbox 是 MinerU 归一化坐标（0-1000，左上原点）→ 直接换算成百分比定位，
 * 与渲染尺寸无关；红框用圆角边框 + 半透明底色实现（跨页块可翻页）。 */
(function () {
  'use strict';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function shortPage(label) {
    // 「第 43 页」→「43页」，「第 43-45 页」→「43-45页」
    return String(label || '').replace(/[第\s页]/g, '') || '';
  }

  function setupViewport(view, page, controls, labels) {
    const bar = document.createElement('div');
    bar.className = 'ev-zoom';
    function button(name, action) {
      const el = document.createElement('button');
      el.type = 'button'; el.className = 'btn outline sm ev-' + name;
      el.addEventListener('click', action);
      bar.appendChild(el);
      return el;
    }
    const minus = button('minus', () => scaleBy(1 / 1.4));
    const plus = button('plus', () => scaleBy(1.4));
    const reset = button('fit', () => layout('fit'));
    const locate = button('locate', () => layout('focus'));
    controls.appendChild(bar);
    view.tabIndex = 0;
    let image, bounds, width = 0, mode = 'fit', drag;
    function layout(next, factor = 1) {
      if (!image?.naturalWidth || !view.clientWidth || !view.clientHeight) return;
      const w = view.clientWidth, h = view.clientHeight;
      const ratio = image.naturalWidth / image.naturalHeight;
      const fit = Math.min(w - 16, (h - 16) * ratio);
      const limit = Math.max(fit, Math.min(12000, fit * 24));
      let x = .5, y = .5, size = fit;
      if (next === 'focus' && bounds) {
        const [left, top, right, bottom] = bounds;
        x = (left + right) / 2000; y = (top + bottom) / 2000;
        size = Math.min(w * 740 / (right-left), h * 580 * ratio / (bottom-top), Math.max(fit, image.naturalWidth * 1.45));
      } else if (next === 'manual' && width) {
        x = Math.max(.5 * Math.min(w / width, 1), (view.scrollLeft + w/2 - page.offsetLeft) / width);
        y = Math.max(.5 * Math.min(h * ratio / width, 1), (view.scrollTop + h/2 - page.offsetTop) * ratio / width);
        size = width * factor;
      }
      mode = next;
      width = Math.max(fit, Math.min(size, limit));
      page.style.width = width + 'px';
      view.scrollLeft = page.offsetLeft + x * width - view.clientWidth/2;
      view.scrollTop = page.offsetTop + y * width / ratio - view.clientHeight/2;
      minus.disabled = width <= fit + 1;
      plus.disabled = width >= limit - 1;
      locate.disabled = !bounds;
      reset.disabled = false;
    }
    function scaleBy(factor) { layout('manual', factor); }
    function translate() {
      const text = labels();
      minus.textContent = '−'; plus.textContent = '+';
      minus.setAttribute('aria-label', text.minus); plus.setAttribute('aria-label', text.plus);
      reset.textContent = text.fit; locate.textContent = text.locate;
      view.setAttribute('aria-label', text.pan);
    }
    view.addEventListener('keydown', event => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const action = {'+': plus, '=': plus, '-': minus, '0': reset, 'f': locate}[event.key];
      if (action) { event.preventDefault(); action.click(); }
    });
    // Touch devices keep native scroll and pinch gestures. The scrollbar and arrow keys also pan.
    view.addEventListener('pointerdown', event => {
      if (event.pointerType !== 'mouse' || event.button !== 0 || !image || !page.contains(event.target)) return;
      drag = {id: event.pointerId, x: event.clientX + view.scrollLeft, y: event.clientY + view.scrollTop};
      view.setPointerCapture(event.pointerId);
      view.classList.toggle('is-dragging', true);
    });
    view.addEventListener('pointermove', event => {
      if (drag?.id !== event.pointerId) return;
      view.scrollLeft = drag.x - event.clientX; view.scrollTop = drag.y - event.clientY;
    });
    view.addEventListener('lostpointercapture', () => { drag = null; view.classList.toggle('is-dragging', false); });
    const resize = window.ResizeObserver && new window.ResizeObserver(() => layout(mode));
    resize?.observe(view);
    return {
      translate,
      clear() {
        image = null; bounds = null; width = 0;
        page.style.width = '100%';
        for (const el of [minus, plus, reset, locate]) el.disabled = true;
      },
      show(img, boxes) {
        image = img;
        bounds = boxes.length ? boxes.reduce((a, b) => [Math.min(a[0], b[0]), Math.min(a[1], b[1]),
          Math.max(a[2], b[2]), Math.max(a[3], b[3])]) : null;
        layout(bounds ? 'focus' : 'fit');
      },
      destroy() { resize?.disconnect(); }
    };
  }

  let pendingPreview;
  let activeDialog;
  let requestSequence = 0;
  const replacedDialogs = new WeakSet();

  window.fosEvidencePanel = async function (chunkId, opts) {
    opts = opts || {};
    chunkId = String(chunkId || '');
    if (!chunkId) return;

    const requested = Array.isArray(opts.citations) && opts.citations.find(item => item?.chunk_id === chunkId);
    const focus = requested?.source_focus;
    const isSheet = /^d\.\d{1,18}\.page$/.test(focus?.id);
    const fields = isSheet && Array.isArray(focus.fields) ? focus.fields : [];
    const selected = opts.drawingField ? fields.find(field => field.id === opts.drawingField)
      : fields.length === 1 && !fields[0].id.includes('.dimensions.') ? fields[0] : null;
    const ref = selected ? {...focus, id: selected.id} : focus;
    const base = globalThis.APP_BASE || '';
    const url = ref ? '/kb/doc/' + encodeURIComponent(requested.doc_id) + '/focus/?target=' +
      encodeURIComponent(ref.id) + '&v=' + encodeURIComponent(ref.version) + (ref.quote ? '&h=' + encodeURIComponent(ref.quote.slice(0, 160)) : '')
      : '/kb/evidence/' + encodeURIComponent(chunkId) + '/preview/';
    const sequence = ++requestSequence;
    if (pendingPreview) pendingPreview.abort();
    pendingPreview = new AbortController();
    let data;
    try {
      const r = await fetch(base + url, {signal: pendingPreview.signal, cache: 'no-store'});
      if (!r.ok) throw new Error('HTTP ' + r.status);
      data = await r.json();
      if (sequence !== requestSequence) return;
    } catch (e) {
      if (e.name === 'AbortError' || sequence !== requestSequence) return;
      const message = window.FOSI18n?.language === 'zh-hans'
        ? '原文已更新或暂时无法访问，请重新查询。' : 'The source changed or is unavailable. Run the query again.';
      if (window.fosToast) fosToast(message, 'err');
      return;
    }
    if (!data.ok) {
      if (window.fosToast) fosToast('该片段暂无定位数据（旧版入库文档，重新入库后可用）', 'warn');
      return;
    }

    if (activeDialog) { replacedDialogs.add(activeDialog); activeDialog.close(); }
    const pages = data.pages || [0, 0];
    const sourcePages = data.source_pages && data.source_pages.length ? data.source_pages : [pages[0]];
    const multi = sourcePages.length > 1;
    let cur = sourcePages.includes(data.initial_page) ? data.initial_page : sourcePages[0];
    let zoomed = false;
    const alternatives = [], seen = new Set();
    const candidates = Array.isArray(opts.citations) && opts.citations.length ? opts.citations
      : Array.isArray(opts.chunks) ? opts.chunks : [];
    for (const item of candidates) {
      if (!item || typeof item.chunk_id !== 'string' || !item.chunk_id || seen.has(item.chunk_id)) continue;
      seen.add(item.chunk_id); alternatives.push(item);
    }
    if (!seen.has(chunkId)) alternatives.unshift({chunk_id: chunkId, source: data.source, page: data.page_label});
    const position = alternatives.findIndex(item => item.chunk_id === chunkId);
    const navigationOptions = {...opts, citations: alternatives, drawingField: undefined};
    const labels = () => window.FOSI18n?.language === 'zh-hans'
      ? {prev: '上一条引用', next: '下一条引用', citation: '引用', choose: '选择引用', page: '页码',
         sheet: '整张图纸', locateField: '图页内定位',
         pages: '引用内页码', unknown: '页码未知', plus: '放大', minus: '缩小', fit: '查看整页', locate: '回到红框',
         pan: '原文，方向键移动，+ 和 − 缩放，0 查看整页', original: '打开原文', close: '关闭',
         estimated: 'AI 估计区域，请核对原图', region: '原文定位', row: '原表行定位', full: '无可靠位置，显示原页',
         verify: 'AI 提取', excerpt: '原文片段', reviewed: '已复核', unavailable: '此页无法预览，请打开原文。'}
      : {prev: 'Previous Citation', next: 'Next Citation', citation: 'Citation', choose: 'Choose Citation', page: 'Page',
         sheet: 'Full sheet', locateField: 'Locate on sheet',
         pages: 'Page Within Citation', unknown: 'Page Unknown', plus: 'Zoom in', minus: 'Zoom out', fit: 'Fit page', locate: 'Show highlight',
         pan: 'Original page. Arrow keys to pan, + and − to zoom, 0 to fit.', original: 'Open original', close: 'Close',
         estimated: 'AI-estimated area · Check the original', region: 'Source region', row: 'Table row', full: 'Page only · No reliable location',
         verify: 'AI extraction', excerpt: 'Source excerpt', reviewed: 'Reviewed', unavailable: 'Preview unavailable. Open the original.'};

    const dlg = document.createElement('dialog');
    dlg.className = 'fos-dialog ev-dialog' + (opts.chat ? ' ev-chat' : '');
    dlg.setAttribute('aria-label', data.source);
    const layout = opts.chat && document.querySelector?.('.qa-layout');
    const wide = layout && window.matchMedia('(min-width: 900px)');
    const docked = wide?.matches;
    activeDialog = dlg;

    const head = document.createElement('div');
    head.className = 'ev-head';
    head.innerHTML =
      '<div class="ev-title">' + esc(data.source) +
      ' <span class="ev-page-tag">' + esc(shortPage(data.page_label)) + '</span></div>';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button'; closeBtn.className = 'btn outline sm'; closeBtn.textContent = '关闭';
    head.appendChild(closeBtn);

    const toolbar = document.createElement('div');
    toolbar.className = 'ev-toolbar';
    const prev = document.createElement('button');
    prev.type = 'button'; prev.className = 'btn outline sm ev-prev-citation';
    const pageIdx = document.createElement('span'); pageIdx.className = 'ev-page-idx';
    const next = document.createElement('button');
    next.type = 'button'; next.className = 'btn outline sm ev-next-citation';
    const zoom = document.createElement('button');
    zoom.type = 'button'; zoom.className = 'btn outline sm'; zoom.textContent = '放大';
    const docLink = document.createElement('a');
    docLink.className = 'btn outline sm'; docLink.target = '_blank'; docLink.rel = 'noopener';
    docLink.href = (globalThis.APP_BASE||'')+'/kb/doc/' + encodeURIComponent(data.doc_id) + '/html/';
    docLink.textContent = '整篇文档';
    if (data.original_url) docLink.href = data.original_url;
    if (isSheet && alternatives.length === 1) toolbar.append(pageIdx);
    else toolbar.append(prev, pageIdx, next);
    if (!opts.chat) toolbar.append(zoom, docLink);
    else head.append(docLink, closeBtn);
    let select, pageSelect, fieldSelect;
    if (alternatives.length > 1) {
      select = document.createElement('select'); select.className = 'ev-citation-select';
      alternatives.forEach(function (item) {
        const option = document.createElement('option');
        option.value = item.chunk_id;
        option.selected = item.chunk_id === chunkId;
        select.appendChild(option);
      });
      select.addEventListener('change', function () { window.fosEvidencePanel(select.value, navigationOptions); });
      toolbar.prepend(select);
    }
    if (fields.length) {
      fieldSelect = document.createElement('select');
      fieldSelect.className = 'ev-drawing-select';
      for (const field of [focus, ...fields]) {
        const option = document.createElement('option');
        option.value = field.id;
        option.selected = field.id === ref.id;
        fieldSelect.appendChild(option);
      }
      fieldSelect.addEventListener('change', () => {
        const drawingField = fieldSelect.value;
        fieldSelect.value = ref.id; // Keep the displayed target if navigation fails.
        window.fosEvidencePanel(chunkId, {...navigationOptions, drawingField});
      });
      toolbar.appendChild(fieldSelect);
    }
    if (multi) {
      pageSelect = document.createElement('select'); pageSelect.className = 'ev-citation-page-select';
      for (const pageNumber of sourcePages) {
        const option = document.createElement('option'); option.value = String(pageNumber);
        option.selected = pageNumber === cur; pageSelect.appendChild(option);
      }
      pageSelect.addEventListener('change', function () {
        const requested = Number(pageSelect.value);
        if (sourcePages.includes(requested)) { cur = requested; renderPage(); }
      });
      toolbar.appendChild(pageSelect);
    }
    for (const control of [prev, pageIdx, next, select, pageSelect, fieldSelect].filter(Boolean)) control.setAttribute('translate', 'no');
    const precision = document.createElement('span');
    precision.textContent = '红圈为解析区域定位，非精确单元格';
    precision.className = 'ev-precision';
    if (!opts.chat) toolbar.appendChild(precision);

    // 表格行号提示（溯源给出该 chunk 覆盖的行区间时）
    const rowsInfo = (data.blocks || []).map(function (b) {
      return b.kind === 'table' && b.rows ? b : null;
    }).filter(Boolean)[0];
    if (rowsInfo && rowsInfo.rows) {
      const r0 = rowsInfo.rows[0], r1 = rowsInfo.rows[1];
      const tag = document.createElement('span');
      tag.className = 'ev-rows-tag';
      tag.textContent = r0 === r1 ? ('原表第 ' + r0 + ' 行') : ('原表第 ' + r0 + '-' + r1 + ' 行');
      toolbar.appendChild(tag);
    }

    const view = document.createElement('div');
    view.className = 'ev-view';
    const page = document.createElement('div');
    page.className = 'ev-page';
    view.appendChild(page);

    const tools = document.createElement('div');
    tools.className = 'ev-tools';
    if (opts.chat) tools.appendChild(precision);
    const viewport = opts.chat && setupViewport(view, page, tools, labels);
    const quote = document.createElement('div');
    quote.className = 'ev-quote';
    quote.innerHTML = '<div class="ev-quote-label">命中片段原文</div>' +
      '<div class="ev-quote-text">' + esc(data.quote || '（片段原文不可用）') + '</div>';

    const body = document.createElement('div');
    body.className = 'ev-body';
    body.appendChild(toolbar);
    if (opts.chat) body.appendChild(tools);
    body.append(view, quote);
    dlg.append(head, body);
    (docked ? layout : document.body).appendChild(dlg);
    function closeOnEscape(event) {
      if (event.key === 'Escape' && !event.defaultPrevented && activeDialog === dlg) dlg.close();
    }
    function resized() { dlg.close(); }
    wide?.addEventListener('change', resized);
    if (docked) document.addEventListener('keydown', closeOnEscape);
    closeBtn.addEventListener('click', function () { dlg.close(); });
    dlg.addEventListener('close', function () {
      document.removeEventListener('fos:languagechange', updateNavigation);
      document.removeEventListener('keydown', closeOnEscape);
      wide?.removeEventListener('change', resized);
      if (viewport) viewport.destroy();
      if (!replacedDialogs.delete(dlg)) {
        requestSequence++;
        if (pendingPreview) pendingPreview.abort();
      }
      if (activeDialog === dlg) activeDialog = null;
      dlg.remove();
    });
    dlg.addEventListener('click', function (e) { if (e.target === dlg) dlg.close(); });

    function updateNavigation() {
      const text = labels();
      prev.textContent = '‹ ' + text.prev; prev.setAttribute('aria-label', text.prev);
      next.textContent = text.next + ' ›'; next.setAttribute('aria-label', text.next);
      if (opts.chat) {
        closeBtn.textContent = text.close;
        docLink.textContent = text.original;
        const marked = data.blocks?.some(b => b.page === cur && validBox(b.bbox));
        const precisionName = isSheet && !selected ? text.sheet : !marked ? text.full : text[data.location_precision] || text.region;
        precision.textContent = data.has_pdf || data.image_url ? precisionName : text.original;
        precision.classList.toggle('ev-estimated', marked && data.location_precision === 'estimated');
        viewport.translate();
        const label = typeof data.reviewed === 'boolean' ? (data.reviewed ? text.reviewed : text.verify) : text.excerpt;
        quote.innerHTML = '<div class="ev-quote-label">' + esc(label) + '</div><div class="ev-quote-text">' + esc(data.quote) + '</div>';
        quote.hidden = !data.quote;
        if (ref && data.has_pdf && multi) docLink.href = base + '/kb/doc/' + encodeURIComponent(data.doc_id) + '/html/?page=' + (cur+1);
      }
      const pageName = data.has_pdf || data.image_url ? text.page + ' ' + (cur + 1) : (data.page_label || text.unknown);
      if (opts.chat) {
        const tag = head.querySelector('.ev-page-tag');
        if (tag) tag.textContent = pageName;
      }
      const reference = alternatives[position].citation_number;
      pageIdx.textContent = text.citation + ' ' + (position + 1) + ' / ' + alternatives.length
        + (Number.isSafeInteger(reference) && reference > 0 ? ' · [' + reference + ']' : '') + ' · ' + pageName;
      prev.disabled = position === 0; next.disabled = position === alternatives.length - 1;
      if (select) {
        select.setAttribute('aria-label', text.choose);
        for (const [index, option] of Array.from(select.children).entries()) {
          const item = alternatives[index], number = Number.isSafeInteger(item.citation_number) && item.citation_number > 0
            ? '[' + item.citation_number + '] ' : '';
          option.textContent = (opts.chat && number ? '' : text.citation + ' ' + (index + 1) + ' · ') + number
            + (item.source || data.source) + ' · ' + (item.source_focus ? 'P' : '') + (item.page || text.unknown);
        }
      }
      if (fieldSelect) {
        fieldSelect.setAttribute('aria-label', text.locateField);
        fieldSelect.children[0].textContent = text.sheet + ' · ' + text.locateField + ' (' + fields.length + ')';
        fields.forEach((field, index) => {
          const name = window.EnGenieChatCitations?.fieldName(field, window.FOSI18n?.language) || field.label;
          fieldSelect.children[index+1].textContent = [name, field.value].filter(Boolean).join(' · ');
        });
      }
      if (pageSelect) {
        pageSelect.setAttribute('aria-label', text.pages);
        for (const option of pageSelect.children) option.textContent = text.page + ' ' + (Number(option.value) + 1);
      }
    }
    document.addEventListener('fos:languagechange', updateNavigation);

    function validBox(b) {
      return Array.isArray(b) && b.length === 4 && b.every(v => Number.isFinite(v) && v >= 0 && v <= 1000)
        && b[2] > b[0] && b[3] > b[1];
    }

    function renderPage() {
      updateNavigation();
      if (viewport) viewport.clear();
      page.innerHTML = '';
      const renderedPage = cur;
      if (!data.has_pdf && !data.image_url) {
        if (opts.chat) { page.innerHTML = '<div class="ev-noimg">' + esc(labels().unavailable) + '</div>'; return; }
        page.innerHTML = '<div class="ev-noimg">原文 PDF 不可用（非 PDF 文档或原文件已删除）。' +
          '下方为该片段的嵌入文本与定位页码，可点「整篇文档」查看全文。</div>';
        return;
      }
      const img = document.createElement('img');
      img.className = 'ev-img';
      img.alt = data.source + ' · ' + labels().page + ' ' + (cur + 1);
      img.draggable = false;
      const boxes = [];
      const spin = document.createElement('span');
      spin.className = 'spinner ev-spin';
      page.append(spin, img);
      img.addEventListener('load', function () {
        spin.remove();
        if (viewport && img.isConnected && cur === renderedPage) viewport.show(img, boxes);
      });
      img.addEventListener('error', function () {
        if (cur !== renderedPage || !img.isConnected) return;
        spin.remove();
        img.remove();
        if (opts.chat) { page.innerHTML = '<div class="ev-noimg">' + esc(labels().unavailable) + '</div>'; return; }
        page.innerHTML = '<div class="ev-noimg">原页渲染失败（服务端 PDF 渲染组件不可用或文件损坏），' +
          '可点「整篇文档」查看全文。</div>';
      });
      // bbox 红圈：当前页上的块（0-1000 归一化 → 百分比）
      (data.blocks || []).forEach(function (b) {
        if (b.page !== cur || !validBox(b.bbox)) return;
        boxes.push(b.bbox);
        const box = document.createElement('div');
        box.className = 'ev-box' + (b.kind === 'table' ? ' is-table' : '');
        box.style.left = (b.bbox[0] / 10) + '%';
        box.style.top = (b.bbox[1] / 10) + '%';
        box.style.width = ((b.bbox[2] - b.bbox[0]) / 10) + '%';
        box.style.height = ((b.bbox[3] - b.bbox[1]) / 10) + '%';
        if (b.kind) box.title = b.kind === 'table' ? '表格块' : (b.kind === 'image' ? '图片块' : '文本块');
        page.appendChild(box);
      });
      img.src = data.image_url || (ref ? base + '/kb/doc/' + encodeURIComponent(data.doc_id) + '/page/' + cur + '.jpg'
        : base + '/kb/evidence/' + encodeURIComponent(chunkId) + '/page.png?page=' + cur);
    }

    prev.addEventListener('click', function () {
      if (position > 0) window.fosEvidencePanel(alternatives[position - 1].chunk_id, navigationOptions);
    });
    next.addEventListener('click', function () {
      if (position < alternatives.length - 1) window.fosEvidencePanel(alternatives[position + 1].chunk_id, navigationOptions);
    });
    zoom.addEventListener('click', function () {
      zoomed = !zoomed;
      page.classList.toggle('zoomed', zoomed);
      zoom.textContent = zoomed ? '适宽' : '放大';
    });

    renderPage();
    if (docked) {
      const marker = document.activeElement;
      dlg.show();
      if (marker?.hasAttribute('data-chat-cite-marker')) marker.scrollIntoView({block: 'nearest'});
    }
    else dlg.showModal();
    if (opts.drawingField) fieldSelect?.focus?.({preventScroll: true});
  };
  window.fosEvidencePanel.closeChat = function () {
    requestSequence++;
    pendingPreview?.abort();
    if (activeDialog?.className.split(' ').includes('ev-chat')) activeDialog.close();
  };
})();
