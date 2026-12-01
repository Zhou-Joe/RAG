(() => {
  const csrf = document.querySelector('.restore-workspace [name=csrfmiddlewaretoken]').value;
  const t = text => window.FOSI18n?.t(text) || text;
  const status = document.getElementById('status');
  const action = async (name, body) => {
    const response = await fetch('?action=' + name, {method:'POST', headers:{'X-CSRFToken':csrf}, body});
    const result = await response.json();
    if (!response.ok || !result.ok) throw new Error(result.error || t('请求失败'));
    return result;
  };
  for (const kind of ['db','media']) {
    const control = suffix => document.getElementById(kind + suffix);
    const file = control('File'), upload = control('Up'), apply = control('Apply'), bar = control('Bar'), meta = control('Meta');
    file.addEventListener('change', () => {
      upload.disabled = !file.files.length;
      apply.disabled = true;
      bar.value = 0;
      meta.textContent = t('未上传');
    });
    upload.addEventListener('click', async () => {
      const zip = file.files[0];
      if (!zip) return;
      upload.disabled = file.disabled = apply.disabled = true;
      bar.value = 0;
      const chunk = 20 * 1024 * 1024, total = Math.max(1, Math.ceil(zip.size / chunk));
      try {
        for (let i = 0; i < total; i++) {
          const form = new FormData();
          form.append('blob', zip.slice(i * chunk, (i + 1) * chunk));
          form.append('kind', kind); form.append('index', String(i));
          if (i === 0) form.append('reset','1');
          meta.textContent = t('上传中…') + ' ' + (i + 1) + '/' + total;
          await action('chunk', form);
          bar.value = 100 * (i + 1) / total;
        }
        const result = await action('commit', new URLSearchParams({kind}));
        meta.textContent = t('已上传') + ' · ' + (result.size / 1048576).toFixed(1) + ' MB';
        apply.disabled = false;
      } catch (error) {
        meta.textContent = t('上传失败') + ' · ' + error.message;
      } finally { file.disabled = upload.disabled = false; }
    });
    apply.addEventListener('click', async () => {
      apply.disabled = true;
      try {
        await action('apply', new URLSearchParams({kind}));
        meta.textContent = t('正在应用备份，容器将自动重启。');
      } catch (error) { meta.textContent = error.message; apply.disabled = false; }
    });
  }
  const phases = {idle:'空闲', applying:'正在应用备份', done:'已完成', error:'恢复失败', 'pending-restart':'等待重启'};
  async function poll() {
    try {
      const response = await fetch('?action=status', {cache:'no-store'});
      if (!response.ok) throw new Error();
      const state = await response.json();
      status.textContent = [t(phases[state.phase] || state.phase), state.detail].filter(Boolean).join(' · ');
    } catch { status.textContent = t('暂时无法读取恢复状态。'); }
  }
  poll();
  setInterval(poll, 4000);
})();
