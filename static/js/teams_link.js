(() => {
  const form = document.querySelector('#teams-chat form');
  if (!form) return;
  const t = text => window.FOSI18n?.t(text) || text;
  const endpoint = form.getAttribute('action');
  const linked = form.querySelector('[data-linked]');
  const unlinked = form.querySelector('[data-unlinked]');
  const command = form.querySelector('[data-command]');
  const code = command.querySelector('code');
  const output = form.querySelector('output');
  const generate = form.querySelector('[value="generate"]');
  const cancel = form.querySelector('[value="cancel"]');
  // The owner channel only hears "Hi EnGenie …"; the bot takes the same command.
  const trigger = form.closest('section').dataset.trigger || '';
  let expiration, poll, revision = 0;

  function clearCommand() {
    clearTimeout(expiration);
    clearInterval(poll);
    code.textContent = '';
    command.hidden = true;
    output.textContent = '';
  }

  function display(isLinked, pending) {
    linked.hidden = !isLinked;
    unlinked.hidden = isLinked;
    cancel.hidden = !pending;
    generate.textContent = t(pending ? '重新生成绑定码' : '生成绑定码');
    if (!pending) clearCommand();
    if (!isLinked) linked.querySelector('details').open = false;
  }

  async function status() {
    if (document.hidden || generate.disabled) return;
    const version = revision;
    try {
      const response = await fetch(endpoint, {cache: 'no-store'});
      if (!response.ok) return;
      const data = await response.json();
      if (version === revision) display(data.linked, data.pending);
    } catch {
      // A temporary network failure should not discard a usable code.
    }
  }

  function watch() {
    clearInterval(poll);
    poll = setInterval(status, 10000);
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!event.submitter || generate.disabled) return;
    const body = new FormData(form);
    body.set('action', event.submitter.value);
    const version = ++revision;
    for (const button of form.querySelectorAll('button')) button.disabled = true;
    try {
      const response = await fetch(endpoint, {method: 'POST', body, cache: 'no-store'});
      const data = await response.json();
      if (revision !== version) return;
      if (!response.ok) {
        output.textContent = t(data.message || '无法更新 Teams 绑定，请稍后重试。');
        return;
      }
      clearCommand();
      display(false, !!data.code);
      if (data.code) {
        code.textContent = (trigger ? trigger + ' ' : '') + 'link ' + data.code;
        command.hidden = false;
        watch();
        expiration = setTimeout(() => {
          display(false, false);
          output.textContent = t('绑定码已过期，请重新生成。');
          status();
        }, data.expires_in * 1000);
      }
    } catch {
      output.textContent = t('无法更新 Teams 绑定，请稍后重试。');
    } finally {
      for (const button of form.querySelectorAll('button')) button.disabled = false;
    }
  });

  command.querySelector('[data-copy]').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(code.textContent);
      output.textContent = t('已复制命令，请只发送给 EnGenie。');
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      output.textContent = t('请手动复制选中的命令。');
    }
  });

  if (!cancel.hidden) watch();
  window.addEventListener('pagehide', () => { revision++; clearCommand(); });
  document.addEventListener('visibilitychange', status);
})();
