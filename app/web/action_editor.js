/* ============================================================
   Talk2Stock · ActionEditor（DOM 视图层，零依赖 R1）
   状态全部托管给 ActionEditorCore；本文件只负责渲染与事件。
   设计原则：渐进披露（核心字段一眼看清，空可选字段自动折叠）、清晰风险分级、一键确认。
   ============================================================ */
(function (root) {
  'use strict';
  var Core = root.ActionEditorCore || (typeof require === 'function' ? require('./action_editor_core.js') : null);
  if (!Core) { throw new Error('ActionEditorCore 未加载'); }

  var KIND_LABELS = {
    'bill.create': '新建单据', 'bill.update': '修改单据', 'bill.audit': '审核单据',
    'bill.unaudit': '反审核单据', 'bill.void': '作废单据', 'order.close': '强制结案',
    'finance.create': '新建财务单', 'finance.update': '修改财务单', 'finance.audit': '审核财务单',
    'finance.unaudit': '反审核财务单', 'finance.void': '作废财务单',
    'master.create': '新建档案', 'master.update': '修改档案', 'master.toggle': '启停用档案'
  };
  var DOMAIN_LABELS = {
    purchase: '采购', sales: '销售', retail: '零售', inventory: '仓储',
    finance: '财务', master: '主数据', report: '报表', workflow: '流程',
    system: '系统', core: '核心'
  };
  var STATUS_LABELS = {
    draft: '待确认', clarifying: '需补充', committed: '已写入', dismissed: '已驳回', failed: '失败'
  };
  var RISK_TEXT = {
    L1: '新增写入', L2: '变更审核', L3: '高危作废'
  };
  var TYPE_BADGE_MAP = {
    purchase_in: '采购', purchase_return: '采退', sale_out: '销售', sale_return: '销退',
    other_in: '入库', other_out: '出库', transfer: '调拨', assemble: '组装', stocktake: '盘点',
    receipt: '收款', payment: '付款', income: '收入', expense: '支出', advance_in: '预收', advance_out: '预付'
  };
  function fmtMoney(v) {
    var n = Number(v) || 0;
    return n.toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  }
  function slotTaxInfo(s) {
    var d = (s && s.action_draft) || {};
    var p = d.payload || {};
    if (s && (s.kind === 'finance.create' || s.kind === 'finance.update')) {
      return { hasTax: false, taxTotal: 0, rates: [] };
    }
    var rows = (p.items || p.rows) || [];
    var taxTotalRaw = Number(p.tax_total !== undefined ? p.tax_total : (p.taxTotal !== undefined ? p.taxTotal : p.tax_money)) || 0;
    var rateSet = {};
    var rowTaxSum = 0;
    var hasRowTax = false;
    if (Array.isArray(rows) && rows.length) {
      rows.forEach(function (row, idx) {
        if (!row) { return; }
        var id = row.id !== undefined ? row.id : idx;
        var key = String(id);
        if (s && s.itemDeletes && s.itemDeletes[key]) { return; }
        var ed = (s && s.itemEdits && s.itemEdits[key]) || {};
        var rate = Number(ed.taxRate !== undefined ? ed.taxRate : (row.taxRate !== undefined ? row.taxRate : row.tax_rate)) || 0;
        var tm = Number(row.taxMoney !== undefined ? row.taxMoney : row.tax_money) || 0;
        if (rate > 0 || tm > 0) { hasRowTax = true; }
        if (rate > 0) {
          rateSet[String(rate).replace(/\.0+$/, '')] = true;
          rowTaxSum += rowAmountOf(s, row, key) * rate / 100;
        } else if (tm > 0) {
          rowTaxSum += tm;
        }
      });
    }
    var hasTax = taxTotalRaw > 0 || hasRowTax;
    var finalTax = rowTaxSum > 0 ? Math.round(rowTaxSum * 100) / 100 : Math.round(taxTotalRaw * 100) / 100;
    return { hasTax: hasTax, taxTotal: finalTax, rates: Object.keys(rateSet) };
  }
  function calcSlotTotal(s) {
    var d = (s && s.action_draft) || {};
    var p = d.payload || {};
    var base = Core.slotTotal ? Core.slotTotal(s) : Math.max(0, Number(p.total_price || p.change_amount || d.amount || 0) || 0);
    var tax = slotTaxInfo(s);
    if (!tax.hasTax) { return base; }
    var dirty = !!(s && (s.dirty || Object.keys(s.edits || {}).length || Object.keys(s.itemEdits || {}).length
      || (s.itemAdds && s.itemAdds.length) || Object.keys(s.itemDeletes || {}).length));
    if (!dirty) {
      var explicitLast = Number(p.tax_last_money !== undefined ? p.tax_last_money : p.taxLastMoney) || 0;
      if (explicitLast > 0) { return Math.round(explicitLast * 100) / 100; }
      if (Number(p.total || 0) > base) { return Math.round(Number(p.total) * 100) / 100; }
    }
    return Math.round((base + tax.taxTotal) * 100) / 100;
  }
  function renderMetaBadges(s, amt) {
    var d = (s && s.action_draft) || {};
    var p = d.payload || {};
    var ed = (s && s.edits) || {};
    var badges = [];
    var operTime = String(ed.oper_time !== undefined ? ed.oper_time : (p.oper_time || p.bill_time || '')).trim();
    if (operTime) {
      badges.push(h('span', {class: 'ae-meta-badge is-date', text: '日期 ' + operTime.slice(0, 10)}));
    }
    var rawPay = ed.pay_amount !== undefined ? ed.pay_amount : p.pay_amount;
    if (rawPay !== null && rawPay !== undefined && String(rawPay).trim() !== '') {
      var payNum = Number(rawPay);
      if (isFinite(payNum) && amt > 0 && Math.abs(payNum - amt) > 0.005) {
        var sub = String(p.biz || p.sub_type || '').toLowerCase();
        var payLbl = (sub === 'sale_out' || sub === 'sale_order' || sub === 'retail_out' || sub === 'purchase_return') ? '实收' : '实付';
        var credit = Math.max(0, Math.round((amt - payNum) * 100) / 100);
        badges.push(h('span', {
          class: 'ae-meta-badge is-pay',
          text: payLbl + ' ¥' + fmtMoney(payNum) + (credit > 0 ? (' · 挂账 ¥' + fmtMoney(credit)) : '')
        }));
      }
    }
    var tax = slotTaxInfo(s);
    if (tax.hasTax) {
      var parts = ['含税'];
      if (tax.rates.length) { parts.push('税率 ' + tax.rates.join('/') + '%'); }
      if (tax.taxTotal > 0) { parts.push('税额 ¥' + fmtMoney(tax.taxTotal)); }
      badges.push(h('span', {class: 'ae-meta-badge is-tax', text: parts.join(' · ')}));
    }
    if (!badges.length) { return null; }
    return h('div', {class: 'ae-meta-row', 'aria-label': '单据关键属性'}, badges);
  }
  function shortTypeBadge(s) {
    var d = (s && s.action_draft) || {};
    var p = d.payload || {};
    var sub = String(p.biz || p.sub_type || p.bill_type || p.type || '').toLowerCase();
    if (TYPE_BADGE_MAP[sub]) { return TYPE_BADGE_MAP[sub]; }
    var title = String(d.title || '');
    if (/采购/.test(title)) { return '采购'; }
    if (/销售|零售/.test(title)) { return '销售'; }
    if (/收款/.test(title)) { return '收款'; }
    if (/付款|支出/.test(title)) { return '付款'; }
    if (/调拨/.test(title)) { return '调拨'; }
    if (/盘点/.test(title)) { return '盘点'; }
    if (s.kind === 'master.create') { return '建档'; }
    if (s.kind === 'master.update') { return '改档'; }
    if (s.kind === 'master.toggle') { return '启停'; }
    if (/\.audit/.test(s.kind)) { return '审核'; }
    if (/\.void/.test(s.kind)) { return '作废'; }
    if (/\.update/.test(s.kind)) { return '改单'; }
    return labelDomain(s.domain) || '草稿';
  }
  function shortSlotTitle(s) {
    var d = (s && s.action_draft) || {};
    var p = d.payload || {};
    var ed = s.edits || {};
    var party = ed.party || p.party || p.organ_name || '';
    if (party) { return String(party); }
    if (p.number) { return String(p.number); }
    var name = p.fields && (p.fields.name || p.fields.title);
    if (name) { return String(name); }
    return String(d.title || labelKind(s.kind));
  }
  function rowAmountOf(s, row, key) {
    var ed = (s.itemEdits && s.itemEdits[key]) || {};
    if (s.kind === 'finance.create' || s.kind === 'finance.update') {
      var a = ed.eachAmount !== undefined ? ed.eachAmount : (ed.amount !== undefined ? ed.amount : (row.eachAmount !== undefined ? row.eachAmount : row.amount));
      return Number(a) || 0;
    }
    var q = ed.qty !== undefined ? ed.qty : row.qty;
    var pr = ed.price !== undefined ? ed.price : row.price;
    var n = (parseFloat(q) || 0) * (parseFloat(pr) || 0);
    return isFinite(n) ? Math.round(n * 100) / 100 : 0;
  }
  var FIELD_LABELS = {
    biz: '单据类型', party: '往来单位', depot: '仓库', depot_id: '仓库', to_depot: '调入仓库',
    oper_time: '业务日期', bill_time: '单据日期', remark: '备注', pay_type: '付款方式',
    pay_amount: '实收/付金额', deposit: '订金', account: '结算账户', account_id: '结算账户',
    organ_id: '往来单位', hands_person_id: '经手人', discount_money: '优惠金额',
    link_number: '关联单号', link_apply: '关联请购', ftype: '财务类型',
    total_price: '合计金额', change_amount: '本次收付', reason: '操作原因',
    entity: '档案类型', fields: '档案字段', changes: '档案字段', enabled: '启用状态', number: '单据编号',
    id: '编号', name: '商品名称', qty: '数量', unit: '单位', price: '单价',
    tax_rate: '税率(%)', m_type: '行类型', sn_list: '序列号', batch_number: '批次号', actual_qty: '实盘数量',
    inOutItemId: '收支项目', accountId: '结算账户', billNumber: '关联单号', eachAmount: '金额',
    account_name: '收支项目/账户', amount: '金额'
  };
  var GATE_REASONS = {
    no_slot: '未找到草稿',
    obsolete: '目标单据已失效，请刷新或重新发起',
    needs_clarification: '请先补充上方缺失信息并点「应用修改」',
    no_token: '请先点「↻ 刷新」获取最新确认签发',
    conflict_unresolved: '请先选择并发冲突的处理方式',
    confirm_code_required: '高危操作需先输入确认码'
  };

  function labelKind(k) { return KIND_LABELS[k] || k || '操作草稿'; }
  function labelDomain(d) { return DOMAIN_LABELS[d] || d || ''; }
  function labelStatus(st) { return STATUS_LABELS[st] || st || '待确认'; }
  function labelField(f) { return FIELD_LABELS[f] || f; }
  function fmtVal(v) {
    if (v === null || v === undefined) { return ''; }
    if (typeof v === 'object') {
      try { return JSON.stringify(v, null, 2); } catch (_) { return String(v); }
    }
    return String(v);
  }
  function hasVal(v) {
    if (v === null || v === undefined) { return false; }
    if (typeof v === 'string') { return v.trim() !== ''; }
    if (typeof v === 'object') { return Object.keys(v).length > 0; }
    return true;
  }
  function fmtCandidate(c) {
    if (c === null || c === undefined) { return ''; }
    if (typeof c === 'string' || typeof c === 'number') { return String(c); }
    if (typeof c === 'object') {
      var parts = [c.label || c.name || c.title || c.number || ''];
      if (c.spec || c.standard) { parts.push(c.spec || c.standard); }
      if (c.depot) { parts.push(c.depot); }
      if (c.price !== undefined && c.price !== null) { parts.push('¥' + c.price); }
      var joined = parts.filter(Boolean).join(' · ');
      return joined || JSON.stringify(c);
    }
    return String(c);
  }

  function h(tag, attrs, children) {
    var el = document.createElement(tag);
    attrs = attrs || {};
    Object.keys(attrs).forEach(function (k) {
      var v = attrs[k];
      if (v === null || v === undefined || v === false) { return; }
      if (k === 'class') { el.className = v; }
      else if (k === 'text') { el.textContent = v; }
      else if (k === 'html') { el.innerHTML = v; }
      else if (k.indexOf('on') === 0 && typeof v === 'function') { el.addEventListener(k.slice(2), v); }
      else if (k === 'disabled' || k === 'hidden' || k === 'required') { if (v) { el.setAttribute(k, ''); } }
      else { el.setAttribute(k, String(v)); }
    });
    (children || []).forEach(function (c) {
      if (c === null || c === undefined) { return; }
      el.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    });
    return el;
  }

  function riskBadge(risk) {
    var r = String(risk || 'L1').toUpperCase();
    return h('span', {class: 'ae-risk ae-risk-' + r.toLowerCase(), text: RISK_TEXT[r] || r});
  }

  function mount(container, opts) {
    opts = opts || {};
    var store = Core.createStore(opts.slots || []);
    var expandedMore = {}; // 按槽位记录是否展开可选空字段
    var handlers = {
      onPatch: opts.onPatch || function () { return Promise.resolve({ok: false, message: '未接入 /api/v2/action/patch'}); },
      onRefresh: opts.onRefresh || function () { return Promise.resolve({ok: false, message: '未接入 /api/v2/action/refresh'}); },
      onCommit: opts.onCommit || function () { return Promise.resolve({ok: false, message: '未接入 /api/v2/action/commit'}); },
      onCommitBatch: opts.onCommitBatch || function (items) {
        if (typeof root.api === 'function') {
          return root.api('/api/v2/action/commit/batch', {method: 'POST', body: {items: items}});
        }
        return Promise.resolve({ok: false, message: '未接入 /api/v2/action/commit/batch'});
      }
    };
    var root_el = h('div', {class: 'ae-root', role: 'group', 'aria-label': '草稿编辑工作区'});
    container.innerHTML = '';
    container.appendChild(root_el);
    var live = h('div', {class: 'ae-live', role: 'status', 'aria-live': 'polite'});
    root_el.appendChild(live);
    var body = h('div', {class: 'ae-body'});
    root_el.appendChild(body);
    function say(msg) {
      live.textContent = msg || '';
      live.hidden = !msg;
    }
    live.hidden = true;
    var dlSeq = 0;
    var dlWrap = h('div', {hidden: true});
    root_el.appendChild(dlWrap);
    function ensureMasterLoaded() {
      if (root.MD && root.MD.loaded) return;
      if (typeof root.loadMaster === 'function' && !root.__aeMasterLoading) {
        root.__aeMasterLoading = root.loadMaster().then(function () { populateDatalists(); }).catch(function () {});
      }
    }
    function populateDatalists() {
      var md = root.MD || {};
      var pools = {
        party: [].concat(md.suppliers || [], md.customers || []),
        depot: md.depots || [],
        name: md.materials || [],
        account: md.accounts || []
      };
      dlWrap.innerHTML = '';
      Object.keys(pools).forEach(function (k) {
        var dl = document.createElement('datalist');
        dl.id = 'ae-dl-' + k + '-' + dlSeq;
        pools[k].slice(0, 80).forEach(function (item) {
          var nm = item && (item.name || item);
          if (!nm) return;
          var opt = document.createElement('option');
          opt.value = String(nm);
          dl.appendChild(opt);
        });
        dlWrap.appendChild(dl);
      });
    }
    dlSeq = Math.floor(Math.random() * 1e6);
    if (root.MD && root.MD.loaded) populateDatalists();
    else ensureMasterLoaded();
    function datalistForField(f) {
      if (f === 'party' || f === 'organ_id') return 'ae-dl-party-' + dlSeq;
      if (f === 'depot' || f === 'depot_id') return 'ae-dl-depot-' + dlSeq;
      if (f === 'name') return 'ae-dl-name-' + dlSeq;
      if (f === 'account_id' || f === 'accountId' || f === 'account_name') return 'ae-dl-account-' + dlSeq;
      return '';
    }
    function syncParentCommitted() {
      var slots = store.slots();
      var allDone = slots.length > 0 && slots.every(function (x) { return x.status === 'committed'; });
      var parentCard = root_el.closest('.agent-draft-card');
      if (parentCard) {
        if (allDone) {
          parentCard.dataset.committed = '1';
          parentCard.classList.add('is-committed');
        }
      }
    }
    function hasClar(s) {
      return !!(s && s.clarification && typeof s.clarification === 'object' && Object.keys(s.clarification).length > 0);
    }
    function slotDisplayStatus(s) {
      if (s.status === 'committed') return 'committed';
      if (hasClar(s) || s.status === 'clarifying') return 'clarifying';
      if (s.error || s.obsolete) return 'failed';
      return s.status || 'draft';
    }
    function isDirtySlot(s) {
      return !!(s.dirty || Object.keys(s.edits || {}).length || Object.keys(s.itemEdits || {}).length
        || (s.itemAdds && s.itemAdds.length) || Object.keys(s.itemDeletes || {}).length);
    }

    var actionsEl = null;
    var deckTotalEl = null;
    var slotTotalEl = null;
    var slotSummaryEl = null;
    var slotStripEl = null;
    var activeItemsBody = null;
    var batchBusy = false;
    var sealPendingSlot = -1;
    function syncSummaryTotal(el, amt) {
      if (!el) { return; }
      var curTxt = el.textContent || '';
      var updated = curTxt.replace(/合计\s*[-+]?[\d,]+(?:\.\d+)?\s*元/, '合计 ' + fmtMoney(amt) + ' 元');
      if (updated !== curTxt) { el.textContent = updated; }
    }
    function refreshTotals() {
      var slots = store.slots();
      var grand = 0;
      slots.forEach(function (sl, idx) {
        var amt = calcSlotTotal(sl);
        grand += amt;
        if (slotStripEl) {
          var pillAmt = slotStripEl.querySelector('[data-pill-amt="' + idx + '"]');
          if (pillAmt) {
            pillAmt.textContent = amt > 0 ? ('¥' + fmtMoney(amt)) : '—';
          }
        }
        if (sl === store.slot()) {
          if (slotTotalEl) {
            slotTotalEl.textContent = amt > 0 ? ('¥' + fmtMoney(amt)) : '¥0.00';
            slotTotalEl.hidden = amt <= 0 && sl.kind.indexOf('master.') === 0;
          }
          syncSummaryTotal(slotSummaryEl, amt);
        }
      });
      if (deckTotalEl) {
        deckTotalEl.textContent = '¥' + fmtMoney(grand);
        deckTotalEl.parentElement.hidden = grand <= 0 && slots.every(function (x) { return x.kind.indexOf('master.') === 0; });
      }
      if (activeItemsBody) {
        var cur = store.slot();
        if (cur) {
          var rows = ((cur.action_draft || {}).payload && ((cur.action_draft.payload.items) || (cur.action_draft.payload.rows))) || [];
          rows.forEach(function (row, idx) {
            var id = row.id !== undefined ? row.id : idx;
            var key = String(id);
            var cell = activeItemsBody.querySelector('[data-row-sub="' + key + '"]');
            if (cell) {
              var sub = rowAmountOf(cur, row, key);
              cell.textContent = sub > 0 ? ('¥' + fmtMoney(sub)) : '—';
            }
          });
          (cur.itemAdds || []).forEach(function (row, addIdx) {
            var cell = activeItemsBody.querySelector('[data-add-sub="' + addIdx + '"]');
            if (cell) {
              var q = parseFloat(row.qty) || 0;
              var pr = parseFloat(row.price) || 0;
              var sub = (cur.kind === 'finance.create' || cur.kind === 'finance.update')
                ? (parseFloat(row.eachAmount !== undefined ? row.eachAmount : row.amount) || 0)
                : Math.round(q * pr * 100) / 100;
              cell.textContent = sub > 0 ? ('¥' + fmtMoney(sub)) : '—';
            }
          });
        }
      }
    }
    function refreshActions() {
      var s = store.slot();
      if (!s || !actionsEl) { return; }
      refreshTotals();
      // 关键修复：绝不整体替换 actionsEl（会销毁正在输入的 .ae-confirm-code 并丢失焦点）
      var dirty = isDirtySlot(s);
      var gate = store.canCommit(s.slot_index);
      var blockedByDirty = dirty && gate.ok;
      var hint = blockedByDirty ? '修改未核验，请先点「应用修改」' : (gate.ok ? '' : (GATE_REASONS[gate.reason] || ('不可提交：' + gate.reason)));
      var commitBtn = actionsEl.querySelector('.ae-commit-btn');
      if (commitBtn) {
        commitBtn.disabled = !gate.ok || blockedByDirty;
        commitBtn.title = hint;
      }
      var hintEl = actionsEl.querySelector('.ae-gate-hint');
      if (hint) {
        if (!hintEl) {
          hintEl = h('span', {class: 'ae-gate-hint', text: hint});
          actionsEl.appendChild(hintEl);
        } else {
          hintEl.textContent = hint;
        }
      } else if (hintEl) {
        hintEl.remove();
      }
      var applyBtn = actionsEl.querySelector('.ae-apply-btn');
      if ((dirty || hasClar(s)) && !applyBtn && s.status !== 'committed') {
        applyBtn = h('button', {
          class: 'ae-btn ae-btn-primary ae-apply-btn', type: 'button',
          'aria-label': '应用修改并重新签发',
          onclick: function () { doPatch(s.slot_index); }
        }, ['✓ 应用修改']);
        actionsEl.insertBefore(applyBtn, commitBtn || actionsEl.firstChild);
      } else if (!(dirty || hasClar(s)) && applyBtn) {
        applyBtn.remove();
      }
      var codeInput = actionsEl.querySelector('.ae-confirm-code');
      if (codeInput && document.activeElement !== codeInput && codeInput.value !== (s.confirm_code || '')) {
        codeInput.value = s.confirm_code || '';
      }
    }

    function renderBatchBar(slots) {
      var doneCnt = slots.filter(function (x) { return x.status === 'committed'; }).length;
      var clarCnt = slots.filter(function (x) { return x.status !== 'committed' && (hasClar(x) || x.status === 'clarifying'); }).length;
      var failCnt = slots.filter(function (x) { return x.status !== 'committed' && (x.error || x.obsolete); }).length;
      var pendingCnt = slots.length - doneCnt;
      var readySlots = slots.filter(function (x) { return x.status !== 'committed' && !isDirtySlot(x) && store.canCommit(x.slot_index).ok; });
      var grand = slots.reduce(function (acc, x) { return acc + calcSlotTotal(x); }, 0);
      var showGrand = grand > 0 || slots.some(function (x) { return x.kind.indexOf('master.') !== 0; });
      var pct = slots.length ? Math.round((doneCnt / slots.length) * 100) : 0;

      var bar = h('div', {class: 'ae-batch-bar ae-deck-head' + (doneCnt === slots.length ? ' is-all-done' : ''), role: 'region', 'aria-label': '多草稿总览'});
      var left = h('div', {class: 'ae-deck-info'}, [
        h('div', {class: 'ae-deck-title-row'}, [
          h('strong', {class: 'ae-deck-title', text: doneCnt === slots.length ? ('已全部写入 · 共 ' + slots.length + ' 张') : ('待确认草稿 · 共 ' + slots.length + ' 张')}),
          h('span', {class: 'ae-batch-counts'}, [
            doneCnt ? h('span', {class: 'ae-batch-pill is-done', text: '已写入 ' + doneCnt}) : null,
            clarCnt ? h('span', {class: 'ae-batch-pill is-warn', text: '需补充 ' + clarCnt}) : null,
            failCnt ? h('span', {class: 'ae-batch-pill is-fail', text: '失败 ' + failCnt}) : null
          ])
        ]),
        h('div', {class: 'ae-deck-progress', 'aria-hidden': 'true'}, [
          h('span', {class: 'ae-deck-progress-fill', style: 'width:' + pct + '%'})
        ])
      ]);
      bar.appendChild(left);

      var right = h('div', {class: 'ae-deck-right'});
      var totalWrap = h('div', {class: 'ae-deck-total-wrap', hidden: !showGrand}, [
        h('span', {class: 'ae-deck-total-lbl', text: '合计金额'}),
        (deckTotalEl = h('strong', {class: 'ae-deck-total', text: '¥' + fmtMoney(grand)}))
      ]);
      right.appendChild(totalWrap);

      if (pendingCnt >= 2 || (pendingCnt > 0 && readySlots.length >= 2)) {
        right.appendChild(h('button', {
          class: 'ae-btn ae-deck-cta', type: 'button',
          disabled: batchBusy || !readySlots.length,
          title: readySlots.length ? '一次性写入所有就绪草稿' : '尚无可直接提交的草稿（请先补全/核验/填写确认码）',
          onclick: function () { doCommitBatch(); }
        }, [batchBusy ? ('写入中（' + doneCnt + '/' + slots.length + '）…') : ('一键全部确认写入' + (readySlots.length ? '（' + readySlots.length + '）' : ''))]));
      } else if (doneCnt === slots.length) {
        right.appendChild(h('span', {class: 'ae-seal-badge is-mini', text: '✓ 全部已写入'}));
      } else if (readySlots.length === 1) {
        right.appendChild(h('button', {
          class: 'ae-btn ae-deck-cta', type: 'button',
          disabled: batchBusy,
          onclick: function () { doCommitBatch(); }
        }, [batchBusy ? '写入中…' : '确认剩余 1 张']));
      }
      bar.appendChild(right);
      return bar;
    }

    function render() {
      body.innerHTML = '';
      deckTotalEl = null;
      slotTotalEl = null;
      slotSummaryEl = null;
      slotStripEl = null;
      activeItemsBody = null;
      var slots = store.slots();
      if (!slots.length) {
        body.appendChild(h('p', {class: 'ae-empty', text: '当前没有待编辑的草稿。'}));
        return;
      }
      if (slots.length > 1) {
        body.appendChild(renderBatchBar(slots));
        slotStripEl = renderTabs(slots);
        body.appendChild(slotStripEl);
      }
      var s = store.slot();
      if (!s) { return; }
      var slotEl = renderSlot(s);
      body.appendChild(slotEl);
      if (sealPendingSlot === s.slot_index && s.status === 'committed') {
        sealPendingSlot = -1;
        var seal = slotEl.querySelector('.ae-seal-badge');
        if (seal && root.V8Motion && !root.V8Motion.reduced) {
          root.V8Motion.springTo(seal, {from: 0.72, to: 1, duration: 480});
        }
      }
      syncParentCommitted();
    }

    function renderTabs(slots) {
      var nav = h('div', {class: 'ae-tabs ae-slot-strip', role: 'tablist', 'aria-label': '多草稿槽位'});
      slots.forEach(function (s, i) {
        var on = i === store.state.activeSlot;
        var kindTxt = shortTypeBadge(s);
        var titleTxt = shortSlotTitle(s);
        var amt = calcSlotTotal(s);
        var stKey = slotDisplayStatus(s);
        nav.appendChild(h('button', {
          class: 'ae-tab ae-slot-pill' + (on ? ' is-on' : '') + ' is-' + stKey, type: 'button', role: 'tab',
          'aria-selected': on ? 'true' : 'false',
          'aria-label': '草稿 ' + (typeof s.slot_index === 'number' ? s.slot_index + 1 : i + 1) + '：' + kindTxt + ' ' + titleTxt + '（' + labelStatus(stKey) + '）',
          onclick: function () { store.selectSlot(i); render(); }
        }, [
          h('span', {class: 'ae-pill-dot', 'aria-hidden': 'true'}),
          h('span', {class: 'ae-pill-type', text: kindTxt}),
          h('span', {class: 'ae-pill-title', text: titleTxt}),
          h('span', {class: 'ae-pill-amt', 'data-pill-amt': String(i), text: amt > 0 ? ('¥' + fmtMoney(amt)) : (stKey === 'committed' ? '完成' : '—')}),
          h('span', {class: 'ae-tab-status', text: labelStatus(stKey)})
        ]));
      });
      return nav;
    }

    function renderSlot(s) {
      var d = s.action_draft || {};
      var risk = Core.riskOf(d);
      var stKey = slotDisplayStatus(s);
      var amt = calcSlotTotal(s);
      var wrap = h('section', {
        class: 'ae-slot ae-slot-' + risk.toLowerCase() + (s.status === 'committed' ? ' is-committed' : ''),
        'data-committed': s.status === 'committed' ? '1' : '0',
        'aria-label': '草稿 ' + (s.slot_index + 1)
      });
      var titleText = d.title || labelKind(s.kind);
      slotTotalEl = h('span', {
        class: 'ae-slot-amount',
        text: amt > 0 ? ('¥' + fmtMoney(amt)) : '¥0.00',
        hidden: amt <= 0 && s.kind.indexOf('master.') === 0
      });
      wrap.appendChild(h('header', {class: 'ae-head'}, [
        h('div', {class: 'ae-head-main'}, [
          h('span', {class: 'ae-type-chip', text: shortTypeBadge(s)}),
          h('strong', {class: 'ae-title', text: titleText}),
          s.domain ? h('span', {class: 'ae-domain', text: labelDomain(s.domain)}) : null
        ]),
        h('div', {class: 'ae-head-badges'}, [
          slotTotalEl,
          riskBadge(risk),
          h('span', {class: 'ae-status ae-status-' + stKey, text: labelStatus(stKey)})
        ])
      ]));
      var metaRow = renderMetaBadges(s, amt);
      if (metaRow) { wrap.appendChild(metaRow); }
      if (d.summary && d.summary !== titleText) {
        slotSummaryEl = h('p', {class: 'ae-summary', text: d.summary});
        syncSummaryTotal(slotSummaryEl, amt);
        wrap.appendChild(slotSummaryEl);
      }
      if (s.obsolete) {
        wrap.appendChild(h('p', {class: 'ae-obsolete', role: 'alert', text: s.error || '目标已失效'}));
      }
      if (hasClar(s)) { wrap.appendChild(renderClarification(s)); }
      else { wrap.appendChild(renderFields(s)); }
      if (d.reverse_hint) {
        wrap.appendChild(h('p', {class: 'ae-reverse-hint', text: '回退说明：' + d.reverse_hint}));
      }
      if (s.conflicts && s.conflicts.length) { wrap.appendChild(renderConflicts(s)); }
      if (s.error && !s.obsolete) { wrap.appendChild(h('p', {class: 'ae-error', role: 'alert', text: s.error})); }
      if (s.partial_failures && s.partial_failures.length) { wrap.appendChild(renderRetry(s)); }
      actionsEl = renderActions(s);
      wrap.appendChild(actionsEl);
      return wrap;
    }

    function buildFieldEl(s, f, payload, d, locked) {
      var rawVal = (s.edits && Object.prototype.hasOwnProperty.call(s.edits, f)) ? s.edits[f]
        : (payload[f] !== undefined ? payload[f] : '');
      var prov = (d.field_provenance || {})[f];
      var isObj = rawVal !== null && typeof rawVal === 'object';
      var input;
      if (f === 'enabled') {
        var boolVal = rawVal === true || rawVal === 'true' || rawVal === 1;
        input = h('input', {
          class: 'ae-input', type: 'checkbox', 'aria-label': '字段 ' + labelField(f),
          'data-field': f, disabled: locked,
          onchange: function (e) { store.setField(s.slot_index, f, !!e.target.checked); }
        });
        input.checked = boolVal;
      } else if (isObj || f === 'changes' || f === 'fields') {
        input = h('textarea', {
          class: 'ae-input ae-textarea', rows: 3, 'aria-label': '字段 ' + labelField(f),
          'data-field': f, disabled: locked,
          oninput: function (e) {
            var txt = e.target.value;
            try { store.setField(s.slot_index, f, JSON.parse(txt)); }
            catch (_) { /* JSON 尚未完整：不把字符串写进结构化字段 */ }
          }
        });
        input.value = fmtVal(rawVal);
      } else if (f === 'biz') {
        var bizOpts = [
          ['purchase_in', '采购入库 (purchase_in)'],
          ['purchase_order', '采购订单 (purchase_order)'],
          ['purchase_apply', '请购单 (purchase_apply)'],
          ['purchase_return', '采购退货 (purchase_return)'],
          ['sale_out', '销售出库 (sale_out)'],
          ['sale_order', '销售订单 (sale_order)'],
          ['sale_return', '销售退货 (sale_return)'],
          ['retail_out', '零售出库 (retail_out)'],
          ['retail_back', '零售退货 (retail_back)'],
          ['other_in', '其他入库 (other_in)'],
          ['other_out', '其他出库 (other_out)'],
          ['allocation_out', '调拨出库 (allocation_out)'],
          ['assemble', '组装单 (assemble)'],
          ['disassemble', '拆卸单 (disassemble)'],
          ['stocktake', '盘点录入 (stocktake)']
        ];
        var curBiz = fmtVal(rawVal);
        if (curBiz && !bizOpts.some(function (o) { return o[0] === curBiz; })) {
          bizOpts.unshift([curBiz, curBiz]);
        }
        input = h('select', {
          class: 'ae-input', 'aria-label': '字段 ' + labelField(f),
          'data-field': f, disabled: locked,
          onchange: function (e) { store.setField(s.slot_index, f, e.target.value); }
        }, bizOpts.map(function (o) {
          var opt = h('option', {value: o[0], text: o[1]});
          if (o[0] === curBiz) opt.selected = true;
          return opt;
        }));
      } else {
        var dlId = datalistForField(f);
        input = h('input', {
          class: 'ae-input', type: 'text', value: fmtVal(rawVal),
          placeholder: '点击填写' + labelField(f),
          list: dlId || null,
          'aria-label': '字段 ' + labelField(f), 'data-field': f, disabled: locked,
          oninput: function (e) { store.setField(s.slot_index, f, e.target.value); }
        });
      }
      return h('label', {class: 'ae-field' + ((isObj || f === 'changes' || f === 'fields') ? ' ae-field-wide' : '')}, [
        h('span', {class: 'ae-field-label'}, [
          h('span', {class: 'ae-field-name', text: labelField(f)}),
          prov ? h('span', {class: 'ae-prov', title: '字段来源', text: String(prov)}) : null
        ]),
        input
      ]);
    }

    function renderFields(s) {
      var d = s.action_draft || {};
      var box = h('div', {class: 'ae-fields-wrap'});
      var fields = Core.editableFields(d);
      var payload = d.payload || {};
      var locked = s.status === 'committed';

      // 先展示变更对比（改单/审核类最核心），再展示核心已填字段，空可选字段默认折叠保持清爽
      if (d.diff && d.diff.length) { box.appendChild(renderDiff(d.diff)); }

      var primary = [];
      var optional = [];
      fields.forEach(function (f) {
        var edited = s.edits && Object.prototype.hasOwnProperty.call(s.edits, f);
        if (edited || hasVal(payload[f]) || f === 'party' || f === 'reason' || f === 'changes') {
          primary.push(f);
        } else {
          optional.push(f);
        }
      });
      if (!primary.length && optional.length) {
        primary = optional.slice(0, 2);
        optional = optional.slice(2);
      }

      if (primary.length) {
        var grid = h('div', {class: 'ae-fields'});
        primary.forEach(function (f) { grid.appendChild(buildFieldEl(s, f, payload, d, locked)); });
        box.appendChild(grid);
      } else if (!fields.length && !(d.diff && d.diff.length)) {
        box.appendChild(h('p', {class: 'ae-note', text: '该草稿无可编辑字段（只读预览）。'}));
      }

      if (optional.length && !locked) {
        var isOpen = !!expandedMore[s.slot_index];
        var toggle = h('button', {
          class: 'ae-more-toggle', type: 'button', 'aria-expanded': isOpen ? 'true' : 'false',
          onclick: function () { expandedMore[s.slot_index] = !isOpen; render(); }
        }, [isOpen ? '收起可选字段 ▴' : ('展开更多可选字段（' + optional.length + ' 项）▾')]);
        box.appendChild(toggle);
        if (isOpen) {
          var optGrid = h('div', {class: 'ae-fields ae-fields-opt'});
          optional.forEach(function (f) { optGrid.appendChild(buildFieldEl(s, f, payload, d, locked)); });
          box.appendChild(optGrid);
        }
      }

      var spec = Core.kindSpec(s.kind);
      if (spec.items && spec.items.length) { box.appendChild(renderItems(s, spec, locked)); }
      if (d.warnings && d.warnings.length) {
        box.appendChild(h('div', {class: 'ae-warn-chips', 'aria-label': '风险提示'},
          d.warnings.map(function (w) { return h('span', {class: 'ae-warn-chip', text: '⚠ ' + String(w)}); })));
      }
      if (d.dedupe_hits && d.dedupe_hits.length) {
        box.appendChild(h('p', {class: 'ae-dedupe', role: 'alert',
          text: '疑似重复草稿：' + d.dedupe_hits.map(function (x) { return x.number || x.summary || '?'; }).join('、')}));
      }
      return box;
    }

    function renderItems(s, spec, locked) {
      var d = s.action_draft || {};
      var p = d.payload || {};
      var rows = (p && (p.items || p.rows)) || [];
      var adds = s.itemAdds || [];
      var bizSub = String(p.biz || p.sub_type || '').toLowerCase();
      var extCols = { tax_rate: true, m_type: true, sn_list: true, batch_number: true, actual_qty: true };
      var visibleCols = (spec.items || []).filter(function (f) {
        if (!extCols[f]) return true;
        if (f === 'actual_qty' && bizSub === 'stocktake') return true;
        if (f === 'm_type' && (bizSub === 'assemble' || bizSub === 'disassemble')) return true;
        var hasInRows = rows.some(function (r) {
          var v = r && r[f];
          return v !== undefined && v !== null && String(v).trim() !== '' && !(f === 'tax_rate' && Number(v) === 0);
        });
        var hasInAdds = adds.some(function (r) {
          var v = r && r[f];
          return v !== undefined && v !== null && String(v).trim() !== '';
        });
        return hasInRows || hasInAdds;
      });
      var hasSub = visibleCols.indexOf('qty') >= 0 && visibleCols.indexOf('price') >= 0;
      var tbl = h('table', {class: 'ae-items', 'aria-label': '行明细'});
      var headCells = [h('th', {class: 'ae-col-no', text: '#'})]
        .concat(visibleCols.map(function (f) { return h('th', {class: 'ae-col-' + f, text: labelField(f)}); }));
      if (hasSub) { headCells.push(h('th', {class: 'ae-th-num ae-col-sub', text: '小计'})); }
      headCells.push(h('th', {class: 'ae-col-act', text: ''}));
      tbl.appendChild(h('thead', {}, [h('tr', {}, headCells)]));
      var tb = h('tbody');
      activeItemsBody = tb;
      rows.forEach(function (row, idx) {
        var id = row.id !== undefined ? row.id : idx;
        var key = String(id);
        var deleted = !!(s.itemDeletes && s.itemDeletes[key]);
        var tr = h('tr', {'data-item-id': key, class: deleted ? 'is-deleted' : ''});
        tr.appendChild(h('td', {class: 'ae-row-no ae-col-no', text: String(idx + 1)}));
        visibleCols.forEach(function (f) {
          var cur = (s.itemEdits[key] || {})[f];
          var val = cur !== undefined ? cur : (row[f] !== undefined ? row[f] : '');
          var isNum = f === 'qty' || f === 'price' || f === 'amount' || f === 'eachAmount' || f === 'actual_qty' || f === 'tax_rate';
          var dlId = datalistForField(f);
          tr.appendChild(h('td', {class: 'ae-col-' + f}, [h('input', {
            class: 'ae-input' + (isNum ? ' ae-input-num' : ''), type: 'text', value: fmtVal(val),
            list: dlId || null,
            'aria-label': '行 ' + (idx + 1) + ' ' + labelField(f), disabled: locked || deleted,
            oninput: function (e) { store.setItemField(s.slot_index, id, f, e.target.value); }
          })]));
        });
        if (hasSub) {
          var sub = deleted ? 0 : rowAmountOf(s, row, key);
          tr.appendChild(h('td', {class: 'ae-row-sub ae-col-sub', 'data-row-sub': key, text: sub > 0 ? ('¥' + fmtMoney(sub)) : '—'}));
        }
        tr.appendChild(h('td', {class: 'ae-col-act'}, [deleted ? h('span', {class: 'ae-del-tag', text: '待删'}) : h('button', {
          class: 'ae-btn ae-btn-ghost ae-btn-xs', type: 'button', disabled: locked, 'aria-label': '删除行 ' + (idx + 1),
          onclick: function () { store.deleteItem(s.slot_index, id); render(); }
        }, ['删'])]));
        tb.appendChild(tr);
      });
      adds.forEach(function (row, addIdx) {
        var tr = h('tr', {class: 'is-added', 'data-add-idx': String(addIdx)});
        tr.appendChild(h('td', {class: 'ae-row-no ae-col-no', text: '+' + (addIdx + 1)}));
        visibleCols.forEach(function (f) {
          var isNum = f === 'qty' || f === 'price' || f === 'amount' || f === 'eachAmount' || f === 'actual_qty' || f === 'tax_rate';
          tr.appendChild(h('td', {class: 'ae-col-' + f}, [h('input', {
            class: 'ae-input' + (isNum ? ' ae-input-num' : ''), type: 'text', value: fmtVal(row[f]),
            'aria-label': '新增行 ' + (addIdx + 1) + ' ' + labelField(f), disabled: locked,
            oninput: function (e) { row[f] = e.target.value; s.dirty = true; refreshActions(); }
          })]));
        });
        if (hasSub) {
          var aSub = Math.round((parseFloat(row.qty) || 0) * (parseFloat(row.price) || 0) * 100) / 100;
          tr.appendChild(h('td', {class: 'ae-row-sub ae-col-sub', 'data-add-sub': String(addIdx), text: aSub > 0 ? ('¥' + fmtMoney(aSub)) : '—'}));
        }
        tr.appendChild(h('td', {class: 'ae-col-act'}, [h('button', {
          class: 'ae-btn ae-btn-ghost ae-btn-xs', type: 'button', disabled: locked, 'aria-label': '移除新增行 ' + (addIdx + 1),
          onclick: function () { s.itemAdds.splice(addIdx, 1); render(); }
        }, ['×'])]));
        tb.appendChild(tr);
      });
      tbl.appendChild(tb);
      var addBtn = h('button', {
        class: 'ae-btn ae-btn-ghost ae-btn-sm', type: 'button', disabled: locked, 'aria-label': '新增一行',
        onclick: function () {
          var row = {};
          spec.items.forEach(function (f) { row[f] = ''; });
          store.addItem(s.slot_index, row);
          render();
        }
      }, ['＋ 新增一行']);
      return h('div', {class: 'ae-items-section'}, [
        h('div', {class: 'ae-items-wrap'}, [tbl]),
        locked ? null : addBtn
      ]);
    }

    function renderDiff(diff) {
      return h('div', {class: 'ae-diff-wrap'}, [
        h('table', {class: 'ae-diff', 'aria-label': '变更预览'}, [
          h('thead', {}, [h('tr', {}, [h('th', {text: '变更项'}), h('th', {text: '原值'}), h('th', {text: '变更为'})])]),
          h('tbody', {}, diff.map(function (d) {
            return h('tr', {}, [h('td', {text: labelField(String(d.field || ''))}),
              h('td', {text: fmtVal(d.before)}),
              h('td', {text: fmtVal(d.after)})]);
          }))
        ])
      ]);
    }

    function renderClarification(s) {
      var c = s.clarification || {};
      var box = h('div', {class: 'ae-clarify', role: 'group', 'aria-label': '需要补充信息'});
      box.appendChild(h('p', {class: 'ae-question', text: c.question || '需要补充信息后才能生成草稿'}));
      (c.missing_fields || []).forEach(function (item) {
        var f = (item && typeof item === 'object') ? (item.field || item.name || '') : String(item || '');
        var lbl = (item && typeof item === 'object' && item.label) ? item.label : labelField(f);
        if (!f) { return; }
        box.appendChild(h('label', {class: 'ae-field'}, [
          h('span', {class: 'ae-field-name', text: lbl}),
          h('input', {
            class: 'ae-input', type: 'text', 'aria-label': '补充 ' + lbl,
            placeholder: '填写' + lbl,
            value: fmtVal((s.answers || {})[f]),
            oninput: function (e) { store.answerClarification(s.slot_index, f, e.target.value); }
          })
        ]));
      });
      if ((c.candidates || []).length) {
        var cands = h('div', {class: 'ae-candidates', role: 'radiogroup', 'aria-label': '候选'});
        c.candidates.forEach(function (cand, i) {
          cands.appendChild(h('button', {
            class: 'ae-btn ae-btn-chip', type: 'button', role: 'radio', 'aria-label': '选择候选 ' + (i + 1),
            onclick: function () { store.chooseCandidate(s.slot_index, i); say('已选择候选 ' + (i + 1)); render(); }
          }, [fmtCandidate(cand)]));
        });
        box.appendChild(cands);
      }
      if ((c.suggestions || []).length) {
        var chips = h('div', {class: 'ae-suggestions', 'aria-label': '历史参考建议（需手动采纳）'});
        c.suggestions.forEach(function (sg, i) {
          var fn = sg.field || sg.name || '';
          chips.appendChild(h('button', {
            class: 'ae-btn ae-btn-chip', type: 'button',
            'aria-label': '采纳建议 ' + labelField(fn || String(i)),
            onclick: function () { store.adoptSuggestion(s.slot_index, i); say('已采纳建议'); render(); }
          }, ['采纳：' + labelField(fn) + ' = ' + fmtVal(sg.value !== undefined ? sg.value : sg.suggested)]));
        });
        box.appendChild(chips);
      }
      return box;
    }

    function renderConflicts(s) {
      var box = h('div', {class: 'ae-conflicts', role: 'alert', 'aria-label': '并发冲突'});
      box.appendChild(h('p', {class: 'ae-conflict-title', text: '他人已修改同一字段/同一行，请逐项选择：'}));
      s.conflicts.forEach(function (c, i) {
        box.appendChild(h('div', {class: 'ae-conflict'}, [
          h('span', {class: 'ae-conflict-target', text: c.target + ' · ' + labelField(c.field)}),
          h('span', {class: 'ae-conflict-base', text: '原值：' + fmtVal(c.base)}),
          h('span', {class: 'ae-conflict-live', text: '他人：' + fmtVal(c.live_by_other)}),
          h('span', {class: 'ae-conflict-mine', text: '我的：' + fmtVal(c.yours)}),
          h('button', {class: 'ae-btn', type: 'button', 'aria-label': '保留我的 ' + labelField(c.field),
            onclick: function () { store.resolveConflict(s.slot_index, i, 'mine'); render(); }}, ['保留我的']),
          h('button', {class: 'ae-btn', type: 'button', 'aria-label': '采纳最新 ' + labelField(c.field),
            onclick: function () { store.resolveConflict(s.slot_index, i, 'theirs'); render(); }}, ['采纳最新'])
        ]));
      });
      return box;
    }

    function renderRetry(s) {
      return h('div', {class: 'ae-retry', role: 'group', 'aria-label': '局部失败重试'}, [
        h('span', {text: '该草稿有 ' + s.partial_failures.length + ' 次失败，可单独重试'}),
        h('button', {class: 'ae-btn', type: 'button', 'aria-label': '重试该草稿',
          onclick: function () { store.retrySlot(s.slot_index); doRefresh(s.slot_index); }}, ['重试'])
      ]);
    }

    function renderActions(s) {
      var bar = h('div', {class: 'ae-actions'});
      if (s.status === 'committed') {
        var resNo = s.result && (s.result.number || s.result.bill_no);
        bar.appendChild(h('span', {class: 'ae-seal-badge', text: '✓ 已写入' + (resNo ? ' · 单号 ' + resNo : '')}));
        return bar;
      }
      var dirty = isDirtySlot(s);
      var gate = store.canCommit(s.slot_index);
      var blockedByDirty = dirty && gate.ok;
      var hint = blockedByDirty ? '修改未核验，请先点「应用修改」' : (gate.ok ? '' : (GATE_REASONS[gate.reason] || ('不可提交：' + gate.reason)));
      var needCode = Core.needsConfirmCode(s);
      if (needCode) {
        var expectCode = (s.action_draft || {}).confirm_code;
        bar.appendChild(h('input', {
          class: 'ae-input ae-confirm-code', type: 'text', 'aria-label': '高危操作确认码',
          placeholder: expectCode ? ('输入 ' + expectCode + ' 确认') : '输入确认码',
          value: s.confirm_code || '',
          oninput: function (e) { store.setConfirmCode(s.slot_index, e.target.value); }
        }));
      }
      // 主按钮放在最顺手位置：未改时直接一键「确认写入」，改过时高亮「应用修改」
      if (dirty || hasClar(s)) {
        bar.appendChild(h('button', {
          class: 'ae-btn ae-btn-primary ae-apply-btn', type: 'button',
          'aria-label': '应用修改并重新签发',
          onclick: function () { doPatch(s.slot_index); }
        }, ['✓ 应用修改']));
      }
      bar.appendChild(h('button', {
        class: 'ae-btn ae-btn-danger ae-commit-btn', type: 'button', disabled: !gate.ok || blockedByDirty,
        'aria-label': '确认执行写入', title: hint,
        onclick: function () { doCommit(s.slot_index); }
      }, ['确认写入']));
      bar.appendChild(h('button', {
        class: 'ae-btn ae-btn-ghost ae-btn-sm', type: 'button', 'aria-label': '刷新并检查并发冲突',
        title: '刷新最新单据状态并重新签发确认令牌',
        onclick: function () { doRefresh(s.slot_index); }
      }, ['↻ 刷新']));
      if (hint) {
        bar.appendChild(h('span', {class: 'ae-gate-hint', text: hint}));
      }
      return bar;
    }

    function doPatch(i) {
      var req = store.buildPatchRequest(i);
      if (!req) { return; }
      say('正在应用修改并重新核验…');
      Promise.resolve(handlers.onPatch(req)).then(function (resp) {
        var r = store.applyPatchResponse(i, req.patchSeq, resp);
        say(r.status === 'patched' ? '✓ 修改已核验，可点击「确认写入」' : (r.reason === 'stale' ? '' : (r.error || r.status)));
        render();
      }).catch(function (e) { store.markFailed(i, e && e.message); render(); });
    }

    function doRefresh(i) {
      var req = store.buildRefreshRequest(i);
      if (!req) { return; }
      say('正在同步 ERP 最新状态…');
      Promise.resolve(handlers.onRefresh(req)).then(function (resp) {
        var r = store.applyRefreshResponse(i, req.patchSeq, resp);
        say(r.status === Core.MERGE_AUTO ? '他人改动不冲突，已自动合并' :
          (r.status === Core.MERGE_CONFLICT ? '存在同行冲突，请选择保留方案' :
            (r.status === Core.MERGE_OBSOLETE ? '目标已失效' :
              (r.status === Core.MERGE_CLEAN ? '✓ 已同步并签发最新令牌' : (r.error || r.status)))));
        render();
      }).catch(function (e) { store.markFailed(i, e && e.message); render(); });
    }

    function doCommit(i) {
      var gate = store.canCommit(i);
      if (!gate.ok) { say(GATE_REASONS[gate.reason] || ('不可提交：' + gate.reason)); return; }
      var req = store.buildCommitRequest(i);
      say('正在写入 ERP…');
      Promise.resolve(handlers.onCommit(req)).then(function (resp) {
        if (resp && resp.ok) { sealPendingSlot = i; store.markCommitted(i, resp); say(''); }
        else { store.markFailed(i, (resp && resp.message) || '提交失败'); say('提交失败，可刷新后重试'); }
        render();
      }).catch(function (e) { store.markFailed(i, e && e.message); render(); });
    }

    function doCommitBatch() {
      if (batchBusy) return;
      var slots = store.slots();
      var ready = [];
      slots.forEach(function (s, idx) {
        if (s.status === 'committed' || isDirtySlot(s)) return;
        if (store.canCommit(idx).ok) {
          ready.push({
            slot_index: s.slot_index,
            action_draft: JSON.parse(JSON.stringify(s.action_draft || {})),
            confirm_token: s.confirm_token,
            confirm_code: s.confirm_code || ''
          });
        }
      });
      if (!ready.length) { say('暂无可批量提交的就绪草稿'); return; }
      batchBusy = true;
      say('正在批量写入 ' + ready.length + ' 张草稿…');
      render();
      Promise.resolve(handlers.onCommitBatch(ready)).then(function (resp) {
        var results = (resp && Array.isArray(resp.results)) ? resp.results : [];
        var okN = 0, failN = 0;
        results.forEach(function (r) {
          var idx = store.slots().findIndex(function (x) { return x.slot_index === r.slot_index; });
          if (idx < 0) return;
          if (r.ok) {
            okN++;
            sealPendingSlot = store.slots()[idx].slot_index;
            store.markCommitted(idx, {number: r.bill_no || '', bill_no: r.bill_no || '', message: r.message || ''});
          } else {
            failN++;
            store.markFailed(idx, r.error || r.message || '写入失败');
          }
        });
        if (!results.length && resp && resp.ok === false) {
          say(resp.message || '批量写入失败');
        } else {
          say('批量完成：成功 ' + okN + ' 张' + (failN ? ('，失败 ' + failN + ' 张') : ''));
        }
      }).catch(function (e) {
        say((e && e.message) || '批量写入异常');
      }).then(function () {
        batchBusy = false;
        render();
      });
    }

    var unsub = store.subscribe(function (evt) {
      if (evt === 'edit' || evt === 'edit:item' || evt === 'confirm:code' || evt === 'clarify:answer') { refreshActions(); }
    });
    render();

    return {
      store: store,
      render: render,
      destroy: function () { unsub(); container.innerHTML = ''; },
      patch: doPatch,
      refresh: doRefresh,
      commit: doCommit,
      commitBatch: doCommitBatch,
      say: say
    };
  }

  root.ActionEditor = {mount: mount, Core: Core};
}(typeof self !== 'undefined' ? self : this));
