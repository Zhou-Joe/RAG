'use strict';
const {stat} = require('node:fs/promises');
const path = require('node:path');
const {randomUUID} = require('node:crypto');

const activeStates = new Set(['queued','uploading','processing','retrying']);
class Queue {
  constructor(jobs, save, notify) {
    this.jobs = jobs;
    this.save = save;
    this.notify = notify;
    for (const job of jobs) if (job.state === 'uploading') job.state = 'queued';
  }
  commit() { this.save(); this.notify(); }
  async stage(paths) {
    const skipped = [];
    for (const name of paths) {
      const info = await stat(name).catch(() => null);
      if (!info?.isFile()) { skipped.push(path.basename(name)); continue; }
      if (this.jobs.some(j => j.state === 'draft' && j.path === name)) continue;
      this.jobs.push({id: randomUUID(), path:name, name:path.basename(name), size:info.size, mtime:info.mtimeMs, state:'draft'});
    }
    this.commit();
    return skipped;
  }
  confirm(ids, base, account, slug, recordName = null) {
    const library = account?.libraries.find(item => item.slug === slug);
    if (!library) throw Error('请选择当前账号可上传的知识库。');
    const selected = new Set(ids);
    const drafts = this.jobs.filter(job => job.state === 'draft' && selected.has(job.id));
    if (!drafts.length || drafts.length !== selected.size) throw Error('待上传文件已变化，请重新选择。');
    const batch = randomUUID();
    const destination = {batch, base, user:account.user, slug, library:library.name, state:'queued', percent:0, detail:'等待上传'};
    if (recordName === null) {
      for (const job of drafts) Object.assign(job,destination);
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
module.exports = {Queue, activeStates};
