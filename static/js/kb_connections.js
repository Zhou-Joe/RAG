/* 已确认的库间关系。路径按当前账号收到的节点和边计算。 */
export function connectedComponents(nodes, links) {
  const neighbors = new Map(nodes.map(node => [node.slug, new Set()]));
  for (const {left, right} of links) {
    if (left === right || !neighbors.has(left) || !neighbors.has(right)) continue;
    neighbors.get(left).add(right);
    neighbors.get(right).add(left);
  }
  const seen = new Set(), groups = [];
  for (const {slug} of nodes) {
    if (seen.has(slug)) continue;
    const group = [slug];
    seen.add(slug);
    for (let i = 0; i < group.length; i++) {
      for (const neighbor of neighbors.get(group[i])) {
        if (!seen.has(neighbor)) { seen.add(neighbor); group.push(neighbor); }
      }
    }
    groups.push(group);
  }
  return groups;
}

export function shortestPath(nodes, links, types, start, end, directedOnly = false) {
  const adjacent = new Map(nodes.map(node => [node.slug, []]));
  if (!adjacent.has(start) || !adjacent.has(end)) return null;
  for (const link of links) {
    if (!adjacent.has(link.left) || !adjacent.has(link.right)) continue;
    adjacent.get(link.left).push({from: link.left, to: link.right, link, reverse: false});
    if (!directedOnly || !types[link.kind].directed) {
      adjacent.get(link.right).push({from: link.right, to: link.left, link, reverse: true});
    }
  }
  const visited = new Map([[start, null]]), queue = [start];
  for (let i = 0; i < queue.length && !visited.has(end); i++) {
    for (const step of adjacent.get(queue[i])) {
      if (visited.has(step.to)) continue;
      visited.set(step.to, step);
      queue.push(step.to);
    }
  }
  if (!visited.has(end)) return null;
  const path = [];
  for (let slug = end; slug !== start; slug = visited.get(slug).from) path.push(visited.get(slug));
  return path.reverse();
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function literal(text) {
  const value = element('span', '', text);
  value.translate = false;
  return value;
}
function button(label, action, className = 'btn sm outline') {
  const node = element('button', className, label);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}
function fillSelect(select, nodes, empty) {
  const previous = select.value;
  select.replaceChildren();
  if (empty) select.add(new Option(empty, ''));
  for (const node of nodes) {
    const option = new Option(node.name, node.slug);
    option.translate = false;
    select.add(option);
  }
  if (nodes.some(node => node.slug === previous)) select.value = previous;
}

async function init(root) {
  const {BubbleCanvas} = await import('./kb_connection_canvas.js?v=20261201');
  const get = id => document.getElementById(id);
  const focus = get('klFocus'), start = get('klStart'), end = get('klEnd'), route = get('klPath');
  const dialog = get('klDialog'), form = get('klForm'), left = get('klLeft'), right = get('klRight');
  const kind = get('klKind'), summary = get('klSummary'), error = get('klError');
  let state, nodes, editable, inspectedState, inspectedSlug, edit = null, proposed = null, suggestionsVersion = 0, searchedPath = false;

  const graph = new BubbleCanvas({host: get('klCanvas'), onSelect: inspect,
    onConnect: (source, target) => openEditor(source, target),
    onEdit: id => { const link = state.links.find(row => row.id === id); if (link?.can_edit) openEditor(link.left, link.right); },
    onInspect: inspectEdge,
    onClearPath: () => { searchedPath = false; route.replaceChildren(); },
    onClearSearch: () => {
      const search = get('klSearch');
      if (search.value) { search.value = ''; paintFilter(); }
    }
  });

  async function request(url, body) {
    const options = {headers: {Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest'}};
    if (body) {
      options.method = 'POST';
      options.headers['Content-Type'] = 'application/json';
      options.headers['X-CSRFToken'] = form.elements.csrfmiddlewaretoken.value;
      options.body = JSON.stringify(body);
    }
    const response = await fetch(url, options);
    const data = await response.json().catch(() => null);
    if (!response.ok || !data?.ok) {
      const failure = new Error(data?.message || '无法读取关联，请重试。');
      failure.status = response.status;
      throw failure;
    }
    return data;
  }

  function relation(from, to, label) {
    const line = element('span', 'kl-sentence');
    line.append(literal(nodes.get(from).name), element('small', 'kl-predicate', label), literal(nodes.get(to).name));
    return line;
  }
  function evidence(reasons) {
    const list = element('ul', 'kl-reasons');
    for (const reason of reasons || []) {
      const row = element('li');
      if (reason.signal === 'object') {
        row.append(element('span', '', '两库原文均已确认该对象'), literal(reason.value));
        for (const source of reason.sources) {
          const anchor = element('a');
          anchor.href = root.dataset.fact.replace('__fact__', encodeURIComponent(source.ref)) + '?v=' + encodeURIComponent(source.version);
          anchor.append(literal(nodes.get(source.kb).name)); row.append(' ', anchor);
        }
      } else if (reason.signal === 'mention') {
        row.append(literal(nodes.get(reason.source).name), element('span', '', '的库说明提到了'), literal(nodes.get(reason.target).name));
        const quote = element('blockquote', 'kl-excerpt'); quote.append(literal(reason.excerpt)); row.append(quote);
      } else if (reason.signal === 'field') {
        row.append(element('span', '', '两库均有可见标识字段'), literal(reason.left));
        if (reason.left !== reason.right) row.append(' / ', literal(reason.right));
      } else {
        row.append(element('span', '', '两库名称含相同编号'), literal(reason.value));
      }
      list.append(row);
    }
    return list;
  }
  function planLink(link) {
    const action = element('a', 'btn sm outline', '查看跨库计划');
    action.href = link.plan_url;
    return action;
  }
  function linkRow(link, origin) {
    const reverse = origin === link.right, type = state.types[link.kind];
    const row = element('div', 'kl-connection-row'), body = element('div', 'kl-link-body');
    row.dataset.kind = link.kind;
    const from = reverse ? link.right : link.left, to = reverse ? link.left : link.right;
    body.append(relation(from, to, reverse ? type.inverse : type.label));
    if (link.summary) body.append(['digest','tracker_reference'].includes(link.basis) ? element('span', '', link.summary) : literal(link.summary));
    if (link.plan_url) body.append(planLink(link));
    if (link.basis === 'confirmed') body.append(evidence(link.reasons));
    if (link.basis === 'changed') body.append(element('small', 'kl-stale', '当前无法复核确认时的依据'));
    const actions = element('div', 'kl-row-actions');
    if (origin) actions.append(button('定位', () => choose(to)));
    if (link.can_edit) {
      actions.append(button('编辑', () => openEditor(link.left, link.right)), button('删除', () => remove(link), 'kl-delete-link'));
    }
    row.append(body, actions);
    return row;
  }
  async function loadSuggestions(slug, offset = 0) {
    const sequence = ++suggestionsVersion, box = get('klSuggestions');
    if (!offset) box.textContent = '正在查找关联建议…';
    else box.querySelector('[data-more]')?.remove();
    try {
      const url = new URL(root.dataset.suggestions.replace('__slug__', encodeURIComponent(slug)), location.href);
      if (offset) url.searchParams.set('offset', offset);
      const data = await request(url);
      if (sequence !== suggestionsVersion) return;
      if (!offset) box.replaceChildren();
      for (const proposal of data.suggestions) {
        const row = element('div', 'kl-suggestion');
        row.append(relation(proposal.left, proposal.right, state.types[proposal.kind].label), evidence(proposal.reasons),
          button('审核建议', () => openEditor(proposal.left, proposal.right, proposal)));
        box.append(row);
      }
      if (!data.total) box.textContent = '当前没有可复核的关联建议。';
      if (data.next_offset !== null) {
        const more = button('更多建议', () => loadSuggestions(slug, data.next_offset));
        more.dataset.more = ''; box.append(more);
      }
    } catch (failure) {
      if (sequence === suggestionsVersion) {
        box.replaceChildren(element('span', '', failure.message), button('重试', () => loadSuggestions(slug)));
      }
    }
  }
  function inspectEdge(id) {
    const panel = get('klEdgePanel'), link = state?.links.find(row => row.id === id);
    panel.hidden = !link;
    get('klFocusPicker').hidden = Boolean(link);
    panel.closest('aside').setAttribute('aria-label', link ? '关联详情' : '知识库详情');
    if (!link) {
      get('klSelection').hidden = !graph.selected;
      get('klNeighborPanel').hidden = !graph.selected;
      get('klSuggestPanel').hidden = !nodes.get(graph.selected)?.can_edit || editable.length < 2;
      return;
    }
    get('klSelection').hidden = get('klNeighborPanel').hidden = get('klSuggestPanel').hidden = true;
    panel.dataset.kind = link.kind;
    const type = state.types[link.kind], heading = element('div', 'kl-edge-heading');
    heading.append(element('h3', '', '关联详情'), element('span', 'kl-predicate', type.label));
    const endpoints = element('div', 'kl-endpoints');
    for (const slug of [link.left, link.right]) {
      const library = nodes.get(slug);
      const label = type.directed ? (slug === link.left ? '起点' : '终点') : (library.category === 'business' ? '业务数据' : '手册库');
      const control = button('', () => choose(slug), 'kl-endpoint'), text = element('span');
      const name = element('strong', '', library.name); name.translate = false;
      text.append(element('small', '', label), name);
      control.append(element('i'), text); endpoints.append(control);
    }
    const back = button('返回知识库详情', () => {
      graph.selectEdge(null); focus.focus({preventScroll: true});
    }, 'kl-inspector-back');
    panel.replaceChildren(back, heading, endpoints);
    if (link.summary) {
      const note = element('p', 'kl-edge-note', link.summary); note.translate = ['digest','tracker_reference'].includes(link.basis); panel.append(note);
    }
    const basis = {tracker_reference:'追踪表登记参考', digest: 'EnGenie Digest 自动建立', confirmed: '依据已复核', changed: '依据有变化'}[link.basis] || '手动建立';
    panel.append(element('p', 'kl-edge-basis', basis));
    if (link.plan_url) panel.append(planLink(link));
    if (link.basis === 'confirmed') panel.append(evidence(link.reasons));
    if (link.can_edit) {
      const actions = element('div', 'kl-row-actions');
      actions.append(button('编辑', () => openEditor(link.left, link.right)), button('删除', () => remove(link), 'kl-delete-link'));
      panel.append(actions);
    }
    if(matchMedia('(max-width: 820px)').matches)panel.scrollIntoView({block:'nearest'});
  }
  function inspect(slug, reveal) {
    get('klEdgePanel').hidden = true;
    get('klFocusPicker').hidden = false;
    focus.closest('aside').setAttribute('aria-label', '知识库详情');
    focus.value = slug;
    if (reveal && matchMedia('(max-width: 820px)').matches) focus.scrollIntoView({block: 'center'});
    if (inspectedState === state && inspectedSlug === slug) return;
    inspectedState = state; inspectedSlug = slug; ++suggestionsVersion;
    const box = get('klNeighbors');
    get('klNeighborPanel').hidden = false;
    const neighbors = state.links.filter(link => link.left === slug || link.right === slug);
    box.replaceChildren(...neighbors.map(link => linkRow(link, slug)));
    if (!neighbors.length) box.textContent = '尚无已确认的关联。';
    const suggest = nodes.get(slug).can_edit && editable.length > 1;
    get('klSuggestPanel').hidden = !suggest;
    if (suggest) void loadSuggestions(slug);
  }
  function choose(slug) {
    if (!nodes.has(slug)) return;
    graph.select(slug);
    const neighbors = state.links.filter(link => link.left === slug || link.right === slug);
    graph.fit([slug, ...neighbors.map(link => link.left === slug ? link.right : link.left)]);
  }
  function paintFilter() {
    const query = get('klSearch').value.trim().toLocaleLowerCase();
    const matched = graph.setQuery(query), list = get('klLinkList');
    const shown = state.links.filter(link => [nodes.get(link.left).name, nodes.get(link.right).name,
      link.summary, graph.relationTerms(link)].join(' ').toLocaleLowerCase().includes(query));
    list.replaceChildren(...shown.map(link => linkRow(link)));
    get('klRelationCount').textContent = String(shown.length);
    get('klRelationDetails').hidden = !state.links.length;
    get('klStatus').textContent = query && !matched && state.nodes.length ? '没有匹配的知识库或关系说明。' : '';
  }
  function paint(data) {
    get('klEdgePanel').hidden=true;
    const previous = focus.value || root.dataset.focus;
    state = data; nodes = new Map(data.nodes.map(node => [node.slug, node]));
    editable = data.nodes.filter(node => node.can_edit);
    get('klCreate').hidden = editable.length < 2;
    focus.closest('aside').hidden = !data.nodes.length;
    get('klPathForm').closest('section').hidden = data.nodes.length < 2;
    get('klSearch').disabled = !data.nodes.length;
    fillSelect(focus, data.nodes, '选择知识库');
    fillSelect(start, data.nodes, '选择起点'); fillSelect(end, data.nodes, '选择终点');
    const components = connectedComponents(data.nodes, data.links);
    get('klCounts').textContent = data.nodes.length + ' 个知识库 · ' + data.links.length + ' 条关联 · ' +
      components.filter(group => group.length > 1).length + ' 个关联群';
    graph.types = data.types;
    graph.setData(data.nodes, data.links, components);
    paintFilter();
    const initial = nodes.has(previous) ? previous : graph.defaultFocus;
    if (initial) {
      if (root.dataset.focus === initial && !inspectedState) choose(initial); else graph.select(initial, false, false);
      if (!start.value) start.value = initial;
    } else {
      ++suggestionsVersion;
      get('klNeighborPanel').hidden = get('klSuggestPanel').hidden = true;
    }
    if (searchedPath) showPath();
  }
  function showPath() {
    route.replaceChildren(); graph.highlightPath([]);
    if (!start.value || !end.value) return;
    searchedPath = true;
    if (start.value === end.value) { route.textContent = '请选择两个不同的知识库。'; return; }
    const steps = shortestPath(state.nodes, state.links, state.types, start.value, end.value, get('klDirected').checked);
    if (!steps) { route.textContent = '当前可见关联中没有连接这两个库的路径。'; return; }
    const list = element('ol', 'kl-route');
    for (const step of steps) {
      const li = element('li');
      const node = button('', () => choose(step.to), 'kl-route-step'), type = state.types[step.link.kind];
      node.append(relation(step.from, step.to, step.reverse ? type.inverse : type.label));
      li.append(node); list.append(li);
    }
    route.append(list);
    graph.highlightPath(steps.map(step => step.link.id));
    graph.fit([start.value, ...steps.map(step => step.to)]);
  }

  function currentLink() {
    return state.links.find(link => link.basis !== 'tracker_reference' &&
      ((link.left === left.value && link.right === right.value) || (link.right === left.value && link.left === right.value)));
  }
  function matchesProposal() {
    return proposed && proposed.kind === kind.value &&
      (!state.types[kind.value].directed || (proposed.left === left.value && proposed.right === right.value));
  }
  function preview() {
    get('klEvidence').hidden = !matchesProposal();
    get('klDialogTitle').textContent = edit ? '编辑知识库关联' : matchesProposal() ? '审核关联建议' : '连接知识库';
    get('klReading').replaceChildren(relation(left.value, right.value, state.types[kind.value].label));
  }
  function populatePair(source, target, candidate) {
    left.value = source; right.value = target;
    edit = currentLink() || null; proposed = edit ? null : candidate;
    if (edit) { left.value = edit.left; right.value = edit.right; }
    kind.value = edit?.kind || proposed?.kind || 'related';
    summary.value = edit?.summary || '';
    get('klEvidence').replaceChildren(...(proposed ? [evidence(proposed.reasons)] : []));
    preview();
  }
  function openEditor(source, target, candidate = null) {
    if (editable.length < 2) return;
    const first = source || editable[0].slug;
    const second = target || editable.find(node => node.slug !== first)?.slug;
    if (!nodes.get(first)?.can_edit || !nodes.get(second)?.can_edit) return;
    fillSelect(left, editable); fillSelect(right, editable);
    kind.replaceChildren(...Object.entries(state.types).map(([key, type]) => new Option(type.label, key)));
    left.disabled = right.disabled = Boolean(source && target);
    error.hidden = true;
    populatePair(first, second, candidate);
    dialog.showModal();
    kind.focus();
  }
  function pairChanged(changed, other) {
    if (changed.value === other.value) other.value = editable.find(node => node.slug !== changed.value).slug;
    populatePair(left.value, right.value, null);
  }
  async function refreshConflict(failure) {
    if (failure.status === 409 || failure.status === 404) {
      if (dialog.open) dialog.close();
      await reload();
    }
  }
  async function reload() {
    try { paint(await request(root.dataset.url)); }
    catch (failure) {
      get('klStatus').replaceChildren(element('span', '', failure.message), button('重试', reload));
    }
  }
  async function remove(link) {
    const confirmed = window.fosConfirm ? await window.fosConfirm({title: '删除知识库关联', message: '删除这条知识库关联？',
      confirmText: '删除关联', danger: true}) : window.confirm('删除这条知识库关联？');
    if (!confirmed) return;
    try { paint(await request(root.dataset.url, {action: 'delete', id: link.id, version: link.version})); }
    catch (failure) { await refreshConflict(failure); get('klStatus').textContent = failure.message; }
  }
  root.addEventListener('click', event => {
    const connect = event.target.closest('[data-kb-connect]');
    if (connect) openEditor(connect.dataset.kbConnect);
    const editButton = event.target.closest('button[data-link-edit]');
    if (editButton) graph.onEdit(Number(editButton.dataset.linkEdit));
    const deleteButton = event.target.closest('button[data-link-delete]');
    if (deleteButton) { const link = state.links.find(row => row.id === Number(deleteButton.dataset.linkDelete)); if (link) void remove(link); }
  });
  focus.addEventListener('change', () => { if (focus.value) choose(focus.value); else if (graph.selected) focus.value = graph.selected; });
  get('klSearch').addEventListener('input', () => { if (state) paintFilter(); });
  get('klPathForm').addEventListener('submit', event => { event.preventDefault(); showPath(); });
  for (const input of [start, end, get('klDirected')]) input.addEventListener('change', () => { if (searchedPath) showPath(); });
  left.addEventListener('change', () => pairChanged(left, right));
  right.addEventListener('change', () => pairChanged(right, left));
  kind.addEventListener('change', preview);
  get('klSwap').addEventListener('click', () => { const prior = left.value; left.value = right.value; right.value = prior; preview(); });
  get('klCancel').addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => graph.clearDraft());
  get('klZoomIn').addEventListener('click', () => graph.zoomBy(1.2));
  get('klZoomOut').addEventListener('click', () => graph.zoomBy(1 / 1.2));
  get('klFit').addEventListener('click', () => graph.focusGroup(get('klClusterChips').firstElementChild));
  const workspace=get('klWorkspace'), expand=get('klExpand');
  function expandWorkspace(active) {
    workspace.classList.toggle('is-expanded',active);document.body.classList.toggle('kl-map-expanded',active);
    workspace.setAttribute('role',active?'dialog':'region');
    if(active)workspace.setAttribute('aria-modal','true');else workspace.removeAttribute('aria-modal');
    expand.setAttribute('aria-pressed',String(active));
    const label=active?'收起工作区':'展开工作区';expand.title=label;expand.setAttribute('aria-label',label);
    requestAnimationFrame(()=>graph.fit(graph.focusSlugs));
  }
  workspace.addEventListener('keydown', event => {
    if (event.key !== 'Tab' || dialog.open || !workspace.classList.contains('is-expanded')) return;
    const controls = [...workspace.querySelectorAll('input,select,button,a[href],[tabindex]')]
      .filter(control => !control.disabled && control.tabIndex >= 0 && control.getClientRects().length);
    const first = controls[0], last = controls.at(-1);
    if (event.shiftKey && event.target === first) { event.preventDefault(); last?.focus(); }
    if (!event.shiftKey && event.target === last) { event.preventDefault(); first?.focus(); }
  });
  expand.addEventListener('click',()=>expandWorkspace(!workspace.classList.contains('is-expanded')));
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&workspace.classList.contains('is-expanded')&&!dialog.open){expandWorkspace(false);expand.focus();}});
  get('klArrange').addEventListener('click', () => graph.arrange());
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const save = get('klSave');
    if (save.disabled) return;
    save.disabled = true; error.hidden = true;
    const payload = {action: 'save', left: left.value, right: right.value, kind: kind.value, summary: summary.value.trim()};
    if (edit) payload.version = edit.version;
    else if (matchesProposal()) payload.stamp = proposed.stamp;
    else payload.create_only = true;
    try {
      const updated = await request(root.dataset.url, payload);
      dialog.close(); paint(updated); window.fosToast?.('知识库关联已保存', 'ok');
    } catch (failure) {
      await refreshConflict(failure);
      if (dialog.open) { error.textContent = failure.message; error.hidden = false; }
      else get('klStatus').textContent = failure.message;
    } finally { save.disabled = false; }
  });
  graph.setVisible(true);
  await reload();
}
if (typeof document !== 'undefined') {
  const root = document.getElementById('kbConnections');
  if (root) init(root).catch(() => { document.getElementById('klStatus').textContent = '无法读取关联，请重试。'; });
}
