(() => {
  'use strict';
  const root = document.querySelector('[data-drawing]');
  if (!root) return;
  const one = selector => root.querySelector(selector);
  const all = selector => [...root.querySelectorAll(selector)];
  const signal = window.FosLibrary?.signal;
  const on = (target, type, fn, options) => target.addEventListener(type, fn, {signal, ...options});
  const t = text => window.FOSI18n?.t(text) || text;
  const clamp = (n, low, high) => Math.max(low, Math.min(high, n));
  const stage = one('.dwg-stage'), paper = one('.dwg-paper'), img = one('[data-sheet]');
  const overlay = one('[data-overlay]'), loader = one('.dwg-loading');
  const fields = one('#dwg-fields'), versions = one('#dwg-versions');
  const crop = one('[data-crop]'), status = one('[data-status]');
  const layerButtons = all('.dwg-layers button'), modes = all('[data-mode]');
  const buttons = all('[data-locate]'), unplaced = one('[data-unplaced]');
  const groups = all('.dwg-panel[data-layer]');
  const regions = new Map(), byRow = new Map();
  const reading = button => Object.fromEntries([...button.querySelectorAll('[data-field]')]
    .map(node => [node.dataset.field, node.textContent.trim()]));
  const join = (...parts) => parts.filter(Boolean).join(' · ');

  // Use only extracted values. Rows with the same box (e.g. a single parts
  // table) share a label and open together, retaining the original row IDs.
  function summary(region) {
    const button = region.rows[0];
    const f = reading(button);
    const key = button.dataset.key;
    switch (region.group) {
      case 'title':
      case 'specs': {
        const names = {drawing:'图号',title:'名称',type:'类型',revision:'修订',sheet:'图页',project:'项目',
          vendor:'供应商',vendor_no:'供应商编号',article:'物料号',next_assembly:'上级装配',final_assembly:'最终装配',
          units:'单位',scale:'比例',material:'材料',finish:'表面处理',roughness:'粗糙度',tolerances:'公差',wdc:'WDC'};
        return join(t(names[key] || button.querySelector('small').textContent),
          f[key] || button.querySelector('.dwg-help,.dwg-pending')?.textContent);
      }
      case 'revisions': return join(f.rev && 'Rev ' + f.rev, f.change || f.date || f.release);
      case 'bom': return join(f.item ? 'BOM ' + f.item : 'BOM', f.description || f.part_no || f.drawing || f.wdc,
        f.qty && '×' + f.qty);
      case 'notes': return join(f.number && '#' + f.number, f.text || f.reference);
      case 'views': return join(f.view, f.description || f.balloons);
      case 'inspection': return f.requirement || f.reference;
    }
  }

  for (const button of buttons) {
    const group = button.closest('[data-layer]').dataset.layer;
    const box = button.dataset.locate.split(',').map(Number);
    const [x, y, r, b] = box;
    if (box.length !== 4 || !box.every(n => Number.isFinite(n) && n >= 0 && n <= 1000) || r <= x || b <= y) {
      button.disabled = true;
      button.dataset.missing = t('未定位');
      continue;
    }
    const id = group + ':' + box;
    if (!regions.has(id)) regions.set(id, {group, box, rows:[], area:(r-x)*(b-y)});
    const region = regions.get(id);
    region.rows.push(button);
    byRow.set(button, region);
    on(button, 'click', () => { fields.close(); locate(button); });
  }

  // Dimensions stay in the field list for lookups and zoom, with no overlay.
  const layers = new Map(layerButtons.map(el => [el.dataset.layer,el]));
  const items = [...regions.values()].filter(item => layers.has(item.group));
  for (const item of [...items].sort((a,b) => b.area - a.area)) {
    const [x,y,r,b] = item.box;
    const node = document.createElement('button');
    node.type = 'button';
    node.className = 'dwg-region';
    node.dataset.layer = item.group;
    node.dataset.estimate = item.rows.some(row => row.dataset.estimate === 'yes') ? 'yes' : 'no';
    node.setAttribute('aria-haspopup', 'dialog');
    Object.assign(node.style,{left:x/10+'%', top:y/10+'%', width:(r-x)/10+'%', height:(b-y)/10+'%'});
    const tag = document.createElement('span'), line = document.createElement('i');
    tag.className = 'dwg-tag';
    tag.translate = false;
    line.className = 'dwg-leader';
    tag.append(document.createElement('span'));
    if (item.rows.length > 1) {
      const more = document.createElement('b');
      more.textContent = '+' + (item.rows.length - 1);
      tag.append(more);
    }
    node.append(line, tag);
    overlay.append(node);
    Object.assign(item, {node, tag, line});
    on(node, 'click', () => openFields(item.rows));
    on(node, 'focus', () => {
      if (node.matches(':focus-visible')) reveal(item);
    });
  }

  let mode = 'labels', selected = null;
  const disabled = new Set(), hidden = new Set();
  const restore = one('[data-restore]'), hideRegion = one('[data-hide-region]');
  const preference = 'dwg-mode:' + root.dataset.kb;
  try { mode = sessionStorage.getItem(preference) || mode; } catch {}
  function setMode(value) {
    mode = modes.some(el => el.dataset.mode === value) ? value : 'labels';
    try { sessionStorage.setItem(preference, mode); } catch {}
    modes.forEach(el => el.setAttribute('aria-pressed', String(el.dataset.mode === mode)));
    for (const item of items) {
      item.node.hidden = mode === 'off' || disabled.has(item.group) || hidden.has(item);
      item.tag.hidden = item.line.hidden = mode !== 'labels';
    }
    layerButtons.forEach(el => {
      const group = items.filter(it => it.group === el.dataset.layer);
      el.setAttribute('aria-pressed', String(group.some(it => !it.node.hidden)));
      el.querySelector('small').textContent = group.reduce((sum,item) => sum+item.rows.length,0);
    });
    restore.hidden = !hidden.size;
    one('.dwg-accuracy').hidden = !items.some(it => !it.node.hidden && it.node.dataset.estimate === 'yes');
    requestLayout(true);
  }
  for (const button of modes) {
    on(button, 'click', () => {
      if (button.dataset.mode !== 'off' && items.every(it => disabled.has(it.group))) disabled.clear();
      setMode(button.dataset.mode);
    });
  }
  for (const button of layerButtons) {
    const group = button.dataset.layer;
    const matches = items.filter(it => it.group === group);
    button.hidden = matches.length === 0;
    on(button, 'click', () => {
      const show = matches.every(it => it.node.hidden);
      if (show) matches.forEach(it => hidden.delete(it));
      if (mode === 'off') {
        layerButtons.forEach(el => disabled.add(el.dataset.layer));
        disabled.delete(group);
        setMode('labels');
      } else {
        if (show) disabled.delete(group);
        else disabled.add(group);
        setMode(mode);
      }
    });
  }
  on(hideRegion, 'click', () => {
    if (!selected) return;
    hidden.add(selected);
    fields.close();
    select(null);
    setMode(mode);
    stage.focus({preventScroll:true});
  });
  on(restore, 'click', () => {
    for (const item of hidden) disabled.delete(item.group);
    hidden.clear();
    setMode(mode === 'off' ? 'labels' : mode);
  });
  const missing = buttons.filter(b => !byRow.has(b));
  unplaced.hidden = !missing.length;
  unplaced.querySelector('b').textContent = missing.length;
  on(unplaced, 'click', () => openFields(missing));
  one('.dwg-tools').hidden = !items.length;

  // Pack each outside column in sheet order so neighbouring leader lines
  // don't cross. A reverse pass lifts the bottom labels back into view.
  function packColumn(column, height, margin) {
    column.sort((a,b) => a.center - b.center);
    let top = -margin;
    for (const label of column) {
      label.top = Math.max(top, label.center-label.h/2);
      top = label.top + label.h + 5;
    }
    let bottom = height + margin;
    for (const label of column.reverse()) {
      label.top = Math.min(label.top,bottom-label.h);
      bottom = label.top - 5;
    }
  }

  // Labels stay at screen text size. Try the nearest edges first and connect
  // displaced callouts to their box. Preserve the box when there's no label space.
  function arrange(width, height) {
    if (mode !== 'labels') return;
    const placed = [];
    const marginX = Math.max(0, (stage.clientWidth - width)/2 - 6);
    const marginY = Math.max(0, (stage.clientHeight - height)/2 - 6);
    const limit = Math.min(width, stage.clientWidth < 700 ? 130 : 216);
    overlay.style.setProperty('--tag-width', limit + 'px');
    const visible = items.filter(it => !it.node.hidden);
    // Use the spare margins of a fitted sheet for long callouts.
    const labels = visible.map(item => {
      const [x,y,r,b] = item.box;
      let side = '';
      if (marginX >= 152 && item.group !== 'views') {
        if (x < 160 && x <= 1000-r) side = 'left';
        else if (r > 840) side = 'right';
      } else if (marginY >= 95 && (y < 260 || b > 740)) {
        side = y < 1000-b ? 'top' : 'bottom';
      }
      const column = side === 'left' || side === 'right';
      item.tag.style.maxWidth = column ? Math.min(240,marginX-14)+'px' : '';
      item.tag.classList.toggle('dwg-long', column);
      return {item, side, column, center:(y+b)*height/2000};
    });
    for (const label of labels) {
      label.w = label.item.tag.offsetWidth;
      label.h = label.item.tag.offsetHeight;
    }
    for (const side of ['left','right']) packColumn(labels.filter(l => l.side === side), height, marginY);
    labels.sort((a,b) => Number(b.column)-Number(a.column));
    for (const {item,side,column,top:edgeTop,w,h} of labels) {
      const [x,y,r,b] = item.box.map((n,i) => n * (i%2 ? height : width) / 1000);
      const cx = (x+r)/2, cy = (y+b)/2;
      const fitX = left => clamp(left, -marginX, width+marginX-w);
      const fitY = top => clamp(top, -marginY, height+marginY-h);
      const left = fitX(r-x > w ? x : cx-w/2);
      const candidates = [];
      if (column && edgeTop >= -marginY) {
        candidates.push([side === 'left' ? -w-10 : width+10,edgeTop]);
      } else if (side === 'top' || side === 'bottom') {
        for (const n of [0,-1,1,-2,2,-3,3]) {
          for (let k=0; k<=3; k++) {
            candidates.push([left + n*(w+3),side === 'top' ? -h-7-k*(h+5) : height+7+k*(h+5)]);
          }
        }
      }
      const edgeCount = candidates.length;
      candidates.push([left,y-h-3],[left,b+3],[r+4,cy-h/2],[x-w-4,cy-h/2],
        [x,y-h-3],[r-w,y-h-3],[x,b+3],[r-w,b+3]);
      if (b-y > h+6 && r-x > w) candidates.push([x+3,y+3],[r-w-3,y+3]);
      for (let step=1; step<=3; step++) {
        const dx = step*(w+5), dy = step*(h+4);
        candidates.push([left,y-h-3-dy],[left,b+3+dy],[left-dx,y-h-3],[left+dx,y-h-3],
          [r+4,cy-h/2-dy],[x-w-4,cy-h/2+dy]);
      }
      let best, score = Infinity;
      for (const [i,[a,d]] of candidates.entries()) {
        const l = fitX(a), top = fitY(d);
        if (placed.some(p => l < p.r+3 && l+w+3 > p.x && top < p.b+3 && top+h+3 > p.y)) continue;
        const sx = clamp(l+w/2,x,r), sy = clamp(top+h/2,y,b);
        const ex = clamp(sx,l,l+w), ey = clamp(sy,top,top+h);
        const length = Math.hypot(ex-sx,ey-sy);
        const cost = length + (length === 0 ? 17 : 0) - (i < edgeCount ? 130 : 0);
        if (cost < score) {
          best = {x:l,y:top,r:l+w,b:top+h,sx,sy,ex,ey,length};
          score = cost;
        }
        if ((column && i < edgeCount) || (score <= 4 && i >= edgeCount)) break;
      }
      const {node, tag, line} = item;
      node.classList.toggle('dwg-crowded', !best);
      tag.style.left = ((best?.x ?? left)-x-1) + 'px';
      tag.style.top = ((best?.y ?? fitY(y-h))-y-1) + 'px';
      line.hidden = !best || best.length < 2;
      if (best) {
        placed.push(best);
        Object.assign(line.style, {left:(best.sx-x-1)+'px', top:(best.sy-y-1)+'px',
          width:best.length+'px', transform:'rotate('+Math.atan2(best.ey-best.sy,best.ex-best.sx)+'rad)'});
      }
    }
  }

  let fitWidth=0, fitHeight=0, zoom=1, tx=0, ty=0, frame=0, relayout=false;
  const maxZoom = 12;
  function requestLayout(repack=false) {
    relayout ||= repack;
    if (!frame && fitWidth) frame = requestAnimationFrame(paint);
  }
  function paint() {
    frame = 0;
    const w = fitWidth*zoom, h = fitHeight*zoom;
    const mx = Math.max(0,(w-stage.clientWidth)/2+14), my = Math.max(0,(h-stage.clientHeight)/2+14);
    tx = clamp(tx,-mx,mx); ty = clamp(ty,-my,my);
    const left = (stage.clientWidth-w)/2+tx, top = (stage.clientHeight-h)/2+ty;
    paper.style.transform = 'translate('+left+'px,'+top+'px)';
    if (!relayout) return;
    relayout = false;
    paper.style.width = w+'px';
    paper.style.height = h+'px';
    one('[data-scale]').textContent = Math.round(zoom*100)+'%';
    one('[data-zoom=out]').disabled = zoom <= 1;
    one('[data-zoom=in]').disabled = zoom >= maxZoom;
    arrange(w,h);
  }
  function resize() {
    if (!img.naturalWidth || !stage.clientWidth || !stage.clientHeight) return;
    const pad = stage.clientWidth < 700 ? 16 : 36;
    const ratio = Math.min(Math.max(1,stage.clientWidth-pad)/img.naturalWidth,
      Math.max(1,stage.clientHeight-pad)/img.naturalHeight);
    const next = img.naturalWidth * ratio;
    if (fitWidth) { tx *= next/fitWidth; ty *= next/fitWidth; }
    fitWidth = next; fitHeight = img.naturalHeight * ratio;
    requestLayout(true);
  }
  function magnify(value,x=0,y=0) {
    const next = clamp(value,1,maxZoom);
    tx = x-(x-tx)*next/zoom; ty = y-(y-ty)*next/zoom;
    zoom = next;
    if (zoom === 1) tx = ty = 0;
    requestLayout(true);
  }
  function reveal(item, enlarge=false) {
    const [x,y,r,b] = item.box;
    if (enlarge && fitWidth) {
      zoom = clamp(Math.min(stage.clientWidth*760/((r-x)*fitWidth), stage.clientHeight*760/((b-y)*fitHeight)),1,5);
    }
    tx = (500-(x+r)/2)*fitWidth*zoom/1000;
    ty = (500-(y+b)/2)*fitHeight*zoom/1000;
    requestLayout(enlarge);
  }
  function select(item) {
    selected?.node.classList.remove('is-active');
    selected = item;
    selected?.node.classList.add('is-active');
  }
  function locate(button) {
    const item = byRow.get(button);
    if (!item) return;
    if (item.node) {
      disabled.delete(item.group);
      hidden.delete(item);
      setMode(mode === 'off' ? 'labels' : mode);
    }
    select(item.node ? item : null);
    reveal(item,true);
    stage.focus({preventScroll:true});
  }

  // The original field and edit controls remain the only copy of the data.
  function showDialog(dialog) {
    for (const other of [fields,versions]) if (other.open && other !== dialog) other.close();
    if (!dialog.open) dialog.showModal();
  }
  function openFields(rows=null) {
    const subset = rows && new Set(rows);
    const item = rows && byRow.get(rows[0]);
    select(item?.node ? item : null);
    for (const button of buttons) {
      const show = !subset || subset.has(button);
      button.closest('.dwg-row').hidden = !show;
      button.setAttribute('aria-pressed',String(Boolean(item && show)));
    }
    for (const panel of groups) {
      const count = panel.querySelectorAll('.dwg-row:not([hidden])').length;
      panel.hidden = count === 0;
      panel.querySelector('[data-count]').textContent = count;
      if (subset && !panel.hidden) panel.open = true;
    }
    fields.querySelectorAll('.dwg-body>.dwg-panel:not([data-layer])').forEach(p => p.hidden = !!subset);
    one('[data-all]').hidden = !subset;
    hideRegion.hidden = !item?.node || item.node.hidden;
    one('.dwg-focus').hidden = !subset;
    crop.hidden = true;
    status.textContent = t('这些字段没有可用的原图坐标。');
    if (item) {
      status.textContent = t(rows[0].dataset.estimate === 'yes' ? 'AI 估算位置' : '原图定位') +
        ' · ' + t('点击字段放大查看');
      if (img.naturalWidth) {
        const [x,y,r,b] = item.box.map((n,i) => n*(i%2 ? img.naturalHeight : img.naturalWidth)/1000);
        const ratio = Math.min(1,1200/(r-x),700/(b-y));
        crop.width = Math.max(1,Math.round((r-x)*ratio));
        crop.height = Math.max(1,Math.round((b-y)*ratio));
        crop.getContext('2d').drawImage(img,x,y,r-x,b-y,0,0,crop.width,crop.height);
        crop.hidden = false;
      }
    }
    showDialog(fields);
    fields.querySelector('.dwg-body').scrollTop = 0;
  }
  on(one('[data-all]'),'click',() => openFields());
  for (const el of all('[data-open]')) on(el,'click',() =>
    el.dataset.open === fields.id ? openFields() : showDialog(versions));
  for (const el of all('[data-close]')) on(el,'click',() => el.closest('dialog').close());
  function followHash() {
    const row = document.getElementById(location.hash.slice(1));
    if (!row || !root.contains(row)) return false;
    if (row.matches('.dwg-row')) {
      const button = row.querySelector('[data-locate]');
      openFields([button]);
      if (byRow.has(button)) reveal(byRow.get(button));
    } else if (versions.contains(row)) {
      showDialog(versions);
      const panel = row.closest('details');
      if (panel) panel.open = true;
      row.scrollIntoView({block:'nearest'});
    } else return false;
    return true;
  }
  on(window,'hashchange',followHash);
  on(root,'click',event => {
    const link = event.target.closest('a[href]');
    if (link?.hash && link.href === location.href && followHash()) event.preventDefault();
  });

  on(one('[data-zoom=in]'),'click',() => magnify(zoom*1.3));
  on(one('[data-zoom=out]'),'click',() => magnify(zoom/1.3));
  function fit() { select(null); magnify(1); }
  on(one('[data-zoom=fit]'),'click',fit);
  function point(event) {
    const rect = stage.getBoundingClientRect();
    return {x:event.clientX-rect.left-rect.width/2, y:event.clientY-rect.top-rect.height/2};
  }
  on(stage,'wheel',event => {
    if (!fitWidth || event.ctrlKey && event.deltaMode !== 0) return;
    event.preventDefault();
    const p = point(event);
    const delta = event.deltaY * (event.deltaMode ? 20 : 1);
    magnify(zoom*Math.exp(-clamp(delta,-150,150)*(event.ctrlKey ? .012 : .0025)),p.x,p.y);
  },{passive:false});
  on(stage,'dblclick',event => {
    if (event.target.closest('button')) return;
    const p = point(event);
    if (zoom > 1) fit();
    else magnify(2.5,p.x,p.y);
  });
  on(stage,'keydown',event => {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    switch (event.key) {
      case '+': case '=': magnify(zoom*1.3); break;
      case '-': magnify(zoom/1.3); break;
      case '0': fit(); break;
      case 'Escape': select(null); break;
      case 'ArrowRight': tx -= 60; break;
      case 'ArrowLeft': tx += 60; break;
      case 'ArrowDown': ty -= 60; break;
      case 'ArrowUp': ty += 60; break;
      default: return;
    }
    event.preventDefault(); requestLayout();
  });
  const pointers = new Map();
  let dragging = false;
  function gesture() {
    const [a,b] = pointers.values();
    return b ? {x:(a.x+b.x)/2,y:(a.y+b.y)/2,d:Math.hypot(a.x-b.x,a.y-b.y)} : a;
  }
  on(stage,'pointerdown',event => {
    if (event.button !== 0 || pointers.size === 2) return;
    if (!pointers.size) dragging = false;
    pointers.set(event.pointerId,point(event));
    if (pointers.size > 1) dragging = true;
    // Capture on the original element so a stationary tap still opens its label.
    event.target.setPointerCapture(event.pointerId);
  });
  on(stage,'pointermove',event => {
    if (!pointers.has(event.pointerId)) return;
    const before = gesture(), next = point(event);
    if (!dragging && Math.hypot(before.x-next.x,before.y-next.y) < 4) return;
    dragging = true;
    stage.classList.add('is-dragging');
    pointers.set(event.pointerId,next);
    const after = gesture();
    if (before.d && after.d) magnify(zoom*after.d/before.d,before.x,before.y);
    tx += after.x-before.x; ty += after.y-before.y;
    requestLayout();
  });
  function endPointer(event) {
    pointers.delete(event.pointerId);
    if (!pointers.size) stage.classList.remove('is-dragging');
  }
  for (const type of ['pointerup','pointercancel','lostpointercapture']) on(stage,type,endPointer);
  on(stage,'click',event => {
    if (dragging && event.detail) { event.stopPropagation(); event.preventDefault(); }
    else if (!event.target.closest('button')) select(null);
  },{capture:true});

  function captions() {
    for (const item of items) {
      const group = layers.get(item.group).title;
      const title = summary(item) || group;
      item.tag.firstChild.textContent = title;
      const label = join(group,title,
        item.rows.length > 1 && '+'+(item.rows.length-1));
      item.node.setAttribute('aria-label', label);
      item.node.title = label;
    }
    missing.forEach(el => el.dataset.missing = t('未定位'));
    requestLayout(true);
  }
  function ready() {
    loader.hidden = true;
    resize();
    if (!followHash() && versions.hasAttribute('data-compare')) showDialog(versions);
  }
  function failed() {
    loader.textContent = t('图纸加载失败，请尝试打开原图。');
    if (!followHash() && versions.hasAttribute('data-compare')) showDialog(versions);
  }
  captions();
  setMode(mode);
  on(document,'fos:languagechange',captions);
  const observer = new ResizeObserver(resize);
  observer.observe(stage);
  signal?.addEventListener('abort', () => {
    observer.disconnect();
    cancelAnimationFrame(frame);
  }, {once:true});
  if (img.complete) img.naturalWidth ? ready() : failed();
  else { on(img,'load',ready); on(img,'error',failed); }
})();
