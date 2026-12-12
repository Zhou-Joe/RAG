/* 确认变更弹窗：从按钮 data-payload 读改前/改后值，逐字段勾选后 POST row_confirm */
(function(){
  const dlg = document.getElementById('trkConfirmDialog');
  if (!dlg) return;
  const tabSignal = window.FosLibrary?.signal;
  const body = document.getElementById('trkCfBody');
  const err = document.getElementById('trkCfErr');
  let current = null;

  document.addEventListener('click', async (e) => {
    const btn = e.target.closest('.trk-confirm');
    if (!btn) return;
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      if (btn.dataset.payload) current = JSON.parse(btn.dataset.payload);
      else {
        const response = await fetch(btn.dataset.reviewUrl, {cache: 'no-store', signal: tabSignal});
        const data = await response.json();
        if (!response.ok || !data.review) throw new Error();
        current = data.review;
      }
    } catch { if (tabSignal?.aborted) return; fosToast('记录数据解析失败，请刷新页面', 'err'); return; }
    finally { btn.disabled = false; }
    if (tabSignal?.aborted) return;
    document.getElementById('trkCfDoc').textContent = current.doc;
    err.hidden = true;
    body.innerHTML = '';
    current.fields.forEach((f, i) => {
      const oldV = current.old[i] || '', newV = current.new[i] || '';
      const changed = oldV !== newV;
      // 默认：填空（旧空新有）→ 采纳；冲突（都有且不同）→ 保留旧值
      const checked = changed && !oldV;
      const tr = document.createElement('tr');
      tr.innerHTML =
        `<td>${esc(f)}</td>` +
        `<td class="${changed ? 'chg' : ''}">${oldV ? esc(oldV) : '<span class="empty-v">（空）</span>'}</td>` +
        `<td class="${changed ? 'chg' : ''}">${newV ? esc(newV) : '<span class="empty-v">（空）</span>'}</td>` +
        `<td><input type="checkbox" data-k="${esc(f)}" ${checked ? 'checked' : ''} ${changed ? '' : 'disabled'}></td>`;
      for (const [column, sources] of [[1, current.old_sources], [2, current.new_sources]]) {
        for (const source of Array.isArray(sources?.[f]) ? sources[f] : []) {
          const link = document.createElement('a');
          link.className = 'trk-field-source'; link.target = '_blank'; link.rel = 'noopener';
          link.href = source.url;
          link.textContent = source.name;
          tr.cells[column].append(link);
        }
      }
      body.appendChild(tr);
    });
    dlg.showModal();
  }, {signal: tabSignal});

  function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'); }

  document.getElementById('trkCfCancel').addEventListener('click', () => dlg.close());
  document.getElementById('trkCfAllNew').addEventListener('click', () => {
    body.querySelectorAll('input[type=checkbox]').forEach(c => { if (!c.disabled) c.checked = true; });
  });
  document.getElementById('trkCfOk').addEventListener('click', async () => {
    if (!current) return;
    const choices = {};
    body.querySelectorAll('input[type=checkbox]').forEach(c => {
      if (c.checked) choices[c.dataset.k] = 'new';
    });
    err.hidden = true;
    try {
      const r = await fetch(dlg.dataset.endpoint, {
        method: 'POST',
        body: new URLSearchParams({action: 'row_confirm', row_id: current.row,
                                   expected_updated_at: current.updated_at || '', choices: JSON.stringify(choices)}),
        headers: {'X-CSRFToken': document.querySelector('[name=csrfmiddlewaretoken]').value, 'X-Requested-With': 'XMLHttpRequest'},
      });
      const data = await r.json();
      if (tabSignal?.aborted) return;
      if (!data.ok) { err.textContent = data.message || '确认失败'; err.hidden = false; return; }
      dlg.close();
      fosToast(data.message, 'ok');
      document.dispatchEvent(new CustomEvent('tracker:reviewed', {detail: current.row}));
    } catch(ex) {
      err.textContent = '请求失败：' + ex; err.hidden = false;
    }
  });
})();
