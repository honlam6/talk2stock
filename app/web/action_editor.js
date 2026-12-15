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
    draft: '待确认', clarifying: '待补充', committed: '已写入', dismissed: '已驳回'
  };
  var RISK_TEXT = {
    L1: 'L1 · 新增写入', L2: 'L2 · 变更审核', L3: 'L3 · 高危作废'
  };
  var FIELD_LABELS = {
    party: '往来单位', depot: '仓库', depot_id: '仓库', oper_time: '业务日期',
    bill_time: '单据日期', remark: '备注', pay_type: '付款方式', pay_amount: '实收/付金额',
    deposit: '订金', account_id: '结算账户', organ_id: '往来单位', hands_person_id: '经手人',
    discount_money: '优惠金额', link_number: '关联单号', link_apply: '关联请购单',
    total_price: '合计金额', change_amount: '本次收付', reason: '操作原因',
    entity: '档案类型', changes: '档案字段', enabled: '启用状态', number: '单据编号',
    id: '编号', name: '商品名称', qty: '数量', unit: '单位', price: '单价',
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
      onCommit: opts.onCommit || function () { return Promise.resolve({ok: false, message: '未接入 /api/v2/action/commit'}); }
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

    var actionsEl = null;
    function refreshActions() {
      var s = store.slot();
      if (!s || !actionsEl || !actionsEl.parentNode) { return; }
      var next = renderActions(s);
      actionsEl.parentNode.replaceChild(next, actionsEl);
      actionsEl = next;
    }

    function render() {
      body.innerHTML = '';
      var slots = store.slots();
      if (!slots.length) {
        body.appendChild(h('p', {class: 'ae-empty', text: '当前没有待编辑的草稿。'}));
        return;
      }
      if (slots.length > 1) { body.appendChild(renderTabs(slots)); }
      var s = store.slot();
      if (!s) { return; }
      body.appendChild(renderSlot(s));
    }

    function renderTabs(slots) {
      var nav = h('div', {class: 'ae-tabs', role: 'tablist', 'aria-label': '多草稿槽位'});
      slots.forEach(function (s, i) {
        var on = i === store.state.activeSlot;
        var kindTxt = labelKind(s.kind);
        nav.appendChild(h('button', {
          class: 'ae-tab' + (on ? ' is-on' : '') + ' is-' + s.status, type: 'button', role: 'tab',
          'aria-selected': on ? 'true' : 'false',
          'aria-label': '草稿 ' + (i + 1) + '：' + kindTxt,
          onclick: function () { store.selectSlot(i); render(); }
        }, [h('span', {class: 'ae-tab-idx', text: String(i + 1)}),
            h('span', {class: 'ae-tab-kind', text: kindTxt}),
            h('span', {class: 'ae-tab-status', text: labelStatus(s.status)})]));
      });
      return nav;
    }

    function renderSlot(s) {
      var d = s.action_draft || {};
      var risk = Core.riskOf(d);
      var wrap = h('section', {
        class: 'ae-slot ae-slot-' + risk.toLowerCase() + (s.status === 'committed' ? ' is-committed' : ''),
        'aria-label': '草稿 ' + (s.slot_index + 1)
      });
      var titleText = d.title || labelKind(s.kind);
      wrap.appendChild(h('header', {class: 'ae-head'}, [
        h('div', {class: 'ae-head-main'}, [
          h('strong', {class: 'ae-title', text: titleText}),
          s.domain ? h('span', {class: 'ae-domain', text: labelDomain(s.domain)}) : null
        ]),
        h('div', {class: 'ae-head-badges'}, [
          riskBadge(risk),
          h('span', {class: 'ae-status ae-status-' + s.status, text: labelStatus(s.status)})
        ])
      ]));
      if (d.summary && d.summary !== titleText) {
        wrap.appendChild(h('p', {class: 'ae-summary', text: d.summary}));
      }
      if (s.obsolete) {
        wrap.appendChild(h('p', {class: 'ae-obsolete', role: 'alert', text: s.error || '目标已失效'}));
      }
      if (s.clarification) { wrap.appendChild(renderClarification(s)); }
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
      if (isObj || f === 'changes') {
        input = h('textarea', {
          class: 'ae-input ae-textarea', rows: 3, 'aria-label': '字段 ' + labelField(f),
          'data-field': f, disabled: locked,
          oninput: function (e) {
            var txt = e.target.value;
            try { store.setField(s.slot_index, f, JSON.parse(txt)); }
            catch (_) { store.setField(s.slot_index, f, txt); }
          }
        });
        input.value = fmtVal(rawVal);
      } else {
        input = h('input', {
          class: 'ae-input', type: 'text', value: fmtVal(rawVal),
          placeholder: '点击填写' + labelField(f),
          'aria-label': '字段 ' + labelField(f), 'data-field': f, disabled: locked,
          oninput: function (e) { store.setField(s.slot_index, f, e.target.value); }
        });
      }
      return h('label', {class: 'ae-field' + ((isObj || f === 'changes') ? ' ae-field-wide' : '')}, [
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
        box.appendChild(h('ul', {class: 'ae-warnings', 'aria-label': '风险提示'},
          d.warnings.map(function (w) { return h('li', {text: String(w)}); })));
      }
      if (d.dedupe_hits && d.dedupe_hits.length) {
        box.appendChild(h('p', {class: 'ae-dedupe', role: 'alert',
          text: '疑似重复草稿：' + d.dedupe_hits.map(function (x) { return x.number || x.summary || '?'; }).join('、')}));
      }
      return box;
    }

    function renderItems(s, spec, locked) {
      var d = s.action_draft || {};
      var rows = (d.payload && (d.payload.items || d.payload.rows)) || [];
      var tbl = h('table', {class: 'ae-items', 'aria-label': '行明细'});
      var head = h('tr', {}, [h('th', {text: '#'})].concat(spec.items.map(function (f) { return h('th', {text: labelField(f)}); })).concat([h('th', {text: ''})]));
      tbl.appendChild(h('thead', {}, [head]));
      var tb = h('tbody');
      rows.forEach(function (row, idx) {
        var id = row.id !== undefined ? row.id : idx;
        var key = String(id);
        var deleted = !!(s.itemDeletes && s.itemDeletes[key]);
        var tr = h('tr', {'data-item-id': key, class: deleted ? 'is-deleted' : ''});
        tr.appendChild(h('td', {class: 'ae-row-no', text: String(idx + 1)}));
        spec.items.forEach(function (f) {
          var cur = (s.itemEdits[key] || {})[f];
          var val = cur !== undefined ? cur : (row[f] !== undefined ? row[f] : '');
          var isNum = f === 'qty' || f === 'price' || f === 'amount';
          tr.appendChild(h('td', {}, [h('input', {
            class: 'ae-input' + (isNum ? ' ae-input-num' : ''), type: 'text', value: fmtVal(val),
            'aria-label': '行 ' + (idx + 1) + ' ' + labelField(f), disabled: locked || deleted,
            oninput: function (e) { store.setItemField(s.slot_index, id, f, e.target.value); }
          })]));
        });
        tr.appendChild(h('td', {}, [deleted ? h('span', {class: 'ae-del-tag', text: '待删'}) : h('button', {
          class: 'ae-btn ae-btn-ghost ae-btn-xs', type: 'button', disabled: locked, 'aria-label': '删除行 ' + (idx + 1),
          onclick: function () { store.deleteItem(s.slot_index, id); render(); }
        }, ['删'])]));
        tb.appendChild(tr);
      });
      (s.itemAdds || []).forEach(function (row, addIdx) {
        var tr = h('tr', {class: 'is-added', 'data-add-idx': String(addIdx)});
        tr.appendChild(h('td', {class: 'ae-row-no', text: '+' + (addIdx + 1)}));
        spec.items.forEach(function (f) {
          var isNum = f === 'qty' || f === 'price' || f === 'amount';
          tr.appendChild(h('td', {}, [h('input', {
            class: 'ae-input' + (isNum ? ' ae-input-num' : ''), type: 'text', value: fmtVal(row[f]),
            'aria-label': '新增行 ' + (addIdx + 1) + ' ' + labelField(f), disabled: locked,
            oninput: function (e) { row[f] = e.target.value; s.dirty = true; refreshActions(); }
          })]));
        });
        tr.appendChild(h('td', {}, [h('button', {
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
        bar.appendChild(h('span', {class: 'ae-done-badge', text: '✓ 已写入 ERP' + (resNo ? ' · ' + resNo : '')}));
        return bar;
      }
      var dirty = s.dirty || Object.keys(s.edits || {}).length || Object.keys(s.itemEdits || {}).length
        || s.itemAdds.length || Object.keys(s.itemDeletes || {}).length;
      var gate = store.canCommit(s.slot_index);
      var blockedByDirty = dirty && gate.ok;
      var hint = blockedByDirty ? '修改未核验，请先点「应用修改」' : (gate.ok ? '' : (GATE_REASONS[gate.reason] || ('不可提交：' + gate.reason)));
      var needCode = Core.needsConfirmCode(s);
      if (needCode) {
        var expectCode = (s.action_draft || {}).confirm_code;
        bar.appendChild(h('input', {
          class: 'ae-input ae-confirm-code', type: 'text', 'aria-label': 'L3 确认码',
          placeholder: expectCode ? ('输入 ' + expectCode + ' 确认') : '输入确认码',
          value: s.confirm_code || '',
          oninput: function (e) { store.setConfirmCode(s.slot_index, e.target.value); }
        }));
      }
      // 主按钮放在最顺手位置：未改时直接一键「确认执行」，改过时高亮「应用修改」
      if (dirty || s.clarification) {
        bar.appendChild(h('button', {
          class: 'ae-btn ae-btn-primary', type: 'button',
          'aria-label': '应用修改并重新签发',
          onclick: function () { doPatch(s.slot_index); }
        }, ['✓ 应用修改']));
      }
      bar.appendChild(h('button', {
        class: 'ae-btn ae-btn-danger', type: 'button', disabled: !gate.ok || blockedByDirty,
        'aria-label': '确认执行写入', title: hint,
        onclick: function () { doCommit(s.slot_index); }
      }, ['确认执行']));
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
        say(r.status === 'patched' ? '✓ 修改已核验，可点击「确认执行」' : (r.reason === 'stale' ? '' : (r.error || r.status)));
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
        if (resp && resp.ok) { store.markCommitted(i, resp); say(''); }
        else { store.markFailed(i, (resp && resp.message) || '提交失败'); say('提交失败，可刷新后重试'); }
        render();
      }).catch(function (e) { store.markFailed(i, e && e.message); render(); });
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
      say: say
    };
  }

  root.ActionEditor = {mount: mount, Core: Core};
}(typeof self !== 'undefined' ? self : this));
