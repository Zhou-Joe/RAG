import {copyFile, cp, mkdir, readFile, readdir, writeFile} from 'node:fs/promises';
import {existsSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import path from 'node:path';
import {homedir} from 'node:os';
import {fileURLToPath} from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const scripts = ['companion-core.js','site-messages.js','companion.js','bridge.js'];

export async function prepareWindowsUi(out) {
  await mkdir(path.join(out,'assets'),{recursive:true});
  const html = await readFile(path.join(root,'dock.html'),'utf8');
  await writeFile(path.join(out,'dock.html'),html.replace('<!-- Windows host scripts -->',
    scripts.map(name => '<script src="'+name+'" defer></script>').join('\n  ')));
  for (const file of ['dock.js','dock.css','i18n.js','companion-core.js','assets/menu-icons.png'])
    await copyFile(path.join(root,file),path.join(out,file));
  for (const name of ['companion.js','bridge.js']) await copyFile(path.join(root,'windows',name),path.join(out,name));
  const messages = {};
  for (const name of ['kb.json','system.json']) Object.assign(messages,JSON.parse(await readFile(path.join(root,'../static/i18n',name),'utf8')).messages);
  await writeFile(path.join(out,'site-messages.js'),'window.EnGenieSiteMessages='+JSON.stringify(messages)+';\n');
  await cp(path.join(root,'assets/motions'),path.join(out,'assets/motions'),{recursive:true});
}
export async function buildWindowsHost(out,version) {
  const project = path.join(root,'windows','EnGenie.csproj');
  const binary = process.platform === 'win32' ? 'dotnet.exe' : 'dotnet';
  const dotnet = process.env.DOTNET || [process.env.DOTNET_ROOT,path.join(homedir(),'.dotnet')]
    .filter(Boolean).map(dir => path.join(dir,binary)).find(existsSync) || 'dotnet';
  const build = path.join(root,'windows','bin','Release','net48');
  execFileSync(dotnet,['restore',project,'--locked-mode'],{stdio:'inherit'});
  execFileSync(dotnet,['build',project,'--no-restore','-c','Release','-p:Version='+version],{stdio:'inherit'});
  await mkdir(out,{recursive:true});
  for (const file of await readdir(build)) {
    if (/^(EnGenie\.exe(?:\.config)?|Microsoft\.Web\.WebView2\.(Core|Wpf)\.dll|WebView2-(?:LICENSE|NOTICE)\.txt)$/.test(file))
      await copyFile(path.join(build,file),path.join(out,file));
  }
  for (const arch of ['x86','x64','arm64']) {
    const dir = path.join('runtimes','win-'+arch,'native');
    await mkdir(path.join(out,dir),{recursive:true});
    await copyFile(path.join(build,dir,'WebView2Loader.dll'),path.join(out,dir,'WebView2Loader.dll'));
  }
  await prepareWindowsUi(path.join(out,'ui'));
}
async function sign(file) {
  const {sign} = await import('@electron/windows-sign');
  await sign({files:[file],signWithParams:'/sha1 '+process.env.ENGENIE_WINDOWS_CERT_SHA1+' /fd SHA256 /tr http://timestamp.digicert.com /td SHA256'});
  execFileSync('powershell.exe',['-NoProfile','-NonInteractive','-Command',
    '$s = Get-AuthenticodeSignature -LiteralPath $env:ENGENIE_FILE_TO_VERIFY; if ($s.Status -ne "Valid" -or $s.SignerCertificate.Thumbprint -ne $env:ENGENIE_WINDOWS_CERT_SHA1) { exit 1 }'],
    {env:{...process.env,ENGENIE_FILE_TO_VERIFY:file}});
}
export async function windowsInstaller(folder,publishing,version,signed) {
  const win = process.platform === 'win32';
  const compiler = process.env.MAKENSIS || (win && [process.env['ProgramFiles(x86)'],process.env.ProgramFiles]
    .filter(Boolean).map(dir => path.join(dir,'NSIS','makensis.exe')).find(existsSync)) || 'makensis';
  const flag = win ? '/' : '-';
  const installer = path.join(publishing,'EnGenie-Setup.exe');
  if (signed) await sign(path.join(folder,'EnGenie.exe'));
  execFileSync(compiler,[flag+'V2',flag+'DAPP_VERSION='+version,flag+'DPAYLOAD='+folder,flag+'DOUTPUT='+installer,
    flag+'DAPP_ICON='+path.join(root,'assets/companion.ico'),path.join(root,'windows-package.nsi')],{stdio:'inherit'});
  if (signed) await sign(installer);
  return installer;
}
export function wrapInstaller(installer,archive) {
  execFileSync(process.platform === 'win32' ? 'tar.exe' : 'bsdtar',['-ac','--options','zip:compression=store','-f',archive,
    '-C',path.dirname(installer),path.basename(installer)]);
}
