/* Both floating and docked Q&A share this view. Keep the thread, input and files mounted. */
(() => {
  'use strict';
  const get = id => document.getElementById(id);
  const menu = get('chatTaskMenu'), pane = get('chatAutomation');
  if (!menu || !pane) return;
  const container = get('chatTaskFrame'), progress = get('chatTaskProgress');
  const labels = {collect:'自动采集', delivery:'投递计划', collect_deliver:'采集并投递', cross:'跨库分析追踪表'};
  const tr = s => window.FOSI18n?.t(s) || s;
  const root = new URL((window.APP_BASE || '') + '/kb/', location.origin);
  const links = new Map([...menu.querySelectorAll('[data-kind]')].map(a=>[a.dataset.kind,a]));
  const chat = document.querySelector('.qa-main>.chat-col');
  let active = null, originControl = null, listRequest = 0;
  function destination(value) {
    let url;
    try { url = new URL(value, location.href); } catch { return null; }
    if (url.origin !== root.origin || !url.pathname.startsWith(root.pathname)) return null;
    const path = url.pathname.slice(root.pathname.length);
    if (!/^(?:feeds\/builder|reports\/digest|reports\/digest\/libraries\/(?:design(?:\/[0-9a-f-]+)?|[0-9a-f-]+\/design)|manage\/[^/]+\/tracker\/delivery)\/$/i.test(path)) return null;
    url.searchParams.set('embed','1');
    return url;
  }
  function kindFor(url) {
    if (url.searchParams.get('mode')==='collect_deliver') return 'collect_deliver';
    if (url.pathname.includes('/libraries/')) return 'cross';
    if (url.pathname.includes('/digest/') || url.pathname.endsWith('/delivery/') || url.searchParams.get('edit')==='digest') return 'delivery';
    return 'collect';
  }
  function sizeForDesign(designing) {
    if (window.parent !== window) {
      parent.postMessage({type:'rag-chat:designer', visible:designing && !pane.hidden}, location.origin);
    }
  }
  function back(focus=true) {
    if (pane.hidden) return false;
    pane.hidden=true;
    sizeForDesign(false);
    chat.inert=false;
    current?.refresh();
    if (focus) (originControl?.isConnected ? originControl : get('input')).focus();
    return true;
  }
  function show(kind) {
    if(menu.open)menu.close();
    if (pane.hidden) originControl = document.activeElement;
    pane.hidden=false;
    sizeForDesign(kind==='cross');
    chat.inert=true;
    get('chatTaskBack').focus();
  }
  function open(value, opts={}) {
    const url = destination(value);
    if (!url) return;
    const kind=opts.kind || kindFor(url);
    const key = opts.answer ? 'turn-'+opts.answer : url.href + ':' + kind;
    // Explicit resumes can reuse the open frame. A New action must never edit a submitted task.
    if(active?.key===key && !active.failed && (opts.answer || opts.draft || active.dirty)){
      show(active.kind);return;
    }
    if(active?.dirty && !confirm(tr('切换任务会清空未发送的内容，继续吗？')))return;
    show(kind);
    const frame=document.createElement('iframe');
    frame.title = tr(labels[kind]);
    frame.setAttribute('allow','clipboard-write');
    get('chatTaskHeading').textContent=frame.title;
    progress.textContent=tr('正在打开任务…');
    progress.hidden=false;
    active = {frame,key,kind,answer:opts.answer, text:opts.text || '', draft:opts.draft, button:opts.button};
    frame.addEventListener('load',()=>{
      if(frame!==active?.frame)return;
      const doc=frame.contentDocument;
      if(!doc?.body?.classList.contains('automation-embedded')){
        frame.hidden=true;
        progress.hidden=false;
        active.failed=true;
        progress.textContent=tr('无法打开任务，请检查登录状态和知识库权限。');
        return;
      }
      progress.hidden=true;
      frame.hidden=false;
      const here=destination(frame.contentWindow.location.href);
      if(!here)return;
      doc.documentElement.dataset.theme=document.documentElement.dataset.theme || 'light';
      if (doc.querySelector('.digest-sources'))return;
      if (doc.querySelector('.dg-designer')) {
        if (active.kind!=='cross') sizeForDesign(true);
        active.kind='cross';
      }
      if (doc.querySelector('[data-tracker-plan]'))active.kind='delivery';
      const title=doc.querySelector('[data-tracker-plan] .page-back')?.textContent.trim();
      get('chatTaskHeading').textContent=tr(labels[active.kind])+(title?' · '+title:'');
      frame.contentWindow.postMessage({type:'automation:setup',kind:active.kind,
        answer:active.draft ? null : active.answer,text:active.draft ? '' : active.text},location.origin);
      active.text='';
    });
    frame.src=url.href;
    container.replaceChildren(frame);
  }
  function start(kind,opts={}) {
    const link=links.get(kind);
    if(!link)return;
    const url=new URL(opts.draft ? links.get('collect').href : link.href);
    if(opts.draft && kind==='cross'){
      url.pathname=new URL(links.get('cross').href).pathname+encodeURIComponent(opts.draft)+'/';
    }else if(opts.draft)url.searchParams.set('draft',opts.draft);
    else if(kind==='cross'||kind==='delivery'){
      const scope=new URL(get('chatDigestLink').href).searchParams.get('kb');
      if(scope)url.searchParams.set('kb',scope);
    }
    open(url.href,{...opts,kind});
  }
  function element(tag, text, className) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text != null) el.textContent = text;
    return el;
  }
  function button(label, onClick, primary=false) {
    const el = element('button', tr(label), primary ? 'btn primary sm' : 'btn outline sm');
    el.type = 'button';
    el.addEventListener('click', onClick);
    return el;
  }
  function schedule(spec) {
    if (spec.mode === 'manual') return tr('仅按需发送');
    if (spec.mode === 'after_collection') return tr('采集成功后发送');
    const cron = spec.cron || '0 * * * *';
    let label = cron;
    const daily = /^(\d+) (\d+) \* \* (\*|1-5)$/.exec(cron);
    if (daily) label = tr(daily[3] === '*' ? '每天' : '工作日') + ' ' + daily[2].padStart(2,'0') + ':' + daily[1].padStart(2,'0');
    if (cron === '0 * * * *') label = tr('每小时');
    return label + ' · ' + (spec.timezone || 'Asia/Shanghai');
  }
  function preview(body, job, report) {
    const spec = job.spec || {}, preview = job.preview || {};
    const title = spec.title || spec.name || job.kb_name;
    if (title) body.append(element('p', title, 'chat-task-title'));
    const meta = [];
    if (report) {
      const delivery = job.report_delivery || preview.delivery || spec.delivery;
      const channels = {wechat:'个人微信',desktop:'桌面 EnGenie',email:'邮件',teams:'Teams'};
      if (channels[delivery?.kind]) meta.push(tr(channels[delivery.kind]));
      if (spec.schedule) meta.push(schedule(spec.schedule));
      if (spec.digest?.enabled) meta.push('EnGenie Digest');
    } else {
      // Never echo a raw API URL, credentials or the generated connector program.
      if (job.mcp_name) meta.push(job.mcp_name);
      else if (spec.url) {
        try { meta.push(new URL(spec.url).host); } catch { /* no public origin */ }
      }
      meta.push(schedule(spec),tr(job.ingest_mode === 'documents' ? '保存为文档' : '写入追踪表'),
                tr(spec.write_mode === 'upsert' ? '按 ID 更新' : '追加记录'));
    }
    body.append(element('p', meta.join(' · '), 'chat-task-info'));
    if (report && spec.trigger?.condition) body.append(window.ReportTriggerUI.render(spec.trigger, preview.trigger_evaluation));
    if (spec.digest?.enabled) {
      const summary = preview.digest_preview?.text || spec.digest.instructions;
      if (summary) body.append(element('p',summary.slice(0,450)));
    }
    if (preview.warning) body.append(element('p',preview.warning));
    const columns = report ? preview.headers : spec.body_fields?.map(field=>field.label);
    if (columns?.length) body.append(element('p',columns.join(' · '),'chat-task-info'));
    const first = preview.preview?.[0];
    const values = report ? first : first?.fields;
    if (values && columns?.length) {
      const details = element('details');
      const dl = element('dl');
      dl.translate = false;
      for (const key of columns.slice(0,12)) {
        dl.append(element('dt',key),element('dd',String(values[key] ?? '—').slice(0,150)));
      }
      details.append(element('summary',tr('查看样例')+(preview.items == null ? '' : ' · '+preview.items)),dl);
      body.append(details);
    }
  }
  async function request(url, dataToSend) {
    const headers = {'Accept':'application/json', 'X-Requested-With':'XMLHttpRequest'};
    const opts = {headers,cache:'no-store',redirect:'error',signal:AbortSignal.timeout(20000)};
    if (dataToSend) {
      headers['X-CSRFToken'] = window.FosAsk.getCSRFToken();
      headers['Content-Type'] = 'application/json';
      opts.method = 'POST';
      opts.body = JSON.stringify(dataToSend);
    }
    const response = await fetch(url,opts);
    const data = await response.json().catch(()=>null);
    if (!response.ok || !data?.ok) throw new Error(data?.message || data?.error || tr('无法读取任务，请刷新重试。'));
    return data;
  }
  function editAccess(session, status, job) {
    // Never put secrets in the chat input, chat history or draft storage.
    const dialog = get('chatTaskAccess').content.firstElementChild.cloneNode(true);
    const form = dialog.querySelector('form');
    const save = form.querySelector('[type=submit]');
    const error = form.querySelector('[role=alert]');
    const source = form.querySelector('[data-source-url]');
    const auth = new window.FeedAuthForm(form.querySelector('[data-auth-widget]'));
    auth.load(job.authentication);
    source.value = job.api_url || '';
    form.querySelector('[data-cancel]').onclick = () => dialog.close();
    dialog.onclose = () => { form.reset(); dialog.remove(); };
    form.onsubmit = async event => {
      event.preventDefault();
      if (current !== session || save.disabled) return;
      save.disabled = true;
      error.hidden = true;
      try {
        const result = await request(new URL('refine/', status), {
          via_chat:true, feedback:tr('已更新访问设置，请按原需求重新验证。'),
          api_url:source.value.trim(), authentication:auth.read(), allow_private:job.allow_private,
        });
        dialog.close();
        if (current === session) session.revise(result.job.id);
      } catch (err) {
        error.textContent = tr(err.message);
        error.hidden = false;
      } finally { save.disabled = false; }
    };
    document.body.append(dialog);
    dialog.showModal();
  }
  // Only the most recent expanded card polls. Reading history must never start a task.
  let current = null;
  function inlineCard(section, info) {
    const {kind,answer,draft} = info;
    const status = new URL('feeds/builder/'+draft+'/',root);
    const next = new URL('chat/automations/'+answer+'/'+draft+'/delivery/',root);
    if (!/^[a-f\d-]{36}$/i.test(draft) || !/^\d+$/.test(answer) ||
        new URL(info.status_url,location.href).href !== status.href) return;
    const hasNext = kind === 'collect_deliver' && info.next_url && new URL(info.next_url,location.href).href === next.href;
    const header = element('div',null,'chat-task-row');
    const name = element('strong');
    const state = element('span',null,'chat-task-state');
    state.setAttribute('role','status');
    name.append(links.get(kind).querySelector('svg').cloneNode(true),tr(labels[kind]));
    header.append(name,state);
    const body = element('div');
    const actions = element('div',null,'chat-task-actions');
    const error = element('p',null,'chat-task-error');
    error.setAttribute('role','alert');
    section.classList.add('chat-task-inline');
    section.replaceChildren(header,body,actions,error);
    function collapse() {
      body.replaceChildren();
      error.textContent = '';
      actions.replaceChildren(button('查看任务',expand));
    }
    function expand() {
      current?.close();
      let timer, version = 0, startDelivery = false, cursor = 0, combined;
      const details = () => start(kind,{draft});
      const session = current = {
        draft,
        revise(id) {
          inlineCard(section,{...info,draft:id,status_url:status.href.replace(draft,id),
            next_url:hasNext ? next.href.replace(draft,id) : undefined});
        },
        close() {
          clearTimeout(timer);
          current = null;
          collapse();
        },
        refresh:()=>run(),
      };
      const mounted = () => current === session && section.isConnected;
      function render(job) {
        const report = job.spec?.kind === 'report' || job.report_only || job.tracker_plan_id;
        combined = hasNext && !report && job.collect_then_deliver !== false;
        const ready = job.status === 'ready' && job.preview?.valid;
        const enabled = job.status === 'enabled';
        const running = job.status === 'running';
        const canSetAccess = !report && !enabled && !running && !job.feed_id &&
          !job.mcp_connection && !job.spec?.mcp && job.credential_url;
        const waiting = enabled && combined && (!job.first_run || job.first_run.status === 'running');
        const states = {running:'生成中',ready:'待确认',enabled:'已启用',cancelled:'已停止',needs_info:'待补充',
                        failed:'失败',revised:'已被新版本替代',answered:'已回复'};
        const paused = enabled && report && job.report_delivery?.enabled === false;
        const display = waiting ? '正在首次采集…' : paused ? '已暂停' : states[job.status] || '查看任务';
        section.dataset.state = job.status;
        state.textContent = tr(display);
        body.replaceChildren();
        actions.replaceChildren();
        if (job.status === 'revised') return;
        if (ready || enabled) preview(body,job,report);
        if (job.preview?.answer) body.append(element('p',job.preview.answer));
        if (job.preview?.setup_hint) body.append(element('p',job.preview.setup_hint));
        for (const question of job.questions || []) body.append(element('p',question));
        if (job.status === 'failed' && job.error) body.append(element('p',job.error,'chat-task-error'));
        if (running) actions.append(button('停止生成',()=>run('cancel')));
        if (job.status === 'needs_info') {
          body.append(element('p',tr(canSetAccess ? '请在下方回复。密码或密钥请通过访问设置填写。' : '请在下方回复。'),'chat-task-info'));
        } else if (ready) {
          body.append(element('p',tr('可在下方直接说出修改要求。'),'chat-task-info'));
          if (!report || job.spec?.schedule) {
            const title = report ? (job.spec?.schedule?.mode === 'manual' ? '确认报告设置' : '确认启用投递')
              : combined ? '启用采集并生成投递预览' : '确认启用采集';
            actions.append(button(title,()=>run('enable'),true));
          } else body.append(element('p',tr('请补充投递时间或触发条件。')));
        }
        if (enabled && !report && job.first_run?.status === 'failed') {
          body.append(element('p',tr('采集已启用，首次入库失败。请查看任务详情。'),'chat-task-error'));
        }
        if (enabled && combined && job.first_run?.status === 'completed') {
          actions.append(button('生成投递预览',()=>run('next'),true));
        }
        if (canSetAccess) {
          actions.append(button('访问设置',()=>editAccess(session,status,job)));
        }
        actions.append(button('任务详情',details));
        if (running || waiting) timer = setTimeout(()=>run(),2000);
      }
      async function run(action) {
        clearTimeout(timer);
        const id = ++version;
        const live = () => mounted() && version === id;
        if (!live() || (!action && !pane.hidden)) return;
        error.textContent = '';
        if (action) {
          for (const btn of actions.children) btn.disabled = true;
          state.textContent = tr('处理中…');
        }
        try {
          if (action === 'next') {
            const {automation} = await request(next,{});
            if (!live()) return;
            session.close();
            inlineCard(section,automation);
            return;
          }
          if (action) {
            await request(new URL(action+'/',status),{});
            if (!live()) return;
            startDelivery = action === 'enable' && combined;
          }
          const url = new URL(status);
          if (cursor) url.searchParams.set('after',cursor);
          const {job} = await request(url);
          if (!live()) return;
          if (job.id !== draft) throw new Error(tr('无法读取任务，请刷新重试。'));
          cursor = job.latest_event_id || 0;
          render(job);
          if (startDelivery && combined && job.status === 'enabled' && job.first_run?.status === 'completed') {
            startDelivery = false;
            return run('next');
          }
        } catch (err) {
          if (!live()) return;
          startDelivery = false;
          body.replaceChildren();
          state.textContent = tr('请刷新任务状态');
          error.textContent = err.message || tr('无法读取任务，请刷新重试。');
          actions.replaceChildren(button('刷新状态',()=>run()),button('任务详情',details));
        } finally {
          if (mounted()) get('messages').dispatchEvent(new Event('automation:resize'));
        }
      }
      state.textContent = tr('读取中…');
      actions.replaceChildren();
      // History is mounted in a single turn, so skip superseded cards before issuing any request.
      queueMicrotask(()=>run());
    }
    if (info.inline_latest === false) state.textContent = tr('已被新版本替代');
    else expand();
  }
  function card(msg,info,text) {
    if(!links.has(info?.kind)||!info.answer||msg.querySelector('.chat-task-card'))return;
    const section=document.createElement('section'),label=document.createElement('strong'),button=document.createElement('button');
    section.className='chat-task-card';
    if (info.inline) {
      if (!info.draft || !info.status_url) return;
      msg.querySelector('.bubble').append(section);
      inlineCard(section,info);
      return;
    }
    label.append(links.get(info.kind).querySelector('svg').cloneNode(true),tr(labels[info.kind]));
    button.className='btn primary sm';
    button.type='button';
    button.textContent=tr(info.draft?'继续任务':'在对话中设置');
    button.addEventListener('click',()=>start(button.dataset.kind||info.kind,{answer:info.answer,text,draft:button.dataset.draft||info.draft,button}));
    section.append(label,button);
    msg.querySelector('.bubble').append(section);
  }
  async function choose() {
    const full=get('chatTaskFull');
    const here=!pane.hidden && active && !active.failed && destination(active.frame.contentWindow.location.href);
    full.hidden=!here;
    if(here){
      here.searchParams.delete('embed');
      if(active.draft && here.pathname.endsWith('/feeds/builder/'))here.searchParams.set('draft',active.draft);
      full.href=here.href;
    }
    menu.showModal();
    const recent=get('chatRecentTasks'),list=recent.querySelector('div'),serial=++listRequest;
    recent.hidden=true;
    list.replaceChildren();
    try{
      const response=await fetch(menu.dataset.recent,{cache:'no-store',signal:AbortSignal.timeout(10000)});
      if(!response.ok || response.redirected)throw new Error();
      const {items}=await response.json();
      if(serial!==listRequest)return;
      const states={ready:'待确认',needs_info:'待补充',running:'生成中',failed:'失败',enabled:'已启用',cancelled:'已停止',draft:'草稿'};
      for(const item of items){
        const b=document.createElement('button'),name=document.createElement('span'),date=document.createElement('small');
        b.type='button';
        name.translate=false;
        name.textContent=tr(labels[item.kind])+(item.name ? ' · '+item.name : '');
        date.textContent=(states[item.status]?tr(states[item.status])+' · ':'')+new Date(item.updated).toLocaleString(undefined,{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});
        b.append(name,date);
        b.addEventListener('click',()=>open(item.url,{kind:item.kind}));
        list.append(b);
      }
      recent.hidden=!items.length;
    }catch{
      if(serial!==listRequest)return;
      recent.hidden=false;list.textContent=tr('无法读取任务记录，请稍后重试。');
    }
  }
  get('chatTaskSwitch').addEventListener('click',choose);
  get('chatTasks').addEventListener('click',choose);
  get('chatTaskBack').addEventListener('click',()=>back());
  for(const [kind,link] of links)link.addEventListener('click',e=>{e.preventDefault();start(kind)});
  window.addEventListener('message',event=>{
    if(event.origin!==location.origin||!active||event.source!==active.frame.contentWindow)return;
    const data=event.data||{};
    if(data.type==='automation:back')back();
    if(data.type==='automation:dirty')active.dirty=data.dirty===true;
    if(data.type==='automation:draft' && /^[a-f0-9-]{36}$/i.test(data.draft)){
      // A revision saved in the advanced editor now owns this card.
      if(current && current.draft===active.draft && active.draft!==data.draft)current.revise(data.draft);
      active.draft=data.draft;
      if(active.button){
        active.button.dataset.draft=data.draft;
        active.button.dataset.kind=active.kind;
        active.button.textContent=tr('继续任务');
      }
    }
  });
  new MutationObserver(()=>{
    const doc=active?.frame.contentDocument;
    if(doc)doc.documentElement.dataset.theme=document.documentElement.dataset.theme;
  }).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
  window.FosAutomation={open,card,back,reset(){document.querySelector('.chat-task-access[open]')?.close();current?.close();back(false);}};
})();
