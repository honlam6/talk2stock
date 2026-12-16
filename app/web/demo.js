/* demo.js — 演示舞台（/demo）：五幕叙事编排（提问 → 理解 → 取证 → 汇总 → 收尾）
 *
 * 数据源（硬约束：绝不把回放伪装成实时）：
 *   实时  POST /api/ask/stream（SSE：start / run_start / route_decision / span_start / action /
 *         step / span_end / verify_done / done；trace 全量按需走 GET /api/v2/traces/<id>，本页不拉全量）
 *   回放  window.DEMO_REPLAY（eval/results 真实录制）。仅当实时不可用（断网 / 超时 / 报错 /
 *         模型未配置 / done.ok=false）时自动切入，顶栏徽章与结论来源行明确标注「回放 · 真实录制」。
 *
 * 五幕 × V8Motion 原语（全站唯一动效语言，见 motion.js）：
 *   一 提问：reveal（缎带入场）+ type（打字机逐字）+ 光标呼吸（CSS opacity）
 *   二 理解：reveal（意图节点错峰入场）+ springTo（节点点亮）+ 画布经线光点（onFrame）
 *   三 取证：reveal（证据卡）+ stagger（observation 数据行逐行）+ countUp（关键数字）+ 画布光束/涟漪
 *   四 汇总：reveal（结论卡）+ countUp（数字落卡）+ 画布凝聚粒子 + springTo（接地印章盖下）
 *   五 收尾：reveal（一句话结论）+ stagger（下一问词条：只填入输入框，绝不自动提交）
 *
 * 纪律：只读演示，不写库不提交；无 data-send；无原生弹框；页面隐藏自动停表；
 *       prefers-reduced-motion 直落静态终态；DOM 动画只动 transform / opacity / filter。
 */
