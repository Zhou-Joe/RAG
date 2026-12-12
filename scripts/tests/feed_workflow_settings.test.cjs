const {test}=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../../static/js/feeds.js'),'utf8');

const workflowSource=fs.readFileSync(path.join(__dirname,'../../static/js/delivery_workflows.js'),'utf8');

function fixture(){
 const nodes=new Map(),node=()=>({value:'',textContent:'',checked:false,disabled:false,events:{},dataset:{},focus(){},addEventListener(name,handler){this.events[name]=handler;}});
 const form={elements:{},events:{},reset(){this.elements.html_attachments_supported.checked=false;},addEventListener(name,handler){this.events[name]=handler;}};
 for(const name of ['id','kb_name','mode','url','cron','timezone','write_mode','kb','html_attachments_supported','email_workflow_url','email_workflow_source','teams_workflow_url','teams_workflow_source'])form.elements[name]={...node(),name};
 const options={};
 for(const [kind,targets] of [['email',['task','email']],['teams',['task','chat','channel']]]){
  const select=form.elements[kind+'_workflow_source'];
  select.value='task';
  select.options=targets.map(value=>{
   const option={value,dataset:{saved:'true',label:value,attachments:'true'},get selected(){return select.value===value;}};
   options['option[value="'+value+'"]']=option;
   return option;
  });
  Object.defineProperty(select,'selectedOptions',{get:()=>select.options.filter(option=>option.selected)});
 }
 form.elements.kb.options=[{value:'fixture',textContent:'Library'}];
 const document={addEventListener(){},getElementById(id){if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);}};
 const root={dataset:{profilesUrl:'/settings'},querySelector:key=>options[key]||document.getElementById(key)};
 form.querySelector=()=>root;
 let closes=0,refreshes=0;const calls=[];
 const scope={document,window:{addEventListener(){}},form,error:node(),message:node(),auth:{load(){},read:()=>({mode:'saved'})},filter:{value:'fixture',selectedOptions:[{value:'fixture',textContent:'Library'}],options:[{value:'fixture',textContent:'Library'}]},
  editor:{showModal(){},close(){closes++;}},fields(){},refresh:async()=>refreshes++,
  post:async data=>{calls.push(data);return {message:'Saved',feed:{kb:'fixture',kb_name:'Library',authentication:{}}};},
  FormData:class{
   constructor(){
    this.values=[['id','feed-id'],['kb','fixture']];
    for(const field of ['email_workflow_url','teams_workflow_url','email_workflow_source','teams_workflow_source']){
     if(!form.elements[field].disabled)this.values.push([field,form.elements[field].value]);
    }
    if(!form.elements.html_attachments_supported.disabled&&form.elements.html_attachments_supported.checked)this.values.push(['html_attachments_supported','on']);
   }
   [Symbol.iterator](){return this.values[Symbol.iterator]();}
  }};
 vm.createContext(scope);
 vm.runInContext(workflowSource,scope);
 scope.workflows=new scope.window.DeliveryWorkflows(form);
 vm.runInContext(source.slice(source.indexOf(' function edit(feed){'),source.indexOf(" form.elements.kb.addEventListener('change'"))+'\nglobalThis.openFeed=edit;',scope);
 vm.runInContext(source.slice(source.indexOf(" form.addEventListener('submit',async event=>{"),source.indexOf(" list.addEventListener('click'")),scope);
 return {scope,form,calls,open:feed=>scope.openFeed(feed),submit:()=>form.events.submit({preventDefault(){}}),closes:()=>closes,refreshes:()=>refreshes};
}

test('workflow capability hydrates from saved settings and resets for an unconfigured or new workflow',()=>{
 const h=fixture(),feed={id:'feed-id',kb_name:'Library',workflow_settings:{saved_workflow_types:['email'],html_attachments_supported:true}};
 h.open(feed);assert.equal(h.form.elements.html_attachments_supported.checked,true);
 h.open({...feed,workflow_settings:{saved_workflow_types:['email']}});assert.equal(h.form.elements.html_attachments_supported.checked,false);
 h.form.elements.html_attachments_supported.checked=true;h.open();assert.equal(h.form.elements.html_attachments_supported.checked,false);
});

