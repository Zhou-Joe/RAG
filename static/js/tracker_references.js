(() => {
  const tabSignal = window.FosLibrary?.signal;
  const t = text => window.FOSI18n?.t(text) || text;
  const kinds = {libraries:['library','整库文档'], trackers:['tracker','追踪表'], documents:['document','指定文档']};
  const empty = () => ({documents:[], trackers:[], libraries:[], auto_documents:[], direct_documents:[], table_documents:[],
    optional_sources:[], library_modes:{}, source_notes:{}, pdf_images:false, pdf_fields:[], instruction:''});
  function node(tag, text, css='') {
    const n = document.createElement(tag); if (css) n.className=css;
    if (text !== undefined) n.textContent=text;
    return n;
  }
  function icon(id) {
    const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('class','ic'); svg.setAttribute('aria-hidden','true');
    const use=document.createElementNS(svg.namespaceURI,'use');
    use.setAttribute('href','#i-'+id); svg.append(use);
    return svg;
  }
  for (const root of document.querySelectorAll('[data-tracker-references]:not([data-bound])')) {
    root.dataset.bound='1';
    const el = k => root.querySelector('[data-ref-'+k+']'), create=root.hasAttribute('data-create');
    let config=empty(), info={}, limits={sources:16}, version=null;
    let library=null, next=null, ticket=0, timer, loading, ready=create, busy=false, baseline=null;
    tabSignal?.addEventListener('abort', () => clearTimeout(timer));
    const documentModes={auto:'auto_documents',tables:'table_documents',direct:'direct_documents'};
    function lookupMode(kind,id) {
      if(kind==='trackers') return 'tables';
      if(kind==='libraries') return config.library_modes[id] || '';
      return Object.keys(documentModes).find(mode=>config[documentModes[mode]].includes(id)) || '';
    }
    function incomplete() {
      const pending=[];
      for(const [kind,[type]] of Object.entries(kinds)) for(const id of config[kind]) {
        const key=type+':'+id;
        if(!config.source_notes[key]?.trim() || !lookupMode(kind,id)) {
          pending.push({editor:'ref-'+type+'-'+id,source:info[key]});
        }
      }
      return pending;
    }
    const ruleToggle=el('rule-toggle'), rule=el('instruction');
    function showRule(show) {
      ruleToggle.setAttribute('aria-expanded',String(show));
      rule.hidden=!show;
    }
    ruleToggle.onclick=()=>{
      showRule(rule.hidden);
      if(!rule.hidden)rule.focus();
    };
    const target=el('graph-target'), saved=new Map(), removed=new Map();
    const graphToggle=el('graph-toggle');
    graphToggle.onclick=()=>{
      graphToggle.setAttribute('aria-expanded',String(graphToggle.getAttribute('aria-expanded')!=='true'));
    };
    if (create) {
      const name=root.closest('form').elements.namedItem('name');
      function rename() {
        const value=name.value.trim();
        target.translate=!value;
        target.textContent=value || t('待命名的知识库');
      }
      name.addEventListener('input',rename);
      name.form.addEventListener('reset',()=>queueMicrotask(rename));
      root.addEventListener('toggle',rename);
      rename();
    } else {
      document.getElementById('descForm')?.addEventListener('kb:updated',event=>{
        target.textContent=event.detail.name;
      },{signal:tabSignal});
    }
    // Match TrackerReferenceLink's one edge per source library, independent of lookup modes and PDF review.
    function graph(justSaved=false,focusId=null) {
      const groups=new Map(), list=el('graph-sources');
      let missing=false;
      for(const [kind,[type]] of Object.entries(kinds)) for(const id of config[kind]) {
        const key=type+':'+id, source=info[key], libraryId=source?.library_id;
        if(!libraryId){missing=true;continue;}
        if(!groups.has(libraryId)) groups.set(libraryId,{name:source.library,keys:new Set(),documents:0});
        const group=groups.get(libraryId);
        group.keys.add(key);
        if(kind==='documents') group.documents++;
      }
      if(justSaved) {
        saved.clear();removed.clear();
        for(const [id,group] of groups) saved.set(id,group);
      }
      el('graph-add').disabled=!ready||busy;
      el('graph-count').textContent=groups.size;
      el('graph-missing').hidden=!missing;
      el('graph-hint').hidden=!(groups.size || saved.size);
      const labels={added:'待新增',removed:'待移除',saved:'已关联',changed:'待更新'};
      const fragment=document.createDocumentFragment();
      let focus;
      for(const id of new Set([...groups.keys(),...saved.keys()])) {
        const current=groups.get(id), original=saved.get(id);
        if(current) removed.delete(id);
        const group=current || removed.get(id)?.group || original;
        const state=!current ? 'removed' : !original ? 'added' :
          (group.keys.size!==original.keys.size || [...group.keys].some(key=>!original.keys.has(key))) ? 'changed' : 'saved';
        const item=el('graph-node').content.firstElementChild.cloneNode(true);
        item.dataset.sourceId=id;
        item.dataset.state=state;
        item.dataset.documentCount=group.documents;
        item.querySelector('strong').textContent=group.name;
        const tracker=group.keys.has('tracker:'+id), types=[];
        if(group.keys.has('library:'+id)) types.push(t('整库文档'));
        if(tracker) types.push(t('追踪表'));
        if(group.documents) types.push(t('指定文档')+' · '+group.documents);
        item.querySelector('use').setAttribute('href',tracker?'#i-table':'#i-file-text');
        item.querySelector('small').textContent=types.join(' / ');
        const badge=item.querySelector('.tr-graph-state');
        badge.dataset.label=labels[state];
        badge.textContent=t(labels[state]);
        const edit=item.querySelector('[data-ref-graph-edit]'), unlink=item.querySelector('[data-ref-graph-remove]');
        edit.disabled=unlink.disabled=!ready||busy;
        if(current && library?.id===id) edit.setAttribute('aria-current','true');
        edit.onclick=()=>openLibrary({id,name:group.name});
        const action=t(current?'移除依赖':'恢复依赖');
        unlink.title=action;
        unlink.setAttribute('aria-label',action+' '+group.name);
        if(!current) unlink.querySelector('use').setAttribute('href','#i-refresh-cw');
        unlink.onclick=()=>changeDependency(id,group,!!current);
        if(id===focusId) focus=item;
        fragment.append(item);
      }
      list.replaceChildren(fragment);
      if(focus) {
        const bounds=list.getBoundingClientRect(), row=focus.getBoundingClientRect();
        if(row.bottom>bounds.bottom) list.scrollTop+=row.bottom-bounds.bottom;
        else if(row.top<bounds.top) list.scrollTop-=bounds.top-row.top;
      }
    }
    const notice = (msg,saved=false) => {
      el('notice').textContent=t(msg);
      el('notice').toggleAttribute('data-saved',saved);
    };
    function button(label, action, literal=false) {
      const b=node('button',literal ? label : t(label),'btn sm outline'); b.type='button';
      if (literal) b.translate=false;
      b.addEventListener('click',action); return b;
    }
    async function api(params={},body) {
      const url=new URL(root.dataset.url,location.href);
      if (root.dataset.target) url.searchParams.set('target',root.dataset.target);
      for (const [k,v] of Object.entries(params)) url.searchParams.set(k,v);
      const opts=body===undefined ? {signal:tabSignal} : {method:'POST',headers:{'Content-Type':'application/json',
        'X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value},body:JSON.stringify(body)};
      const res=await fetch(url,{...opts,headers:{Accept:'application/json',...opts.headers}});
      const data=await res.json();
      if(!res.ok){const e=Error(data.error||t('无法加载登记参考。'));e.status=res.status;throw e;}
      if(data.limits) limits=data.limits;
      return data;
    }
    const count = () => Object.keys(kinds).reduce((n,k)=>n+config[k].length,0);
    function markIncomplete() {
      const libraries=new Set(incomplete().map(item=>item.source?.library_id));
      for(const item of el('graph-sources').children) {
        const badge=item.querySelector('.tr-graph-state');
        const pending=libraries.has(item.dataset.sourceId);
        if(item.hasAttribute('data-incomplete')===pending) continue;
        item.toggleAttribute('data-incomplete',pending);
        badge.textContent=t(pending?'待填写':badge.dataset.label);
      }
    }
    function validate() {
      // Only the selected library is mounted, so native form validation alone misses other nodes.
      const issue=incomplete()[0];
      if(!issue) return true;
      root.open=true;
      const {source}=issue;
      if(source && source.library_id!==library?.id) openLibrary({id:source.library_id,name:source.library});
      const editor=root.querySelector('#'+issue.editor);
      const control=editor.querySelector('input:invalid,select:invalid');
      if(control) {
        control.scrollIntoView({block:'nearest'});
        control.reportValidity();
      }
      return false;
    }
    root.addEventListener('invalid',event=>{
      root.open=true;
      event.target.setAttribute('aria-invalid','true');
    },true);
    function sync() {
      const raw=JSON.stringify(config);
      if(create) el('value').value=raw;
      else {
        const dirty=ready && baseline!==null && raw!==baseline;
        if(dirty && el('notice').hasAttribute('data-saved')) notice('');
        el('save').disabled=!dirty||busy;el('dirty').hidden=!dirty;
        el('instruction').disabled=el('pdf').disabled=!ready||busy;
      }
      markIncomplete();
      el('selection').hidden=!el('chips').childElementCount;
      el('count').textContent=count()+' / '+limits.sources;
      const hasRule=!!config.instruction.trim();
      ruleToggle.hidden=!count() && !config.pdf_images;
      if(ruleToggle.hidden) showRule(false);
      el('rule-warning').hidden=!ruleToggle.hidden || !hasRule;
      ruleToggle.classList.toggle('has-value',hasRule);
      el('pdf-help').hidden=!config.pdf_images;
      el('visual').hidden=!config.pdf_images||!el('pdf-fields').childElementCount;
      for(const box of el('pdf-fields').querySelectorAll('input')) box.disabled=!ready||busy;
    }
    function setMember(list,id,on) {
      config[list]=config[list].filter(v=>v!==id); if(on) config[list].push(id);
    }
    function dropSource(kind,id) {
      const key=kinds[kind][0]+':'+id;
      setMember(kind,id,false);setMember('optional_sources',key,false);
      delete config.source_notes[key];
      if(kind==='libraries') delete config.library_modes[id];
      if(kind==='documents') for(const list of Object.values(documentModes)) setMember(list,id,false);
    }
    function remove(kind,id,index) {
      dropSource(kind,id);
      paint(false,library?.id);markPicked();notice('');
      if(index==null) return;
      const rows=el('chips').querySelectorAll('.tr-remove');
      const fallback=library ? el('back') : root.querySelector('summary');
      (rows[index] || rows[index-1] || fallback).focus({preventScroll:true});
    }
    function changeDependency(id,group,removeAll) {
      if(!ready||busy) return;
      if(removeAll) {
        if(saved.has(id)) removed.set(id,{group,config:structuredClone(config)});
        for(const [kind,[type]] of Object.entries(kinds)) for(const key of config[kind]) {
          if(group.keys.has(type+':'+key)) dropSource(kind,key);
        }
        if(library?.id===id) return openLibrary(null);
        paint();markPicked();notice('');
        el('graph-add').focus({preventScroll:true});
      } else {
        // Restore only this edge, keeping other unsaved edits intact.
        if(count()+group.keys.size>limits.sources) return notice('已达到参考资料的总数上限。');
        const old=removed.get(id)?.config || JSON.parse(baseline);
        for(const [kind,[type]] of Object.entries(kinds)) for(const key of old[kind]) {
          const ref=type+':'+key;
          if(!group.keys.has(ref)) continue;
          config[kind].push(key);
          if(old.optional_sources.includes(ref)) config.optional_sources.push(ref);
          if(old.source_notes[ref]) config.source_notes[ref]=old.source_notes[ref];
          if(kind==='libraries' && old.library_modes[key]) config.library_modes[key]=old.library_modes[key];
          if(kind==='documents') for(const list of Object.values(documentModes)) {
            if(old[list].includes(key)) config[list].push(key);
          }
        }
        openLibrary({id,name:group.name});
      }
    }
    function paint(justSaved=false,focusId=null) {
      const box=el('chips'), scroll=box.scrollTop;
      const fragment=document.createDocumentFragment();
      for(const [kind,[type,label]] of Object.entries(kinds)) for(const id of config[kind]) {
        const key=type+':'+id, details=info[key];
        // Only edit the active node. Unavailable references must remain removable.
        if(details && details.library_id!==library?.id) continue;
        const name=details?.name || t('来源不可用');
        const card=node('div',undefined,'tr-source'), head=node('div',undefined,'tr-source-head');
        card.dataset.kind=type;
        const editor=node('div',undefined,'tr-editor');
        editor.id='ref-'+type+'-'+id;
        const isFile=kind==='documents' && details;
        const titleText=node('strong',details && !isFile ? t(label) : name,'tr-source-title');
        titleText.translate=!isFile;
        titleText.id=editor.id+'-name';
        card.setAttribute('role','group');
        card.setAttribute('aria-labelledby',titleText.id);
        const mark=node('span',undefined,'tr-source-mark');
        mark.append(icon({library:'library-big',tracker:'table',document:'file-text'}[type]));
        const index=fragment.childElementCount;
        const del=button('',()=>remove(kind,id,index));
        del.className='tr-remove';del.disabled=busy||!ready;
        del.setAttribute('aria-label',t('移除')+' '+titleText.textContent);
        del.title=t('移除');del.append(icon('x'));
        const opt=node('label',undefined,'tr-opt'), ch=node('input');
        ch.type='checkbox';ch.checked=config.optional_sources.includes(key);ch.disabled=!ready||busy;
        ch.onchange=()=>{setMember('optional_sources',key,ch.checked);sync();};
        opt.append(ch,document.createTextNode(t('允许 AI 跳过查阅')));
        head.append(mark,titleText,opt,del);card.append(head,editor);

        const use=node('label',undefined,'tr-rule'), input=node('input');
        input.type='text';input.maxLength=500;input.required=true;
        input.placeholder=t('例如，按设备编号查检修周期');
        input.value=config.source_notes[key]||'';
        input.disabled=busy||!ready;
        function checkPurpose() {
          input.setCustomValidity(input.value.trim() ? '' : t('请填写这项参考的用途。'));
          if(input.validity.valid) input.removeAttribute('aria-invalid');
        }
        checkPurpose();
        input.oninput=()=>{
          if(input.value.trim()) config.source_notes[key]=input.value;
          else delete config.source_notes[key];
          checkPurpose();sync();
        };
        input.onkeydown=e=>{if(e.key==='Enter')e.preventDefault();};
        use.append(node('span',t('这项参考的用途')),input);
        const field=node('label',undefined,'tr-mode');
        field.append(node('span',t('查阅方式')));
        editor.append(use,field);
        if(kind==='trackers') {
          const fixed=node('input');
          fixed.type='text';fixed.value=t('按条件筛选或汇总');fixed.readOnly=true;
          field.append(fixed);
        } else {
          const mode=lookupMode(kind,id), direct=mode==='direct';
          const select=node('select'), opts=kind==='libraries' ?
            [['auto','按需检索正文和表格'],['tables','仅查询表格'],['text','仅检索正文']] :
            [['auto','自动（正文或表格）'],['tables','仅查询表格'],...(details?.direct_allowed||direct ? [['direct','优先查阅正文']] : [])];
          const prompt=node('option',t('请选择查阅方式'));
          prompt.disabled=true;prompt.value='';select.append(prompt);
          for(const [value,text] of opts){const o=node('option',t(text));o.value=value;select.append(o);}
          select.required=true;
          select.value=mode;
          select.disabled=!ready||busy;
          select.setCustomValidity(mode?'':t('请为这项参考选择查阅方式。'));
          field.append(select);
          const hint=node('small',t('登记字段时按需查找相关片段。设计表结构时会提供有限的正文节选。'));
          hint.hidden=!direct;opt.hidden=direct;
          editor.append(hint);
          select.onchange=()=>{
            if(kind==='libraries') config.library_modes[id]=select.value;
            else for(const [value,list] of Object.entries(documentModes)) setMember(list,id,value===select.value);
            opt.hidden=select.value==='direct';
            hint.hidden=!opt.hidden;
            if(opt.hidden){ch.checked=false;setMember('optional_sources',key,false);}
            select.setCustomValidity('');
            select.removeAttribute('aria-invalid');
            sync();
          };
        }
        if(kind==='documents' && details?.spreadsheet) editor.append(node('small',t('电子表格优先查询匹配行或汇总结果。')));
        if(kind==='libraries') editor.append(node('small',t('自动包含以后入库且有权查阅的文档。')));
        fragment.append(card);
      }
      box.replaceChildren(fragment);box.scrollTop=scroll;
      graph(justSaved,focusId);sync();
    }
    function add(kind,item) {
      if(!ready||busy)return;
      if(config[kind].includes(item.id)) return remove(kind,item.id);
      if(count()>=limits.sources){notice('已达到参考资料的总数上限。');return;}
      const source=kind==='documents'?library:item;
      config[kind].push(item.id);info[kinds[kind][0]+':'+item.id]={...item,library:source.name,library_id:source.id};
      if(kind!=='documents') showFiles(false);
      paint(false,source.id);markPicked();notice('');
      const list=el('chips'), added=list.querySelector('#ref-'+kinds[kind][0]+'-'+item.id)?.parentElement;
      if(added) {
        const bounds=list.getBoundingClientRect(), row=added.getBoundingClientRect();
        if(row.bottom>bounds.bottom)list.scrollTop+=row.bottom-bounds.bottom;
        else if(row.top<bounds.top)list.scrollTop-=bounds.top-row.top;
      }
    }
    function markPicked(){
      for(const b of el('options').querySelectorAll('[data-doc-id]')) {
        const picked=config.documents.includes(b.dataset.docId);b.disabled=busy||!ready;
        b.setAttribute('aria-pressed',String(picked));
      }
      if(!library) return;
      for(const [control,kind] of [['add-library','libraries'],['add-table','trackers']]) {
        el(control).disabled=busy||!ready;
        el(control).setAttribute('aria-pressed',String(config[kind].includes(library.id)));
      }
      el('files').classList.toggle('has-files',config.documents.some(id=>info['document:'+id]?.library_id===library.id));
    }
    async function list(page=1) {
      const token=++ticket, here=library;
      const status=el('list-status');
      if(page===1){el('options').replaceChildren();el('more').hidden=status.hidden=true;next=null;}
      try{
        const data=await api({q:el('query').value,page,...(here?{library:here.id}:{})});
        if(token!==ticket)return;
        el('add-table').hidden=!here||!data.has_tracker;
        for(const item of data.items) {
          const b=button(item.name,()=>here ? add('documents',item) : openLibrary(item),true);
          if(here)b.dataset.docId=item.id;
          b.className='tr-option';
          b.replaceChildren(icon(here?'file-text':'library-big'),node('span',item.name),icon(here?'plus':'chevron-right'));
          if(here) b.append(icon('check'));
          el('options').append(b);
        }
        next=data.next;el('more').hidden=!next;markPicked();sync();
        status.hidden=!!el('options').childElementCount;
        if(!status.hidden) status.textContent=t(here?'没有匹配的已入库文档。':'没有匹配的知识库。');
      }catch(e){if(token===ticket)notice(e.message);}
    }
    function showFiles(show) {
      el('browser').hidden=!show;
      el('files').setAttribute('aria-expanded',String(show));
    }
    function openLibrary(source) {
      if(busy||!ready) return;
      library=source;
      clearTimeout(timer);
      el('query').value='';
      el('chips').scrollTop=0;
      setLocation();paint(false,source?.id);notice('');list();
      // Do not open the soft keyboard when switching nodes on a phone.
      const coarse=matchMedia('(pointer:coarse)').matches;
      const focus=source ? el('back') : coarse ? el('prompt') : el('query');
      focus.focus({preventScroll:true});
      focus.scrollIntoView({block:'nearest'});
    }
    function setLocation(){
      el('add-table').hidden=true;
      showFiles(!library);
      el('prompt').hidden=!!library;
      el('library-name').textContent=library?.name||'';el('library-name').hidden=!library;el('back').hidden=!library;
      el('scope-actions').hidden=!library;el('query').placeholder=t(library?'搜索参考文档':'搜索参考知识库');markPicked();
    }
    function loadConfig(data){
      config={...empty(),...data.config};
      // Older and persisted configurations omit the default automatic modes.
      for(const id of config.libraries) config.library_modes[id] ||= 'auto';
      config.auto_documents=config.documents.filter(id=>!config.direct_documents.includes(id) && !config.table_documents.includes(id));
      info=data.sources||{};version=data.version;ready=true;baseline=JSON.stringify(config);
      const choices=el('pdf-fields');
      choices.replaceChildren();
      for(const field of data.pdf_field_choices||[]){
        const label=node('label',undefined,'tr-opt'), box=node('input');
        box.type='checkbox';box.checked=config.pdf_fields.includes(field);
        box.onchange=()=>{setMember('pdf_fields',field,box.checked);sync();};
        label.append(box,node('span',field));choices.append(label);
      }
      root.toggleAttribute('data-has-external',Object.keys(kinds).some(k=>config[k].length));
      el('pdf').checked=config.pdf_images;el('instruction').value=config.instruction;paint(true);markPicked();
    }
    function init(){
      if(ready)return Promise.resolve();
      if(!loading)loading=api({action:'settings'}).then(data=>{
        const source=Object.values(data.sources||{})[0];
        library=source ? {id:source.library_id,name:source.library} : null;
        loadConfig(data);setLocation();
      }).catch(e=>{notice(e.message);throw e;}).finally(()=>{loading=null;});
      return loading;
    }
    root.addEventListener('toggle',()=>{if(root.open)init().then(()=>list()).catch(()=>{});});
    el('query').oninput=()=>{++ticket;clearTimeout(timer);timer=setTimeout(()=>list(),220);};
    el('query').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();clearTimeout(timer);list();}};
    el('graph-add').onclick=el('back').onclick=()=>openLibrary(null);
    el('files').onclick=()=>{
      showFiles(el('browser').hidden);
      if(!el('browser').hidden) {
        if(!matchMedia('(pointer:coarse)').matches) el('query').focus({preventScroll:true});
        el('browser').scrollIntoView({block:'nearest'});
      }
    };
    el('more').onclick=()=>{if(next){const p=next;next=null;el('more').hidden=true;list(p);}};
    el('add-library').onclick=()=>{if(library)add('libraries',library);};
    el('add-table').onclick=()=>{if(library)add('trackers',library);};
    el('pdf').onchange=()=>{config.pdf_images=el('pdf').checked;sync();};
    el('instruction').oninput=()=>{config.instruction=el('instruction').value;sync();};
    if(!create){
      el('save').onclick=async()=>{
        if(!ready||busy||!validate()) return;
        busy=true;paint();markPicked();el('instruction').disabled=el('pdf').disabled=true;
        try{loadConfig(await api({},{version,config}));notice('登记参考已保存。',true);}
        catch(e){if(e.status===409){ready=false;notice('登记参考已被修改，请收起并重新打开。');}else notice(e.message);}
        finally{busy=false;el('instruction').disabled=el('pdf').disabled=false;paint();markPicked();}
      };
    } else {
      const form=root.closest('form');
      form.addEventListener('submit',event=>{
        if(el('value').matches(':disabled') || validate()) return;
        event.preventDefault();
        event.stopImmediatePropagation();
      },true);
      form.addEventListener('reset',()=>{
        showRule(false);config=empty();info={};library=null;root.open=false;++ticket;clearTimeout(timer);
        setLocation();paint();queueMicrotask(sync);
      });
    }
    paint();
  }
})();
