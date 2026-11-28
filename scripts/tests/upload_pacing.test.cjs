const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const file = path.join(__dirname, '../../templates/kb/manage_detail.html');
const html = fs.readFileSync(file, 'utf8');
const block = html.slice(html.indexOf('const UPLOAD_GAP_MS'), html.indexOf('setTimeout(poll, 1200)'));

test('batch uploads are paced so the SQLite writer is not stampeded', () => {
  assert.match(block, /const UPLOAD_GAP_MS = \d{3,};/, '批量上传必须有一个明确的文件间隔');
  assert.match(block, /const UPLOAD_RETRY_GAP_MS = \d{3,};/, '重试前还要再等一段排水时间');
  assert.match(block, /if \(i\)\{[\s\S]*?await uploadSleep\(UPLOAD_GAP_MS\)/,
    '间隔只能加在第 2 个文件之后——单文件上传不该被拖慢');
  assert.ok(block.indexOf('if (i){') < block.indexOf('await sendUpload(pendingFiles[i], pageEmbed)'),
    '等待必须发生在发送之前');
  assert.match(block, /setQueueState\(i, 'run', `等待/, '等待期间队列要有可见状态');
});

test('failed files retry once automatically, but a logged-out session does not', () => {
  assert.match(block, /if \(!why\.includes\('登录'\)\) failed\.push\(i\)/,
    '登录过期重试没有意义，必须排除');
  assert.match(block, /for \(const i of \[\.\.\.failed\]\)\{[\s\S]*?await uploadSleep\(UPLOAD_RETRY_GAP_MS\)[\s\S]*?await sendUpload/,
    '失败文件要在收尾时自动重试一次');
  assert.match(block, /failed\.splice\(failed\.indexOf\(i\), 1\)/, '重试成功要从失败列表移除');
  assert.match(block, /const failN = failed\.length/, '最终失败数只统计重试后仍失败的');
});

test('upload body building stays in one place and keeps the CSRF and vision flags', () => {
  const sends = block.match(/fetch\(location\.href/g) || [];
  assert.equal(sends.length, 1, '只能有一个发送实现，重试与首传必须共用');
  assert.match(block, /fd\.append\('csrfmiddlewaretoken', getCSRFToken\(\)\)/);
  assert.match(block, /if \(pageEmbed\) fd\.append\('page_embed', pageEmbed\)/);
});

test('the pacing script is syntactically valid JavaScript once Django tags resolve', () => {
  // 只校验新增段落：再往前那段本来就被 {% if %} 包着 JS 语句（花括号不配平），
  // 不是本次改动引入的，所以不能一并在内。
  const from = html.indexOf('const UPLOAD_GAP_MS');
  const to = html.indexOf('});', html.indexOf('setTimeout(poll, 1200)')) + 3;
  const js = html.slice(from, to).replace(/\{%[^%]*%\}|\{\{[^}]*\}\}/g, '0');
  assert.ok(from > 0 && to > from);
  assert.equal(js.split('{').length - js.split('}').length, 0, '新增段落必须花括号配平');
  new vm.Script(js, {filename: 'manage_detail-upload.js'});
});