test('workflow settings explicitly send both true and false booleans while blank stored URLs remain blank',async()=>{
 for(const supported of [true,false]){
  const h=fixture();h.form.elements.html_attachments_supported.checked=supported;await h.submit();
  assert.equal(h.calls.length,1);assert.equal(h.calls[0].html_attachments_supported,supported);assert.equal(typeof h.calls[0].html_attachments_supported,'boolean');
  assert.equal(h.calls[0].email_workflow_url,'');assert.equal(h.calls[0].teams_workflow_url,'');assert.equal(h.calls[0].action,'update');
  assert.equal(h.closes(),1);assert.equal(h.refreshes(),1);
 }
});

test('editing an email workflow URL requires attachment mapping to be confirmed again',()=>{
 const h=fixture();h.open({id:'feed-id',kb_name:'Library',workflow_settings:{saved_workflow_types:['email'],html_attachments_supported:true}});
 assert.equal(h.form.elements.html_attachments_supported.checked,true);
 h.form.elements.email_workflow_url.value='https://workflow.example/new';h.form.elements.email_workflow_url.events.input();
 assert.equal(h.form.elements.html_attachments_supported.checked,false);
});

test('a saved profile selection reopens and excludes the task URL from submission',async()=>{
 const h=fixture();
 h.open({id:'feed-id',kb_name:'Library',workflow_settings:{teams_workflow_source:'chat',task_teams_workflow_saved:true}});
 const source=h.form.elements.teams_workflow_source;
 const input=h.form.elements.teams_workflow_url;
 assert.equal(source.value,'chat');
 assert.equal(input.disabled,true);
 source.value='task';source.events.change();
 assert.equal(input.disabled,false);
 input.value='task-only';
 source.value='channel';source.events.change();
 await h.submit();
 assert.equal(h.calls[0].teams_workflow_source,'channel');
 assert.equal('teams_workflow_url' in h.calls[0],false);
 h.open();
 assert.equal(source.value,'task');
 assert.equal(input.disabled,false);
});

test('personal email omits task URL and attachment capability and preserves the inactive task setting',async()=>{
 const h=fixture(),fields=h.form.elements,select=fields.email_workflow_source;
 h.open({id:'feed-id',workflow_settings:{email_workflow_source:'email',task_email_workflow_saved:true,
  task_html_attachments_supported:false,html_attachments_supported:true}});
 assert.equal(select.value,'email');
 assert.equal(fields.email_workflow_url.disabled,true);
 assert.equal(fields.html_attachments_supported.disabled,true);
 assert.match(h.scope.workflows.fields[0].profile.textContent,/已映射附件/);
 select.value='task';select.events.change();
 assert.equal(fields.html_attachments_supported.checked,false);
 assert.equal(fields.html_attachments_supported.disabled,false);
 assert.equal(fields.email_workflow_url.disabled,false);
 fields.email_workflow_url.value='task-only';
 fields.html_attachments_supported.checked=true;
 select.value='email';select.events.change();
 await h.submit();
 assert.equal(h.calls[0].email_workflow_source,'email');
 assert.equal('email_workflow_url' in h.calls[0],false);
 assert.equal('html_attachments_supported' in h.calls[0],false);
 h.open();
 assert.equal(select.value,'task');
 assert.equal(fields.email_workflow_url.value,'');
 assert.equal(fields.html_attachments_supported.checked,false);
});

