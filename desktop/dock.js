'use strict';
const api = window.companion;
const $ = id => document.getElementById(id);
const activeStates = new Set(['uploading','processing','retrying','queued']);
const progressStates = new Set(['uploading','processing']);
const troubleStates = new Set(['failed','rejected','unavailable']);
const purposes = {
  documents:['手册文档','sky','book-open-text'], records:['记录追踪','lilac','records'],
  spreadsheets:['电子表格','aqua','table'], gallery:['照片图库','rose','gallery'],
  sharepoint:['云文件夹','aqua','workflow'], other:['其他知识库','amber','library-big']
};
let current, busy = false, librarySignature, rememberedLibrary, pickerSize, pickerFrame, pointer, moved = false, dropping = false, clickTimer;

const t = (source, values) => window.companionI18n.text(current?.language,source,values);
const labels = [...document.querySelectorAll('[data-i18n]')].map(node => [node,node.textContent]);
const attributes = ['aria-label','title'].flatMap(attribute =>
  [...document.querySelectorAll('['+attribute+']')].map(node => [node,attribute,node.getAttribute(attribute)]));
const languageOptions = document.querySelectorAll('#language-setting input');
function localize(language) {
  document.documentElement.lang = language === 'en' ? 'en' : 'zh-CN';
  for (const [node,source] of labels) node.textContent = t(source);
  for (const [node,attribute,source] of attributes) node.setAttribute(attribute,t(source));
  for (const option of languageOptions) option.checked = option.value === language;
}
for (const option of languageOptions)
  option.onchange = () => invoke('language',option.value);

function warn(message) {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}
async function invoke(name, data) {
  try { return await api.command(name,data); }
  catch (err) { warn(err.message.replace(/^Error invoking remote method.*?Error: /,'')); }
}
function bind(id, action, data) {
  $(id).onclick = () => invoke(action, typeof data === 'function' ? data() : data);
}
bind('menu','panel','actions'); bind('close','panel','idle'); bind('collapseBubble','panel','minimize');
bind('quickHome','home'); bind('quickChat','chat'); bind('quickFiles','panel','uploads'); bind('quickSettings','panel','settings');
bind('quickReports','reports');
bind('checkUpdate','checkUpdate');
$('updateAction').onclick = () => invoke(current.update.stage === 'saved' ? 'revealUpdate' :
  current.update.stage === 'downloading' ? 'cancelUpdate' : 'downloadUpdate');
bind('pick','pick'); bind('back','panel','uploads'); bind('uploadLogin','chat');
bind('resumeLogin','chat'); bind('login','chat'); bind('signIn','chat'); bind('signOut','signOut'); bind('save','server',() => $('address').value.trim());
$('details').onclick = async () => {
  await invoke('panel','uploads');
  if (current?.pane === 'uploads' && !$('progressGroup').hidden) {
    $('progressTitle').focus({preventScroll:true});
    $('progressGroup').scrollIntoView({block:'start'});
  }
};

