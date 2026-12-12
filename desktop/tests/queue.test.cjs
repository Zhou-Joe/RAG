const {test} = require('node:test');
const assert = require('node:assert/strict');
const {Queue} = require('../queue.cjs');
const {serverAddress,bundledServer} = require('../server.cjs');
const account = {user:'123',libraries:[{slug:'manual',name:'Manual'}]};
const base = 'http://127.0.0.1:8000/uc12/';
test('a confirmed combined PDF retains its option on restart and sends it only for that file',async t => {
  const fs = require('node:fs/promises'), path = require('node:path'), os = require('node:os');
  const {createServer} = require('node:http');
  const {Server} = require('../server.cjs');
  const root = await fs.mkdtemp(path.join(os.tmpdir(),'engenie-pdf-upload-'));
  t.after(() => fs.rm(root,{recursive:true,force:true}));
  const pdf = path.join(root,'reports.PDF'), notes = path.join(root,'notes.txt');
  await fs.writeFile(pdf,'%PDF-1.7');
  await fs.writeFile(notes,'ordinary notes');
  const {queue} = setup();
  await queue.stage([pdf,notes]);
  const ids = queue.jobs.map(job => job.id);
  const libraries = [{slug:'manual',name:'Manual',split_pdf_reports:true}];
  assert.throws(() => queue.confirm(ids,base,account,'manual',null,[ids[0]]));
  assert.throws(() => queue.confirm(ids,base,{...account,libraries},'manual',null,[ids[1]]));
  queue.confirm(ids,base,{...account,libraries},'manual',null,[ids[0]]);
  const saved = new Queue(JSON.parse(JSON.stringify(queue.jobs)),()=>{},()=>{});
  const requests = [];
  const http = createServer(async (req,res) => {
    const body = [];
    for await (const chunk of req) body.push(chunk);
    requests.push(Buffer.concat(body).toString());
    res.end('{}');
  });
  await new Promise(resolve => http.listen(0,'127.0.0.1',resolve));
  t.after(() => new Promise(resolve => http.close(resolve)));
  const service = new Server('http://127.0.0.1:'+http.address().port,{cookies:{get:async()=>[]}});
  for (const job of saved.jobs) await service.post(job,{csrf:'test'},false,()=>{});
  assert.match(requests[0],/name="split_pdf_reports"\r\n\r\n1\r\n/);
  assert.doesNotMatch(requests[1],/name="split_pdf_reports"/);
});
test('desktop drops keep PowerPoint files intact without offering PDF report splitting', () => {
  const {queue} = setup();
  const decks = ['Training.PPT', 'Q2.summary.pptx'].map(name => ({name, path: '/' + name, size: 128, mtime: 1}));
  queue.stageFiles(decks);
  const ids = queue.jobs.map(job => job.id);
  const accountWithPdf = {...account, libraries: [{...account.libraries[0], split_pdf_reports: true}]};
  for (const id of ids) assert.throws(() => queue.confirm(ids, base, accountWithPdf, 'manual', null, [id]), /PDF/);
  queue.confirm(ids, base, accountWithPdf, 'manual');
  assert.deepEqual(queue.jobs.map(job => job.name), decks.map(deck => deck.name));
  assert.ok(queue.jobs.every(job => job.state === 'queued' && !job.splitReports));
});
function setup() {
  const queue = new Queue([],()=>{},()=>{});
  const remote = {base, progress:async () => ({uploads:{}}), post:async () => {}};
  return {queue,remote};
}
test('multiple drops accumulate, deduplicate and only confirmed files can leave the device',async () => {
  const {queue,remote}=setup();
  await queue.stage([__filename,__filename]);
  await queue.stage([require.resolve('../server.cjs')]);
  const [first,second]=queue.jobs;
  assert.equal(queue.jobs.length,2);
  let uploads=0;
  remote.post=async job => {uploads++; assert.equal(job.id,first.id);};
  await queue.run(remote,account);
  assert.equal(uploads,0);
  queue.confirm([first.id],base,account,'manual');
  await queue.run(remote,{user:'other'});
  assert.equal(uploads,0);
  await queue.run(remote,account);
  assert.equal(uploads,1); assert.equal(first.state,'processing'); assert.equal(second.state,'draft');
  remote.progress=async () => ({uploads:{[first.id]:{state:'done',percent:100,detail:'已入库'}}});
  await queue.run(remote,account); assert.equal(first.state,'done'); assert.equal(uploads,1);
});
test('lost acknowledgement and restart recover using the same server receipt',async () => {
  const {queue,remote}=setup();
  await queue.stage([__filename]); const job=queue.jobs[0]; queue.confirm([job.id],base,account,'manual');
  let calls=0; remote.post=async () => {calls++; throw Error('offline');};
  await assert.rejects(queue.run(remote,account));
  job.state='uploading';
  const resumed=new Queue(JSON.parse(JSON.stringify(queue.jobs)),()=>{},()=>{});
  remote.progress=async () => ({uploads:{[job.id]:{state:'processing',percent:75,detail:'向量化中'}}});
  await resumed.run(remote,account); assert.equal(resumed.jobs[0].state,'processing'); assert.equal(calls,1);
});
test('base paths are retained and credentials or executable URL schemes are rejected',() => {
  assert.equal(serverAddress('https://example.test/uc12'), 'https://example.test/uc12/');
  for (const url of ['file:///a','https://user:secret@example.test/','javascript:alert(1)']) assert.throws(()=>serverAddress(url));
});
test('a bundled site address is normalised and anything unusable falls back to Settings',async t => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(),'engenie-defaults-'));
  t.after(() => fs.rmSync(dir,{recursive:true,force:true}));
  const file = path.join(dir,'defaults.json');
  assert.equal(await bundledServer(path.join(dir,'missing.json')),'');
  for (const value of ['{','{"base":""}','[]','{"base":"javascript:alert(1)}}','{"base":"https://user:secret@example.test/"}']) {
    await fs.promises.writeFile(file,value); assert.equal(await bundledServer(file),'',value);
  }
  await fs.promises.writeFile(file,'{"base":"http://10.0.0.5:8080/uc12"}');
  assert.equal(await bundledServer(file),'http://10.0.0.5:8080/uc12/');
});

