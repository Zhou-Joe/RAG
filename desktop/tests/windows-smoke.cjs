// Run the installed WPF/WebView2 binary against the same disposable Django fixture as the Mac test.
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const {spawn,execFileSync} = require('node:child_process');
const {once} = require('node:events');
const {createHash} = require('node:crypto');
const delay = ms => new Promise(resolve => setTimeout(resolve,ms));

async function attach(chromium,profile,name,child) {
  const parent = path.join(profile,'WebView2',name);
  const timeout = Date.now()+45000;
  while (Date.now()<timeout && child.exitCode === null) {
    for (const folder of [parent,path.join(parent,'EBWebView')]) {
      try {
        const port = (await fs.readFile(path.join(folder,'DevToolsActivePort'),'utf8')).split(/\r?\n/)[0];
        return await chromium.connectOverCDP('http://127.0.0.1:'+port,{timeout:500});
      } catch {}
    }
    await delay(150);
  }
  throw Error('Could not attach to the Windows WebView2 test process ('+name+').');
}
async function pageWith(browser,predicate) {
  const timeout = Date.now()+30000;
  while (Date.now()<timeout) {
    const page = browser.contexts().flatMap(c => c.pages()).find(p => predicate(p.url()));
    if (page) return page;
    await delay(150);
  }
  throw Error('Expected WebView2 page did not appear.');
}
module.exports = async function windowsSmoke(cfg,driver,dropFile) {
  const {chromium} = require(driver);
  const desktop = path.resolve(__dirname,'..'), profile = path.join(cfg.root,'client');
  let binary = process.env.ENGENIE_TEST_BINARY;
  if (!binary) {
    const folder = path.join(desktop,'windows','bin','test');
    await (await import('../build-windows.mjs')).buildWindowsHost(folder,require('../package.json').version);
    binary = path.join(folder,'EnGenie.exe');
  }
  execFileSync(binary,['--check-runtime']);
  // Each isolated profile chooses its own loopback debugging port. Production launches have no debugging switch.
  const env = {...process.env, ENGENIE_PROFILE:profile, ENGENIE_SERVER:cfg.base,
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS:'--remote-debugging-port=0'};
  const siteId = 'site-'+createHash('sha256').update(cfg.base).digest('hex').slice(0,32);
  let child, stopped, dock, browsers = [];
  async function launch() {
    child = spawn(binary,[],{env,stdio:'inherit'}); stopped = once(child,'exit');
    const local = await attach(chromium,profile,'dock',child); browsers.push(local);
    dock = await pageWith(local,url => url === 'https://dock.engenie.invalid/dock.html');
    await dock.waitForFunction(async () => !!(await window.companion?.command('state'))?.base);
  }
  async function close() {
    if (child && child.exitCode === null) {
      try { if (dock) await dock.evaluate(() => window.companion.command('quit')); } catch {}
      const timeout = setTimeout(() => { if (child.exitCode === null) child.kill(); },6000);
      try { await stopped; } finally { clearTimeout(timeout); }
    }
    for (const browser of browsers) await browser.close().catch(() => {});
    browsers = []; dock = null;
  }
  try {
    await launch();
    await dropFile(dock,path.join(cfg.root,'抽检材料1.csv'));
    await dock.waitForFunction(() => document.querySelectorAll('#files .file-tile').length === 1);
    await close(); await launch();
    await dropFile(dock,path.join(cfg.root,'抽检材料2.csv'));
    await dock.waitForFunction(() => document.querySelectorAll('#files .file-tile').length === 2);
    await dock.locator('#avatar').dblclick();
    const remote = await attach(chromium,profile,siteId,child); browsers.push(remote);
    const chat = await pageWith(remote,url => url.includes('/accounts/login'));
    assert.equal(await chat.evaluate(() => typeof window.companion),'undefined');
    await chat.locator('input[name=username]').fill(cfg.user); await chat.locator('input[name=password]').fill(cfg.pw);
    await chat.locator('[type=submit]').first().click(); await chat.waitForURL('**/kb/ask/**');
    await dock.locator('#choose').click();
    await dock.locator('#type-spreadsheets').click();
    await dock.locator('.library-tile').filter({has:dock.locator('input[value="desk-sheets"]')}).click();
    await dock.locator('#confirm').click();
    await dock.waitForFunction(async () => {
      const state = await window.companion.command('state');
      return state.jobs.length === 2 && state.jobs.every(row => row.state === 'done');
    },null,{timeout:120000});
    await dock.waitForFunction(async () => (await window.companion.command('state')).unseenReports === 1,null,{timeout:45000});
    await dock.evaluate(() => window.companion.command('reports'));
    const inbox = await pageWith(remote,url => url.includes('/kb/desktop/reports/'));
    await inbox.getByText('Companion delivery check').first().waitFor();
    const file = inbox.locator('a[href*="/files/"], a[download], a[href*="/download/"]').first();
    const url = await file.getAttribute('href');
    assert.ok(await inbox.evaluate(async href => (await fetch(href)).ok,url));
    await dock.evaluate(() => window.companion.command('home'));
    await pageWith(remote,url => url === cfg.base);
    await dock.evaluate(() => window.companion.command('checkUpdate'));
    const status = await dock.evaluate(() => window.companion.command('state'));
    assert.equal(status.update.format,'exe'); assert.equal(status.update.stage,'available');
    await dock.locator('#signOut').click();
    await dock.waitForFunction(async () => (await window.companion.command('state')).signedOut);
    await close(); await launch();
    const signedOut = await dock.evaluate(() => window.companion.command('state'));
    assert.equal(signedOut.signedOut,true); assert.equal(signedOut.jobs.length,0);
    await dock.evaluate(() => window.companion.command('chat'));
    const newRemote = await attach(chromium,profile,siteId,child); browsers.push(newRemote);
    const login = await pageWith(newRemote,url => url.includes('/accounts/login'));
    await login.locator('input[name=username]').fill('desk-peer');
    await login.locator('input[name=password]').fill(cfg.pw);
    await login.locator('[type=submit]').first().click();
    await dock.waitForFunction(async () => (await window.companion.command('state')).user === 'desk-peer');
    const peer = await dock.evaluate(() => window.companion.command('state'));
    assert.equal(peer.jobs.length,0); assert.equal(peer.unseenReports,0);
    console.log('Windows WebView2 verified sign-in, two real file drops across restart, uploads, report delivery, home and the installer update manifest');
  } finally { await close(); }
};
