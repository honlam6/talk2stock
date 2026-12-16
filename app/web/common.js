/* Talk2Stock 对话式进销存智能体 · 公共 JS（无依赖，离线可用） */

const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

const BIZ = {
  purchase_in:     { label: '采购入库', party: '供应商', dir: 'in'  },
  sale_out:        { label: '销售出库', party: '客户',   dir: 'out' },
  purchase_return: { label: '采购退货', party: '供应商', dir: 'out' },
  sale_return:     { label: '销售退货', party: '客户',   dir: 'in'  },
  other_in:        { label: '其他入库', party: '往来单位', dir: 'in'  },
  other_out:       { label: '其他出库', party: '往来单位', dir: 'out' },
};

// ---------- 就地输入/确认弹框（替代 prompt / confirm） ----------
/** WebView/部分内嵌浏览器不支持 prompt() / confirm()，导致公网部署下直接卡死。
    统一用自绘 modal：当传入 input / password / value / placeholder 时展示输入框，
    否则为纯确认弹框（不出现空文本框）。确定返回 string，取消返回 null。 */
function askInline(opt) {
  const o = Object.assign({ title: '请输入', hint: '', value: '', placeholder: '', input: false, okText: '确定', cancelText: '取消', password: false, maxlen: 60 }, opt || {});
  const needInput = !!(o.input || o.password || o.value || o.placeholder);
  return new Promise(resolve => {
    const old = document.getElementById('__askInline');
    if (old) old.remove();
    const mask = document.createElement('div');
    mask.id = '__askInline';
    mask.className = 'mask show';
    mask.setAttribute('role', 'dialog');
    mask.setAttribute('aria-modal', 'true');
    mask.innerHTML = `
      <div class="modal" style="max-width:440px">
        <button type="button" class="modal-x" aria-label="关闭">×</button>
        <h3>${esc(o.title)}</h3>
        ${o.hint ? `<div class="hint" style="margin-top:6px">${esc(o.hint)}</div>` : ''}
        ${needInput ? `<div class="pv-form">
          <div class="pv-line">
            <input id="__askInlineInput" type="${o.password ? 'password' : 'text'}" maxlength="${o.maxlen}"
              value="${esc(o.value)}" placeholder="${esc(o.placeholder)}" autocomplete="off" spellcheck="false"
              style="flex:1;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:#fff;font-size:15px">
          </div>
        </div>` : ''}
        <div class="row-btns mt-4">
          <button type="button" class="btn btn-ghost" id="__askInlineCancel">${esc(o.cancelText)}</button>
          <span class="hint flex-1 pv-kbd-hint">${needInput ? 'Enter 确认 · Esc 取消' : 'Esc 取消'}</span>
          <button type="button" class="btn btn-primary" id="__askInlineOk">${esc(o.okText)}</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    const input = mask.querySelector('#__askInlineInput');
    const done = v => { if (mask._done) return; mask._done = true; if (untrap) untrap(); mask.remove(); resolve(v); };
    const ok = () => done(input ? input.value : '');
    mask.querySelector('#__askInlineOk').onclick = ok;
    mask.querySelector('#__askInlineCancel').onclick = () => done(null);
    mask.querySelector('.modal-x').onclick = () => done(null);
    mask.addEventListener('mousedown', e => { if (e.target === mask) done(null); });
    if (input) {
      input.addEventListener('keydown', e => {
        if (e.key === 'Enter') {
          if (e.isComposing || e.keyCode === 229) return;
          e.preventDefault(); ok();
        } else if (e.key === 'Escape') { e.preventDefault(); done(null); }
        e.stopPropagation();
      });
    }
    const untrap = trapFocus(mask.querySelector('.modal'), () => done(null));
    if (input) { input.focus(); input.select(); }
    else { mask.querySelector('#__askInlineCancel').focus(); }
  });
}
async function askPass() {
  const p = await askInline({
    title: '管理员口令',
    hint: '静态口令（T2S_DEMO_PASS）= 管理员后备通道，ERP 账号登录也可用。',
    okText: '验证并继续', password: true,
  });
  return p;
}

// ---------- 登录（ERP 账号联动） ----------
/** 登录弹窗：默认 ERP 账号密码；可切换「管理员口令」。成功返回凭证（会话令牌/口令）。 */
function loginModal(prefPass) {
  return new Promise(resolve => {
    const old = document.getElementById('__t2sLogin');
    if (old) old.remove();
    const mask = document.createElement('div');
    mask.id = '__t2sLogin';
    mask.className = 'mask show';
    mask.setAttribute('role', 'dialog');
    mask.setAttribute('aria-modal', 'true');
    mask.innerHTML = `
      <div class="modal" style="max-width:420px">
        <button class="modal-x" aria-label="关闭">×</button>
        <h3>登录 Talk2Stock</h3>
        <div class="hint" style="margin-top:6px" id="__lgHint"></div>
        <div class="pv-form" id="__lgErp">
          <div class="pv-line"><input id="__lgUser" type="text" placeholder="ERP 账号（如 test1）"
            autocomplete="username" spellcheck="false"></div>
          <div class="pv-line"><input id="__lgPwd" type="password" placeholder="ERP 密码"
            autocomplete="current-password"></div>
        </div>
        <div class="pv-form" id="__lgPassRow" hidden>
          <div class="pv-line"><input id="__lgPass" type="password" placeholder="管理员口令"
            autocomplete="off"></div>
        </div>
        <div class="row-btns mt-4">
          <button class="btn btn-ghost" id="__lgMode">用管理员口令登录</button>
          <span class="hint flex-1">Enter 确认</span>
          <button class="btn btn-primary" id="__lgOk">登录</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    let mode = prefPass ? 'pass' : 'erp';
    const $id = s => mask.querySelector(s);
    const user = $id('#__lgUser'), pwd = $id('#__lgPwd'), pass = $id('#__lgPass');
    const paint = () => {
      $id('#__lgErp').hidden = mode !== 'erp';
      $id('#__lgPassRow').hidden = mode !== 'pass';
      $id('#__lgHint').textContent = mode === 'erp'
        ? '使用你的 ERP 账号登录（账号体系与 ERP 联动）。'
        : '静态口令 = 管理员后备通道。';
      $id('#__lgMode').textContent = mode === 'erp' ? '用管理员口令登录' : '用 ERP 账号登录';
      (mode === 'erp' ? user : pass).focus();
    };
    const done = v => { if (mask._done) return; mask._done = true; if (untrap) untrap(); mask.remove(); resolve(v); };
    const submit = async () => {
      if (mode === 'pass') { done({ mode: 'pass', pass: pass.value }); return; }
      if (!user.value.trim() || !pwd.value) { toast('请输入账号和密码', 'warn'); return; }
      const ok = $id('#__lgOk');
      ok.disabled = true; ok.classList.add('loading'); ok.textContent = '登录中…';
      try {
        const r = await fetch('/api/auth/login', { method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ login_name: user.value.trim(), password: pwd.value }) });
        const j = await r.json();
        if (j.ok && j.token) {
          window.__t2sMe = { role: j.role, login: j.login, username: j.username };
          toast('欢迎，' + (j.username || j.login), 'ok');
          done({ mode: 'token', token: j.token });
        } else { toast(j.message || '登录失败', 'bad'); }
      } catch (e) { toast('登录请求失败：' + e.message, 'bad'); }
      finally { ok.disabled = false; ok.classList.remove('loading'); ok.textContent = '登录'; }
    };
    $id('#__lgOk').onclick = submit;
    $id('#__lgMode').onclick = () => { mode = mode === 'erp' ? 'pass' : 'erp'; paint(); };
    $id('.modal-x').onclick = () => done(null);
    mask.addEventListener('mousedown', e => { if (e.target === mask) done(null); });
    [user, pwd, pass].forEach(inp => inp.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); submit(); }
      else if (e.key === 'Escape') { e.preventDefault(); done(null); }
      e.stopPropagation();
    }));
    const untrap = trapFocus(mask.querySelector('.modal'), () => done(null));
    paint();
  });
}

