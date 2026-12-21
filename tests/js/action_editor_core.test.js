/* ActionEditorCore 状态机自动化单测（node 运行，零依赖）
   由 tests/test_action_editor_js.py 调用；输出 TOTAL/PASS/FAIL 供断言。 */
'use strict';
var path = require('path');
var C = require(path.join(__dirname, '..', '..', 'app', 'web', 'action_editor_core.js'));

var total = 0, failed = 0, names = [];
function test(name, fn) {
  total += 1;
  try { fn(); names.push('PASS ' + name); }
  catch (e) { failed += 1; names.push('FAIL ' + name + ' :: ' + (e && e.message)); }
}
function eq(a, b, msg) {
  if (JSON.stringify(a) !== JSON.stringify(b)) {
    throw new Error((msg || 'eq') + ' expected ' + JSON.stringify(b) + ' got ' + JSON.stringify(a));
  }
}
function ok(v, msg) { if (!v) { throw new Error(msg || 'expected truthy'); } }
function notOk(v, msg) { if (v) { throw new Error(msg || 'expected falsy'); } }

function draftOf(kind, extra) {
  var d = {kind: kind, risk: C.kindSpec(kind).risk, domain: 'core',
           payload: {number: 'NO-001', reason: '测试原因', party: '美宜佳', items: [{id: 11, name: '螺丝', qty: 2, price: 3.5}]},
           title: kind + ' 草稿', summary: kind + ' 摘要',
           before: {head: {status: '0'}}, before_hash: 'abc', diff: [{field: 'remark', before: '', after: 'x'}],
           confirm_code: 'CODE', confirm_token: 'TOKEN-SHOULD-NEVER-LEAK',
           warnings: ['w1'], errors: [], editable_fields: null};
  Object.keys(extra || {}).forEach(function (k) { d[k] = extra[k]; });
  return d;
}
function storeWith(kind, extra, slotExtra) {
  var raw = {action_draft: draftOf(kind, extra), kind: kind};
  Object.keys(slotExtra || {}).forEach(function (k) { raw[k] = slotExtra[k]; });
  return C.createStore([raw]);
}

/* ---------- 1. 常量与规格 ---------- */
test('ACTION_KINDS 恰好 14 类', function () { eq(C.ACTION_KINDS.length, 14); });
test('RISK_LEVELS 为 L1/L2/L3', function () { eq(C.RISK_LEVELS, ['L1', 'L2', 'L3']); });
test('SLOT_STATUSES 含 draft/clarifying/committed/dismissed', function () {
  eq(C.SLOT_STATUSES, ['draft', 'clarifying', 'committed', 'dismissed']);
});
test('ZERO_TRUST_DROPPED_KEYS 覆盖 before/risk/confirm_code/diff', function () {
  ['before', 'before_hash', 'risk', 'confirm_code', 'diff'].forEach(function (k) {
    ok(C.ZERO_TRUST_DROPPED_KEYS.indexOf(k) >= 0, 'missing ' + k);
  });
});
test('TOKEN_KEYS 仅 confirm_token', function () { eq(C.TOKEN_KEYS, ['confirm_token']); });
test('ITEM_OP_KINDS 为 add/update/delete', function () { eq(C.ITEM_OP_KINDS, ['add', 'update', 'delete']); });

