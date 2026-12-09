/* Read-only extraction conversations. Append new events without replacing open disclosures or focus. */
(() => {
  'use strict';
  const root = document.getElementById('trkHistory');
  if (!root) return;
  const byId = id => document.getElementById(id);
  const history = byId('trkMonitorRuns'), thread = byId('trkMonitorEvents'), picker = byId('trkRunPicker');
  const live = byId('trkMonitorLive'), sync = byId('trkMonitorState'), latest = byId('trkLatest');
  const names = {list_files:'列出文件', search:'搜索正文', read:'读取片段', read_page:'读取 PDF 页',
    neighbors:'查看相邻片段', kb_neighbor_chunk:'查看相邻片段', describe_table:'查看表头', query_tracker:'查询表格',
    query_image:'核对 PDF 原图', search_pages:'查找 PDF 页', inspect_pages:'核对原页', rules:'读取登记规则', recall:'回看证据',
    list_evidence:'列出证据', save_record:'写入追踪表'};
  const node = (tag, cls, text) => {
    const item = document.createElement(tag);
    if (cls) item.className = cls;
    if (text != null) item.textContent = text;
    return item;
  };
  const fmtTime = s => new Date(s * 1000).toLocaleTimeString([], {hour12:false});
  const fmtStart = s => new Date(s * 1000).toLocaleString([], {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'});
  const status = r => r.error ? '失败' : r.finished ? '完成' : '进行中';
  const duration = s => (s >= 60 ? Math.floor(s/60) + ' 分 ' + Math.floor(s%60) : s) + ' 秒';
  const atBottom = () => thread.scrollHeight - thread.scrollTop - thread.clientHeight < 40;
  const line = (box, text, cls) => box.appendChild(node('p', cls, text));
  function details(box, title) {
    const wrap = node('details','rag-work'), body = node('div','trk-info');
    wrap.append(node('summary',null,title),body); box.append(wrap);
    return body;
  }
  function block(box, title, value) {
    if (value == null || value === '') return;
    let content = value;
    if (typeof value === 'string') { try { content = JSON.parse(value); } catch { /* free text */ } }
    const raw=node('pre',null,typeof content === 'string' ? content : JSON.stringify(content,null,2));
    raw.setAttribute('translate','no'); box.append(node('h3',null,title),raw);
  }
  function excerpt(part) {
    if (!part?.chars) return '';
    const head = part.head || '', tail = part.tail || '';
    // The retained head and tail may overlap on short replies.
    return head + (tail ? (part.chars > head.length + tail.length ? '\n…\n' : '') + tail.slice(Math.max(0,head.length+tail.length-part.chars)) : '');
  }
  let selected = Number(new URLSearchParams(location.search).get('run')) || null;
  let identity = null, started = 0, offset = 0, round = null, roundNo = 0, ending = null;
  let controller = null, timer = null, failures = 0;
  const sidebar = new Map();
  function showRuns(runs) {
    const ids = new Set(runs.map(r => r.id));
    for (const [id, pair] of sidebar) if (!ids.has(id)) { pair.button.remove(); pair.option.remove(); sidebar.delete(id); }
    let previousButton = null, previousOption = null;
    for (const r of runs) {
      let pair = sidebar.get(r.id);
      if (!pair) {
        const button = node('button','conv-item'), title = node('span','conv-title'), meta = node('span','conv-meta');
        const badge = node('span','conv-state'), option = node('option'); option.value = r.id;
        button.type = 'button'; button.append(title,meta,badge); button.addEventListener('click',() => select(r.id));
        pair = {button,title,meta,badge,option}; sidebar.set(r.id,pair);
      }
      const {button,title,meta,badge,option} = pair;
      const set = (el, val) => { if (el.textContent !== val) el.textContent = val; };
      set(title,r.name); title.setAttribute('translate','no'); set(badge,status(r));
      set(meta,fmtStart(r.started)+' · '+r.model_calls+' 次模型调用');
      set(option, r.name+' · '+fmtStart(r.started)+' · '+status(r));
      button.classList.toggle('active',r.id===selected); button.classList.toggle('is-error',Boolean(r.error));
      button.setAttribute('aria-current',String(r.id===selected));
      const next = previousButton ? previousButton.nextElementSibling : history.firstElementChild;
      if (next !== button) history.insertBefore(button,next);
      const nextOpt = previousOption ? previousOption.nextElementSibling : picker.firstElementChild;
      if (nextOpt !== option) picker.insertBefore(option,nextOpt);
      previousButton=button; previousOption=option;
    }
    picker.disabled = !runs.length; picker.value = selected ?? '';
  }
  function assistant(label) {
    const article = byId('trkAssistant').content.firstElementChild.cloneNode(true);
    article.querySelector('.trk-round').textContent = label; thread.append(article);
    return article.querySelector('.bubble');
  }
  function begin(r) {
    thread.replaceChildren(); round=null; roundNo=0; ending=null; offset=0;
    byId('trkTitle').textContent=r.name;
    const msg=node('div','msg user'), who=node('div','msg-who'), bubble=node('div','bubble');
    who.append(node('span','who-name','抽取任务 · '+fmtStart(r.started)));
    line(bubble,'提取「'+r.name+'」的追踪表字段。');
    if (r.fields?.length) line(bubble,r.fields.join('、'));
    if (r.instruction) line(bubble,r.instruction);
    msg.append(who,bubble); thread.append(msg);
  }
  function startRound(step) {
    const t = step.started ?? (step.kind==='model' ? Math.max(started,step.t-(step.seconds||0)) : step.t);
    round = {box:assistant('第 '+(++roundNo)+' 轮 · '+fmtTime(t)), decided:false};
  }
  function showStep(step) {
    if (!round || (step.kind==='model' && !step.images) || (step.kind==='turn' && round.decided)) startRound(step);
    const box=round.box;
    if (step.kind==='model') {
      const spoken=excerpt(step.reply);
      if (step.error) line(box,step.error,'trk-bad');
      else if (spoken && !step.tools?.length) line(box,spoken);
      const info=details(box,(step.images ? '核对原页' : '模型调用')+' · '+duration(step.seconds));
      const facts=node('div','trk-facts'); info.append(facts);
      const fact=(label,value) => { if(value!=null) facts.append(node('span',null,label+' '+value)); };
      fact('开始',fmtTime(step.started ?? Math.max(started,step.t-(step.seconds||0)))); fact('结束',fmtTime(step.t));
      fact('请求字节',step.request_bytes); fact('输入 token',step.tokens?.prompt_tokens);
      fact('输出 token',step.tokens?.completion_tokens); fact('缓存命中 token',step.tokens?.cached_tokens);
      fact('输出上限',step.max_tokens > 0 ? step.max_tokens+' token' : '服务默认');
      fact('结束原因',step.finish); if (step.images) fact('图片',step.images);
      if (step.timeout) fact('超时设置',step.timeout+' 秒');
      if (step.tools?.length) { fact('工具',step.tools.join('、')); if(spoken) block(info,'模型返回',spoken); }
    } else if (step.kind==='turn') {
      round.decided=true;
      const calls=Array.isArray(step.reply) ? step.reply : (step.reply?.calls || []);
      const saving=step.reply?.done || calls.some(c=>c?.tool==='save_record');
      line(box,saving ? '准备登记字段。' : calls.length ? '请求调用 '+calls.length+' 个工具。' : '模型未给出可执行的工具调用。');
      if (calls.length || step.reply) block(details(box,'查看模型决定'),'调用请求',step.reply);
    } else if (step.kind==='tool') {
      const title=(names[step.tool] || step.tool || '工具调用')+(step.source && step.source!=='None' ? ' · '+step.source : '')+(step.error ? ' · 失败' : '');
      const info=details(box,title);
      line(info,fmtTime(step.t)+' · 开始后 '+duration(Math.max(0,Number((step.t-started).toFixed(1)))),'trk-round');
      if (step.error) line(box,step.error,'trk-bad');
      block(info,'参数',step.call); block(info,'返回内容',step.result);
      if (step.found?.length) block(info, step.tool==='save_record' ? '登记字段' : '结果编号',step.found);
      if (!step.error && !step.result && !step.found?.length) line(info,'无其他返回内容。');
      if(step.tool==='save_record' && !step.error && Array.isArray(step.call?.updates)) {
        const values=node('dl','trk-fields'); values.setAttribute('translate','no');
        for(const item of step.call.updates) {
          if (!item || !step.found?.includes(item.field)) continue;
          values.append(node('dt',null,item.field),node('dd',null,typeof item.value==='object'?JSON.stringify(item.value):item.value));
        }
        if(values.childElementCount) box.append(values);
      }
    } else {
      block(details(box,'调用记录'),'详情',step);
    }
  }
  function render(data) {
    const r=data.runs.find(item=>item.id===data.selected);
    selected=r?.id ?? null; showRuns(data.runs);
    if (!r) {
      identity=null; started=0; offset=0; round=null; ending=null;
      byId('trkTitle').textContent='AI 调用历史';
      thread.replaceChildren(node('p','conv-empty','暂无调用记录。历史会在服务重启后清空。'));
      latest.hidden=true; return;
    }
    const key=r.id+'/'+r.started, fresh=identity!==key || offset!==data.offset;
    const stick=fresh || atBottom();
    if(fresh) { identity=key; started=r.started; begin(r); }
    for(const step of data.events) showStep(step);
    offset+=data.events.length;
    if(!ending && r.finished) {
      ending=assistant(r.error ? '抽取失败' : '抽取完成');
      if(r.error) ending.classList.add('trk-failed');
      line(ending,r.error || '本次抽取已完成。',r.error?'trk-bad':'');
      line(ending,duration(r.seconds)+' · '+r.model_calls+' 次模型调用 · '+r.tool_calls+' 次工具调用','trk-round');
    }
    if(stick) thread.scrollTop=thread.scrollHeight;
    latest.hidden=atBottom();
  }
  function schedule() {
    clearTimeout(timer);
    // Each failed read waits twice as long, so a restarting app is not asked again at once.
    if(live.checked && !document.hidden) timer=setTimeout(load,Math.min(2500*2**failures,20000));
  }
  async function load() {
    clearTimeout(timer); controller?.abort();
    const active=new AbortController(); controller=active;
    const url=new URL(root.dataset.url,location.href); url.searchParams.set('view','chat');
    if(selected) { url.searchParams.set('run',selected); url.searchParams.set('after',offset); url.searchParams.set('started',started); }
    try {
      const res=await fetch(url,{signal:active.signal,headers:{'X-Requested-With':'XMLHttpRequest'},cache:'no-store'});
      if (!res.ok) throw Error(res.status===403 ? '当前账号没有查看权限' : 'HTTP '+res.status);
      const data=await res.json();
      if(controller!==active) return;
      failures = 0;
      render(data); sync.textContent='更新于 '+fmtTime(Date.now()/1000);
    } catch(e) {
      if(controller===active && e.name!=='AbortError') { failures++; sync.textContent='读取失败，'+e.message; }
    } finally {
      if(controller===active) { controller=null; schedule(); }
    }
  }
  function select(id) {
    if(id===selected && identity) return;
    selected=id;
    const url=new URL(location.href); url.searchParams.set('run',id); window.history.replaceState(null,'',url);
    load();
  }
  picker.addEventListener('change',()=>select(Number(picker.value)));
  live.addEventListener('change',()=>{ if(live.checked) load(); else clearTimeout(timer); });
  byId('trkRefresh').addEventListener('click',load);
  latest.addEventListener('click',()=>{ thread.scrollTop=thread.scrollHeight; });
  thread.addEventListener('scroll',()=>{ latest.hidden=atBottom(); },{passive:true});
  document.addEventListener('visibilitychange',()=>{ if(document.hidden) clearTimeout(timer); else if(live.checked) load(); });
  window.addEventListener('pagehide',()=>{clearTimeout(timer);controller?.abort();controller=null;});
  window.addEventListener('pageshow',event=>{if(event.persisted) load();});
  load();
})();
