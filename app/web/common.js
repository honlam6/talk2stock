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
// v9 ActionDraft 15 类业务类型（仅用于动作草稿/舞台/编辑器展示；legacy /api/resolve 仍只用 BIZ 6 类）
const V9_BIZ = Object.assign({}, BIZ, {
  purchase_apply:  { label: '请购单', party: '供应商', dir: 'in'  },
  purchase_order:  { label: '采购订单', party: '供应商', dir: 'in'  },
  sale_order:      { label: '销售订单', party: '客户', dir: 'out' },
  retail_out:      { label: '零售出库', party: '会员', dir: 'out' },
  retail_back:     { label: '零售退货', party: '会员', dir: 'in'  },
  allocation_out:  { label: '调拨出库', party: '内部', dir: 'out' },
  assemble:        { label: '组装单', party: '内部', dir: 'in'  },
  disassemble:     { label: '拆卸单', party: '内部', dir: 'out' },
  stocktake:       { label: '盘点录入', party: '内部', dir: 'in'  },
});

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
    const done = v => {
      if (mask._done) return;
      mask._done = true;
      if (untrap) untrap();
      if (window.closeTopLayer) closeTopLayer(mask, () => mask.remove());
      else mask.remove();
      resolve(v);
    };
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
    const done = v => {
      if (mask._done) return;
      mask._done = true;
      if (untrap) untrap();
      if (window.closeTopLayer) closeTopLayer(mask, () => mask.remove());
      else mask.remove();
      resolve(v);
    };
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
    if (window.closeTopLayer) closeTopLayer(mask, () => mask.remove());
    else mask.remove();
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

// ---------- 原版 ERP 链接与公共元数据：使用 /api/meta（任意已登录角色可读，避免非管理员 403） ----------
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
let _metaPromise = null;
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
function loadMeta(force) {
  if (_metaPromise && !force) return _metaPromise;
  _metaPromise = api('/api/meta').then(r => {
    if (r && r.ok && r.erp_ui_url) setErpBase(r.erp_ui_url);
    return r;
  }).catch(() => api('/api/auth/me').catch(() => null));
  return _metaPromise;
}
function loadErpUrl() {
  if (_erpUrlPromise) return _erpUrlPromise;
  _erpUrlPromise = loadMeta().then(r => {
    if (r && r.erp_ui_url) setErpBase(r.erp_ui_url);
    return ERP_URL;
  }).catch(() => ERP_URL);
  return _erpUrlPromise;
}
window.loadMeta = loadMeta;
window.setErpBase = setErpBase;
window.loadErpUrl = loadErpUrl;
window.applyErpLinks = applyErpLinks;