/* ---------- 2. 逐 kind 场景（14 类 × 多场景） ---------- */
C.ACTION_KINDS.forEach(function (kind) {
  var spec = C.kindSpec(kind);

  test(kind + ' · 规格存在且 risk 合法', function () {
    ok(spec, 'no spec');
    ok(C.RISK_LEVELS.indexOf(spec.risk) >= 0, 'bad risk ' + spec.risk);
  });
  test(kind + ' · 服务端缺 editable_fields 时回落到内置规格', function () {
    var d = draftOf(kind);
    eq(C.editableFields(d), spec.header.slice());
  });
  test(kind + ' · 服务端 editable_fields 优先', function () {
    var d = draftOf(kind, {editable_fields: ['only_this']});
    eq(C.editableFields(d), ['only_this']);
  });
  test(kind + ' · 未知字段不可编辑', function () {
    notOk(C.isFieldEditable(draftOf(kind), '__nope__'));
  });
  test(kind + ' · 规格首字段可编辑', function () {
    if (!spec.header.length) { return; }
    ok(C.isFieldEditable(draftOf(kind), spec.header[0]));
  });
  test(kind + ' · riskOf 读取草稿 risk', function () {
    eq(C.riskOf(draftOf(kind, {risk: 'L3'})), 'L3');
  });
  test(kind + ' · riskOf 非法值回落规格', function () {
    eq(C.riskOf({kind: kind, risk: 'L9'}), spec.risk);
  });
  test(kind + ' · setField 写入可编辑字段', function () {
    if (!spec.header.length) { return; }
    var s = storeWith(kind);
    var r = s.setField(0, spec.header[0], '新值');
    ok(r.ok);
    eq(s.slot(0).edits[spec.header[0]], '新值');
  });
  test(kind + ' · setField 拒绝非可编辑字段', function () {
    var s = storeWith(kind);
    var r = s.setField(0, '__nope__', 'x');
    eq(r, {ok: false, reason: 'field_not_editable'});
  });
  test(kind + ' · setField 拒绝不存在槽位', function () {
    var s = storeWith(kind);
    eq(s.setField(9, 'party', 'x'), {ok: false, reason: 'no_slot'});
  });
  test(kind + ' · 编辑后 dirty=true', function () {
    if (!spec.header.length) { return; }
    var s = storeWith(kind);
    s.setField(0, spec.header[0], 'v');
    ok(s.slot(0).dirty);
  });
  test(kind + ' · buildPatchRequest 零信任剥离 before/risk/confirm_code/diff/token/ops', function () {
    var s = storeWith(kind);
    var req = s.buildPatchRequest(0);
    ['before', 'before_hash', 'risk', 'confirm_code', 'diff', 'confirm_token', 'ops', 'errors', 'warnings']
      .forEach(function (k) { notOk(Object.prototype.hasOwnProperty.call(req.action, k), 'leaked ' + k); });
  });
  test(kind + ' · buildPatchRequest 保留 payload 与 kind', function () {
    var s = storeWith(kind);
    var req = s.buildPatchRequest(0);
    eq(req.action.kind, kind);
    eq(req.action.payload.number, 'NO-001');
  });
  test(kind + ' · patchSeq 递增', function () {
    var s = storeWith(kind);
    var a = s.buildPatchRequest(0), b = s.buildPatchRequest(0);
    ok(b.patchSeq > a.patchSeq);
  });
  test(kind + ' · applyPatchResponse(patched) 写入令牌并清空 edits', function () {
    var s = storeWith(kind);
    var req = s.buildPatchRequest(0);
    var r = s.applyPatchResponse(0, req.patchSeq, {ok: true, status: 'patched',
      action: draftOf(kind), confirm_token: 'T1'});
    eq(r.status, 'patched');
    eq(s.slot(0).confirm_token, 'T1');
    eq(Object.keys(s.slot(0).edits).length, 0);
    notOk(s.slot(0).dirty);
  });
  test(kind + ' · applyPatchResponse(clarification) 不发令牌', function () {
    var s = storeWith(kind);
    var req = s.buildPatchRequest(0);
    var r = s.applyPatchResponse(0, req.patchSeq, {ok: true, status: 'needs_clarification',
      clarification: {question: '缺供应商', missing_fields: ['party']}});
    eq(r.status, 'needs_clarification');
    eq(s.slot(0).confirm_token, '');
    eq(s.slot(0).status, 'clarifying');
  });
  test(kind + ' · applyPatchResponse(error) 记录错误且不发令牌', function () {
    var s = storeWith(kind);
    var req = s.buildPatchRequest(0);
    var r = s.applyPatchResponse(0, req.patchSeq, {ok: false, message: '补丁校验失败'});
    eq(r.status, 'error');
    eq(s.slot(0).error, '补丁校验失败');
    eq(s.slot(0).confirm_token, '');
  });
  test(kind + ' · 过期 seq 响应被忽略', function () {
    var s = storeWith(kind);
    var r1 = s.buildPatchRequest(0);
    var r2 = s.buildPatchRequest(0);
    s.applyPatchResponse(0, r2.patchSeq, {ok: true, status: 'patched', action: draftOf(kind), confirm_token: 'T2'});
    var stale = s.applyPatchResponse(0, r1.patchSeq, {ok: true, status: 'patched', action: draftOf(kind), confirm_token: 'OLD'});
    eq(stale.applied, false);
    eq(s.slot(0).confirm_token, 'T2');
  });
  test(kind + ' · 非 pending seq 响应被忽略', function () {
    var s = storeWith(kind);
    s.buildPatchRequest(0);
    var r = s.applyPatchResponse(0, 999, {ok: true, status: 'patched', action: draftOf(kind), confirm_token: 'X'});
    eq(r.applied, false);
  });
  test(kind + ' · needsConfirmCode 与 risk 一致', function () {
    eq(C.needsConfirmCode({action_draft: draftOf(kind)}), spec.risk === 'L3');
  });
  test(kind + ' · 无令牌不可提交', function () {
    var s = storeWith(kind);
    eq(s.canCommit(0), {ok: false, reason: 'no_token'});
  });
  test(kind + ' · 澄清中不可提交', function () {
    var s = storeWith(kind, null, {clarification: {question: 'q'}});
    var gate = s.canCommit(0);
    eq(gate.ok, false);
    eq(gate.reason, 'needs_clarification');
  });
  test(kind + ' · obsolete 不可提交', function () {
    var s = storeWith(kind);
    s.slot(0).obsolete = true;
    eq(s.canCommit(0), {ok: false, reason: 'obsolete'});
  });
  test(kind + ' · L3 缺确认码不可提交', function () {
    var s = storeWith(kind, {risk: 'L3'});
    s.slot(0).confirm_token = 'T';
    eq(s.canCommit(0), {ok: false, reason: 'confirm_code_required'});
  });
  test(kind + ' · L3 填确认码后可提交', function () {
    var s = storeWith(kind, {risk: 'L3'});
    s.slot(0).confirm_token = 'T';
    s.setConfirmCode(0, 'NO-001');
    eq(s.canCommit(0), {ok: true});
  });
  test(kind + ' · L1 有令牌即可提交', function () {
    var s = storeWith(kind, {risk: 'L1'});
    s.slot(0).confirm_token = 'T';
    eq(s.canCommit(0), {ok: true});
  });
  test(kind + ' · buildCommitRequest 门禁失败返回 error', function () {
    var s = storeWith(kind);
    eq(s.buildCommitRequest(0), {error: 'no_token'});
  });
  test(kind + ' · buildCommitRequest 原样回传已签发草稿（令牌绑定摘要）', function () {
    var s = storeWith(kind, {risk: 'L1'});
    s.slot(0).confirm_token = 'T';
    var req = s.buildCommitRequest(0);
    eq(req.action, s.slot(0).action_draft);          // 摘要必须一致，否则 Gate 判「被篡改」
    eq(req.confirm_token, 'T');
  });
  test(kind + ' · buildCommitRequest 不把令牌塞进 action（令牌单独传递）', function () {
    var s = storeWith(kind, {risk: 'L1'});
    s.slot(0).confirm_token = 'T';
    s.slot(0).action_draft = Object.assign({}, s.slot(0).action_draft, {confirm_token: ''});
    var req = s.buildCommitRequest(0);
    eq(req.action.confirm_token, '');
    eq(req.confirm_token, 'T');
  });
  test(kind + ' · patch/refresh 请求才是零信任剥离', function () {
    var s = storeWith(kind);
    var pr = s.buildPatchRequest(0);
    ['before', 'risk', 'confirm_code', 'diff', 'confirm_token'].forEach(function (k) {
      notOk(Object.prototype.hasOwnProperty.call(pr.action, k), 'patch leaked ' + k);
    });
  });
  test(kind + ' · markCommitted 清空令牌', function () {
    var s = storeWith(kind);
    s.slot(0).confirm_token = 'T';
    s.markCommitted(0, {ok: true, number: 'NO-002'});
    eq(s.slot(0).status, 'committed');
    eq(s.slot(0).confirm_token, '');
  });
  test(kind + ' · markFailed 记录局部失败并作废令牌', function () {
    var s = storeWith(kind);
    s.slot(0).confirm_token = 'T';
    s.markFailed(0, '网络错误');
    eq(s.slot(0).confirm_token, '');
    eq(s.slot(0).partial_failures.length, 1);
  });
  test(kind + ' · retrySlot 标记重试中', function () {
    var s = storeWith(kind);
    ok(s.retrySlot(0));
    ok(s.slot(0).retrying);
  });
  test(kind + ' · toStorage 剥离令牌', function () {
    var s = storeWith(kind);
    var turns = [{kind: 'answer', actions: [draftOf(kind)]}];
    var stored = s.toStorage(turns);
    notOk(JSON.stringify(stored).indexOf('TOKEN-SHOULD-NEVER-LEAK') >= 0);
  });
  test(kind + ' · stripTokens 深层剥离', function () {
    var out = C.stripTokens({a: {b: [{confirm_token: 'x', keep: 1}]}});
    eq(out, {a: {b: [{keep: 1}]}});
  });
  test(kind + ' · stripZeroTrust 丢弃 ops', function () {
    var out = C.stripZeroTrust({kind: kind, ops: {header_ops: []}, before: {}, risk: 'L3'});
    notOk(Object.prototype.hasOwnProperty.call(out, 'ops'));
    notOk(Object.prototype.hasOwnProperty.call(out, 'before'));
  });
  test(kind + ' · refresh 请求在有 ops 时携带 ops', function () {
    var s = storeWith(kind, {ops: {header_ops: [{field: 'remark', value: 'r'}], item_ops: []}});
    var req = s.buildRefreshRequest(0);
    ok(req.action.ops);
    eq(req.action.ops.header_ops.length, 1);
  });
  test(kind + ' · refresh 冲突返回三方对照且不发令牌', function () {
    var s = storeWith(kind);
    var req = s.buildRefreshRequest(0);
    var r = s.applyRefreshResponse(0, req.patchSeq, {ok: true, merge_status: 'conflict_requires_choice',
      conflicts: [{target: 'header', field: 'remark', base: 'a', live_by_other: 'b', yours: 'c'}]});
    eq(r.status, 'conflict_requires_choice');
    eq(s.slot(0).confirm_token, '');
    eq(s.slot(0).conflicts.length, 1);
  });
  test(kind + ' · refresh obsolete 标记失效', function () {
    var s = storeWith(kind);
    var req = s.buildRefreshRequest(0);
    var r = s.applyRefreshResponse(0, req.patchSeq, {ok: false, obsolete: true, merge_status: 'obsolete',
      message: '已被审核'});
    eq(r.status, 'obsolete');
    ok(s.slot(0).obsolete);
  });
  test(kind + ' · refresh auto_merged_disjoint 自动合并', function () {
    var s = storeWith(kind);
    var req = s.buildRefreshRequest(0);
    var r = s.applyRefreshResponse(0, req.patchSeq, {ok: true, merge_status: 'auto_merged_disjoint',
      action: draftOf(kind), confirm_token: 'T3'});
    eq(r.status, 'auto_merged_disjoint');
    eq(s.slot(0).confirm_token, 'T3');
  });
  test(kind + ' · refresh no_concurrent_change 保持干净', function () {
    var s = storeWith(kind);
    var req = s.buildRefreshRequest(0);
    s.applyRefreshResponse(0, req.patchSeq, {ok: true, merge_status: 'no_concurrent_change',
      action: draftOf(kind), confirm_token: 'T4'});
    eq(s.slot(0).merge_status, 'no_concurrent_change');
  });
  test(kind + ' · 冲突未解决不可提交', function () {
    var s = storeWith(kind);
    s.slot(0).confirm_token = 'T';
    s.slot(0).conflicts = [{index: 0, target: 'header', field: 'remark', base: 'a', live_by_other: 'b', yours: 'c', choice: ''}];
    eq(s.canCommit(0), {ok: false, reason: 'conflict_unresolved'});
  });
  test(kind + ' · 冲突全部选择后可提交', function () {
    var s = storeWith(kind, {risk: 'L1'});
    s.slot(0).confirm_token = 'T';
    s.slot(0).conflicts = [{index: 0, target: 'header', field: 'remark', base: 'a', live_by_other: 'b', yours: 'c', choice: ''}];
    s.resolveConflict(0, 0, 'mine');
    ok(s.conflictsResolved(0));
    eq(s.canCommit(0), {ok: true});
  });
  test(kind + ' · resolveConflict(theirs) 丢弃我方表头修改', function () {
    var s = storeWith(kind, {editable_fields: ['remark']});
    s.setField(0, 'remark', '我的备注');
    s.slot(0).conflicts = [{index: 0, target: 'header', field: 'remark', base: '', live_by_other: '他人', yours: '我的备注', choice: ''}];
    s.resolveConflict(0, 0, 'theirs');
    notOk(Object.prototype.hasOwnProperty.call(s.slot(0).edits, 'remark'));
  });
  test(kind + ' · resolveConflict 非法选择被拒', function () {
    var s = storeWith(kind);
    s.slot(0).conflicts = [{index: 0, target: 'header', field: 'remark', choice: ''}];
    eq(s.resolveConflict(0, 0, 'maybe'), {ok: false, reason: 'bad_choice'});
  });
  test(kind + ' · adoptSuggestion 写入 edits 且不自动提交', function () {
    var s = storeWith(kind, {suggestions: [{field: 'party', value: '历史供应商'}]});
    var r = s.adoptSuggestion(0, 0);
    ok(r.ok);
    eq(s.slot(0).edits.party, '历史供应商');
    eq(s.slot(0).confirm_token, '');
  });
  test(kind + ' · chooseCandidate 记录答案', function () {
    var s = storeWith(kind, null, {clarification: {question: 'q', missing_fields: ['party'],
      candidates: ['美宜佳', '沃尔玛']}});
    var r = s.chooseCandidate(0, 1);
    ok(r.ok);
    eq(s.slot(0).answers.party, '沃尔玛');
  });
  test(kind + ' · answerClarification 累积答案', function () {
    var s = storeWith(kind, null, {clarification: {question: 'q', missing_fields: ['party', 'qty']}});
    s.answerClarification(0, 'party', 'A');
    s.answerClarification(0, 'qty', 3);
    eq(s.clarificationEdits(0), {party: 'A', qty: 3});
  });
  test(kind + ' · 多槽位隔离：编辑槽位 0 不影响槽位 1', function () {
    var s = C.createStore([{action_draft: draftOf(kind), kind: kind}, {action_draft: draftOf(kind), kind: kind}]);
    if (!spec.header.length) { return; }
    s.setField(0, spec.header[0], 'only-0');
    notOk(s.slot(1).edits[spec.header[0]]);
  });
  test(kind + ' · removeSlot 重排 slot_index', function () {
    var s = C.createStore([{action_draft: draftOf(kind)}, {action_draft: draftOf(kind)}]);
    s.removeSlot(0);
    eq(s.slot(0).slot_index, 0);
  });
  test(kind + ' · selectSlot 越界返回 false', function () {
    var s = storeWith(kind);
    notOk(s.selectSlot(5));
  });
  test(kind + ' · addSlot 追加并编号', function () {
    var s = storeWith(kind);
    var ns = s.addSlot({action_draft: draftOf(kind)});
    eq(ns.slot_index, 1);
    eq(s.slots().length, 2);
  });
  test(kind + ' · resetEdits 清空全部编辑态', function () {
    var s = storeWith(kind);
    if (spec.header.length) { s.setField(0, spec.header[0], 'v'); }
    s.resetEdits(0);
    eq(Object.keys(s.slot(0).edits).length, 0);
    notOk(s.slot(0).dirty);
  });
  test(kind + ' · 行级：支持 items 的 kind 可新增行', function () {
    var s = storeWith(kind);
    var r = s.addItem(0, {name: '新商品', qty: 1});
    eq(r.ok, spec.items.length > 0);
  });
  test(kind + ' · 行级：不支持 items 的 kind 拒绝新增行', function () {
    if (spec.items.length) { return; }
    var s = storeWith(kind);
    eq(s.addItem(0, {name: 'x'}), {ok: false, reason: 'items_not_supported'});
  });
  test(kind + ' · 行级：ops 类只发 header_ops/item_ops', function () {
    var s = storeWith(kind);
    if (!spec.ops) { return; }
    s.setItemField(0, 11, spec.items[0], 9);
    var edits = s.buildEdits(0);
    ok(edits.item_ops);
    notOk(edits.items);
  });
  test(kind + ' · 行级：非 ops 类发 items 数组', function () {
    var s = storeWith(kind);
    if (spec.ops || !spec.items.length) { return; }
    s.setItemField(0, 11, spec.items[0], 9);
    var edits = s.buildEdits(0);
    if (kind === 'finance.create') {
      ok(Array.isArray(edits.rows));
    } else {
      ok(Array.isArray(edits.items));
    }
  });
  test(kind + ' · 行级：删除行后禁止再编辑该行', function () {
    var s = storeWith(kind);
    if (!spec.items.length) { return; }
    s.deleteItem(0, 11);
    eq(s.setItemField(0, 11, spec.items[0], 5), {ok: false, reason: 'row_deleted'});
  });
  test(kind + ' · 行级：非可编辑行字段被拒', function () {
    var s = storeWith(kind);
    if (!spec.items.length) { return; }
    eq(s.setItemField(0, 11, '__nope__', 1), {ok: false, reason: 'field_not_editable'});
  });
  test(kind + ' · 订阅回调可收到事件', function () {
    var s = storeWith(kind);
    var seen = [];
    var un = s.subscribe(function (evt) { seen.push(evt); });
    s.resetEdits(0);
    un();
    ok(seen.length >= 1);
  });
  test(kind + ' · 持久化后 confirm_token 永不出现', function () {
    var s = storeWith(kind);
    s.slot(0).confirm_token = 'LIVE-TOKEN';
    var json = JSON.stringify(s.toStorage([{kind: 'answer', actions: [s.slot(0).action_draft],
      action_slots: [{slot_index: 0, action_draft: s.slot(0).action_draft}]}]));
    notOk(json.indexOf('LIVE-TOKEN') >= 0);
  });
});

