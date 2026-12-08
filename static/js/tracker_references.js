(() => {
  const t = s => window.FOSI18n?.t(s) || s;
  for (const root of document.querySelectorAll('[data-tracker-references]:not([data-bound])')) {
    root.dataset.bound = '1';
    const el = k => root.querySelector('[data-ref-' + k + ']');
    const create = root.hasAttribute('data-create');
    const empty = () => ({documents: [], trackers: [], pdf_images: false, instruction: ''});
    let config = empty(), names = {}, version = null;
    let library = null, next = null, ticket = 0, timer, settingsReady = create, busy = false;
    function notice(value) { el('notice').textContent = t(value); }
    function button(label, action, literal=false) {
      const b = document.createElement('button'); b.type='button'; b.className='btn sm outline';
      b.textContent = literal ? label : t(label); if (literal) b.translate=false;
      b.addEventListener('click', action); return b;
    }
    async function api(params={}, body) {
      const url = new URL(root.dataset.url, location.href);
      if (root.dataset.target) url.searchParams.set('target',root.dataset.target);
      for (const [k,v] of Object.entries(params)) url.searchParams.set(k,v);
      const opts = body === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json',
        'X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value},body:JSON.stringify(body)};
      const res=await fetch(url,{...opts,headers:{Accept:'application/json',...opts.headers}});
      const data=await res.json(); if (!res.ok) {
        const error=Error(data.error || t('无法加载登记参考。')); error.status=res.status; throw error;
      }
      return data;
    }
    function paint() {
      el('chips').replaceChildren();
      for (const [kind,label] of [['documents','文档'],['trackers','追踪表']]) for (const id of config[kind]) {
        const name = names[id] || t('来源不可用');
        const b = button(t(label)+' · '+name+' ×', () => {config[kind]=config[kind].filter(k=>k!==id);paint();},true);
        b.setAttribute('aria-label',t('移除')+' '+name); el('chips').append(b);
      }
      if (create) el('value').value = JSON.stringify(config);
      else el('save').disabled = !settingsReady || busy;
    }
    function add(kind, id, name) {
      if (!settingsReady || busy) return;
      if (!config[kind].includes(id)) {
        if (config[kind].length >= (kind==='documents'?6:4)) { notice('已达到此类参考来源的数量上限。'); return; }
        config[kind].push(id);
      }
      names[id]=name; paint(); notice('已选择');
    }
    async function list(page=1) {
      const token=++ticket;
      if (page===1) {el('options').replaceChildren();el('more').hidden=true;el('add-table').hidden=true;}
      try {
        const data=await api({q:el('query').value,page,...(library?{library:library.id}:{})});
        if(token!==ticket)return;
        el('add-table').hidden=!library||!data.has_tracker;
        for(const item of data.items) el('options').append(button(item.name,()=>{
          if(library) add('documents',item.id,item.name);
          else {library=item; el('query').value=''; setLocation(); list();}
        },true));
        next=data.next;el('more').hidden=!next;
        if(!el('options').childElementCount) notice(library?'没有匹配的已入库文档。':'没有匹配的知识库。'); else notice('');
      }catch(e){if(token===ticket) notice(e.message);}
    }
    function setLocation(){
      el('library-name').textContent=library?.name||''; el('library-name').hidden=!library; el('back').hidden=!library;
      el('query').placeholder=t(library?'搜索参考文档':'搜索参考知识库');
    }
    function loadConfig(data) {
      config={...empty(),...data.config}; names=data.names||{}; version=data.version; settingsReady=true;
      root.toggleAttribute('data-has-external',!!(config.documents.length||config.trackers.length));
      el('pdf').checked=config.pdf_images;el('instruction').value=config.instruction;paint();
    }
    let loading;
    function init(){
      if (settingsReady) return Promise.resolve();
      if (!loading) loading=api({action:'settings'}).then(loadConfig).catch(e=>{notice(e.message);throw e;}).finally(()=>{loading=null;});
      return loading;
    }
    root.addEventListener('toggle',()=>{if(root.open) init().then(()=>list()).catch(()=>{});});
    el('query').addEventListener('input',()=>{++ticket;clearTimeout(timer);timer=setTimeout(()=>list(),220);});
    el('back').onclick=()=>{library=null;el('query').value='';setLocation();list();};
    el('more').onclick=()=>{if(next){const page=next;next=null;el('more').hidden=true;list(page);}};
    el('add-table').onclick=()=>{if(library)add('trackers',library.id,library.name);};
    el('pdf').onchange=()=>{config.pdf_images=el('pdf').checked;paint();};
    el('instruction').oninput=()=>{config.instruction=el('instruction').value;paint();};
    if (!create) {
      el('save').onclick=async()=>{if(!settingsReady||busy)return;busy=true;paint();
        try {loadConfig(await api({},{version,config}));notice('登记参考已保存。');}
        catch(e){
          if(e.status===409){settingsReady=false;notice('登记参考已被修改，请收起并重新打开。');}
          else notice(e.message);
        }finally{busy=false;paint();}
      };
    } else root.closest('form')?.addEventListener('reset',()=>{
      config=empty();names={};library=null;root.open=false;++ticket;setLocation();paint();
    });
    // Search in the picker should not submit the outer creation form.
    el('query').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();list();}});
    paint();
  }
})();