(function () {
  'use strict';

  var M = window.V8Motion;
  var R = window.DEMO_REPLAY || null;

  // ---------- DOM ----------
  function $(id) { return document.getElementById(id); }
  var el = {
    main: $('demoMain'), bgCv: $('demoBgCanvas'), fxCv: $('demoFxCanvas'),
    topbar: document.querySelector('.demo-topbar'),
    actRail: $('actRail'), modeBadge: $('modeBadge'), btnSpeed: $('btnSpeed'),
    ribbon: $('questionRibbon'), qSource: $('qSource'), qText: $('qText'), qCursor: $('qCursor'),
    astro: $('astroArea'), hub: $('hubNode'), hubStatus: $('hubStatus'),
    actCaption: $('actCaption'), actTitle: $('actTitle'), actSub: $('actSub'),
    evScroll: $('evidenceScroll'), evList: $('evidenceList'), evCount: $('evCount'), verifyPill: $('verifyPill'),
    verdict: $('verdictCard'), verdictFigs: $('verdictFigs'), verdictBody: $('verdictBody'),
    draftChip: $('draftChip'), provenance: $('provenance'), seal: $('seal'), sealInner: document.querySelector('#seal .seal-inner'),
    coda: $('codaBar'), codaText: $('codaText'), suggest: $('suggestChips'),
    scriptChips: $('scriptChips'), freeForm: $('quickAskForm'), quickInput: $('quickInput'),
    btnAuto: $('btnAutoPlay'), toastHost: $('toastHost'), debugBox: $('debugBox')
  };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  // 资源守卫：motion.js / demo-replay.js 未加载时不启动舞台
  if (!window.V8Motion || !window.DEMO_REPLAY) {
    var mb0 = document.getElementById('modeBadge');
    if (mb0) { mb0.className = 'mode-badge is-offline'; mb0.textContent = '资源缺失'; }
    return;
  }

  // ---------- 全局状态 ----------
  var speed = 1;                       // 演示节奏倍率（×0.75 / ×1 / ×1.5）
  var forceReplay = /[?&]mode=replay/.test(location.search);
  var userTouched = false;
  var currentToken = null;
  var lastLiveOk = true;               // 自动连播时：一旦实时失败，后续连播直接走回放，避免反复等超时
  var evidenceCount = 0;

  function sleep(ms) { return M.wait(Math.max(0, ms / speed)); }
  function newToken() { return { c: false, onCancel: null }; }
  function ck(token) { if (token && token.c) throw { cancelled: true }; }
  function cancelType(p) { try { if (p && p.cancel) p.cancel(); } catch (_) {} }

  // ---------- Toast（自绘，无原生弹框） ----------
  function toast(msg, isWarn) {
    var t = document.createElement('div');
    t.className = 'toast' + (isWarn ? ' is-rust' : '');
    t.textContent = msg;
    el.toastHost.appendChild(t);
    while (el.toastHost.children.length > 3) el.toastHost.removeChild(el.toastHost.firstChild);
    setTimeout(function () {
      t.style.transition = 'opacity 0.4s, transform 0.4s';
      t.style.opacity = '0';
      t.style.transform = 'translateY(-6px)';
      setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 450);
    }, 3600);
  }

  // ---------- 顶栏：模式徽章 / 五幕轨 / 幕间字幕 ----------
  function setBadge(cls, text, title) {
    el.modeBadge.className = 'mode-badge ' + cls;
    el.modeBadge.textContent = text;
    if (title) el.modeBadge.title = title;
  }
  function setAct(n) {
    Array.prototype.forEach.call(el.actRail.children, function (li) {
      var a = parseInt(li.getAttribute('data-act'), 10);
      li.classList.toggle('is-done', a < n);
      li.classList.toggle('is-now', a === n);
    });
  }
  function setCaption(title, sub) {
    el.actTitle.textContent = title;
    el.actSub.textContent = sub || '';
    el.actCaption.classList.remove('cap-flash');
    void el.actCaption.offsetWidth;
    el.actCaption.classList.add('cap-flash');
  }
  function setHub(s) { el.hubStatus.textContent = s; }

  // ---------- 方向模型：意图拆解（第二幕） ----------
  var DIR_META = {
    inventory: { label: '库存盘点', icon: '❖', hint: '查商品库存与仓位' },
    finance:   { label: '往来资金', icon: '❍', hint: '查应收应付与欠款' },
    report:    { label: '经营报表', icon: '◫', hint: '汇总采销与现金流' },
    master:    { label: '商品档案', icon: '▤', hint: '查商品与往来单位' },
    bills:     { label: '单据流水', icon: '▦', hint: '查历史单据' },
    draft:     { label: '起草单据', icon: '✎', hint: '只起草，待人工确认' },
    edge:      { label: '范围核对', icon: '◇', hint: '确认是否在业务范围' },
    data:      { label: '数据底座', icon: '⚙', hint: '只读查询明细' }
  };
  var TOOL_DIR = {
    stock_query: 'inventory', low_stock: 'inventory', stock_value: 'inventory', stock_trace: 'inventory', stock_warning_detail: 'inventory', erp_inventory: 'inventory',
    debts: 'finance', financial_bills: 'finance', account_balance: 'finance', party_statement: 'finance', unpaid_bills: 'finance', erp_finance: 'finance',
    report_official: 'report', month_stats: 'report', today_stats: 'report', ops_summary: 'report', procurement_suggest: 'report', erp_report: 'report',
    master_search: 'master', master_count: 'master', erp_master: 'master',
    query_bills: 'bills', recent_bills: 'bills', bill_detail: 'bills', sales_orders: 'bills', purchase_orders: 'bills', order_fulfillment: 'bills',
    draft_bill: 'draft',
    sql_query: 'data', db_schema: 'data', search_docs: 'data', search_history: 'data'
  };
  function classifyDirs(text) {
    var dirs = [];
    function add(d) { if (dirs.indexOf(d) < 0) dirs.push(d); }
    var t = String(text || '');
    if (/库存|还有多少|剩多少|有多少|有货|货吗|存货|缺货|多少瓶|多少箱|多少件|还剩/.test(t)) add('inventory');
    if (/欠|应收|应付|款|结清|对账|账龄/.test(t) || (/钱/.test(t) && !/多少钱/.test(t))) add('finance');
    if (/今天|本月|经营|卖了|买了|收入|报表|概况|情况|流水|毛利|货值/.test(t)) add('report');
    if (/起草|记一笔|开单|下一单|补货单|采购单|销售单|请购|帮(我)?记/.test(t)) add('draft');
    if (/有没有|叫|什么商品|档案|新建/.test(t)) add('master');
    if (/天气|新闻|股票|写诗|无聊|讲个笑话/.test(t)) add('edge');
    if (!dirs.length) add('report');
    return dirs.slice(0, 4);
  }

  var DIR = (function () {
    var nodes = [];
    var provider = null;
    function get(key) {
      for (var i = 0; i < nodes.length; i++) if (nodes[i].key === key) return nodes[i];
      var meta = DIR_META[key] || { label: key, icon: '◆', hint: '' };
      var div = document.createElement('div');
      div.className = 'dir-node';
      div.innerHTML = '<div class="dir-inner"><span class="dir-ring">' + meta.icon + '</span>' +
        '<span class="dir-name">' + esc(meta.label) + '</span><span class="dir-state">待查</span></div>';
      el.astro.appendChild(div);
      var n = { key: key, label: meta.label, el: div, stateEl: div.querySelector('.dir-state'), state: 'idle', count: 0 };
      nodes.push(n);
      placeAll();
      return n;
    }
    function placeAll() {
      var r = el.astro.getBoundingClientRect();
      if (r.width < 40) return;
      var cx = r.width / 2, cy = r.height / 2;
      var rx = Math.min(r.width * 0.35, 330), ry = Math.min(r.height * 0.33, 190);
      var N = nodes.length;
      nodes.forEach(function (n, i) {
        var a = N === 1 ? -Math.PI / 2 : (-Math.PI * 0.88) + (Math.PI * 0.76) * (i / (N - 1));
        n.el.style.left = (cx + Math.cos(a) * rx) + 'px';
        n.el.style.top = (cy + Math.sin(a) * ry) + 'px';
      });
      if (provider) provider();
    }
    function activate(n, text) {
      n.el.classList.add('is-active');
      n.el.classList.remove('is-done');
      n.state = 'active';
      n.stateEl.textContent = text || '调查中';
    }
    function markDone(n) {
      n.el.classList.remove('is-active');
      n.el.classList.add('is-done');
      n.state = 'done';
      n.count++;
      n.stateEl.textContent = '完成 ' + n.count + ' 条';
    }
    function reset() { nodes.forEach(function (n) { n.el.remove(); }); nodes.length = 0; }
    function all() { return nodes.slice(); }
    return { get: get, ensureNodes: function (dirs) { var out = dirs.map(get); placeAll(); return out; }, placeAll: placeAll, activate: activate, markDone: markDone, reset: reset, all: all, forTool: function (t) { return TOOL_DIR[t] || 'data'; }, setProvider: function (fn) { provider = fn; } };
  })();

  // ---------- 双层画布：星盘背景 + 取证特效（继承 stage.html 的墨金手感） ----------
  var FX = (function () {
    var bg = el.bgCv.getContext('2d');
    var fx = el.fxCv.getContext('2d');
    var TIER_LOW = (navigator.hardwareConcurrency || 8) <= 4 || window.innerWidth < 700;
    var MOTE_N = TIER_LOW ? 14 : 30;
    var COND_N = TIER_LOW ? 34 : 84;
    var motes = [], beams = [], ripples = [], sparks = [], conds = [];
    var dpr = 1, W = 0, H = 0, running = false, last = 0;
    var gaps = [];
    var perf = { p95: 0, fps: 0, lastLog: 0, lastUi: 0 };

    function resize() {
      var r = el.main.getBoundingClientRect();
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      W = Math.max(1, Math.round(r.width));
      H = Math.max(1, Math.round(r.height));
      [el.bgCv, el.fxCv].forEach(function (cv) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); });
      bg.setTransform(dpr, 0, 0, dpr, 0, 0);
      fx.setTransform(dpr, 0, 0, dpr, 0, 0);
      seedMotes();
      if (M.reduced) staticFrame();
    }
    function seedMotes() {
      motes = [];
      for (var i = 0; i < MOTE_N; i++) {
        motes.push({ x: Math.random(), y: Math.random(), r: 0.8 + Math.random() * 1.8, vx: (Math.random() - 0.5) * 0.006, vy: -0.003 - Math.random() * 0.007, ph: Math.random() * 6.283 });
      }
    }
    function relCenter(node) {
      var r = el.main.getBoundingClientRect();
      var e = node.getBoundingClientRect();
      return { x: e.left - r.left + e.width / 2, y: e.top - r.top + e.height / 2, w: e.width, h: e.height };
    }
    function cubic(p0, p1, p2, p3, t) {
      var u = 1 - t;
      return {
        x: u * u * u * p0.x + 3 * u * u * t * p1.x + 3 * u * t * t * p2.x + t * t * t * p3.x,
        y: u * u * u * p0.y + 3 * u * u * t * p1.y + 3 * u * t * t * p2.y + t * t * t * p3.y
      };
    }
    function easeInOut(t) { return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2; }
    function easeOut(t) { return 1 - Math.pow(1 - t, 4); }

    function beamEl(fromEl, toEl, dur, alert) { if (M.reduced) return; beamPt(relCenter(fromEl), relCenter(toEl), dur, alert); }
    function beamPt(a, b, dur, alert) {
      var midY = a.y + (b.y - a.y) * 0.45;
      beams.push({ p0: { x: a.x, y: a.y }, p1: { x: a.x, y: midY }, p2: { x: b.x, y: midY }, p3: { x: b.x, y: b.y }, age: 0, dur: dur || 0.9, alert: !!alert });
    }
    function rippleAt(node, alert) {
      if (M.reduced) return;
      var c = relCenter(node);
      ripples.push({ x: c.x, y: c.y, r0: 16, r1: alert ? 230 : 150, age: 0, dur: 1.05, alert: !!alert });
    }
    function condense(fromEls, toEl) {
      if (M.reduced) return;
      var to = relCenter(toEl);
      (fromEls || []).forEach(function (fe) {
        var b = relCenter(fe);
        var n = Math.max(8, Math.round(COND_N / Math.max(1, fromEls.length)));
        for (var i = 0; i < n; i++) {
          conds.push({
            sx: b.x + (Math.random() - 0.5) * Math.min(b.w * 0.82, 430),
            sy: b.y + (Math.random() - 0.5) * Math.min(b.h * 0.8, 60),
            tx: to.x + (Math.random() - 0.5) * 30, ty: to.y + (Math.random() - 0.5) * 30,
            ang: Math.random() * 6.283, spin: (Math.random() > 0.5 ? 1 : -1) * (1.7 + Math.random() * 2.2),
            amp: 14 + Math.random() * 40, size: 1.5 + Math.random() * 2.3,
            age: 0, dur: 1.1 + Math.random() * 0.5, jade: Math.random() < 0.22
          });
        }
      });
    }
    function burst(node, alert) {
      if (M.reduced) return;
      var c = relCenter(node);
      var n = TIER_LOW ? 12 : 26;
      for (var i = 0; i < n; i++) {
        var a = Math.random() * 6.283, sp = 60 + Math.random() * 150;
        sparks.push({ x: c.x, y: c.y, vx: Math.cos(a) * sp, vy: Math.sin(a) * sp, size: 1.4 + Math.random() * 2.2, age: 0, dur: 0.6 + Math.random() * 0.5, jade: !alert && Math.random() < 0.35 });
      }
    }

    function drawBg(now, dt) {
      bg.clearRect(0, 0, W, H);
      if (W < 10) return;
      var hub = relCenter(el.hub);
      var base = Math.min(W, H);
      var rings = [0.16, 0.26, 0.38, 0.52];
      rings.forEach(function (k, i) {
        bg.beginPath();
        bg.arc(hub.x, hub.y, base * k, 0, Math.PI * 2);
        bg.strokeStyle = 'rgba(196, 155, 59, ' + (0.15 - i * 0.028).toFixed(3) + ')';
        bg.lineWidth = i === 0 ? 1.1 : 0.8;
        if (i % 2 === 1) bg.setLineDash([4, 7]); else bg.setLineDash([]);
        bg.stroke();
      });
      bg.setLineDash([]);
      // 旋转罗盘刻度
      bg.save();
      bg.translate(hub.x, hub.y);
      bg.rotate(now * 0.00008);
      for (var k = 0; k < 36; k++) {
        var a = (k / 36) * Math.PI * 2;
        var inner = k % 3 === 0 ? base * 0.252 : base * 0.256;
        var outer = base * 0.263;
        bg.beginPath();
        bg.moveTo(Math.cos(a) * inner, Math.sin(a) * inner);
        bg.lineTo(Math.cos(a) * outer, Math.sin(a) * outer);
        bg.strokeStyle = 'rgba(196, 155, 59, ' + (k % 3 === 0 ? 0.26 : 0.13).toFixed(3) + ')';
        bg.lineWidth = k % 3 === 0 ? 1.2 : 0.7;
        bg.stroke();
      }
      bg.restore();
      // 经线：中枢 → 意图节点（含沿线光点）
      var list = DIR.all();
      list.forEach(function (n, idx) {
        var t = relCenter(n.el);
        var isActive = n.state !== 'idle';
        var isDone = n.state === 'done';
        var lineAlpha = n.state === 'idle' ? 0.16 : (isDone ? 0.5 : 0.62);
        var rgb = isDone && n.state === 'done' ? '23, 104, 74' : '196, 155, 59';
        var midY = hub.y + (t.y - hub.y) * 0.45;
        var p0 = { x: hub.x, y: hub.y }, p1 = { x: hub.x, y: midY }, p2 = { x: t.x, y: midY }, p3 = { x: t.x, y: t.y };
        bg.save();
        bg.beginPath();
        bg.moveTo(p0.x, p0.y);
        bg.bezierCurveTo(p1.x, p1.y, p2.x, p2.y, p3.x, p3.y);
        bg.strokeStyle = 'rgba(' + rgb + ', ' + lineAlpha.toFixed(3) + ')';
        bg.lineWidth = isActive ? 1.8 : 1.0;
        bg.stroke();
        if (isActive) {
          var mt = (now * 0.00016 * (isDone ? 0.6 : 1) + idx * 0.13) % 1;
          var pt = cubic(p0, p1, p2, p3, mt);
          var dA = Math.sin(mt * Math.PI) * 0.85;
          var g = bg.createRadialGradient(pt.x, pt.y, 0, pt.x, pt.y, isDone ? 5 : 6.5);
          g.addColorStop(0, 'rgba(255, 252, 240, ' + dA.toFixed(3) + ')');
          g.addColorStop(0.45, 'rgba(' + rgb + ', ' + (dA * 0.85).toFixed(3) + ')');
          g.addColorStop(1, 'rgba(' + rgb + ', 0)');
          bg.fillStyle = g;
          bg.beginPath();
          bg.arc(pt.x, pt.y, isDone ? 5 : 6.5, 0, Math.PI * 2);
          bg.fill();
        }
        bg.restore();
      });
      // 金尘
      motes.forEach(function (m) {
        m.x = (m.x + m.vx * dt + 1) % 1;
        m.y = (m.y + m.vy * dt + 1) % 1;
        var fl = 0.35 + 0.65 * (0.5 + 0.5 * Math.sin(now * 0.0014 + m.ph));
        bg.fillStyle = 'rgba(196, 155, 59, ' + (0.22 * fl).toFixed(3) + ')';
        bg.beginPath();
        bg.arc(m.x * W, m.y * H, m.r, 0, Math.PI * 2);
        bg.fill();
      });
    }

    function drawFx(now, dt) {
      fx.clearRect(0, 0, W, H);
      var i;
      for (i = ripples.length - 1; i >= 0; i--) {
        var r = ripples[i];
        r.age += dt;
        var p = Math.min(1, r.age / r.dur);
        var rad = r.r0 + (r.r1 - r.r0) * easeOut(p);
        var al = (1 - p) * 0.7;
        fx.beginPath();
        fx.arc(r.x, r.y, rad, 0, Math.PI * 2);
        fx.strokeStyle = (r.alert ? 'rgba(156, 63, 32, ' : 'rgba(196, 155, 59, ') + al.toFixed(3) + ')';
        fx.lineWidth = 2.6 * (1 - p * 0.5);
        fx.stroke();
        if (p >= 1) ripples.splice(i, 1);
      }
      for (i = beams.length - 1; i >= 0; i--) {
        var b = beams[i];
        b.age += dt;
        var bp = Math.min(1, b.age / b.dur);
        var headT = easeInOut(Math.min(1, bp * 1.2));
        var fade = bp > 0.7 ? 1 - (bp - 0.7) / 0.3 : 1;
        var rgb = b.alert ? '156, 63, 32' : '212, 168, 62';
        fx.save();
        fx.beginPath();
        for (var s = 0; s <= 36; s++) {
          var pt = cubic(b.p0, b.p1, b.p2, b.p3, (s / 36) * headT);
          if (s === 0) fx.moveTo(pt.x, pt.y); else fx.lineTo(pt.x, pt.y);
        }
        fx.strokeStyle = 'rgba(' + rgb + ', ' + (0.85 * fade).toFixed(3) + ')';
        fx.lineWidth = 3.4;
        if (!TIER_LOW) { fx.shadowColor = b.alert ? 'rgba(156, 63, 32, 0.75)' : 'rgba(224, 184, 80, 0.85)'; fx.shadowBlur = 16; }
        fx.lineCap = 'round';
        fx.stroke();
        var head = cubic(b.p0, b.p1, b.p2, b.p3, headT);
        var g = fx.createRadialGradient(head.x, head.y, 0, head.x, head.y, 18);
        g.addColorStop(0, 'rgba(255, 253, 245, ' + (0.95 * fade).toFixed(3) + ')');
        g.addColorStop(0.35, 'rgba(' + rgb + ', ' + (0.8 * fade).toFixed(3) + ')');
        g.addColorStop(1, 'rgba(196, 155, 59, 0)');
        fx.fillStyle = g;
        fx.beginPath();
        fx.arc(head.x, head.y, 18, 0, Math.PI * 2);
        fx.fill();
        fx.restore();
        if (bp >= 1) beams.splice(i, 1);
      }
      for (i = conds.length - 1; i >= 0; i--) {
        var c = conds[i];
        c.age += dt;
        var cp = Math.min(1, c.age / c.dur);
        var e = easeInOut(cp);
        var swirl = (1 - e) * c.amp;
        var ang = c.ang + e * c.spin;
        var cx = c.sx + (c.tx - c.sx) * e + Math.cos(ang) * swirl;
        var cy = c.sy + (c.ty - c.sy) * e + Math.sin(ang) * swirl;
        var alpha = cp < 0.14 ? cp / 0.14 : (cp > 0.86 ? (1 - cp) / 0.14 : 1);
        var crgb = c.jade ? '23, 104, 74' : '218, 176, 70';
        var cg = fx.createRadialGradient(cx, cy, 0, cx, cy, c.size * 3.2);
        cg.addColorStop(0, 'rgba(255, 253, 245, ' + (alpha * 0.95).toFixed(3) + ')');
        cg.addColorStop(0.45, 'rgba(' + crgb + ', ' + (alpha * 0.85).toFixed(3) + ')');
        cg.addColorStop(1, 'rgba(196, 155, 59, 0)');
        fx.fillStyle = cg;
        fx.beginPath();
        fx.arc(cx, cy, c.size * 3.2, 0, Math.PI * 2);
        fx.fill();
        if (cp >= 1) conds.splice(i, 1);
      }
      for (i = sparks.length - 1; i >= 0; i--) {
        var sp = sparks[i];
        sp.age += dt;
        var sp2 = Math.min(1, sp.age / sp.dur);
        sp.x += sp.vx * dt; sp.y += sp.vy * dt;
        fx.fillStyle = (sp.jade ? 'rgba(23, 104, 74, ' : 'rgba(218, 176, 70, ') + ((1 - sp2) * 0.85).toFixed(3) + ')';
        fx.beginPath();
        fx.arc(sp.x, sp.y, sp.size * (1 - sp2 * 0.4), 0, Math.PI * 2);
        fx.fill();
        if (sp2 >= 1) sparks.splice(i, 1);
      }
    }

    function record(now) {
      if (last && now > last) {
        gaps.push(now - last);
        if (gaps.length > 600) gaps.shift();
        var sorted = gaps.slice().sort(function (a, b) { return a - b; });
        perf.p95 = sorted[Math.min(sorted.length - 1, Math.max(0, Math.floor(sorted.length * 0.95) - 1))] || 0;
        var avg = sorted.reduce(function (a, b) { return a + b; }, 0) / Math.max(1, sorted.length);
        perf.fps = avg > 0 ? Math.min(240, 1000 / avg) : 0;
        if (now - perf.lastLog > 5000) {
          perf.lastLog = now;
          console.log('[demo] rAF 间隔 P95 = ' + perf.p95.toFixed(1) + 'ms · 帧率≈' + perf.fps.toFixed(0) + 'fps · 档位 ' + (TIER_LOW ? 'low' : 'high'));
        }
        if (el.debugBox && !el.debugBox.hidden && now - perf.lastUi > 500) {
          perf.lastUi = now;
          el.debugBox.textContent = 'rAF P95 ' + perf.p95.toFixed(1) + 'ms · ≈' + perf.fps.toFixed(0) + 'fps · ' + (TIER_LOW ? 'low' : 'high') + ' tier · 粒子 ' + (motes.length + conds.length + sparks.length + beams.length + ripples.length);
        }
      }
    }
    function loop(now) {
      if (document.hidden) { running = false; last = 0; return; }
      var dt = Math.min(0.05, last ? (now - last) / 1000 : 0.016);
      record(now);
      last = now;
      drawBg(now, dt);
      drawFx(now, dt);
      requestAnimationFrame(loop);
    }
    function start() {
      if (running || M.reduced || document.hidden) return;
      running = true; last = 0;
      requestAnimationFrame(loop);
    }
    function staticFrame() { try { drawBg(performance.now(), 0); } catch (_) {} }
    function clear() { beams.length = 0; ripples.length = 0; sparks.length = 0; conds.length = 0; }
    document.addEventListener('visibilitychange', function () { if (!document.hidden) start(); });
    window.addEventListener('resize', function () { resize(); DIR.placeAll(); });
    resize();
    return { resize: resize, start: start, staticFrame: staticFrame, clear: clear, beamEl: beamEl, beamPt: beamPt, rippleAt: rippleAt, condense: condense, burst: burst, relCenter: relCenter, perf: function () { return perf; } };
  })();

  DIR.setProvider(function () { /* 节点位置变化时无需额外处理，画布每帧读取 */ });
  FX.start();

  // ---------- 数字提取 / 观察行拆分 ----------
  function extractFigures(text, max) {
    var out = [], seen = {}, src = String(text || '');
    var re = /(-?\d[\d,]*(?:\.\d+)?)(\s*\**\s*(?:瓶|箱|件|元|笔|单|种|条|张|天|个|包))?/g;
    var m;
    while ((m = re.exec(src))) {
      var start = m.index;
      var before = src.slice(Math.max(0, start - 2), start);
      var after = src.slice(start + m[1].length, start + m[1].length + 6);
      if (/[\d*]\s*$/.test(before)) continue;
      if (/^\s*(ml|ML|L|l|kg|Kg|g)\b/.test(after)) continue;
      if (/^\s*[-–]\d/.test(after)) continue;
      var raw = m[1];
      var neg = raw.charAt(0) === '-';
      var v = parseFloat(raw.replace(/^-/, '').replace(/,/g, '')) * (neg ? -1 : 1);
      if (!isFinite(v)) continue;
      var unit = (m[2] || '').trim();
      if (!unit && v >= 1900 && v <= 2100) continue;
      var key = v + '|' + unit;
      if (seen[key]) continue;
      seen[key] = 1;
      var dec = 0;
      var dot = raw.indexOf('.');
      if (dot >= 0) dec = raw.length - dot - 1;
      out.push({ v: v, unit: unit, dec: Math.min(dec, 2), pos: start });
      if (out.length >= (max || 12)) break;
    }
    return out;
  }
  function pickEvidenceFigs(note) {
    var all = extractFigures(note, 14);
    if (!all.length) return [];
    var withU = all.filter(function (f) { return f.unit; });
    var out = [];
    function push(f) {
      if (!f) return;
      for (var i = 0; i < out.length; i++) { if (out[i].v === f.v && out[i].unit === f.unit) return; }
      if (out.length < 3) out.push(f);
    }
    if (withU.length) {
      push(withU[0]);
      // 「安全库存 / 缺口」之后的最后一个带单位数字（安全线 / 缺口常在句尾）
      if (/安全|缺口/.test(note)) {
        var idx = note.indexOf('安全');
        if (idx < 0) idx = note.indexOf('缺口');
        var afterU = all.filter(function (f) { return f.unit && f.pos > idx; });
        if (afterU.length) push(afterU[afterU.length - 1]);
      }
      var rest = withU.slice().sort(function (a, b) { return Math.abs(b.v) - Math.abs(a.v); });
      rest.forEach(push);
    } else {
      all.slice(0, 3).forEach(push);
    }
    return out.slice(0, 3);
  }
  function pickVerdictFigs(answer, data, gold) {
    if (gold && gold.length) {
      return gold.slice(0, 3).map(function (g) { return { v: g[1], unit: '', dec: (String(g[1]).split('.')[1] || '').length > 2 ? 2 : (String(g[1]).indexOf('.') >= 0 ? 2 : 0), label: exprLabel(g[0]) }; });
    }
    if (data && typeof data === 'object') {
      var keys = ['total', 'amount', 'balance', 'safe_stock'];
      var out = [];
      keys.forEach(function (k) {
        if (data[k] != null && isFinite(data[k]) && out.length < 2) {
          out.push({ v: data[k], unit: data.unit || '', dec: 0, label: k === 'total' ? '合计' : (k === 'safe_stock' ? '安全库存' : k) });
        }
      });
      if (out.length) return out;
    }
    var figs = extractFigures(answer, 14);
    var withU = figs.filter(function (f) { return f.unit; });
    var chosen = (withU.length ? withU : figs).slice(0, 3);
    return chosen.map(function (f) { f.label = ''; return f; });
  }
  function exprLabel(expr) {
    var s = String(expr || '');
    var fn = /^(\w+)\(/.exec(s);
    var m = /material=([^,)]+)/.exec(s);
    if (fn && m && fn[1] === 'stock_total') return m[1] + ' · 库存合计';
    if (/total_receivable/.test(s)) return '应收欠款合计';
    var r2 = /receivable\.(.+)$/.exec(s);
    if (r2) return r2[1] + ' · 欠款';
    if (/total_payable/.test(s)) return '应付合计';
    if (fn && /^sales/.test(fn[1])) return '销售额';
    if (fn && /^purchase/.test(fn[1])) return '采购额';
    return fn ? fn[1] : s;
  }
  function splitNote(note) {
    return String(note || '').replace(/。/g, '。|').replace(/；/g, '；|').split('|')
      .map(function (s) { return s.trim(); }).filter(Boolean).slice(0, 6);
  }
  function stepRows(step) {
    var obs = step.observation;
    if (obs && typeof obs === 'object' && Array.isArray(obs.by_depot) && obs.by_depot.length) {
      var rows = [];
      obs.by_depot.forEach(function (d) { rows.push((d.depot || '仓') + ' ' + trimNum(d.stock) + (obs.unit || '')); });
      if (obs.total != null) rows.push('合计 ' + trimNum(obs.total) + (obs.unit || ''));
      if (obs.safe_stock != null) rows.push('安全库存 ' + trimNum(obs.safe_stock) + (obs.unit || ''));
      return rows.slice(0, 6);
    }
    return splitNote(step.note);
  }
  function trimNum(v) {
    var n = Number(v) || 0;
    return (Math.round(n * 100) / 100).toString();
  }

  // ---------- 极简 Markdown（表格 / 加粗 / 列表 / 标题） ----------
  function mdLite(md) {
    var lines = String(md || '').split('\n');
    var html = [], i = 0;
    function inline(s) {
      return esc(s).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>').replace(/`([^`]+)`/g, '<code>$1</code>');
    }
    function row(l) { l = l.trim().replace(/^\|/, '').replace(/\|$/, ''); return l.split('|').map(function (c) { return c.trim(); }); }
    while (i < lines.length) {
      var line = lines[i];
      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|\-]+\|\s*$/.test(lines[i + 1])) {
        var head = row(line); i += 2;
        var body = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { body.push(row(lines[i])); i++; }
        html.push('<table class="md-table"><thead><tr>' + head.map(function (h) { return '<th>' + inline(h) + '</th>'; }).join('') + '</tr></thead><tbody>' +
          body.map(function (r) { return '<tr>' + r.map(function (c) { return '<td>' + inline(c) + '</td>'; }).join('') + '</tr>'; }).join('') + '</tbody></table>');
        continue;
      }
      if (/^#{1,4}\s/.test(line)) { html.push('<h4 class="md-h">' + inline(line.replace(/^#{1,4}\s/, '')) + '</h4>'); i++; continue; }
      if (/^\s*[-*]\s+/.test(line)) {
        var items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) { items.push('<li>' + inline(lines[i].replace(/^\s*[-*]\s+/, '')) + '</li>'); i++; }
        html.push('<ul class="md-ul">' + items.join('') + '</ul>');
        continue;
      }
      if (!line.trim()) { i++; continue; }
      var para = [];
      while (i < lines.length && lines[i].trim() && !/^\s*\|/.test(lines[i]) && !/^#{1,4}\s/.test(lines[i]) && !/^\s*[-*]\s+/.test(lines[i])) { para.push(lines[i]); i++; }
      html.push('<p class="md-p">' + para.map(inline).join('<br>') + '</p>');
    }
    return html.join('');
  }
  function firstSentence(answer) {
    var lines = String(answer || '').split('\n').filter(function (l) { return l.trim() && !/^\s*\|/.test(l); });
    var s = (lines[0] || '').replace(/\*\*/g, '').trim();
    if (s.length > 64) s = s.slice(0, 63) + '…';
    return s;
  }

  // ---------- 时刻总线（实时 / 回放统一供数） ----------
  function makeBus() {
    var bus = { q: [], takers: [], closed: false, err: null };
    bus.push = function (m) {
      if (bus.closed) return;
      var t = bus.takers.shift();
      if (t) t(m); else bus.q.push(m);
    };
    bus.next = function () {
      if (bus.q.length) return Promise.resolve(bus.q.shift());
      if (bus.closed) return bus.err ? Promise.reject(bus.err) : Promise.resolve(null);
      return new Promise(function (res, rej) {
        bus.takers.push(function (m) {
          if (m === undefined) { bus.err ? rej(bus.err) : res(null); } else res(m);
        });
      });
    };
    bus.close = function (err) {
      bus.closed = true; bus.err = err || null;
      var ts = bus.takers.splice(0, bus.takers.length);
      ts.forEach(function (t) { t(undefined); });
    };
    bus.pending = function () { return bus.q.length; };
    return bus;
  }

  // ---------- 实时采集：POST /api/ask/stream ----------
  function collectLive(text, token, bus, ctx) {
    return new Promise(function (resolve, reject) {
      var finished = false, stall = null;
      var headers = { 'Content-Type': 'application/json' };
      try { var pass = localStorage.getItem('t2s_pass'); if (pass) headers['X-T2S-Pass'] = pass; } catch (_) {}
      var ctrl = window.AbortController ? new AbortController() : null;
      function arm(ms, msg) { clearTimeout(stall); stall = setTimeout(function () { fail(new Error(msg)); }, ms); }
      function finish(fn, arg) { if (finished) return; finished = true; clearTimeout(stall); if (ctrl) ctrl.abort(); fn(arg); }
      function fail(err) { bus.close(err); finish(reject, err); }
      function ok(v) { finish(resolve, v); }
      token.onCancel = function () { fail({ cancelled: true, message: '已取消' }); };
      arm(15000, '实时引擎 15 秒无响应');
      fetch('/api/ask/stream', {
        method: 'POST', headers: headers,
        body: JSON.stringify({ text: text, history: [] }),
        signal: ctrl ? ctrl.signal : undefined
      }).then(function (resp) {
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        var ctype = (resp.headers.get('content-type') || '').toLowerCase();
        if (ctype.indexOf('text/event-stream') < 0) {
          return resp.json().then(function (j) {
            throw new Error((j && j.message) ? j.message : '响应不是 SSE 流');
          });
        }
        var reader = resp.body.getReader();
        var dec = new TextDecoder();
        var buf = '';
        arm(30000, '实时引擎中途停止响应');
        function pump() {
          return reader.read().then(function (r) {
            if (r.done) { fail(new Error('连接中断，未收到完成事件')); return; }
            buf += dec.decode(r.value, { stream: true });
            var idx;
            while ((idx = buf.indexOf('\n\n')) >= 0) {
              var chunk = buf.slice(0, idx);
              buf = buf.slice(idx + 2);
              var dataLine = null;
              chunk.split('\n').forEach(function (l) { if (l.indexOf('data:') === 0) dataLine = l.slice(5); });
              if (!dataLine) continue;
              var ev = null;
              try { ev = JSON.parse(dataLine); } catch (_) { continue; }
              arm(30000, '实时引擎中途停止响应');
              ingest(ev);
            }
            return pump();
          });
        }
        pump().catch(function (e) { fail(e && e.name === 'AbortError' ? { cancelled: true, message: '已中断' } : (e instanceof Error ? e : new Error('流读取失败'))); });
      }).catch(function (e) {
        fail(e && e.name === 'AbortError' ? { cancelled: true, message: '连接失败' } : (e instanceof Error ? e : new Error('网络不可达')));
      });
      function ingest(ev) {
        if (!ev || !ev.type) return;
        try {
          if (ev.type === 'run_start') { ctx.traceId = ev.trace_id || ''; }
          else if (ev.type === 'route_decision') { ctx.route = ev; }
          else if (ev.type === 'verify_done') { ctx.verifyGrounded = ev.grounded !== false; }
          else if (ev.type === 'action') { bus.push({ k: 'action', tool: ev.tool || '' }); }
          else if (ev.type === 'step') { if (ev.step) bus.push({ k: 'step', step: ev.step }); }
          else if (ev.type === 'done') {
            var r = ev.result || {};
            bus.push({ k: 'done', result: r });
            if (r && r.ok === false) fail(new Error(r.message || '实时请求未完成'));
            else ok({ result: r });
          } else if (ev.type === 'error') {
            fail(new Error(ev.message || '服务返回错误'));
          }
        } catch (_) {}
      }
    });
  }

  // ---------- 回放采集：真实录制数据，与实时同一套叙事 ----------
  function collectReplay(rec, token, bus, ctx, gate) {
    return new Promise(function (resolve, reject) {
      token.onCancel = function () { bus.close({ cancelled: true, message: '已取消' }); reject({ cancelled: true }); };
      ctx.verifyGrounded = !!rec.grounded;
      (async function () {
        await gate.promise;
        ck(token);
        await sleep(420);
        for (var i = 0; i < (rec.steps || []).length; i++) {
          ck(token);
          var s = rec.steps[i];
          bus.push({ k: 'action', tool: s.tool });
          await sleep(950);
          ck(token);
          bus.push({ k: 'step', step: { tool: s.tool, note: s.note, latency_ms: s.ms || 0, ok: true } });
          await sleep(2300);
        }
        var result = { ok: true, answer: rec.answer, grounded: rec.grounded, drafts: rec.draft ? [{}] : [], steps: rec.steps || [] };
        bus.push({ k: 'done', result: result });
        resolve({ result: result, rec: rec });
      })().catch(function (e) { bus.close(e); reject(e); });
    });
  }

  // ---------- 证据卡（第三幕） ----------
  function figChipHtml(f, label) {
    return '<span class="fig-chip"><b class="fig-num" data-v="' + f.v + '" data-d="' + (f.dec || 0) + '">0</b>' +
      '<span class="fig-unit">' + esc(f.unit || label || '取证值') + '</span></span>';
  }
  function runCardCountUps(card) {
    var nums = card.querySelectorAll('.fig-num');
    var jobs = [];
    Array.prototype.forEach.call(nums, function (n, i) {
      var v = parseFloat(n.getAttribute('data-v'));
      var d = parseInt(n.getAttribute('data-d'), 10) || 0;
      jobs.push(sleep(i * 170).then(function () { return M.countUp(n, v, { decimals: d, duration: 950 }); }));
    });
    return Promise.all(jobs);
  }
  async function playEvidenceCard(step, token) {
    ck(token);
    var dirKey = DIR.forTool(step.tool);
    var dn = DIR.get(dirKey);
    DIR.activate(dn, '取证中');
    var meta = DIR_META[dirKey] || {};
    var rows = stepRows(step);
    var figs = pickEvidenceFigs(step.note || '');
    evidenceCount++;
    el.evCount.textContent = evidenceCount + ' 条取证';
    var card = document.createElement('div');
    card.className = 'ev-card';
    card.innerHTML =
      '<div class="ev-head"><span class="ev-badge">' + esc(step.tool || 'erp') + '</span>' +
      '<span class="ev-title">' + esc(meta.label || '业务核查') + '</span>' +
      '<span class="ev-ms">' + (step.latency_ms ? step.latency_ms + 'ms' : '') + '</span></div>' +
      '<div class="ev-rows">' + rows.map(function (r) { return '<div class="ev-row">' + esc(r) + '</div>'; }).join('') + '</div>' +
      (figs.length ? '<div class="ev-figs">' + figs.map(function (f) { return figChipHtml(f); }).join('') + '</div>' : '');
    el.evList.appendChild(card);
    el.evScroll.scrollTop = el.evScroll.scrollHeight;
    FX.beamEl(el.hub, card, 0.85);
    await sleep(620);
    ck(token);
    await M.reveal(card, { y: 12, duration: 540 });
    await M.stagger(card, { selector: '.ev-row', step: 150, y: 5, duration: 400 });
    ck(token);
    await runCardCountUps(card);
    FX.rippleAt(card);
    DIR.markDone(dn);
    await sleep(1550);
    ck(token);
  }

  // ---------- 五幕主叙事 ----------
  function resetStage() {
    el.qText.textContent = '';
    el.evList.innerHTML = '';
    el.evCount.textContent = '0 条取证';
    el.verifyPill.hidden = true;
    el.verdict.hidden = true;
    el.seal.hidden = true;
    el.seal.style.opacity = '0';
    el.draftChip.hidden = true;
    el.provenance.textContent = '';
    el.coda.hidden = true;
    el.suggest.innerHTML = '';
    el.verdictFigs.innerHTML = '';
    el.verdictBody.innerHTML = '';
    DIR.reset();
    FX.clear();
    evidenceCount = 0;
    Array.prototype.forEach.call(el.actRail.children, function (li) { li.classList.remove('is-done', 'is-now'); });
  }

  async function playRun(opt) {
    var token = newToken();
    currentToken = token;
    resetStage();
    var gate = makeGate();
    var bus = makeBus();
    var ctx = { traceId: '', route: null, verifyGrounded: null };
    var typePromise = null;
    var srcPromise;
    if (opt.mode === 'live') {
      setBadge('is-connecting', '连接实时引擎…', '正在连接 ERP 实时取证引擎');
      srcPromise = collectLive(opt.text, token, bus, ctx);
    } else {
      setBadge('is-replay', '回放 · 真实录制', '模型不可用或断网时自动切入；数据为 eval/results 真实评测录制');
      srcPromise = collectReplay(opt.rec, token, bus, ctx, gate);
    }
    // 实时源提前失败（断网 / 报错）时，不等叙事播完就快速切回放
    srcPromise.catch(function (e) { if (!ctx.failErr) ctx.failErr = e; });

    try {
      // ====== 第一幕 · 提问 ======
      setAct(1);
      setCaption('第一幕 · 提问', opt.mode === 'live' ? '观众原话 · 打字机逐字呈现（实时）' : '观众原话 · 打字机逐字呈现（真实录制回放）');
      setHub('解析问题…');
      el.qSource.textContent = opt.mode === 'live' ? '观众输入 · 实时' : '观众输入 · 真实录制';
      M.reveal(el.ribbon, { y: 10, duration: 480 });
      await sleep(380);
      ck(token);
      typePromise = M.type(el.qText, opt.text, { cps: 17 * speed });
      await typePromise;
      ck(token);
      await sleep(1500);
      ck(token);
      if (ctx.failErr) throw ctx.failErr;

      // ====== 第二幕 · 理解 ======
      setAct(2);
      setCaption('第二幕 · 理解', '意图拆解为调查方向，星盘节点依次点亮');
      setHub('解析中');
      var dirs = classifyDirs(opt.text);
      var nodeObjs = DIR.ensureNodes(dirs);
      nodeObjs.forEach(function (n, i) {
        M.reveal(n.el, { delay: i * 240, y: 8, duration: 480 });
      });
      await sleep(950 + nodeObjs.length * 240);
      ck(token);
      for (var ni = 0; ni < nodeObjs.length; ni++) {
        ck(token);
        M.springTo(nodeObjs[ni].el.querySelector('.dir-ring'), { from: 0.72, to: 1, duration: 480 });
        DIR.activate(nodeObjs[ni], '调查中');
        FX.beamEl(el.hub, nodeObjs[ni].el, 0.7);
        await sleep(820);
      }
      ck(token);
      await sleep(1350);
      ck(token);
      if (ctx.failErr) throw ctx.failErr;
      gate.ok();

      // ====== 第三幕 · 取证 ======
      setAct(3);
      setCaption('第三幕 · 取证', '每次工具调用射出一束光，observation 数据逐行落地');
      setHub('取证中');
      if (opt.mode === 'live') setBadge('is-live', '实时 · ERP 直连取证', 'SSE /api/ask/stream · 只读取证，不写入');
      for (;;) {
        ck(token);
        var m = await bus.next();
        if (!m) break;
        if (m.k === 'done') break;
        if (m.k === 'action') {
          var an = DIR.get(DIR.forTool(m.tool));
          DIR.activate(an, '取证中');
          FX.beamEl(el.hub, an.el, 0.65);
          await sleep(bus.pending() >= 2 ? 220 : 430);
          continue;
        }
        if (m.k === 'step') {
          if (!m.step || (!m.step.note && !(m.step.observation && typeof m.step.observation === 'object'))) continue;
          var scale = (opt.mode === 'live' && bus.pending() >= 2) ? 0.4 : 1;
          var savedSpeed = speed;
          if (scale !== 1) speed = savedSpeed / scale;
          try { await playEvidenceCard(m.step, token); }
          finally { speed = savedSpeed; }
        }
      }
      ck(token);
      if (ctx.verifyGrounded === true) el.verifyPill.hidden = false;

      // ====== 第四幕 · 汇总 ======
      setAct(4);
      setCaption('第四幕 · 汇总', '结论成型，数字落卡，接地印章盖下');
      setHub('汇总中');
      var fin = await srcPromise;
      ck(token);
      var result = fin.result || {};
      var answer = result.answer || '';
      var grounded = result.grounded !== false && ctx.verifyGrounded !== false;
      el.verdict.hidden = false;
      var vfigs = pickVerdictFigs(answer, result.data, fin.rec ? fin.rec.gold : null);
      el.verdictFigs.innerHTML = vfigs.map(function (f) {
        return figChipHtml({ v: f.v, dec: f.dec || 0, unit: f.unit || '' }, f.label || '关键数字');
      }).join('');
      el.verdictBody.innerHTML = mdLite(answer);
      if ((result.drafts && result.drafts.length) || (fin.rec && fin.rec.draft)) el.draftChip.hidden = false;
      el.provenance.textContent = opt.mode === 'live'
        ? ('实时取证 · trace ' + (ctx.traceId || '—') + ' · 只读演示，不写入 ERP')
        : ('回放 · 真实录制 · 来源 ' + (R ? R.meta.source : 'eval/results') + ' · 用例 ' + (fin.rec ? fin.rec.id : '—') + ' · 原始耗时 ' + (fin.rec && fin.rec.latency_ms ? fin.rec.latency_ms + 'ms' : '—'));
      FX.beamEl(el.hub, el.verdict, 0.9);
      try { el.verdict.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (_) {}
      await M.reveal(el.verdict, { y: 16, duration: 620 });
      ck(token);
      await runCardCountUps(el.verdictFigs);
      var evCards = el.evList.querySelectorAll('.ev-card');
      FX.condense(Array.prototype.slice.call(evCards), el.verdict);
      await sleep(850);
      ck(token);
      el.seal.hidden = false;
      el.seal.classList.toggle('is-jade', grounded);
      el.sealInner.innerHTML = grounded ? '已接地<br>数字均来自取证' : '未完全接地<br>请人工复核';
      M.springTo(el.seal, { from: 1.75, to: 1, duration: 540 });
      FX.rippleAt(el.seal, !grounded);
      await sleep(2700);
      ck(token);

      // ====== 第五幕 · 收尾 ======
      setAct(5);
      setCaption('第五幕 · 收尾', '一句人话结论 + 接下来可以问什么（词条只填入输入框）');
      setHub('完成');
      el.codaText.textContent = firstSentence(answer);
      var nextIds = nextSuggestions(opt.rec ? opt.rec.id : null);
      el.suggest.innerHTML = nextIds.map(function (c) {
        return '<button type="button" class="suggest-chip" data-fill="' + esc(c.text) + '" title="只填入输入框，不会自动发送">' + esc(c.text) + '</button>';
      }).join('');
      el.coda.hidden = false;
      M.reveal(el.coda, { y: 10, duration: 520 });
      await M.stagger(el.suggest, { selector: '.suggest-chip', step: 170, y: 6, duration: 420 });
      await sleep(2100);
      ck(token);
      Array.prototype.forEach.call(el.actRail.children, function (li) {
        li.classList.remove('is-now');
        li.classList.add('is-done');
      });
      return { mode: opt.mode, rec: fin.rec || null };
    } catch (e) {
      cancelType(typePromise);
      bus.close(e);
      throw e;
    } finally {
      if (currentToken === token) currentToken = null;
    }
  }

  function makeGate() {
    var okFn = null;
    var promise = new Promise(function (res) { okFn = res; });
    return { promise: promise, ok: function () { okFn(); } };
  }

  // ---------- 下一问词条（全部来自真实录制，可回放；点击只填入输入框） ----------
  var NEXT_MAP = {
    'INV-01': ['INV-04', 'FIN-04', 'MUL-01'],
    'WLK-01': ['BILL-04', 'FIN-01', 'INV-04'],
    'WLK-05': ['INV-01', 'FIN-04', 'BILL-04'],
    'MUL-01': ['FIN-01', 'INV-14', 'EDG-10'],
    'INV-14': ['INV-01', 'BILL-04', 'WLK-01']
  };
  function nextSuggestions(caseId) {
    var ids = (caseId && NEXT_MAP[caseId]) || ['INV-04', 'FIN-01', 'BILL-04'];
    var out = [];
    ids.forEach(function (id) {
      var c = R && R.byId ? R.byId(id) : null;
      if (c) out.push(c);
    });
    return out;
  }

  // ---------- 录制匹配（自由输入在回放态下的兜底） ----------
  function matchRecording(text) {
    if (!R || !R.cases) return null;
    var t = String(text || '').trim();
    for (var i = 0; i < R.cases.length; i++) {
      if (R.cases[i].text === t) return R.cases[i];
    }
    var grams = {};
    for (var j = 0; j < t.length - 1; j++) grams[t.slice(j, j + 2)] = 1;
    var best = null, bestScore = 0;
    R.cases.forEach(function (c) {
      var score = 0;
      Object.keys(grams).forEach(function (g) { if (c.text.indexOf(g) >= 0) score++; });
      if (score > bestScore) { bestScore = score; best = c; }
    });
    return bestScore >= 3 ? best : null;
  }

  // ---------- 运行管理 ----------
  function stopCurrent() {
    var t = currentToken;
    currentToken = null;
    if (!t) return;
    t.c = true;
    try { if (t.onCancel) t.onCancel(); } catch (_) {}
  }
  function isCancelled(e) { return e && e.cancelled; }

  var SCRIPTED = (R && R.cases ? R.cases.filter(function (c) { return c.scripted; }) : []);

  async function runQuestion(opts) {
    opts = opts || {};
    userTouched = true;
    stopCurrent();
    var text = opts.text != null ? opts.text : (opts.rec ? opts.rec.text : '');
    if (!text) return { mode: 'none' };
    markCurrentChip(opts.rec ? opts.rec.id : (matchRecording(text) || {}).id);
    if (forceReplay || !lastLiveOk && opts.autoplay) {
      var rec = opts.rec || matchRecording(text);
      if (!rec) {
        setBadge('is-offline', '实时不可用', '无法回放：这句没有对应的真实录制');
        toast('这句没有对应的真实录制，无法回放。请点击下方脚本问题，或恢复模型后重试。', true);
        highlightBestChip(text);
        return { mode: 'none' };
      }
      try {
        return await playRun({ mode: 'replay', rec: rec, text: rec.text });
      } catch (e) {
        if (isCancelled(e)) return { mode: 'none' };
        console.warn('[demo] 回放失败', e);
        return { mode: 'none' };
      }
    }
    // 默认：先试实时，失败自动切回放（硬要求）
    try {
      var out = await playRun({ mode: 'live', text: text, rec: opts.rec || null });
      lastLiveOk = true;
      return out;
    } catch (e) {
      if (isCancelled(e)) return { mode: 'none' };
      console.warn('[demo] 实时不可用，自动切换回放：', e && e.message);
      toast('实时通道不可用（' + (e && e.message ? e.message : '未知原因') + '）→ 已自动切换「回放 · 真实录制」', true);
      lastLiveOk = false;
      var rec2 = opts.rec || matchRecording(text);
      if (!rec2) {
        setBadge('is-offline', '实时不可用 · 无回放', '这句没有对应的真实录制');
        toast('这句没有对应的真实录制，无法回放。请点击下方脚本问题，或恢复模型后重试。', true);
        highlightBestChip(text);
        return { mode: 'none' };
      }
      try {
        return await playRun({ mode: 'replay', rec: rec2, text: rec2.text });
      } catch (e2) {
        if (isCancelled(e2)) return { mode: 'none' };
        console.warn('[demo] 回放失败', e2);
        return { mode: 'none' };
      }
    }
  }

  function markCurrentChip(caseId) {
    Array.prototype.forEach.call(el.scriptChips.children, function (b) {
      b.classList.toggle('is-current', !!caseId && b.getAttribute('data-case') === caseId);
    });
  }
  function highlightBestChip(text) {
    var rec = matchRecording(text);
    if (!rec) return;
    Array.prototype.forEach.call(el.scriptChips.children, function (b) {
      if (b.getAttribute('data-case') === rec.id) {
        b.classList.add('is-best');
        setTimeout(function () { b.classList.remove('is-best'); }, 4000);
      }
    });
  }

  // ---------- 连播 ----------
  var autoPlaying = false;
  async function autoPlay() {
    if (autoPlaying) { autoPlaying = false; el.btnAuto.textContent = '▶ 连播'; el.btnAuto.classList.remove('is-on'); stopCurrent(); return; }
    autoPlaying = true;
    el.btnAuto.textContent = '■ 停止';
    el.btnAuto.classList.add('is-on');
    try {
      for (var i = 0; i < SCRIPTED.length; i++) {
        if (!autoPlaying) break;
        var out = await runQuestion({ rec: SCRIPTED[i], autoplay: true });
        if (out.mode === 'none') break;
      }
    } catch (_) {}
    autoPlaying = false;
    el.btnAuto.textContent = '▶ 连播';
    el.btnAuto.classList.remove('is-on');
  }

  // ---------- 界面接线 ----------
  function renderScriptChips() {
    el.scriptChips.innerHTML = SCRIPTED.map(function (c, i) {
      return '<button type="button" class="script-chip" data-case="' + esc(c.id) + '" title="点击演示（快捷键 ' + (i + 1) + '）">' + esc(c.text) + '</button>';
    }).join('');
  }
  el.scriptChips.addEventListener('click', function (e) {
    var b = e.target.closest('.script-chip');
    if (!b) return;
    var c = R.byId(b.getAttribute('data-case'));
    if (c) runQuestion({ rec: c });
  });
  el.suggest.addEventListener('click', function (e) {
    var b = e.target.closest('.suggest-chip');
    if (!b) return;
    // 硬约束：词条只填入输入框，绝不自动提交
    el.quickInput.value = b.getAttribute('data-fill') || '';
    el.quickInput.classList.remove('input-flash');
    void el.quickInput.offsetWidth;
    el.quickInput.classList.add('input-flash');
    el.quickInput.focus();
    toast('已填入输入框，按「开始」或回车提交（不会自动发送）');
  });
  el.freeForm.addEventListener('submit', function (e) {
    e.preventDefault();
    var t = el.quickInput.value.trim();
    if (!t) return;
    el.quickInput.value = '';
    runQuestion({ text: t });
  });
  el.btnAuto.addEventListener('click', autoPlay);
  el.btnSpeed.addEventListener('click', function () {
    speed = speed === 1 ? 1.5 : (speed === 1.5 ? 0.75 : 1);
    el.btnSpeed.textContent = '速度 ×' + speed;
  });
  document.addEventListener('keydown', function (e) {
    if (e.target === el.quickInput) return;
    var n = parseInt(e.key, 10);
    if (n >= 1 && n <= SCRIPTED.length) { runQuestion({ rec: SCRIPTED[n - 1] }); return; }
    if (e.key === 'Escape') stopCurrent();
  });
  ['click', 'submit'].forEach(function (evName) {
    document.addEventListener(evName, function () { userTouched = true; }, { once: false, passive: true });
  });

  // ---------- 启动 ----------
  function init() {
    if (!M || !R) {
      setBadge('is-offline', '资源缺失', 'motion.js / demo-replay.js 未加载');
      return;
    }
    renderScriptChips();
    setBadge('is-connecting', '连接中…', '等待首次提问：默认优先实时 ERP 取证');
    setCaption('五幕演示', '输入一句人话 → 星盘拆解意图 → 证据逐条落地 → 结论盖章');
    if (/[?&]debug=1/.test(location.search)) el.debugBox.hidden = false;
    var spMatch = /[?&]speed=([0-9.]+)/.exec(location.search);
    if (spMatch) {
      var spv = parseFloat(spMatch[1]);
      if (spv >= 0.5 && spv <= 2.5) { speed = spv; el.btnSpeed.textContent = '速度 ×' + speed; }
    }
    // 深链：?case=INV-01 直接演示该脚本；?q=... 自由问题；?mode=replay 强制回放
    var caseMatch = /[?&]case=([\w-]+)/.exec(location.search);
    var qMatch = /[?&]q=([^&]+)/.exec(location.search);
    setTimeout(function () {
      if (userTouched) return;
      if (caseMatch) {
        var c = R.byId(decodeURIComponent(caseMatch[1]));
        if (c) { runQuestion({ rec: c }); return; }
      }
      if (qMatch) {
        try { runQuestion({ text: decodeURIComponent(qMatch[1]) }); return; } catch (_) {}
      }
      if (SCRIPTED.length) runQuestion({ rec: SCRIPTED[0] });
    }, 1100);
  }
  init();

  // 调试/验收钩子
  window.__demo = {
    version: '1.0',
    perf: function () { return FX.perf(); },
    state: function () { return { speed: speed, forceReplay: forceReplay, evidenceCount: evidenceCount, scripted: SCRIPTED.map(function (c) { return c.id; }) }; },
    run: function (id) { var c = R.byId(id); if (c) return runQuestion({ rec: c }); }
  };
})();
