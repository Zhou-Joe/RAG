'use strict';
const fs = require('node:fs/promises');
const http = require('node:http');
const https = require('node:https');
const {randomUUID} = require('node:crypto');
const {pipeline} = require('node:stream/promises');
const {Readable} = require('node:stream');

class ServiceError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

const {serverAddress} = require('./companion-core.js');

// A distribution build can carry the team's site address so a new colleague starts at the sign-in page.
// Anything unreadable or unusable leaves the address empty and the Settings form takes over.
async function bundledServer(file) {
  try { return serverAddress(JSON.parse(await fs.readFile(file,'utf8')).base); }
  catch { return ''; }
}

function decode(status, body) {
  let data;
  try { data = JSON.parse(body); } catch {}
  if (status >= 300 && status < 400 || status === 401) throw new ServiceError(401, '请登录 EnGenie 后继续。');
  if (status === 403 && !data) throw new ServiceError(401, '登录会话需要刷新。');
  if (status === 404 && !data) throw new ServiceError(404, '这个地址没有桌面接口，请检查服务地址和服务器版本。');
  if (status < 200 || status >= 300 || !data) throw new ServiceError(status, data?.message || '服务请求失败（' + status + '）。');
  return data;
}

function verifySource(file, info, platform = process.platform) {
  // The .NET host stored Windows FILETIME in double milliseconds. Reuse its one-microsecond tolerance.
  const sameTime = info.mtimeMs === file.mtime || (platform === 'win32' && Number.isFinite(file.mtime)
    && Math.abs(info.mtimeMs - file.mtime) <= 0.001);
  if (!info.isFile() || info.size !== file.size || !sameTime)
    throw new ServiceError(422, '文件在确认后已修改，请重新拖入。');
}

async function multipartUpload(job, onBytes) {
  const boundary = 'EnGenie' + randomUUID();
  const sources = job.members || [job];
  const field = (name,value) => '--' + boundary + '\r\nContent-Disposition: form-data; name="' + name + '"\r\n\r\n' + value + '\r\n';
  let options = '';
  if (job.members) options = field('item_name', job.name) + field('file_count', sources.length);
  else if (job.splitReports) options = field('split_pdf_reports', '1');
  const fields = Buffer.from(options);
  const end = Buffer.from('--' + boundary + '--\r\n');
  const newline = Buffer.from('\r\n');
  const parts = [];
  let length = fields.length + end.length;
  for (const file of sources) {
    const info = await fs.stat(file.path).catch(() => null);
    if (!info) throw new ServiceError(422, '找不到原文件，请重新拖入。');
    verifySource(file,info);
    const name = file.name.replace(/["\r\n]/g,'_');
    const head = Buffer.from('--' + boundary + '\r\nContent-Disposition: form-data; name="file"; filename="' + name
      + '"\r\nContent-Type: application/octet-stream\r\n\r\n');
    parts.push({file,head});
    length += head.length + file.size + newline.length;
  }
  async function* body() {
    if (fields.length) yield fields;
    let sent = 0;
    for (const {file,head} of parts) {
      const handle = await fs.open(file.path,'r').catch(() => null);
      if (!handle) throw new ServiceError(422, '找不到原文件，请重新拖入。');
      try {
        verifySource(file,await handle.stat());
        yield head;
        for await (const chunk of handle.createReadStream()) {
          yield chunk; sent += chunk.length; onBytes(sent);
        }
        yield newline;
      } finally { await handle.close(); }
    }
    yield end;
  }
  return {length, type:'multipart/form-data; boundary=' + boundary, body:body()};
}

class Server {
  constructor(base, session) { this.base = serverAddress(base); this.session = session; }
  async json(path, options = {}) {
    const response = await this.session.fetch(new URL(path, this.base).href, {
      credentials: 'include', redirect: 'manual', cache: 'no-store', signal: AbortSignal.timeout(20000), ...options
    });
    return decode(response.status, await response.text());
  }
  async signOut() {
    const url = new URL('accounts/logout/',this.base);
    const [csrf] = await this.session.cookies.get({url:url.href,name:'csrftoken'});
    if (!csrf) return false;
    const options = {credentials:'include',redirect:'manual',signal:AbortSignal.timeout(5000)};
    const response = await this.session.fetch(url.href,{...options,method:'POST',
      headers:{'X-CSRFToken':csrf.value,Referer:this.base,Origin:url.origin}});
    if (response.status < 200 || response.status >= 400) return false;
    const next = response.headers.get('location');
    const door = new URL('_auth/logout',this.base).href;
    if (next && new URL(next,url).href === door) {
      const gateway = await this.session.fetch(door,options);
      return gateway.status >= 200 && gateway.status < 400;
    }
    return true;
  }
  libraries() { return this.json('kb/desktop/libraries/'); }
  reportUpdates(user, after) {
    return this.json('kb/desktop/reports/updates/?' + new URLSearchParams({user,after}));
  }
  progress(ids, user) {
    const query = new URLSearchParams(ids.map(id => ['id', id]));
    return this.json('kb/desktop/progress/?' + query, {headers: {'X-EnGenie-User': user}});
  }
  async post(job, account, retry, onBytes) {
    const action = retry ? 'retry' : job.members ? 'record' : 'upload';
    const url = new URL('kb/desktop/' + encodeURIComponent(job.slug) + '/' + action + '/' + job.id + '/', this.base);
    const cookies = await this.session.cookies.get({url: url.href});
    const headers = {
      Cookie: cookies.map(c => c.name + '=' + c.value).join('; '),
      Referer: this.base, Origin: url.origin, 'X-CSRFToken': account.csrf, 'X-EnGenie-User': job.user, Accept: 'application/json'
    };
    const upload = retry ? null : await multipartUpload(job,onBytes);
    headers['Content-Length'] = upload?.length || 0;
    if (upload) headers['Content-Type'] = upload.type;
    const transport = url.protocol === 'https:' ? https : http;
    const request = transport.request(url, {method:'POST', headers});
    request.setTimeout(120000, () => request.destroy(new Error('上传连接超时。')));
    const reply = new Promise((resolve, reject) => {
      request.on('error', reject);
      request.on('response', async response => {
        try {
          const chunks = [];
          let size = 0;
          for await (const chunk of response) {
            if ((size += chunk.length) > 1048576) throw new Error('服务器响应过大。');
            chunks.push(chunk);
          }
          resolve(decode(response.statusCode, Buffer.concat(chunks).toString('utf8')));
        } catch (error) { reject(error); }
      });
    });
    if (!upload) { request.end(); return reply; }
    const [result] = await Promise.all([reply, pipeline(Readable.from(upload.body), request)]);
    return result;
  }
}
module.exports = {Server, ServiceError, serverAddress, bundledServer, verifySource};