test('a removed personal workflow stays selected and returning from profile refreshes only current availability',async()=>{
 const h=fixture(),controller=h.scope.workflows,fields=h.form.elements;
 const restored={email_choice:{target:'email',saved:true,html_attachments_supported:false},teams_choices:[]};
 const removed={email_choice:{target:'email',saved:false},teams_choices:[]};
 h.open({id:'feed-id',workflow_settings:{email_workflow_source:'email'}});
 h.scope.fetch=async()=>({ok:true,json:async()=>removed});
 await controller.refresh();
 assert.equal(fields.email_workflow_source.value,'email');
 assert.equal(fields.email_workflow_url.disabled,true);
 assert.match(controller.fields[0].profile.textContent,/已移除/);
 fields.teams_workflow_url.value='task-draft';fields.teams_workflow_url.events.input();
 controller.load({email_workflow_source:'email'},true);
 assert.equal(fields.teams_workflow_url.value,'task-draft');
 let finish;
 h.scope.fetch=()=>new Promise(resolve=>{finish=resolve;});
 const stale=controller.refresh();
 h.scope.fetch=async()=>({ok:true,json:async()=>restored});
 await controller.refresh();
 finish({ok:true,json:async()=>removed});await stale;
 assert.match(controller.fields[0].profile.textContent,/未映射附件/);
 assert.equal(fields.teams_workflow_url.value,'task-draft');
});

test('MCP schedule edits keep authentication and URLs in the profile and leave other feeds editable',async()=>{
 const h=fixture(),field=id=>h.scope.document.getElementById(id);
 const feed={id:'feed-id',kb_name:'Library',mode:'pull',source_type:'mcp',mcp_name:'Reports',cron:'0 7 * * *'};
 h.open(feed);
 assert.equal(field('feedMcpSource').hidden,false);
 assert.equal(field('feedMcpName').textContent,'MCP · Reports');
 for(const id of ['feedModeField','feedUrlField','feedAuthFields','feedSourceHint'])assert.equal(field(id).hidden,true);
 assert.equal(h.form.elements.url.disabled,true);
 assert.equal(h.form.elements.cron.value,feed.cron);
 await h.submit();
 assert.equal(h.calls[0].mode,'pull');
 for(const name of ['url','header_env','authentication','allow_private','mcp_connection'])assert.equal(name in h.calls[0],false);
 h.open({...feed,source_type:'api',url:'https://example.org'});
 assert.equal(field('feedMcpSource').hidden,true);
 assert.equal(field('feedAuthFields').hidden,false);
 assert.equal(h.form.elements.url.disabled,false);
 await h.submit();
 assert.equal(h.calls[1].authentication.mode,'saved');
});

test('the task center reports MCP and general scheduler coverage independently',()=>{
 const indicator={classList:{toggle(name,on){assert.equal(name,'offline');indicator.offline=on;}}};
 const context={document:{getElementById:id=>id==='feedScheduler'?indicator:null},t:value=>value};
 vm.runInNewContext(source.slice(source.indexOf(' function updateScheduler(data){'),source.indexOf(' async function refresh(){')),context);
 const mcp={kind:'collection',source_type:'mcp'},api={kind:'collection'},report={kind:'delivery'};
 for(const [tasks,general,worker,label,offline] of [
  [[mcp,report],false,true,'MCP 调度正常',false],
  [[mcp],true,true,'MCP 调度正常',false],
  [[mcp,api],false,true,'MCP 调度正常，常规采集调度未响应',true],
  [[mcp,api],true,true,'调度服务正常',false],
  [[mcp],true,false,'调度服务正常',false],
  [[mcp],false,false,'调度服务最近未响应',true],
  [[api],false,true,'MCP 调度正常，常规采集调度未响应',true],
  [[],false,true,'MCP 调度正常',false],
  [[mcp],true,undefined,'调度服务正常',false]
 ]){
  context.updateScheduler({tasks,scheduler_recent:general,mcp_scheduler_recent:worker});
  assert.equal(indicator.textContent,label);
  assert.equal(indicator.offline,offline);
 }
});
