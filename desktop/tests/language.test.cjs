const {test} = require('node:test');
const assert = require('node:assert/strict');
const {text,detail,supports} = require('../i18n.js');
const {messages} = require('../../static/i18n/kb.json');

test('counts use singular and plural while names remain literal',() => {
  assert.equal(text('en','{count} 个文件已成功入库',{count:1}),'1 file indexed');
  assert.equal(text('en','{count} 个文件已成功入库',{count:3}),'3 files indexed');
  assert.equal(text('zh-hans','{count} 个文件已成功入库',{count:3}),'3 个文件已成功入库');
  assert.equal(text('en','移除 {name}',{name:'正在重试{count}$.pdf'}),'Remove 正在重试{count}$.pdf');
  assert.equal(supports('en-US'),false);
});
test('saved upload progress and server errors render in the chosen language',() => {
  const ocr='OvisOCR3：批量解析第 1–8/15 页…';
  assert.equal(detail('en',ocr,messages),'OvisOCR3: processing pages 1–8/15…');
  assert.equal(detail('zh-hans',ocr,messages),ocr);
  assert.equal(detail('en','OvisOCR3：并行解析 12 页，最多 4 个请求…',messages),
    'OvisOCR3: processing 12 pages with up to 4 concurrent requests…');
  assert.equal(detail('en','PaddleOCR-VL-1.8：已解析 2/3 页',messages),'PaddleOCR-VL-1.8: processed 2/3 pages');
  assert.equal(detail('en','向量化中',messages),'Creating embeddings');
  const error='无法读取 ZIP，请检查压缩包是否完整并使用标准 ZIP 压缩格式。';
  assert.equal(detail('en','资料 · 上传进度 · '+error,messages,true),'资料 · 上传进度 · '+messages[error]);
  assert.equal(detail('en','未识别的服务诊断',messages),'未识别的服务诊断');
});