// ---------- 共享 SSE 流式读取器（CRLF 归一化 + 多行 data: + 401 重试 + Abort 安全） ----------
async function streamSSE(url, body, handlers, signal, _retried) {
  const h = handlers || {};
  const headers = { 'Content-Type': 'application/json' };
  const cred = localStorage.getItem('t2s_pass');
  if (cred) headers['X-T2S-Pass'] = cred;
  const resp = await fetch(url, {
    method: 'POST',
    headers,
    body: typeof body === 'string' ? body : JSON.stringify(body || {}),
    signal,
  });
  if (resp.status === 401) {
    if (!_retried && typeof askLogin === 'function') {
      const c = await askLogin();
      if (c) {
        localStorage.setItem('t2s_pass', c);
        if (typeof renderUserChip === 'function') renderUserChip();
        return streamSSE(url, body, handlers, signal, true);
      }
    }
    throw new Error('登录已过期，请登录后重试');
  }
  const ctype = (resp.headers.get('content-type') || '').toLowerCase();
  if (ctype.includes('application/json')) {
    const jr = await resp.json();
    if (h.onJson) await h.onJson(jr);
    return { mode: 'json', data: jr };
  }
  if (!resp.ok || !resp.body) throw new Error('连接未完成（HTTP ' + resp.status + '）');
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let count = 0;
  try {
    while (true) {
      const read = await reader.read();
      if (h.onChunk) h.onChunk();
      if (read.done) break;
      buffer += decoder.decode(read.value, { stream: true });
      buffer = buffer.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
      let idx;
      while ((idx = buffer.indexOf('\n\n')) >= 0) {
        const chunk = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        const dataLines = chunk.split('\n')
          .filter(l => l.startsWith('data:'))
          .map(l => l.slice(5).trimStart());
        if (!dataLines.length) continue;
        const payloadStr = dataLines.join('\n').trim();
        if (!payloadStr || payloadStr === '[DONE]') continue;
        let ev;
        try { ev = JSON.parse(payloadStr); } catch (_) { continue; }
        count++;
        if (h.onEvent) await h.onEvent(ev);
      }
    }
    const tail = buffer.trim();
    if (tail) {
      const dataLines = tail.split('\n')
        .filter(l => l.startsWith('data:'))
        .map(l => l.slice(5).trimStart());
      if (dataLines.length) {
        const payloadStr = dataLines.join('\n').trim();
        if (payloadStr && payloadStr !== '[DONE]') {
          try {
            const ev = JSON.parse(payloadStr);
            count++;
            if (h.onEvent) await h.onEvent(ev);
          } catch (_) {}
        }
      }
    }
  } finally {
    try { reader.releaseLock(); } catch (_) {}
  }
  if (h.onClose) h.onClose(count);
  return { mode: 'sse', count };
}
window.streamSSE = streamSSE;

// ---------- 顶层弹层 / 抽屉退场动画助手（Modern Web Guidance fallback） ----------
let _supportsDisplayTransition;
function canTransitionDisplay() {
  if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
  if (!window.CSS || !CSS.supports || !CSS.supports('transition-behavior', 'allow-discrete') || !document.body) {
    return false;
  }
  const probe = document.createElement('div');
  probe.style.cssText = 'transition: display 1s allow-discrete !important; display: block;';
  document.body.appendChild(probe);
  getComputedStyle(probe).display;
  probe.style.display = 'none';
  _supportsDisplayTransition = getComputedStyle(probe).display === 'block';
  probe.remove();
  return _supportsDisplayTransition;
}
function supportsTopLayerExit() {
  return !!(window.CSS && CSS.supports && CSS.supports('overlay', 'auto') && canTransitionDisplay());
}
async function closeTopLayer(element, onDone) {
  if (!element) { if (onDone) onDone(); return; }
  const isNativeDialog = typeof HTMLDialogElement !== 'undefined' && element instanceof HTMLDialogElement;
  const isPopover = element.hasAttribute && element.hasAttribute('popover');
  const finish = () => {
    if (isNativeDialog && element.open && typeof element.close === 'function') element.close();
    else if (isPopover && typeof element.hidePopover === 'function') { try { element.hidePopover(); } catch (_) {} }
    if (onDone) onDone();
  };
  if ((isNativeDialog || isPopover) && supportsTopLayerExit()) {
    finish();
    return;
  }
  element.setAttribute('data-closing', '');
  const animations = typeof element.getAnimations === 'function' ? element.getAnimations({ subtree: true }) : [];
  if (animations.length > 0) {
    await Promise.race([
      Promise.allSettled(animations.map(a => a.finished)),
      new Promise(r => setTimeout(r, 320)),
    ]);
  }
  if (!element.hasAttribute('data-closing')) return;
  element.removeAttribute('data-closing');
  finish();
}
window.closeTopLayer = closeTopLayer;

