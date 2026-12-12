(function(){
 'use strict';
 const page=document.getElementById('feedPage');if(!page)return;
 const list=document.getElementById('feedList'),message=document.getElementById('feedMessage'),form=document.getElementById('feedForm');
 const editor=document.getElementById('feedEditor'),filter=document.getElementById('feedFilter'),error=document.getElementById('feedFormError');
 const auth=new FeedAuthForm(form.querySelector('[data-auth-widget]'));
 const labels={running:'更新中',completed:'已完成',failed:'失败',manual:'手动',cron:'定时',push:'脚本推送',import:'本地导入'};
 let initialEdit=new URLSearchParams(location.search).get('edit');
 let timer,controller,disposed=false,sequence=0,fingerprint='';
 const node=(tag,text,cls)=>{const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el;};
 function date(value,zone){
  if(!value)return '—';
  try{return new Date(value).toLocaleString(window.FOSI18n?.locale||'zh-CN',{timeZone:zone});}
  catch(_){return new Date(value).toLocaleString();}
 }
 async function request(url,options={}){
  const abort=new AbortController(),timeout=setTimeout(()=>abort.abort(),15000);controller=abort;
  try{
   const response=await fetch(url,{cache:'no-store',...options,signal:abort.signal,headers:{'X-Requested-With':'XMLHttpRequest',...options.headers}});
   if(!response.headers.get('content-type')?.includes('application/json'))throw new Error('会话已失效，请重新登录。');
   const data=await response.json();if(!response.ok||!data.ok)throw new Error(data.error||'操作失败。');return data;
  }catch(exc){throw new Error(exc.name==='AbortError'?'请求超时，请稍后重试。':exc.message);}
  finally{clearTimeout(timeout);if(controller===abort)controller=null;}
 }
 const post=data=>request(page.dataset.actionUrl,{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':form.querySelector('[name=csrfmiddlewaretoken]').value},body:JSON.stringify(data)});
 function button(label,action,id){const el=node('button',label,'btn sm outline');el.type='button';el.dataset.action=action;el.dataset.id=id;return el;}
 const t=text=>window.FOSI18n?.t(text)||text;
 const statusFilter=document.getElementById('taskStatus'),menu=document.getElementById('newTaskMenu');
 const tabs=[...page.querySelectorAll('[data-kind]')],previous=document.getElementById('taskPrevious'),next=document.getElementById('taskNext');
 const newDelivery=document.getElementById('newDeliveryLink'),deliveryPicker=newDelivery.href;
 const pageSize=25;
 let kind='',offset=0,expanded='',tasks=[];
 const reports=new Map();
 const taskNames={collection:'数据采集',feed:'采集结果投递',tracker:'追踪表投递',documents:'文档投递',analysis:'跨库分析'};
 const statusNames={enabled:'已启用',paused:'已暂停',draft:'草稿',manual:'仅按需发送'};
 const runNames={...labels,accepted:'已投递',skipped:'已跳过',pending:'排队中',unknown:'投递结果待确认',preparing:'处理中',sending:'处理中'};
 const busy=status=>['running','pending','preparing','sending'].includes(status);
 function icon(name){
  const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg'),use=document.createElementNS(ns,'use');
  svg.setAttribute('class','ic');svg.setAttribute('aria-hidden','true');
  use.setAttribute('href','#i-'+name);svg.append(use);return svg;
 }
 function link(text,url,chat=false){
  const a=node('a',t(text),'btn sm outline');a.href=url;
  if(chat)a.dataset.automationOpen='';
  return a;
 }
 function status(task){
  return task.draft?'draft':task.enabled?'enabled':task.schedule.mode==='manual'?'manual':'paused';
 }
 function outcome(task,value){
  return t(value==='accepted'&&task.kind==='analysis'?'已写入':runNames[value]||value||'—');
 }
 function time(value,zone){
  if(!value)return '—';
  try{return new Date(value).toLocaleString(window.FOSI18n?.locale||'zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',timeZone:zone});}
  catch(_){return date(value);}
 }
 function taskRow(task){
  const card=node('section',undefined,'task-row'),row=node('div',undefined,'task-top');
  card.dataset.key=task.id;card.dataset.category=task.kind;
  const toggle=node('button',undefined,'task-toggle'),details=node('div',undefined,'task-details');
  toggle.type='button';toggle.dataset.action='toggle';toggle.dataset.id=task.id;
  details.id='task-'+task.id;details.hidden=expanded!==task.id;
  toggle.setAttribute('aria-controls',details.id);toggle.setAttribute('aria-expanded',String(!details.hidden));
  const badge=node('span',undefined,'task-icon');
  badge.append(icon({collection:'database-zap',delivery:'inbox',analysis:'network'}[task.kind]));
  const heading=node('span',undefined,'task-title'),name=node('strong',task.name);
  name.translate='no';
  let schedule='';
  if(!task.draft&&task.schedule.mode!=='manual'){
   if(task.schedule.mode==='push')schedule=t('外部脚本推送');
   else if(task.schedule.cron==='0 * * * *')schedule=t('每小时');
   else schedule=window.FeedReportControls.scheduleText(task.schedule);
  }
  const meta=[t(taskNames[task.source||task.kind]),task.source_type==='mcp'?'MCP':'',task.conditional?t('条件触发'):'',schedule].filter(Boolean);
  heading.append(name,node('small',meta.join(' · ')));
  const state=node('span',t(statusNames[status(task)]),'task-state');state.dataset.state=status(task);
  const last=node('span',undefined,'task-timing'),upcoming=node('span',undefined,'task-timing');
  const result=node('span',outcome(task,task.last_status));result.dataset.result=task.last_status||'';
  last.append(node('small',t('最近运行')),result);
  if(task.last_run)last.append(node('span',' · '+time(task.last_run,task.schedule.timezone),'task-last-time'));
  upcoming.append(node('small',t('下次运行')),node('span',task.enabled?time(task.next_run,task.schedule.timezone):'—'));
  toggle.title=task.schedule.timezone;
  toggle.append(badge,heading,state,last,upcoming,icon('chevron-down'));row.append(toggle);
  if(task.kind==='collection'&&task.can_edit){
   const editButton=button('','edit',task.id);
   editButton.className='task-settings';editButton.setAttribute('aria-label',t('编辑配置')+' · '+task.name);
   editButton.title=t('编辑配置');editButton.append(icon('settings-2'));row.append(editButton);
  }
  card.append(row,details);
  if(!details.hidden)loadDetails(task,details);
  return card;
 }
 function history(task,items){
  const section=node('div',undefined,'task-history');
  section.append(node('h3',t('运行记录')));
  if(!items.length){section.append(node('p',t('暂无运行记录'),'feed-meta'));return section;}
  const wrap=node('div',undefined,'feed-runs'),table=node('table'),head=node('tr');
  const collection=task.kind==='collection';
  const columns=collection?['开始时间','触发','状态','新增／更新／删除／未变化','错误']:['开始时间','状态','详情'];
  for(const col of columns)head.append(node('th',t(col)));
  table.append(head);
  for(const run of items){
   const row=node('tr'),counts=run.counts||{};
   row.append(node('td',date(run.started_at||run.created_at,task.schedule.timezone)));
   if(collection)row.append(node('td',t(labels[run.trigger]||run.trigger)));
   const result=node('td',outcome(task,run.status));result.dataset.result=run.status;row.append(result);
   if(collection)row.append(node('td',[counts.created||0,counts.updated||0,counts.deleted||0,counts.unchanged||0].join(' / ')));
   const note=node('td',run.restricted||run.detail_unavailable?t('记录不可用'):run.error||run.reason||
    (counts.warnings?counts.warnings+' '+t('条记录格式变化，已保留原文。'):'—'));
   if(run.inbox_url){
    if(note.textContent==='—')note.textContent='';
    note.append(link('查看报告',run.inbox_url));
   }
   row.append(note);table.append(row);
  }
  wrap.append(table);section.append(wrap);return section;
 }
 async function loadDetails(task,container){
  container.replaceChildren(node('p',t('加载中…'),'feed-meta'));
  try{
   const data=await request(task.detail);
   if(!container.isConnected||container.hidden)return;
   const {feed}=data,actions=node('div',undefined,'feed-actions');
   if(task.edit)actions.append(link('用 EnGenie 调整',task.edit,true));
   const links=node('div',undefined,'task-links');
   function shortcut(text,url){
    const entry=link(text,url);entry.className='';links.append(entry);
   }
   shortcut('打开知识库',task.kb_url);
   if(task.kind==='collection'){
    if(feed.mode==='pull' && (task.source_type!=='mcp'||feed.can_edit))actions.append(button(t('立即更新'),'run',task.id));
    else if(feed.can_edit)actions.append(button(t('生成／轮换推送令牌'),'rotate_token',task.id));
    if(feed.can_edit){
     actions.append(button(t(task.enabled?'暂停后续更新':'启用更新'),task.enabled?'pause':'resume',task.id));
     if(!feed.report?.has_report)actions.append(link('新建投递计划',task.edit+'&edit=digest',true));
     shortcut('投递计划',feed.delivery_url);
    }else actions.append(node('span',t('仅创建者可编辑'),'feed-meta'));
    if(feed.kb_url!==feed.tracker_url)shortcut('查看追踪表',feed.tracker_url);
    shortcut('数据分析',feed.analysis_url);
    links.prepend(node('span',feed.items+' '+t(feed.ingest_mode==='documents'?'份文档':'条记录')+' · '+task.schedule.timezone,'feed-meta'));
    if(feed.source_type==='mcp' && feed.can_edit){
     const source=node('span',feed.mcp_name?'MCP · '+feed.mcp_name:t('MCP 连接不可用'),'feed-meta');
     source.translate=false;
     links.prepend(source);
    }
    container.replaceChildren(actions,links,history(task,feed.runs));return;
   }
   if(task.kind==='analysis')actions.append(link('计划详情',task.manage));
   if(task.control){
    shortcut('查看全部记录',task.manage);
    if(data.plan_editable&&data.report?.has_report&&(task.enabled||task.schedule.mode!=='manual')){
     actions.append(button(t(task.enabled?'暂停报告发送':'启用报告发送'),task.enabled?'pause':'resume',task.id));
    }
    const remove=button(t('删除计划'),'delete',task.id);remove.className='btn sm danger';actions.append(remove);
   }
   container.replaceChildren(actions,links);
   if(feed){
    // Use the freshly checked title, retaining the ID only for matching duplicate names.
    if(task.name===feed.report.title+' · #'+task.id.slice(0,8))feed.report.title=task.name;
    reports.set(feed.id,feed);
    const report=window.FeedReportControls.render(feed);
    if(report)container.append(report);
   }
   container.append(history(task,data.runs.items));
  }catch(exc){container.replaceChildren(node('p',exc.message,'feed-error'));}
 }
 function render(){
  const shown=tasks.filter(task=>(!kind||task.kind===kind)&&(!statusFilter.value||
    (statusFilter.value==='failed'?task.last_status==='failed':status(task)===statusFilter.value)));
  if(offset>=shown.length)offset=Math.max(0,Math.floor((shown.length-1)/pageSize)*pageSize);
  const visible=shown.slice(offset,offset+pageSize);
  reports.clear();list.replaceChildren(...visible.map(taskRow));
  if(!visible.length)list.append(node('p',t(tasks.length||filter.value||kind||statusFilter.value?'没有符合筛选条件的任务。':'暂无自动任务。'),'feed-empty'));
  document.getElementById('taskPages').hidden=shown.length<=pageSize;
  document.getElementById('taskCount').textContent=(offset+1)+'–'+(offset+visible.length)+' / '+shown.length;
  previous.disabled=!offset;next.disabled=offset+pageSize>=shown.length;
 }
 function reset(){expanded='';offset=0;render();}
 function updateScheduler(data){
  const scheduler=document.getElementById('feedScheduler');
  const collections=data.tasks.filter(task=>task.kind==='collection');
  const hasMcp=Boolean(data.mcp_scheduler_recent);
  const onlyMcp=hasMcp && collections.every(task=>task.source_type==='mcp');
  scheduler.classList.toggle('offline',!data.scheduler_recent && !onlyMcp);
  const label=onlyMcp?'MCP 调度正常'
   :data.scheduler_recent?'调度服务正常'
   :hasMcp?'MCP 调度正常，常规采集调度未响应':'调度服务最近未响应';
  scheduler.textContent=t(label);
 }
 async function refresh(){
  clearTimeout(timer);if(disposed||document.hidden)return;const ticket=++sequence;
  try{
   const url=new URL(page.dataset.stateUrl,location.origin);url.searchParams.set('center','1');
   if(filter.value)url.searchParams.set('kb',filter.value);
   const data=await request(url);if(disposed||ticket!==sequence)return;
   tasks=data.tasks;
   const current=JSON.stringify(tasks);
   if(current!==fingerprint){fingerprint=current;render();}
   updateScheduler(data);
   if(initialEdit){
    const task=tasks.find(item=>item.kind==='collection'&&item.id===initialEdit);initialEdit=null;
    if(task?.can_edit){
     const detail=await request(task.detail);if(ticket===sequence&&!disposed)edit(detail.feed);
    }else if(task)message.textContent=t('仅此自动任务的创建者可编辑配置。');
   }
  }catch(exc){
   if(!disposed&&ticket===sequence){message.textContent=exc.message;if(!fingerprint)list.replaceChildren();}
  }finally{if(!disposed&&!document.hidden&&ticket===sequence)timer=setTimeout(refresh,tasks.some(task=>busy(task.last_status))?3500:20000);}
 }
 function fields(){
  form.querySelector('.feed-pull-fields').hidden=form.elements.mode.value!=='pull';
  form.querySelector('.feed-push-hint').hidden=form.elements.mode.value!=='push';
  form.elements.url.required=!form.elements.url.disabled && form.elements.mode.value==='pull';
 }
 function edit(feed){
  form.reset();error.textContent='';form.elements.id.value=feed?.id||'';
  const mcp=feed?.source_type==='mcp';
  document.getElementById('feedMcpSource').hidden=!mcp;
  const mcpName=document.getElementById('feedMcpName');
  mcpName.translate=!feed?.mcp_name;
  mcpName.textContent=feed?.mcp_name?'MCP · '+feed.mcp_name:'MCP 连接不可用';
  for(const id of ['feedModeField','feedUrlField','feedSourceHint','feedAuthFields'])document.getElementById(id).hidden=mcp;
  form.elements.url.disabled=mcp;
  auth.load(mcp?null:feed?.authentication);
  const timestampEditor=document.getElementById('feedTimestampEditor');
  timestampEditor.hidden=!feed?.ai_edit_url;
  if(feed?.ai_edit_url){
   document.getElementById('feedTimestampLink').href=feed.ai_edit_url+'&edit=timestamp';
   document.getElementById('feedTimestampField').textContent=feed.timestamp_field||'采集时间';
  }
  const workflows=feed?.workflow_settings;
  const linkStatus=saved=>saved?'已保存，留空保留；填写新链接可替换。':'尚未配置；需要此发送方式时填写。';
  document.getElementById('feedEmailWorkflowStatus').textContent=linkStatus(workflows?.saved_workflow_types?.includes('email'));
  document.getElementById('feedTeamsWorkflowStatus').textContent=linkStatus(workflows?.task_teams_workflow_saved ?? workflows?.saved_workflow_types?.includes('teams'));
  form.elements.teams_workflow_source.value=workflows?.teams_workflow_source || 'task';
  showTeamsSource();
  form.elements.html_attachments_supported.checked=feed?.workflow_settings?.html_attachments_supported===true;
  document.getElementById('feedUrlLabel').textContent=feed?.source_type==='browser'?'网页来源地址':'标准数据 API 地址';
  document.getElementById('feedSourceHint').textContent=(feed?.source_type==='browser'?'此来源使用 EnGenie 已试采的网页操作步骤。要调整采集内容，请与 EnGenie 对话并查看新样例。':'API 返回 fos-rag-feed/v1 JSON。网页或其他接口格式可通过 EnGenie 创建自动采集任务。')+(feed?.ingest_mode==='documents'?' 每条采集记录作为文档；入库方式已固定，其他设置仍可修改。':'');
  document.getElementById('feedEditorTitle').textContent=feed?'编辑数据源':'新建自动更新知识库';
  document.getElementById('feedLibraryFields').hidden=!!feed;
  if(feed){form.elements.kb_name.value=feed.kb_name;for(const key of ['mode','url','cron','timezone','write_mode'])form.elements[key].value=feed[key];if(form.elements.header_env)form.elements.header_env.value=JSON.stringify(feed.header_env,null,2);if(form.elements.allow_private)form.elements.allow_private.checked=feed.allow_private;}
  else {form.elements.kb.value=filter.value;form.elements.kb_name.value=filter.selectedOptions[0]?.value?filter.selectedOptions[0].textContent:'';}
  if(mcp){form.elements.url.value='';form.elements.mode.value='pull';}
  fields();editor.showModal();form.elements.kb_name.focus();
 }
 function showTeamsSource(){
  const select=form.elements.teams_workflow_source;
  const task=select.value==='task';
  document.getElementById('feedTaskTeamsField').hidden=!task;
  form.elements.teams_workflow_url.disabled=!task;
  document.getElementById('feedTeamsSourceStatus').textContent=task?'':'发送时使用个人信息中保存的最新链接。';
 }
 form.elements.kb.addEventListener('change',()=>{const option=form.elements.kb.selectedOptions[0];if(option?.value)form.elements.kb_name.value=option.textContent;fields();});form.elements.mode.addEventListener('change',fields);
 form.elements.teams_workflow_source.addEventListener('change',showTeamsSource);
 form.elements.email_workflow_url.addEventListener('input',()=>{form.elements.html_attachments_supported.checked=false;});
 filter.addEventListener('change',()=>{
  updateDeliveryLink();tasks=[];expanded='';offset=0;fingerprint='';message.textContent='';
  list.replaceChildren(node('p',t('加载中…'),'feed-empty'));refresh();
 });
 document.addEventListener('fos:languagechange',()=>{fingerprint='';render();});
 document.addEventListener('click',e=>{const close=e.target.closest('[data-close]');if(close){const dialog=document.getElementById(close.dataset.close);dialog.close();if(dialog.id==='feedToken')document.getElementById('feedTokenValue').value='';}});
 form.addEventListener('submit',async event=>{
  event.preventDefault();const save=document.getElementById('feedSave');save.disabled=true;error.textContent='';
  try{
   const data=Object.fromEntries(new FormData(form));delete data.csrfmiddlewaretoken;data.action=data.id?'update':'create';delete data.allow_private;
   data.html_attachments_supported=form.elements.html_attachments_supported.checked;
   if(form.elements.url.disabled){
    data.mode='pull';
    delete data.url;
    delete data.header_env;
   }else data.authentication=auth.read();
   const result=await post(data);message.textContent=result.message;auth.load(result.feed.authentication);
   if(![...filter.options].some(option=>option.value===result.feed.kb)){const option=node('option',result.feed.kb_name);option.value=result.feed.kb;filter.append(option);form.elements.kb.append(option.cloneNode(true));}
   for(const select of [filter,form.elements.kb])for(const option of select.options)if(option.value===result.feed.kb)option.textContent=result.feed.kb_name;
   if(data.action==='create')filter.value=result.feed.kb;
   editor.close();await refresh();
  }catch(exc){error.textContent=exc.message;}finally{save.disabled=false;}
 });
 list.addEventListener('click',async event=>{
  const target=event.target.closest('[data-action]');if(!target)return;
  const task=tasks.find(item=>item.id===target.dataset.id);if(!task)return;
  const action=target.dataset.action;
  if(action==='toggle'){
   const panel=document.getElementById(target.getAttribute('aria-controls'));
   if(expanded&&expanded!==task.id){
    const old=document.getElementById('task-'+expanded);
    if(old){old.hidden=true;old.closest('.task-row').querySelector('.task-toggle').setAttribute('aria-expanded','false');}
   }
   panel.hidden=!panel.hidden;target.setAttribute('aria-expanded',String(!panel.hidden));
   expanded=panel.hidden?'':task.id;
   if(!panel.hidden)loadDetails(task,panel);
   return;
  }
  target.disabled=true;
  try{
   if(action==='edit'){
    const data=await request(task.detail);
    if(data.feed.can_edit&&target.isConnected)edit(data.feed);
    return;
   }
   if(action==='delete'&&!await window.fosConfirm({title:t('确认删除此投递计划？'),confirmText:t('删除计划'),danger:true,
    message:task.name+'\n'+t('计划对话、运行历史和桌面报告将永久删除，报告下载链接也会失效。')}))return;
   const result=task.control?await request(task.control,{method:'POST',headers:{'Content-Type':'application/json',
    'X-CSRFToken':form.querySelector('[name=csrfmiddlewaretoken]').value},body:JSON.stringify({action,existing_plan:true})})
    :await post({action,id:task.id});
   message.textContent=result.message||'';
   if(result.token){document.getElementById('feedIngestUrl').value=new URL(result.ingest_url,location.origin).href;document.getElementById('feedTokenValue').value=result.token;document.getElementById('feedToken').showModal();}
   fingerprint='';await refresh();
  }catch(exc){message.textContent=exc.message;}finally{target.disabled=false;}
 });
 for(const tab of tabs)tab.addEventListener('click',()=>{
  kind=tab.dataset.kind;
  for(const other of tabs)other.setAttribute('aria-pressed',String(other===tab));
  reset();
 });
 statusFilter.addEventListener('change',reset);
 function move(delta){
  offset+=delta;expanded='';render();page.querySelector('.task-toolbar').scrollIntoView({block:'nearest'});
 }
 previous.addEventListener('click',()=>move(-pageSize));
 next.addEventListener('click',()=>move(pageSize));
 function updateDeliveryLink(){
  const url=new URL(deliveryPicker);if(filter.value)url.searchParams.set('kb',filter.value);newDelivery.href=url.href;
 }
 updateDeliveryLink();
 document.addEventListener('click',event=>{
  if(!menu.contains(event.target)||event.target.closest('a'))menu.open=false;
 });
 document.addEventListener('keydown',event=>{
  if(event.key==='Escape'&&menu.open){menu.open=false;menu.querySelector('summary').focus();}
 });
 editor.addEventListener('close',()=>{form.reset();auth.load(null);});
 document.getElementById('feedToken').addEventListener('close',()=>{document.getElementById('feedTokenValue').value='';});
 document.addEventListener('visibilitychange',()=>{clearTimeout(timer);if(!document.hidden)refresh();});
 window.addEventListener('pagehide',()=>{disposed=true;clearTimeout(timer);controller?.abort();});
 window.addEventListener('pageshow',event=>{if(event.persisted){disposed=false;refresh();}});
 window.FeedReportControls?.init({list,message,getFeed:id=>reports.get(id),refresh:()=>{fingerprint='';return refresh();},csrf:()=>form.querySelector('[name=csrfmiddlewaretoken]').value});
 refresh();
})();
