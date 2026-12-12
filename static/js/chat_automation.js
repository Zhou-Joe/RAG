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
  function card(msg,info,text) {
    if(!links.has(info?.kind)||!info.answer||msg.querySelector('.chat-task-card'))return;
    const section=document.createElement('section'),label=document.createElement('strong'),button=document.createElement('button');
    section.className='chat-task-card';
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
  get('chatDigestLink').addEventListener('click',e=>{e.preventDefault();start('delivery')});
  window.addEventListener('message',event=>{
    if(event.origin!==location.origin||!active||event.source!==active.frame.contentWindow)return;
    const data=event.data||{};
    if(data.type==='automation:back')back();
    if(data.type==='automation:dirty')active.dirty=data.dirty===true;
    if(data.type==='automation:draft' && /^[a-f0-9-]{36}$/i.test(data.draft)){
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
  window.FosAutomation={open,card,back};
})();
