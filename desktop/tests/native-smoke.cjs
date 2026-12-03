// Run after packaging the app for the current OS. Use an isolated server and account.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawn,execFileSync} = require('node:child_process');
const readline = require('node:readline');
const assert = require('node:assert/strict');
const {once} = require('node:events');
const repo = path.resolve(__dirname,'../..');
const win = process.platform === 'win32';
const python = process.env.ENGENIE_TEST_PYTHON || path.join(repo,'.venv',win ? 'Scripts/python.exe' : 'bin/python');
const driver = execFileSync(python,['-c',"import playwright; from pathlib import Path; print(Path(playwright.__file__).parent/'driver'/'package')"],{encoding:'utf8'}).trim();
const {_electron} = require(driver);

async function chooseLanguage(dock, language) {
  const english = language === 'en';
  await dock.getByRole('radio',{name:english ? 'English' : '简体中文',exact:true}).check();
  await dock.waitForFunction(lang => document.documentElement.lang === lang, english ? 'en' : 'zh-CN');
}

async function openQuickAction(dock, id) {
  await dock.locator('#menu').click();
  await dock.locator('#' + id).click();
}

async function selectLibrary(dock,type,slug) {
  await dock.locator('#type-'+type).click();
  await dock.locator('.library-tile').filter({has:dock.locator('input[value="'+slug+'"]')}).click();
}

async function dropFile(dock, file) {
  await dock.evaluate(() => {
    const input = document.createElement('input');
    input.type = 'file'; input.id = 'fixtureFile'; document.body.append(input);
  });
  await dock.locator('#fixtureFile').setInputFiles(file);
  await dock.evaluate(() => {
    const input = document.querySelector('#fixtureFile'), transfer = new DataTransfer();
    transfer.items.add(input.files[0]);
    document.querySelector('#avatar').dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:transfer}));
    input.remove();
  });
}

