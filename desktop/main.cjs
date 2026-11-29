'use strict';
const {app, BrowserWindow, Menu, dialog, ipcMain, screen, session} = require('electron');
const fs = require('node:fs');
const path = require('node:path');
const {createHash} = require('node:crypto');
const {Server, serverAddress} = require('./server.cjs');
const {Queue, activeStates} = require('./queue.cjs');
const i18n = require('./i18n.js');
const catalogDir = app.isPackaged ? path.join(__dirname,'i18n') : path.join(__dirname,'../static/i18n');
const siteMessages = {...require(path.join(catalogDir,'kb.json')).messages,...require(path.join(catalogDir,'system.json')).messages};
const t = source => i18n.text(saved.language,source);
const translatedDetail = (source,failed) => i18n.detail(saved.language,source,siteMessages,failed);

if (process.env.ENGENIE_PROFILE) app.setPath('userData', path.resolve(process.env.ENGENIE_PROFILE));
const multiple = !app.requestSingleInstanceLock();
if (multiple) app.quit();
let dock, chat, service, queue, stateFile, account, saved, anchor, drag, issue = '', pane = 'idle', choice = [];
let tickTimer, shuttingDown = false, working = false, lastAuth = 0, bubbleTimer, retryDelay = 2000;
let left = false, below = false, minimizedBatch = false;
const extras = new Set();
const trackedBatches = new Set();
function save() {
  const temp = stateFile + '.new';
  fs.writeFileSync(temp, JSON.stringify(saved), {mode:0o600});
  fs.renameSync(temp, stateFile);
}
function visibleJobs() {
  return queue.jobs.filter(j => j.state === 'draft' || (account && j.base === service.base && j.user === account.user));
}
function state() {
  return {pane, language:saved.language, issue:translatedDetail(issue), left, below, base:service?.base || '', user:account?.username, needsSignIn:account === null, libraries:account?.libraries || [], choice, trackedBatches:[...trackedBatches],
    jobs:visibleJobs().map(({id,name,size,state,percent,detail,library,batch,members}) => ({id,name,size,state,percent,detail:translatedDetail(detail,state === 'failed'),library,batch,sources:members?.map(file => file.name)}))};
}
function panelSize() {
  if (pane === 'idle') return [104,104];
  if (pane === 'actions') return [242,255];
  const extra = issue ? 42 : 0;
  if (pane === 'bubble') return [344,228+extra];
  if (pane === 'settings') return [400,454+extra];
  if (pane === 'choose') {
    const rows = Math.max(1,Math.ceil((account?.libraries.length || 0)/2));
    const groupSpace = choice.length > 1 && account?.libraries.some(kb => kb.group_records) ? 92 : 0;
    return [424,Math.min(545+groupSpace,314+rows*99+groupSpace+extra)];
  }
  const jobs = visibleJobs();
  const mixed = jobs.some(j => j.state === 'draft') && jobs.some(j => j.state !== 'draft');
  return [424,Math.min(565,325+Math.max(1,jobs.length)*60+(mixed ? 48 : 0)+extra)];
}
function layout() {
  if (!dock || dock.isDestroyed()) return;
  const area = screen.getDisplayNearestPoint(anchor).workArea;
  const clamp = (n,min,max) => Math.max(min,Math.min(max,n));
  const [w,h] = panelSize();
  const midpoint = {x:clamp(anchor.x-52,area.x+52,area.x+area.width-52),
                    y:clamp(anchor.y-51,area.y+51,area.y+area.height-51)};
  const beforeX = midpoint.x-area.x, beforeY = midpoint.y-area.y;
  const afterX = area.width-beforeX, afterY = area.height-beforeY;
  const oldLeft = left, oldBelow = below;
  left = beforeX < w-52 && afterX > beforeX;
  below = beforeY < h-51 && afterY > beforeY;
  const width = Math.min(w,area.width);
  // When the avatar sits near the middle of the screen, shrink the scrollable panel to keep it anchored.
  const height = Math.min(h,area.height,Math.max(330,(below ? afterY : beforeY)+51));
  const x = clamp(midpoint.x-(left ? 52 : width-52),area.x,area.x+area.width-width);
  const y = clamp(midpoint.y-(below ? 51 : height-51),area.y,area.y+area.height-height);
  const old = dock.getBounds();
  if (old.x !== x || old.y !== y || old.width !== width || old.height !== height) dock.setBounds({x,y,width,height});
  if (oldLeft !== left || oldBelow !== below) dock.webContents.send('dock:state',state());
}
function track(batch) {
  if (!visibleJobs().some(j => trackedBatches.has(j.batch) && activeStates.has(j.state))) trackedBatches.clear();
  if (batch) trackedBatches.add(batch);
}
function notify() {
  if (!dock || dock.isDestroyed()) return;
  layout();
  const jobs = visibleJobs().filter(j => trackedBatches.has(j.batch));
  if (minimizedBatch && jobs.length && jobs.every(j => !activeStates.has(j.state))) {
    minimizedBatch = false;
    if (pane === 'idle') { show('bubble'); return; }
  }
  dock.webContents.send('dock:state', state());
  if (pane === 'bubble' && jobs.length && jobs.every(j => j.state === 'done') && !bubbleTimer) {
    bubbleTimer = setTimeout(() => { bubbleTimer = null; if (pane === 'bubble') show('idle'); }, 14000);
  }
}
function show(value) {
  clearTimeout(bubbleTimer); bubbleTimer = null;
  pane = value; notify();
}
function writeLanguageCookie(server) {
  if (!server) return;
  const value = saved.language;
  // Keep quick switches ordered within each server's private cookie partition.
  server.languageReady = (server.languageReady || Promise.resolve())
    .then(() => server.session.cookies.set({url:server.base,name:'fos_language',value,path:'/',
      secure:server.base.startsWith('https:'),sameSite:'lax',expirationDate:Math.floor(Date.now()/1000)+31536000}))
    .catch(err => console.warn('Could not persist the site language cookie:',err.message));
}
function syncWindowLanguage(win) {
  if (win && !win.isDestroyed() && win.webContents.session === service.session && win.webContents.getURL().startsWith(service.base))
    win.webContents.send('companion:site-language',service.base,saved.language);
}
function setLanguage(value) {
  if (!i18n.supports(value)) throw Error('不支持的界面语言。');
  if (value === saved.language) return;
  saved.language = value; save();
  writeLanguageCookie(service);
  syncWindowLanguage(chat);
  for (const win of extras) syncWindowLanguage(win);
  notify();
}
function connect(base) {
  const identity = createHash('sha256').update(base).digest('hex').slice(0,32);
  const remote = session.fromPartition('persist:engenie-' + identity);
  remote.setPermissionRequestHandler((_web, _permission, answer) => answer(false));
  // An unverified session is undefined. A confirmed signed-out session is null.
  service = new Server(base,remote); account = undefined; lastAuth = 0; issue = '';
}
async function identify({keepNotice = false} = {}) {
  const current = service;
  const data = await current.libraries();
  if (current !== service) throw Error('服务已切换，请重新选库。');
  if (!Array.isArray(data.libraries) || !data.user || !data.csrf) throw Error('服务地址没有返回 EnGenie 知识库列表。');
  account = data; lastAuth = Date.now();
  if (!keepNotice) issue = '';
  notify();
  return data;
}
function report(err) {
  if (err.status === 401) { account = null; lastAuth = 0; }
  if (err.status === 403) lastAuth = 0;
  issue = err.status ? err.message : '暂时无法连接 EnGenie，请检查服务地址和网络。';
  notify();
}
function schedule(ms = 150) { clearTimeout(tickTimer); tickTimer = setTimeout(tick, ms); }
async function tick() {
  if (working || !service) return;
  working = true;
  let delay = 2200;
  try {
    if (!queue.jobs.some(j => j.base === service?.base && activeStates.has(j.state))) return;
    if (!account || Date.now() - lastAuth > 60000) await identify();
    await queue.run(service,account);
    if (issue) { issue = ''; notify(); }
    retryDelay = 2000;
    if (visibleJobs().some(j => j.state === 'queued' || j.state === 'retrying')) delay = 100;
  } catch (err) { report(err); delay = retryDelay; retryDelay = Math.min(30000,retryDelay * 2); }
  finally { working = false; schedule(delay); }
}
function webURL(value) {
  try { return ['https:','http:'].includes(new URL(value).protocol); } catch { return false; }
}
async function loadSite(win,url) {
  const target = service;
  if (url.startsWith(target.base)) await target.languageReady;
  if (!win.isDestroyed() && target === service) await win.loadURL(url);
}
function remoteWindow(title, url, isChat = false) {
  const win = new BrowserWindow({title, width:840,height:780,minWidth:430,minHeight:420,autoHideMenuBar:true,
    webPreferences:{session:service.session, preload:path.join(__dirname,'site-language.cjs'), sandbox:true, contextIsolation:true, nodeIntegration:false}});
  win.webContents.on('dom-ready',() => syncWindowLanguage(win));
  win.webContents.on('will-navigate', (event,target) => { if (!webURL(target)) event.preventDefault(); });
  win.webContents.setWindowOpenHandler(({url}) => {
    if (webURL(url)) remoteWindow('EnGenie',url);
    return {action:'deny'};
  });
  if (isChat) {
    const current = service;
    win.webContents.on('did-finish-load', () => {
      if (current !== service) return;
      const address = win.webContents.getURL();
      if (address.startsWith(current.base + 'accounts/login/')) {
        account = null; lastAuth = 0; notify(); return;
      }
      if (!address.startsWith(current.base + 'kb/')) return;
      identify().then(() => schedule()).catch(report);
    });
    win.on('closed', () => { chat = null; });
  } else { extras.add(win); win.on('closed', () => extras.delete(win)); }
  loadSite(win,url).catch(() => { issue = '无法打开页面，请检查服务地址和网络。'; show('settings'); });
  return win;
}
function openChat() {
  if (!service) { show('settings'); return; }
  if (pane === 'actions') show('idle');
  if (chat && !chat.isDestroyed()) {
    if (chat.webContents.getURL().startsWith('chrome-error:') || !chat.webContents.getURL())
      loadSite(chat,new URL('kb/ask/?embed=1',service.base).href).catch(report);
    chat.show(); chat.focus(); return;
  }
  chat = remoteWindow(t('EnGenie · 聊天'),new URL('kb/ask/?embed=1',service.base).href,true);
}
async function openUploads(options) {
  show('uploads');
  const target = service;
  if (!target || account !== undefined || !queue.jobs.some(job => job.base === target.base)) return;
  try { await identify(options); }
  catch (err) { if (target === service && pane === 'uploads') report(err); }
}
function menu() {
  Menu.buildFromTemplate([
    {label:t('打开聊天'),click:openChat}, {label:t('上传文件'),click:() => openUploads()},
    {label:t('设置'),click:() => show('settings')},
    {type:'separator'}, {label:t('退出 EnGenie'),click:() => app.quit()}
  ]).popup({window:dock});
}
async function stage(paths) {
  const skipped = await queue.stage(paths);
  issue = skipped.length ? '仅支持文件，已跳过：' + skipped.join('、') : '';
  await openUploads({keepNotice:skipped.length > 0});
}
async function action(name, data) {
  switch (name) {
    case 'state': return state();
    case 'language': setLanguage(data); break;
    case 'chat': openChat(); break;
    case 'menu': menu(); break;
    case 'panel':
      if (data === 'minimize') {
        minimizedBatch = visibleJobs().some(j => trackedBatches.has(j.batch) && activeStates.has(j.state));
        show('idle'); break;
      }
      if (['uploads','draft','history'].includes(data)) { await openUploads(); break; }
      if (['idle','actions','settings','bubble'].includes(data)) {
        const monitoring = visibleJobs().some(j => trackedBatches.has(j.batch) && activeStates.has(j.state));
        show(data === 'idle' && monitoring ? 'bubble' : data);
      }
      break;
    case 'pick': {
      const result = await dialog.showOpenDialog(dock,{title:t('添加文件'),buttonLabel:t('添加文件'),properties:['openFile','multiSelections']});
      if (!result.canceled) await stage(result.filePaths);
      break;
    }
    case 'stage': await stage(data); break;
    case 'remove': {
      const job = visibleJobs().find(j => j.id === data);
      if (job && !activeStates.has(job.state)) { queue.jobs.splice(queue.jobs.indexOf(job),1); queue.commit(); }
      break;
    }
    case 'choose':
      if (!service) { show('settings'); break; }
      choice = queue.jobs.filter(j => j.state === 'draft').map(j => j.id);
      if (!choice.length) break;
      account = undefined; issue = ''; show('choose');
      try { await identify(); } catch (err) { report(err); if (err.status === 401) openChat(); }
      break;
    case 'confirm': {
      if (pane !== 'choose' || !choice.length) break;
      const selectedUser = account?.user, confirmed = choice;
      await identify();
      if (pane !== 'choose' || choice !== confirmed) break;
      if (account.user !== selectedUser) throw Error('登录账号已变更，请重新选择知识库。');
      const slug = typeof data === 'string' ? data : data?.slug;
      const batch = queue.confirm(choice,service.base,account,slug,data?.recordName);
      track(batch);
      choice = []; minimizedBatch = false; show('bubble'); schedule(); break;
    }
    case 'retry': {
      const job = visibleJobs().find(j => j.id === data);
      if (!job || !['failed','rejected'].includes(job.state)) break;
      job.state = job.state === 'failed' ? 'retrying' : 'queued';
      job.detail = '正在重试'; lastAuth = 0; track(job.batch);
      queue.commit(); show('bubble'); schedule(); break;
    }
    case 'server': {
      const base = serverAddress(data);
      if (working || queue.busy) throw Error('请等当前请求完成后再切换服务。');
      const firstConnection = !service;
      if (base !== service?.base) {
        chat?.close(); for (const win of extras) win.close();
        connect(base); writeLanguageCookie(service); trackedBatches.clear(); minimizedBatch = false; choice = [];
      }
      saved.base = base; save();
      issue = '';
      if (firstConnection && !queue.jobs.some(j => j.state === 'draft')) { show('idle'); openChat(); }
      else await openUploads();
      schedule(); break;
    }
    case 'dragStart': drag = {point:screen.getCursorScreenPoint(), anchor:{...anchor}}; break;
    case 'dragMove': if (drag) {
      const point = screen.getCursorScreenPoint(), area = screen.getDisplayNearestPoint(point).workArea;
      anchor = {x:Math.max(area.x+82, Math.min(area.x+area.width,drag.anchor.x+point.x-drag.point.x)),
                y:Math.max(area.y+82, Math.min(area.y+area.height,drag.anchor.y+point.y-drag.point.y))};
      layout();
    } break;
    case 'dragEnd': if (drag) { drag = null; saved.anchor = anchor; save(); } break;
    default: throw Error('未知操作。');
  }
}
async function start() {
  stateFile = path.join(app.getPath('userData'),'companion.json');
  saved = {};
  try { saved = JSON.parse(fs.readFileSync(stateFile,'utf8')); } catch (err) { if (err.code !== 'ENOENT') throw err; }
  saved.jobs ||= [];
  queue = new Queue(saved.jobs,save,notify);
  // Older profiles that implicitly used localhost retain their server and cookie partition.
  const legacyLocal = fs.existsSync(stateFile) && !Object.hasOwn(saved, 'base');
  const initial = saved.base || process.env.ENGENIE_SERVER || (legacyLocal ? 'http://127.0.0.1:8000/' : '');
  if (initial) {
    try { connect(serverAddress(initial)); }
    catch (err) { issue = err.message; }
  }
  if (!service) pane = 'settings';
  if (!Object.hasOwn(saved, 'base')) { saved.base = legacyLocal ? service?.base || '' : ''; save(); }
  if (!i18n.supports(saved.language)) {
    const [cookie] = service ? await service.session.cookies.get({url:service.base,name:'fos_language'}).catch(() => []) : [];
    saved.language = i18n.supports(cookie?.value) ? cookie.value : 'zh-hans';
    save();
  }
  writeLanguageCookie(service);
  const area = screen.getPrimaryDisplay().workArea;
  anchor = saved.anchor || {x:area.x+area.width-22,y:area.y+area.height-26};
  dock = new BrowserWindow({width:104,height:104,frame:false,transparent:true,resizable:false,alwaysOnTop:true,
    show:false,hasShadow:false,skipTaskbar:true,backgroundColor:'#00000000',
    webPreferences:{preload:path.join(__dirname,'preload.cjs'),sandbox:true,contextIsolation:true,nodeIntegration:false,backgroundThrottling:false}});
  dock.on('close', event => {
    if (!shuttingDown) { event.preventDefault(); show('idle'); }
  });
  dock.webContents.setWindowOpenHandler(() => ({action:'deny'}));
  dock.webContents.on('will-navigate', event => event.preventDefault());
  ipcMain.handle('dock:command', async (event,name,data) => {
    if (event.sender !== dock.webContents || event.senderFrame !== dock.webContents.mainFrame) throw Error(t('无效窗口。'));
    try { return await action(name,data); }
    catch (err) { issue = err.message; notify(); throw Error(translatedDetail(issue)); }
  });
  layout();
  dock.once('ready-to-show',() => dock.showInactive());
  dock.loadFile(path.join(__dirname,'dock.html'));
  screen.on('display-metrics-changed',layout);
  screen.on('display-removed',layout);
  for (const j of queue.jobs) if (j.base === service?.base && activeStates.has(j.state)) trackedBatches.add(j.batch);
  if (trackedBatches.size) show('bubble');
  schedule();
}
if (!multiple) {
  app.on('before-quit',() => { shuttingDown = true; });
  app.whenReady().then(start);
  app.on('second-instance',() => { if (dock) { dock.show(); dock.focus(); } });
  app.on('activate',() => dock?.show());
  app.on('window-all-closed',() => app.quit());
}
