const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const {windowsProfileDirectory,cookiePartition} = require('../profile.cjs');
const {verifySource} = require('../server.cjs');

test('keeps the Windows profile used by the previous desktop host without copying browser credentials', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(),'engenie-profile-'));
  t.after(() => fs.rmSync(root,{recursive:true,force:true}));
  const primary = path.join(root,'EnGenie'), legacy = path.join(root,'engenie-desktop');
  assert.equal(windowsProfileDirectory(root),primary);
  for (const dir of [primary,legacy]) fs.mkdirSync(dir);
  fs.writeFileSync(path.join(legacy,'companion.json'),'{}');
  assert.equal(windowsProfileDirectory(root),legacy);
  fs.writeFileSync(path.join(primary,'companion.json'),'{}');
  assert.equal(windowsProfileDirectory(root),primary);
  assert.notEqual(cookiePartition('win32','site'), 'persist:engenie-site');
  assert.notEqual(cookiePartition('win32','another'), cookiePartition('win32','site'));
  assert.equal(cookiePartition('darwin','site'), 'persist:engenie-site');
});

test('an unchanged Windows upload can resume with the FILETIME saved by the .NET host', () => {
  const seconds = 1796500000, ticks = 3;
  const file = {size:80,mtime:Number(BigInt(seconds)*10000000n+BigInt(ticks))/10000};
  const info = {size:80,mtimeMs:seconds*1000+ticks/10000,isFile:()=>true};
  assert.notEqual(info.mtimeMs,file.mtime);
  assert.doesNotThrow(()=>verifySource(file,info,'win32'));
  assert.throws(()=>verifySource(file,info,'darwin'));
  assert.throws(()=>verifySource(file,{...info,mtimeMs:info.mtimeMs+1},'win32'));
  assert.throws(()=>verifySource(file,{...info,size:81},'win32'));
  assert.throws(()=>verifySource({...file,mtime:undefined},info,'win32'));
});
