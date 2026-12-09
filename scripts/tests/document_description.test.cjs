const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const editor = fs.readFileSync(path.join(__dirname, '../../static/js/kb_descriptions.js'), 'utf8');
const translations = {FOS_I18N_CATALOG: {messages: {'业务数据': 'Business data', '保存': 'Save'}}, module: {exports: {}}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../static/js/interface_language.js'), 'utf8'), translations);

function setup(original, answer = config => config.value) {
  // Exercise a translated display as well as the source value, so a future editor
  // cannot accidentally start treating the translated DOM as authoritative again.
  const span = {dataset: {docDescription: original}, textContent: translations.module.exports.translate(original, 'en')};
  let onClick, onSubmit;
  const prompts = [], posts = [];
  const row = {querySelector: () => span};
  const url = '/kb/manage/fixture/doc/42/desc/';
  const button = {dataset: {docId: '42', descriptionUrl: url}, closest: () => row};
  const input = {value: '', focus() {}};
  const form = {dataset: {}, elements: {description: input}, querySelector: () => ({}),
    addEventListener: (_, handler) => { onSubmit = handler; }};
  const field = {dataset: {}, querySelector: () => ({})};
  const dialog = {
    querySelector(selector) {
      if (selector === 'form') return form;
      if (selector === '[data-description-field]') return field;
      return {addEventListener() {}};
    },
    showModal() { prompts.push({value: input.value}); }, close() {},
  };
  const list = {querySelector: () => row, addEventListener: (_, handler) => { onClick = handler; }};
  const elements = {docList: list, documentDescriptionDialog: dialog};
  vm.runInNewContext(editor, {
    document: {querySelectorAll: () => [], getElementById: id => elements[id] ?? null},
    FormData: class { constructor(source) { this.source = source; } get(key) { return this.source.elements[key].value; } },
    window: {},
    fetch: async (url, options) => {
      const description = options.body.get('description');
      posts.push({url, description});
      return {ok: true, json: async () => ({ok: true, description})};
    },
  });
  return {span, prompts, posts, click: async () => {
    onClick({target: {closest: () => button}});
    input.value = answer(prompts.at(-1));
    await onSubmit({preventDefault() {}});
  }};
}

test('unchanged description saves its original Chinese text in English mode', async () => {
  const page = setup('业务数据');
  assert.equal(page.span.textContent, 'Business data');
  await page.click();
  assert.equal(page.prompts[0].value, '业务数据');
  assert.deepEqual(page.posts, [{url: '/kb/manage/fixture/doc/42/desc/', description: '业务数据'}]);
  assert.equal(page.span.textContent, '业务数据');
});

test('saving an edited description refreshes the raw value used by the next edit', async () => {
  let first = true;
  const page = setup('业务数据', config => { if (first) { first = false; return '保存'; } return config.value; });
  await page.click();
  assert.equal(page.span.dataset.docDescription, '保存');
  page.span.textContent = 'Save';
  await page.click();
  assert.equal(page.prompts[1].value, '保存');
  assert.equal(page.posts[1].description, '保存');
});

test('an explicitly empty description never falls back to a stale translated display', async () => {
  const page = setup('');
  page.span.textContent = 'Old translated description';
  await page.click();
  assert.equal(page.prompts[0].value, '');
  assert.equal(page.posts[0].description, '');
});
