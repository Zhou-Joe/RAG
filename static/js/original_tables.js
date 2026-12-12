export function initOriginalTables(root, signal) {
  const get=k=>root.querySelector('[data-'+k+']'), t=s=>window.FOSI18n?.t(s)||s;
  const options=(select, pairs, value)=>{select.replaceChildren(...pairs.map(([v,n])=>new Option(n,v)));if(value!==undefined)select.value=value;};
  const node=(tag,label)=>{const n=document.createElement(tag);if(label!==undefined)n.textContent=label;return n;};
  let page=1, sort, desc, docPage=1, token=0, controller, debounce, initialized=false, saving=false;
  const selects=()=>({source:get('source').value,document:get('document').value,table:get('table').value});
  function start(clear=false){
    controller?.abort();controller=new AbortController();const id=++token;
    root.setAttribute('aria-busy','true');get('retry').hidden=true;get('status').textContent=t('正在读取原表…');
    if(clear){get('grid').replaceChildren();get('options').hidden=get('pager').hidden=true;}
    return id;
  }
  function finish(id,msg=''){if(id!==token)return;root.removeAttribute('aria-busy');get('status').textContent=msg;}
  async function api(data, post=false){
    const p=new URLSearchParams(data),url=new URL(root.dataset.url,location.href);
    if(!post)url.search=p;
    const response=await fetch(url,post?{method:'POST',body:p,headers:{'X-CSRFToken':root.querySelector('[name=csrfmiddlewaretoken]').value}}:{signal:controller.signal});
    const result=await response.json().catch(()=>null);
    if(!response.ok||!result?.ok)throw Error(result?.message||t('无法读取原表，请刷新后重试。'));
    return result;
  }
  function reset(){page=1;sort=desc=undefined;get('from').value=get('to').value='';}
  function failure(id,e){if(id!==token||e.name==='AbortError')return;finish(id,t(e.message));get('grid').replaceChildren();get('pager').hidden=true;get('retry').hidden=false;}
  async function rows(id=start()){
    const selected=selects();if(selected.source==='documents'&&!selected.table){finish(id,t('此文档没有可查看的表格。'));return;}
    try{
      const p={kind:'rows',...selected,page,from:get('from').value,to:get('to').value};
      if(sort!==undefined){p.sort=sort;p.desc=desc?'1':'0';}
      const d=await api(p);if(id!==token)return;
      page=d.page;sort=d.sort;desc=d.desc;
      options(get('time'),[['',t('沿用原表时间')+(d.default_field?' · '+d.default_field:'')],...d.fields.map(f=>[f,f])],d.timestamp_field);
      get('options').hidden=false;
      get('time-sort').setAttribute('aria-pressed',String(sort==='time'));
      const table=node('table');table.className='fkd-table';const head=table.createTHead().insertRow(),body=table.createTBody();
      d.fields.forEach((f,i)=>{const th=node('th');th.scope='col';th.translate=false;head.append(th);
        const timeField=(d.timestamp_field||d.default_field)===f;
        const active=sort===String(i)||(sort==='time'&&timeField);
        window.KBTableSort(th,f,active,desc,()=>{desc=active?!desc:false;sort=String(i);page=1;rows();});
        if(timeField){const badge=node('small',t('时间戳'));badge.className='original-time-badge';badge.translate=true;th.append(badge);}
      });
      d.rows.forEach(r=>{const tr=body.insertRow();r.forEach(v=>{const cell=tr.insertCell();cell.translate=false;cell.textContent=v==null?'—':typeof v==='object'?JSON.stringify(v):String(v);});});
      get('grid').replaceChildren(table);get('pager').hidden=false;get('prev').disabled=d.page<=1;get('next').disabled=d.page>=d.pages;
      get('page').textContent=d.total+' '+t('条记录')+' · '+d.page+' / '+d.pages;
      finish(id,d.total?'':t('没有匹配的记录'));
    }catch(e){failure(id,e);}
  }
  async function tables(id=start(true)){
    reset();options(get('table'),[]);const v=selects();
    if(!v.document){finish(id,t('没有匹配的文档。'));return;}
    try{const d=await api({kind:'tables',source:'documents',document:v.document});if(id!==token)return;
      options(get('table'),d.tables.map(x=>[x.key,(x.title?x.title+' · ':'')+t('表格')+' '+x.number]));
      await rows(id);
    }catch(e){failure(id,e);}
  }
  async function documents(more=false){
    const id=start(!more);if(!more){docPage=1;reset();options(get('document'),[]);options(get('table'),[]);}
    try{const d=await api({kind:'documents',source:'documents',q:get('search').value,page:more?docPage+1:1});
      if(id!==token)return;docPage=d.page;d.documents.forEach(x=>get('document').add(new Option(x.name,x.id)));get('more').hidden=d.page>=d.pages;
      if(!more)await tables(id);else finish(id);
    }catch(e){failure(id,e);}
  }
  function source(){clearTimeout(debounce);reset();const isDoc=get('source').value==='documents';get('docs').hidden=!isDoc;
    if(isDoc){get('search').value='';documents();}else rows(start(true));}
  root.addEventListener('toggle',()=>{if(root.open&&!initialized){initialized=true;source();}});
  if(root.open&&!initialized){initialized=true;source();}
  get('source').onchange=source;get('search').oninput=()=>{start(true);clearTimeout(debounce);debounce=setTimeout(()=>documents(),200);};
  get('more').onclick=()=>documents(true);get('document').onchange=()=>tables();get('table').onchange=()=>{reset();rows(start(true));};
  get('time').onchange=async()=>{
    if(saving)return;const id=token;const selected=selects();saving=true;get('time').disabled=true;
    try{await api({...selected,kind:'timestamp',timestamp_field:get('time').value},true);
      if(!signal.aborted&&JSON.stringify(selected)===JSON.stringify(selects())){sort='time';desc=true;page=1;await rows();}}
    catch(e){if(id===token)failure(id,e);}finally{saving=false;get('time').disabled=false;}
  };
  get('from').onchange=get('to').onchange=()=>{page=1;rows();};get('time-sort').onclick=()=>{desc=sort==='time'?!desc:true;sort='time';page=1;rows();};
  get('reset').onclick=()=>{reset();rows();};get('prev').onclick=()=>{page--;rows();};get('next').onclick=()=>{page++;rows();};
  get('retry').onclick=()=>get('source').value==='documents'&&!get('table').value?(get('document').value?tables():documents()):rows();
  signal.addEventListener('abort',()=>{token++;clearTimeout(debounce);controller?.abort();},{once:true});
}