async function askLogin() {
  while (true) {
    const cred = await loginModal(!!localStorage.getItem('t2s_tried_erp'));
    if (!cred) return null;
    if (cred.mode === 'pass') return cred.pass;
    if (cred.mode === 'token') {
      localStorage.setItem('t2s_tried_erp', '1');
      return cred.token;
    }
  }
}

// ---------- 账号面板（手机端「账号」Tab 入口；桌面侧边另有常驻徽章） ----------
async function accountSheet() {
  let me = null;
  try { me = await api('/api/auth/me'); } catch (e) { /* 未登录时 api 已弹登录框 */ }
  const old = document.getElementById('__t2sAcct');
  if (old) old.remove();
  const mask = document.createElement('div');
  mask.id = '__t2sAcct';
  mask.className = 'mask show';
  mask.setAttribute('role', 'dialog');
  mask.setAttribute('aria-modal', 'true');
  const admin = !!(me && me.role === 'admin');
  mask.innerHTML = `
    <div class="modal" style="max-width:400px">
      <button class="modal-x" aria-label="关闭">×</button>
      <h3>账号</h3>
      ${me ? (me.local
        ? '<div class="hint" style="margin-top:10px">本地模式（未开启鉴权）</div>'
        : `<div class="acct-row">
             <div class="acct-name">${esc(me.username || me.login || '')}</div>
             <span class="me-badge ${admin ? 'admin' : 'member'}">${admin ? '管理员' : '成员'}</span>
           </div>
           <div class="hint">登录名 ${esc(me.login || '')} · ERP 账号</div>`)
        : '<div class="hint" style="margin-top:10px">未登录</div>'}
      <div class="row-btns mt-4">
        ${me && !me.local ? '<button class="btn btn-ghost" id="__acctOut">退出登录</button>' : ''}
        <span class="flex-1"></span>
        <button class="btn btn-primary" id="__acctClose">关闭</button>
      </div>
    </div>`;
  document.body.appendChild(mask);
  const done = () => {
    if (mask._done) return;
    mask._done = true;
    if (untrap) untrap();
    mask.remove();
  };
  const untrap = trapFocus(mask.querySelector('.modal'), done);
  mask.querySelector('.modal-x').onclick = done;
  mask.querySelector('#__acctClose').onclick = done;
  mask.addEventListener('mousedown', e => { if (e.target === mask) done(); });
  const out = mask.querySelector('#__acctOut');
  if (out) out.onclick = () => {
    done();
    endSession();
  };
}

