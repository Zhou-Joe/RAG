'use strict';
const api = window.companion;
const $ = id => document.getElementById(id);
const activeStates = new Set(['uploading','processing','retrying','queued']);
const progressStates = new Set(['uploading','processing']);
const troubleStates = new Set(['failed','rejected','unavailable']);
const purposes = {
  documents: ['手册文档','sky'], records: ['记录追踪','lilac'],
  spreadsheets: ['电子表格','aqua'], gallery: ['照片图库','rose']
};
let current, busy = false, librarySignature, rememberedLibrary, pointer, moved = false, dropping = false, clickTimer;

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
bind('quickChat','chat'); bind('quickFiles','panel','uploads'); bind('quickSettings','panel','settings');
bind('pick','pick'); bind('back','panel','uploads'); bind('uploadLogin','chat');
bind('resumeLogin','chat'); bind('login','chat'); bind('signIn','chat'); bind('save','server',() => $('address').value.trim());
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
    await invoke(command,grouped ? {slug,recordName:$('recordName').value.trim()} : slug);
  }
  finally { busy = false; if (current) render(current); }
};
$('libraries').onchange = () => {
  rememberedLibrary = {signature:librarySignature, slug:selection(), grouped:false, recordName:''};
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
  const hint = library?.purpose === 'records' && current.choice.length > 1 && !available;
  $('groupHint').hidden = !hint;
  if (hint) $('groupHint').textContent = t(Object.hasOwn(library,'group_records')
    ? '请先启用文档追踪表并配置字段。' : '在此版本的服务上，已配置追踪字段的记录库可将一个 ZIP 登记为一条记录。');
  $('recordNameField').hidden = !grouped;
  $('recordName').required = Boolean(grouped);
  $('confirm').disabled = busy || !library || (grouped && !$('recordName').value.trim());
}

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
  if (['ZIP','7Z','RAR'].includes(ext)) return 'amber';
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
function libraryTile(lib) {
  const [type,color] = purposes[lib.purpose] || ['文档库','sky'];
  const tile = element('label','library-tile '+color), radio = element('input');
  radio.type = 'radio'; radio.name = 'library'; radio.value = lib.slug;
  const planet = element('i','planet'); planet.setAttribute('aria-hidden','true');
  const title = element('strong',null,lib.name); title.title = lib.name;
  const copy = element('span','tile-copy');
  copy.append(title,element('small',null,t(lib.visibility === 'individual' ? '个人' : '共享') + ' · ' + t(type)));
  tile.append(radio,planet,copy);
  return tile;
}
function showLibraries(s, previous) {
  $('who').textContent = s.user ? s.user + ' · ' + t('已选 {count} 个文件',{count:s.choice.length}) : s.issue ? '' : t('正在获取知识库…');
  const signature = JSON.stringify([s.base,s.user,s.libraries,s.choice]);
  if (previous?.pane !== 'choose' || signature !== librarySignature || previous.language !== s.language) {
    const sameChoices = previous?.pane === 'choose' && signature === librarySignature;
    const selected = rememberedLibrary?.signature === signature ? rememberedLibrary.slug : null;
    const focused = sameChoices && document.activeElement?.name === 'library' ? document.activeElement.value : null;
    $('libraries').replaceChildren(...s.libraries.map(libraryTile));
    for (const radio of $('libraries').querySelectorAll('input')) {
      radio.checked = radio.value === selected;
      if (radio.value === focused) radio.focus({preventScroll:true});
    }
    $('groupRecord').checked = Boolean(selected && rememberedLibrary.grouped);
    const title = selected ? rememberedLibrary.recordName : '';
    if ($('recordName').value !== title) $('recordName').value = title;
    librarySignature = signature;
  }
  $('login').hidden = Boolean(s.user);
  $('emptyKb').hidden = !s.user || Boolean(s.libraries.length);
  syncRecordOptions();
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
  $('statusPlanet').className = 'planet ' + (s.issue || failed ? 'amber' : active ? 'lilac' : 'aqua');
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
  $('badge').textContent = drafts.length; $('badge').hidden = !drafts.length;
  $('card').hidden = ['idle','actions'].includes(s.pane);
  $('actions').hidden = s.pane !== 'actions';
  $('avatar').setAttribute('aria-expanded',String(s.pane !== 'idle'));
  document.body.classList.toggle('compact',s.pane === 'bubble');
  document.body.classList.toggle('left',s.left);
  document.body.classList.toggle('below',s.below);
  $('heading').textContent = t(({uploads:'上传文件',choose:'选择知识库',settings:'设置'})[s.pane] || '');
  for (const [id,pane] of [['uploads','uploads'],['chooseView','choose'],['settings','settings'],['bubble','bubble']]) $(id).hidden = s.pane !== pane;
  warn(s.issue);
  if (s.pane === 'uploads') showUploads(s,drafts,jobs,previous);
  $('signIn').disabled = !s.base;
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
