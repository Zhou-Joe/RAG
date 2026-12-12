const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const script=fs.readFileSync(path.join(__dirname,'../../static/js/connector.js'),'utf8');
const connection={id:'75f44c62-a7b1-42f5-8678-3ae4be50ea90',name:'Weather <API>',tools:['cities','forecast']};
function element(tag,cls,text){
  return {tag,className:cls,textContent:text,children:[],dataset:{},events:{},parts:{},value:'',
    addEventListener(name,handler){this.events[name]=handler;},
    querySelector(name){return this.parts[name]??=element(name);},
    append(...children){this.children.push(...children);},
    replaceChildren(...children){this.children=children;},
    setAttribute(name,value){this[name]=value;}};
}
async function fixture(delivery=false){
  const document=element(),source=element(),select=element(),tools=element(),dialog=element();
  source.dataset.connectionsUrl='/connections';
  document.getElementById=id=>delivery?null:{connectorSource:source,connectorSourceSelect:select,connectorMcpTools:tools,connectorMcpDialog:dialog}[id];
  let connections=[connection];
  const requests=[];
  const scope={document,prompt:{focus(){}},page:element(),window:element(),tabSignal:undefined,thread:[],submitting:false,welcome:element(),el:element,
    syncComposer:job=>scope.syncMcpSource(job),
    request:async(url)=>{requests.push(url);return {connections};},
    ingestMode:()=> 'tracker',selectedFields:()=>new Set(),availableFields:()=>[],writeModes:new Map(),detailStates:new Map()};
  vm.runInNewContext(script.slice(script.indexOf('  const source = document.getElementById'),script.indexOf('  function turn(job, index)')),scope);
  await new Promise(resolve=>setImmediate(resolve));
  return {scope,select,source,tools,dialog,requests,connections:rows=>{connections=rows;}};
}
test('MCP builder shows tool names and sends only the connection ID on the first turn',async()=>{
  const {scope,source,select,tools,requests}=await fixture();
  assert.deepEqual(requests,['/connections']);
  assert.deepEqual({...scope.draftMessage(null,'collect')},{prompt:'collect'});
  assert.equal(select.querySelector('optgroup').children[0].textContent,'MCP · Weather <API>');
  select.value=connection.id;
  select.events.change();
  assert.equal(scope.welcome.querySelector('.cx-prompts').hidden,true);
  assert.deepEqual(tools.querySelector('div').children.map(item=>item.textContent),connection.tools);
  assert.deepEqual({...scope.draftMessage(null,'collect')},{prompt:'collect',mcp_connection:connection.id});
  const saved={mcp_connection:connection.id,mcp_name:connection.name};
  scope.syncMcpSource(saved);
  assert.equal(select.hidden,true);
  assert.equal(source.querySelector('#connectorMcpName').textContent,'MCP · Weather <API>');
  assert.deepEqual({...scope.draftMessage(saved,'hourly')},{feedback:'hourly'});
});
test('returning from profile updates connections without silently changing a removed selection to web',async()=>{
  const {scope,source,select,requests,connections}=await fixture();
  select.value=connection.id;
  source.querySelector('a').events.click();
  connections([]);
  scope.window.events.focus();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.length,2);
  assert.throws(()=>scope.draftMessage(null,'collect'),/MCP/);
  select.value='';
  select.events.change();
  assert.equal(scope.welcome.querySelector('.cx-prompts').hidden,false);
  assert.deepEqual({...scope.draftMessage(null,'collect')},{prompt:'collect'});
});
test('delivery builder never fetches or attaches MCP connections',async()=>{
  const {scope,requests}=await fixture(true);
  scope.syncMcpSource(null);
  assert.equal(requests.length,0);
  assert.deepEqual({...scope.draftMessage(null,'send')},{prompt:'send'});
});
test('approval shows selected tools in order and hides the standalone download for MCP',async()=>{
  const {scope}=await fixture();
  const job={id:'preview',status:'ready',spec:{name:'Forecast',url:'https://example.org'},preview:{valid:true,items:1},download_url:'/download'};
  const nodes=node=>[node,...node.children.flatMap(nodes)];
  assert.ok(nodes(scope.previewCard(job)).some(item=>item.href==='/download'));
  const result=nodes(scope.previewCard({...job,mcp_connection:connection.id,mcp_name:connection.name,mcp_tools:connection.tools}));
  assert.deepEqual(result.filter(item=>item.tag==='code').map(item=>item.textContent),connection.tools);
  assert.ok(!result.some(item=>item.href==='/download'||String(item.textContent).includes(job.spec.url)));
});

test('a stale list response cannot discard or replace a newly saved inline MCP connection',async()=>{
  const {scope,dialog,select,tools}=await fixture();
  const requests=[];
  scope.request=()=>new Promise(resolve=>requests.push(resolve));
  const stale=scope.loadConnections();
  const saved={id:'second',name:'Second',tools:['second_tool']};
  dialog.events['mcp:saved']({detail:saved});
  assert.equal(select.value,saved.id);
  requests[0]({connections:[connection]});
  await stale;
  assert.deepEqual({...scope.draftMessage(null,'run')},{prompt:'run',mcp_connection:saved.id});
  assert.deepEqual(tools.querySelector('div').children.map(item=>item.textContent),saved.tools);
  select.value=connection.id;
  select.events.change();
  requests[1]({connections:[saved,connection]});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(select.value,connection.id);
  assert.deepEqual(tools.querySelector('div').children.map(item=>item.textContent),connection.tools);
});
