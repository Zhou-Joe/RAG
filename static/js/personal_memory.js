(() => {
  const page = document.querySelector('.memory-page');
  const entries = document.getElementById('memoryEntries');
  const status = document.getElementById('memoryStatus');
  const refresh = document.getElementById('memoryRefresh');
  const translate = text => window.FOSI18n?.t(text) ?? text;
  let saving = false;
  page.addEventListener('click', async event => {
    const button = event.target.closest('#memoryTidy');
    if (!button || saving) return;
    saving = true;
    button.disabled = true;
    refresh.hidden = true;
    status.textContent = translate('正在整理你的记忆…');
    const receipts = [];
    let reply = '';
    const stream = window.FosChatStream.create({onEvent(type, payload) {
      if (type !== 'token') return;
      if (payload.memory_receipt) {
        receipts.push(payload.text.trim());
        status.textContent = receipts.join('\n\n');
      } else {
        reply += payload.text;
      }
    }});
    try {
      const id = Array.from(crypto.getRandomValues(new Uint32Array(4)), part => part.toString(16).padStart(8, '0')).join('');
      const body = new URLSearchParams({thread_id: 'memory-' + id,
        message: translate('帮我整理一下你记得的事，把重复的合并，把意思明确的残句补完整。'),
        csrfmiddlewaretoken: page.querySelector('[name=csrfmiddlewaretoken]').value});
      await stream.run(page.dataset.streamUrl, {method: 'POST', body});
      status.textContent = receipts.join('\n\n') || reply.trim() || translate('记忆已检查。');
    } catch (error) {
      status.textContent = [...receipts, translate(error.message || '更新失败，请重新载入记忆。')].join('\n\n');
    } finally {
      try {
        const response = await fetch(refresh.href, {headers: {'X-Requested-With': 'XMLHttpRequest'}});
        if (!response.ok || response.redirected) throw new Error();
        entries.innerHTML = await response.text();
      } catch {
        refresh.hidden = false;
      }
      saving = false;
      button.disabled = false;
    }
  });
  page.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving) return;
    const form = event.target;
    const data = new FormData(form);
    if (event.submitter?.name) data.set(event.submitter.name, event.submitter.value);
    const button = event.submitter;
    saving = true;
    if (button) button.disabled = true;
    refresh.hidden = true;
    status.textContent = '';
    try {
      const response = await fetch(form.getAttribute('action'), {method: 'POST', body: data, headers: {'X-Requested-With': 'XMLHttpRequest'}});
      if (response.redirected) { location.assign(response.url); return; }
      if (response.status === 404 || response.status === 409) refresh.hidden = false;
      if (!response.headers.get('Content-Type')?.includes('application/json')) throw new Error('更新失败，请重新载入记忆。');
      const result = await response.json();
      if (!response.ok) throw new Error(result.message);
      entries.innerHTML = result.html;
      if (form.id === 'memoryAdd') form.reset();
      status.textContent = translate('个人记忆已更新。');
    } catch (error) {
      status.textContent = translate(error.message || '更新失败，请重新载入记忆。');
    } finally {
      saving = false;
      if (button) button.disabled = false;
    }
  });
})();