// 登出：先让服务端吊销该登录名的令牌代数（旧令牌立即失效），
// 网络失败也照常清本地，避免卡在「退不出去」。
function endSession() {
  const finish = () => {
    localStorage.removeItem('t2s_pass');
    localStorage.removeItem('t2s_tried_erp');
    window.__t2sMe = null;
    location.reload();
  };
  api('/api/auth/logout', { method: 'POST', body: {} }).catch(() => {}).then(finish);
}

// ---------- 当前登录者徽章 ----------
function renderUserChip() {
  api('/api/auth/me').then(me => {
    const el = $('#__navUser');
    if (!el) return;
    if (me.local) { el.innerHTML = '<span class="me-badge admin">本地模式</span>'; return; }
    el.innerHTML = `<span class="me-name">${esc(me.username || me.login || '')}</span>` +
      `<span class="me-badge ${me.role === 'admin' ? 'admin' : 'member'}">${me.role === 'admin' ? '管理员' : '成员'}</span>` +
      `<a id="__navLogout" href="javascript:void 0" title="退出登录">退出</a>`;
    const lo = $('#__navLogout');
    if (lo) lo.onclick = () => endSession();
  }).catch(() => { /* 未登录时不展示，等 401 触发登录弹窗 */ });
}

// ---------- 网络 ----------
async function api(path, opts) {
  const o = Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts || {});
  if (!o.headers) o.headers = {};
  const cred = localStorage.getItem('t2s_pass');
  if (cred) o.headers['X-T2S-Pass'] = cred;
  if (o.body && typeof o.body !== 'string') o.body = JSON.stringify(o.body);
  let r;
  try {
    r = await fetch(path, o);
  } catch (e) {
    throw new Error('连接不上本地服务，请确认 server.py 还在运行');
  }
  if (r.status === 401) {
    const c = await askLogin();
    if (c) { localStorage.setItem('t2s_pass', c); renderUserChip(); return api(path, opts); }
    throw new Error('需要登录');
  }
  const txt = await r.text();
  let j;
  try { j = JSON.parse(txt); }
  catch (e) { throw new Error('服务返回异常：' + txt.slice(0, 120)); }
  if (r.status === 403 && j && j.need_admin) {
    throw new Error('该页面仅管理员可用');
  }
  return j;
}

// 操作人标识：已登录时服务端以登录名为准（这里不再弹窗）；
// 本地未登录模式下才手填一次（只存本地，用于基线实验归因，写进 audit.jsonl）
async function ensureOperator() {
  let op = localStorage.getItem('t2s_operator');
  if (!op && !localStorage.getItem('t2s_pass')) {
    const v = await askInline({
      title: '你的名字或编号',
      hint: '只存本机，用于实验记录归因（写入审计）。可留空。登录后自动使用登录名。',
      input: true, placeholder: '例如 张三 或 001', okText: '保存', maxlen: 40,
    });
    op = (v || '').trim().slice(0, 40);
    if (op) localStorage.setItem('t2s_operator', op);
  }
  return op || '';
}

// ---------- 按需脚本加载（首屏只留 core；预览/导入/可视化编辑器用到再加载） ----------
const _loadedScripts = {};
function loadScriptOnce(src) {
  if (_loadedScripts[src]) return _loadedScripts[src];
  _loadedScripts[src] = new Promise((resolve, reject) => {
    const sc = document.createElement('script');
    sc.src = src;
    sc.async = true;
    sc.onload = () => resolve(src);
    sc.onerror = () => { delete _loadedScripts[src]; sc.remove(); reject(new Error('资源加载失败：' + src)); };
    document.head.appendChild(sc);
  });
  return _loadedScripts[src];
}
window.ensurePreview = function () {
  if (window.showPreview && window.showMultiPreview && window.AttachmentManager) return Promise.resolve();
  return loadScriptOnce('/preview.js');
};
window.ensureActionEditor = function () {
  if (window.ActionEditor) return Promise.resolve(window.ActionEditor);
  return loadScriptOnce('/action_editor.js').then(() => window.ActionEditor);
};
window.ensureImportDialog = function () {
  if (window.ImportDialog) return Promise.resolve(window.ImportDialog);
  return loadScriptOnce('/import.js').then(() => window.ImportDialog);
};

// ---------- 原版 ERP 链接：单一来源 /api/config 的 erp.base（API :9999 → 原生 UI :8080） ----------
function deriveErpUrl(base) {
  const fallback = location.protocol + '//' + location.hostname + ':8080/';
  if (!base) return fallback;
  try {
    const u = new URL(String(base), location.origin);
    if (u.port === '9999') u.port = '8080';
    else if (!u.port && /:9999(?:\/|$)/.test(String(base))) u.port = '8080';
    u.pathname = '/'; u.search = ''; u.hash = '';
    return u.origin + '/';
  } catch (_) { return fallback; }
}
let ERP_URL = deriveErpUrl('');
let _erpUrlPromise = null;
function applyErpLinks() {
  document.querySelectorAll('[data-erp-link]').forEach(a => {
    a.href = ERP_URL;
    if (/^https?:/.test(ERP_URL)) { a.target = '_blank'; a.rel = 'noopener'; }
  });
}
function setErpBase(base) {
  if (base) ERP_URL = deriveErpUrl(base);
  applyErpLinks();
  return ERP_URL;
}
function loadErpUrl() {
  if (_erpUrlPromise) return _erpUrlPromise;
  _erpUrlPromise = api('/api/config').then(r => {
    const cfg = r && (r.config || r);
    if (cfg && cfg.erp && cfg.erp.base) setErpBase(cfg.erp.base);
    return ERP_URL;
  }).catch(() => ERP_URL);
  return _erpUrlPromise;
}
window.setErpBase = setErpBase;
window.loadErpUrl = loadErpUrl;
window.applyErpLinks = applyErpLinks;

