const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

// 平台把应用挂在 /uc<NN>/ 下，站内地址要带 APP_BASE 前缀。把根绝对路径直接交给
// src/href/fetch 的写法一定漏前缀：脚本、图片、接口都会落到代理的「No app is mounted」。
const ROOT_ABSOLUTE = /(?<![\w$])(?:\.\s*(?:src|href|action|poster)\s*=\s*|\b(?:src|href|action)=\\?)(['"`])\/(?!\/)|\bfetch\s*\(\s*(['"`])\/(?!\/)|new\s+EventSource\s*\(\s*(['"`])\/(?!\/)|\bimportScripts\s*\(\s*(['"`])\/(?!\/)/g;

function scripts(folder) {
  return fs.readdirSync(folder, {withFileTypes: true}).flatMap(entry => {
    const file = path.join(folder, entry.name);
    if (entry.isDirectory()) return /vendor|node_modules/i.test(entry.name) ? [] : scripts(file);
    return /\.js$/.test(entry.name) && !/\.min\.js$/.test(entry.name) ? [file] : [];
  });
}

test('front-end scripts never hand a root-absolute URL to src, href or fetch without the mount prefix', () => {
  const offending = [];
  for (const file of scripts(path.join(__dirname, '../../static/js'))) {
    fs.readFileSync(file, 'utf8').split(/\r?\n/).forEach((line, index) => {
      for (const match of line.matchAll(ROOT_ABSOLUTE)) {
        offending.push(`${path.relative(path.join(__dirname, '../..'), file)}:${index + 1}: ${line.slice(Math.max(0, match.index - 30), match.index + 60).trim()}`);
      }
    });
  }
  assert.deepEqual(offending, []);
});
