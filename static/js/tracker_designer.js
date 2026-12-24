(() => {
  'use strict';
  const root = document.getElementById('trackerDesigner');
  if (!root) return;
  const projects = root.hasAttribute('data-projects');
  const tabSignal = window.FosLibrary?.signal;
  const get = key => root.querySelector('[data-' + key + ']');
  const t = value => window.FOSI18n?.t(value) || value;
  const node = (tag, value) => {
    const n = document.createElement(tag);
    if (value !== undefined) n.textContent = value;
    return n;
  };
  const msg = (key, value = '') => {const n = get(key); n.textContent = t(value); n.hidden = !value;};
  const button = (label, fn) => {
    const b = node('button', t(label)); b.type = 'button'; b.className = 'btn sm outline';
    b.addEventListener('click', fn); return b;
  };
  const bind = (key, action) => get(key)?.addEventListener('click', () => {
    Promise.resolve().then(action).catch(err => msg('error', err.message));
  });
  function options(select, entries, value) {
    select.replaceChildren(...entries.map(([key, label]) => new Option(label, key)));
    if (entries.some(([key]) => key === value)) select.value = value;
  }
  function inputBox(parent, label, value, tag, choices) {
    const wrap = node('label', t(label)), input = node(tag);
    if (choices) options(input, choices, value);
    else {input.type = 'text'; input.value = value || '';}
    input.setAttribute('aria-label', t(label)); wrap.append(input); parent.append(wrap); return input;
  }
  async function api(action, values = {}, post = false) {
    const url = new URL(root.dataset.url, location.href);
    const opt = {headers:{Accept:'application/json'}};
    if (post) {
      opt.method = 'POST'; opt.headers['Content-Type'] = 'application/json';
      opt.headers['X-CSRFToken'] = root.querySelector('[name=csrfmiddlewaretoken]').value;
      opt.body = JSON.stringify({action, ...values});
    } else {
      opt.signal = tabSignal;
      url.searchParams.set('action', action);
      for (const [k,v] of Object.entries(values)) if (v !== null && v !== undefined) url.searchParams.set(k, v);
    }
    const response = await fetch(url, opt);
    const result = await response.json().catch(() => ({}));
    tabSignal?.throwIfAborted();
    if (!response.ok) throw new Error(result.error || t('读取失败，请重试。'));
    return result;
  }

  let sheets = [], rawFields = [], active = null, editing = null, draft = null, examples = [];
  let selected = new Map(), filePage = 1, page = 1, colPage = 1, view = 'saved';
  let filesVersion = 0, liveVersion = 0, editorVersion = 0, poll, searchTimer, fileTimer, canManage = false;
  tabSignal?.addEventListener('abort', () => {
    clearTimeout(poll);
    clearTimeout(searchTimer);
    clearTimeout(fileTimer);
    delete document.documentElement.dataset.designedSheet;
  });
  const types = [['text','文本'],['number','数值'],['date','日期'],['time','时间']].map(([k,v])=>[k,t(v)]);
  const ops = [['last','最后非空值'],['count','记录数'],['sum','求和'],['avg','平均值'],['min','最小值'],['max','最大值']].map(([k,v])=>[k,t(v)]);
  const fieldInputs = new Map(), measureInputs = new Map();
  const names = () => [...fieldInputs.values()].map(f => f.label.value.trim()).filter(Boolean);
  const blank = () => ({label:'',type:'text',group:'',hint:'',column:''});
  const fieldOpts = () => [['', t('请选择')], ...names().map(n => [n,n])];

  const drawTable = window.TrackerViews.drawTable;
  let groupedSort='', groupedDesc=false;
  const projection = window.TrackerViews.controls(root, () => {groupedSort='';page=colPage=1; loadGrid();});
  function drawTabs() {
    const nav = get('tabs'), archive = get('archive-list');
    nav.replaceChildren(); archive.replaceChildren();
    get('navigation').hidden = !sheets.length;
    if (!sheets.length) return;
    for (const sheet of [...sheets, null]) {
      const b = button(sheet ? sheet.definition.name : '原始记录', () => selectSheet(sheet));
      b.setAttribute('aria-pressed', String(sheet?.id === active?.id));
      (sheet === sheets[0] ? nav : archive).append(b);
    }
    if (get('archive').open) {
      get('archive').open = false;
      get('archive').querySelector('summary').focus();
    }
  }
  function closeEditor() {
    editorVersion++; filesVersion++; get('editor').hidden=true; get('controls').disabled=false; msg('progress');
  }
  const strip = get('extraction-bar'), fieldList = get('extraction-list');
  let extracted = [...fieldList.children].map(item=>item.textContent);
  let displayed = extracted;
  function showExtractionFields() {
    // Document designs have their own schema. Record views only project existing fields.
    const spec = active?.definition;
    const labels = spec?.source === 'documents' ? spec.fields.map(field=>field.label) : extracted;
    if (labels.length === displayed.length && labels.every((label,i)=>label === displayed[i])) return;
    displayed = labels;
    strip.hidden = !labels.length;
    get('extraction-count').textContent = labels.length;
    fieldList.replaceChildren(...labels.map(label=>node('li',label)));
  }
  document.addEventListener('tracker:extraction-fields', event=>{
    extracted=event.detail;
    showExtractionFields();
  }, {signal:tabSignal});

  function selectSheet(sheet, updateUrl=true) {
    clearTimeout(poll); liveVersion++; closeEditor(); msg('error');
    active=sheet; groupedSort='';page=colPage=1;
    view=sheet?.definition.view.kind==='detail'?'detail':'saved';
    if(get('new')) get('new').textContent=t(sheets.length?'新建设计':'设计追踪表');
    if(get('edit')) get('edit').hidden=!sheet;
    if (updateUrl) {
      const url = new URL(location.href);
      if (!sheets.length || (projects ? !sheet : sheet?.id === sheets[0].id)) {
        url.searchParams.delete('tracker_view');
        if (url.searchParams.has('record') || document.getElementById('trkRecords')) {
          for (const key of ['record','status','page','per']) url.searchParams.delete(key);
        }
      } else {
        url.searchParams.set('tracker_view', sheet ? sheet.id : 'archive');
      }
      history.replaceState(history.state, '', url);
    }
    document.documentElement.dataset.designedSheet=sheet ? 'active' : '';
    get('live').hidden=!sheet; drawTabs();
    showExtractionFields();
    document.dispatchEvent(new CustomEvent('tracker:scope', {detail:{kind:'sheet', sheet:sheet?.id}}));
    if (!sheet) return;
    projection.reset(sheet.definition.fields);
    projection.set(view);
    get('view=saved').hidden = sheet.definition.view.kind==='detail';
    get('title').textContent=sheet.definition.name; get('description').textContent=sheet.definition.grain;
    get('search').value=''; get('desc').checked=false;
    get('end').value='';
    const opts=sheet.definition.fields.map(f=>[f.label,f.label]);
    options(get('filter'),[['',t('全部字段')],...opts],''); options(get('sort'),[['',t('默认顺序')],...opts],'');
    updateFilter(); get('result').replaceChildren(); loadGrid();
  }
  function updateFilter(){
    const field=get('filter').value, type=active?.definition.fields.find(f=>f.label===field)?.type;
    const choices=[['contains',t('包含')],['eq',t('等于')]];
    if(type&&type!=='text')choices.push(['gte',t('大于等于')],['lte',t('小于等于')],['between',t('介于')]);
    options(get('op'),choices,get('op').value);
    get('op-wrap').hidden=!field;get('end-wrap').hidden=!field||get('op').value!=='between';
  }
  async function loadGrid() {
    if (!active) return;
    const id=++liveVersion, cfg=active.definition;
    clearTimeout(poll); msg('error');
    const flat=view==='detail';
    get('view-picker').value=view;
    get('sort-wrap').hidden=get('desc-wrap').hidden=!flat;
    root.querySelector('[data-tracker-filter-toggle]').classList.toggle('has-filters',
      Boolean(get('filter').value || (flat && (get('sort').value || get('desc').checked))));
    try {
      const params={sheet:active.id,page,column_page:colPage,detail:flat?'1':'0', ...projection.params(),
        q:get('search').value,field:get('filter').value,op:get('op').value,end:get('end').value,
        sort:get('sort').value,desc:get('desc').checked?'1':'0',header_sort:groupedSort,header_desc:groupedDesc?'1':'0',
        feed:document.getElementById('feedKbFeed')?.value};
      const data=await api('data',params);
      if(id!==liveVersion) return;
      const {q,field,op,end,feed}=params;
      const type=active.definition.fields.find(f=>f.label===field)?.type;
      const filters={feed, q:field?'':q, field, value:field?q:'', match:field?op:'', end:op==='between'?end:'',
        type:op!=='contains' && ['date','number'].includes(type)?type:''};
      document.dispatchEvent(new CustomEvent('tracker:scope', {detail:{kind:'sheet',sheet:active.id,filters}}));
      const g=data.grid; page=g.page; colPage=g.column_page; drawTable(get('result'),g,{
        key:flat?JSON.stringify(get('sort').value):groupedSort,desc:flat?get('desc').checked:groupedDesc,
        select:key=>{if(typeof key==='string'){get('desc').checked=get('sort').value===key?!get('desc').checked:false;get('sort').value=key;}
          else{const next=JSON.stringify(key);groupedDesc=groupedSort===next?!groupedDesc:false;groupedSort=next;}
          page=1;loadGrid();}
      });
      get('page').textContent=g.total+' '+t(flat?'条记录':'个分组')+' · '+page+' / '+g.pages;
      get('prev').disabled=page<=1; get('next').disabled=page>=g.pages;
      get('col-controls').hidden=g.column_pages<=1; get('col-page').textContent=colPage+' / '+g.column_pages;
      get('col-prev').disabled=colPage<=1; get('col-next').disabled=colPage>=g.column_pages;
      const c=data.counts, pending=(c.pending||0)+(c.running||0);
      msg('state',cfg.source==='documents' ? [t('已整理文件')+' '+(c.ready||0),
        ...(pending?[t('处理中')+' '+pending]:[]),...(c.failed?[t('失败')+' '+c.failed]:[])].join(' · ') : '');
      get('failure').hidden=!data.failed.length;
      get('failure').querySelector('ul').replaceChildren(...data.failed.map(([n,e])=>node('li',n+' · '+e)));
      if(pending) poll=setTimeout(loadGrid,3000);
    } catch(err) {if(id===liveVersion){get('result').replaceChildren();msg('error',err.message);}}
  }

  function showSelected(){
    get('picked').replaceChildren();
    for (const [id,name] of selected) {
      const b=button(name+' ×',()=>{selected.delete(id); showSelected(); syncChecks();});
      b.setAttribute('aria-label',t('移除参考文件')+' '+name); get('picked').append(b);
    }
    get('file-count').textContent=selected.size+' / 6';
  }
  function syncChecks(){
    get('files').querySelectorAll('input').forEach(n=>{n.checked=selected.has(n.value);n.disabled=!n.checked&&selected.size>=6;});
  }
  async function files(first=false) {
    const id=++filesVersion;
    try {
      const data=await api('files',{q:get('file-find').value, page:filePage,sheet:editing?.id});
      if(id!==filesVersion) return;
      filePage=data.page;
      if(first){
        const initial=editing ? data.selected : data.files.slice(0,1);
        selected=new Map(initial.map(d=>[d.id,d.original_name]));
      }
      get('files').replaceChildren();
      for(const f of data.files) {
        const l=node('label'),check=node('input'); check.type='checkbox';check.value=f.id;
        const name=node('span',f.original_name);name.translate=false;l.append(check,name);get('files').append(l);
        if(f.split_pdf_reports) l.append(node('small',t('合订报告')));
        check.onchange=()=>{if(check.checked)selected.set(f.id,f.original_name);else selected.delete(f.id);showSelected();syncChecks();};
      }
      if(!data.files.length)get('files').append(node('p',t('没有可选文件。请先上传文件并等待入库完成。')));
      if(first && !editing && !data.files.length && rawFields.length && !get('file-find').value){
        get('source').value='records';get('file-box').hidden=true;
      }
      get('file-prev').disabled=filePage<=1;get('file-next').disabled=filePage>=data.pages;
      get('file-page').textContent=filePage+' / '+data.pages;showSelected();syncChecks();
    } catch(err){if(id===filesVersion)msg('error',err.message);}
  }

  function addField(f) {
    const wrap=node('div');wrap.className='ts-field';get('fields').append(wrap);
    const row={};
    row.label=inputBox(wrap,'字段名',f.label, draft.source==='records'?'select':'input',
      draft.source==='records' ? [['',''],...rawFields.map(s=>[s,s])] : null);
    row.type=inputBox(wrap,'数据类型',f.type,'select',types);
    row.group=inputBox(wrap,'上层表头',f.group,'input');
    const more=node('details');more.append(node('summary',t('抽取设置')));wrap.append(more);
    row.hint=inputBox(more,'抽取说明',f.hint,'input');row.column=inputBox(more,'直接对应的 Excel 列',f.column,'input');
    more.hidden=draft.source==='records';
    const move=direction=>{const other=direction<0?wrap.previousElementSibling:wrap.nextElementSibling;
      if(!other)return;if(direction<0)other.before(wrap);else other.after(wrap);refreshAxes();};
    wrap.append(button('上移',()=>move(-1)),button('下移',()=>move(1)),button('移除',()=>{
      fieldInputs.delete(wrap);wrap.remove();refreshAxes();
    }));
    fieldInputs.set(wrap,row);
    row.label.addEventListener('change',refreshAxes);
  }
  function addMeasure(m={field:'',op:'last',label:''}){
    const wrap=node('div');wrap.className='ts-measure';get('measures').append(wrap);
    const op=inputBox(wrap,'计算方式',m.op,'select',ops),field=inputBox(wrap,'指标字段',m.field,'select',fieldOpts());
    const label=inputBox(wrap,'指标名称',m.label,'input');
    op.onchange=()=>{field.disabled=op.value==='count';};op.onchange();
    wrap.append(button('移除',()=>{measureInputs.delete(wrap);wrap.remove();}));
    measureInputs.set(wrap,{op,field,label});
  }
  function refreshAxes(){
    const fields=fieldOpts();
    for(const select of [...get('axes').querySelectorAll('select'),get('column'),...Array.from(measureInputs.values(),m=>m.field)])
      options(select,fields,select.value);
  }
  function formMode(){
    const k=get('kind').value;get('axes').hidden=get('measure-box').hidden=k==='detail';
    get('column-wrap').hidden=k!=='pivot';
  }
  function writeDraft(d){
    draft=structuredClone(d);get('draft').hidden=false;get('name').value=d.name;get('grain').value=d.grain;
    get('fields').replaceChildren();fieldInputs.clear();
    for(const f of d.fields)addField(f);
    get('kind').value=d.view.kind;get('axes').replaceChildren();
    for(let i=0;i<3;i++)inputBox(get('axes'),i?t('次级分组')+' '+i:'行分组',d.view.rows[i]||'','select',fieldOpts());
    options(get('column'),fieldOpts(),d.view.column);
    get('measures').replaceChildren();measureInputs.clear();
    for(const m of d.view.measures)addMeasure(m);
    formMode();get('range').hidden=d.source==='records';
  }
  function readDraft(){
    return {source:get('source').value,name:get('name').value.trim(),grain:get('grain').value.trim(),
      split_pdf_reports:get('source').value==='documents' && !!get('split-reports')?.checked,
      fields:[...get('fields').children].map(w=>Object.fromEntries(Object.entries(fieldInputs.get(w)).map(([k,v])=>[k,v.value.trim()]))),
      view:{kind:get('kind').value,rows:[...get('axes').querySelectorAll('select')].map(s=>s.value).filter(Boolean),
        column:get('column').value, measures:[...measureInputs.values()].map(m=>({op:m.op.value,field:m.field.value,
        label:m.label.value.trim()||m.field.value||t('记录数')}))}};
  }
  function showSamples(data){
    examples=data.examples;drawTable(get('preview-grid'),data.grid);
    const files = new Map(examples.filter(row => row.document && row.url).map(row => [row.document, row]));
    const proof = get('proof');
    proof.hidden = files.size < 2;
    proof.querySelector('ul').replaceChildren(...Array.from(files.values(), row => {
      const li = node('li'), link = node('a', row.source);
      link.href = row.url;
      li.append(link);
      return li;
    }));
  }
  function rearrange(){
    if(!draft || !examples.length)return;
    const spec=readDraft(), v=spec.view;
    if(v.kind==='detail'){
      drawTable(get('preview-grid'),{headers:spec.fields.map(f=>({label:f.label,group:f.group})),
        rows:examples.map(r=>({...r,cells:spec.fields.map(f=>r.values[f.label])}))});return;
    }
    if(!v.rows.length || !v.measures.length || (v.kind==='pivot'&&!v.column)){
      get('preview-grid').replaceChildren(node('p',t('选择分组与指标即可预览。')));return;
    }
    const keys=new Map(), columns=new Set();
    for(const {values} of examples){
      const axes=v.rows.map(k=>values[k]??null), key=JSON.stringify(axes), col=v.kind==='pivot'?values[v.column]??null:null;
      if(!keys.has(key))keys.set(key,{axes,groups:new Map()});
      const group=keys.get(key).groups;
      if(!group.has(col))group.set(col,[]);group.get(col).push(values);columns.add(col);
    }
    const headers=v.rows.map(label=>({label,group:''}));
    for(const col of columns)for(const m of v.measures)headers.push({label:m.label,group:v.kind==='pivot'?String(col??'—'):''});
    function aggregate(records,m){
      if(!records)return null;
      if(m.op==='count')return records.length;
      const vals=records.map(r=>r[m.field]).filter(value=>value!=null&&value!=='');
      if(!vals.length)return null;
      if(m.op==='last')return vals.at(-1);
      if(m.op==='sum'||m.op==='avg'){
        const nums=vals.map(Number).filter(Number.isFinite);
        if(!nums.length)return null;
        const sum=nums.reduce((a,b)=>a+b,0);return m.op==='sum'?sum:sum/nums.length;
      }
      return vals.reduce((a,b)=>(m.op==='min'?a<b:a>b)?a:b);
    }
    drawTable(get('preview-grid'),{headers,rows:[...keys.values()].map(k=>({cells:[...k.axes,
      ...[...columns].flatMap(col=>v.measures.map(m=>aggregate(k.groups.get(col),m)))]}))});
  }
  async function openEditor(item){
    if(!canManage)return;
    closeEditor();editing=item;draft=null;examples=[];selected=new Map();filePage=1;msg('error');
    get('editor').hidden=false;get('source').disabled=!!item;
    get('instruction').focus();
    get('source').value=item?.definition.source||'documents';
    get('source').querySelector('[value=records]').disabled=!rawFields.length;
    get('file-box').hidden=get('source').value!=='documents';
    if (get('split-reports')) get('split-reports').checked=!!item?.definition.split_pdf_reports;
    get('all').checked=false;get('auto').checked=item?.auto??true;
    get('remove').hidden=!item;
    get('draft').hidden=true;get('proof').hidden=true;get('preview-grid').replaceChildren();
    get('file-find').value='';get('instruction').value='';
    if(item)writeDraft(item.definition);
    if(!get('file-box').hidden)await files(true);
    get('editor').scrollIntoView({block:'nearest'});
  }
  function payload(){return {sheet:editing?.id??null,revision:editing?.revision??null,source:get('source').value,
    split_pdf_reports:get('source').value==='documents' && !!get('split-reports')?.checked,
    documents:get('source').value==='documents'?[...selected.keys()]:[]};}
  async function perform(action){
    if(get('controls').disabled)return;
    const generation=editorVersion, params=payload();
    if(params.source==='documents'&&!selected.size&&!document.querySelector('[data-tracker-references][data-has-external]')&&!(editing&&action==='apply'))throw Error(t('请先选择参考文件。'));
    if(action==='suggest'){
      params.instruction=get('instruction').value;
      if(draft){const current=readDraft();if(current.name&&current.grain&&current.fields.every(f=>f.label))params.current=current;}
    }else params.definition=readDraft();
    if(action==='apply'){
      params.auto=get('auto').checked;params.all_files=get('all').checked;
      const extraction=spec=>JSON.stringify([spec.grain,!!spec.split_pdf_reports,
        spec.fields.map(f=>[f.label,f.type,f.hint||'',f.column||'']).sort()]);
      const reprocess=editing && extraction(editing.definition)!==extraction(params.definition);
      if(params.source==='documents'&&(reprocess || params.all_files)){
        const title=t('确认处理范围');
        const message=t(reprocess?'抽取规则已改变，将重新处理这张表已有的文件。':'将把库内其他已入库文件一并加入这张表。')
          +(reprocess&&params.all_files?' '+t('还会加入库内其他已入库文件。'):'');
        const yes=window.fosConfirm?await window.fosConfirm({title,message}):window.confirm(message);
        if(!yes||generation!==editorVersion)return;
      }
    }
    get('controls').disabled=true;msg('error');msg('progress',action==='apply'?'正在应用…':'正在读取资料并设计表格…');
    try {
      const data=await api(action,params,true);
      if(generation!==editorVersion)return;
      if(action==='apply'){
        sheets=sheets.filter(s=>s.id!==data.sheet.id).concat(data.sheet).sort((a,b)=>b.id-a.id);
        selectSheet(data.sheet);return;
      }
      writeDraft(data.definition);showSamples(data);
    }finally{if(generation===editorVersion){get('controls').disabled=false;msg('progress');}}
  }
  bind('new',()=>openEditor(null));bind('edit',()=>openEditor(active));bind('close',closeEditor);
  bind('remove',async()=>{
    if(!editing)return;
    const target=editing, title=t('删除这张表'), message=t('将删除这张表的设计与生成记录，原文件会保留。');
    const yes=window.fosConfirm?await window.fosConfirm({title,message,danger:true}):window.confirm(message);
    if(!yes)return;
    await api('remove',{sheet:target.id,revision:target.revision},true);
    sheets=sheets.filter(s=>s.id!==target.id);selectSheet(sheets[0]||null);
  });
  bind('manual',()=>{
    if(draft){get('schema').open=true;get('name').focus();return;}
    const cols=get('source').value==='records'?rawFields.slice(0,8):[''];
    writeDraft({name:'',grain:payload().split_pdf_reports?t('每份报告一条记录'):'',fields:cols.map(label=>({...blank(),label})),source:get('source').value,
      view:{kind:'detail',rows:[],column:'',measures:[]}});
    get('schema').open=true;get('name').focus();
  });
  for(const a of ['suggest','preview','apply'])bind(a,()=>perform(a));
  get('source').onchange=()=>{draft=null;examples=[];get('draft').hidden=true;get('file-box').hidden=get('source').value!=='documents';};
  get('split-reports')?.addEventListener('change',()=>{
    if(!draft)return;
    examples=[];get('proof').hidden=true;
    get('preview-grid').replaceChildren(node('p',t('登记方式已更改，请重新读取样例。')));
  });
  bind('add-field',()=>addField(blank()));bind('add-measure',()=>addMeasure());
  get('kind').onchange=()=>{formMode();if(get('kind').value!=='detail'&&!measureInputs.size)addMeasure({op:'count',field:'',label:t('记录数')});};
  get('draft').addEventListener('input',rearrange);
  get('draft').addEventListener('change',rearrange);
  get('draft').addEventListener('click',e=>{if(e.target.closest('[data-fields] button,[data-measures] button'))rearrange();});
  bind('file-prev',()=>{filePage--;return files();});bind('file-next',()=>{filePage++;return files();});
  get('file-find').oninput=()=>{clearTimeout(fileTimer);fileTimer=setTimeout(()=>{filePage=1;files();},200);};
  get('view-picker').addEventListener('change',event=>{
    view=event.target.value; groupedSort='';projection.set(view); page=colPage=1; loadGrid();
  });
  for(const [key,step] of [['prev',-1],['next',1]])bind(key,()=>{page+=step;return loadGrid();});
  for(const [key,step] of [['col-prev',-1],['col-next',1]])bind(key,()=>{colPage+=step;return loadGrid();});
  for(const key of ['search','end'])get(key).oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{
    if(!get('end-wrap').hidden&&(!get('search').value||!get('end').value))return;
    page=colPage=1;loadGrid();},200);};
  for(const key of ['filter','op','sort','desc'])get(key).onchange=()=>{updateFilter();page=colPage=1;
    if(get('end-wrap').hidden||get('end').value)loadGrid();};
  bind('retry',async()=>{await api('retry',{sheet:active.id},true);await loadGrid();});
  document.addEventListener('tracker:reviewed',()=>{if(active?.definition.source==='records')loadGrid();}, {signal: tabSignal});
  document.getElementById('feedKbFeed')?.addEventListener('change',()=>{page=colPage=1;loadGrid();});
  function requestedSheet(){
    const params = new URL(location.href).searchParams;
    const selected = params.get('tracker_view');
    const rawLink = projects || params.has('record') || params.has('status') ||
      (document.getElementById('trkRecords') && (params.has('page') || params.has('per')));
    const requested = sheets.find(sheet => String(sheet.id) === selected);
    return selected === 'archive' || (!selected && rawLink) ? null : requested || sheets[0] || null;
  }
  async function initialize(){
    const initial = document.getElementById('trackerDesigns');
    const data = (initial && JSON.parse(initial.textContent)) || await api('list');
    sheets=data.sheets;rawFields=data.fields;canManage=data.can_manage;
    if(get('new'))get('new').disabled=!canManage;
    selectSheet(requestedSheet(), false);
    if (document.getElementById('trkRecords')) window.addEventListener('popstate', () => {
      const sheet = requestedSheet();
      if (sheet?.id !== active?.id) selectSheet(sheet, false);
    }, {signal: tabSignal});
  }
  initialize().catch(err=>{
    if (tabSignal?.aborted) return;
    document.documentElement.dataset.designedSheet = '';
    msg('error', err.message);
  });
})();
