/* ============================================================
   Talk2Stock · ActionEditorCore（无 DOM 纯状态机，UMD：浏览器 + Node 共用）
   覆盖：14 类 ActionDraft 编辑、header_ops/item_ops 增量追踪、patchSeq 防乱序竞态、
        L2→L3 动态确认码、ClarificationRequest 交互补全、多草稿槽位、零信任与令牌剥离。
   零依赖（R1）。所有服务端字段（risk/before/confirm_code/diff）一律不信任，由服务端重算。
   ============================================================ */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) { module.exports = factory(); }
  else { root.ActionEditorCore = factory(); }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var ACTION_KINDS = ['bill.create', 'bill.update', 'bill.audit', 'bill.unaudit', 'bill.void',
    'order.close', 'finance.create', 'finance.update', 'finance.audit', 'finance.unaudit',
    'finance.void', 'master.create', 'master.update', 'master.toggle'];
  var RISK_LEVELS = ['L1', 'L2', 'L3'];
  var SLOT_STATUSES = ['draft', 'clarifying', 'committed', 'dismissed'];
  var MERGE_CLEAN = 'no_concurrent_change';
  var MERGE_AUTO = 'auto_merged_disjoint';
  var MERGE_CONFLICT = 'conflict_requires_choice';
  var MERGE_OBSOLETE = 'obsolete';
  var ZERO_TRUST_DROPPED_KEYS = ['before', 'before_hash', 'risk', 'confirm_code', 'diff', 'errors', 'warnings'];
  var TOKEN_KEYS = ['confirm_token'];
  var ITEM_OP_KINDS = ['add', 'update', 'delete'];
  var HEADER_FIELDS_BILL = ['remark', 'oper_time', 'pay_type', 'pay_amount', 'deposit', 'account_id',
    'organ_id', 'depot_id', 'link_number', 'link_apply', 'discount_money'];
  var HEADER_FIELDS_FINANCE = ['remark', 'bill_time', 'account_id', 'organ_id', 'hands_person_id',
    'discount_money', 'total_price', 'change_amount'];

  /* 每类草稿的内置可编辑规格（服务端 editable_fields 优先） */
  var KIND_SPECS = {
    'bill.create': {risk: 'L1', header: ['biz', 'party', 'depot', 'to_depot', 'oper_time', 'remark', 'pay_type', 'pay_amount',
      'deposit', 'account', 'account_id', 'link_number', 'link_apply', 'discount_money'], items: ['name', 'qty', 'unit', 'price', 'tax_rate', 'm_type', 'sn_list', 'batch_number', 'actual_qty', 'remark'], ops: false},
    'bill.update': {risk: 'L2', header: HEADER_FIELDS_BILL, items: ['qty', 'price', 'remark'], ops: true, locator: 'number'},
    'bill.audit': {risk: 'L2', header: ['reason'], items: [], ops: false, locator: 'number'},
    'bill.unaudit': {risk: 'L2', header: ['reason'], items: [], ops: false, locator: 'number'},
    'bill.void': {risk: 'L3', header: ['reason'], items: [], ops: false, locator: 'number'},
    'order.close': {risk: 'L2', header: ['reason'], items: [], ops: false, locator: 'number'},
    'finance.create': {risk: 'L1', header: ['ftype', 'party', 'account_id', 'bill_time', 'remark', 'total_price',
      'discount_money', 'hands_person_id'], items: ['inOutItemId', 'accountId', 'billNumber', 'eachAmount', 'remark'], ops: false},
    'finance.update': {risk: 'L2', header: HEADER_FIELDS_FINANCE, items: ['amount', 'remark'], ops: true, locator: 'number'},
    'finance.audit': {risk: 'L2', header: ['reason'], items: [], ops: false, locator: 'number'},
    'finance.unaudit': {risk: 'L2', header: ['reason'], items: [], ops: false, locator: 'number'},
    'finance.void': {risk: 'L3', header: ['reason'], items: [], ops: false, locator: 'number'},
    'master.create': {risk: 'L1', header: ['entity', 'fields'], items: [], ops: false},
    'master.update': {risk: 'L2', header: ['entity', 'changes', 'reason'], items: [], ops: false, locator: 'id'},
    'master.toggle': {risk: 'L2', header: ['entity', 'enabled', 'reason'], items: [], ops: false, locator: 'id'}
  };

  function isObject(v) { return !!v && typeof v === 'object' && !Array.isArray(v); }
  function hasClarification(v) { return isObject(v) && Object.keys(v).length > 0; }
  function clone(v) { return v === undefined ? v : JSON.parse(JSON.stringify(v)); }
  function str(v) { return v === null || v === undefined ? '' : String(v); }

  /* ---------- 令牌剥离（前端持久化前强制执行，R14） ---------- */
  function stripTokens(obj, depth) {
    depth = depth || 0;
    if (depth > 8) { return obj; }
    if (Array.isArray(obj)) { return obj.map(function (v) { return stripTokens(v, depth + 1); }); }
    if (isObject(obj)) {
      var out = {};
      Object.keys(obj).forEach(function (k) {
        if (TOKEN_KEYS.indexOf(k) >= 0) { return; }
        out[k] = stripTokens(obj[k], depth + 1);
      });
      return out;
    }
    return obj;
  }

  /* ---------- 零信任：客户端永不回传 before/risk/confirm_code/diff ---------- */
  function stripZeroTrust(draft) {
    if (!isObject(draft)) { return {}; }
    var out = clone(draft);
    ZERO_TRUST_DROPPED_KEYS.forEach(function (k) { delete out[k]; });
    delete out.confirm_token;
    delete out.ops;                    /* ops 由本次 edits 重新派生，不接受客户端回传 */
    return out;
  }

  function kindSpec(kind) { return KIND_SPECS[kind] || {risk: 'L1', header: [], items: [], ops: false}; }

  function editableFields(draft) {
    var k = str(draft && draft.kind);
    var spec = kindSpec(k);
    var server = draft && draft.editable_fields;
    if (Array.isArray(server) && server.length) { return server.map(str); }
    return (spec.header || []).slice();
  }

  function isFieldEditable(draft, field) {
    return editableFields(draft).indexOf(str(field)) >= 0;
  }

  function riskOf(draft) {
    var r = str(draft && draft.risk).toUpperCase();
    return RISK_LEVELS.indexOf(r) >= 0 ? r : kindSpec(str(draft && draft.kind)).risk;
  }

  function needsConfirmCode(slot) {
    if (!slot) { return false; }
    var d = slot.action_draft || {};
    return riskOf(d) === 'L3' || !!d.confirm_code_required;
  }

  /* ---------- 槽位工厂 ---------- */
  function makeSlot(raw, index) {
    raw = isObject(raw) ? raw : {};
    var draft = isObject(raw.action_draft) ? raw.action_draft : (isObject(raw.action) ? raw.action : {});
    var ops = isObject(draft.ops) ? draft.ops : {};
    return {
      slot_index: typeof raw.slot_index === 'number' ? raw.slot_index : index,
      slot_id: str(raw.slot_id || ''),
      slot_rev: typeof raw.slot_rev === 'number' ? raw.slot_rev : 0,
      kind: str(raw.kind || draft.kind),
      domain: str(raw.domain || draft.domain || 'core'),
      status: SLOT_STATUSES.indexOf(str(raw.status)) >= 0 ? str(raw.status) : (hasClarification(raw.clarification) ? 'clarifying' : 'draft'),
      action_draft: draft,
      clarification: hasClarification(raw.clarification) ? raw.clarification : null,
      partial_failures: Array.isArray(raw.partial_failures) ? raw.partial_failures.slice() : [],
      edits: {},                 // 待提交补丁（header 字段）
      itemEdits: {},             // { itemId: {field: value} }
      itemAdds: [],              // 新增行
      itemDeletes: {},           // { itemId: true }
      ops: {header_ops: Array.isArray(ops.header_ops) ? ops.header_ops.slice() : [],
            item_ops: Array.isArray(ops.item_ops) ? ops.item_ops.slice() : []},
      conflicts: null,
      merge_status: '',
      confirm_code: '',
      confirm_token: str(raw.confirm_token || ''), // 仅内存，绝不持久化（不从 action_draft 读取）
      patchSeq: 0,
      pendingSeq: 0,
      appliedSeq: 0,
      dirty: false,
      error: null,
      obsolete: false,
      answers: {},
      chosen_candidates: [],
      adopted_suggestions: [],
      retrying: false
    };
  }

  /* ---------- Store ---------- */
  function createStore(initial) {
    var state = {
      slots: [],
      activeSlot: 0,
      seq: 0,
      lastError: null
    };
    var listeners = [];

    function emit(evt) {
      listeners.forEach(function (fn) { try { fn(evt, state); } catch (e) { /* ignore */ } });
    }

    function slots() { return state.slots; }
    function slot(i) {
      var idx = (typeof i === 'number') ? i : state.activeSlot;
      return state.slots[idx] || null;
    }
    function nextSeq() { state.seq += 1; return state.seq; }

    var api = {
      state: state,
      subscribe: function (fn) { listeners.push(fn); return function () { listeners = listeners.filter(function (x) { return x !== fn; }); }; },

      /* ---- 槽位管理 ---- */
      setSlots: function (rawSlots) {
        state.slots = (Array.isArray(rawSlots) ? rawSlots : []).map(function (s, i) { return makeSlot(s, i); });
        state.activeSlot = 0;
        emit('slots');
        return state.slots;
      },
      addSlot: function (raw) {
        var s = makeSlot(raw, state.slots.length);
        state.slots.push(s);
        emit('slot:add');
        return s;
      },
      removeSlot: function (i) {
        if (!slot(i)) { return false; }
        state.slots.splice(i, 1);
        state.slots.forEach(function (s, idx) { s.slot_index = idx; });
        if (state.activeSlot >= state.slots.length) { state.activeSlot = Math.max(0, state.slots.length - 1); }
        emit('slot:remove');
        return true;
      },
      selectSlot: function (i) {
        if (!slot(i)) { return false; }
        state.activeSlot = i;
        emit('slot:select');
        return true;
      },
      slot: slot,
      slots: slots,

      /* ---- 字段编辑（只允许 editable_fields 内字段） ---- */
      setField: function (i, field, value) {
        var s = slot(i);
        if (!s) { return {ok: false, reason: 'no_slot'}; }
        var draft = s.action_draft || {};
        if (!isFieldEditable(draft, field)) { return {ok: false, reason: 'field_not_editable'}; }
        s.edits[str(field)] = value;
        s.dirty = true;
        s.error = null;
        emit('edit');
        return {ok: true, field: str(field), value: value};
      },
      setItemField: function (i, itemId, field, value) {
        var s = slot(i);
        if (!s) { return {ok: false, reason: 'no_slot'}; }
        var spec = kindSpec(s.kind);
        if (spec.items.indexOf(str(field)) < 0) { return {ok: false, reason: 'field_not_editable'}; }
        var key = str(itemId);
        if (s.itemDeletes[key]) { return {ok: false, reason: 'row_deleted'}; }
        if (!s.itemEdits[key]) { s.itemEdits[key] = {}; }
        s.itemEdits[key][str(field)] = value;
        s.dirty = true;
        emit('edit:item');
        return {ok: true, item: key, field: str(field), value: value};
      },
      addItem: function (i, row) {
        var s = slot(i);
        if (!s) { return {ok: false, reason: 'no_slot'}; }
        var spec = kindSpec(s.kind);
        if (!spec.items.length) { return {ok: false, reason: 'items_not_supported'}; }
        var clean = {};
        Object.keys(row || {}).forEach(function (k) {
          if (spec.items.indexOf(k) >= 0) { clean[k] = row[k]; }
        });
        s.itemAdds.push(clean);
        s.dirty = true;
        emit('item:add');
        return {ok: true, row: clean};
      },
      deleteItem: function (i, itemId) {
        var s = slot(i);
        if (!s) { return {ok: false, reason: 'no_slot'}; }
        var key = str(itemId);
        if (!key) { return {ok: false, reason: 'bad_item'}; }
        delete s.itemEdits[key];
        s.itemDeletes[key] = true;
        s.dirty = true;
        emit('item:delete');
        return {ok: true, item: key};
      },
      resetEdits: function (i) {
        var s = slot(i);
        if (!s) { return false; }
        s.edits = {}; s.itemEdits = {}; s.itemAdds = []; s.itemDeletes = {};
        s.dirty = false; s.error = null; s.conflicts = null; s.merge_status = '';
        emit('edit:reset');
        return true;
      },

      /* ---- 构造补丁请求（零信任） ---- */
      buildEdits: function (i) {
        var s = slot(i);
        if (!s) { return {}; }
        var edits = clone(s.edits) || {};
        if (s.clarification && isObject(s.answers)) {
          Object.keys(s.answers).forEach(function (k) {
            if (edits[k] === undefined && s.answers[k] !== undefined && s.answers[k] !== '') {
              edits[k] = s.answers[k];
            }
          });
        }
        var spec = kindSpec(s.kind);
        if (spec.ops) {
          /* 变更类（bill.update / finance.update）发结构化 ops，同时保留澄清回答 answers */
          var headerOps = Object.keys(s.edits).map(function (f) { return {field: f, value: s.edits[f]}; });
          var itemOps = [];
          Object.keys(s.itemEdits).forEach(function (id) {
            itemOps.push({id: id, op: 'update', fields: clone(s.itemEdits[id])});
          });
          s.itemAdds.forEach(function (row) { itemOps.push({op: 'add', fields: clone(row)}); });
          Object.keys(s.itemDeletes).forEach(function (id) { itemOps.push({id: id, op: 'delete'}); });
          var preserved = {};
          if (s.clarification && isObject(s.answers)) {
            Object.keys(s.answers).forEach(function (k) {
              if (s.answers[k] !== undefined && s.answers[k] !== '') {
                preserved[k] = s.answers[k];
              }
            });
          }
          edits = preserved;
          if (headerOps.length) { edits.header_ops = headerOps; }
          if (itemOps.length) { edits.item_ops = itemOps; }
        } else if (s.itemAdds.length || Object.keys(s.itemEdits).length || Object.keys(s.itemDeletes).length) {
          if (s.kind === 'finance.create') { edits.rows = buildItemsPayload(s); }
          else { edits.items = buildItemsPayload(s); }
        }
        return edits;
      },
      buildPatchRequest: function (i) {
        var s = slot(i);
        if (!s) { return null; }
        var seq = nextSeq();
        s.pendingSeq = seq;
        s.patchSeq = seq;
        return {
          patchSeq: seq,
          action: stripZeroTrust(s.action_draft),
          edits: api.buildEdits(i)
        };
      },

      /* ---- 响应处理（patchSeq 防乱序） ---- */
      applyPatchResponse: function (i, seq, resp) {
        var s = slot(i);
        if (!s) { return {applied: false, reason: 'no_slot'}; }
        if (typeof seq !== 'number' || seq < s.appliedSeq) { return {applied: false, reason: 'stale'}; }
        if (s.pendingSeq && seq !== s.pendingSeq) { return {applied: false, reason: 'stale'}; }
        s.appliedSeq = seq;
        s.pendingSeq = 0;
        resp = isObject(resp) ? resp : {};
        if (resp.ok === false) {
          s.error = str(resp.message || '补丁失败');
          s.errors = Array.isArray(resp.errors) ? resp.errors : [];
          emit('patch:error');
          return {applied: true, status: 'error', error: s.error};
        }
        if (resp.status === 'needs_clarification' || hasClarification(resp.clarification)) {
          s.clarification = hasClarification(resp.clarification) ? resp.clarification : null;
          s.status = 'clarifying';
          s.confirm_token = '';
          s.dirty = false;
          emit('patch:clarification');
          return {applied: true, status: 'needs_clarification'};
        }
        var act = isObject(resp.action) ? resp.action : null;
        if (act) {
          s.action_draft = act;
          s.kind = str(act.kind || s.kind);
          s.domain = str(act.domain || s.domain);
          s.confirm_token = str(resp.confirm_token || act.confirm_token || '');
          s.ops = {header_ops: (act.ops && act.ops.header_ops) || [], item_ops: (act.ops && act.ops.item_ops) || []};
          s.status = 'draft';
          s.clarification = null;
          s.edits = {}; s.itemEdits = {}; s.itemAdds = []; s.itemDeletes = {};
          s.dirty = false;
          s.error = null;
          s.conflicts = null;
          s.merge_status = '';
          s.obsolete = false;
          emit('patch:ok');
          return {applied: true, status: 'patched'};
        }
        s.error = '响应缺少 action';
        emit('patch:error');
        return {applied: true, status: 'error', error: s.error};
      },

      /* ---- refresh / 乐观锁冲突 ---- */
      buildRefreshRequest: function (i) {
        var s = slot(i);
        if (!s) { return null; }
        var seq = nextSeq();
        s.pendingSeq = seq; s.patchSeq = seq;
        var draft = stripZeroTrust(s.action_draft);
        if (s.ops && (s.ops.header_ops.length || s.ops.item_ops.length)) {
          draft.ops = clone(s.ops);
        }
        return {patchSeq: seq, action: draft};
      },
      applyRefreshResponse: function (i, seq, resp) {
        var s = slot(i);
        if (!s) { return {applied: false, reason: 'no_slot'}; }
        if (typeof seq === 'number' && seq < s.appliedSeq) { return {applied: false, reason: 'stale'}; }
        if (typeof seq === 'number') { s.appliedSeq = seq; s.pendingSeq = 0; }
        resp = isObject(resp) ? resp : {};
        if (resp.obsolete || resp.merge_status === MERGE_OBSOLETE) {
          s.obsolete = true;
          s.merge_status = MERGE_OBSOLETE;
          s.confirm_token = '';
          s.error = str(resp.message || '目标已失效');
          emit('refresh:obsolete');
          return {applied: true, status: MERGE_OBSOLETE};
        }
        if (resp.merge_status === MERGE_CONFLICT) {
          s.conflicts = (resp.conflicts || []).map(function (c, idx) {
            return {index: idx, target: str(c.target), field: str(c.field), base: c.base,
              live_by_other: c.live_by_other, yours: c.yours, choice: ''};
          });
          s.merge_status = MERGE_CONFLICT;
          s.confirm_token = '';
          emit('refresh:conflict');
          return {applied: true, status: MERGE_CONFLICT, conflicts: s.conflicts.length};
        }
        if (resp.status === 'needs_clarification' || hasClarification(resp.clarification)) {
          s.clarification = hasClarification(resp.clarification) ? resp.clarification : null;
          s.status = 'clarifying';
          s.confirm_token = '';
          s.conflicts = null;
          s.dirty = false;
          s.error = null;
          emit('refresh:clarification');
          return {applied: true, status: 'needs_clarification'};
        }
        if (isObject(resp.action)) {
          s.action_draft = resp.action;
          s.kind = str(resp.action.kind || s.kind);
          s.domain = str(resp.action.domain || s.domain);
          s.confirm_token = str(resp.confirm_token || '');
          s.ops = {header_ops: (resp.action.ops && resp.action.ops.header_ops) || [],
                   item_ops: (resp.action.ops && resp.action.ops.item_ops) || []};
          s.merge_status = str(resp.merge_status || MERGE_CLEAN);
          s.status = s.status === 'committed' ? 'committed' : 'draft';
          s.clarification = null;
          s.edits = {}; s.itemEdits = {}; s.itemAdds = []; s.itemDeletes = {};
          s.dirty = false;
          s.conflicts = null;
          s.error = null;
          s.obsolete = false;
          emit('refresh:ok');
          return {applied: true, status: s.merge_status};
        }
        s.error = str(resp.message || '刷新失败');
        emit('refresh:error');
        return {applied: true, status: 'error', error: s.error};
      },
      resolveConflict: function (i, conflictIndex, choice) {
        var s = slot(i);
        if (!s || !Array.isArray(s.conflicts) || !s.conflicts.length) { return {ok: false, reason: 'no_conflict'}; }
        var c = s.conflicts[conflictIndex];
        if (!c) { return {ok: false, reason: 'bad_index'}; }
        if (choice !== 'mine' && choice !== 'theirs') { return {ok: false, reason: 'bad_choice'}; }
        c.choice = choice;
        if (choice === 'theirs') {
          if (c.target === 'header') { delete s.edits[c.field]; }
          else if (c.target.indexOf('item:') === 0) {
            var rid = c.target.slice(5);
            if (s.itemEdits[rid]) { delete s.itemEdits[rid][c.field]; if (!Object.keys(s.itemEdits[rid]).length) { delete s.itemEdits[rid]; } }
          }
        }
        emit('conflict:resolve');
        return {ok: true, remaining: s.conflicts.filter(function (x) { return !x.choice; }).length};
      },
      conflictsResolved: function (i) {
        var s = slot(i);
        if (!s || !Array.isArray(s.conflicts) || !s.conflicts.length) { return true; }
        return s.conflicts.every(function (c) { return !!c.choice; });
      },

      /* ---- 澄清交互（ADR-16：缺失必澄清、参考只进 suggestions） ---- */
      answerClarification: function (i, field, value) {
        var s = slot(i);
        if (!s) { return {ok: false, reason: 'no_slot'}; }
        s.answers[str(field)] = value;
        s.status = 'clarifying';
        emit('clarify:answer');
        return {ok: true, field: str(field), value: value};
      },
      chooseCandidate: function (i, candidateIndex) {
        var s = slot(i);
        if (!s || !s.clarification) { return {ok: false, reason: 'no_clarification'}; }
        var cands = s.clarification.candidates || [];
        var c = cands[candidateIndex];
        if (!c) { return {ok: false, reason: 'bad_index'}; }
        s.chosen_candidates.push(candidateIndex);
        var mf = (s.clarification.missing_fields || [])[0];
        var field = (mf && typeof mf === 'object') ? str(mf.field || mf.name || 'candidate') : str(mf || 'candidate');
        s.answers[field] = c;
        emit('clarify:candidate');
        return {ok: true, candidate: c};
      },
      adoptSuggestion: function (i, suggestionIndex) {
        var s = slot(i);
        if (!s) { return {ok: false, reason: 'no_slot'}; }
        var sugg = ((s.action_draft || {}).suggestions || (s.clarification || {}).suggestions || [])[suggestionIndex];
        if (!sugg) { return {ok: false, reason: 'bad_index'}; }
        var field = str(sugg.field || sugg.name || '');
        if (!field) { return {ok: false, reason: 'no_field'}; }
        s.adopted_suggestions.push(suggestionIndex);
        s.edits[field] = sugg.value !== undefined ? sugg.value : sugg.suggested;
        s.dirty = true;
        emit('suggestion:adopt');
        return {ok: true, field: field, value: s.edits[field]};
      },
      clarificationEdits: function (i) {
        var s = slot(i);
        if (!s) { return {}; }
        var edits = clone(s.edits) || {};
        Object.keys(s.answers).forEach(function (k) { edits[k] = s.answers[k]; });
        return edits;
      },

      /* ---- 提交（L3 动态确认码；令牌仅内存） ---- */
      setConfirmCode: function (i, code) {
        var s = slot(i);
        if (!s) { return false; }
        s.confirm_code = str(code);
        emit('confirm:code');
        return true;
      },
      canCommit: function (i) {
        var s = slot(i);
        if (!s) { return {ok: false, reason: 'no_slot'}; }
        if (s.obsolete) { return {ok: false, reason: 'obsolete'}; }
        if (s.status === 'clarifying' || hasClarification(s.clarification)) { return {ok: false, reason: 'needs_clarification'}; }
        if (!s.confirm_token) { return {ok: false, reason: 'no_token'}; }
        if (Array.isArray(s.conflicts) && s.conflicts.length && !api.conflictsResolved(i)) { return {ok: false, reason: 'conflict_unresolved'}; }
        if (needsConfirmCode(s) && !str(s.confirm_code).trim()) { return {ok: false, reason: 'confirm_code_required'}; }
        return {ok: true};
      },
      buildCommitRequest: function (i) {
        /* 提交必须原样回传服务端签发的那份草稿：Gate v2 令牌绑定 digest_of(action_draft)，
           任何字段增删都会导致「内容被篡改」而拒签（fail-closed）。
           零信任只作用于 patch/refresh 入参（服务端一律重算 risk/before/confirm_code）。 */
        var s = slot(i);
        if (!s) { return null; }
        var gate = api.canCommit(i);
        if (!gate.ok) { return {error: gate.reason}; }
        return {
          action: clone(s.action_draft),
          confirm_token: s.confirm_token,
          confirm_code: str(s.confirm_code)
        };
      },
      markCommitted: function (i, result) {
        var s = slot(i);
        if (!s) { return false; }
        s.status = 'committed';
        s.confirm_token = '';
        s.result = isObject(result) ? result : null;
        emit('commit');
        return true;
      },
      markFailed: function (i, message, retryable) {
        var s = slot(i);
        if (!s) { return false; }
        s.error = str(message || '提交失败');
        s.confirm_token = '';            // 失败后令牌作废，需 refresh 重签
        if (retryable !== false) { s.partial_failures.push({message: s.error, at: Date.now()}); }
        emit('commit:error');
        return true;
      },
      retrySlot: function (i) {
        var s = slot(i);
        if (!s) { return false; }
        s.retrying = true;
        s.error = null;
        emit('slot:retry');
        return true;
      },

      /* ---- 持久化（令牌剥离） ---- */
      toStorage: function (turns) {
        return stripTokens(turns);
      }
    };

    if (initial) { api.setSlots(initial); }
    return api;
  }

  function buildItemsPayload(s) {
    var rows = [];
    Object.keys(s.itemEdits).forEach(function (id) {
      var row = {id: id};
      Object.keys(s.itemEdits[id]).forEach(function (f) { row[f] = s.itemEdits[id][f]; });
      rows.push(row);
    });
    s.itemAdds.forEach(function (r) { rows.push(clone(r)); });
    Object.keys(s.itemDeletes).forEach(function (id) { rows.push({id: id, _delete: true}); });
    return rows;
  }

  /* ---------- 实时金额计算（纯函数，不改服务端字段） ---------- */
  function toNum(v) {
    var n = parseFloat(v);
    return isFinite(n) ? n : 0;
  }
  function slotTotal(s) {
    if (!s) { return 0; }
    var d = s.action_draft || {};
    var p = d.payload || {};
    var edits = s.edits || {};
    var rows = (p.items || p.rows);
    var hasItems = Array.isArray(rows) && rows.length > 0;
    var hasAdds = Array.isArray(s.itemAdds) && s.itemAdds.length > 0;
    if (hasItems || hasAdds) {
      var sum = 0;
      if (hasItems) {
        rows.forEach(function (row, idx) {
          var id = row && row.id !== undefined ? row.id : idx;
          var key = str(id);
          if (s.itemDeletes && s.itemDeletes[key]) { return; }
          var ed = (s.itemEdits && s.itemEdits[key]) || {};
          if (s.kind === 'finance.create' || s.kind === 'finance.update') {
            var amt = ed.eachAmount !== undefined ? ed.eachAmount : (ed.amount !== undefined ? ed.amount : (row.eachAmount !== undefined ? row.eachAmount : row.amount));
            sum += toNum(amt);
          } else {
            var q = ed.qty !== undefined ? ed.qty : row.qty;
            var pr = ed.price !== undefined ? ed.price : row.price;
            sum += toNum(q) * toNum(pr);
          }
        });
      }
      if (hasAdds) {
        s.itemAdds.forEach(function (row) {
          if (s.kind === 'finance.create' || s.kind === 'finance.update') {
            sum += toNum(row.eachAmount !== undefined ? row.eachAmount : row.amount);
          } else {
            sum += toNum(row.qty) * toNum(row.price);
          }
        });
      }
      var disc = edits.discount_money !== undefined ? toNum(edits.discount_money) : toNum(p.discount_money);
      return Math.max(0, Math.round((sum - disc) * 100) / 100);
    }
    var direct = edits.total_price !== undefined ? edits.total_price
      : (edits.change_amount !== undefined ? edits.change_amount
        : (edits.pay_amount !== undefined ? edits.pay_amount
          : (p.total_price !== undefined ? p.total_price
            : (p.change_amount !== undefined ? p.change_amount
              : (p.pay_amount !== undefined ? p.pay_amount : d.amount)))));
    return Math.max(0, Math.round(toNum(direct) * 100) / 100);
  }

  return {
    ACTION_KINDS: ACTION_KINDS,
    RISK_LEVELS: RISK_LEVELS,
    SLOT_STATUSES: SLOT_STATUSES,
    MERGE_CLEAN: MERGE_CLEAN,
    MERGE_AUTO: MERGE_AUTO,
    MERGE_CONFLICT: MERGE_CONFLICT,
    MERGE_OBSOLETE: MERGE_OBSOLETE,
    ZERO_TRUST_DROPPED_KEYS: ZERO_TRUST_DROPPED_KEYS,
    TOKEN_KEYS: TOKEN_KEYS,
    ITEM_OP_KINDS: ITEM_OP_KINDS,
    KIND_SPECS: KIND_SPECS,
    HEADER_FIELDS_BILL: HEADER_FIELDS_BILL,
    HEADER_FIELDS_FINANCE: HEADER_FIELDS_FINANCE,
    createStore: createStore,
    makeSlot: makeSlot,
    stripTokens: stripTokens,
    stripZeroTrust: stripZeroTrust,
    kindSpec: kindSpec,
    editableFields: editableFields,
    isFieldEditable: isFieldEditable,
    riskOf: riskOf,
    needsConfirmCode: needsConfirmCode,
    slotTotal: slotTotal
  };
}));
