import {existsSync} from 'node:fs';
import {writeFile} from 'node:fs/promises';
import {execFileSync} from 'node:child_process';
import {createRequire} from 'node:module';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const {serverAddress} = createRequire(import.meta.url)('./server.cjs');

// ENGENIE_SERVER pins the team's site into a distribution build: a new colleague starts at the
// sign-in page instead of the Settings form. Electron reads the same defaults.json next to the
// app on both platforms; a saved address or a developer's ENGENIE_SERVER still wins at run time.
export async function writeBundledServer(out) {
  if (process.env.ENGENIE_SERVER)
    await writeFile(path.join(out,'defaults.json'),JSON.stringify({base:serverAddress(process.env.ENGENIE_SERVER)}));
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
  // The NSIS script copies "${PAYLOAD}" with File /r: a bare directory nests itself one level
  // deep, so the glob travels in the define. Windows NSIS 3.04 only accepts a backslash glob
  // ("dir/*" aborts with "no files found"); macOS makensis keeps the POSIX one.
  execFileSync(compiler,[flag+'V2',flag+'DAPP_VERSION='+version,flag+'DPAYLOAD='+path.join(folder,'*'),flag+'DOUTPUT='+installer,
    flag+'DAPP_ICON='+path.join(root,'assets/companion.ico'),path.join(root,'windows-package.nsi')],{stdio:'inherit'});
  if (signed) await sign(installer);
  return installer;
}
export function wrapInstaller(installer,archive) {
  execFileSync(process.platform === 'win32' ? 'tar.exe' : 'bsdtar',['-ac','--options','zip:compression=store','-f',archive,
    '-C',path.dirname(installer),path.basename(installer)]);
}