// ---------- 零依赖安全 Markdown 渲染器（GFM 表格 / 代码复制 / 下载按钮无嵌套 <a>） ----------
function mdInline(s) {
  let out = esc(s);
  const codes = [];
  out = out.replace(/`([^`\n]+)`/g, (_, c) => {
    const i = codes.length;
    codes.push('<code class="md-code">' + c + '</code>');
    return '\x00C' + i + '\x00';
  });
  const links = [];
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, href) => {
    if (!/^(\/api\/|https?:\/\/)/i.test(href)) return label;
    const isExp = /^\/api\/(?:v2\/)?exports\//i.test(href);
    const i = links.length;
    links.push('<a class="' + (isExp ? 'md-download' : 'md-link') + '" href="' + href + '"' + (isExp ? ' download' : ' target="_blank" rel="noopener noreferrer"') + '>' + (isExp ? '⬇ ' : '') + label + '</a>');
    return '\x00L' + i + '\x00';
  });
  out = out.replace(/(^|[\s（(：:])(\/api\/(?:v2\/)?exports\/[^\s）),，。；;<>"]+)/g, (_, pre, href) => {
    const rawName = href.split('/').pop() || '下载报表';
    let fname = rawName;
    try { fname = decodeURIComponent(rawName); } catch (_) { fname = rawName; }
    const i = links.length;
    links.push('<a class="md-download" href="' + href + '" download="' + esc(fname) + '">⬇ ' + esc(fname) + '</a>');
    return pre + '\x00L' + i + '\x00';
  });
  out = out.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/(^|[\s（(「【，,；;：:])\*([^\s*][^*\n]*?[^\s*])\*(?=$|[\s）)」】，,。；;：:!?！？])/g, '$1<em>$2</em>');
  out = out.replace(/\x00L(\d+)\x00/g, (_, i) => links[+i] || '');
  out = out.replace(/\x00C(\d+)\x00/g, (_, i) => codes[+i] || '');
  return out;
}
function _mdSplitTableRow(line) {
  let t = (line || '').trim();
  if (t.startsWith('|')) t = t.slice(1);
  if (t.endsWith('|')) t = t.slice(0, -1);
  return t.split('|').map(c => c.trim());
}
function _mdIsTableSep(line) {
  return /^\s*\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/.test(line || '');
}
function _mdParseTableAligns(line) {
  return _mdSplitTableRow(line).map(c => {
    const l = c.startsWith(':'), r = c.endsWith(':');
    return l && r ? 'center' : (r ? 'right' : 'left');
  });
}
function renderMarkdown(raw) {
  const src = String(raw || '').replace(/\r\n?/g, '\n').trim();
  if (!src) return '';
  const blocks = [];
  const fenced = [];
  const text = src.replace(/```([^\n]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const i = fenced.length;
    const body = code.replace(/\n$/, '');
    fenced.push('<div class="md-pre-wrap"><button type="button" class="md-copy-btn" data-copy-code="1">复制</button><pre class="md-pre"><code>' + esc(body) + '</code></pre></div>');
    return '\n\x00F' + i + '\x00\n';
  });
  const lines = text.split('\n');
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    const fm = line.trim().match(/^\x00F(\d+)\x00$/);
    if (fm) { blocks.push(fenced[+fm[1]] || ''); i++; continue; }
    const hm = line.match(/^(#{1,4})\s+(.+)$/);
    if (hm) {
      const lvl = Math.min(4, Math.max(2, hm[1].length + 1));
      blocks.push('<h' + lvl + ' class="md-h md-h' + hm[1].length + '">' + mdInline(hm[2].trim()) + '</h' + lvl + '>');
      i++; continue;
    }
    if (/^\s*([-*_])\1{2,}\s*$/.test(line)) { blocks.push('<hr class="md-hr">'); i++; continue; }
    if (line.includes('|') && i + 1 < lines.length && _mdIsTableSep(lines[i + 1])) {
      const head = _mdSplitTableRow(line);
      const aligns = _mdParseTableAligns(lines[i + 1]);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        rows.push(_mdSplitTableRow(lines[i]));
        i++;
      }
      const cleanCell = v => String(v || '').replace(/\*\*/g, '').replace(/`/g, '').trim();
      const isDateOrId = s => /^\d{4}[-/]\d{1,2}/.test(s) || /^0\d{4,}$/.test(s) || /^[A-Za-z]{1,6}[-_]?\d{4,}$/.test(s) || /^1[3-9]\d{9}$/.test(s);
      const parseNum = s => {
        if (!s || isDateOrId(s)) return null;
        const m = s.match(/^([¥￥+-]?)\s*(\d[\d,]*(?:\.\d+)?)\s*[%元卷箱瓶件个单次条台盒包袋套组笔天]?$/);
        if (!m) return null;
        const n = Number(m[2].replace(/,/g, ''));
        return Number.isFinite(n) ? (m[1] === '-' ? -n : n) : null;
      };
      const colStats = head.map((h, ci) => {
        if (rows.length < 3) return null;
        if (/(日期|时间|单号|编号|编码|条码|电话|手机|账号|\bid\b|序号|年份|月份|排名)/i.test(cleanCell(h))) return null;
        let nonEmpty = 0, numCnt = 0, maxAbs = 0;
        for (let ri = 0; ri < rows.length; ri++) {
          const s = cleanCell(rows[ri][ci]);
          if (!s || s === '—' || s === '-' || s === '--' || /^n\/a$/i.test(s)) continue;
          nonEmpty++;
          if (isDateOrId(s)) return null;
          const v = parseNum(s);
          if (v !== null) {
            numCnt++;
            if (Math.abs(v) > maxAbs) maxAbs = Math.abs(v);
          }
        }
        if (nonEmpty < 3 || (numCnt / nonEmpty) < 0.6 || maxAbs <= 0) return null;
        return { maxAbs };
      });
      const ths = head.map((c, ci) => '<th style="text-align:' + (aligns[ci] || 'left') + '">' + mdInline(c) + '</th>').join('');
      const trs = rows.map(r => '<tr>' + head.map((_, ci) => {
        const rawCell = r[ci] || '';
        const cleaned = cleanCell(rawCell);
        const isNum = /^[¥￥+-]?\d[\d,]*(?:\.\d+)?[%元卷箱瓶件个单次条台盒包袋套组笔天]?$/.test(cleaned);
        const align = aligns[ci] && aligns[ci] !== 'left' ? aligns[ci] : (isNum ? 'right' : 'left');
        const st = colStats[ci];
        const parsed = st ? parseNum(cleaned) : null;
        if (st && parsed !== null) {
          const pct = Math.max(4, Math.min(96, Math.round((Math.abs(parsed) / st.maxAbs) * 96)));
          return '<td class="md-num md-bar" style="text-align:' + align + ';--bar-pct:' + pct + '%">' + mdInline(rawCell) + '</td>';
        }
        return '<td class="' + (isNum ? 'md-num' : '') + '" style="text-align:' + align + '">' + mdInline(rawCell) + '</td>';
      }).join('') + '</tr>').join('');
      blocks.push('<div class="md-table-wrap"><table class="md-table"><thead><tr>' + ths + '</tr></thead><tbody>' + trs + '</tbody></table></div>');
      continue;
    }
    if (/^\s*[-*•]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push('<li>' + mdInline(lines[i].replace(/^\s*[-*•]\s+/, '')) + '</li>');
        i++;
      }
      blocks.push('<ul class="md-list">' + items.join('') + '</ul>');
      continue;
    }
    if (/^\s*\d+[.、]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+[.、]\s+/.test(lines[i])) {
        items.push('<li>' + mdInline(lines[i].replace(/^\s*\d+[.、]\s+/, '')) + '</li>');
        i++;
      }
      blocks.push('<ol class="md-list">' + items.join('') + '</ol>');
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(mdInline(lines[i].replace(/^\s*>\s?/, '')));
        i++;
      }
      blocks.push('<blockquote class="md-quote">' + qLines.join('<br>') + '</blockquote>');
      continue;
    }
    const pLines = [];
    while (i < lines.length && lines[i].trim()
      && !/^(#{1,4})\s+/.test(lines[i])
      && !/^\s*([-*_])\1{2,}\s*$/.test(lines[i])
      && !/^\s*[-*•]\s+/.test(lines[i])
      && !/^\s*\d+[.、]\s+/.test(lines[i])
      && !/^\s*>\s?/.test(lines[i])
      && !/^\x00F\d+\x00$/.test(lines[i].trim())
      && !(lines[i].includes('|') && i + 1 < lines.length && _mdIsTableSep(lines[i + 1]))) {
      pLines.push(mdInline(lines[i]));
      i++;
    }
    blocks.push('<p class="md-p">' + pLines.join('<br>') + '</p>');
  }
  return blocks.join('');
}
window.renderMarkdown = renderMarkdown;
window.mdInline = mdInline;

// ---------- 提取回答与取证中的报表导出信息（供 elevated 导出下载卡使用） ----------
function extractExportArtifacts(item) {
  const it = item || {};
  const map = new Map();
  let emptyWarning = false;
  let emptyReason = '';
  const cleanUrl = u => String(u || '').replace(/[),，。；;<>`"'\]】）]+$/g, '').trim();
  const safeDecode = s => { try { return decodeURIComponent(s); } catch (_) { return s; } };
  const addUrl = (url, meta) => {
    const u = cleanUrl(url);
    if (!/^\/api\/(?:v2\/)?exports\//i.test(u)) return;
    const rawName = u.split('/').pop() || 'report.xlsx';
    const fname = (meta && meta.filename) || safeDecode(rawName);
    const ext = ((meta && meta.format) || (fname.split('.').pop() || '')).toLowerCase();
    const fmt = ext === 'csv' ? 'csv' : 'xlsx';
    const prev = map.get(u);
    const rows = (meta && typeof meta.rows === 'number' && Number.isFinite(meta.rows)) ? meta.rows : (prev ? prev.rows : null);
    map.set(u, { url: u, filename: fname, format: fmt, rows });
  };
  const scanText = txt => {
    if (!txt) return;
    const s = String(txt);
    if (/EMPTY_EXPORT_ROWS/i.test(s) || /(?:导出|报表).{0,16}(?:0\s*行|为空|无有效数据)/i.test(s)) {
      emptyWarning = true;
      if (!emptyReason) emptyReason = '本次查询结果为空（0 行），未生成可下载的有效报表';
    }
    const re = /\/api\/(?:v2\/)?exports\/[^\s）),，。；;<>`"'\]】]+/gi;
    let m;
    while ((m = re.exec(s)) !== null) {
      addUrl(m[0], null);
    }
  };
  const inspectObj = obj => {
    if (!obj) return;
    if (typeof obj === 'string') {
      scanText(obj);
      const t = obj.trim();
      if (t.startsWith('{') || t.startsWith('[')) {
        try { inspectObj(JSON.parse(t)); } catch (_) {}
      }
      return;
    }
    if (typeof obj !== 'object') return;
    if (obj.error_code === 'EMPTY_EXPORT_ROWS' || obj.code === 'EMPTY_EXPORT_ROWS' || obj.reason === 'EMPTY_EXPORT_ROWS') {
      emptyWarning = true;
      if (obj.message) emptyReason = String(obj.message);
    }
    if (obj.download_url) {
      const rNum = typeof obj.rows === 'number' ? obj.rows : (typeof obj.row_count === 'number' ? obj.row_count : null);
      if (rNum === 0) {
        emptyWarning = true;
        if (!emptyReason) emptyReason = '本次导出共 0 行，请调整筛选条件后重试';
      }
      addUrl(obj.download_url, { filename: obj.filename, format: obj.format, rows: rNum });
    }
    if (obj.summary) scanText(obj.summary);
    if (obj.note) scanText(obj.note);
    if (obj.error) scanText(obj.error);
    if (obj.message && /导出|EMPTY_EXPORT_ROWS|0\s*行/i.test(String(obj.message))) scanText(obj.message);
    if (Array.isArray(obj.files)) obj.files.forEach(inspectObj);
    if (Array.isArray(obj.exports)) obj.exports.forEach(inspectObj);
    if (obj.data && typeof obj.data === 'object') inspectObj(obj.data);
  };
  scanText(it.answer || it.message || '');
  (Array.isArray(it.steps) ? it.steps : []).forEach(st => {
    if (!st) return;
    if (st.observation) inspectObj(st.observation);
    if (st.note) scanText(st.note);
    if (st.error) scanText(st.error);
    if (st.tool === 'export_report' && st.ok === false) {
      emptyWarning = true;
      if (!emptyReason && st.error) emptyReason = String(st.error);
    }
  });
  (Array.isArray(it.evidence) ? it.evidence : []).forEach(ev => inspectObj(ev));
  (Array.isArray(it.warnings) ? it.warnings : []).forEach(w => scanText(w));
  const files = Array.from(map.values());
  return { files, emptyWarning, emptyReason };
}
window.extractExportArtifacts = extractExportArtifacts;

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
    d.mask.removeAttribute('data-closing');
    d.el.removeAttribute('data-closing');
    d.mask.hidden = false;
    d.el.hidden = false;
    d.trap = trapFocus(d.el, d.close);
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
      <iframe class="settings-drawer-frame" id="__settingsFrame" src="/settings?embed=1" title="设置面板"></iframe>
    </div>`;
  document.body.appendChild(mask);
  document.body.appendChild(el);
  const drawer = { mask, el, trap: null, lastFocus: null };
  __settingsDrawer = drawer;
  function closeSettingsDrawer() {
    if (!drawer || drawer.el.hidden) return;
    if (drawer.trap) { drawer.trap(); drawer.trap = null; }
    drawer.mask.setAttribute('data-closing', '');
    closeTopLayer(drawer.el, () => {
      drawer.el.hidden = true;
      drawer.mask.hidden = true;
      drawer.mask.removeAttribute('data-closing');
      if (drawer.lastFocus && document.contains(drawer.lastFocus)) { try { drawer.lastFocus.focus(); } catch (_) {} }
      drawer.lastFocus = null;
      try { window.dispatchEvent(new CustomEvent('t2s:settings-closed')); } catch (_) {}
    });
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
  // 抽屉里的设置页（iframe）按 Esc 时通过 postMessage 请求关闭（校验同源）
  window.addEventListener('message', e => {
    if (e.origin !== location.origin) return;
    if (e && e.data && e.data.type === 't2s:close-settings') closeSettingsDrawer();
  });
  drawer.lastFocus = document.activeElement;
  el.hidden = false;
  mask.hidden = false;
  drawer.trap = trapFocus(el, closeSettingsDrawer);
  return drawer;
}
window.openSettingsDrawer = openSettingsDrawer;
window.closeSettingsDrawer = function () { if (__settingsDrawer) __settingsDrawer.close(); };

// ---------- 统一精绘线性 SVG 图标库（双端清晰锐利，零外部依赖） ----------
const T2S_SVG = {
  workbench: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l2.2 4.8L19 10l-4.8 2.2L12 17l-2.2-4.8L5 10l4.8-2.2L12 3z"/><path d="M19 15l1 2.2L22 18l-2 .8L19 21l-1-2.2L16 18l2-.8L19 15z"/></svg>',
  dashboard: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7.5" height="9" rx="2"/><rect x="13.5" y="3" width="7.5" height="5.5" rx="2"/><rect x="13.5" y="11.5" width="7.5" height="9.5" rx="2"/><rect x="3" y="15" width="7.5" height="6" rx="2"/></svg>',
  tasks: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3.5" y="3.5" width="17" height="17" rx="4"/><path d="M8.5 12.2l2.4 2.4 4.8-5.2"/></svg>',
  memory: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2.8L20 7.4v9.2L12 21.2 4 16.6V7.4L12 2.8z"/><circle cx="12" cy="12" r="2.8"/></svg>',
  settings: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3h.1a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8v.1a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>',
  account: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="8.5" r="3.5"/><path d="M5 19.5a7 7 0 0 1 14 0"/></svg>',
  stage: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 6.5l1.7 3.8L17.5 12l-3.8 1.7L12 17.5l-1.7-3.8L6.5 12l3.8-1.7L12 6.5z"/></svg>',
  table: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3.5" y="4.5" width="17" height="15" rx="2.5"/><path d="M3.5 9.5h17M9.5 9.5v10"/></svg>',
  external: '<svg class="t2s-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 4h6v6M10 14L20 4"/><path d="M18 14v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5"/></svg>',
};
window.T2S_SVG = T2S_SVG;

// ---------- 命令面板（⌘K / Ctrl+K） ----------
/** 只做导航与触发就地抽屉/工具，绝不触发解析/提交。 */
const CMD_ITEMS = [
  { sec: '工作区', ico: T2S_SVG.workbench, t: '智能工作台', d: '查账随口问；录单直接说，草稿确认后写入', go: () => '/ask' },
  { sec: '工作区', ico: T2S_SVG.dashboard, t: '经营驾驶舱', d: '趋势 / 账龄 / 预警 / 智能补货，一页看完', go: () => '/dashboard' },
  { sec: '工作区', ico: T2S_SVG.tasks, t: '待办中心', d: '巡检队列、待确认任务与事件通知', go: () => '/tasks' },
  { sec: '效率工具', ico: T2S_SVG.table, t: '表格导入与修复', d: 'Excel / CSV 批量导入，先核对再入草稿', go: () => (typeof window.openImportTool === 'function' ? (window.openImportTool(), null) : '/ask?open=import') },
  { sec: '效率工具', ico: T2S_SVG.memory, t: '业务记忆', d: '维护常驻经营规则、往来别名与价格政策', go: () => (typeof window.toggleMemDrawer === 'function' ? (window.toggleMemDrawer(true), null) : '/ask?open=memory') },
  { sec: '系统', ico: T2S_SVG.stage, t: '演示舞台', d: '输入 → 取证 → 结论，实时轨迹与回放', go: () => '/stage' },
  { sec: '系统', ico: T2S_SVG.settings, t: '系统设置', d: 'ERP 连接 · 共享模型 · 我的模型', go: () => (typeof openSettingsDrawer === 'function' ? (openSettingsDrawer(), null) : '/settings') },
  { sec: '系统', ico: T2S_SVG.external, t: '原版 ERP', d: '新标签页打开 jshERP 本体', go: () => { window.open(ERP_URL, '_blank', 'noopener'); return null; } },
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
    if (mask._closing) return;
    mask._closing = true;
    if (untrap) untrap();
    document.removeEventListener('keydown', onGlobal, true);
    if (window.closeTopLayer) closeTopLayer(mask, () => mask.remove());
    else mask.remove();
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
// 统一 3 项清晰工作区视图：智能工作台 / 经营驾驶舱 / 待办中心（带实时待确认角标）。
// 底部固定触发器：业务记忆 / 系统设置（就地抽屉） / 账号。
const NAV_ITEMS = [
  ['/ask', '智能工作台', T2S_SVG.workbench, '工作台'],
  ['/dashboard', '经营驾驶舱', T2S_SVG.dashboard, '驾驶舱'],
  ['/tasks', '待办中心', T2S_SVG.tasks, '待办'],
];
const NAV_SETTINGS_TITLE = '系统设置';
const NAV_SETTINGS_ICO = T2S_SVG.settings;
const NAV_SETTINGS_SHORT = '设置';
const PAGE_TITLE = { '/ask': '智能工作台', '/stage': '演示舞台', '/dashboard': '经营驾驶舱', '/tasks': '待办中心', '/settings': '系统设置', '/': '智能工作台' };

function refreshTasksBadge() {
  api('/api/v2/tasks?status=pending').then(r => {
    const n = (r && r.ok && Array.isArray(r.tasks)) ? r.tasks.length : 0;
    document.querySelectorAll('[data-tasks-badge]').forEach(el => {
      el.textContent = n > 99 ? '99+' : String(n);
      el.hidden = n <= 0;
    });
  }).catch(() => {});
}
window.refreshTasksBadge = refreshTasksBadge;

function shell(active) {
  document.body.classList.add('has-shell');
  const nav = document.createElement('aside');
  nav.className = 'shell-nav';
  nav.id = '__shellNav';
  nav.setAttribute('aria-label', '主导航');
  const onSettingsPage = active === '/settings';
  const settingsEntry = onSettingsPage
    ? `<a class="nav-item on" href="/settings" aria-current="page"><span class="ico">${NAV_SETTINGS_ICO}</span><span>${NAV_SETTINGS_TITLE}</span></a>`
    : `<button type="button" class="nav-item" id="__navSettings" aria-haspopup="dialog" title="就地打开系统设置"><span class="ico">${NAV_SETTINGS_ICO}</span><span>${NAV_SETTINGS_TITLE}</span></button>`;
  nav.innerHTML = `
    <div class="chat-side-top">
      <div class="side-brand">
        <span class="agent-mark"><img src="/avatars/agent-cat-v3.jpg" alt=""></span>
        <div class="side-brand-txt"><strong>Talk2Stock</strong><small>智能进销存</small></div>
      </div>
      <button type="button" class="chat-side-fold" id="__shellFold" title="收起侧栏" aria-label="收起侧栏">«</button>
    </div>
    <div class="nav-sec">工作空间</div>
    ${NAV_ITEMS.map(([h, t, i]) =>
      `<a class="nav-item${h === active ? ' on' : ''}" href="${h}"${h === active ? ' aria-current="page"' : ''}><span class="ico">${i}</span><span>${t}</span>${h === '/tasks' ? '<em class="nav-badge" data-tasks-badge hidden>0</em>' : ''}</a>`).join('')}
    <div class="nav-foot">
      <div class="shell-foot-triggers">
        <a class="nav-item nav-item-sub" href="/ask?open=memory" title="管理持久业务记忆"><span class="ico">${T2S_SVG.memory}</span><span>业务记忆</span></a>
        ${settingsEntry}
      </div>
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
      <a href="/ask" class="hdr-ask-pill" title="前往智能工作台"><span class="ha-ico">${T2S_SVG.workbench}</span><span class="ha-txt">工作台</span></a>
      <button type="button" class="header-cmd-btn" id="__hdrCmd" title="命令面板 (⌘/Ctrl+K)">⌘K</button>
    </div>`;
  main.prepend(hdr);
  document.body.appendChild(main);

  // 手机底部 Tab（统一双端主导航：工作台 · 驾驶舱 · 待办 · 设置 · 账号）
  const tab = document.createElement('nav');
  tab.className = 'tabbar';
  tab.setAttribute('aria-label', '快捷导航');
  tab.innerHTML = NAV_ITEMS.map(([h, t, i, s]) =>
    `<a href="${h}" class="${h === active ? 'on' : ''}"${h === active ? ' aria-current="page"' : ''}><span class="ico">${i}</span><span>${s || t}</span>${h === '/tasks' ? '<em class="tab-badge" data-tasks-badge hidden>0</em>' : ''}</a>`).join('')
    + (onSettingsPage
      ? `<a href="/settings" class="on" aria-current="page"><span class="ico">${NAV_SETTINGS_ICO}</span><span>${NAV_SETTINGS_SHORT}</span></a>`
      : `<button type="button" id="__tabSettings" aria-haspopup="dialog"><span class="ico">${NAV_SETTINGS_ICO}</span><span>${NAV_SETTINGS_SHORT}</span></button>`)
    + '<button type="button" id="__tabAcct"><span class="ico">' + T2S_SVG.account + '</span><span>账号</span></button>';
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
  // 待办徽章（静默拉取待确认任务数）
  refreshTasksBadge();
  // 原版 ERP 单一链接：设置页自己会从 /api/config 取，其余页走公共 /api/meta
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
