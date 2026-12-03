'use strict';
const fs = require('node:fs/promises');
const path = require('node:path');
const {createHash,randomUUID} = require('node:crypto');
const {Readable,Transform} = require('node:stream');
const {pipeline} = require('node:stream/promises');

const {checkRelease} = require('./companion-core.js');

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
