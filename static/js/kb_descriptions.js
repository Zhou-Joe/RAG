(() => {
  for (const field of document.querySelectorAll('[data-description-field]')) {
    const form = field.closest('form'), dialog = field.closest('dialog');
    const button = field.querySelector('[data-description-generate]');
    const status = field.querySelector('[data-description-status]'), input = form.elements.description;
    let active;
    function cancel() {
      active?.abort();
      active = null;
      button.disabled = false;
      status.textContent = '';
    }
    dialog.addEventListener('close', cancel);
    input.addEventListener('input', cancel);
    button.addEventListener('click', async () => {
      const request = new AbortController();
      active = request;
      button.disabled = true;
      status.textContent = '正在生成描述…';
      try {
        const body = new URLSearchParams({action: 'generate', csrfmiddlewaretoken: form.elements.csrfmiddlewaretoken.value});
        const response = await fetch(field.dataset.url, {method: 'POST', body, signal: request.signal});
        const data = await response.json();
        if (!response.ok || !data.ok) throw new Error(data.message || '生成描述失败，请稍后重试或手动填写。');
        if (active === request) {
          input.value = data.description;
          status.textContent = '草稿已生成，保存后生效。';
          input.focus();
        }
      } catch (error) {
        if (active === request) status.textContent = error.message || '生成描述失败，请稍后重试或手动填写。';
      } finally {
        if (active === request) { button.disabled = false; active = null; }
      }
    });
  }

  const dialog = document.getElementById('documentDescriptionDialog');
  if (!dialog) return;
  const form = dialog.querySelector('form'), field = dialog.querySelector('[data-description-field]');
  const input = form.elements.description, save = form.querySelector('[type="submit"]');
  const list = document.getElementById('docList'), status = field.querySelector('[data-description-status]');
  list.addEventListener('click', event => {
    const button = event.target.closest('.desc-edit-btn');
    if (!button) return;
    const row = button.closest('.record-source-row, .doc-item');
    input.value = row.querySelector('[data-doc-desc]').dataset.docDescription;
    field.dataset.url = button.dataset.descriptionUrl;
    form.dataset.docId = button.dataset.docId;
    dialog.querySelector('[data-source-name]').textContent = button.dataset.name;
    dialog.showModal();
    input.focus();
  });
  dialog.querySelector('[data-description-cancel]').addEventListener('click', () => dialog.close());
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const id = form.dataset.docId;
    save.disabled = true;
    try {
      const response = await fetch(field.dataset.url, {method: 'POST', body: new FormData(form)});
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.message || '保存失败');
      const row = list.querySelector('.record-source-row[data-doc-id="' + id + '"], .doc-item[data-doc-id="' + id + '"]');
      const value = row?.querySelector('[data-doc-desc]');
      if (value) { value.dataset.docDescription = data.description; value.textContent = data.description; }
      if (row?.closest?.('.record-entry')) window.schedulePoll?.(0);
      if (form.dataset.docId === id) dialog.close();
      window.fosToast?.(data.description ? '描述已保存' : '描述已清除', 'ok');
    } catch (error) {
      if (form.dataset.docId === id) status.textContent = error.message || '保存失败';
    } finally { save.disabled = false; }
  });
})();

(() => {
  const dialog = document.getElementById("bulkDescriptionsDialog");
  if (!dialog) return;
  document.getElementById("openBulkDescriptions")?.addEventListener("click", () => dialog.showModal());
  dialog.querySelector("[data-bulk-cancel]").addEventListener("click", () => dialog.close());
  dialog.querySelector("form").addEventListener("submit", () => { dialog.querySelector("[type=submit]").disabled = true; });
})();
