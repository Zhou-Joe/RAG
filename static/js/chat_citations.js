/* Numbered source references for sanitized EnGenie answers. */
(function(root) {
  'use strict';
  const states = new WeakMap(), active = new Set(), messageIds = new WeakMap();
  let serial = 0;
  const words = language => language === 'zh-hans' ? {
    sources: '来源', tracker: '追踪表', document: '文档', graph: '知识图谱', drawing: '图纸',
    open: '查看来源', evidence: '查看证据', image: '来源图片', queries: '次查询',
    source: '来源', pages: '页码', reference: '查看来源',
    images: '知识库图片', expand: '展开', collapse: '收起', expandImage: '展开图片',
    collapseImage: '收起图片', original: '查看原图', unavailable: '图片暂不可用',
    locateView: '原图定位', openView: '打开视图', unnamedView: '无标签视图',
  } : {
    sources: 'Sources', tracker: 'Tracker', document: 'Document', graph: 'Knowledge Graph', drawing: 'Drawing',
    open: 'Open Source', evidence: 'View Evidence', image: 'Source Image', queries: 'queries',
    source: 'Source', pages: 'Pages', reference: 'View Source',
    images: 'Knowledge Base Images', expand: 'Expand', collapse: 'Collapse', expandImage: 'Expand Image',
    collapseImage: 'Collapse Image', original: 'Open Original', unavailable: 'Image Unavailable',
    locateView: 'Locate on sheet', openView: 'Open view', unnamedView: 'Unlabelled view',
  };
  const string = value => typeof value === 'string' ? value : value === null || value === undefined ? '' : String(value);
  const validNumber = value => Number.isSafeInteger(value) && value > 0 && value <= 9999;
  function drawingPage(ref) {
    const match = /^d\.(\d{1,18})\.(?:page|[a-z]+\.[a-z_0-9]+)$/.exec(ref?.id);
    return match ? 'd.' + match[1] + '.page' : '';
  }
  function sourceKey(citation) {
    if (!citation || typeof citation !== 'object') return '';
    if (citation.kind === 'tracker') return citation.kb_slug ? 'tracker:' + string(citation.kb_slug) : '';
    if (citation.kind === 'graph') return citation.relation_id && citation.fact_digest
      ? 'graph:' + string(citation.relation_id) + ':' + string(citation.fact_digest) : '';
    if (citation.doc_id) {
      const ref = citation.source_focus, page = drawingPage(ref);
      const target = page ? page + ':' + string(ref.version) : ref?.id;
      return 'document:' + string(citation.doc_id) + (target ? ':' + target : '');
    }
    return '';
  }
  // Older answers stored each field as a separate source. Keep those exact
  // targets for inline links, but give the sheet a single place in navigation.
  function sheetReference(items) {
    const first = items[0].source_focus, id = drawingPage(first);
    if (!id) return null;
    const fields = new Map();
    let page = {id, label: 'Sheet', page: first.page, version: first.version};
    for (const {source_focus: ref} of items) {
      if (ref.id === id) page = ref;
      const targets = ref.id !== id ? [ref] : Array.isArray(ref.fields) ? ref.fields : [];
      for (const field of targets) {
        if (drawingPage(field) === id && field.id !== id) fields.set(field.id, field);
      }
    }
    return {...page, fields: Array.from(fields.values())};
  }
  function grouped(citations) {
    const result = [], byKey = new Map(), occupied = new Set(), assignments = new Map();
    for (const citation of Array.isArray(citations) ? citations : []) {
      const key = sourceKey(citation); if (!key) continue;
      let group = byKey.get(key);
      if (!group) {
        group = {key, items: [], explicit: [], number: null};
        byKey.set(key, group); result.push(group);
      }
      group.items.push(citation);
      if (validNumber(citation.citation_number) && !group.explicit.includes(citation.citation_number))
        group.explicit.push(citation.citation_number);
    }
    for (const group of result) for (const number of group.explicit) {
      occupied.add(number); assignments.set(number, (assignments.get(number) || 0) + 1);
    }
    for (const group of result) {
      group.drawing = sheetReference(group.items);
      group.aliases = group.drawing || group.explicit.length === 1
        ? group.explicit.filter(number => assignments.get(number) === 1) : [];
      group.number = group.aliases[0];
    }
    let next = 1;
    for (const group of result) if (!group.number) {
      while (occupied.has(next)) next++;
      group.number = next++; occupied.add(group.number);
    }
    return result;
  }
  function protectedImage(value) {
    if (typeof value !== 'string' || !value.startsWith('/kb/') || /[\\\s\u0000-\u001f]/.test(value)) return '';
    try {
      if (decodeURIComponent(value.split('?')[0]).split('/').some(part => part === '.' || part === '..')) return '';
    } catch (_error) { return ''; }
    return /^\/kb\/(?:doc\/[A-Za-z0-9_-]+\/img\/[^?#]+|evidence\/[A-Za-z0-9_-]+\/page\.png)(?:\?[^#]*)?$/.test(value) ? value : '';
  }
  function drawingImage(value, item) {
    // Crops are valid only for a view selected on this exact sheet and revision.
    if (typeof value !== 'string') return null;
    const match = /^\/kb\/doc\/([a-f0-9-]{36})\/focus\/\?target=(d\.\d{1,18}\.views\.\d{1,6})&v=([a-f0-9]{64})&image=[a-f0-9]{64}$/.exec(value);
    const ref = item.source_focus;
    if (!match || match[1] !== item.doc_id || match[3] !== ref?.version ||
        drawingPage({id: match[2]}) !== ref.id || !Array.isArray(ref.fields)) return null;
    return ref.fields.find(field => field.id === match[2]) || null;
  }
  function element(document, tag, className, text) {
    const result = document.createElement(tag); result.className = className;
    if (text !== undefined) result.textContent = string(text);
    return result;
  }
  function clearInline(answer) {
    if (!answer) return;
    for (const marker of answer.querySelectorAll('[data-chat-cite-marker]'))
      marker.replaceWith(answer.ownerDocument.createTextNode(marker.textContent));
  }
  function cleanup(state, inline = true) {
    if (inline) clearInline(state.aiMsg.querySelector('.answer'));
    state.row?.remove(); state.images?.remove(); active.delete(state);
  }
  function uniqueValues(items, key) {
    const result = [], seen = new Set();
    for (const item of items) for (const value of Array.isArray(item[key]) ? item[key] : []) {
      const id = typeof value === 'object' && value ? string(value.chunk_id) : string(value);
      if (id && !seen.has(id)) { seen.add(id); result.push(value); }
    }
    return result;
  }
  function focusSource(state, chip) {
    for (const source of state.references.values()) source.classList.remove('is-citation-focused');
    chip.classList.add('is-citation-focused');
    chip.scrollIntoView?.({block: 'nearest', behavior: 'smooth'}); chip.focus?.({preventScroll: true});
  }
  function imagePage(item, url) {
    const base = url.split('?')[0];
    const snapshots = Array.isArray(item.image_snapshots) ? item.image_snapshots : [];
    const snapshot = snapshots.find(value => value && typeof value.image === 'string' && base === (
      value.image.startsWith('page') && value.chunk_id
        ? '/kb/evidence/' + value.chunk_id + '/page.png'
        : '/kb/doc/' + value.doc_id + '/img/' + value.image));
    if (snapshot) return string(snapshot.page);
    const chunks = (Array.isArray(item.chunks) ? item.chunks : []).filter(value => value && value.page);
    const exact = chunks.find(value => base === '/kb/evidence/' + value.chunk_id + '/page.png');
    // A document can contain images on several pages. Never assign an unrelated
    // text chunk's page or another image's location to this preview.
    if (exact) return string(exact.page);
    if (Array.isArray(item.images) && item.images.length === 1 && chunks.length === 1 && chunks[0].is_image)
      return string(chunks[0].page);
    return '';
  }
  function imageCard(document, state, group, item, url, chip, id, view) {
    const labels = words(state.language), page = view ? 'P' + item.source_focus.page : imagePage(item, url);
    const viewName = view && (/^View · row \d+$/.test(view.label)
      ? labels.unnamedView + ' ' + (Number(view.id.split('.').pop()) + 1)
      : string(view.label).replace(/^View /, ''));
    const heading = view ? viewName + ' · ' + chip.title : chip.title;
    const card = element(document, 'figure', 'chat-table-card chat-image-card chat-kb-image-card');
    const header = element(document, 'div', 'chat-table-head');
    const title = element(document, 'span', 'chat-table-title', heading); title.title = heading;
    const toggle = element(document, 'button', 'chat-table-toggle'); toggle.type = 'button';
    const viewport = element(document, 'div', 'chat-table-viewport'); viewport.id = id;
    const preview = element(document, 'button', 'chat-kb-image-preview'); preview.type = 'button';
    const image = document.createElement('img');
    // 服务端给的是不带挂载前缀的站内地址；平台把应用挂在 /uc<NN>/ 下（规则 6），
    // 不补前缀浏览器会按站点根去请求，落到代理的「No app is mounted at this path」
    const src = (globalThis.APP_BASE||'') + url;
    image.src = src; image.loading = 'lazy'; image.decoding = 'async';
    image.alt = labels.image + ': ' + heading + (page ? ' (' + page + ')' : '');
    const unavailable = element(document, 'span', 'chat-kb-image-unavailable', labels.unavailable);
    unavailable.hidden = true; unavailable.setAttribute('role', 'status');
    image.addEventListener('error', () => { image.hidden = true; unavailable.hidden = false; });
    image.addEventListener('load', () => { image.hidden = false; unavailable.hidden = true; });
    function update() {
      const expanded = state.expanded.get(url) === true;
      card.classList.toggle('is-expanded', expanded);
      for (const button of [toggle, preview]) {
        button.setAttribute('aria-expanded', String(expanded)); button.setAttribute('aria-controls', id);
        button.setAttribute('aria-label', (expanded ? labels.collapseImage : labels.expandImage) + ': ' + heading);
      }
      toggle.textContent = expanded ? labels.collapse : labels.expand;
    }
    function resize(event) {
      event.stopPropagation(); state.expanded.set(url, state.expanded.get(url) !== true); update();
    }
    toggle.addEventListener('click', resize); header.addEventListener('click', resize); preview.addEventListener('click', resize);
    const caption = element(document, 'figcaption', 'chat-kb-image-caption');
    const source = element(document, 'button', 'chat-kb-image-source', '[' + group.number + '] ' + (view ? labels.locateView : chip.title));
    source.type = 'button'; source.title = labels.reference + ': ' + heading;
    source.addEventListener('click', () => {
      if (view && typeof root.fosEvidencePanel === 'function') chip.openEvidence(group.number, view.id);
      else focusSource(state, chip);
    });
    caption.appendChild(source);
    if (page) caption.appendChild(element(document, 'span', 'chat-kb-image-page', page));
    const original = element(document, 'a', 'chat-kb-image-original', view ? labels.openView : labels.original);
    original.href = src; original.target = '_blank'; original.rel = 'noopener'; caption.appendChild(original);
    header.appendChild(title); header.appendChild(toggle); preview.appendChild(image); preview.appendChild(unavailable);
    viewport.appendChild(preview); card.appendChild(header); card.appendChild(viewport); card.appendChild(caption);
    update(); return card;
  }
  function outlineLinks(group) {
    const first = group.items[0], links = new Map();
    for (const item of group.items) for (const ref of item.page_sources || []) {
      if (!Number.isSafeInteger(ref.unit) || ref.unit < 0 || !/^[a-f0-9]{32}$/.test(ref.revision)) continue;
      const params = new URLSearchParams({passage: String(ref.unit), v: ref.revision});
      if (Number.isSafeInteger(ref.block) && ref.block >= 0) params.set('block', String(ref.block));
      if (typeof ref.quote === 'string' && ref.quote) params.set('h', ref.quote.slice(0,160));
      const key = params.toString();
      if (!links.has(key)) links.set(key, {
        url: (globalThis.APP_BASE || '') + '/kb/doc/' + encodeURIComponent(string(first.doc_id)) + '/html/?' + key,
        label: ref.page ? 'P' + ref.page : '§' + (ref.unit + 1),
        key: group.key + ':passage:' + key, ref,
      });
    }
    return Array.from(links.values());
  }
  function fieldName(ref, language) {
    if (language !== 'zh-hans') return string(ref.label);
    const labels = {'Next assembly': '下一构件', 'Final assembly': '最后构件', 'Material': '材料', 'Finish': '表面处理',
      'Drawing number': '图号', 'Title': '图名', 'Sheet': '图页', 'Revision': '版本', 'Scale': '比例', 'Units': '单位',
      'Revision ': '修订 ', 'Note ': '注释 ', 'View ': '视图 ', 'Dimension ': '尺寸 ', 'Inspection ': '检验要求 '};
    const name = string(ref.label);
    return Object.hasOwn(labels, name) ? labels[name] : name.replace(/^(Revision|Note|View|Dimension|Inspection) /, m => labels[m]);
  }
  function sourceChip(document, group, id, language, citations) {
    const labels = words(language), first = group.items[0], chunks = uniqueValues(group.items, 'chunks').filter(item => item && item.chunk_id);
    const kind = first.kind === 'tracker' ? 'tracker' : first.kind === 'graph' ? 'graph' : group.drawing ? 'drawing' : 'document';
    let name, chip;
    if (kind === 'tracker') {
      name = string(group.items.find(item => item.kb_name)?.kb_name || first.kb_slug);
      chip = element(document, 'a', 'cite-chip chat-source-chip');
      chip.href = (globalThis.APP_BASE||'')+'/kb/manage/' + encodeURIComponent(string(first.kb_slug)) + '/';
    } else if (kind === 'graph') {
      name = string(first.source || first.label || labels.graph);
      chip = element(document, 'a', 'cite-chip chat-source-chip');
      chip.href = (globalThis.APP_BASE||'')+'/kb/graph/fact/' + encodeURIComponent(string(first.relation_id)) + '/?v=' + encodeURIComponent(string(first.fact_digest));
    } else {
      name = string(first.source || labels.document);
      if (group.drawing) {
        const {value, revision, sheet} = group.drawing;
        name = [value || name, revision && 'Rev ' + revision, sheet].filter(Boolean).join(' · ');
      } else if (first.source_focus) name = fieldName(first.source_focus, language) + ' · ' + name;
      if (first.source_focus || chunks.length) {
        chip = element(document, 'button', 'cite-chip chat-source-chip has-ev'); chip.type = 'button';
        const target = first.source_focus ? group.key : chunks[0].chunk_id;
        chip.openEvidence = (number, field) => {
          const opts = {chunks, citations, chat: true};
          if (field) opts.drawingField = field;
          else if (group.drawing && group.explicit.length > 1 && number) {
            const original = group.items.find(item => item.citation_number === number);
            opts.drawingField = original?.source_focus.id;
          }
          root.fosEvidencePanel?.(target, opts);
        };
        chip.addEventListener('click', () => chip.openEvidence());
      } else if (outlineLinks(group).length) {
        chip = element(document, 'a', 'cite-chip chat-source-chip');
        const link = outlineLinks(group)[0];
        chip.href = link.url;
        if (link.ref.page) chip.openEvidence = () => root.fosEvidencePanel?.(link.key, {citations, chat: true});
      } else {
        chip = element(document, 'a', 'cite-chip chat-source-chip');
        const highlights = uniqueValues(group.items, 'highlights').filter(value => typeof value === 'string' && value.length >= 3).slice(0, 12);
        const selected = uniqueValues(group.items, 'selected_chunk_ids').filter(value => typeof value === 'string').slice(0, 16);
        const query = selected.map(value => 'chunk=' + encodeURIComponent(value)).concat(highlights.map(value => 'h=' + encodeURIComponent(value))).join('&');
        chip.href = (globalThis.APP_BASE||'')+'/kb/doc/' + encodeURIComponent(string(first.doc_id)) + '/slices/' + (query ? '?' + query : '');
      }
    }
    if (chip.tagName.toLowerCase() === 'a') { chip.target = '_blank'; chip.rel = 'noopener'; }
    chip.id = id; chip.setAttribute('data-chat-source-number', String(group.number));
    chip.setAttribute('aria-label', '[' + group.number + '] ' + name + ' — ' + labels[kind] + ', ' + (chip.openEvidence ? labels.evidence : labels.open));
    chip.title = group.drawing?.value && first.source ? name + ' · ' + first.source : name;
    chip.appendChild(element(document, 'span', 'chat-source-number', '[' + group.number + ']'));
    chip.appendChild(element(document, 'span', 'chat-source-name', name));
    chip.appendChild(element(document, 'span', 'chat-source-kind', labels[kind]));
    if (kind === 'tracker') {
      const count = new Set(group.items.map(item => item.result_digest || item.tracker_snapshot?.result_digest).filter(Boolean)).size;
      if (count > 1) { const detail = element(document, 'span', 'chat-source-count', String(count)); detail.title = count + ' ' + labels.queries; chip.appendChild(detail); }
    }
    const pages = first.source_focus ? [first.source_focus.page] : [...new Set(chunks.map(item => string(item.page).replace(/[第\s页]/g, '')).filter(Boolean))].slice(0, 4);
    if (pages.length) {
      const badge = element(document, 'span', 'cite-page', pages.map(value => 'P' + value).join(' · '));
      badge.title = labels.pages; chip.appendChild(badge);
    }
    return chip;
  }
  function enhance(answer, state) {
    if (!answer) return;
    const document = answer.ownerDocument, labels = words(state.language), skip = new Set(['A', 'BUTTON', 'CODE', 'PRE', 'SCRIPT', 'STYLE', 'TEXTAREA', 'INPUT', 'SELECT', 'SVG', 'MATH']);
    function walk(parent) {
      if (skip.has(string(parent.tagName).toUpperCase()) || parent.hasAttribute?.('data-chat-cite-marker')) return;
      for (const node of Array.from(parent.childNodes || [])) {
        if (node.nodeType === 1) { walk(node); continue; }
        if (node.nodeType !== 3) continue;
        const value = node.nodeValue || '', regex = /\[([1-9][0-9]{0,3})\]/g; let match, cursor = 0, replaced = false;
        const fragment = document.createDocumentFragment();
        while ((match = regex.exec(value))) {
          const number = Number(match[1]), chip = state.references.get(number); if (!chip) continue;
          if (match.index > cursor) fragment.appendChild(document.createTextNode(value.slice(cursor, match.index)));
          const link = element(document, 'a', 'chat-inline-citation', match[0]);
          link.href = '#' + chip.id; link.setAttribute('data-chat-cite-marker', match[1]);
          link.setAttribute('aria-label', labels.reference + ' ' + match[0] + ': ' + chip.title);
          link.title = chip.title;
          link.addEventListener('click', event => {
            event.preventDefault();
            if (chip.openEvidence && typeof root.fosEvidencePanel === 'function') chip.openEvidence(number);
            else focusSource(state, chip);
          });
          fragment.appendChild(link); cursor = regex.lastIndex; replaced = true;
        }
        if (replaced) { if (cursor < value.length) fragment.appendChild(document.createTextNode(value.slice(cursor))); node.replaceWith(fragment); }
      }
    }
    walk(answer);
  }
  function render(aiMsg, citations, options = {}) {
    const bubble = aiMsg?.querySelector?.('.bubble'); if (!bubble) return 0;
    const language = options.language || root.FOSI18n?.language || 'en';
    let state = states.get(aiMsg);
    if (!state || state.citations !== citations || state.language !== language || state.row?.parentNode !== bubble) {
      const expanded = state?.expanded || new Map();
      if (state) cleanup(state);
      for (const stale of bubble.querySelectorAll('.cite-row, .cite-imgs')) stale.remove();
      const document = bubble.ownerDocument, groups = grouped(citations);
      state = {aiMsg, citations, language, options, expanded, references: new Map(), fields: new Map(), row: null, images: null};
      states.set(aiMsg, state);
      if (!groups.length) { const answer=aiMsg.querySelector('.answer'); clearInline(answer); if(answer)answer.hidden=false; return 0; }
      let messageId = messageIds.get(aiMsg); if (!messageId) { messageId = 'engenie-message-' + (++serial); messageIds.set(aiMsg, messageId); }
      const row = element(document, 'div', 'cite-row chat-source-list notranslate'); row.setAttribute('translate', 'no');
      row.appendChild(element(document, 'span', 'cite-label', words(language).sources));
      const images = element(document, 'div', 'chat-answer-images notranslate'), imageUrls = new Set();
      images.setAttribute('translate', 'no'); images.setAttribute('role', 'group');
      images.setAttribute('aria-label', words(language).images);
      const evidence = [], evidenceIds = new Set();
      for (const group of groups) {
        if (!group.items[0].doc_id || ['tracker', 'graph'].includes(group.items[0].kind)) continue;
        const first = group.items[0];
        if (first.source_focus) {
          const ref = group.drawing || first.source_focus;
          evidence.push({chunk_id: group.key, doc_id: first.doc_id, source_focus: ref, page: ref.page,
            source: (group.drawing?.value || fieldName(ref, language)) + ' · ' + string(first.source), citation_number: group.number});
          continue;
        }
        for (const link of outlineLinks(group)) {
          if (!link.ref.page) continue;
          evidence.push({chunk_id: link.key, doc_id: first.doc_id, page: link.ref.page, source: string(first.source),
            source_focus: {id: 'p.' + link.ref.unit, version: link.ref.revision, quote: link.ref.quote},
            citation_number: group.number});
        }
        for (const chunk of uniqueValues(group.items, 'chunks')) {
          if (!chunk?.chunk_id || evidenceIds.has(chunk.chunk_id)) continue;
          evidenceIds.add(chunk.chunk_id);
          evidence.push({chunk_id: chunk.chunk_id, page: chunk.page,
            source: string(group.items[0].source), citation_number: group.number});
        }
      }
      for (const group of groups) {
        const chip = sourceChip(document, group, messageId + '-source-' + group.number + '-' + row.children.length, language, evidence);
        if (group.items[0].source_focus) state.fields.set(group.number, chip);
        const locations = outlineLinks(group);
        if (locations.length) {
          const groupLinks = element(document, 'span', 'chat-outline-links');
          groupLinks.appendChild(chip);
          for (const location of locations) {
            const link = element(document, 'a', 'cite-page', location.label);
            link.href = location.url; link.target = '_blank'; link.rel = 'noopener';
            link.setAttribute('aria-label', chip.title + ' · ' + location.label);
            groupLinks.appendChild(link);
          }
          row.appendChild(groupLinks);
        } else row.appendChild(chip);
        // Legacy/fallback list numbers remain visible, but only unambiguous server
        // assignments can turn answer text into a source assertion.
        if (!group.items.some(item => item.citation_inline === false))
          for (const number of group.aliases) state.references.set(number, chip);
        for (const item of group.items) for (const value of item.show_visuals !== false && Array.isArray(item.images) ? item.images : []) {
          const view = group.drawing && drawingImage(value, item);
          const url = view ? value : protectedImage(value);
          if (!url || imageUrls.has(url)) continue;
          imageUrls.add(url);
          images.appendChild(imageCard(document, state, group, item, url, chip, messageId + '-image-' + imageUrls.size, view));
        }
      }
      state.count = groups.length;
      if (state.fields.size > 4) {
        const more = element(document, 'button', 'chat-source-more btn outline sm');
        more.type = 'button';
        more.addEventListener('click', () => { state.showAll = !state.showAll; state.updateFields(); });
        state.updateFields = () => {
          const markers = aiMsg.querySelector('.answer')?.querySelectorAll('[data-chat-cite-marker]') || [];
          const used = new Set();
          for (const marker of markers) {
            const chip = state.references.get(Number(marker.getAttribute('data-chat-cite-marker')));
            if (chip && state.fields.has(Number(chip.getAttribute('data-chat-source-number')))) used.add(chip);
          }
          let skipped = 0, index = 0;
          for (const chip of state.fields.values()) {
            const extra = used.size ? !used.has(chip) : index++ >= 4;
            if (extra) skipped++;
            chip.hidden = extra && !state.showAll;
          }
          more.hidden = !skipped;
          more.setAttribute('aria-expanded', String(!!state.showAll));
          more.textContent = state.showAll ? words(language).collapse : '+' + skipped + ' ' + words(language).sources;
        };
        row.appendChild(more);
      }
      if (images.children.length) (root.EnGenieChatVisualizations?.rowFor?.(bubble) || bubble).appendChild(images);
      bubble.appendChild(row);
      state.row = row; state.images = images; active.add(state);
    }
    const answer=aiMsg.querySelector('.answer');
    enhance(answer, state);
    state.updateFields?.();
    if(answer){
      const content=answer.textContent.trim();
      const numbers=[...content.matchAll(/\[([1-9][0-9]*)\]/g)].map(match=>Number(match[1]));
      answer.hidden=!!bubble.querySelector('.chat-chart-metric') && /^(?:\s*\[[1-9][0-9]*\])+\s*$/.test(content)
        && numbers.every(number=>state.references.has(number));
    }
    return state.count || 0;
  }
  function destroy(container) {
    root.fosEvidencePanel?.closeChat?.();
    for (const state of [...active]) if (state.aiMsg === container || container?.contains?.(state.aiMsg)) {
      cleanup(state); states.delete(state.aiMsg);
    }
  }
  root.document?.addEventListener('fos:languagechange', event => {
    const language = event.detail?.language; if (!['en', 'zh-hans'].includes(language)) return;
    for (const state of [...active]) {
      if (state.aiMsg.isConnected === false) { cleanup(state); states.delete(state.aiMsg); }
      else render(state.aiMsg, state.citations, {...state.options, language});
    }
  });
  const api = {render, destroy, grouped, sourceKey, protectedImage, fieldName};
  root.EnGenieChatCitations = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
