const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises'), path = require('node:path'), os = require('node:os');
const {createHash} = require('node:crypto');
const {checkRelease,downloadRelease,updatePackage} = require('../updates.cjs');
const data = Buffer.from('portable zip fixture');
const target = 'win32-x64';
const release = {version:'1.10.2',target,size:data.length,sha256:createHash('sha256').update(data).digest('hex')};

test('compares each numeric component on the current platform and handles missing releases', async () => {
  const server = {async json(route) {assert.equal(route,'desktop/releases/latest/'+target+'/'); return {release};}};
  assert.equal((await checkRelease(server,target,'1.9.0')).stage,'available');
  assert.equal((await checkRelease(server,target,'1.10.2')).stage,'current');
  assert.equal((await checkRelease(server,target,'2.0.0')).stage,'ahead');
  assert.equal((await checkRelease({json:async()=>({release:null})},target,'1.0.0')).stage,'unpublished');
  assert.equal((await checkRelease(server,'unknown','1.0.0')).stage,'unpublished');
  for (const invalid of [{...release,target:'other'},{...release,version:'../other'},{...release,sha256:'bad'},{}])
    await assert.rejects(checkRelease({json:async()=>({release:invalid})},target,'1.0.0'));
});

test('saves a verified package from the configured mount and leaves previous downloads intact on failure', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(),'engenie-update-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const file = path.join(root,'chosen.zip'), percent = [];
  let received = data;
  const server = {base:'https://fixture.test/mounted/',session:{fetch:async (url,options)=>{
    assert.equal(url,'https://fixture.test/mounted/desktop/releases/1.10.2/win32-x64/download/');
    assert.equal(options.redirect,'error');
    return new Response(received,{headers:{'Content-Type':'application/zip'}});
  }}};
  const save = () => downloadRelease(server,{...release,url:'https://unrelated.test/'},file,new AbortController().signal,n=>percent.push(n));
  await save();
  assert.equal(percent.at(-1),100);
  assert.deepEqual(await fs.readFile(file),data);
  for (received of [Buffer.alloc(data.length),data.subarray(1),Buffer.concat([data,data])]) {
    await assert.rejects(save());
    assert.deepEqual(await fs.readFile(file),data);
    assert.deepEqual(await fs.readdir(root),['chosen.zip']);
  }
});

test('Windows prefers the local installer route, verifies the EXE and still accepts ZIP-only releases', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(),'engenie-exe-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const binary = Buffer.from('MZ installer fixture');
  const installer = {size:binary.length,sha256:createHash('sha256').update(binary).digest('hex'),url:'https://unrelated.test/'};
  const selected = {...release,installer}, file = path.join(root,'update.exe');
  let mime = 'application/octet-stream', bytes = binary;
  const server = {base:'https://fixture.test/mounted/',session:{fetch:async (url,options) => {
    assert.equal(url,'https://fixture.test/mounted/desktop/releases/1.10.2/win32-x64/installer/');
    assert.equal(options.redirect,'error');
    return new Response(bytes,{headers:{'Content-Type':mime}});
  }}};
  const save = () => downloadRelease(server,selected,file,new AbortController().signal,()=>{});
  assert.equal(updatePackage(selected).extension,'exe');
  assert.equal(updatePackage(release).extension,'zip');
  assert.equal(updatePackage({...selected,target:'darwin-arm64'}).extension,'zip');
  await save();
  mime = 'application/zip';
  await assert.rejects(save(),/unavailable/);
  mime = 'application/octet-stream'; bytes = Buffer.alloc(binary.length);
  await assert.rejects(save(),/integrity/);
  assert.deepEqual(await fs.readFile(file),binary);
  assert.deepEqual(await fs.readdir(root),['update.exe']);
  for (const invalid of [{size:-1,sha256:installer.sha256},{size:1,sha256:'invalid'}])
    await assert.rejects(checkRelease({json:async()=>({release:{...release,installer:invalid}})},target,'1.0.0'));
});
