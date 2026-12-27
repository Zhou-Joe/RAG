(() => {
  const t = value => window.FOSI18n?.t(value) || value;
  let draftRequest, currentDesign;

  function hideDrafts(list) {
    const notice = document.createElement('p');
    notice.setAttribute('role', 'alert');
    notice.textContent = t('会话已失效，请重新登录。');
    list.closest('.dg-designer').replaceWith(notice);
  }

  async function pageDrafts(target, push) {
    const list = document.getElementById('dgDraftList');
    if (!list) return;
    draftRequest?.abort();
    const controller = new AbortController();
    draftRequest = controller;
    const timeout = setTimeout(() => controller.abort(), 10000);
    const threads = list.closest('.dg-threads');
    if (!push) threads.open = true;
    list.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(target, {
        headers: {'X-Digest-Drafts': '1'}, cache: 'no-store', signal: controller.signal,
      });
      if (draftRequest !== controller || !list.isConnected || location.pathname !== target.pathname) return;
      if (response.redirected || [401, 403, 404].includes(response.status)) return hideDrafts(list);
      if (!response.ok) throw new Error('Draft history unavailable');
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const fresh = doc.getElementById('dgDraftList');
      if (!fresh) throw new Error('Missing draft history');
      if (draftRequest !== controller || !list.isConnected || location.pathname !== target.pathname) return;
      if (fresh.dataset.user !== list.dataset.user) return hideDrafts(list);
      const focus = list.querySelector('nav a:focus')?.rel;
      if (push && location.href !== target.href) history.pushState(history.state, '', target);
      currentDesign = target;
      threads.querySelector('summary span').textContent = '· ' + fresh.dataset.count;
      list.replaceWith(fresh);
      if (focus) (fresh.querySelector('nav a[rel="' + focus + '"]') || fresh.querySelector('nav a'))?.focus({preventScroll:true});
    } catch {
      if (draftRequest !== controller || !list.isConnected || location.pathname !== target.pathname) return;
      if (!push) history.replaceState(history.state, '', currentDesign);
      window.fosToast?.(t('读取失败，请重试。'), 'err');
    } finally {
      clearTimeout(timeout);
      if (draftRequest === controller) {
        list.removeAttribute('aria-busy');
        draftRequest = null;
      }
    }
  }

  window.addEventListener('popstate', () => {
    if (!currentDesign) return;
    // A submitted design can replace the original "new" URL with a saved draft.
    if (location.pathname !== currentDesign.pathname) return location.reload();
    if (draftRequest || location.search !== currentDesign.search) pageDrafts(new URL(location.href), false);
  });

  function submissionError(response) {
    if (!response) return t('未能取得最新方案，请检查网络后重试。');
    const status = response.status;
    if (response.ok) return t('未收到方案页面，请检查登录状态和应用地址。');
    let reason = '方案服务暂时无法响应，请稍后重试。';
    if (status === 401 || status === 403) reason = '请检查登录状态和跨库分析权限。';
    if (status === 404 || status === 405) reason = '找不到方案提交地址，请重新打开跨库分析页面。';
    if (status === 408 || status === 504) reason = '请求超时，请先查看草稿，避免重复提交。';
    return t(reason) + ' (HTTP ' + status + ')';
  }
  // Compare drafts against the real diagram until the user confirms the plan.
  function bindGraph(page, checkboxes, manual, documents) {
    const graph = page.querySelector('#dgGraph');
    const data = JSON.parse(graph.querySelector('#dgGraphData').textContent);
    const trackers = new Set(data.trackers);
    const target = graph.querySelector('#dgGraphTarget');
    const name = manual.querySelector('[name=name]');
    const proposal = page.querySelector('#dgPlanTitle')?.textContent.trim();
    const sources = graph.querySelector('#dgGraphSources');
    const template = graph.querySelector('#dgGraphNode');
    const notice = graph.querySelector('#dgGraphNotice');
    const toggle = graph.querySelector('#dgGraphToggle');
    const controls = graph.querySelector('#dgGraphControls');
    const add = graph.querySelector('#dgGraphAdd');
    add.addEventListener('click', () => {
      const filter = page.querySelector('#dgFilter');
      page.querySelector('.dg-source-picker').open = true;
      filter.value = '';
      filter.dispatchEvent(new Event('input'));
      filter.focus();
      filter.scrollIntoView({block:'nearest'});
    });
    const states = {added:'待新增', saved:'已关联', changed:'待更新', removed:'待移除', conflict:'关联冲突'};
    toggle.addEventListener('click', () => {
      toggle.setAttribute('aria-expanded', String(toggle.getAttribute('aria-expanded') !== 'true'));
    });
    function showName() {
      const value = manual.hidden ? proposal : name.value.trim();
      target.setAttribute('translate', value ? 'no' : 'yes');
      target.textContent = value || '待命名的结果库';
    }
    function draw(changed) {
      const origin = sources.contains(document.activeElement) ? document.activeElement : null;
      let count = 0, conflict = false, pending = false, focus;
      const list = document.createDocumentFragment();
      for (const input of checkboxes) {
        const id = input.value, saved = data.links[id];
        if (!input.checked && saved !== 'saved') continue;
        const state = !input.checked ? 'removed' : saved === 'saved' && documents.modified(id) ? 'changed' : saved || 'added';
        if (input.checked) count++;
        if (state === 'conflict') conflict = true;
        if (state !== 'saved') pending = true;
        const item = template.content.firstElementChild.cloneNode(true);
        item.dataset.sourceId = id;
        item.dataset.state = state;
        const title = item.querySelector('strong');
        title.id = input.id + '_node';
        title.textContent = input.closest('label').textContent.trim();
        const edit = item.querySelector('.dg-node-edit');
        const change = item.querySelector('.dg-node-toggle');
        edit.setAttribute('aria-describedby', title.id);
        edit.disabled = !input.checked;
        // Let the existing picker own file scopes, cancellation and draft invalidation.
        edit.onclick = () => input.closest('label').parentElement.querySelector('.dg-file-trigger').click();
        change.setAttribute('aria-describedby', title.id);
        change.title = t(input.checked ? '移除依赖' : '恢复依赖');
        change.setAttribute('aria-label', change.title);
        change.querySelector('use').setAttribute('href', input.checked ? '#i-x' : '#i-plus');
        change.onclick = () => input.click();
        const files = documents.count(id);
        item.querySelector('use').setAttribute('href', trackers.has(id) && !files ? '#i-table' : '#i-file-text');
        item.querySelector('small').textContent = files ? '指定文档 · ' + files : trackers.has(id) ? '追踪表' : '文档';
        item.querySelector('.dg-node-state').textContent = states[state];
        if (input === changed) focus = item;
        list.append(item);
      }
      sources.replaceChildren(list);
      if (origin) {
        const button = origin.classList.contains('dg-node-edit') ? '.dg-node-edit' : '.dg-node-toggle';
        (focus?.querySelector(button) || add).focus();
      }
      graph.querySelector('#dgGraphCount').textContent = count;
      notice.classList.toggle('dg-error', conflict);
      notice.textContent = conflict ? '结果库与所选来源已有其他关联，请更换来源或在图谱中处理。'
        : count < 2 ? '请选择至少两个来源知识库。'
        : pending ? '确认方案后，图谱关联才会更新。' : '来源关联与已保存的计划一致。';
      // Scroll just the diagram, keeping the source picker in place.
      if (focus) {
        const canvas = sources.closest('.dg-graph-canvas');
        const bounds = canvas.getBoundingClientRect(), row = focus.getBoundingClientRect();
        if (row.bottom > bounds.bottom) canvas.scrollTop += row.bottom - bounds.bottom + 10;
        else if (row.top < bounds.top) canvas.scrollTop -= bounds.top - row.top + 10;
      }
    }
    graph.hidden = false;
    showName();
    draw();
    name.addEventListener('input', showName);
    return {showName, draw, controls};
  }

  function bindSourceRules(page, checkboxes, documents) {
    const initial = JSON.parse(page.querySelector('#dgSourceRules').textContent);
    const trackers = new Set(JSON.parse(page.querySelector('#dgGraphData').textContent).trackers);
    const slots = new Map();
    const host = page.querySelector('#dgRules');
    function create(box) {
      const id = box.value, rule = initial[id] || {};
      const node = page.querySelector('#dgRuleTemplate').content.firstElementChild.cloneNode(true);
      node.querySelector('summary').textContent = box.closest('label').textContent.trim();
      if (!trackers.has(id)) node.querySelectorAll('[data-tracker]').forEach(el => el.remove());
      const choices = node.querySelector('datalist');
      choices.id = 'dgFields' + id;
      for (const control of node.querySelectorAll('[data-rule]')) {
        const key = control.dataset.rule, value = rule[key];
        control.name = 'source_' + id + '_' + key;
        if (key === 'join_key' || key === 'date_field') control.setAttribute('list', choices.id);
        if (control.type === 'checkbox') control.checked = !!value;
        else if (key === 'columns') control.value = (value || []).join('\n');
        else if (key === 'filters') control.value = Object.entries(value || {}).map(([k,v]) => k+'='+v).join('\n');
        else control.value = value || '';
      }
      const picker = node.querySelector('[data-picker]');
      if (!picker) return node;
      const columns = node.querySelector('[data-rule=columns]');
      picker.addEventListener('change', () => {
        if (!picker.value) return;
        columns.value = [...new Set([...columns.value.split('\n').filter(Boolean), picker.value])].join('\n');
        picker.selectedIndex = 0;
      });
      let loaded = false;
      node.addEventListener('toggle', async () => {
        if (!node.open || loaded) return;
        loaded = true;
        const endpoint = new URL(page.querySelector('#dgDocuments').dataset.url, location.href);
        endpoint.searchParams.set('library', id);
        endpoint.searchParams.set('schema', '1');
        try {
          const response = await fetch(endpoint, {cache:'no-store'});
          if (!response.ok) throw new Error();
          const data = await response.json();
          for (const label of data.fields) choices.append(new Option(label, label));
          for (const label of [...data.fields, ...data.details]) {
            const option = new Option(label, label);
            option.setAttribute('translate', 'no');
            picker.add(option);
          }
        } catch {
          loaded = false;
          window.fosToast?.(t('读取失败，请重试。'), 'err');
        }
      });
      return node;
    }
    return () => {
      for (const box of checkboxes) {
        const id = box.value;
        if (!box.checked || documents.count(id)) {
          slots.get(id)?.remove();
        } else if (!slots.get(id)?.isConnected) {
          if (!slots.has(id)) slots.set(id, create(box));
          host.append(slots.get(id));
        }
      }
    };
  }

  function bind(page) {
    draftRequest?.abort();
    draftRequest = null;
    currentDesign = new URL(location.href);
    page.querySelector('.dg-threads')?.addEventListener('click', event => {
      const link = event.target.closest('#dgDraftList nav a[href]');
      if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
          event.shiftKey || event.altKey || link.target || link.hasAttribute('download')) return;
      const target = new URL(link.href);
      if (target.origin !== location.origin || target.pathname !== location.pathname) return;
      event.preventDefault();
      pageDrafts(target, true);
    });
    const compose = page.querySelector('#dgCompose');
    const checkboxes = [...compose.querySelectorAll('[name=libraries]')];
    const message = compose.elements.message;
    const review = [...page.querySelectorAll('#dgReviewActions button')];
    const original = JSON.parse(page.querySelector('#dgSourceIds').textContent);
    const hint = page.querySelector('#dgWork');
    const messages = page.querySelector('#dgMessages');
    const run = JSON.parse(page.querySelector('#dgActive').textContent);
    const active = run.status === 'running';
    const trails = JSON.parse(page.querySelector('#dgActivity').textContent);
    const state = {detailStates:new Map(),toolDisclosures:new Map(),completedTools:new Set(),
      el(tag, cls, value) {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        if (value != null) node.textContent = value;
        return node;
      }};
    function trail(slot, id, events, status) {
      if (!events?.length || !slot) return;
      const current = slot.querySelector('details');
      if (current) state.detailStates.set(current.dataset.detailKey,current.open);
      const view = window.FosToolTrail({id,events,status},state);
      if (view) slot.replaceChildren(view);
    }
    for (const slot of page.querySelectorAll('[data-dg-trail]')) {
      const index = slot.dataset.dgTrail;
      trail(slot,index,trails[index],'answered');
    }
    const phases = {queued:'正在排队…',model:'正在生成方案…',tools:'正在使用工具…'};
    let lastActivity = '';
    function showActivity(turn) {
      const signature = JSON.stringify([turn.status,turn.events,turn.phase,turn.model_calls]);
      if (signature === lastActivity) return;
      lastActivity = signature;
      const nearBottom = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 70;
      trail(page.querySelector('#dgLiveTrail'),turn.id,turn.events,turn.status);
      if (active) page.querySelector('#dgPhase').textContent = t(phases[turn.phase] || phases.queued);
      if (nearBottom) messages.scrollTop = messages.scrollHeight;
    }
    if (run.id) showActivity(run);
    const url = new URL(compose.getAttribute('action'), location.href);
    async function display(response, action) {
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const fresh = doc.querySelector('.dg-designer');
      const target = fresh?.querySelector('#dgCompose')?.getAttribute('action');
      if (!target) throw new Error('Missing design form');
      const canonical = new URL(target, location.href);
      if (canonical.origin !== location.origin) throw new Error('Invalid form origin');
      if (!page.isConnected) return;
      history.replaceState(null, '', canonical.pathname+canonical.search);
      const expanded = page.querySelector('#dgGraphToggle').getAttribute('aria-expanded');
      fresh.querySelector('#dgGraphToggle').setAttribute('aria-expanded', expanded);
      page.replaceWith(fresh);
      window.FOSI18n?.render(fresh);
      bind(fresh);
      const focus = fresh.querySelector('.dg-error,[aria-invalid=true]') ||
        fresh.querySelector(action === 'preview' ? '#dgPreviewTitle' : '#dgPlanTitle') ||
        fresh.querySelector('#id_message');
      focus?.focus({preventScroll:true});
      if (focus && (action === 'preview' || focus.matches('.dg-error,[aria-invalid=true]'))) {
        focus.scrollIntoView({block:'nearest'});
      }
    }
    async function poll() {
      if (!page.isConnected) return;
      let response;
      try {
        const status = new URL(url);
        status.searchParams.set('activity','1');
        response = await fetch(status,{cache:'no-store',signal:AbortSignal.timeout(12000)});
        if (!response.ok) throw new Error('Activity unavailable');
        const {turn} = await response.json();
        if (!page.isConnected) return;
        if (turn.status !== 'running' || turn.id !== run.id) {
          response = await fetch(url,{cache:'no-store'});
          await display(response,'talk');
          return;
        }
        showActivity(turn);
        hint.textContent = '';
        setTimeout(poll, 900);
      } catch {
        if (!page.isConnected) return;
        hint.textContent = submissionError(response);
        if (!response || response.status >= 500) setTimeout(poll, 3000);
      }
    }
    async function control(button, action) {
      if (button.disabled) return;
      button.disabled = true;
      const data = new FormData();
      for (const field of ['csrfmiddlewaretoken','revision']) data.set(field,compose.elements.namedItem(field).value);
      data.set('action',action);
      if (run.id) data.set('run',run.id);
      let response;
      try {
        response = await fetch(url,{method:'POST',body:data});
        await display(response,action);
      } catch {
        hint.textContent = submissionError(response);
        button.disabled = false;
      }
    }
    page.querySelector('#dgStop')?.addEventListener('click',e=>control(e.currentTarget,'cancel'));
    page.querySelector('#dgClear')?.addEventListener('click',e=>{
      if (confirm(t('清空当前对话并放弃未确认的修改？已保存的计划和记录会保留。'))) control(e.currentTarget,'clear');
    });
    if (active) setTimeout(poll, 300);
    function resize() {
      message.style.height = 'auto';
      message.style.height = Math.min(150, Math.max(42,message.scrollHeight)) + 'px';
    }
    message.addEventListener('input',resize);
    requestAnimationFrame(() => {
      if (!page.isConnected) return;
      resize();
      // A clarification can follow a proposal. Keep the latest reply in view in that case.
      const target = messages.querySelector('.dg-error') || messages.querySelector('#dgPreview') ||
        messages.querySelector('#dgPending') || messages.querySelector('[data-dg-current]') ||
        messages.querySelector('.cx-turn:last-of-type');
      if (target) messages.scrollTop += target.getBoundingClientRect().top - messages.getBoundingClientRect().top - 12;
    });
    let busy = false;
    const manual = page.querySelector('#dgManual'), chat = page.querySelector('#dgChat');
    const mode = page.querySelector('#dgMode');
    const documents = window.bindDigestDocuments(page, checkboxes, input => {
      graph.draw(input);
      changed();
    });
    const graph = bindGraph(page, checkboxes, manual, documents);
    const syncRules = bindSourceRules(page, checkboxes, documents);
    function edit(open) {
      if (open) page.querySelector('.dg-source-picker').open = false;
      manual.hidden = manual.disabled = !open;
      chat.hidden = chat.disabled = open;
      compose.elements.namedItem('action').value = open ? 'manual' : 'talk';
      mode.setAttribute('aria-expanded', String(open));
      mode.textContent = t(open ? '返回设计对话' : '手动编辑方案');
      graph.showName();
      changed();
      (open ? manual.querySelector('input') : message).focus();
    }
    mode.addEventListener('click', () => edit(manual.hidden));
    function changed() {
      if (!manual.hidden) syncRules();
      const selected = checkboxes.filter(input => input.checked);
      page.querySelector('#dgSelected').textContent = selected.length;
      const dirty = !manual.hidden || message.value.trim() || selected.length !== original.length ||
        selected.some(input => !original.includes(input.value) || documents.changed(input.value));
      for (const button of review) button.disabled = busy || !!dirty;
      return dirty;
    }
    compose.addEventListener('input', changed);
    page.querySelector('#dgFilter').addEventListener('input', event => {
      const text = event.target.value.trim().toLocaleLowerCase();
      for (const input of checkboxes) {
        const label = input.closest('label');
        label.parentElement.hidden = !label.textContent.toLocaleLowerCase().includes(text);
      }
      page.querySelector('#dgNoMatch').hidden = !text || checkboxes.some(input => !input.closest('label').parentElement.hidden);
    });
    page.querySelector('[data-dg-example]')?.addEventListener('click', () => {
      message.value = t('每天早上八点对比收入库和成本库，按项目各写一行，列出收入、成本和差额。');
      resize(); message.focus(); changed();
    });
    page.querySelector('#dgCorrect')?.addEventListener('click', event => {
      event.preventDefault(); edit(false);
    });
    message.addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && !active) {
        event.preventDefault();
        compose.requestSubmit();
      }
    });
    const buttons = [...page.querySelectorAll('form button')].filter(button => !button.disabled);
    function ready() {
      busy = false; page.removeAttribute('aria-busy');
      graph.controls.disabled = active;
      for (const button of buttons) button.disabled = false;
      changed();
    }
    for (const form of page.querySelectorAll('form')) form.addEventListener('submit', async event => {
      if (busy || active) { event.preventDefault(); return; }
      if (form !== compose && changed()) { event.preventDefault(); return; }
      const action = form.elements.namedItem('action').value;
      const data = new FormData(form);
      if ((action === 'manual' || action === 'talk') && data.getAll('libraries').length < 2) {
        event.preventDefault();
        page.querySelector('.dg-source-picker').open = true;
        hint.textContent = t('请选择至少两个来源知识库。');
        return;
      }
      busy = true; page.setAttribute('aria-busy','true');
      graph.controls.disabled = true;
      for (const button of buttons) button.disabled = true;
      hint.classList.remove('dg-error');
      hint.textContent = t({manual:'正在保存方案…',talk:'EnGenie 正在设计方案…',preview:'正在读取来源并预览，不会写入记录…',apply:'正在保存方案…'}[action]);
      if (action === 'preview' || action === 'apply') form.append(hint);
      if (action === 'apply' || !window.fetch) return;
      event.preventDefault();
      // Keep the message visible while the model is working; the server owns the revision and transcript.
      const editables = [...compose.querySelectorAll('textarea,input:not([type=hidden]),select')];
      for (const field of editables) field.disabled = true;
      let response;
      try {
        response = await fetch(form.getAttribute('action'), {
          method:'POST', body:data, credentials:'same-origin',
          headers:action === 'talk' ? {'X-Digest-Background':'1'} : {}
        });
        if (response.status === 202) {
          const target = new URL((await response.json()).url, location.href);
          if (target.origin !== location.origin) throw new Error('Invalid draft URL');
          history.replaceState(null,'',target.pathname+target.search);
          response = await fetch(target,{cache:'no-store'});
        }
        await display(response,action);
      } catch {
        for (const field of editables) field.disabled = false;
        ready();
        hint.classList.add('dg-error');
        hint.textContent = submissionError(response);
        hint.scrollIntoView({block:'nearest'});
      }
    });
    ready();
  }
  const page = document.querySelector('.dg-designer');
  if (page) bind(page);
  window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
})();