/* ---------- 3. 全局行为 ---------- */
test('makeSlot 默认 status=draft', function () {
  eq(C.makeSlot({action_draft: {kind: 'bill.create'}}, 0).status, 'draft');
});
test('makeSlot 带 clarification 时 status=clarifying', function () {
  eq(C.makeSlot({action_draft: {kind: 'bill.create'}, clarification: {question: 'q'}}, 0).status, 'clarifying');
});
test('makeSlot 非法 status 回落 draft', function () {
  eq(C.makeSlot({action_draft: {kind: 'bill.create'}, status: 'bogus'}, 0).status, 'draft');
});
test('setSlots 重建槽位并重置 activeSlot', function () {
  var s = C.createStore();
  s.setSlots([{action_draft: {kind: 'bill.create'}}, {action_draft: {kind: 'finance.create'}}]);
  eq(s.slots().length, 2);
  eq(s.state.activeSlot, 0);
});
test('空 store 渲染安全（slot 返回 null）', function () { eq(C.createStore().slot(0), null); });
test('stripTokens 保留非令牌字段', function () {
  eq(C.stripTokens({a: 1, confirm_token: 'x', b: {c: 2}}), {a: 1, b: {c: 2}});
});
test('stripTokens 处理数组', function () {
  eq(C.stripTokens([{confirm_token: 'x', y: 1}]), [{y: 1}]);
});
test('stripTokens 深度上限保护', function () {
  var deep = {a: {b: {c: {d: {e: {f: {g: {h: {i: {confirm_token: 'x'}}}}}}}}}};
  ok(C.stripTokens(deep) !== undefined);
});
test('零信任：客户端伪造 risk 不会进入补丁请求', function () {
  var s = C.createStore([{action_draft: {kind: 'bill.update', risk: 'L1', payload: {number: 'N'},
    editable_fields: ['remark']}}]);
  s.setField(0, 'remark', 'x');
  var req = s.buildPatchRequest(0);
  notOk(Object.prototype.hasOwnProperty.call(req.action, 'risk'));
});
test('补丁请求 edits 不含零信任键', function () {
  var s = C.createStore([{action_draft: {kind: 'bill.create', editable_fields: ['party'], payload: {}}}]);
  s.setField(0, 'party', 'A');
  var req = s.buildPatchRequest(0);
  C.ZERO_TRUST_DROPPED_KEYS.forEach(function (k) {
    notOk(Object.prototype.hasOwnProperty.call(req.edits, k), 'edits leaked ' + k);
  });
});
test('多槽位：仅目标槽位重签，其余令牌保留', function () {
  var s = C.createStore([{action_draft: draftOf('bill.create'), kind: 'bill.create'},
    {action_draft: draftOf('finance.create'), kind: 'finance.create'}]);
  s.slot(0).confirm_token = 'T0';
  s.slot(1).confirm_token = 'T1';
  var req = s.buildPatchRequest(1);
  s.applyPatchResponse(1, req.patchSeq, {ok: true, status: 'patched', action: draftOf('finance.create'), confirm_token: 'T1-NEW'});
  eq(s.slot(0).confirm_token, 'T0');
  eq(s.slot(1).confirm_token, 'T1-NEW');
});
test('patchSeq：乱序响应只采纳最新', function () {
  var s = C.createStore([{action_draft: draftOf('bill.create'), kind: 'bill.create'}]);
  var r1 = s.buildPatchRequest(0);
  var r2 = s.buildPatchRequest(0);
  var stale = s.applyPatchResponse(0, r1.patchSeq, {ok: true, status: 'patched', action: draftOf('bill.create'), confirm_token: 'OLD'});
  eq(stale.applied, false);                       // 旧请求的响应被丢弃
  var fresh = s.applyPatchResponse(0, r2.patchSeq, {ok: true, status: 'patched', action: draftOf('bill.create'), confirm_token: 'NEW'});
  eq(fresh.applied, true);
  eq(s.slot(0).confirm_token, 'NEW');
});
test('冲突三方对照字段齐全', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  var req = s.buildRefreshRequest(0);
  s.applyRefreshResponse(0, req.patchSeq, {ok: true, merge_status: 'conflict_requires_choice',
    conflicts: [{target: 'item:11', field: 'qty', base: 1, live_by_other: 2, yours: 3}]});
  var c = s.slot(0).conflicts[0];
  eq([c.target, c.field, c.base, c.live_by_other, c.yours], ['item:11', 'qty', 1, 2, 3]);
});
test('同行冲突采纳最新后移除我方行级修改', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update', {editable_fields: ['remark']}), kind: 'bill.update'}]);
  s.setItemField(0, 11, 'qty', 99);
  s.slot(0).conflicts = [{index: 0, target: 'item:11', field: 'qty', base: 1, live_by_other: 2, yours: 99, choice: ''}];
  s.resolveConflict(0, 0, 'theirs');
  notOk(s.slot(0).itemEdits['11']);
});
test('resolveConflict 空冲突列表返回 no_conflict', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  s.slot(0).conflicts = [];
  eq(s.resolveConflict(0, 3, 'mine'), {ok: false, reason: 'no_conflict'});
});
test('resolveConflict 越界索引被拒', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  s.slot(0).conflicts = [{index: 0, target: 'header', field: 'remark', choice: ''}];
  eq(s.resolveConflict(0, 3, 'mine'), {ok: false, reason: 'bad_index'});
});
test('conflictsResolved 无冲突时为 true', function () {
  var s = C.createStore([{action_draft: draftOf('bill.create'), kind: 'bill.create'}]);
  ok(s.conflictsResolved(0));
});
test('L3 动态确认码：risk 升为 L3 后才要求', function () {
  var s = C.createStore([{action_draft: draftOf('bill.create', {risk: 'L1'}), kind: 'bill.create'}]);
  s.slot(0).confirm_token = 'T';
  ok(s.canCommit(0).ok);
  s.slot(0).action_draft.risk = 'L3';
  eq(s.canCommit(0).reason, 'confirm_code_required');
});
test('confirm_code_required 标记同样触发确认码', function () {
  ok(C.needsConfirmCode({action_draft: {kind: 'bill.create', risk: 'L1', confirm_code_required: true}}));
});
test('setConfirmCode 写入并触发事件', function () {
  var s = C.createStore([{action_draft: draftOf('bill.void'), kind: 'bill.void'}]);
  ok(s.setConfirmCode(0, 'NO-001'));
  eq(s.slot(0).confirm_code, 'NO-001');
});
test('markFailed(retryable=false) 不进局部失败列表', function () {
  var s = C.createStore([{action_draft: draftOf('bill.create'), kind: 'bill.create'}]);
  s.markFailed(0, '致命错误', false);
  eq(s.slot(0).partial_failures.length, 0);
});
test('buildEdits：无编辑时为空对象', function () {
  var s = C.createStore([{action_draft: draftOf('bill.create'), kind: 'bill.create'}]);
  eq(s.buildEdits(0), {});
});
test('buildEdits：ops 类表头 + 行级同时存在', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update', {editable_fields: ['remark']}), kind: 'bill.update'}]);
  s.setField(0, 'remark', 'r');
  s.setItemField(0, 11, 'qty', 5);
  var e = s.buildEdits(0);
  eq(e.header_ops.length, 1);
  eq(e.item_ops.length, 1);
  eq(e.item_ops[0].op, 'update');
});
test('buildEdits：新增行 op=add', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  s.addItem(0, {qty: 2, price: 3});
  var e = s.buildEdits(0);
  eq(e.item_ops[0].op, 'add');
});
test('buildEdits：删除行 op=delete', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  s.deleteItem(0, 11);
  var e = s.buildEdits(0);
  eq(e.item_ops[0].op, 'delete');
});
test('item_ops 行级绑定 id', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  s.setItemField(0, 11, 'qty', 7);
  eq(s.buildEdits(0).item_ops[0].id, '11');
});
test('applyPatchResponse 缺少 action 时报错', function () {
  var s = C.createStore([{action_draft: draftOf('bill.create'), kind: 'bill.create'}]);
  var req = s.buildPatchRequest(0);
  var r = s.applyPatchResponse(0, req.patchSeq, {ok: true, status: 'patched'});
  eq(r.status, 'error');
});
test('applyPatchResponse 同步更新 ops', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  var req = s.buildPatchRequest(0);
  s.applyPatchResponse(0, req.patchSeq, {ok: true, status: 'patched',
    action: draftOf('bill.update', {ops: {header_ops: [{field: 'remark', value: 'r'}], item_ops: []}}),
    confirm_token: 'T'});
  eq(s.slot(0).ops.header_ops.length, 1);
});
test('refresh 后 conflict 清空', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  s.slot(0).conflicts = [{index: 0, choice: ''}];
  var req = s.buildRefreshRequest(0);
  s.applyRefreshResponse(0, req.patchSeq, {ok: true, merge_status: 'no_concurrent_change',
    action: draftOf('bill.update'), confirm_token: 'T'});
  eq(s.slot(0).conflicts, null);
});
test('refresh 过期 seq 被忽略', function () {
  var s = C.createStore([{action_draft: draftOf('bill.update'), kind: 'bill.update'}]);
  var r1 = s.buildRefreshRequest(0);
  var r2 = s.buildRefreshRequest(0);
  s.applyRefreshResponse(0, r2.patchSeq, {ok: true, merge_status: 'no_concurrent_change',
    action: draftOf('bill.update'), confirm_token: 'NEW'});
  var stale = s.applyRefreshResponse(0, r1.patchSeq, {ok: true, merge_status: 'obsolete', obsolete: true});
  eq(stale.applied, false);
  notOk(s.slot(0).obsolete);
});
test('store.subscribe 返回取消函数', function () {
  var s = C.createStore();
  var un = s.subscribe(function () {});
  eq(typeof un, 'function');
  un();
});
test('KIND_SPECS 覆盖全部 14 类', function () {
  C.ACTION_KINDS.forEach(function (k) { ok(C.KIND_SPECS[k], 'missing spec ' + k); });
});
test('ops 类仅 bill.update / finance.update', function () {
  var opsKinds = C.ACTION_KINDS.filter(function (k) { return C.kindSpec(k).ops; });
  eq(opsKinds.sort(), ['bill.update', 'finance.update']);
});
test('L3 类为 bill.void / finance.void', function () {
  var l3 = C.ACTION_KINDS.filter(function (k) { return C.kindSpec(k).risk === 'L3'; });
  eq(l3.sort(), ['bill.void', 'finance.void']);
});
test('HEADER_FIELDS_BILL 含 remark/oper_time', function () {
  ok(C.HEADER_FIELDS_BILL.indexOf('remark') >= 0);
  ok(C.HEADER_FIELDS_BILL.indexOf('oper_time') >= 0);
});
test('HEADER_FIELDS_FINANCE 含 bill_time/total_price', function () {
  ok(C.HEADER_FIELDS_FINANCE.indexOf('bill_time') >= 0);
  ok(C.HEADER_FIELDS_FINANCE.indexOf('total_price') >= 0);
});

console.log(names.join('\n'));
console.log('TOTAL ' + total + ' PASS ' + (total - failed) + ' FAIL ' + failed);
process.exit(failed ? 1 : 0);
