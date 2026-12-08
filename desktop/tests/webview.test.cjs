const {test} = require('node:test');
const assert = require('node:assert/strict');
const core = require('../companion-core.js');
const {createWindowsCompanion} = require('../windows/companion.js');
const i18n = require('../i18n.js');

const base = 'https://office.example/engenie/';
const user = {user:'7',username:'staff',csrf:'test',libraries:[{slug:'reports',name:'Reports',split_pdf_reports:true}]};
const pdf = {path:'C:\\Reports\\daily.pdf',name:'daily.pdf',size:80,mtime:1710000000000};

function start(profile = null,host = {}) {
  const actions = [];
  let event, stored = structuredClone(profile), release, identity = user;
  const calls = {
    onEvent(fn) { event = fn; },
    async call(method,data,files) {
      actions.push({method,data:structuredClone(data)});
      switch (method) {
        case 'start': return {profile:stored,version:'1.7.0',target:'win32-x64',...host};
        case 'save': stored = JSON.parse(data.json); break;
        case 'connect': return {session:'connected',identity:'website'};
        case 'signOut': return true;
        case 'drop': return {files,skipped:[]};
        case 'json': return data.route.startsWith('desktop/releases/') ? {release} : identity;
        case 'progress': return {uploads:{}};
        case 'reports': return {identify:true,user:identity.user};
        case 'download': return true;
      }
    }
  };
  const app = createWindowsCompanion(calls,core,i18n,{});
  return {app,actions,state:() => app.command('state'),event:(...args) => event(...args),
    profile:() => stored,update:r => release=r,account:u => identity=u};
}

test('WebView2 keeps offline language across restarts and confirms each PDF before sending', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const offline = start();
  assert.equal((await offline.state()).pane,'settings');
  await offline.app.command('language','en');
  const first = start(offline.profile());
  assert.equal((await first.state()).base,'');
  assert.equal((await first.state()).language,'en');
  await first.app.command('server',base);
  assert.ok(first.actions.some(a => a.method === 'open' && a.data.kind === 'chat'));
  await first.app.drop([pdf]);
  await first.app.drop([pdf]);
  assert.equal((await first.state()).jobs.length,1);
  assert.ok(!first.actions.some(a => a.method === 'post'));
  await first.app.command('choose');
  const [id] = (await first.state()).choice;
  await first.app.command('confirm',{slug:'reports',reportFiles:[id]});
  assert.equal(first.profile().jobs[0].splitReports,true);
  t.mock.timers.tick(100);
  await new Promise(setImmediate);
  const post = first.actions.find(a => a.method === 'post');
  assert.equal(post.data.job.id,id);
  assert.equal(post.data.job.user,'7');
  assert.equal(post.data.csrf,'test');
  assert.equal(post.data.job.splitReports,true);
  assert.equal(first.profile().jobs[0].state,'processing');
});

test('WebView2 honors stored account ownership, report cursors and prefers a verified installer', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const old = {base,language:'en',jobs:[{...pdf,id:crypto.randomUUID(),user:'another',base,slug:'reports',state:'uploading',attempted:true}],
    reportPositions:{website:{'7':{cursor:9,unseen:2}}}};
  const client = start(old);
  await client.state();
  t.mock.timers.tick(300);
  await new Promise(setImmediate);
  assert.ok(!client.actions.some(a => a.method === 'post'));
  assert.equal((await client.state()).jobs.length,0);
  assert.equal((await client.state()).unseenReports,2);
  await client.event('inboxRead',{session:'connected'});
  assert.equal(client.profile().reportPositions.website['7'].unseen,0);
  client.update({version:'1.8.0',target:'win32-x64',size:100,sha256:'a'.repeat(64),installer:{size:80,sha256:'b'.repeat(64)}});
  await client.app.command('checkUpdate');
  assert.equal((await client.state()).update.format,'exe');
  await client.app.command('downloadUpdate');
  assert.equal((await client.state()).update.stage,'saved');
  assert.equal(client.actions.find(a => a.method === 'download').data.release.installer.size,80);
});

test('WebView2 sign-out survives restart and resumes drafts only for the original account', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const client = start({base,jobs:[]});
  await client.state(); await client.app.drop([pdf]); await client.app.command('choose');
  await client.app.command('signOut');
  assert.equal((await client.state()).signedOut,true);
  const restarted = start(client.profile());
  const signedOut = await restarted.state();
  assert.equal(signedOut.signedOut,true); assert.deepEqual(signedOut.jobs,[]);
  t.mock.timers.tick(30000); await new Promise(setImmediate);
  assert.ok(!restarted.actions.some(a => ['reports','post','json'].includes(a.method)));
  restarted.account({...user,user:'8',username:'peer'});
  await restarted.app.command('chat');
  await restarted.event('siteLoaded',{session:'connected',login:false});
  const peer = await restarted.state();
  assert.equal(peer.user,'peer'); assert.equal(peer.signedOut,false); assert.deepEqual(peer.jobs,[]);
  await restarted.app.command('signOut');
  restarted.account(user);
  await restarted.app.command('chat');
  await restarted.event('siteLoaded',{session:'connected',login:false});
  assert.equal((await restarted.state()).jobs[0].name,pdf.name);
});

test('WebView2 takes a new colleague on a distribution build straight to the bundled sign-in page', async t => {
  t.mock.timers.enable({apis:['setTimeout']});
  const opened = client => client.actions.filter(a => a.method === 'open').map(a => a.data.kind);
  const fresh = start(null,{server:base,bundled:true});
  assert.equal((await fresh.state()).base,base);
  assert.deepEqual(opened(fresh),['chat']);                                    // no Settings form, no avatar hunting
  await new Promise(setImmediate);
  assert.equal(fresh.profile().base,base);                                     // the bundled site becomes the profile's own
  const again = start(fresh.profile());
  await again.state();
  assert.deepEqual(opened(again),[]);                                          // later launches open nothing on their own
  assert.equal(again.actions.find(a => a.method === 'connect').data.base,base);
  const developer = start(null,{server:base});                                 // ENGENIE_SERVER at run time is not a distribution
  assert.equal((await developer.state()).base,base);
  assert.deepEqual(opened(developer),[]);
  const upgraded = start({jobs:[]},{server:base,bundled:true});                // an older profile without an address
  assert.equal((await upgraded.state()).base,base);
  assert.deepEqual(opened(upgraded),[]);
});