// ---------- 工具 ----------
const money = n => (Number(n) || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const num = n => { const v = parseFloat(n); return isNaN(v) ? 0 : v; };
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function today() {
  const d = new Date(), p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
function nowStamp() {
  const d = new Date(), p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/* ---------- 通知（右下角堆叠 · 可关闭 · 令牌着色） ----------
   替代旧版顶部单条 toast；旧调用签名 toast(msg, kind) 完全兼容。
   kind: 'bad' | 'warn' | 'ok'（默认 ok）。 */
const TOAST_ICON = { ok: '✓', warn: '⚠', bad: '✕' };
function toastBox() {
  let b = $('.toasts');
  if (!b) {
    b = document.createElement('div');
    b.className = 'toasts';
    b.setAttribute('role', 'status');
    b.setAttribute('aria-live', 'polite');
    document.body.appendChild(b);
  }
  return b;
}
function toast(msg, kind) {
  const k = kind === 'bad' ? 'bad' : kind === 'warn' ? 'warn' : 'ok';
  const box = toastBox();
  const el = document.createElement('div');
  el.className = 'toast-n ' + k;
  el.innerHTML = `<span class="t-ico">${TOAST_ICON[k]}</span><span class="t-body"></span>
    <button class="t-x" aria-label="关闭这条通知">×</button>`;
  el.querySelector('.t-body').textContent = msg;
  const close = () => {
    if (el._gone) return;
    el._gone = true;
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 220);
  };
  el.querySelector('.t-x').onclick = close;
  box.appendChild(el);
  // 同时最多 4 条，超出从最旧的开始收
  while (box.children.length > 4) box.firstElementChild.remove();
  clearTimeout(el._h);
  el._h = setTimeout(close, k === 'bad' ? 6000 : 3400);
  return el;
}

// ---------- 主数据 ----------
const MD = { suppliers: [], customers: [], materials: [], depots: [], accounts: [], units: [], loaded: false };

async function loadMaster(force) {
  if (MD.loaded && !force) return MD;
  const d = await api('/api/master');
  if (!d.ok) throw new Error(d.message || '主数据加载失败');
  ['suppliers', 'customers', 'materials', 'depots', 'accounts', 'units'].forEach(k => {
    MD[k] = (d[k] || []).map(x => (typeof x === 'string' ? { name: x } : x));
  });
  MD.counts = d.counts || {};
  MD.loaded = true;
  return MD;
}

const partyPool = biz => (BIZ[biz] && BIZ[biz].party === '客户') ? MD.customers : MD.suppliers;

function findExact(pool, name) {
  const n = String(name || '').trim().toLowerCase().replace(/\s/g, '');
  if (!n) return null;
  return pool.find(x => String(x.name || '').trim().toLowerCase().replace(/\s/g, '') === n) || null;
}

// ---------- 预览确认 / 附件 / 自动补全 / 批量预览已拆分为 preview.js，按需加载 ----------
// ---------- 图片录入：客户端压缩（视觉 token 按图片 tile 计费，先省再传） ----------
/** 图片文件 → 压缩后的 data URL（最长边 maxSide，JPEG q）。压缩失败回退原文件，
 *  由调用方自行决定直传（服务端有 8MB 上限）。 */
function compressImage(file, maxSide = 1600, q = 0.85) {
  return new Promise(resolve => {
    try {
      const img = new Image();
      const url = URL.createObjectURL(file);
      const done = v => { try { URL.revokeObjectURL(url); } catch (e) {} resolve(v); };
      img.onload = () => {
        try {
          const scale = Math.min(1, maxSide / Math.max(img.width, img.height));
          const w = Math.max(1, Math.round(img.width * scale));
          const h = Math.max(1, Math.round(img.height * scale));
          const cv = document.createElement('canvas');
          cv.width = w; cv.height = h;
          cv.getContext('2d').drawImage(img, 0, 0, w, h);
          const du = cv.toDataURL('image/jpeg', q);
          done(du && du.length > 30 ? { dataUrl: du, file } : { dataUrl: null, file });
        } catch (e) { done({ dataUrl: null, file }); }   // HEIC 等解不动的格式直传原文件
      };
      img.onerror = () => done({ dataUrl: null, file });
      img.src = url;
    } catch (e) { resolve({ dataUrl: null, file }); }
  });
}

function dataURLtoBlob(dataUrl) {
  const [head, b64] = String(dataUrl).split(',');
  const mime = (head.match(/data:([^;]+)/) || [, 'image/jpeg'])[1];
  const bin = atob(b64);
  const arr = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
  return new Blob([arr], { type: mime });
}

// ---------- 焦点陷阱（21st.dev Dialog 模式核心） ----------
/** 打开 mask 时调用，返回卸载函数。Tab 只在容器内循环，Esc 由调用方自行处理。 */
function trapFocus(container, onEscape) {
  const SEL = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  const prevFocus = document.activeElement && document.activeElement !== document.body ? document.activeElement : null;
  const first = container.querySelector('.modal-x') || container.querySelector(SEL);
  if (first) first.focus();
  const onKey = e => {
    if (e.key === 'Escape') { if (onEscape) { e.preventDefault(); onEscape(); } return; }
    if (e.key !== 'Tab') return;
    const items = Array.from(container.querySelectorAll(SEL)).filter(el => el.offsetParent !== null);
    if (!items.length) return;
    const f = items[0], l = items[items.length - 1];
    if (e.shiftKey && document.activeElement === f) { e.preventDefault(); l.focus(); }
    else if (!e.shiftKey && document.activeElement === l) { e.preventDefault(); f.focus(); }
  };
  container.addEventListener('keydown', onKey);
  return () => {
    container.removeEventListener('keydown', onKey);
    if (prevFocus && document.contains(prevFocus)) { try { prevFocus.focus(); } catch (_) {} }
  };
}

// ---------- 设置抽屉（就地打开设置，不再整页跳转；/settings 深链仍然可用） ----------
/** 内嵌 /settings?embed=1 的玻璃抽屉。复用设置页全部逻辑（单一来源），抽屉只做容器。
 *  关闭时保留实例（表单里改了一半的内容不丢），Esc / 遮罩 / 关闭键均可退出。 */
let __settingsDrawer = null;
function openSettingsDrawer() {
  if (__settingsDrawer) {
    const d = __settingsDrawer;
    d.lastFocus = document.activeElement;
    d.mask.hidden = false;
    d.el.hidden = false;
    d.trap = trapFocus(d.frame, d.close);
    d.frame.focus();
    return;
  }
  const mask = document.createElement('div');
  mask.className = 'mem-mask settings-mask';
  mask.id = '__settingsMask';
  mask.hidden = true;
  const el = document.createElement('aside');
  el.className = 'mem-drawer settings-drawer';
  el.id = '__settingsDrawer';
  el.setAttribute('role', 'dialog');
  el.setAttribute('aria-modal', 'true');
  el.setAttribute('aria-label', '设置');
  el.hidden = true;
  el.innerHTML = `
    <div class="mem-drawer-head settings-drawer-head">
      <div class="mem-drawer-title">
        <span class="mem-ico">⚙</span>
        <div><strong>设置</strong><small>ERP 连接 · 共享模型 · 我的模型（就地修改，即时生效）</small></div>
      </div>
      <a class="settings-drawer-pop" id="__settingsPop" href="/settings" title="在新页打开完整设置" target="_blank" rel="noopener">↗</a>
      <button type="button" class="mem-close settings-close" id="__settingsClose" aria-label="关闭设置">×</button>
    </div>
    <div class="settings-drawer-body">
      <iframe class="settings-drawer-frame" id="__settingsFrame" src="/settings?embed=1" title="设置面板" tabindex="0"></iframe>
    </div>`;
  document.body.appendChild(mask);
  document.body.appendChild(el);
  const frame = el.querySelector('#__settingsFrame');
  const drawer = { mask, el, frame, trap: null, lastFocus: null };
  __settingsDrawer = drawer;
  function closeSettingsDrawer() {
    if (!drawer || drawer.el.hidden) return;
    drawer.el.hidden = true;
    drawer.mask.hidden = true;
    if (drawer.trap) { drawer.trap(); drawer.trap = null; }
    if (drawer.lastFocus && document.contains(drawer.lastFocus)) { try { drawer.lastFocus.focus(); } catch (_) {} }
    drawer.lastFocus = null;
    // 通知宿主页面：设置可能已改（ERP 连接/模型），页面据此重查状态，不必手动刷新
    try { window.dispatchEvent(new CustomEvent('t2s:settings-closed')); } catch (_) {}
  }
  drawer.close = closeSettingsDrawer;
  el.querySelector('#__settingsClose').onclick = closeSettingsDrawer;
  mask.addEventListener('mousedown', e => { if (e.target === mask) closeSettingsDrawer(); });
  document.addEventListener('keydown', function onEsc(e) {
    if (e.key === 'Escape' && __settingsDrawer && !__settingsDrawer.el.hidden) {
      e.preventDefault();
      closeSettingsDrawer();
    }
  });
  // 抽屉里的设置页（iframe）按 Esc 时通过 postMessage 请求关闭
  window.addEventListener('message', e => {
    if (e && e.data && e.data.type === 't2s:close-settings') closeSettingsDrawer();
  });
  // 打开
  drawer.lastFocus = document.activeElement;
  el.hidden = false;
  mask.hidden = false;
  drawer.trap = trapFocus(el.querySelector('.settings-drawer-frame'), closeSettingsDrawer);
  frame.focus();
  return drawer;
}
window.openSettingsDrawer = openSettingsDrawer;
window.closeSettingsDrawer = function () { if (__settingsDrawer) __settingsDrawer.close(); };

// ---------- 命令面板（⌘K / Ctrl+K） ----------
/** 只做导航与填入输入框，绝不触发解析/提交（沿用用户「少一步」偏好）。
 *  入口收敛后，录单 / 导入 / 任务 / 原版 ERP 等能力统一收进这里与助手卡片，不再占据侧边导航。 */
const CMD_ITEMS = [
  { sec: '主入口', ico: '❝', t: 'ERP Agent · 助手', d: '查账随口问；录单直接说，草稿确认后写入', go: () => '/ask' },
  { sec: '主入口', ico: '◫', t: '经营看板', d: '趋势 / 账龄 / 预警，一页看完', go: () => '/dashboard' },
  { sec: '录单与导入', ico: '✎', t: '对话录单', d: '说一句话，AI 拆成草稿', go: () => '/new?mode=ai' },
  { sec: '录单与导入', ico: '▤', t: '表单录单', d: '逐字段精确控制，不依赖 AI', go: () => '/new?mode=form' },
  { sec: '录单与导入', ico: '▦', t: '表格导入与修复', d: 'Excel / CSV 批量导入，先核对再入草稿', go: () => '/new?mode=import' },
  { sec: '运营', ico: '☑', t: '任务中心', d: '巡检队列、待确认任务与事件通知', go: () => '/tasks' },
  { sec: '系统', ico: '❞', t: '演示舞台', d: '输入 → 取证 → 结论，五幕全程可视', go: () => '/demo' },
  { sec: '系统', ico: '⚙', t: '设置', d: 'ERP 连接 · 共享模型 · 我的模型', go: () => (typeof openSettingsDrawer === 'function' ? (openSettingsDrawer(), null) : '/settings') },
  { sec: '系统', ico: '↗', t: '原版 ERP', d: '新标签页打开 jshERP 本体', go: () => { window.open(ERP_URL, '_blank', 'noopener'); return null; } },
];

function commandPalette() {
  const old = $('#__cmdk');
  if (old) { old.remove(); return; }
  if (!_erpUrlPromise) loadErpUrl();

  const mask = document.createElement('div');
  mask.id = '__cmdk';
  mask.className = 'cmdk-mask';
  mask.setAttribute('role', 'dialog');
  mask.setAttribute('aria-modal', 'true');
  mask.setAttribute('aria-label', '命令面板');
  mask.innerHTML = `
    <div class="cmdk">
      <div class="cmdk-input-row">
        <span class="k-ico">⌘</span>
        <input id="__cmdkQ" placeholder="跳转到页面、或执行命令…" autocomplete="off" spellcheck="false">
        <kbd>ESC</kbd>
      </div>
      <div class="cmdk-list" id="__cmdkList" role="listbox"></div>
      <div class="cmdk-foot">
        <span><kbd>↑</kbd><kbd>↓</kbd> 移动</span>
        <span><kbd>↵</kbd> 执行</span>
        <span><kbd>Tab</kbd> 在面板内循环</span>
        <span style="margin-left:auto">Talk2Stock 命令面板</span>
      </div>
    </div>`;
  document.body.appendChild(mask);

  const input = $('#__cmdkQ', mask), list = $('#__cmdkList', mask);
  let shown = CMD_ITEMS.map(it => Object.assign({}, it));
  let sel = 0;

  const fuzzy = (q, item) => {
    if (!q) return true;
    return (item.t + ' ' + item.d + ' ' + item.sec).toLowerCase().includes(q.toLowerCase());
  };

  function render(resetSel) {
    const q = input.value.trim();
    shown = CMD_ITEMS.map(it => Object.assign({}, it)).filter(it => fuzzy(q, it));
    if (resetSel !== false) sel = 0;
    if (sel >= shown.length) sel = Math.max(0, shown.length - 1);
    if (!shown.length) {
      list.innerHTML = '<div class="cmdk-empty">没有匹配的命令<br><span style="font-size:12.5px">试试「看板」「录单」「ERP Agent」</span></div>';
      return;
    }
    let html = '', lastSec = '';
    shown.forEach((it, i) => {
      if (it.sec !== lastSec) { html += `<div class="cmdk-sec">${esc(it.sec)}</div>`; lastSec = it.sec; }
      html += `<div class="cmdk-item" role="option" aria-selected="${i === sel}" data-i="${i}">
        <span class="k-ico">${it.ico}</span>
        <span class="k-body"><span class="k-t">${esc(it.t)}</span><span class="k-d">${esc(it.d)}</span></span>
        <span class="k-hint">↵</span>
      </div>`;
    });
    list.innerHTML = html;
    const on = list.querySelector('[aria-selected="true"]');
    if (on) on.scrollIntoView({ block: 'nearest' });
  }

  function run(i) {
    const it = shown[i];
    if (!it) return;
    close();
    const r = it.go();
    if (r) location.href = r;
  }

  function close() {
    if (untrap) untrap();
    document.removeEventListener('keydown', onGlobal, true);
    mask.remove();
  }

  const onGlobal = e => {
    if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault();
      e.stopImmediatePropagation();   // 防止冒泡阶段的全局监听器又把它打开
      close();
    }
  };

  input.addEventListener('input', render);          // 输入变化 → 选中项回到第一项
  input.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown' || (e.key === 'n' && e.ctrlKey)) {
      e.preventDefault(); if (shown.length) { sel = (sel + 1) % shown.length; render(false); }
    } else if (e.key === 'ArrowUp' || (e.key === 'p' && e.ctrlKey)) {
      e.preventDefault(); if (shown.length) { sel = (sel - 1 + shown.length) % shown.length; render(false); }
    } else if (e.key === 'Enter') {
      e.preventDefault(); run(sel);
    } else if (e.key === 'Escape') {
      e.preventDefault(); close();
    }
  });
  list.addEventListener('click', e => {
    const el = e.target.closest('.cmdk-item');
    if (el) run(+el.dataset.i);
  });
  mask.addEventListener('mousedown', e => { if (e.target === mask) close(); });

  const untrap = trapFocus(mask.querySelector('.cmdk'), close);
  document.addEventListener('keydown', onGlobal, true);
  render();
  input.focus();
}

