'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const {createHash,randomUUID} = require('node:crypto');
const {Readable,Transform} = require('node:stream');
const {pipeline} = require('node:stream/promises');

const versionPattern = /^(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}$/;
const targets = new Set(['darwin-arm64','darwin-x64','win32-x64','win32-arm64']);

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

async function downloadRelease(server, release, destination, signal, progress) {
  const route = 'desktop/releases/'+release.version+'/'+release.target+'/download/';
  const response = await server.session.fetch(new URL(route,server.base).href, {
    credentials:'include',redirect:'error',cache:'no-store',signal
  });
  if (!response.ok || !response.body || response.headers.get('content-type')?.split(';')[0] !== 'application/zip')
    throw Error('Package unavailable');
  const temp = path.join(path.dirname(destination),'.engenie-'+randomUUID()+'.partial');
  const file = await fs.open(temp,'wx',0o600);
  let bytes = 0, percent = -1;
  const hash = createHash('sha256');
  try {
    const verify = new Transform({transform(chunk,encoding,done) {
      bytes += chunk.length;
      if (bytes > release.size) { done(Error('Unexpected package size')); return; }
      hash.update(chunk);
      const next = Math.floor(bytes / release.size * 100);
      if (next !== percent) { percent = next; progress(next); }
      done(null,chunk);
    }});
    await pipeline(Readable.fromWeb(response.body),verify,file.createWriteStream(),{signal});
    if (bytes !== release.size || hash.digest('hex') !== release.sha256) throw Error('Package integrity mismatch');
    signal.throwIfAborted();
    await fs.rename(temp,destination);
  } finally {
    await file.close();
    await fs.rm(temp,{force:true});
  }
}

module.exports = {checkRelease,downloadRelease};