function selection() { return $('libraries').querySelector('input:checked')?.value; }
for (const [id,command] of [['choose','choose'],['confirm','confirm']]) $(id).onclick = async () => {
  if (busy) return;
  busy = true;
  $(id).disabled = true;
  try {
    const slug = selection();
    const grouped = id === 'confirm' && !$('recordOptions').hidden && $('groupRecord').checked;
    const reportFiles = $('pdfReportOptions').hidden ? [] :
      [...$('pdfReportFiles').querySelectorAll('input:checked')].map(box => box.value);
    const options = grouped ? {slug,recordName:$('recordName').value.trim()} : {slug,reportFiles};
    await invoke(command,id === 'confirm' ? options : slug);
  }
  finally { busy = false; if (current) render(current); }
};
$('libraries').onchange = () => {
  rememberedLibrary.slug = selection();
  rememberedLibrary.grouped = false;
  rememberedLibrary.recordName = '';
  $('groupRecord').checked = false;
  $('recordName').value = '';
  syncRecordOptions();
};
$('groupRecord').onchange = () => {
  rememberedLibrary.grouped = $('groupRecord').checked;
  syncRecordOptions();
  if (rememberedLibrary.grouped) $('recordName').focus();
};
$('recordName').oninput = () => {
  rememberedLibrary.recordName = $('recordName').value;
  syncRecordOptions();
};
function syncRecordOptions() {
  const library = current.libraries.find(kb => kb.slug === selection());
  const available = library?.group_records && current.choice.length > 1;
  const grouped = available && $('groupRecord').checked;
  $('recordOptions').hidden = !available;
  $('pdfReportOptions').hidden = !library?.split_pdf_reports || grouped || !$('pdfReportFiles').childElementCount;
  const hint = library?.purpose === 'records' && current.choice.length > 1 && !available;
  $('groupHint').hidden = !hint;
  if (hint) $('groupHint').textContent = t(Object.hasOwn(library,'group_records')
    ? '请先启用文档追踪表并配置字段。' : '在此版本的服务上，已配置追踪字段的记录库可将一个 ZIP 登记为一条记录。');
  $('recordNameField').hidden = !grouped;
  $('recordName').required = Boolean(grouped);
  $('confirm').disabled = busy || !library || (grouped && !$('recordName').value.trim());
  if (!pickerFrame) pickerFrame = requestAnimationFrame(fitPicker);
}

