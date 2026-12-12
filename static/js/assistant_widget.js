(()=>{
 'use strict';const root=document.getElementById('ragAssistant');if(!root)return;
 const panel=document.getElementById('ragChatPanel'),launcher=document.getElementById('ragChatLauncher'),backdrop=document.getElementById('ragChatBackdrop');
 const close=document.getElementById('ragChatClose'),expand=document.getElementById('ragChatExpand'),body=document.getElementById('ragChatBody'),loading=document.getElementById('ragChatLoading');
 const badge=document.getElementById('ragChatBadge'),live=document.getElementById('ragChatLive'),key='rag-assistant-ui-'+root.dataset.user;
 let saved={};try{saved=JSON.parse(sessionStorage.getItem(key)||'{}')||{};}catch(_){}
 let pendingBuilder='', beforeDesign=null;
 let opened=false,expanded=saved.expanded===true,busy=saved.busy===true,unread=saved.unread===true,frame=null,ready=false,pendingThread='',pendingNew=false,pendingAsk=null,evidencePromise=null,pollTimer;
 let panelMotion=null,motionVersion=0,returnFocusTo=null;
 let sourceEntry = root.dataset.autoOpen === 'true' ? new URL(location.href) : null;
 const dock=!!document.querySelector('[data-assistant-dock]');
 // Replacing the embedded conversation must not discard the previous scope's attachments.
 window.FosEmbeddedDrafts = {user:root.dataset.user, files:new Map(), text:new Map()};
 // The launcher keeps its fixed bottom-right corner on every page, dense workspaces included.
 if(dock){
  root.classList.add('is-docked');document.body.classList.add('rag-chat-docked');expanded=false;
  document.getElementById('pageContent').appendChild(root);
  panel.setAttribute('role','region');panel.removeAttribute('aria-modal');
  const nav=document.querySelector('.fos-sidebar .rag-chat-nav');if(nav){nav.classList.add('active');nav.setAttribute('aria-current','page');}
 }
 const mobile=()=>matchMedia('(max-width:620px)').matches,modal=()=>!dock&&(expanded||mobile());
 function store(){try{sessionStorage.setItem(key,JSON.stringify({open:dock?saved.open===true:opened,expanded:dock?saved.expanded===true:(beforeDesign??expanded),busy,unread}));}catch(_){}}
 function tell(data){if(frame&&ready)frame.contentWindow.postMessage(data,location.origin);}
 function signal(){launcher.classList.toggle('is-busy',busy);badge.hidden=!unread;launcher.setAttribute('aria-label',busy?'EnGenie 正在回答，点击打开':unread?'EnGenie 有新回答，点击打开':'打开 EnGenie 工程助手');document.getElementById('ragChatLauncherStatus').textContent=busy?'正在回答…':unread?'有一条新回答':'随时提问';store();}
 function theme(){tell({type:'rag-chat:theme',theme:document.documentElement.dataset.theme||'light'});}
 function viewport(){const view=window.visualViewport;root.style.setProperty('--rag-chat-viewport-height',(view?.height||innerHeight)+'px');root.style.setProperty('--rag-chat-viewport-top',(view?.offsetTop||0)+'px');}
 function layout(){panel.classList.toggle('is-expanded',expanded);if(!dock)panel.setAttribute('aria-modal',String(opened&&modal()));expand.setAttribute('aria-pressed',String(expanded));expand.setAttribute('aria-label',expanded?'恢复紧凑聊天面板':'展开聊天面板');expand.title=expand.getAttribute('aria-label');backdrop.hidden=!opened||!modal();document.body.classList.toggle('rag-chat-modal-open',opened&&modal());tell({type:'rag-chat:mode',modal:modal(),open:opened});viewport();store();}
 function ensureFrame(){
  if(frame)return;
  frame=document.createElement('iframe');frame.title='EnGenie 工程助手对话';frame.id='ragChatFrame';frame.setAttribute('allow','clipboard-write');
  const url=new URL(root.dataset.chatUrl,location.origin);url.searchParams.set('embed','1');if(pendingThread){url.searchParams.set('conv',pendingThread);pendingThread='';}
  if(!busy && !url.searchParams.has('conv') && (pendingNew || pendingAsk?.fresh)) url.searchParams.set('new','1');
  if(sourceEntry?.searchParams.has('scope_kb')){
   for(const key of ['scope_kb','scope_row']){
    const value=sourceEntry.searchParams.get(key);if(value)url.searchParams.set(key,value);
   }
   url.searchParams.delete('conv');
  }
  sourceEntry=null;
  frame.src=url.href;body.append(frame);
  frame.addEventListener('load',()=>{
   try{if(!frame.contentDocument.getElementById('messages')){loading.hidden=false;loading.replaceChildren(document.createTextNode('对话暂时无法打开，请检查登录状态。'));return;}}catch(_){loading.hidden=false;loading.textContent='对话加载失败，请重新打开。';return;}
   loading.hidden=true;
  });
 }
 function revealPanel(value){
  const version=++motionVersion,visible=!panel.hidden;
  const current=visible?{opacity:getComputedStyle(panel).opacity,transform:getComputedStyle(panel).transform}:null;
  panelMotion?.cancel();panelMotion=null;
  panel.hidden=false;panel.inert=!value;panel.setAttribute('aria-hidden',String(!value));
  if(matchMedia('(prefers-reduced-motion: reduce)').matches||typeof panel.animate!=='function'){
   panel.hidden=!value;return;
  }
  const rest={opacity:1,transform:'none'},fold={opacity:0,transform:'translateY(18px) scale(.965)'};
  const motion=panel.animate([current||(value?fold:rest),value?rest:fold],
   {duration:value?320:180,easing:value?'cubic-bezier(.2,.85,.25,1)':'cubic-bezier(.4,0,1,1)',fill:'both'});
  panelMotion=motion;
  motion.finished.then(()=>{
   if(version!==motionVersion)return;
   panel.hidden=!opened;panelMotion=null;motion.cancel();
  }).catch(()=>{});
 }
 function setOpen(value,thread=''){
  if(dock&&!value)return;
  if(thread)pendingThread=thread;
  const changed=value!==opened;
  if(changed&&value)returnFocusTo=document.activeElement;
  opened=value;
  if(changed)revealPanel(value);
  if(changed&&value){window.fosGenieArrival?.replay(panel);tell({type:'rag-chat:opened'});}
  launcher.hidden=value;launcher.setAttribute('aria-expanded',String(value));
  if(value){unread=false;ensureFrame();if(ready&&pendingThread){tell({type:'rag-chat:thread',thread:pendingThread});pendingThread='';}if(mobile()&&!dock)close.focus();else tell({type:'rag-chat:focus'});}
  else {
   const target=returnFocusTo?.isConnected&&returnFocusTo!==document.body&&returnFocusTo.getClientRects().length
    ? returnFocusTo : launcher.getClientRects().length ? launcher : document.querySelector('[data-rag-chat-open]');
   target?.focus();returnFocusTo=null;
  }
  layout();signal();
 }
 function openEvidence(data){
  if(typeof data.chunkId!=='string'||!data.chunkId||data.chunkId.length>200)return;
  if(!getComputedStyle(root).getPropertyValue('--surface').trim()){expanded=true;layout();tell({type:'rag-chat:evidence-local',chunkId:data.chunkId,chunks:data.chunks});return;}
  if(!window.fosEvidencePanel&&!evidencePromise)evidencePromise=new Promise((resolve,reject)=>{const script=document.createElement('script');script.src=(globalThis.APP_BASE||'')+'/static/js/evidence_panel.js';script.onload=resolve;script.onerror=()=>{evidencePromise=null;reject(new Error('原文面板加载失败'));};document.head.append(script);});
  Promise.resolve(evidencePromise).then(()=>window.fosEvidencePanel(data.chunkId,{chunks:(Array.isArray(data.chunks)?data.chunks:[]).slice(0,100).map(row=>({chunk_id:String(row.chunk_id||'').slice(0,200),page:String(row.page||'').slice(0,100)}))})).catch(error=>window.fosToast?.(error.message,'err'));
 }
 window.addEventListener('message',event=>{
  if(!frame||event.origin!==location.origin||event.source!==frame.contentWindow)return;const data=event.data||{};
  if(data.type==='rag-chat:ready'){
   ready=true;loading.hidden=true;theme();layout();
   if(pendingBuilder){tell({type:'rag-chat:automation',url:pendingBuilder});pendingBuilder='';}
   if(pendingNew){tell({type:'rag-chat:new'});pendingNew=false;}if(pendingThread){tell({type:'rag-chat:thread',thread:pendingThread});pendingThread='';}if(pendingAsk){tell(pendingAsk);pendingAsk=null;}if(opened&&!mobile())tell({type:'rag-chat:focus'});
  }else if(data.type==='rag-chat:designer'&&!dock){
   // Give the designer room for the graph without changing the saved chat size.
   if(data.visible===true&&beforeDesign===null){beforeDesign=expanded;expanded=true;layout();}
   else if(data.visible===false&&beforeDesign!==null){expanded=beforeDesign;beforeDesign=null;layout();}
  }else if(data.type==='rag-chat:ask-result'){
   if(typeof data.text==='string')root.dispatchEvent(new CustomEvent('fos:question-result',{bubbles:true,detail:data}));
  }else if(data.type==='rag-chat:state'){
   if(typeof data.busy!=='boolean')return;const was=busy;busy=data.busy;if(was&&!busy&&!opened){unread=true;live.textContent='EnGenie 已完成回答';}signal();
  }else if(data.type==='rag-chat:history-cleared'||data.type==='rag-chat:scope-cleared'){
   pendingThread='';root.dataset.thread='';busy=false;unread=false;live.textContent='';
   const url=new URL(location.href),chat=new URL(root.dataset.chatUrl,location.origin);
   if(url.pathname===chat.pathname){
    for(const key of ['conv','scope_kb','scope_row'])url.searchParams.delete(key);
    history.replaceState(null,'',url);
   }
   signal();
  }else if(data.type==='rag-chat:close')setOpen(false);
  else if(data.type==='rag-chat:evidence')openEvidence(data);
  else if(data.type==='rag-chat:focus-header'&&opened&&modal()){
   const buttons=[...panel.querySelectorAll('.rag-chat-actions button')].filter(button=>button.getClientRects().length);(data.edge==='last'?buttons.at(-1):buttons[0])?.focus();
  }
 });
 launcher.addEventListener('click',()=>setOpen(true));close.addEventListener('click',()=>setOpen(false));backdrop.addEventListener('click',()=>setOpen(false));
 expand.addEventListener('click',()=>{expanded=!expanded;layout();});
 document.getElementById('ragChatNew').addEventListener('click',()=>{if(ready)tell({type:'rag-chat:new'});else pendingNew=true;tell({type:'rag-chat:focus'});});
 document.addEventListener('click',event=>{
  if(event.target.closest('[data-rag-chat-page]'))return;
  const builder=event.target.closest('a[data-automation-open][href]');
  if(builder && !event.defaultPrevented && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && new URL(builder.href).origin===location.origin){
   event.preventDefault();
   builder.closest('dialog[open]')?.close();
   window.fosAssistant.automation(builder.href);
   return;
  }
  const trigger=event.target.closest('[data-rag-chat-open]');
  if(trigger){
   if(trigger.matches('a[href]')&&(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey))return;
   event.preventDefault();setOpen(true);return;
  }
  const link=event.target.closest('a[href]');if(!link||event.defaultPrevented||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey||link.target==='_blank'||link.hasAttribute('download'))return;
  const url=new URL(link.href,location.origin),chat=new URL(root.dataset.chatUrl,location.origin);
  if(url.origin===location.origin&&url.pathname===chat.pathname&&!url.searchParams.has('embed')){
   event.preventDefault();
   if(url.searchParams.has('scope_kb')){
    sourceEntry=url;pendingThread='';pendingNew=false;ready=false;
    frame?.contentDocument?.dispatchEvent(new Event('engenie:save-draft'));
    frame?.remove();frame=null;loading.hidden=false;
   }
   setOpen(true,url.searchParams.get('conv')||'');
  }
 });
 document.addEventListener('keydown',event=>{
  if(!opened||document.querySelector('dialog[open]'))return;
  if(event.key==='Escape'){event.preventDefault();setOpen(false);}
  else if(event.key==='Tab'&&event.shiftKey&&modal()&&event.target===document.getElementById('ragChatNew')){event.preventDefault();frame?.focus();tell({type:'rag-chat:focus',edge:'last'});}
 });
 new MutationObserver(theme).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
 window.addEventListener('resize',layout);window.visualViewport?.addEventListener('resize',viewport);window.visualViewport?.addEventListener('scroll',viewport);
 let backgroundPolling=false;
 async function watchBackground(){
  clearTimeout(pollTimer);
  if(frame||!busy||document.hidden||backgroundPolling)return;
  backgroundPolling=true;
  try{const response=await fetch((globalThis.APP_BASE||'')+'/kb/conv/states/',{cache:'no-store',signal:AbortSignal.timeout(10000)});if(!response.ok||response.redirected)return;const data=await response.json();let thread='';try{thread=sessionStorage.getItem('rag-ask-'+root.dataset.user)||'';}catch(_){}
   const row=(data.conversations||[]).find(item=>item.thread_id===thread);if(row){busy=row.running===true;if(!busy)unread=row.unread===true;signal();}
  }catch(_){}finally{backgroundPolling=false;if(busy&&!frame&&!document.hidden)pollTimer=setTimeout(watchBackground,3000);}
 }
 document.addEventListener('visibilitychange',watchBackground);
 window.addEventListener('pagehide',()=>{clearTimeout(pollTimer);store();});window.addEventListener('pageshow',()=>{if(opened)layout();watchBackground();});
 /* 对外入口：fosAssistant.open({prompt, thread, fresh}) —— prompt 默认开新对话提问，带 thread 时在该会话里续问 */
 window.fosAssistant={
  automation(url){
   setOpen(true);
   if(ready)tell({type:'rag-chat:automation',url});else pendingBuilder=url;
  },
  open(options={}){
   const prompt=String(options.prompt||'').trim().slice(0,4000),thread=/^[\w-]{1,100}$/.test(options.thread||'')?options.thread:'';
   if(options.fresh&&!prompt){if(ready)tell({type:'rag-chat:new'});else pendingNew=true;}
   const message=prompt ? {type:'rag-chat:ask',text:prompt,fresh:!thread,source:options.source||'command'} : null;
   if(message&&!ready)pendingAsk=message;
   setOpen(true,thread);
   if(message&&ready)tell(message);
  },
  close(){setOpen(false);},
  toggle(){setOpen(!opened);},
  get opened(){return opened;},
 };
 window.fosOpenAssistant=options=>window.fosAssistant.open(options||{});
 viewport();signal();
 if(root.dataset.autoOpen==='true'||saved.open===true)setOpen(true,root.dataset.thread||'');else watchBackground();
})();
