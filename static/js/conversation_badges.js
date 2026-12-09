/* Read cursors acknowledge only the completion visible when the user clicks. */
(function(root) {
  root.FosConversationBadges = {
    create({csrf, onState, fetchImpl = root.fetch, interval = 2000, idleInterval = 15000}) {
      let paused = true, epoch = 0, timer, controller, failures = 0;
      const states = new Map(), readThrough = new Map();
      function display(row) {
        const acknowledged = readThrough.get(row.thread_id) || 0;
        onState({...row, unread:row.unread && row.answer_id > acknowledged});
      }
      async function poll(version) {
        if (paused || version !== epoch) return;
        controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 15000);
        let delay = idleInterval, failed = false;
        try {
          const response = await fetchImpl((globalThis.APP_BASE||'')+'/kb/conv/states/', {cache:'no-store',signal:controller.signal});
          if (!response.ok) throw new Error('会话状态读取失败');
          const data = await response.json();
          if (paused || version !== epoch) return;
          failures = 0;
          if (data.conversations.some(row => row.running)) delay = interval;
          for (const row of data.conversations) {
            states.set(row.thread_id,row);
            display(row);
          }
        } catch (_) { failed = true; /* Keep the previous badge and retry; never fake completion. */ }
        finally {
          clearTimeout(timeout);
          // Each failed poll waits twice as long, so a restarting app is not asked again at once.
          if (failed) { failures++; delay = Math.min(idleInterval * 2 ** failures, 60000); }
          if (!paused && version === epoch) timer = setTimeout(() => poll(version),delay);
        }
      }
      return {
        start() { if (!paused) return; paused = false; failures = 0; poll(++epoch); },
        pause() { paused = true; epoch++; clearTimeout(timer); if (controller) controller.abort(); },
        async read(thread) {
          const row = states.get(thread);
          if (!row || !row.unread || !row.answer_id) return false;
          const answerId = row.answer_id;
          try {
            const response = await fetchImpl((globalThis.APP_BASE||'')+'/kb/conv/' + encodeURIComponent(thread) + '/read/', {
              method:'POST', headers:{'X-CSRFToken':csrf(),'Content-Type':'application/x-www-form-urlencoded'},
              body:new URLSearchParams({answer_id:String(answerId)}).toString(),
            });
            if (!response.ok) return false;
            readThrough.set(thread, Math.max(readThrough.get(thread) || 0,answerId));
            if (!paused) display(states.get(thread) || row);
            return true;
          } catch (_) { return false; }
        }
      };
    }
  };
})(globalThis);