function fitPicker() {
  pickerFrame = null;
  if (current?.pane !== 'choose' || $('libraryPicker').hidden) return;
  const content = $('libraryPicker').parentElement;
  const listHeight = (nodes,limit) => [...nodes].slice(0,limit).reduce((height,node) => height+node.offsetHeight+3,4);
  const categories = listHeight($('libraryTypes').children,6);
  const entries = listHeight($('libraries').children,5);
  const surrounding = [...content.children].filter(node => node !== $('libraryPicker') && !node.hidden);
  const details = surrounding.reduce((height,node) => {
    const css = getComputedStyle(node);
    return height+node.offsetHeight+parseFloat(css.marginTop)+parseFloat(css.marginBottom);
  },0);
  const height = Math.ceil(innerHeight-content.offsetHeight+details+Math.max(categories,entries,72));
  if (height !== pickerSize) { pickerSize = height; invoke('fitPicker',height); }
}
window.addEventListener('resize',() => {
  if (current?.pane === 'choose' && !pickerFrame) pickerFrame = requestAnimationFrame(fitPicker);
});

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}
function button(label, className, handler) {
  const node = element('button',className,label);
  node.type = 'button'; node.onclick = handler;
  return node;
}
function fileSize(bytes) {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1048576) return Math.ceil(bytes / 1024) + ' KB';
  return (bytes / 1048576).toFixed(1) + ' MB';
}
function fileColor(ext) {
  if (['CSV','XLSX','XLS','TSV'].includes(ext)) return 'aqua';
  if (['JPG','JPEG','PNG','HEIC','WEBP','GIF'].includes(ext)) return 'rose';
  if (['ZIP','7Z','RAR','PPT','PPTX'].includes(ext)) return 'amber';
  return ext === 'PDF' ? 'lilac' : 'sky';
}
function row(job, staged) {
  const ext = job.name.match(/\.([a-z\d]{1,8})$/i)?.[1].toUpperCase() || '';
  const tile = element('li','file-tile ' + (job.sources ? 'lilac' : fileColor(ext)));
  tile.dataset.jobId = job.id;
  const icon = element('span','file-icon',job.sources ? '▤' : ext.slice(0,4) || '◇');
  icon.setAttribute('aria-hidden','true');
  const copy = element('div','tile-copy'), name = element('strong',null,job.name);
  name.title = job.name;
  const showPercent = progressStates.has(job.state);
  const meta = staged ? fileSize(job.size) : [job.library,job.detail,showPercent ? (job.percent || 0) + '%' : ''].filter(Boolean).join(' · ');
  copy.append(name,element('small',null,meta));
  if (job.sources) {
    const sources = element('small','record-members',t('一条记录 · {count} 份材料',{count:job.sources.length}) + ' · ' + job.sources.join(', '));
    sources.title = job.sources.join('\n');
    copy.append(sources);
  }
  if (showPercent) {
    const progress = element('progress','file-progress');
    progress.max = 100; progress.value = job.percent || 0;
    progress.setAttribute('aria-hidden','true');
    copy.append(progress);
  }
  tile.append(icon,copy);
  if (['failed','rejected'].includes(job.state)) tile.append(button(t('重试'),'retry',() => invoke('retry',job.id)));
  if (staged || !activeStates.has(job.state)) {
    const remove = button('×','remove',() => invoke('remove',job.id));
    remove.title = t(staged ? '移除 {name}' : '从上传记录移除 {name}',{name:job.name});
    remove.setAttribute('aria-label',remove.title); tile.append(remove);
  }
  return tile;
}
function list(target, jobs, staged) {
  // Transfer notifications may arrive several times a second. Keep focus on the same action.
  const signature = JSON.stringify([current.language,jobs]);
  if (target.dataset.signature === signature) return;
  target.dataset.signature = signature;
  const focused = document.activeElement;
  const jobId = target.contains(focused) && focused.closest('.file-tile')?.dataset.jobId;
  target.replaceChildren(...jobs.map(job => row(job,staged)));
  if (jobId) {
    const action = target.querySelector('[data-job-id="' + CSS.escape(jobId) + '"] button.' + CSS.escape(focused.className));
    (action || $('pick')).focus({preventScroll:true});
  }
}
function showUploads(s, drafts, jobs, previous) {
  const newDraft = drafts.length > $('files').childElementCount;
  $('pendingGroup').hidden = !drafts.length;
  $('progressGroup').hidden = !jobs.length;
  $('pendingCount').textContent = drafts.length;
  $('progressCount').textContent = jobs.length;
  $('emptyUploads').hidden = Boolean(drafts.length || jobs.length);
  list($('files'),drafts,true);
  const newest = jobs.toReversed();
  const inProgress = newest.filter(job => progressStates.has(job.state));
  const remaining = newest.filter(job => !progressStates.has(job.state));
  list($('statuses'),inProgress.concat(remaining),false);
  $('pick').classList.toggle('primary',!drafts.length);
  $('choose').hidden = !drafts.length;
  $('choose').disabled = busy || !drafts.length;
  $('uploadLogin').hidden = !s.needsSignIn || Boolean(drafts.length);
  if (previous?.pane !== 'uploads' || newDraft) $('uploadScroll').scrollTop = 0;
}
function glyph(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
  svg.setAttribute('class','dock-icon'); svg.setAttribute('aria-hidden','true');
  const use = document.createElementNS(svg.namespaceURI,'use');
  use.setAttribute('href','#i-'+name); svg.append(use);
  return svg;
}
function libraryTile(lib) {
  const tile = element('label','library-tile'), radio = element('input');
  radio.type = 'radio'; radio.name = 'library'; radio.value = lib.slug;
  const title = element('strong',null,lib.name); title.title = lib.name;
  const copy = element('span','tile-copy');
  const personal = lib.visibility === 'individual';
  const visibility = element('small','library-visibility',t(personal ? '个人' : '共享'));
  visibility.prepend(glyph(personal ? 'user' : 'users'));
  copy.append(title,visibility);
  radio.checked = lib.slug === rememberedLibrary.slug;
  tile.append(radio,copy,glyph('check'));
  return tile;
}
function renderPicker(groups, focus) {
  const selected = rememberedLibrary.purpose;
  const types = Object.keys(purposes).filter(key => groups.has(key));
  const tabs = types.map(key => {
    const [label,color,symbol] = purposes[key], active = key === selected;
    const tab = button('', 'library-type '+color, () => {
      if (key === rememberedLibrary.purpose) return;
      Object.assign(rememberedLibrary,{purpose:key,slug:null,grouped:false,recordName:''});
      $('recordName').value=''; $('groupRecord').checked=false;
      renderPicker(groups,'type'); syncRecordOptions();
    });
    tab.id = 'type-'+key; tab.title = t(label); tab.setAttribute('role','tab'); tab.setAttribute('aria-controls','libraryPanel');
    tab.setAttribute('aria-selected',String(active)); tab.tabIndex = active ? 0 : -1;
    tab.append(glyph(symbol),element('span',null,t(label)),element('small','type-count',groups.get(key).length));
    return tab;
  });
  $('libraryTypes').replaceChildren(...tabs);
  const panel = $('libraryPanel');
  panel.setAttribute('aria-labelledby','type-'+selected);
  panel.className = purposes[selected][1];
  $('libraries').replaceChildren(...groups.get(selected).map(libraryTile)); panel.scrollTop = 0;
  if (focus === 'type') $('type-'+selected).focus({preventScroll:true});
  if (focus === 'library') $('libraries').querySelector('input:checked')?.focus();
}
$('libraryTypes').onkeydown = event => {
  const tabs = [...$('libraryTypes').children], i = tabs.indexOf(event.target);
  if (i < 0) return;
  const next = {ArrowDown:(i+1)%tabs.length, ArrowUp:(i-1+tabs.length)%tabs.length, Home:0, End:tabs.length-1};
  if (Object.hasOwn(next,event.key)) { event.preventDefault(); tabs[next[event.key]].click(); }
};
function showLibraries(s, previous) {
  if (previous?.pane !== 'choose') pickerSize = null;
  $('who').textContent = s.user ? s.user + ' · ' + t('已选 {count} 个文件',{count:s.choice.length}) : s.issue ? '' : t('正在获取知识库…');
  const signature = JSON.stringify([s.base,s.user,s.libraries,s.choice]);
  if (previous?.pane !== 'choose' || signature !== librarySignature || previous.language !== s.language) {
    const groups = new Map();
    for (const kb of s.libraries) {
      const purpose = kb.purpose || 'documents', key = Object.hasOwn(purposes,purpose) ? purpose : 'other';
      if (!groups.has(key)) groups.set(key,[]);
      groups.get(key).push(kb);
    }
    $('libraryPicker').hidden = !groups.size;
    if (groups.size) {
      const focus = document.activeElement?.name === 'library' ? 'library' : $('libraryTypes').contains(document.activeElement) ? 'type' : '';
      if (rememberedLibrary?.signature !== signature) {
        const purpose = Object.keys(purposes).find(key => groups.has(key));
        rememberedLibrary = {signature,purpose,slug:null,grouped:false,recordName:''};
      }
      renderPicker(groups,focus);
    } else {
      $('libraries').replaceChildren(); $('libraryTypes').replaceChildren();
    }
    const remembered = rememberedLibrary?.signature === signature ? rememberedLibrary : null;
    const checked = signature === librarySignature ? new Set([...$('pdfReportFiles').querySelectorAll('input:checked')].map(box => box.value)) : new Set();
    const selected = new Set(s.choice);
    const pdfs = s.jobs.filter(job => selected.has(job.id) && /\.pdf$/i.test(job.name));
    $('pdfReportFiles').replaceChildren(...pdfs.map(job => {
      const label = element('label','record-toggle'), box = element('input');
      box.type = 'checkbox'; box.value = job.id; box.checked = checked.has(job.id);
      label.append(box,element('span',null,job.name));
      return label;
    }));
    $('groupRecord').checked = Boolean(remembered?.grouped);
    $('recordName').value = remembered?.recordName || '';
    librarySignature = signature;
  }
  $('login').hidden = Boolean(s.user);
  $('emptyKb').hidden = !s.user || Boolean(s.libraries.length);
  syncRecordOptions();
}
function showUpdate(s) {
  const {stage,latest,percent} = s.update;
  const statuses = {checking:'正在检查更新…',current:'已是最新版本。',ahead:'本机版本高于站点提供的版本。',
    unpublished:'此站点尚未发布适用于本机的安装包。',unsupported:'此站点尚未提供更新服务。',
    unavailable:'暂时无法检查更新，请稍后重试。',available:'发现新版本 v{version}。',
    choosing:'请选择安装包的保存位置。',downloading:'正在下载 v{version}…',
    saved:s.update.format === 'exe' ? '下载完成。退出 EnGenie 后运行安装程序。' :
      s.update.target?.startsWith('win32-') ? '下载完成。退出 EnGenie，解压 ZIP 并运行 EnGenie-Setup.exe。' : '下载完成。退出 EnGenie，解压安装包并替换旧版即可。',
    failed:'安装包下载或校验失败，请重试。'};
  $('installedVersion').textContent = 'v'+s.version;
  $('checkUpdate').disabled = !s.base || ['checking','choosing','downloading'].includes(stage);
  $('updateStatus').hidden = !statuses[stage];
  $('updateStatus').textContent = statuses[stage] ? t(statuses[stage],{version:latest}) : '';
  $('updateProgress').hidden = stage !== 'downloading';
  if (stage === 'downloading') $('updateProgress').value = percent;
  const action = {available:'下载更新',failed:'重新下载',downloading:'取消下载',saved:'在文件夹中显示'}[stage];
  $('updateAction').hidden = !action;
  if (action) $('updateAction').textContent = t(action);
}
function motionFor(s, batch) {
  if (dropping) return 'catch';
  if (s.issue && s.pane !== 'idle') return 'attention';
  if (s.pane === 'choose') return 'choose';
  if (s.pane === 'uploads' && s.jobs.some(j => j.state === 'draft')) return 'catch';
  if (batch.some(j => activeStates.has(j.state))) return s.issue ? 'attention' : 'cast';
  if (s.pane === 'bubble' || s.pane === 'uploads') {
    if (batch.some(j => troubleStates.has(j.state))) return 'attention';
    if (batch.length && batch.every(j => j.state === 'done')) return 'success';
  }
  return 'idle';
}
function showMotion(s, batch) {
  const mode = motionFor(s,batch);
  if ($('avatar').dataset.motion === mode) return;
  const base = './assets/motions/' + mode;
  $('still').srcset = base + '.png';
  $('genie').src = base + '.gif';
  $('avatar').dataset.motion = mode;
}
function progressBubble(s, batch) {
  const fileCount = jobs => jobs.reduce((n,j) => n + (j.sources?.length || 1),0);
  const done = fileCount(batch.filter(j => j.state === 'done'));
  const failed = batch.filter(j => troubleStates.has(j.state)).length;
  const active = batch.find(j => activeStates.has(j.state));
  const failedRecord = batch.find(j => j.sources && troubleStates.has(j.state));
  const destination = batch.length === 1 && batch[0].sources ? batch[0].name : [...new Set(batch.map(j => j.library))].join(s.language === 'en' ? ', ' : '、');
  const title = s.issue ? '需要关注' : active ? '正在入库' : failed ? '需要处理' : done ? '入库完成' : '上传进度';
  $('bubbleTitle').textContent = t(title);
  const symbol = $('statusSymbol');
  symbol.className = s.issue || failed ? 'amber' : active ? 'lilac' : 'aqua';
  const statusIcon = s.issue || failed ? 'inbox' : active ? 'refresh-cw' : done ? 'check' : 'upload';
  if (symbol.dataset.icon !== statusIcon) { symbol.dataset.icon = statusIcon; symbol.replaceChildren(glyph(statusIcon)); }
  $('bubbleText').textContent = !batch.length ? (s.issue ? '' : t('正在检查上传进度…')) :
    active ? (active.name + ' · ' + active.detail + ' · ' + t('已入库 {done}/{total}',{done,total:fileCount(batch)})) :
    failedRecord ? failedRecord.name + ' · ' + failedRecord.detail :
    failed ? t('已入库 {done} 个，{failed} 个文件需要处理。',{done,failed}) :
    (t('{count} 个文件已成功入库',{count:done}) + ' · ' + destination);
  $('resumeLogin').hidden = Boolean(s.user) || !s.issue;
  $('overall').hidden = !active;
  if (active) $('overall').value = batch.reduce((sum,j) => sum + (j.state === 'done' ? 100 :
    j.state === 'uploading' ? (j.percent || 0) * .35 : j.state === 'processing' ? 35 + (j.percent || 0) * .65 : 0),0) / batch.length;
}
function render(s) {
  const previous = current;
  current = s;
  if (previous?.language !== s.language) localize(s.language);
  const drafts = s.jobs.filter(j => j.state === 'draft'), jobs = s.jobs.filter(j => j.state !== 'draft');
  const batch = jobs.filter(j => s.trackedBatches.includes(j.batch));
  showMotion(s,batch);
  const notices = s.unseenReports || 0;
  $('badge').textContent = drafts.length || (notices ? '●' : '');
  $('badge').hidden = !drafts.length && !notices;
  $('reportCount').textContent = notices > 99 ? '99+' : notices;
  $('reportCount').hidden = !notices;
  $('card').hidden = ['idle','actions'].includes(s.pane);
  $('actions').hidden = s.pane !== 'actions';
  $('avatar').setAttribute('aria-expanded',String(s.pane !== 'idle'));
  document.body.classList.toggle('compact',s.pane === 'bubble');
  document.body.classList.toggle('choosing',s.pane === 'choose');
  document.body.classList.toggle('left',s.left);
  document.body.classList.toggle('below',s.below);
  $('heading').textContent = t(({uploads:'上传文件',choose:'选择知识库',settings:'设置'})[s.pane] || '');
  for (const [id,pane] of [['uploads','uploads'],['chooseView','choose'],['settings','settings'],['bubble','bubble']]) $(id).hidden = s.pane !== pane;
  warn(s.issue);
  if (s.pane === 'uploads') showUploads(s,drafts,jobs,previous);
  $('signIn').disabled = !s.base || s.signingOut;
  $('signIn').textContent = t(s.signedOut ? '登录其他账号' : '打开登录 / 聊天');
  $('signOut').hidden = !s.base || s.signedOut;
  $('signOut').disabled = !!s.signingOut;
  if (s.pane === 'settings') showUpdate(s);
  if (s.pane === 'settings' && previous?.pane !== 'settings') $('address').value = s.base;
  if (s.pane === 'choose') showLibraries(s,previous);
  if (s.pane === 'bubble') progressBubble(s,batch);
  if (previous && previous.pane !== s.pane && s.pane === 'idle' && document.hasFocus()) $('avatar').focus({preventScroll:true});
}
api.onState(render);
api.command('state').then(render);
const avatar = $('avatar');
avatar.onclick = e => {
  if (moved || e.detail > 1) return;
  clearTimeout(clickTimer);
  clickTimer = setTimeout(() => invoke('panel',current?.pane === 'actions' ? 'idle' : 'actions'),320);
};
avatar.ondblclick = () => { clearTimeout(clickTimer); if (!moved) invoke('chat'); };
avatar.onkeydown = e => {
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); invoke(e.key === 'Enter' ? 'chat' : 'panel','actions'); }
};
document.addEventListener('keydown',e => { if (e.key === 'Escape' && current?.pane !== 'idle') invoke('panel',current?.pane === 'bubble' ? 'minimize' : 'idle'); });
document.addEventListener('contextmenu',e => { e.preventDefault(); clearTimeout(clickTimer); invoke('menu'); });
avatar.onpointerdown = e => {
  if (e.button !== 0) return;
  moved = false; pointer = [e.screenX,e.screenY]; avatar.setPointerCapture(e.pointerId); invoke('dragStart');
};
avatar.onpointermove = e => {
  if (!pointer) return;
  if (Math.hypot(e.screenX-pointer[0],e.screenY-pointer[1]) > 4) moved = true;
  if (moved) { clearTimeout(clickTimer); invoke('dragMove'); }
};
avatar.onlostpointercapture = () => { pointer = null; invoke('dragEnd'); };
function setDropping(value) {
  if (dropping === value) return;
  dropping = value;
  if (current) showMotion(current,current.jobs.filter(j => current.trackedBatches.includes(j.batch)));
}
for (const type of ['dragenter','dragover']) window.addEventListener(type,e => {
  e.preventDefault();
  if (e.dataTransfer.types.includes('Files')) { e.dataTransfer.dropEffect = 'copy'; setDropping(true); }
});
window.addEventListener('dragleave',e => { if (!e.relatedTarget) setDropping(false); });
window.addEventListener('drop',async e => {
  e.preventDefault(); setDropping(false);
  const files = Array.from(e.dataTransfer.files);
  if (files.length) try { await api.drop(files); } catch (err) { warn(err.message); }
});
