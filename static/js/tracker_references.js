(() => {
  const t = text => window.FOSI18n?.t(text) || text;
  const kinds = {libraries:['library','整库文档'], trackers:['tracker','追踪表'], documents:['document','指定文档']};
  const empty = () => ({documents:[], trackers:[], libraries:[], direct_documents:[], table_documents:[],
    optional_sources:[], library_modes:{}, source_notes:{}, pdf_images:false, instruction:''});
  function node(tag, text, css='') {
    const n = document.createElement(tag); if (css) n.className=css;
    if (text !== undefined) n.textContent=text;
    return n;
  }
  for (const root of document.querySelectorAll('[data-tracker-references]:not([data-bound])')) {
    root.dataset.bound='1';
    const el = k => root.querySelector('[data-ref-'+k+']'), create=root.hasAttribute('data-create');
    let config=empty(), info={}, limits={sources:16}, version=null;
    let library=null, next=null, ticket=0, timer, loading, ready=create, busy=false, baseline=null;
    const notice = msg => { el('notice').textContent=t(msg); };
    function button(label, action, literal=false) {
      const b=node('button',literal ? label : t(label),'btn sm outline'); b.type='button';
      if (literal) b.translate=false;
      b.addEventListener('click',action); return b;
    }
    async function api(params={},body) {
      const url=new URL(root.dataset.url,location.href);
      if (root.dataset.target) url.searchParams.set('target',root.dataset.target);
      for (const [k,v] of Object.entries(params)) url.searchParams.set(k,v);
      const opts=body===undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json',
        'X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value},body:JSON.stringify(body)};
      const res=await fetch(url,{...opts,headers:{Accept:'application/json',...opts.headers}});
      const data=await res.json();
      if(!res.ok){const e=Error(data.error||t('无法加载登记参考。'));e.status=res.status;throw e;}
      if(data.limits) limits=data.limits;
      return data;
    }
    const count = () => Object.keys(kinds).reduce((n,k)=>n+config[k].length,0);
    function sync() {
      const raw=JSON.stringify(config);
      if(create) el('value').value=raw;
      else {
        const dirty=ready && baseline!==null && raw!==baseline;
        el('save').disabled=!dirty||busy;el('dirty').hidden=!dirty;
        el('instruction').disabled=el('pdf').disabled=!ready||busy;
      }
      el('count').textContent=t('已选参考')+' '+count()+' / '+limits.sources+' · '+t('整库文档只占一个名额');
    }
    function setMember(list,id,on) {
      config[list]=config[list].filter(v=>v!==id); if(on) config[list].push(id);
    }
    function remove(kind,id) {
      const key=kinds[kind][0]+':'+id;
      setMember(kind,id,false);setMember('optional_sources',key,false);
      delete config.source_notes[key];
      if(kind==='libraries') delete config.library_modes[id];
      if(kind==='documents') for(const list of ['direct_documents','table_documents']) setMember(list,id,false);
      paint();markPicked();
    }
    function paint() {
      const box=el('chips');box.replaceChildren();
      for(const [kind,[type,label]] of Object.entries(kinds)) for(const id of config[kind]) {
        const key=type+':'+id, details=info[key], name=details?.name || t('来源不可用');
        const card=node('div',undefined,'tr-source'), head=node('div',undefined,'tr-source-head');
        const title=node('span',undefined,'tr-source-title'), titleText=node('b',name);
        titleText.translate=false;
        title.append(node('span',t(label),'tr-badge'),titleText);
        if(details?.library) {const sub=node('small',details.library);sub.translate=false;title.append(sub);}
        const del=button('移除',()=>remove(kind,id));del.className='btn sm ghost';del.disabled=busy||!ready;
        del.setAttribute('aria-label',t('移除')+' '+name);
        head.append(title,del);card.append(head);
        const controls=node('div',undefined,'tr-source-controls');
        let direct=kind==='documents' && config.direct_documents.includes(id);
        if(kind!=='trackers') {
          const field=node('label',t('查阅方式'),'tr-mode');
          const select=node('select'), opts=kind==='libraries' ?
            [['auto','按需检索正文和表格'],['tables','仅查询表格'],['text','仅检索正文']] :
            [['auto','按需查阅'],['tables','仅查询表格'],...(details?.direct_allowed||direct ? [['direct','直接带入正文']] : [])];
          for(const [value,label] of opts){const o=node('option',t(label));o.value=value;select.append(o);}
          select.value=kind==='libraries' ? config.library_modes[id]||'auto' : direct ? 'direct' : config.table_documents.includes(id) ? 'tables' : 'auto';
          select.disabled=!ready||busy;field.append(select);controls.append(field);
          select.onchange=()=>{
            if(kind==='libraries'){
              if(select.value==='auto') delete config.library_modes[id];else config.library_modes[id]=select.value;
            } else {
              setMember('direct_documents',id,select.value==='direct');
              setMember('table_documents',id,select.value==='tables');
              if(select.value==='direct')setMember('optional_sources',key,false);
            }
            paint();
          };
        } else controls.append(node('span',t('按条件筛选或汇总'),'tr-method'));
        if(!direct) {
          const opt=node('label',undefined,'tr-opt'), ch=node('input');ch.type='checkbox';
          ch.checked=config.optional_sources.includes(key);ch.disabled=!ready||busy;
          ch.onchange=()=>{setMember('optional_sources',key,ch.checked);sync();};
          opt.append(ch,document.createTextNode(t('仅在需要时使用')));controls.append(opt);
        }
        card.append(controls);
        if(direct) card.append(node('small',t('每份最多直接带入 6,000 个字符，多份合计 12,000 个字符。其余正文可按需补读。')));
        if(kind==='documents' && details?.spreadsheet) card.append(node('small',t('电子表格优先查询匹配行或汇总结果。')));
        if(kind==='libraries') card.append(node('small',t('自动包含以后入库且有权查阅的文档。')));
        const use=node('label',t('这项参考的用途'),'tr-rule'), input=node('input');input.type='text';input.maxLength=500;
        input.placeholder=t('例如，按设备编号匹配，只取对应的检修周期');input.value=config.source_notes[key]||'';
        input.disabled=busy||!ready;input.oninput=()=>{if(input.value.trim()) config.source_notes[key]=input.value;
          else delete config.source_notes[key];sync();};
        input.onkeydown=e=>{if(e.key==='Enter')e.preventDefault();};use.append(input);card.append(use);box.append(card);
      }
      sync();
    }
    function add(kind,item) {
      if(!ready||busy||config[kind].includes(item.id))return;
      if(count()>=limits.sources){notice('已达到参考资料的总数上限。');return;}
      config[kind].push(item.id);info[kinds[kind][0]+':'+item.id]={...item};
      paint();markPicked();notice('已选择');
    }
    function markPicked(){
      for(const b of el('options').querySelectorAll('[data-doc-id]')) {
        const picked=config.documents.includes(b.dataset.docId);b.disabled=picked||busy;
        b.setAttribute('aria-pressed',String(picked));
      }
      if(library){el('add-library').disabled=busy||config.libraries.includes(library.id);
        el('add-table').disabled=busy||config.trackers.includes(library.id);}
    }
    async function list(page=1) {
      const token=++ticket, here=library;
      if(page===1){el('options').replaceChildren();el('more').hidden=true;el('add-table').hidden=true;next=null;}
      try{
        const data=await api({q:el('query').value,page,...(here?{library:here.id}:{})});
        if(token!==ticket)return;
        el('add-table').hidden=!here||!data.has_tracker;
        for(const item of data.items) {
          const b=button(item.name,()=>{if(here)add('documents',{...item,library:here.name});
            else{library=item;el('query').value='';setLocation();list();}},true);
          if(here)b.dataset.docId=item.id;el('options').append(b);
        }
        next=data.next;el('more').hidden=!next;markPicked();sync();
        notice(el('options').childElementCount?'':here?'没有匹配的已入库文档。':'没有匹配的知识库。');
      }catch(e){if(token===ticket)notice(e.message);}
    }
    function setLocation(){
      el('library-name').textContent=library?.name||'';el('library-name').hidden=!library;el('back').hidden=!library;
      el('scope-actions').hidden=!library;el('query').placeholder=t(library?'搜索参考文档':'搜索参考知识库');markPicked();
    }
    function loadConfig(data){
      config={...empty(),...data.config};info=data.sources||{};version=data.version;ready=true;baseline=JSON.stringify(config);
      root.toggleAttribute('data-has-external',Object.keys(kinds).some(k=>config[k].length));
      el('pdf').checked=config.pdf_images;el('instruction').value=config.instruction;paint();markPicked();
    }
    function init(){
      if(ready)return Promise.resolve();
      if(!loading)loading=api({action:'settings'}).then(loadConfig).catch(e=>{notice(e.message);throw e;}).finally(()=>{loading=null;});
      return loading;
    }
    root.addEventListener('toggle',()=>{if(root.open)init().then(()=>list()).catch(()=>{});});
    el('query').oninput=()=>{++ticket;clearTimeout(timer);timer=setTimeout(()=>list(),220);};
    el('query').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();clearTimeout(timer);list();}};
    el('back').onclick=()=>{library=null;el('query').value='';setLocation();list();};
    el('more').onclick=()=>{if(next){const p=next;next=null;el('more').hidden=true;list(p);}};
    el('add-library').onclick=()=>{if(library)add('libraries',library);};
    el('add-table').onclick=()=>{if(library)add('trackers',library);};
    el('pdf').onchange=()=>{config.pdf_images=el('pdf').checked;sync();};
    el('instruction').oninput=()=>{config.instruction=el('instruction').value;sync();};
    if(!create){
      el('save').onclick=async()=>{
        if(!ready||busy)return;busy=true;paint();markPicked();el('instruction').disabled=el('pdf').disabled=true;
        try{loadConfig(await api({},{version,config}));notice('登记参考已保存。');}
        catch(e){if(e.status===409){ready=false;notice('登记参考已被修改，请收起并重新打开。');}else notice(e.message);}
        finally{busy=false;el('instruction').disabled=el('pdf').disabled=false;paint();markPicked();}
      };
    } else root.closest('form')?.addEventListener('reset',()=>{
      config=empty();info={};library=null;root.open=false;++ticket;clearTimeout(timer);
      setLocation();paint();queueMicrotask(sync);
    });
    paint();
  }
})();
