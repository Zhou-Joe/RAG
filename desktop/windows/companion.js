'use strict';
function createWindowsCompanion(host,core,i18n,messages) {
  const listeners = new Set(), batches = new Set(), progress = new Map();
  let saved, queue, version, target, site, account, monitor, choice = [], pane = 'idle', issue = '';
  let left = false, below = false, pickerHeight = 330, previousSize = '', minimized = false;
  let update = {stage:'idle'}, release, tickTimer, reportTimer, bubbleTimer, working = false, switching = false;
  let lastAuth = 0, retryDelay = 2000, pendingSave = Promise.resolve();
  let signingOut = false;
  const signedOut = () => !!saved?.signedOutSites?.[site?.base];
  const t = (s,values) => i18n.text(saved.language,s,values);
  const detail = (s,failed) => i18n.detail(saved.language,s,messages,failed);
  function save() {
    // Queue commits capture an immutable snapshot. The host writes it atomically before an upload can start.
    pendingSave = host.call('save',{json:JSON.stringify(saved)});
    pendingSave.catch(err => { issue = err.message; notify(); });
  }
  function jobs() {
    return queue.jobs.filter(j => j.state === 'draft' || (account && j.base === site?.base && j.user === account.user));
  }
  function state() {
    return {pane,signingOut,signedOut:signedOut(),language:saved.language,issue:detail(issue),left,below,base:site?.base || '',user:account?.username,
      needsSignIn:account === null,libraries:account?.libraries || [],choice,trackedBatches:[...batches],
      unseenReports:monitor?.unseen || 0,version,update,
      jobs:jobs().map(({id,name,size,state,percent,detail:message,library,batch,members}) =>
        ({id,name,size,state,percent,detail:detail(message,state === 'failed'),library,batch,sources:members?.map(f => f.name)}))};
  }
  function notify() {
    if (!queue) return;
    const s = state();
    const matching = s.jobs.filter(j => batches.has(j.batch));
    if (minimized && matching.length && matching.every(j => !core.activeStates.has(j.state))) {
      minimized = false;
      if (pane === 'idle') { show('bubble'); return; }
    }
    const [width,height] = core.panelSize(s,pickerHeight);
    const size = width+'x'+height;
    if (size !== previousSize) { previousSize = size; host.call('layout',{width,height}).catch(console.error); }
    for (const fn of listeners) fn(s);
    if (pane === 'bubble' && !bubbleTimer && matching.length && matching.every(j => j.state === 'done'))
      bubbleTimer = setTimeout(() => { if (pane === 'bubble') show('idle'); },14000);
  }
  function show(value) { clearTimeout(bubbleTimer); bubbleTimer = 0; pane = value; notify(); }
  function track(batch) {
    if (!jobs().some(j => batches.has(j.batch) && core.activeStates.has(j.state))) batches.clear();
    if (batch) batches.add(batch);
  }
  function nativeSite(session,base) {
    const call = (method,data) => host.call(method,{...data,session});
    return {session,base,call,json:route => call('json',{route}),
      progress:(ids,user) => call('progress',{ids,user}),
      reportUpdates:(user,after) => call('reports',{user,after}),
      async post(job,identity,retry,onBytes) {
        await pendingSave;
        progress.set(job.id,onBytes);
        try { return await call('post',{job,csrf:identity.csrf,retry}); }
        finally { progress.delete(job.id); }
      }};
  }
  async function connect(base) {
    switching = true;
    try {
      const info = await host.call('connect',{base,language:saved.language});
      site = nativeSite(info.session,base); account = signedOut() ? null : undefined; lastAuth = 0;
      monitor?.stop(); clearTimeout(reportTimer);
      saved.reportPositions ||= {}; saved.reportPositions[info.identity] ||= {};
      const current = site;
      monitor = new core.ReportMonitor(site,saved.reportPositions[info.identity],save,(items,user) => {
        const single = items.length === 1 && monitor.unseen === 1;
        current.call('notice',{user,id:single ? items[0].id : null,title:t('EnGenie · 报告投递'),
          body:single ? items[0].title : t('有 {count} 份新报告',{count:monitor.unseen})}).catch(console.error);
        notify();
      },previous => {
        if (site !== current) return;
        if (previous) { account = undefined; lastAuth = 0; current.call('dismissNotices',{}).catch(console.error); }
        notify();
      });
      release = null; update = {stage:'idle'}; choice = []; batches.clear(); minimized = false;
      for (const job of queue.jobs) if (job.base === base && core.activeStates.has(job.state)) batches.add(job.batch);
      scheduleReports(200); schedule(250);
    } finally { switching = false; }
  }
  async function identify(login = false) {
    const current = site;
    const data = await current.json('kb/desktop/libraries/');
    if (current !== site || signingOut || (signedOut() && !login)) throw Error('服务已切换，请重新选库。');
    if (!Array.isArray(data.libraries) || !data.user || !data.csrf) throw Error('服务地址没有返回 EnGenie 知识库列表。');
    if (monitor.user !== data.user) monitor.identify(data.user);
    saved.lastUsers ||= {};
    if (saved.lastUsers[current.base] !== data.user) { saved.lastUsers[current.base] = data.user; save(); }
    queue.restoreDrafts(current.base,data.user);
    if (login && signedOut()) { delete saved.signedOutSites[current.base]; save(); }
    account = data; lastAuth = Date.now(); issue = ''; notify();
  }
  function failed(err) {
    if (err.status === 401) { monitor?.identify(''); account = null; lastAuth = 0; }
    if (err.status === 403) lastAuth = 0;
    issue = err.message || '暂时无法连接 EnGenie，请检查服务地址和网络。'; notify();
  }
  function schedule(delay) { clearTimeout(tickTimer); tickTimer = setTimeout(tick,delay); }
  async function tick() {
    if (working || !site || signingOut || signedOut()) return;
    working = true;
    let delay = 2200;
    try {
      if (switching || !queue.jobs.some(j => j.base === site.base && core.activeStates.has(j.state))) return;
      if (!account || Date.now()-lastAuth > 60000) await identify();
      await queue.run(site,account); retryDelay = 2000;
      if (jobs().some(j => j.state === 'queued' || j.state === 'retrying')) delay = 100;
    } catch (err) { failed(err); delay = retryDelay; retryDelay = Math.min(30000,retryDelay*2); }
    finally { working = false; schedule(delay); }
  }
  function scheduleReports(delay) { clearTimeout(reportTimer); reportTimer = setTimeout(checkReports,delay); }
  async function checkReports() {
    const current = monitor;
    if (!current || signingOut || signedOut()) return;
    if (current.busy) { current.again = true; return; }
    current.busy = true;
    let delay = 30000;
    try { if (await current.poll()) delay = 250; }
    catch (err) {
      if (current === monitor && [401,403].includes(err.status)) { current.identify(''); account = null; lastAuth = 0; notify(); }
      if (err.status === 404) delay = 300000;
    } finally {
      current.busy = false;
      if (current === monitor) scheduleReports(current.again ? 250 : delay);
      current.again = false;
    }
  }
  async function open(kind,id = null) {
    if (signingOut) return;
    if (signedOut()) { kind = 'chat'; id = null; }
    if (!site) { show('settings'); return; }
    if (pane === 'actions' || kind === 'reports') show('idle');
    await site.call('open',{kind,id});
  }
  async function openUploads() {
    show('uploads');
    if (site && account === undefined && queue.jobs.some(j => j.base === site.base)) {
      try { await identify(); } catch (err) { failed(err); }
    }
  }
  async function stage(result) {
    if (!result) return;
    issue = '';
    queue.stageFiles(result.files);
    await pendingSave;
    await openUploads();
    if (result.skipped.length) { issue = '仅支持文件，已跳过：'+result.skipped.join('、'); notify(); }
  }
  async function checkUpdate() {
    show('settings');
    if (!site || ['checking','choosing','downloading'].includes(update.stage)) return;
    const current = site;
    update = {stage:'checking'}; release = null; notify();
    try {
      const result = await core.checkRelease(site,target,version);
      if (current !== site) return;
      release = result.release;
      update = {stage:result.stage,latest:release?.version,target,format:release?.installer ? 'exe' : 'zip'};
    } catch (err) {
      if (current === site) update = {stage:err.status === 404 ? 'unsupported' : 'unavailable'};
    }
    notify();
  }
  async function download() {
    if (!release || !['available','failed'].includes(update.stage)) return;
    const current = site;
    update.stage = 'choosing'; notify();
    try {
      const result = await current.call('download',{release});
      if (current === site) update.stage = result ? 'saved' : 'available';
    } catch { if (current === site) update.stage = 'failed'; }
    notify();
  }
  async function signOut() {
    if (!site || signingOut || switching) return;
    signingOut = true;
    const current = site;
    try {
      queue.parkDrafts(current.base,account?.user || monitor.user || saved.lastUsers?.[current.base]);
      clearTimeout(tickTimer); clearTimeout(reportTimer); monitor.stop();
      account = null; choice = []; batches.clear(); minimized = false; show('settings');
      const confirmed = await current.call('signOut',{});
      saved.signedOutSites ||= {}; saved.signedOutSites[current.base] = true; save(); await pendingSave;
      await connect(current.base);
      issue = confirmed ? '' : '已退出本机，站点未确认退出。';
    } finally { signingOut = false; notify(); }
  }
  async function action(name,data) {
    if (signingOut && name !== 'state') return;
    switch (name) {
      case 'state': return state();
      case 'signOut': return signOut();
      case 'home': case 'chat': case 'reports': return open(name);
      case 'menu': return host.call('menu');
      case 'quit': await pendingSave; return host.call('quit');
      case 'dragStart': case 'dragMove': case 'dragEnd': return host.call(name);
      case 'language':
        if (!i18n.supports(data)) throw Error('不支持的界面语言。');
        saved.language = data; save(); await host.call('language',{language:data}); notify(); break;
      case 'server': {
        const base = core.serverAddress(data);
        if (switching || working || queue.busy) throw Error('请等当前请求完成后再切换服务。');
        const first = !site;
        if (base !== site?.base) await connect(base);
        saved.base = base; issue = ''; save(); await pendingSave;
        if (first && !queue.jobs.some(j => j.state === 'draft')) { show('idle'); await open('chat'); }
        else await openUploads();
        break;
      }
      case 'panel':
        if (data === 'minimize') { minimized = jobs().some(j => batches.has(j.batch) && core.activeStates.has(j.state)); show('idle'); }
        else if (['uploads','draft','history'].includes(data)) await openUploads();
        else if (['idle','actions','settings','bubble'].includes(data)) {
          const active = jobs().some(j => batches.has(j.batch) && core.activeStates.has(j.state));
          show(data === 'idle' && active ? 'bubble' : data);
        }
        break;
      case 'fitPicker':
        if (pane === 'choose' && Number.isFinite(data)) { pickerHeight = Math.min(640,Math.max(310,Math.ceil(data))); notify(); }
        break;
      case 'pick': return stage(await host.call('pick'));
      case 'remove': {
        const job = jobs().find(j => j.id === data);
        if (job && !core.activeStates.has(job.state)) { queue.jobs.splice(queue.jobs.indexOf(job),1); queue.commit(); }
        break;
      }
      case 'choose':
        if (signedOut()) return open('chat');
        if (!site) { show('settings'); break; }
        choice = queue.jobs.filter(j => j.state === 'draft').map(j => j.id);
        if (!choice.length) break;
        issue = ''; account = undefined; pickerHeight = 330; show('choose');
        try { await identify(); } catch (err) { failed(err); if (err.status === 401) await open('chat'); }
        break;
      case 'confirm': {
        if (pane !== 'choose' || !choice.length) break;
        const ids = choice, selected = account?.user;
        await identify();
        if (pane !== 'choose' || choice !== ids) break;
        if (!selected || account.user !== selected) throw Error('登录账号已变更，请重新选择知识库。');
        track(queue.confirm(ids,site.base,account,data?.slug || data,data?.recordName,data?.reportFiles));
        await pendingSave; choice = []; minimized = false; show('bubble'); schedule(100); break;
      }
      case 'retry': {
        const job = jobs().find(j => j.id === data);
        if (job && ['failed','rejected'].includes(job.state)) {
          job.state = job.state === 'failed' ? 'retrying' : 'queued';
          job.detail = '正在重试'; lastAuth = 0; track(job.batch); queue.commit(); show('bubble'); schedule(100);
        }
        break;
      }
      case 'checkUpdate': return checkUpdate();
      case 'downloadUpdate': return download();
      case 'cancelUpdate': return site?.call('cancelDownload',{});
      case 'revealUpdate': return site?.call('reveal',{});
      default: throw Error('未知操作。');
    }
  }
  const ready = (async () => {
    const initial = await host.call('start');
    saved = initial.profile || {}; saved.jobs ||= [];
    version = initial.version; target = initial.target;
    if (!i18n.supports(saved.language)) saved.language = 'zh-hans';
    queue = new core.Queue(saved.jobs,save,notify);
    // A new colleague on a distribution build lands on the bundled site's sign-in page; a developer's
    // ENGENIE_SERVER or an older profile keeps the dock quiet.
    const first = initial.bundled && !initial.profile;
    const base = saved.base || initial.server || (initial.profile && !Object.hasOwn(saved,'base') ? 'http://127.0.0.1:8000/' : '');
    if (!Object.hasOwn(saved,'base')) saved.base = '';
    if (base) {
      try { await connect(core.serverAddress(base)); saved.base = site.base; }
      catch (err) { issue = err.message; }
    }
    if (!site) pane = 'settings';
    else if (first) { save(); await open('chat'); }
    else if (batches.size && !signedOut()) pane = 'bubble';
    await host.call('language',{language:saved.language});
    notify();
  })();
  host.onEvent(async (name,data) => {
    try {
      await ready;
      if (name === 'command') await action(data.name,data.data);
      if (name === 'files') await stage(data);
      if (name === 'direction') { left = data.left; below = data.below; notify(); }
      if (name === 'anchor') { saved.webviewAnchor = data; save(); }
      if (signingOut || !site || data?.session !== site.session) return;
      if (name === 'uploadProgress') progress.get(data.job)?.(data.bytes);
      if (name === 'updateProgress') { update.stage = 'downloading'; update.percent = data.percent; notify(); }
      if (name === 'inboxRead') {
        const current = monitor;
        await identify();
        if (monitor === current && account?.user === current.user) { current.opened(); notify(); }
      }
      if (name === 'openReport' && monitor.user === data.user) await open('reports',data.id);
      if (name === 'siteLoaded') {
        if (data.login) { monitor.identify(''); account = null; lastAuth = 0; notify(); }
        else { await identify(true); schedule(100); }
        scheduleReports(150);
      }
    } catch (err) { failed(err); }
  });
  return {
    async command(name,data) {
      await ready;
      try { return await action(name,data); }
      catch (err) { failed(err); throw Error(detail(err.message)); }
    },
    async drop(files) { await ready; await stage(await host.call('drop',{},files)); },
    onState(fn) { listeners.add(fn); }
  };
}
if (typeof module === 'object' && module.exports) module.exports = {createWindowsCompanion};
else window.createWindowsCompanion = createWindowsCompanion;
