'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const {createHash,randomUUID} = require('node:crypto');
const {Readable,Transform} = require('node:stream');
const {pipeline} = require('node:stream/promises');

const core = require('./companion-core.js');

function updatePackage(release) {
  const exe = release.target === 'win32-x64' && release.installer != null;
  const {size,sha256} = exe ? release.installer : release;
  if (!Number.isSafeInteger(size) || size <= 0 || typeof sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(sha256))
    throw Error('Invalid desktop package metadata');
  return {size,sha256,extension:exe ? 'exe' : 'zip',endpoint:exe ? 'installer' : 'download',
    mime:exe ? 'application/octet-stream' : 'application/zip'};
}
async function checkRelease(server,target,current) {
  const result = await core.checkRelease(server,target,current);
  if (result.release) updatePackage(result.release);
  return result;
}

async function downloadRelease(server, release, destination, signal, progress) {
  const pkg = updatePackage(release);
  const route = 'desktop/releases/'+release.version+'/'+release.target+'/'+pkg.endpoint+'/';
  const response = await server.session.fetch(new URL(route,server.base).href, {
    credentials:'include',redirect:'error',cache:'no-store',signal
  });
  if (!response.ok || !response.body || response.headers.get('content-type')?.split(';')[0] !== pkg.mime)
    throw Error('Package unavailable');
  const temp = path.join(path.dirname(destination),'.engenie-'+randomUUID()+'.partial');
  const file = await fs.open(temp,'wx',0o600);
  let bytes = 0, percent = -1;
  const hash = createHash('sha256');
  try {
    const verify = new Transform({transform(chunk,encoding,done) {
      bytes += chunk.length;
      if (bytes > pkg.size) { done(Error('Unexpected package size')); return; }
      hash.update(chunk);
      const next = Math.floor(bytes / pkg.size * 100);
      if (next !== percent) { percent = next; progress(next); }
      done(null,chunk);
    }});
    await pipeline(Readable.fromWeb(response.body),verify,file.createWriteStream(),{signal});
    if (bytes !== pkg.size || hash.digest('hex') !== pkg.sha256) throw Error('Package integrity mismatch');
    signal.throwIfAborted();
    await fs.rename(temp,destination);
  } finally {
    await file.close();
    await fs.rm(temp,{force:true});
  }
}

module.exports = {checkRelease,downloadRelease,updatePackage};
