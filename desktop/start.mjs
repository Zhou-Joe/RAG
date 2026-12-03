import {spawn} from 'node:child_process';
import {readFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
import {buildWindowsHost} from './build-windows.mjs';
const root = path.dirname(fileURLToPath(import.meta.url));
let binary, args = process.argv.slice(2);
if (process.platform === 'win32') {
  const folder = path.join(root,'windows','bin','dev');
  await buildWindowsHost(folder,JSON.parse(await readFile(path.join(root,'package.json'),'utf8')).version);
  binary = path.join(folder,'EnGenie.exe');
} else {
  binary = createRequire(import.meta.url)('electron');
  args = [root,...args];
}
const child = spawn(binary,args,{cwd:root,stdio:'inherit'});
child.on('exit',code => { process.exitCode = code ?? 1; });
