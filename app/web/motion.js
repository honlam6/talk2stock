/* Talk2Stock v9 共享动效层（全站唯一动效语言，保留 window.V8Motion 兼容导出）
 *
 * 继承演示舞台那套「墨金 + 星盘」的手感：入场用 spring、过渡用 silk、呼吸用 breath。
 * 全站页面与演示版本都只通过这里做动画，避免各页各写一套、节奏与曲线打架。
 *
 * 约定：
 *   - 只动 transform / opacity / filter（GPU 合成，不触发布局）
 *   - prefers-reduced-motion 或页面不可见时直接落到终态（不播过程）
 *   - 所有 API 返回 Promise；sequence / type 可取消
 *
 * 用法：
 *   V8Motion.reveal(el, { delay: 80, y: 14 });
 *   V8Motion.stagger(list, { step: 60, selector: '.card' });
 *   V8Motion.countUp(numEl, 1015, { decimals: 2, prefix: '￥' });
 *   await V8Motion.sequence([ () => V8Motion.type(input, text), () => V8Motion.reveal(card) ]);
 */
(function (global) {
  'use strict';

  var mq = global.matchMedia ? global.matchMedia('(prefers-reduced-motion: reduce)') : null;
  var reduced = !!(mq && mq.matches);
  if (mq && mq.addEventListener) {
    mq.addEventListener('change', function (e) { reduced = !!e.matches; });
  }

  // ---- 缓动（与 style.css 的 --ease-spring / --ease-silk / --ease-breath 同一手感） ----
  function bezier(x1, y1, x2, y2) {
    return function (t) {
      if (t <= 0) return 0;
      if (t >= 1) return 1;
      var cx = 3 * x1, bx = 3 * (x2 - x1) - cx, ax = 1 - cx - bx;
      var cy = 3 * y1, by = 3 * (y2 - y1) - cy, ay = 1 - cy - by;
      var x = t, i, d, xd;
      for (i = 0; i < 8; i++) {
        xd = ((ax * x + bx) * x + cx) * x - t;
        if (Math.abs(xd) < 1e-5) break;
        d = (3 * ax * x + 2 * bx) * x + cx;
        if (Math.abs(d) < 1e-6) break;
        x -= xd / d;
      }
      return ((ay * x + by) * x + cy) * x;
    };
  }
  var ease = {
    spring: bezier(0.16, 1, 0.3, 1),
    silk: bezier(0.22, 1, 0.36, 1),
    breath: bezier(0.45, 0.05, 0.55, 0.95),
    out: function (t) { return 1 - Math.pow(1 - t, 3); }
  };

  // ---- 共享 rAF 循环：页面隐藏时自动停表，不空转 ----
  var subs = [];
  var raf = 0;
  function tick(now) {
    raf = 0;
    if (document.hidden) return;                 // 隐藏时不推进，回来时由调用方重排
    var list = subs.slice();
    for (var i = 0; i < list.length; i++) {
      try { list[i](now); } catch (e) { /* 单个动画出错不影响其它 */ }
    }
    if (subs.length) schedule();
  }
  function schedule() { if (!raf && !document.hidden) raf = requestAnimationFrame(tick); }
  function onFrame(fn) {
    subs.push(fn);
    schedule();
    return function off() {
      var i = subs.indexOf(fn);
      if (i >= 0) subs.splice(i, 1);
    };
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) schedule(); });

  function wait(ms) {
    return new Promise(function (resolve) {
      if (reduced || !(ms > 0)) { resolve(); return; }
      setTimeout(resolve, ms);
    });
  }

  function el(node) {
    if (!node) return null;
    return typeof node === 'string' ? document.querySelector(node) : node;
  }

  // ---- 入场：淡入 + 位移 + 去模糊 ----
  function reveal(node, opts) {
    var target = el(node);
    if (!target) return Promise.resolve();
    var o = opts || {};
    var y = o.y == null ? 14 : o.y;
    var dur = o.duration == null ? 620 : o.duration;
    var delay = o.delay || 0;
    if (reduced) {
      target.style.opacity = '';
      target.style.transform = '';
      target.style.filter = '';
      target.style.transition = '';
      target.style.willChange = '';
      return Promise.resolve();
    }
    target.style.willChange = 'transform, opacity, filter';
    target.style.opacity = '0';
    target.style.transform = 'translate3d(0,' + y + 'px,0)';
    if (o.blur !== false) target.style.filter = 'blur(' + (o.blurPx == null ? 6 : o.blurPx) + 'px)';
    return wait(delay).then(function () {
      return new Promise(function (resolve) {
        var done = false;
        function finish() {
          if (done) return;
          done = true;
          target.removeEventListener('transitionend', finish);
          target.style.opacity = '';
          target.style.transform = '';
          target.style.transition = '';
          target.style.willChange = '';
          target.style.filter = '';
          resolve();
        }
        target.addEventListener('transitionend', finish);
        target.style.transition = 'opacity ' + dur + 'ms var(--ease-spring, cubic-bezier(.16,1,.3,1)), ' +
          'transform ' + dur + 'ms var(--ease-spring, cubic-bezier(.16,1,.3,1)), ' +
          'filter ' + Math.round(dur * 0.7) + 'ms var(--ease-silk, cubic-bezier(.22,1,.36,1))';
        requestAnimationFrame(function () {
          target.style.opacity = '1';
          target.style.transform = 'translate3d(0,0,0)';
          target.style.filter = 'blur(0px)';
        });
        setTimeout(finish, dur + 120);          // 兜底：transitionend 丢失也不卡流程
      });
    });
  }

  // ---- 错峰入场 ----
  function stagger(container, opts) {
    var root = el(container);
    if (!root) return Promise.resolve();
    var o = opts || {};
    var nodes = o.selector ? Array.prototype.slice.call(root.querySelectorAll(o.selector)) : Array.prototype.slice.call(root.children);
    var step = o.step == null ? 60 : o.step;
    var jobs = nodes.map(function (n, i) {
      return reveal(n, { delay: (o.delay || 0) + i * step, y: o.y, duration: o.duration, blur: o.blur });
    });
    return Promise.all(jobs);
  }

  // ---- 数字落卡 ----
  function fmt(v, decimals, sep) {
    var s = (Number(v) || 0).toFixed(decimals);
    if (!sep) return s;
    var parts = s.split('.');
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, sep);
    return parts.join('.');
  }
  function countUp(node, to, opts) {
    var target = el(node);
    if (!target) return Promise.resolve();
    var o = opts || {};
    var decimals = o.decimals == null ? 0 : o.decimals;
    var dur = o.duration == null ? 900 : o.duration;
    var from = o.from == null ? 0 : o.from;
    var prefix = o.prefix || '';
    var suffix = o.suffix || '';
    var sep = o.separator == null ? ',' : o.separator;
    function put(v) { target.textContent = prefix + fmt(v, decimals, sep) + suffix; }
    if (reduced) { put(to); return Promise.resolve(); }
    return new Promise(function (resolve) {
      var t0 = 0;
      var off = onFrame(function (now) {
        if (!t0) t0 = now;
        var p = Math.min(1, (now - t0) / dur);
        put(from + (to - from) * ease.out(p));
        if (p >= 1) { off(); put(to); resolve(); }
      });
    });
  }

  // ---- 弹性缩放（印章 / 徽章 / 命中高亮） ----
  function springTo(node, opts) {
    var target = el(node);
    if (!target) return Promise.resolve();
    var o = opts || {};
    var from = o.from == null ? 0.72 : o.from;
    var to = o.to == null ? 1 : o.to;
    var dur = o.duration == null ? 520 : o.duration;
    if (reduced) {
      if (to === 1) { target.style.transform = ''; target.style.opacity = ''; }
      else { target.style.transform = 'scale(' + to + ')'; target.style.opacity = '1'; }
      return Promise.resolve();
    }
    return new Promise(function (resolve) {
      var t0 = 0;
      var off = onFrame(function (now) {
        if (!t0) t0 = now;
        var p = Math.min(1, (now - t0) / dur);
        var k = ease.spring(p);
        target.style.transform = 'scale(' + (from + (to - from) * k) + ')';
        target.style.opacity = String(Math.min(1, p * 2.2));
        if (p >= 1) {
          off();
          if (to === 1) { target.style.transform = ''; target.style.opacity = ''; }
          else { target.style.transform = 'scale(' + to + ')'; target.style.opacity = '1'; }
          resolve();
        }
      });
    });
  }

  // ---- 证据链高亮：一次呼吸脉冲 ----
  function pulse(node, opts) {
    var target = el(node);
    if (!target) return Promise.resolve();
    var o = opts || {};
    var dur = o.duration == null ? 700 : o.duration;
    if (reduced) return Promise.resolve();
    var cls = o.className || 'v8-pulse';
    target.classList.add(cls);
    return wait(dur).then(function () { target.classList.remove(cls); });
  }

  // ---- 打字机 ----
  function type(node, text, opts) {
    var target = el(node);
    if (!target) return Promise.resolve();
    var o = opts || {};
    var cps = o.cps == null ? 28 : o.cps;
    var str = String(text == null ? '' : text);
    var cancelled = false;
    var p = new Promise(function (resolve) {
      if (reduced || !str) { target.textContent = str; resolve(); return; }
      var i = 0;
      var last = 0;
      var off = onFrame(function (now) {
        if (cancelled) { off(); resolve(); return; }
        if (!last) last = now;
        var step = Math.max(1, Math.floor(((now - last) / 1000) * cps));
        if (now - last >= 1000 / cps) {
          last = now;
          i = Math.min(str.length, i + step);
          target.textContent = str.slice(0, i);
        }
        if (i >= str.length) { off(); resolve(); }
      });
    });
    p.cancel = function () { cancelled = true; };
    return p;
  }

  // ---- 弹层入场：缩放 + 淡入（⌘K 命令面板 / 「⋯」菜单 / 模态框统一走这里） ----
  function popIn(node, opts) {
    var target = el(node);
    if (!target) return Promise.resolve();
    var o = opts || {};
    var dur = o.duration == null ? 320 : o.duration;
    var scale = o.scale == null ? 0.94 : o.scale;
    var shift = o.origin === 'top' ? -8 : (o.origin === 'bottom' ? 8 : 0);
    if (reduced) {
      target.style.opacity = '';
      target.style.transform = '';
      target.style.transition = '';
      target.style.transformOrigin = '';
      target.style.willChange = '';
      return Promise.resolve();
    }
    target.style.willChange = 'transform, opacity';
    target.style.transformOrigin = o.origin === 'top' ? '50% 0%' : (o.origin === 'bottom' ? '50% 100%' : '50% 50%');
    target.style.opacity = '0';
    target.style.transform = 'translate3d(0,' + shift + 'px,0) scale(' + scale + ')';
    return new Promise(function (resolve) {
      var done = false;
      function finish() {
        if (done) return;
        done = true;
        target.removeEventListener('transitionend', finish);
        target.style.opacity = '';
        target.style.transform = '';
        target.style.transition = '';
        target.style.transformOrigin = '';
        target.style.willChange = '';
        resolve();
      }
      target.addEventListener('transitionend', finish);
      target.style.transition = 'opacity ' + dur + 'ms var(--ease-spring, cubic-bezier(.16,1,.3,1)), ' +
        'transform ' + dur + 'ms var(--ease-spring, cubic-bezier(.16,1,.3,1))';
      requestAnimationFrame(function () {
        target.style.opacity = '1';
        target.style.transform = 'translate3d(0,0,0) scale(1)';
      });
      setTimeout(finish, dur + 120);            // 兜底：transitionend 丢失也不卡流程
    });
  }

  // ---- SVG 曲线绘入（stroke-dashoffset + 面积淡入，供驾驶舱趋势图使用） ----
  function drawStroke(svgNode, opts) {
    var svg = el(svgNode);
    if (!svg) return Promise.resolve();
    var o = opts || {};
    var dur = o.duration == null ? 820 : o.duration;
    var step = o.stagger == null ? 110 : o.stagger;
    var delay0 = o.delay || 0;
    var paths = Array.prototype.slice.call(
      svg.querySelectorAll(o.selector || 'path[stroke]:not([stroke="none"]), polyline[stroke]:not([stroke="none"])')
    );
    var fills = Array.prototype.slice.call(svg.querySelectorAll('path[fill^="url("]'));
    var dots = Array.prototype.slice.call(svg.querySelectorAll('circle[stroke]:not(#tHovB):not(#tHovS)'));
    var clearPath = function (p) {
      p.style.strokeDasharray = '';
      p.style.strokeDashoffset = '';
      p.style.transition = '';
      p.style.willChange = '';
    };
    var clearSimple = function (n) {
      n.style.opacity = '';
      n.style.transform = '';
      n.style.transition = '';
      n.style.willChange = '';
    };
    if (reduced) {
      paths.forEach(clearPath);
      fills.forEach(clearSimple);
      dots.forEach(clearSimple);
      return Promise.resolve();
    }
    var jobs = paths.map(function (p, i) {
      var len = 0;
      try { len = typeof p.getTotalLength === 'function' ? p.getTotalLength() : 0; } catch (_) { len = 0; }
      if (!len || !isFinite(len)) return Promise.resolve();
      p.style.willChange = 'stroke-dashoffset';
      p.style.strokeDasharray = String(len);
      p.style.strokeDashoffset = String(len);
      return wait(delay0 + i * step).then(function () {
        return new Promise(function (resolve) {
          var done = false;
          function finish() {
            if (done) return;
            done = true;
            p.removeEventListener('transitionend', finish);
            clearPath(p);
            resolve();
          }
          p.addEventListener('transitionend', finish);
          p.style.transition = 'stroke-dashoffset ' + dur + 'ms var(--ease-silk, cubic-bezier(.22,1,.36,1))';
          requestAnimationFrame(function () {
            p.style.strokeDashoffset = '0';
          });
          setTimeout(finish, dur + 160);
        });
      });
    });
    fills.forEach(function (f, i) {
      f.style.opacity = '0';
      wait(delay0 + i * step + Math.round(dur * 0.25)).then(function () {
        var done = false;
        function finish() {
          if (done) return;
          done = true;
          f.removeEventListener('transitionend', finish);
          clearSimple(f);
        }
        f.addEventListener('transitionend', finish);
        f.style.transition = 'opacity ' + Math.round(dur * 0.55) + 'ms var(--ease-silk, cubic-bezier(.22,1,.36,1))';
        requestAnimationFrame(function () { f.style.opacity = '1'; });
        setTimeout(finish, Math.round(dur * 0.55) + 160);
      });
    });
    dots.forEach(function (d, i) {
      d.style.opacity = '0';
      wait(delay0 + Math.round(dur * 0.45) + (i % 8) * 35).then(function () {
        var done = false;
        function finish() {
          if (done) return;
          done = true;
          d.removeEventListener('transitionend', finish);
          clearSimple(d);
        }
        d.addEventListener('transitionend', finish);
        d.style.transition = 'opacity 260ms var(--ease-spring, cubic-bezier(.16,1,.3,1))';
        requestAnimationFrame(function () { d.style.opacity = '1'; });
        setTimeout(finish, 400);
      });
    });
    return Promise.all(jobs);
  }

  // ---- 串行编排（可取消） ----
  function sequence(steps) {
    var cancelled = false;
    var run = Promise.resolve();
    (steps || []).forEach(function (step) {
      run = run.then(function () {
        if (cancelled) return null;
        var r = typeof step === 'function' ? step() : step;
        return r && typeof r.then === 'function' ? r : null;
      });
    });
    var out = run.then(function () { return !cancelled; });
    out.cancel = function () { cancelled = true; };
    return out;
  }

  global.V8Motion = {
    version: '1.2',
    get reduced() { return reduced; },
    ease: ease,
    onFrame: onFrame,
    wait: wait,
    reveal: reveal,
    stagger: stagger,
    countUp: countUp,
    springTo: springTo,
    pulse: pulse,
    type: type,
    popIn: popIn,
    drawStroke: drawStroke,
    sequence: sequence
  };
})(window);