// 全局快捷键：⌘K / Ctrl+K。输入框内不抢（textarea/input 里 Ctrl+K 仍生效，便于随时唤起）
document.addEventListener('keydown', e => {
  if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K') && !$('#__cmdk')) {
    e.preventDefault();
    commandPalette();
  }
});

// 首次访问给一次轻提示，4.5s 后自动消失（sessionStorage 记住，不重复骚扰）
(function cmdkTip() {
  // 手机端没有物理键盘：快捷提示无意义，且会盖住底部 Tab —— 直接不生成
  if (window.matchMedia && window.matchMedia('(max-width: 900px)').matches) return;
  try {
    if (sessionStorage.getItem('t2s_cmdk_tip')) return;
    sessionStorage.setItem('t2s_cmdk_tip', '1');
  } catch (e) { return; }
  setTimeout(() => {
    if ($('#__cmdk')) return;
    const isMac = /Mac|iPhone|iPad/.test(navigator.platform || '');
    const t = document.createElement('div');
    t.className = 'cmdk-tip';
    t.innerHTML = `按 <kbd>${isMac ? '⌘' : 'Ctrl'}</kbd><kbd>K</kbd> 打开命令面板，快速跳转`;
    document.body.appendChild(t);
    setTimeout(() => { t.classList.add('leaving'); setTimeout(() => t.remove(), 500); }, 4500);
  }, 1200);
})();

