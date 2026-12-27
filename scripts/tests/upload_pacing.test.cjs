const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// 行尾先归一成 \n：Windows 工作副本是 CRLF，按 '\n}\n' 这类边界切片会截错位置
const html = fs.readFileSync(path.join(__dirname, '../../templates/kb/manage_detail.html'), 'utf8').replace(/\r\n/g, '\n');
const start = html.indexOf('const UPLOAD_RETRY_GAP_MS');
const end = html.indexOf('\n}\n', html.indexOf('schedulePoll(1200);', start));
const pathHelpers = html.slice(html.indexOf('const droppedPaths ='), html.indexOf('function fileIdentity('));
const source = pathHelpers + html.slice(start, end).replace(/\{%[^%]*%\}/g, '');

async function submit(replies, names = ['a.pdf', 'b.pdf'], modes = [], reportNames = [], paths = []) {
  let handler;
  const keys = [];
  const files = names.map((name, i) => ({name, webkitRelativePath: paths[i]}));
  const uploaded = [], waits = [], messages = [], submittedModes = [], reportFlags = [], submittedPaths = [];
  const form = {elements:{tracker_upload_key:{value:"batch"}}, closest: () => ({toggleAttribute() {}}), addEventListener: (_, fn) => { handler = fn; }};
  const context = {
    docList: {dataset:{}}, crypto:require("node:crypto").webcrypto,
    uploadQueue: {querySelectorAll: () => []}, spreadsheetModes: new WeakMap(files.map((file, i) => [file, modes[i] || ''])),
    splitReportFiles: new WeakSet(files.filter(file => reportNames.includes(file.name))),
    FormData: class extends Map { append(k, v) { this.set(k, v); } },
    document: {getElementById: id => id === 'uploadForm' ? form : id === 'recordUploadSlot' ? {} : null},
    location: {href: '/upload'}, pendingFiles: files, uploadBtn: {style:{}},
    fileName: {}, fileInput:{}, dirInput:{}, pickDirBtn:{}, pageEmbedOpt:{checked:true, closest: () => ({hidden:false})}, getCSRFToken: () => 'token',
    setQueueState() {}, renderQueue() {}, syncUploadChoices() {}, schedulePoll() {}, window: {fosToast:true},
    fosToast(message) { messages.push(message); },
    setTimeout(resolve, ms) { waits.push(ms); resolve(); },
    fetch: async (url, {body}) => {
      const result = replies.shift();
      keys.push(body.get("tracker_upload_key"));
      uploaded.push(body.get('file').name);
      submittedPaths.push(body.get('relative_path'));
      submittedModes.push(body.get('spreadsheet_mode'));
      reportFlags.push(body.get('split_pdf_reports'));
      assert.equal(body.get('csrfmiddlewaretoken'), 'token');
      assert.equal(body.get('page_embed'), 'on');
      return {headers:{get: () => 'application/json'}, status: result.status || 200,
              ok: !result.status, json: async () => result};
    },
  };
  vm.runInNewContext(source, context);
  await handler({preventDefault() {}});
  return {keys, uploaded, waits, messages, submittedModes, reportFlags, submittedPaths, pending: Array.from(context.pendingFiles, file => file.name)};
}

test('archive retries reuse one key per file even when names match', async () => {
  const {keys} = await submit([{ok:false,retryable:true,status:503},{ok:true},{ok:true}],
    ['files.zip','files.zip'], [], [], ['A/files.zip','B/files.zip']);
  assert.match(keys[0], /^[a-f0-9]{32}$/);
  assert.equal(keys[0], keys[1]);
  assert.notEqual(keys[1], keys[2]);
});

test('acknowledged files are submitted in order without sleeping', async () => {
  const {uploaded, waits} = await submit([{ok:true}, {ok:true}]);
  assert.deepEqual(uploaded, ['a.pdf', 'b.pdf']);
  assert.deepEqual(waits, []);
});
test('a busy writer backs off and retries before sending the next file', async () => {
  const {uploaded, waits} = await submit([{ok:false,retryable:true,status:503}, {ok:true}, {ok:true}]);
  assert.deepEqual(uploaded, ['a.pdf','a.pdf','b.pdf']);
  assert.equal(waits.length, 1);
  assert.ok(waits[0] > 0);
});
test('invalid uploads are counted without a retry', async () => {
  const {uploaded, waits, messages, pending} = await submit([{ok:false,message:'invalid'}, {ok:true}]);
  assert.deepEqual(uploaded, ['a.pdf','b.pdf']);
  assert.deepEqual(waits, []);
  assert.match(messages[0], /1 个失败/);
  assert.deepEqual(pending, ['a.pdf']);
});

test('a retried workbook keeps its own mode across a mixed upload', async () => {
  const {submittedModes} = await submit([{ok:false, retryable:true, status:503}, {ok:true}, {ok:true}],
                                        ['rides.xlsx', 'manual.csv'], ['rows', 'vector']);
  assert.deepEqual(submittedModes, ['rows', 'rows', 'vector']);
});

test('retry preserves the report option only on the selected PDF', async () => {
  const {reportFlags} = await submit([{ok:false,retryable:true,status:503}, {ok:true}, {ok:true}],
                                     ['pack.pdf','single.pdf'], [], ['pack.pdf']);
  assert.deepEqual(reportFlags, ['1','1',undefined]);
});

test('a retried folder upload keeps the correct original path for identical filenames', async () => {
  const {submittedPaths} = await submit([{status:503, retryable:true}, {ok:true}, {ok:true}],
    ['sheet.pdf', 'sheet.pdf'], [], [], ['A/sheet.pdf', 'B/sheet.pdf']);
  assert.deepEqual(submittedPaths, ['A/sheet.pdf', 'A/sheet.pdf', 'B/sheet.pdf']);
});
