'use strict';
(() => {
  function serverAddress(value) {
    let url;
    try { url = new URL(value); } catch { /* Use the same localized error for all invalid addresses. */ }
    if (!url || !['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash)
      throw new Error('请输入完整的 HTTP 或 HTTPS 服务地址，可包含部署路径。');
    return url.href.replace(/\/*$/, '/');
  }

  const activeStates = new Set(['queued','uploading','processing','retrying']);
  class Queue {
    constructor(jobs, save, notify) {
      this.jobs = jobs;
      this.save = save;
      this.notify = notify;
      for (const job of jobs) if (job.state === 'uploading') job.state = 'queued';
    }
    commit() { this.save(); this.notify(); }
    parkDrafts(base,user) {
      for (let index = this.jobs.length - 1; index >= 0; index--) {
        const job = this.jobs[index];
        if (job.state !== 'draft') continue;
        if (user) Object.assign(job,{state:'parked',base,user});
        else this.jobs.splice(index,1);
      }
      this.save();
    }
    restoreDrafts(base,user) {
      const parked = this.jobs.filter(j => j.state === 'parked' && j.base === base && j.user === user);
      if (!parked.length) return;
      for (const job of parked) { job.state = 'draft'; delete job.base; delete job.user; }
      this.save();
    }
    stageFiles(files) {
      for (const file of files) {
        if (this.jobs.some(job => job.state === 'draft' && job.path === file.path)) continue;
        this.jobs.push({...file,id:crypto.randomUUID(),state:'draft'});
      }
      this.commit();
    }
    confirm(ids, base, account, slug, recordName = null, reportFiles = []) {
      const library = account?.libraries.find(item => item.slug === slug);
      if (!library) throw Error('请选择当前账号可上传的知识库。');
      const selected = new Set(ids);
      const drafts = this.jobs.filter(job => job.state === 'draft' && selected.has(job.id));
      if (!drafts.length || drafts.length !== selected.size) throw Error('待上传文件已变化，请重新选择。');
      const reports = new Set(reportFiles);
      if (reports.size && (!library.split_pdf_reports || recordName !== null ||
          drafts.filter(job => reports.has(job.id) && /\.pdf$/i.test(job.name)).length !== reports.size))
        throw Error('按报告分别登记仅适用于文档知识库中的 PDF。');
      const batch = crypto.randomUUID();
      const destination = {batch, base, user:account.user, slug, library:library.name, state:'queued', percent:0, detail:'等待上传'};
      if (recordName === null) {
        for (const job of drafts) Object.assign(job,destination,{splitReports:reports.has(job.id)});
      } else {
        if (!library.group_records || drafts.length < 2) throw Error('此知识库无法将所选文件合为一条记录。');
        const title = typeof recordName === 'string' ? recordName.trim() : '';
        if (!title || [...title].length > 200) throw Error('请输入记录名称，最多 200 个字符。');
        const members = drafts.map(({name,path,size,mtime}) => ({name,path,size,mtime}));
        for (let i=this.jobs.length-1; i>=0; i--) {
          if (selected.has(this.jobs[i].id)) this.jobs.splice(i,1);
        }
        this.jobs.push({...destination, id:batch, name:title, size:members.reduce((sum,m) => sum + m.size,0), members});
      }
      this.commit();
      return batch;
    }
    async run(server, account) {
      if (this.busy) return;
      this.busy = true;
      try {
        const jobs = this.jobs.filter(j => j.base === server.base && j.user === account.user && activeStates.has(j.state));
        const acknowledged = jobs.filter(j => j.state === 'processing' || (j.attempted && j.state === 'queued'));
        for (let offset = 0; offset < acknowledged.length; offset += 50) {
          const group = acknowledged.slice(offset, offset + 50);
          const {uploads} = await server.progress(group.map(j => j.id), account.user);
          let changed = false;
          for (const job of group) {
            if (job.state === 'retrying') continue;
            const remote = uploads[job.id];
            if (!remote && job.state !== 'processing') continue;
            const {state, percent = 0, detail} = remote || {state:'unavailable', detail:'记录已移除或无权访问。'};
            if (job.state !== state || job.detail !== detail || job.percent !== percent) {
              Object.assign(job,{state,percent,detail});
              changed = true;
            }
          }
          if (changed) this.commit();
        }
        const job = jobs.find(j => j.state === 'queued' || j.state === 'retrying');
        if (!job) return;
        const retry = job.state === 'retrying';
        if (!retry) Object.assign(job,{state:'uploading', attempted:true, percent:0, detail:'正在发送文件'});
        this.commit();
        try {
          let last = 0;
          await server.post(job, account, retry, bytes => {
            job.percent = Math.floor(100 * bytes / Math.max(job.size,1));
            if (Date.now() - last > 200) { last = Date.now(); this.notify(); }
          });
          Object.assign(job,{state:'processing', percent:0, detail:'已上传，等待入库'});
        } catch (err) {
          if (err.status >= 400 && err.status < 500 && ![401,429].includes(err.status)) {
            Object.assign(job,{state:retry ? 'failed' : 'rejected', detail:err.message});
            // A rotated CSRF token is refreshed by the caller before another attempt.
            if (err.status === 403) throw err;
          } else {
            job.state = retry ? 'retrying' : 'queued';
            throw err;
          }
        } finally { this.commit(); }
      } finally { this.busy = false; }
    }
  }

  // Each installation tracks its own position for each server and signed-in user.
  // Only counters are saved locally. Files and report titles stay on the server.
  class ReportMonitor {
    constructor(server, positions, persist, onReports, onIdentity) {
      Object.assign(this, {server, positions, persist, onReports, onIdentity});
      this.user = '';
      this.generation = 0;
    }
    identify(user) {
      if (this.user === user) return;
      const previous = this.user;
      this.user = user;
      this.generation++;
      this.onIdentity(previous);
    }
    stop() { this.identify(''); this.generation++; }
    get unseen() { return (this.user && this.positions[this.user]?.unseen) || 0; }
    opened() {
      const position = this.positions[this.user];
      if (position?.unseen) { position.unseen = 0; this.persist(); }
    }
    async poll() {
      let generation = this.generation;
      const fetchPage = () => this.server.reportUpdates(this.user, this.positions[this.user]?.cursor || 0);
      let page = await fetchPage();
      if (generation !== this.generation) return;
      if (page.identify) {
        if (!/^\d+$/.test(page.user)) return;
        this.identify(page.user);
        generation = this.generation;
        page = await fetchPage();
      }
      if (generation !== this.generation || page.identify || !this.user || page.user !== this.user ||
          !Array.isArray(page.items) || !Number.isSafeInteger(page.cursor)) return;
      const position = this.positions[this.user] || {cursor:0, unseen:0};
      if (page.cursor < position.cursor) return;
      const items = page.items.filter(item => Number.isSafeInteger(item.id) && item.id > position.cursor &&
        item.id <= page.cursor && typeof item.title === 'string');
      if (page.cursor > position.cursor) {
        this.positions[this.user] = {cursor:page.cursor, unseen:position.unseen + items.length};
        this.persist();
        if (items.length) this.onReports(items, this.user);
      }
      return page.more === true;
    }
  }

  const versionPattern = /^(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}$/;
  const targets = new Set(['darwin-arm64','win32-x64']);

  async function checkRelease(server, target, current) {
    if (!targets.has(target)) return {stage:'unpublished'};
    const {release} = await server.json('desktop/releases/latest/'+target+'/');
    if (release === null) return {stage:'unpublished'};
    if (!release || release.target !== target || !versionPattern.test(release.version) || !versionPattern.test(current) ||
        !/^[0-9a-f]{64}$/.test(release.sha256) || !Number.isSafeInteger(release.size) || release.size < 1)
      throw Error('Invalid desktop release manifest');
    const installed = current.split('.').map(Number), available = release.version.split('.').map(Number);
    const index = available.findIndex((part,i) => part !== installed[i]);
    if (index === -1) return {stage:'current'};
    if (available[index] < installed[index]) return {stage:'ahead'};
    return {stage:'available',release};
  }

  function panelSize({pane,issue,update,jobs},pickerHeight) {
    if (pane === 'idle') return [104,104];
    if (pane === 'actions') return [235,306];
    const extra = issue ? 42 : 0;
    if (pane === 'bubble') return [344,228+extra];
    if (pane === 'settings') return [400,497+extra+(update.stage === 'idle' ? 0 : 44)];
    if (pane === 'choose') return [432,pickerHeight];
    const mixed = jobs.some(j => j.state === 'draft') && jobs.some(j => j.state !== 'draft');
    return [424,Math.min(565,325+Math.max(1,jobs.length)*60+(mixed ? 48 : 0)+extra)];
  }
  const api = {Queue,activeStates,ReportMonitor,checkRelease,serverAddress,panelSize};
  if (typeof module === 'object' && module.exports) module.exports = api;
  else window.EnGenieCore = api;
})();