test('grouped sources use one durable receipt across a lost acknowledgement',async () => {
  const {queue,remote} = setup();
  const tracker = {user:'123',libraries:[{slug:'records',name:'Records',group_records:true}]};
  await queue.stage([__filename,require.resolve('../server.cjs')]);
  const ids = queue.jobs.map(j => j.id);
  assert.throws(() => queue.confirm(ids,base,tracker,'records',' '));
  assert.throws(() => queue.confirm(ids,base,account,'manual','Case 17'));
  assert.deepEqual(queue.jobs.map(j => j.state),['draft','draft']);
  const batch = queue.confirm(ids,base,tracker,'records',' Case 17 ');
  const [record] = queue.jobs;
  assert.equal(queue.jobs.length,1);
  assert.equal(record.batch,batch);
  assert.equal(record.name,'Case 17');
  assert.deepEqual(record.members.map(f => f.name),['queue.test.cjs','server.cjs']);
  let sent = 0;
  remote.post = async job => {assert.equal(job.id,record.id); sent++; throw Error('offline');};
  await assert.rejects(queue.run(remote,tracker));
  const restored = new Queue(JSON.parse(JSON.stringify(queue.jobs)),()=>{},()=>{});
  remote.progress = async keys => {
    assert.deepEqual(keys,[record.id]);
    return {uploads:{[record.id]:{state:'done',percent:100,detail:'已入库'}}};
  };
  await restored.run(remote,tracker);
  assert.equal(restored.jobs[0].state,'done');
  assert.equal(sent,1);
});
