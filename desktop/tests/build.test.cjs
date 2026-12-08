const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');

test('a distribution build carries the team site as defaults.json next to the app', async () => {
  const {writeBundledServer} = await import('../build-windows.mjs');
  const out = await fs.mkdtemp(path.join(os.tmpdir(),'engenie-build-'));
  const previous = process.env.ENGENIE_SERVER;
  try {
    delete process.env.ENGENIE_SERVER;
    await writeBundledServer(out);
    await assert.rejects(fs.access(path.join(out,'defaults.json')));  // a plain build asks for the address
    process.env.ENGENIE_SERVER = 'http://office.example:8080/uc12';
    await writeBundledServer(out);
    const bundled = path.join(out,'defaults.json');
    assert.deepEqual(JSON.parse(await fs.readFile(bundled,'utf8')),{base:'http://office.example:8080/uc12/'});
    assert.match(await fs.readFile(bundled,'utf8'),/^\{"base":"[^"]+"\}$/);  // no line breaks: both hosts read it as-is
    process.env.ENGENIE_SERVER = 'office.example';
    await assert.rejects(writeBundledServer(out),/完整的 HTTP/);           // a mistyped site fails the build, not the first launch
  } finally {
    if (previous === undefined) delete process.env.ENGENIE_SERVER; else process.env.ENGENIE_SERVER = previous;
    await fs.rm(out,{recursive:true,force:true});
  }
});