// ---------- 侧边导航骨架 ----------
// 入口收敛（用户硬性要求）：左侧导航只剩「助手 / 看板 / 设置」三项。
// 录单、导入、任务、导出、原版 ERP 等能力收进 ⌘K 命令面板与助手能力卡片；
// 「设置」不在导航里整页跳转，而是就地打开抽屉（/settings 深链仍然可用）。
const NAV_ITEMS = [
  ['/ask', '助手', '❝', '助手'],
  ['/dashboard', '看板', '◫', '看板'],
];
const NAV_SETTINGS_TITLE = '设置';
const NAV_SETTINGS_ICO = '⚙';
const NAV_SETTINGS_SHORT = '设置';
const PAGE_TITLE = { '/ask': '助手', '/stage': '演示舞台', '/dashboard': '经营看板', '/tasks': '任务中心', '/new': '录单工具', '/settings': '设置', '/': '工作台' };

function shell(active) {
  document.body.classList.add('has-shell');
  const nav = document.createElement('aside');
  nav.className = 'shell-nav';
  nav.id = '__shellNav';
  nav.setAttribute('aria-label', '主导航');
  const onSettingsPage = active === '/settings';
  const settingsEntry = onSettingsPage
    ? `<a class="nav-item on" href="/settings" aria-current="page"><span class="ico">${NAV_SETTINGS_ICO}</span>${NAV_SETTINGS_TITLE}</a>`
    : `<button type="button" class="nav-item" id="__navSettings" aria-haspopup="dialog" title="就地打开设置"><span class="ico">${NAV_SETTINGS_ICO}</span>${NAV_SETTINGS_TITLE}</button>`;
  nav.innerHTML = `
    <div class="chat-side-top">
      <div class="side-brand">
        <span class="agent-mark"><img src="/avatars/agent-cat-v3.jpg" alt=""></span>
        <div class="side-brand-txt"><strong>Talk2Stock</strong><small>对话式进销存</small></div>
      </div>
      <button type="button" class="chat-side-fold" id="__shellFold" title="收起侧栏" aria-label="收起侧栏">«</button>
    </div>
    <div class="nav-sec">主要入口</div>
    ${NAV_ITEMS.map(([h, t, i]) =>
      `<a class="nav-item${h === active ? ' on' : ''}" href="${h}"${h === active ? ' aria-current="page"' : ''}><span class="ico">${i}</span>${t}</a>`).join('')}
    ${settingsEntry}
    <div class="nav-foot">
      <div class="nav-status"><span class="nav-dot" id="__navDot"></span><span id="__navStat">连接检查中…</span></div>
      <div class="nav-foot-row">
        <div id="__navUser" class="me-chip"></div>
        <button type="button" class="chat-side-acct" id="__navAcct" title="查看账号">账号</button>
      </div>
    </div>`;
  document.body.prepend(nav);

  const mask = document.createElement('div');
  mask.className = 'chat-side-mask';
  mask.id = '__shellMask';
  mask.hidden = true;
  document.body.insertBefore(mask, nav.nextSibling);

  const main = document.createElement('div');
  main.className = 'shell-main';
  while (document.body.children.length > 2) main.appendChild(document.body.children[2]);

  const hdr = document.createElement('header');
  hdr.className = 'shell-header';
  hdr.innerHTML = `
    <div class="agent-brand">
      <button type="button" class="agent-menu" id="__shellMenu" title="展开导航" aria-label="展开导航" aria-expanded="false">☰</button>
      <span class="agent-mark shell-hdr-mark"><img src="/avatars/agent-cat-v3.jpg" alt=""></span>
      <strong>${esc(PAGE_TITLE[active] || 'Talk2Stock')}</strong>
      <span class="agent-presence" id="__hdrPresence">正在连接 ERP</span>
    </div>
    <div class="agent-header-actions">
      <a href="/ask" class="hdr-ask-pill" title="前往 ERP Agent 对话"><span class="ha-ico">❝</span><span class="ha-txt">问 Agent</span></a>
      <button type="button" class="header-cmd-btn" id="__hdrCmd" title="命令面板 (⌘/Ctrl+K)">⌘K</button>
    </div>`;
  main.prepend(hdr);
  document.body.appendChild(main);

  // 手机底部 Tab（统一双端主导航：助手 · 看板 · 设置 · 账号；设置就地开抽屉）
  const tab = document.createElement('div');
  tab.className = 'tabbar';
  tab.innerHTML = NAV_ITEMS.map(([h, t, i, s]) =>
    `<a href="${h}" class="${h === active ? 'on' : ''}"><span class="ico">${i}</span>${s || t}</a>`).join('')
    + (onSettingsPage
      ? `<a href="/settings" class="on"><span class="ico">${NAV_SETTINGS_ICO}</span>${NAV_SETTINGS_SHORT}</a>`
      : `<button type="button" id="__tabSettings" aria-haspopup="dialog"><span class="ico">${NAV_SETTINGS_ICO}</span>${NAV_SETTINGS_SHORT}</button>`)
    + '<a href="javascript:void 0" id="__tabAcct"><span class="ico">◉</span>账号</a>';
  document.body.appendChild(tab);
  const tabAcct = $('#__tabAcct');
  if (tabAcct) tabAcct.onclick = () => accountSheet();
  const navAcct = $('#__navAcct');
  if (navAcct) navAcct.onclick = () => { closeDrawer(); accountSheet(); };
  const tabSettings = $('#__tabSettings');
  if (tabSettings) tabSettings.onclick = () => { closeDrawer(); openSettingsDrawer(); };
  const navSettingsBtn = $('#__navSettings');
  if (navSettingsBtn) navSettingsBtn.onclick = () => { closeDrawer(); openSettingsDrawer(); };
  const hdrCmd = $('#__hdrCmd');
  if (hdrCmd) hdrCmd.onclick = () => commandPalette();

  let shellTrap = null;
  let shellLastFocus = null;
  const closeDrawer = () => {
    if (!nav.classList.contains('is-open')) return;
    nav.classList.remove('is-open');
    mask.hidden = true;
    if (shellTrap) { shellTrap(); shellTrap = null; }
    nav.removeAttribute('role');
    nav.removeAttribute('aria-modal');
    const m = $('#__shellMenu');
    if (m) {
      m.setAttribute('aria-expanded', 'false');
      if (shellLastFocus && document.contains(shellLastFocus)) { try { shellLastFocus.focus(); } catch (_) {} }
    }
    shellLastFocus = null;
  };
  const openDrawer = () => {
    const m = $('#__shellMenu');
    shellLastFocus = m || document.activeElement;
    nav.classList.add('is-open');
    mask.hidden = false;
    nav.setAttribute('role', 'dialog');
    nav.setAttribute('aria-modal', 'true');
    nav.setAttribute('aria-label', '主导航');
    if (m) m.setAttribute('aria-expanded', 'true');
    shellTrap = trapFocus(nav, closeDrawer);
  };
  const menuBtn = $('#__shellMenu');
  if (menuBtn) {
    menuBtn.onclick = () => {
      if (matchMedia('(max-width:900px)').matches) {
        nav.classList.contains('is-open') ? closeDrawer() : openDrawer();
        return;
      }
      const collapsed = document.body.classList.toggle('side-collapsed');
      try { localStorage.setItem('t2s_side_collapsed', collapsed ? '1' : '0'); } catch (_) {}
    };
  }
  const foldBtn = $('#__shellFold');
  if (foldBtn) {
    foldBtn.onclick = () => {
      if (matchMedia('(max-width:900px)').matches) { closeDrawer(); return; }
      document.body.classList.add('side-collapsed');
      try { localStorage.setItem('t2s_side_collapsed', '1'); } catch (_) {}
    };
  }
  mask.onclick = closeDrawer;
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeDrawer(); });
  try { if (localStorage.getItem('t2s_side_collapsed') === '1') document.body.classList.add('side-collapsed'); } catch (_) {}

  // ERP 连接状态（同步左侧边栏与顶栏）
  api('/api/master').then(() => {
    const d = $('#__navDot'), s = $('#__navStat'), p = $('#__hdrPresence');
    if (d) d.className = 'nav-dot ok';
    if (s) s.textContent = 'ERP 已连接';
    if (p) { p.textContent = 'ERP 在线'; p.classList.add('is-online'); }
  }).catch(() => {
    const d = $('#__navDot'), s = $('#__navStat'), p = $('#__hdrPresence');
    if (d) d.className = 'nav-dot bad';
    if (s) s.textContent = 'ERP 未连接';
    if (p) { p.textContent = 'ERP 待连接'; p.classList.add('is-offline'); }
  });

  // 登录者徽章（401 时 api() 会先弹登录框，成功后再回来刷新）
  renderUserChip();
  // 原版 ERP 单一链接：设置页自己会从 /api/config 取，其余页在此统一派生
  if (active !== '/settings') loadErpUrl();

  return main;
}

// 页面头（各页可选调用）
function pageHead(crumb, title, sub) {
  return `<div class="page-head">
    <div class="crumb">${esc(crumb)}</div>
    <h1>${esc(title)}</h1>
    ${sub ? `<div class="sub">${esc(sub)}</div>` : ''}
  </div>`;
}
