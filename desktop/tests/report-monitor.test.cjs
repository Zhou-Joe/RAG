const {test} = require('node:test');
const assert = require('node:assert/strict');
const {ReportMonitor,registerWindowsNotifications} = require('../report-monitor.cjs');

test('delivers offline reports once per account across restarts and separates servers', async () => {
  const positions = {}, alerts = [];
  let user = '12';
  const reports = {12:[{id:7,title:'合同'},{id:9,title:'日报'}], 21:[{id:3,title:'检查'}]};
  const server = {async reportUpdates(expected, after) {
    if (user !== expected) return {identify:true,user};
    const items = reports[user].filter(row => row.id > after);
    return {items, user, cursor:items.at(-1)?.id || after};
  }};
  const start = (saved = positions) => new ReportMonitor(server,saved,()=>{},(items,id)=>alerts.push([id,items.length]),()=>{});
  let monitor = start();
  await monitor.poll();
  assert.equal(monitor.unseen,2);
  monitor.opened(); monitor.stop(); monitor=start();
  await monitor.poll();
  assert.equal(monitor.unseen,0);
  user='21'; await monitor.poll();
  assert.equal(monitor.unseen,1);
  user='12'; await monitor.poll();
  assert.deepEqual(alerts,[['12',2],['21',1]]);
  assert.ok(!JSON.stringify(positions).includes('合同'));
  await start({}).poll();
  assert.deepEqual(alerts.at(-1),['12',2]);
});

test('discards an in-flight account response after disconnect', async () => {
  let resolve;
  const monitor = new ReportMonitor({reportUpdates:()=>new Promise(done=>{resolve=done;})},
    {},()=>assert.fail('Unexpected save'),()=>assert.fail('Unexpected notification'),()=>{});
  const pending = monitor.poll();
  monitor.stop();
  resolve({identify:true,user:'8'});
  await pending;
  assert.equal(monitor.user,'');
});

test('Windows portable shortcut follows the executable and keeps its notification identity', t => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const root = fs.mkdtempSync(path.join(os.tmpdir(),'engenie-shortcut-'));
  t.after(() => fs.rmSync(root,{recursive:true,force:true}));
  const identity = {}, writes = [];
  const app = {getPath:()=>root,setAppUserModelId:id=>identity.appUserModelId=id,setToastActivatorCLSID:id=>identity.toastActivatorClsid=id};
  const shell = {readShortcutLink:file=>JSON.parse(fs.readFileSync(file,'utf8')),writeShortcutLink(file,operation,details) {
    assert.equal(operation,'create');
    fs.writeFileSync(file,JSON.stringify(details));
    writes.push([file,details]);
  }};
  registerWindowsNotifications(app,shell,'C:\\Tools\\EnGenie.exe');
  registerWindowsNotifications(app,shell,'C:\\Tools\\EnGenie.exe');
  assert.equal(writes.length,1);
  registerWindowsNotifications(app,shell,'D:\\Apps\\EnGenie.exe');
  assert.equal(writes.length,2);
  const [shortcut, latest] = writes[1];
  assert.equal(latest.appUserModelId,identity.appUserModelId);
  assert.equal(latest.toastActivatorClsid,identity.toastActivatorClsid);
  assert.equal(latest.target,'D:\\Apps\\EnGenie.exe');
  fs.writeFileSync(shortcut,JSON.stringify({target:latest.target})); // Plain NSIS shortcut.
  registerWindowsNotifications(app,shell,latest.target);
  assert.equal(writes.length,3);
  assert.equal(writes[2][1].appUserModelId,identity.appUserModelId);
  fs.writeFileSync(shortcut,JSON.stringify({target:'C:\\Other\\Program.exe'}));
  registerWindowsNotifications(app,shell,latest.target);
  fs.writeFileSync(shortcut,JSON.stringify({target:'custom',appUserModelId:'another.app'}));
  registerWindowsNotifications(app,shell,'D:\\Apps\\EnGenie.exe');
  assert.equal(writes.length,3);
});
