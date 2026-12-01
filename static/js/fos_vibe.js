/* EnGenie 动效层：侧栏滑块、卡片聚光、数字滚动、按钮涟漪、Toast 星屑。
   样式在 fos_fx.css；prefers-reduced-motion: reduce 时只移除入场标记、不挂任何动效。 */
(function () {
  'use strict';
  var html = document.documentElement;
  var mq = function (q) { return window.matchMedia && matchMedia(q).matches; };
  var reduce = mq('(prefers-reduced-motion: reduce)');
  var fine = mq('(hover: hover) and (pointer: fine)');

  setTimeout(function () { html.classList.remove('fx-enter'); }, 1200);
  if (reduce) return;

  /* ── 侧栏：跟随悬停的滑块，颜色随目标导航项的色相变化 ── */
  (function () {
    var nav = document.getElementById('nav');
    if (!nav || !fine) return;
    var g = document.createElement('span');
    g.className = 'nav-glider';
    g.setAttribute('aria-hidden', 'true');
    nav.insertBefore(g, nav.firstChild);
    nav.classList.add('has-glider');
    var shown = false;
    nav.addEventListener('pointerover', function (e) {
      var it = e.target.closest('.nav-item');
      if (!it || !nav.contains(it)) return;
      if (it.classList.contains('active')) { g.classList.remove('on'); shown = false; return; }
      if (!shown) { g.style.transition = 'none'; }
      g.style.transform = 'translate(' + (it.offsetLeft - 6) + 'px,' + it.offsetTop + 'px)';
      g.style.width = it.offsetWidth + 'px';
      g.style.height = it.offsetHeight + 'px';
      g.dataset.tone = it.dataset.tone || 'blue';
      if (!shown) { void g.offsetWidth; g.style.transition = ''; shown = true; }
      g.classList.add('on');
    });
    nav.addEventListener('pointerleave', function () { g.classList.remove('on'); shown = false; });
  })();

  /* ── 卡片：指针聚光（--mx/--my），rAF 节流 ── */
  (function () {
    if (!fine) return;
    var GLOW = '.kb-card,.stat-card,.card,.fos-tag,.home-feats .f,.dash-act-row,.home-tile';
    var ev = null, raf = 0;
    function tick() {
      raf = 0;
      var t = ev.target, el = t && t.closest ? t.closest(GLOW) : null;
      if (!el) return;
      var r = el.getBoundingClientRect();
      el.style.setProperty('--mx', (ev.clientX - r.left).toFixed(0) + 'px');
      el.style.setProperty('--my', (ev.clientY - r.top).toFixed(0) + 'px');
    }
    document.addEventListener('pointermove', function (e) {
      if (e.pointerType !== 'mouse') return;
      ev = e;
      if (!raf) raf = requestAnimationFrame(tick);
    }, {passive: true});
  })();

  /* ── 数字滚动：纯整数统计值进入视口时从 0 滚到目标值 ── */
  (function () {
    if (!('IntersectionObserver' in window)) return;
    var els = document.querySelectorAll('.stat-card .num,.kb-stats .stat .v,.home-stats .n,[data-count-up]');
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) {
        if (!en.isIntersecting) return;
        io.unobserve(en.target);
        run(en.target);
      });
    }, {threshold: .3});
    els.forEach(function (el) {
      var raw = el.textContent.trim();
      if (!/^\d[\d,]*$/.test(raw)) return;
      var n = parseInt(raw.replace(/,/g, ''), 10);
      if (!(n > 1)) return;
      el.dataset.fxTarget = n;
      el.dataset.fxComma = raw.indexOf(',') >= 0 ? '1' : '';
      io.observe(el);
    });
    function fmt(v, comma) { return comma ? v.toLocaleString('en-US') : String(v); }
    function run(el) {
      var n = +el.dataset.fxTarget, comma = el.dataset.fxComma;
      var dur = Math.min(1500, 600 + Math.log10(n) * 280);
      var delay = html.classList.contains('fx-enter') ? 220 : 0, t0 = 0;
      el.textContent = '0';
      setTimeout(function () {
        requestAnimationFrame(function step(now) {
          if (!t0) t0 = now;
          var p = Math.min(1, (now - t0) / dur);
          el.textContent = fmt(Math.round(n * (1 - Math.pow(2, -10 * p))), comma);
          if (p < 1) requestAnimationFrame(step);
          else el.textContent = fmt(n, comma);
        });
      }, delay);
    }
  })();

  /* ── 涟漪：按钮与侧栏导航 ── */
  document.addEventListener('pointerdown', function (e) {
    if (e.button !== 0) return;
    var b = e.target.closest('.btn,.fos-sidebar .nav-item');
    if (!b || b.disabled || b.tagName === 'INPUT') return;
    var r = b.getBoundingClientRect(), s = Math.max(r.width, r.height) * 2.2;
    var w = document.createElement('span'), dot = document.createElement('i');
    w.className = 'fx-ripple';
    w.setAttribute('aria-hidden', 'true');
    dot.style.cssText = 'width:' + s + 'px;height:' + s + 'px;left:' + (e.clientX - r.left - s / 2) + 'px;top:' + (e.clientY - r.top - s / 2) + 'px';
    w.appendChild(dot);
    b.appendChild(w);
    setTimeout(function () { w.remove(); }, 700);
  });

  /* ── 星屑迸发：成功类 Toast 出现时从图标处散开 ── */
  var SPARK = ['#7EA2FF', '#A78BFA', '#34D399', '#FBBF24', '#F472B6'];
  function burst(x, y) {
    if (!Element.prototype.animate) return;
    for (var i = 0; i < 12; i++) {
      var p = document.createElement('i'), a = Math.random() * Math.PI * 2, d = 22 + Math.random() * 40, s = 3 + Math.random() * 3.5;
      p.className = 'fx-spark';
      p.style.cssText = 'left:' + x + 'px;top:' + y + 'px;width:' + s + 'px;height:' + s + 'px;background:' + SPARK[i % SPARK.length];
      document.body.appendChild(p);
      p.animate([
        {transform: 'translate(-50%,-50%) scale(1)', opacity: 1},
        {transform: 'translate(calc(-50% + ' + (Math.cos(a) * d).toFixed(1) + 'px),calc(-50% + ' + (Math.sin(a) * d).toFixed(1) + 'px)) scale(0)', opacity: 0}
      ], {duration: 560 + Math.random() * 320, easing: 'cubic-bezier(.2,.8,.2,1)'}).onfinish = (function (el) { return function () { el.remove(); }; })(p);
    }
  }
  window.fxBurst = burst;
  if (window.fosToast) {
    var toast = window.fosToast;
    window.fosToast = function (text, type) {
      toast.apply(this, arguments);
      if ((type || 'ok') !== 'ok') return;
      var host = document.getElementById('toastHost'), t = host && host.lastElementChild;
      if (t) setTimeout(function () { var r = t.getBoundingClientRect(); burst(r.left + 23, r.top + 22); }, 160);
    };
  }
})();
