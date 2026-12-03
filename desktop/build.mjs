import {packager} from '@electron/packager';
import {copyFile, cp, mkdir, mkdtemp, readFile, rename, rm, stat, writeFile} from 'node:fs/promises';
import {createReadStream} from 'node:fs';
import {createHash} from 'node:crypto';
import {execFileSync} from 'node:child_process';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

import {buildWindowsHost, windowsInstaller, wrapInstaller} from './build-windows.mjs';

const root = path.dirname(fileURLToPath(import.meta.url));
const signed = process.argv.includes('--signed');
const targets = process.argv.slice(2).filter(arg => arg !== '--signed');
if (!targets.length) targets.push(process.platform === 'darwin' ? 'darwin-arm64' : process.platform + '-x64');
const meta = JSON.parse(await readFile(path.join(root,'package.json'),'utf8'));

async function fingerprint(file) {
  const hash = createHash('sha256');
  for await (const bytes of createReadStream(file)) hash.update(bytes);
  return {size:(await stat(file)).size,sha256:hash.digest('hex')};
}
for (const target of targets) {
  if (!['darwin-arm64','win32-x64'].includes(target)) throw Error('Unsupported target: ' + target);
  if (!signed) continue;
  if (target.startsWith('darwin') && (process.platform !== 'darwin' ||
      !process.env.ENGENIE_MAC_IDENTITY || !process.env.ENGENIE_NOTARY_PROFILE))
    throw Error('Signed macOS builds require macOS, ENGENIE_MAC_IDENTITY and ENGENIE_NOTARY_PROFILE.');
  if (target.startsWith('win32') && (process.platform !== 'win32' ||
      !/^[0-9a-f]{40}$/i.test(process.env.ENGENIE_WINDOWS_CERT_SHA1 || '')))
    throw Error('Signed Windows builds require Windows and ENGENIE_WINDOWS_CERT_SHA1.');
}
const stage = await mkdtemp(path.join(tmpdir(),'engenie-desktop-build-'));
const out = path.resolve(process.env.ENGENIE_RELEASE_DIR || path.join(root, signed ? 'release/signed' : 'release', meta.version));
await mkdir(out,{recursive:true});
const publishing = await mkdtemp(path.join(out,'.publishing-'));
try {
  if (targets.some(target => target.startsWith('darwin'))) {
    for (const f of ['companion-core.js','main.cjs','preload.cjs','site-language.cjs','i18n.js','queue.cjs','server.cjs','report-monitor.cjs','updates.cjs','dock.html','dock.js','dock.css'])
      await copyFile(path.join(root,f), path.join(stage,f));
    await mkdir(path.join(stage,'i18n'));
    for (const file of ['kb.json','system.json'])
      await copyFile(path.join(root,'../static/i18n',file),path.join(stage,'i18n',file));
    await mkdir(path.join(stage,'assets'));
    await copyFile(path.join(root,'assets','menu-icons.png'),path.join(stage,'assets','menu-icons.png'));
    await cp(path.join(root,'assets/motions'),path.join(stage,'assets/motions'),{recursive:true});
    await writeFile(path.join(stage,'package.json'),JSON.stringify({name:meta.name,productName:meta.productName,version:meta.version,main:meta.main}));
  }
  let installer;
  for (const target of targets) {
    const [platform,arch] = target.split('-');
    const basename = 'EnGenie-' + target;
    const archive = path.join(publishing,basename + '.zip');
    if (platform === 'darwin') {
      const [folder] = await packager({dir:stage,out,platform,arch,name:'EnGenie',appBundleId:'com.engenie.companion',
        appVersion:meta.version,electronVersion:meta.devDependencies.electron,electronZipDir:process.env.ELECTRON_ZIP_DIR,
        icon:path.join(root,'assets/companion'),asar:true,overwrite:true,prune:false});
      const bundle = path.join(folder,'EnGenie.app');
      for (const notice of ['LICENSE','LICENSES.chromium.html'])
        await copyFile(path.join(folder,notice),path.join(bundle,'Contents','Resources',notice));
      if (signed) {
        const {sign} = await import('@electron/osx-sign');
        await sign({app:bundle,identity:process.env.ENGENIE_MAC_IDENTITY,platform:'darwin',type:'distribution'});
        const {notarize} = await import('@electron/notarize');
        await notarize({appPath:bundle,keychainProfile:process.env.ENGENIE_NOTARY_PROFILE});
        execFileSync('xcrun',['stapler','validate',bundle]);
      } else {
        execFileSync('codesign',['--force','--deep','--sign','-',bundle]);
      }
      execFileSync('codesign',['--verify','--deep','--strict',bundle]);
      execFileSync('ditto',['-c','-k','--keepParent',bundle,archive]);
    } else {
      if (!installer) {
        const folder = path.join(publishing,'windows-host');
        await buildWindowsHost(folder,meta.version);
        installer = await windowsInstaller(folder,publishing,meta.version,signed);
      }
      wrapInstaller(installer,archive);
    }
    const manifest = {version:meta.version,target,...await fingerprint(archive)};
    if (platform === 'win32') {
      const direct = path.join(publishing,basename+'.exe');
      await copyFile(installer,direct);
      manifest.installer = await fingerprint(direct);
      await rename(direct,path.join(out,basename+'.exe'));
      console.log(path.join(out,basename+'.exe'));
    }
    const metadata = path.join(publishing,basename + '.json');
    await writeFile(metadata,JSON.stringify(manifest)+'\n');
    await rename(archive,path.join(out,basename + '.zip'));
    await rename(metadata,path.join(out,basename + '.json'));
    console.log(path.join(out,basename + '.zip'));
  }
} finally {
  await rm(publishing,{recursive:true,force:true});
  await rm(stage,{recursive:true,force:true});
}
