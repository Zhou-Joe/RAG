'use strict';
(() => {
  const view = window.chrome.webview;
  let sequence = 0;
  const pending = new Map(), listeners = new Set();
  const host = {
    call(method,data = {},files) {
      return new Promise((resolve,reject) => {
        const id = ++sequence;
        pending.set(id,{resolve,reject});
        try {
          if (files) view.postMessageWithAdditionalObjects({id,method,data},files);
          else view.postMessage({id,method,data});
        } catch (error) { pending.delete(id); reject(error); }
      });
    },
    onEvent(fn) { listeners.add(fn); }
  };
  view.addEventListener('message',({data}) => {
    if (data.event) {
      for (const fn of listeners) fn(data.event,data.data);
      return;
    }
    const reply = pending.get(data.id);
    if (!reply) return;
    pending.delete(data.id);
    if (data.error) reply.reject(Object.assign(new Error(data.error),{status:data.status || 0}));
    else reply.resolve(data.result);
  });
  window.companion = window.createWindowsCompanion(host,window.EnGenieCore,window.companionI18n,window.EnGenieSiteMessages);
})();
