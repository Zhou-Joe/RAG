// Keep a single idempotency key and commit only after the whole selection arrives.
(() => {
  const batchFiles = 12;
  const batchBytes = 4 * 1024 * 1024;
  const unconfirmed = '暂时无法确认上传结果。请保留此页面并重试，将先核对已保存的记录。';
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

  function controlForm(data, step) {
    const body = new FormData();
    for (const key of ['csrfmiddlewaretoken', 'tracker_upload_key', 'record_mode', 'item_name', 'target_row', 'target_document']) {
      if (data.has(key)) body.set(key, data.get(key));
    }
    body.set('record_transfer', step);
    return body;
  }

  function nextBatch(data, files, index, offset, budget) {
    const body = controlForm(data, 'stage');
    body.set('position', index + ':' + offset);
    const sizes = [];
    for (let i = index; i < files.length && budget > 0 && sizes.length < batchFiles; ++i) {
      const file = files[i];
      const end = Math.min(file.size, offset + budget);
      body.append('part', file.slice(offset, end), file.name);
      sizes.push(file.size);
      budget -= end - offset;
      offset = 0;
    }
    body.set('part_sizes', JSON.stringify(sizes));
    return body;
  }

  window.fosUploadRecord = async function({data, files, url, readResponse, progress, retry, signal}) {
    async function post(body) {
      const response = await fetch(url, {method: 'POST', body, signal, headers: {'X-Requested-With': 'XMLHttpRequest'}});
      const result = await readResponse(response);
      if (!result.item_id && !Number.isSafeInteger(result.next_file)) {
        throw Object.assign(new Error(unconfirmed), {uncertain: true});
      }
      return result;
    }
    const recoverable = err => !signal?.aborted && (err.retryable || err.uncertain || err.name === 'TypeError');
    async function recover() {
      for (const delay of [0, 500, 1000, 2000, 4000, 8000]) {
        if (delay) await wait(delay);
        try {
          return await post(controlForm(data, 'status'));
        } catch (err) {
          if (!recoverable(err)) throw err;
        }
      }
      throw new Error(unconfirmed);
    }

    let budget = batchBytes;
    let state = retry ? await recover() : {next_file: 0, offset: 0};
    if (state.item_id) return state;
    if (!state.next_file && !state.offset && files.length <= batchFiles &&
        files.reduce((sum, file) => sum + file.size, 0) <= budget) {
      // Small records keep the one-request path. Never resubmit an ambiguous write blindly.
      const direct = new FormData();
      for (const [field, value] of data) direct.append(field, value);
      for (const file of files) direct.append('file', file, file.name);
      try {
        return await post(direct);
      } catch (err) {
        if (!recoverable(err)) throw err;
        state = await recover();
        if (err.status === 413) budget /= 4;
      }
    }

    let stalls = 0;
    while (!state.item_id) {
      const {next_file: index, offset} = state;
      if (!Number.isSafeInteger(index) || index < 0 || index > files.length ||
          !Number.isSafeInteger(offset) || offset < 0 || (offset && offset >= (files[index]?.size || 0))) {
        throw new Error(unconfirmed);
      }
      const finish = index === files.length;
      progress(index, offset);
      if (finish) {
        data.set('record_transfer', 'commit');
        data.set('file_count', String(files.length));
      }
      try {
        state = await post(finish ? data : nextBatch(data, files, index, offset, budget));
      } catch (err) {
        if (!recoverable(err)) throw err;
        state = await recover();
        if (!finish && state.next_file === index && state.offset === offset && budget > 256 * 1024) {
          budget /= 4;
        }
      }
      if (state.item_id) return state;
      if (state.next_file > index || (state.next_file === index && state.offset > offset)) {
        stalls = 0;
      } else {
        if (++stalls > 2) throw new Error(unconfirmed);
        await wait(500 * stalls);
      }
    }
    return state;
  };
})();
