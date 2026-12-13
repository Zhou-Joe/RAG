(() => {
  const root = document.querySelector('.wx-connect');
  if (!root) return;
  const t = text => window.FOSI18n?.t(text) || text;
  const q = selector => root.querySelector(selector);
  const start = q('[data-act=start]'), cancel = q('[data-act=disconnect]');
  const refresh = q('[data-act=refresh]'), code = q('[data-code]'), qr = q('img');
  const form = q('[data-pin-form]'), pin = q('#wxPin'), error = q('[data-error]');
  const stages = {
    off: ['未连接', '点击连接，使用自己的微信扫码授权。'],
    waiting: ['等待扫码', '请打开手机微信的「扫一扫」。'],
    scanned: ['已扫码', '请在手机微信中确认连接。'],
    pin: ['等待验证', '输入手机上显示的 PIN 码。请勿与他人分享。'],
    connected: ['已连接', '打开微信 ClawBot 私聊，直接发送问题即可。也可以用 Hi EnGenie 开头。'],
    expired: ['二维码已过期', '请重新获取二维码。'],
    invalid: ['登录已失效', '请重新连接微信。']
  };
  let state = '', session = '', enabled = true, timer, active;
  const pending = () => state === 'waiting' || state === 'scanned';
  const linked = () => state === 'connected' || state === 'invalid';

  function timestamp(selector, value) {
    const row = q(selector), time = row.querySelector('time');
    const dt = value && new Date(value);
    row.hidden = !dt || !Number.isFinite(dt.getTime());
    time.textContent = row.hidden ? '' : dt.toLocaleString(window.FOSI18n?.locale);
    time.dateTime = row.hidden ? '' : value;
  }

  function show(data) {
    const previous = session, previousState = state;
    state = root.dataset.state = data.state;
    enabled = data.enabled !== false;
    session = data.session || '';
    const [label, hint] = stages[state];
    q('[data-status]').textContent = t(enabled ? label : '微信接入已停用');
    q('[data-hint]').textContent = t(data.message || (enabled ? hint : '站点尚未启用微信接入。'));
    start.hidden = !enabled || !['off', 'expired', 'invalid'].includes(state);
    start.textContent = t(state === 'expired' ? '重新获取二维码' : state === 'invalid' ? '重新连接' : '连接微信');
    cancel.hidden = state === 'off' || state === 'expired';
    cancel.textContent = t(linked() ? '断开连接' : '取消连接');
    refresh.hidden = false;
    if (!enabled || state !== 'waiting' || previous !== session) qr.removeAttribute('src');
    if (enabled && state === 'waiting' && /^data:image\/png;base64,[a-z0-9+/]+=*$/i.test(data.qr || '')) {
      if (qr.getAttribute('src') !== data.qr) qr.src = data.qr;
    }
    code.hidden = !qr.hasAttribute('src');
    if (enabled && state === 'waiting' && code.hidden) error.textContent = t('无法显示二维码，请取消后重试。');
    timestamp('[data-expiry]', data.expires_at);

    form.hidden = !enabled || state !== 'pin';
    if (session !== previous || form.hidden) pin.value = '';
    if (!form.hidden && previousState !== state) pin.focus();

    q('[data-receiver]').hidden = !enabled || state !== 'connected';
    q('[data-service]').classList.toggle('online', !!data.online);
    q('[data-service]').textContent = t(data.online ? '消息接收服务在线' : '等待消息接收服务上线');
    q('[data-offline]').hidden = !!data.online;
    timestamp('[data-last]', data.last_seen);
  }

  function schedule(failed) {
    clearTimeout(timer);
    if (!enabled || document.hidden || active) return;
    if (pending()) timer = setTimeout(() => update('poll'), failed ? 6000 : 2000);
    if (state === 'connected') timer = setTimeout(() => update('status'), 30000);
  }

  async function update(action) {
    if (active && action !== 'disconnect') return;
    // Cancellation must stay available during the server's long poll.
    active?.abort();
    clearTimeout(timer);
    const request = active = new AbortController();
    const timeout = setTimeout(() => request.abort(), 45000);
    const options = {cache: 'no-store', signal: request.signal};
    if (action !== 'status') {
      options.method = 'POST';
      options.body = new FormData();
      options.body.set('csrfmiddlewaretoken', root.dataset.csrf);
      options.body.set('action', action);
      if (session) options.body.set('session', session);
      if (action === 'pin') {
        options.body.set('pin', pin.value);
        pin.value = '';
      }
    }
    start.disabled = refresh.disabled = q('[data-act=pin]').disabled = true;
    cancel.disabled = action === 'disconnect' || action === 'start';
    if (action === 'start') start.textContent = t('正在连接…');
    error.textContent = '';
    try {
      const response = await fetch(root.dataset.api, options);
      const data = await response.json();
      if (active !== request) return;
      if (!response.ok || !data.ok || !Object.hasOwn(stages, data.state)) {
        error.textContent = t(data.message || '操作失败，请重试。');
        if ([403, 409].includes(response.status) && action !== 'status') {
          // A site policy change or another tab can invalidate a displayed QR code.
          active = null;
          return update('status');
        }
        return;
      }
      show(data);
    } catch {
      if (active === request) error.textContent = t('无法连接到服务器，请检查登录状态并重试。');
    } finally {
      clearTimeout(timeout);
      if (active === request) {
        active = null;
        start.disabled = cancel.disabled = refresh.disabled = q('[data-act=pin]').disabled = false;
        if (error.textContent) {
          if (!state) q('[data-status]').textContent = t('无法获取状态');
          refresh.hidden = false;
          if (action === 'start') start.textContent = t('重新连接');
        }
        schedule(!!error.textContent);
      }
    }
  }

  start.addEventListener('click', () => update('start'));
  refresh.addEventListener('click', () => update(enabled && pending() ? 'poll' : 'status'));
  cancel.addEventListener('click', () => {
    if (!linked() || confirm(t('断开后，EnGenie 将停止接收你的微信消息。确定断开连接吗？'))) update('disconnect');
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    update('pin');
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) clearTimeout(timer);
    else if (pending() || linked()) update(enabled && pending() ? 'poll' : 'status');
  });
  window.addEventListener('pagehide', () => {
    clearTimeout(timer);
    active?.abort();
    active = null;
    pin.value = '';
    qr.removeAttribute('src');
    code.hidden = true;
  });
  window.addEventListener('pageshow', event => { if (event.persisted) update('status'); });
  update('status');
})();