async function run(cfg) {
  const folder = path.join(repo,'desktop/release',require('../package.json').version,'EnGenie-' + process.platform + '-' + process.arch);
  const exe = process.env.ENGENIE_TEST_BINARY || (win ? path.join(folder,'EnGenie.exe') : path.join(folder,'EnGenie.app/Contents/MacOS/EnGenie'));
  const opts={executablePath:exe,args:[],env:{...process.env,ENGENIE_SERVER:cfg.base,ENGENIE_PROFILE:path.join(cfg.root,'client')}};
  const newProfile = {...opts.env, ENGENIE_PROFILE:path.join(cfg.root,'first-launch')};
  delete newProfile.ENGENIE_SERVER;
  let first = await _electron.launch({...opts,env:newProfile});
  try {
    const dock = await first.firstWindow();
    await dock.waitForSelector('#settings:not([hidden])');
    assert.equal(await dock.locator('#address').inputValue(),'');
    assert.ok(await dock.locator('#signIn').isDisabled());
    assert.ok(await dock.locator('#checkUpdate').isDisabled());
    await chooseLanguage(dock,'en');
    assert.equal(await dock.locator('#heading').innerText(),'Settings');
    assert.ok(await dock.getByRole('group',{name:'Language'}).isVisible());
  } finally { await first.close(); }
  first = await _electron.launch({...opts,env:newProfile});
  try {
    const dock = await first.firstWindow();
    await dock.waitForSelector('#settings:not([hidden])');
    assert.ok(await dock.getByRole('radio',{name:'English'}).isChecked());
    assert.equal(await dock.locator('#address').inputValue(),'');
    await dock.locator('#address').fill(cfg.base);
    await dock.locator('#save').click();
    await dock.waitForFunction(async () => (await window.companion.command('state')).base !== '');
    assert.equal((await dock.evaluate(() => window.companion.command('state'))).base, cfg.base);
  } finally { await first.close(); }
  first = await _electron.launch({...opts,env:newProfile});
  try {
    const dock = await first.firstWindow();
    await dock.waitForSelector('#avatar');
    const restored = await dock.evaluate(() => window.companion.command('state'));
    assert.equal(restored.base,cfg.base);
    assert.equal(restored.language,'en');
    assert.equal(restored.pane,'idle');
  } finally { await first.close(); }
  console.log('First-launch Settings saved the language offline and remembered the website after restart');
  let app=await _electron.launch(opts);
  try {
    const dock=await app.firstWindow();
    await app.evaluate(({Notification}) => {
      Notification.isSupported = () => true;
      Notification.prototype.show = function() { global.fixtureReportToast = this; };
    });
    dock.setDefaultTimeout(12000);
    await dock.waitForSelector('#avatar');
    const before=await dock.evaluate(()=>window.companion.command('state'));
    console.log('Floating avatar loaded:',before.pane);
    await dock.waitForFunction(()=>document.getElementById('genie').naturalWidth>0);
    const screenshots=process.env.ENGENIE_SCREENSHOTS;
    const capture=async (name,page=dock)=>{
      if (!screenshots) return;
      fs.mkdirSync(screenshots,{recursive:true});
      await page.evaluate(() => new Promise(resolve => {
        let size='', stable=0;
        function frame() {
          const next=innerWidth+'x'+innerHeight;
          stable=next===size ? stable+1 : 0; size=next;
          if (stable>=6) resolve(); else requestAnimationFrame(frame);
        }
        requestAnimationFrame(frame);
      }));
      await page.screenshot({path:path.join(screenshots,name+'.png'),omitBackground:true,animations:'disabled'});
    };
    await dock.waitForFunction(()=>document.querySelector('#genie').currentSrc.endsWith('idle.gif'));
    await dock.emulateMedia({reducedMotion:'reduce'});
    await dock.waitForFunction(()=>document.querySelector('#genie').currentSrc.endsWith('idle.png'));
    await dock.emulateMedia({reducedMotion:'no-preference'});
    const pixels=await app.evaluate(async({BrowserWindow})=>{
      const image=await BrowserWindow.getAllWindows()[0].webContents.capturePage();
      const data=image.toBitmap();
      let clear=0, solid=0;
      for (let i=3;i<data.length;i+=4) { if(data[i]===0) clear++; if(data[i]>200) solid++; }
      return {corner:data[3],clear:clear/(data.length/4),solid:solid/(data.length/4)};
    });
    assert.equal(pixels.corner,0);
    assert.ok(pixels.clear>.4 && pixels.solid>.08,JSON.stringify(pixels));
    await capture('idle');
    await dock.locator('#avatar').click();
    await dock.waitForSelector('#actions:not([hidden])');
    assert.equal(await dock.locator('#actions button:visible').count(),5);
    const icons=await dock.locator('#actions button use').evaluateAll(nodes=>nodes.map(node=>node.getAttribute('href')));
    assert.equal(new Set(icons).size,5);
    assert.equal(await dock.locator('#quickHome').innerText(),'打开主页');
    assert.equal(await dock.locator('#quickFiles').innerText(),'上传文件');
    assert.equal(await dock.locator('#quickSettings').innerText(),'设置');
    await capture('actions-zh');
    await dock.locator('#quickSettings').click();
    await chooseLanguage(dock,'en');
    assert.equal(await dock.locator('#heading').innerText(),'Settings');
    assert.ok(await dock.getByLabel('EnGenie website address').isVisible());
    const controlsOverlap = await dock.evaluate(() => {
      const options = document.querySelector('.language-options').getBoundingClientRect();
      const addressLabel = document.querySelector('label[for="address"]').getBoundingClientRect();
      return options.bottom + 8 > addressLabel.top;
    });
    assert.equal(controlsOverlap,false,'The language options must leave space above the website label');
    await capture('settings');
    await dock.locator('#menu').click();
    assert.equal(await dock.locator('#quickSettings').innerText(),'Settings');
    assert.equal(await dock.locator('#quickFiles').innerText(),'Upload files');
    if (screenshots) {
      await dock.locator('#actions').evaluate(el => Promise.all(el.getAnimations({subtree:true}).map(animation => animation.finished)));
      await capture('actions');
    }
    // Inspect the real menu built on right-click without waiting for an OS menu in CI.
    await app.evaluate(({Menu}) => {
      const popup = Menu.prototype.popup;
      Menu.prototype.popup = function() {
        Menu.prototype.popup = popup;
        globalThis.testMenuLabels = this.items.filter(item => item.type !== 'separator').map(item => item.label);
        globalThis.testMenuIcons = this.items.filter(item => item.type !== 'separator').map(item => item.icon?.toDataURL());
        this.items.find(item => item.label === 'Settings')?.click();
      };
    });
    await dock.locator('#avatar').click({button:'right'});
    await dock.waitForSelector('#settings:not([hidden])');
    assert.deepEqual(await app.evaluate(() => globalThis.testMenuLabels),
      ['Open home','Open chat','Upload files','Report inbox','Settings','Check for updates','Quit EnGenie']);
    assert.equal(new Set(await app.evaluate(() => globalThis.testMenuIcons)).size,7);
    await dock.locator('#address').fill('invalid address');
    await dock.locator('#save').click();
    await dock.waitForFunction(()=>document.querySelector('#notice').textContent.includes('Enter a full HTTP or HTTPS'));
    await dock.getByRole('radio',{name:'English'}).focus();
    await dock.getByRole('radio',{name:'English'}).press('ArrowLeft');
    await dock.waitForFunction(()=>document.documentElement.lang==='zh-CN');
    assert.equal(await dock.locator('#address').inputValue(),'invalid address');
    assert.match(await dock.locator('#notice').innerText(),/请输入完整的/);
    await chooseLanguage(dock,'en');
    await openQuickAction(dock,'quickFiles');
    await dock.waitForSelector('#uploads:not([hidden])');
    assert.ok(await dock.locator('#emptyUploads').isVisible());
    assert.ok(await dock.locator('#choose').isHidden());
    assert.ok(await dock.locator('#pick').isEnabled());
    await dock.locator('#close').click();
    await dock.waitForSelector('#card',{state:'hidden'});
    for(let i=1;i<=2;i++) {
      await dropFile(dock,path.join(cfg.root,'抽检材料'+i+'.csv'));
      await dock.waitForFunction(n=>document.querySelectorAll('#files .file-tile').length===n,i);
    }
    await dock.waitForFunction(()=>document.querySelector('#genie').currentSrc.endsWith('catch.gif'));
    await capture('files');
    assert.equal(await dock.locator('#heading').innerText(),'Upload files');
    assert.equal(await dock.locator('#pendingCount').innerText(),'2');
    assert.ok(await dock.locator('#progressGroup').isHidden());
    assert.equal(await dock.locator('#files .file-tile strong').first().innerText(),'抽检材料1.csv');
    console.log('Repeated native file drops retained, no request submitted');
    const chatPromise=app.waitForEvent('window');
    await dock.locator('#avatar').dblclick();
    const chat=await chatPromise;
    await chat.waitForSelector('input[name="username"]');
    await chat.waitForFunction(()=>window.FOSI18n?.language==='en');
    await chat.locator('[data-language-toggle]').first().waitFor({state:'hidden'});
    await chat.locator('input[name="username"]').fill(cfg.user);
    await openQuickAction(dock,'quickSettings');
    await chooseLanguage(dock,'zh-hans');
    await chat.waitForFunction(()=>window.FOSI18n?.language==='zh-hans');
    assert.equal(await chat.locator('input[name="username"]').inputValue(),cfg.user);
    await chat.locator('input[name="password"]').fill(cfg.pw);
    await chat.locator('button[type="submit"],input[type="submit"]').first().click();
    await chat.waitForURL('**/kb/ask/**');
    await chat.waitForSelector('#msgInput, #userInput, #input, textarea');
    assert.equal(await chat.locator('[data-language-toggle]:visible').count(),0);
    await chat.locator('#input').fill('保留草稿 · draft');
    await chooseLanguage(dock,'en');
    await chat.waitForFunction(()=>window.FOSI18n.language==='en' && document.cookie.includes('fos_language=en'));
    assert.equal(await chat.locator('#input').inputValue(),'保留草稿 · draft');
    console.log('Settings updated the open login and chat windows while preserving the draft');
    await dock.waitForFunction(() => document.querySelector('#reportCount').textContent === '1', null, {timeout:45000});
    assert.equal(await app.evaluate(() => global.fixtureReportToast.body), 'Companion delivery check');
    const inboxOpened = app.waitForEvent('window');
    await app.evaluate(() => global.fixtureReportToast.emit('click'));
    const inbox = await inboxOpened;
    await inbox.locator('h1').filter({hasText:'Companion delivery check'}).waitFor();
    const workbookPath = path.join(cfg.root,'downloaded-report.xlsx');
    await app.evaluate(({BrowserWindow},target) => {
      const report = BrowserWindow.getAllWindows().find(win => win.webContents.getURL().includes('/kb/desktop/reports/'));
      global.fixtureDownload = new Promise(resolve => {
        report.webContents.session.once('will-download', (_event, item) => {
          item.setSavePath(target);
          item.once('done', (_event, state) => resolve(state));
        });
        setTimeout(() => resolve('timeout'),12000).unref();
      });
    },workbookPath);
    await inbox.locator('a[download]').first().click();
    assert.equal(await app.evaluate(() => global.fixtureDownload),'completed');
    assert.deepEqual([...fs.readFileSync(workbookPath).subarray(0,2)],[80,75]);
    await dock.waitForFunction(() => document.querySelector('#reportCount').hidden);
    await inbox.close();
    await dock.evaluate(() => window.companion.command('panel','settings'));
    console.log('Offline delivery reached the native report notification and opened its authenticated workbook');
    const homeOpened = app.waitForEvent('window');
    await openQuickAction(dock,'quickHome');
    const home = await homeOpened;
    await home.waitForURL(cfg.base);
    assert.ok(await home.locator('#homeTitle').isVisible());
    const packageUrl = await home.locator('#desktop-app a[download]').first().getAttribute('href');
    assert.match(packageUrl,/desktop\/releases\/9\.9\.9\//);
    await home.goto(cfg.base+'kb/manage/');
    await dock.evaluate(() => window.companion.command('home'));
    await home.waitForURL(cfg.base);
    await home.close();
    await dock.evaluate(() => window.companion.command('panel','settings'));
    await dock.locator('#checkUpdate').click();
    await dock.waitForFunction(() => document.querySelector('#updateStatus').textContent.includes('9.9.9'));
    const savedPackage = path.join(cfg.root,'checked-update.zip');
    await app.evaluate(({dialog},target) => {
      const original = dialog.showSaveDialog;
      dialog.showSaveDialog = async () => { dialog.showSaveDialog = original; return {canceled:false,filePath:target}; };
    },savedPackage);
    await dock.locator('#updateAction').click();
    await dock.waitForFunction(() => document.querySelector('#updateStatus').textContent.includes('Download complete'));
    assert.deepEqual(fs.readFileSync(savedPackage),fs.readFileSync(path.join(cfg.root,'data','desktop-releases','9.9.9','EnGenie-'+process.platform+'-'+process.arch+'.zip')));
    console.log('Home reused the signed-in site window and the update checker downloaded the matching verified ZIP');
    await chat.locator('#input').fill('The short name for the west platform is Cedar Two.');
    await chat.locator('#sendBtn').click();
    await chat.locator('.msg.ai .answer').filter({hasText:'Saved to your personal memory'}).waitFor();
    await chat.locator('#input').fill('Actually, Cedar Two means the east platform, not the west platform.');
    await chat.locator('#sendBtn').click();
    await chat.locator('.msg.ai .answer').filter({hasText:'Cedar Two means the east platform'}).waitFor();
    const memoryWindow = app.waitForEvent('window');
    await chat.locator('.memory-link').click();
    const memory = await memoryWindow;
    await memory.waitForURL('**/accounts/memory/');
    assert.deepEqual(await memory.locator('.memory-text').allTextContents(), ['Cedar Two means the east platform']);
    await memory.locator('.memory-entry summary').click();
    await memory.locator('.memory-entry textarea').fill('The night shift handover is in Maple Room.');
    await memory.locator('button[value="edit"]').click();
    await memory.locator('.memory-text').filter({hasText:'Maple Room'}).waitFor();
    const markdown = await memory.locator('a[download="agent.md"]').evaluate(async link => (await fetch(link.href)).text());
    assert.match(markdown,/Maple Room/);
    assert.doesNotMatch(markdown,/west platform|east platform/);
    await memory.locator('.memory-entry summary').click();
    await memory.locator('button[value="delete"]').click();
    await memory.locator('.memory-empty').waitFor();
    await memory.close();
    await chat.locator('#input').fill('以后叫我出生');
    await chat.locator('#sendBtn').click();
    await chat.locator('.msg.ai .answer').filter({hasText:'出生'}).filter({hasText:'personal memory'}).waitFor();
    await chat.locator('#input').fill(cfg.teaching);
    await chat.locator('#sendBtn').click();
    await chat.locator('.msg.ai .answer').filter({hasText:cfg.teaching}).filter({hasText:'Saved to your personal memory'}).waitFor();
    const accountMemory = await chat.locator('.memory-link').evaluate(async link => {
      const response = await fetch(new URL('agent.md', link.href));
      if (!response.ok) throw new Error('Could not read agent.md');
      return response.text();
    });
    assert.match(accountMemory, /出生/);
    assert.ok(accountMemory.includes(cfg.teaching));
    await chat.locator('.msg.ai .answer').filter({hasText:'Understood.'}).waitFor();
    await chat.evaluate(() => window.FosAsk.newConversation());
    await chat.locator('#input').fill('Where do we keep finished shift records?');
    await chat.locator('#sendBtn').click();
    await chat.locator('.msg.ai .answer').filter({hasText:'Use the cedar binder for finished shift records.'}).waitFor();
    await chat.locator('.rag-tool-name').filter({hasText:'Search personal memory'}).waitFor({state:'attached'});
    assert.equal(await chat.locator('.msg.ai .answer').filter({hasText:'Saved to your personal memory'}).count(),0);
    console.log('A fresh desktop chat searched the same agent.md as the account memory editor');
    await openQuickAction(dock,'quickFiles');
    await dock.locator('#choose').click();
    await dock.waitForFunction(()=>document.querySelectorAll('#libraryTypes [role=tab]').length===5);
    await dock.locator('#back').click();
    assert.ok(await dock.locator('#uploads').isVisible());
    assert.equal(await dock.locator('#files li').count(),2);
    await dock.locator('#choose').click();
    await dock.waitForFunction(()=>document.querySelectorAll('#libraryTypes [role=tab]').length===5);
    assert.ok(await dock.locator('#libraryPanel').evaluate(node=>node.scrollHeight>node.clientHeight));
    await dock.locator('#type-documents').focus();
    await dock.locator('#type-documents').press('ArrowDown');
    assert.equal(await dock.locator('#type-records').getAttribute('aria-selected'),'true');
    assert.equal(await dock.locator('#libraries input[value="hidden"]').count(),0);
    assert.equal(await dock.locator('#confirm').isEnabled(),false);
    await dock.waitForFunction(()=>document.querySelector('#genie').currentSrc.endsWith('choose.gif'));
    await selectLibrary(dock,'spreadsheets','desk-sheets');
    await dock.locator('#type-gallery').click();
    assert.ok(await dock.locator('#confirm').isDisabled());
    await selectLibrary(dock,'spreadsheets','desk-sheets');
    assert.equal(await dock.locator('#confirm').isEnabled(),true);
    const chosen=dock.locator('input[name="library"]:checked');
    await openQuickAction(dock,'quickSettings');
    await chooseLanguage(dock,'zh-hans');
    await chat.waitForFunction(()=>window.FOSI18n.language==='zh-hans');
    await chooseLanguage(dock,'en');
    await openQuickAction(dock,'quickFiles');
    await dock.locator('#choose').click();
    await chosen.waitFor();
    assert.equal(await chosen.inputValue(),'desk-sheets');
    assert.equal(await dock.locator('.library-tile:has(input:checked) strong').innerText(),'桌面验收 · 表格');
    assert.equal(await dock.locator('.library-tile:has(input:checked) small').innerText(),'Personal');
    assert.equal(await dock.locator('#type-spreadsheets').getAttribute('aria-selected'),'true');
    await capture('libraries');
    // Delay status delivery so the user can add a file while the first batch is active.
    await app.evaluate(({BrowserWindow},base) => {
      const site = BrowserWindow.getAllWindows().find(w => w.webContents.getURL().startsWith(base));
      const requests = site.webContents.session.webRequest, waiting = [];
      requests.onBeforeRequest((request,reply) => {
        if (request.url.startsWith(base+'kb/desktop/progress/?')) waiting.push(reply);
        else reply({});
      });
      globalThis.resumeTestProgress = () => {
        requests.onBeforeRequest(null);
        waiting.forEach(reply => reply({}));
      };
    },cfg.base);
    await dock.locator('#confirm').click();
    await dock.waitForFunction(()=>document.querySelector('#genie').currentSrc.endsWith('cast.gif'));
    await dock.locator('#details').click();
    await dock.waitForSelector('#statuses .file-progress');
    await dropFile(dock,path.join(cfg.root,'抽检材料2.csv'));
    await dock.waitForSelector('#files .file-tile');
    assert.equal(await dock.locator('#pendingCount').innerText(),'1');
    assert.equal(await dock.locator('#progressCount').innerText(),'2');
    assert.ok(await dock.locator('#statuses li').first().locator('.file-progress').isVisible());
    await capture('uploads-active');
    await dock.locator('#files .remove').click();
    await dock.locator('#close').click();
    await dock.waitForSelector('#bubble:not([hidden])');
    await app.evaluate(() => globalThis.resumeTestProgress());
    await dock.waitForFunction(()=>document.querySelector('#bubbleText').textContent.includes('2 files indexed'),{},{timeout:90000});
    console.log('Confirmed both real transfers and indexing success:',await dock.locator('#bubbleText').innerText());
    await dock.waitForFunction(()=>document.querySelector('#genie').currentSrc.endsWith('success.gif'));
    await capture('success');
    await dock.locator('#details').click();
    await dock.waitForFunction(()=>document.activeElement.id==='progressTitle');
    assert.equal(await dock.locator('#heading').innerText(),'Upload files');
    assert.ok(await dock.locator('#pendingGroup').isHidden());
    assert.ok(await dock.locator('#pick').isVisible());
    assert.equal(await dock.locator('#statuses li').count(),2);
    await app.close();
    const profilePath = path.join(cfg.root,'client','companion.json');
    const profile = JSON.parse(fs.readFileSync(profilePath,'utf8'));
    const completed = profile.jobs.find(job => job.state === 'done');
    profile.jobs.push({...completed,id:'another-user',user:'another-user',name:'other-account.csv'},
                      {...completed,id:'another-website',base:'https://other.example/',name:'other-website.csv'});
    fs.writeFileSync(profilePath,JSON.stringify(profile));
    app=await _electron.launch(opts);
    const restored=await app.firstWindow();
    await restored.waitForSelector('#avatar');
    await restored.waitForFunction(()=>document.documentElement.lang==='en');
    assert.equal(JSON.parse(fs.readFileSync(path.join(cfg.root,'client','companion.json'),'utf8')).language,'en');
    await restored.locator('#avatar').click();
    await restored.locator('#quickFiles').click();
    await restored.waitForFunction(()=>document.querySelectorAll('#statuses li').length===2);
    assert.doesNotMatch(await restored.locator('#statuses').innerText(),/other-account|other-website/);
    console.log('Upload files restored completed transfers for the current server and account');
    const file=path.join(cfg.root,'抽检材料1.csv');
    await app.evaluate(({dialog}, selected) => {
      const open = dialog.showOpenDialog;
      dialog.showOpenDialog = async () => { dialog.showOpenDialog = open; return {canceled:false,filePaths:[selected]}; };
    },file);
    await restored.locator('#pick').click();
    await restored.waitForFunction(()=>document.querySelectorAll('#files li').length===1);
    assert.ok(await restored.locator('#pendingGroup').isVisible());
    assert.ok(await restored.locator('#progressGroup').isVisible());
    assert.equal(await restored.locator('#progressCount').innerText(),'2');
    assert.equal(await restored.locator('#pendingCount').innerText(),'1');
    await capture('uploads',restored);
    await fs.promises.rename(file,file+'.hold');
    await restored.locator('#choose').click();
    await selectLibrary(restored,'spreadsheets','desk-sheets');
    await restored.locator('#confirm').click();
    await restored.waitForFunction(()=>document.querySelector('#genie').currentSrc.endsWith('attention.gif'));
    assert.match(await restored.locator('#bubbleText').innerText(),/1 file needs attention/);
    await restored.locator('#details').click();
    await restored.waitForFunction(()=>document.querySelector('#statuses').textContent.includes('The source file was not found'));
    await openQuickAction(restored,'quickSettings');
    await chooseLanguage(restored,'zh-hans');
    await openQuickAction(restored,'quickFiles');
    await restored.waitForFunction(()=>document.querySelector('#statuses').textContent.includes('找不到原文件'));
    assert.equal(await restored.locator('#heading').innerText(),'上传文件');
    assert.equal(await restored.locator('#statuses .file-tile').count(),3);
    fs.renameSync(file+'.hold',file);
    await restored.locator('#statuses .retry').click();
    await restored.waitForFunction(()=>document.querySelector('#bubbleText').textContent.includes('1 个文件已成功入库'),{},{timeout:90000});
    await restored.locator('#details').click();
    await restored.waitForFunction(()=>document.activeElement.id==='progressTitle');
    assert.equal(await restored.locator('#statuses .retry').count(),0);
    assert.equal(await restored.locator('#statuses .file-tile').count(),3);
    console.log('The unified panel showed pending files alongside progress and retried a failed transfer');
    const sourceNames = ['application.txt','review.txt','approval.txt'];
    for (const name of sourceNames) await dropFile(restored,path.join(cfg.root,name));
    await restored.waitForFunction(() => document.querySelectorAll('#files li').length === 3);
    await restored.locator('#choose').click();
    await selectLibrary(restored,'spreadsheets','desk-sheets');
    assert.ok(await restored.locator('#recordOptions').isHidden());
    await capture('libraries-zh',restored);
    await selectLibrary(restored,'records','records');
    await restored.locator('#groupRecord').check();
    assert.ok(await restored.locator('#confirm').isDisabled());
    const recordName = 'Application 017 · 申请';
    await restored.locator('#recordName').fill(recordName);
    await capture('group-record',restored);
    await restored.locator('#confirm').click();
    await restored.waitForFunction(name => {
      const text = document.querySelector('#bubbleText').textContent;
      return text.includes('3 个文件已成功入库') && text.includes(name);
    },recordName,{timeout:90000});
    await restored.locator('#details').click();
    const entry = restored.locator('#statuses .file-tile').filter({hasText:recordName});
    assert.equal(await entry.count(),1);
    for (const name of sourceNames) assert.ok((await entry.innerText()).includes(name));
    const readerWindow = app.waitForEvent('window');
    await restored.locator('#avatar').dblclick();
    const reader = await readerWindow;
    await reader.waitForURL('**/kb/ask/**');
    const endpoint = cfg.base + 'kb/manage/records/tracker-data/';
    let row;
    const until = Date.now()+60000;
    while (!row && Date.now()<until) {
      const data = await reader.evaluate(async url => (await fetch(url)).json(),endpoint);
      assert.equal(data.ok,true,data.message);
      row = data.rows[0];
      if (!row) await new Promise(resolve => setTimeout(resolve,300));
    }
    assert.ok(row,'Grouped tracker extraction did not finish');
    const record = await reader.evaluate(async url => (await fetch(url)).json(),endpoint+'?kind=record&row='+row.row_id);
    assert.deepEqual(record.sources.map(s => s.name).sort(),sourceNames.toSorted());
    assert.equal(record.values.Evidence,'CASE-101 / REVIEW-202 / APPROVED-303');
    console.log('Three separately dropped documents produced one tracker row with all three sources and a jointly extracted field');
    const collection = path.join(cfg.root,'combined.PDF');
    fs.writeFileSync(collection,'%PDF-1.7');
    await dropFile(restored,collection);
    await dropFile(restored,__filename);
    await restored.locator('#choose').click();
    await selectLibrary(restored,'records','records');
    const report = restored.locator('#pdfReportFiles').getByRole('checkbox',{name:'combined.PDF'});
    assert.equal(await restored.locator('#pdfReportFiles input').count(),1);
    await report.check();
    await restored.locator('#groupRecord').check();
    assert.ok(await restored.locator('#pdfReportOptions').isHidden());
    await restored.locator('#groupRecord').uncheck();
    assert.ok(await report.isChecked());
    await selectLibrary(restored,'spreadsheets','desk-sheets');
    assert.ok(await restored.locator('#pdfReportOptions').isHidden());
    console.log('The desktop picker offers per-report extraction only for individual PDFs in a document library');
    await restored.evaluate(() => window.companion.command('panel','settings'));
    await restored.locator('#signOut').click();
    await restored.waitForFunction(async () => (await window.companion.command('state')).signedOut);
    assert.equal((await restored.evaluate(() => window.companion.command('state'))).jobs.length,0);
    await app.close();
    app = await _electron.launch(opts);
    const fresh = await app.firstWindow();
    await fresh.waitForFunction(async () => (await window.companion.command('state')).signedOut);
    await fresh.evaluate(() => window.companion.command('panel','settings'));
    const next = app.waitForEvent('window');
    await fresh.locator('#signIn').click();
    const login = await next;
    await login.locator('input[name=username]').fill('desk-peer');
    await login.locator('input[name=password]').fill(cfg.pw);
    await login.locator('[type=submit]').first().click();
    await fresh.waitForFunction(async () => (await window.companion.command('state')).user === 'desk-peer');
    const peer = await fresh.evaluate(() => window.companion.command('state'));
    assert.equal(peer.jobs.length,0); assert.equal(peer.unseenReports,0);
    console.log('Signed out, restarted, and switched accounts without exposing previous uploads or reports');
  } finally {await app.close();}

}
async function main() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(),'engenie-native-test-'));
  const server = spawn(python,[path.join(__dirname,'fixture.py'),root],{cwd:repo,stdio:['ignore','pipe','inherit']});
  const closed = once(server,'exit');
  try {
    const lines = readline.createInterface({input:server.stdout});
    let config;
    for await (const line of lines) {
      if (line.startsWith('{')) { config = JSON.parse(line); break; }
    }
    if (!config) throw Error('The test server did not start.');
    for (let i=0;i<60;i++) {
      try { if ((await fetch(config.base+'health/')).ok) break; } catch {}
      await new Promise(resolve=>setTimeout(resolve,200));
    }
    if (win) await require('./windows-smoke.cjs')({...config,root},driver,dropFile);
    else await run({...config,root});
  } finally {
    if (server.exitCode === null) server.kill();
    await closed;
    fs.rmSync(root,{recursive:true,force:true,maxRetries:5,retryDelay:300});
  }
}
main().catch(err=>{console.error(err);process.exitCode=1;});
