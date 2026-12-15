/* ============================================================
   Talk2Stock · ActionEditor（DOM 视图层，零依赖 R1）
   状态全部托管给 ActionEditorCore；本文件只负责渲染与事件。
   可访问性：aria-label / aria-live / 键盘可达（button + input 原生控件）。
   ============================================================ */
(function (root) {
  'use strict';
  var Core = root.ActionEditorCore || (typeof require === 'function' ? require('./action_editor_core.js') : null);
  if (!Core) { throw new Error('ActionEditorCore 未加载'); }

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

  function money(v) {
    var n = Number(v);
    return isNaN(n) ? '—' : n.toFixed(2);
  }

  function riskBadge(risk) {
    return h('span', {class: 'ae-risk ae-risk-' + String(risk || 'L1').toLowerCase(), text: String(risk || 'L1')});
  }

  function mount(container, opts) {
    opts = opts || {};
    var store = Core.createStore(opts.slots || []);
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

    function say(msg) { live.textContent = msg || ''; }

    var actionsEl = null;      // 当前槽位的操作条（编辑时只局部刷新，避免输入失焦）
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
        nav.appendChild(h('button', {
          class: 'ae-tab' + (on ? ' is-on' : ''), role: 'tab', 'aria-selected': on ? 'true' : 'false',
          'aria-label': '草稿 ' + (i + 1) + '：' + (s.kind || '未知'),
          onclick: function () { store.selectSlot(i); render(); }
        }, [h('span', {class: 'ae-tab-idx', text: String(i + 1)}),
            h('span', {class: 'ae-tab-kind', text: s.kind || '未知'}),
            h('span', {class: 'ae-tab-status', text: s.status})]));
      });
      return nav;
    }

    function renderSlot(s) {
      var d = s.action_draft || {};
      var wrap = h('section', {class: 'ae-slot', 'aria-label': '草稿 ' + (s.slot_index + 1)});
      wrap.appendChild(h('header', {class: 'ae-head'}, [
        h('strong', {class: 'ae-title', text: d.title || d.summary || s.kind || '草稿'}),
        riskBadge(Core.riskOf(d)),
        h('span', {class: 'ae-domain', text: s.domain || ''}),
        h('span', {class: 'ae-status', text: s.status})
      ]));
      if (s.obsolete) {
        wrap.appendChild(h('p', {class: 'ae-obsolete', role: 'alert', text: s.error || '目标已失效'}));
      }
      if (s.clarification) { wrap.appendChild(renderClarification(s)); }
      else { wrap.appendChild(renderFields(s)); }
      if (s.conflicts && s.conflicts.length) { wrap.appendChild(renderConflicts(s)); }
      if (s.error && !s.obsolete) { wrap.appendChild(h('p', {class: 'ae-error', role: 'alert', text: s.error})); }
      if (s.partial_failures && s.partial_failures.length) { wrap.appendChild(renderRetry(s)); }
      actionsEl = renderActions(s);
      wrap.appendChild(actionsEl);
      return wrap;
    }

    function renderFields(s) {
      var d = s.action_draft || {};
      var box = h('div', {class: 'ae-fields'});
      var fields = Core.editableFields(d);
      var payload = d.payload || {};
      if (!fields.length) {
        box.appendChild(h('p', {class: 'ae-note', text: '该草稿无可编辑字段（只读预览）。'}));
      }
      fields.forEach(function (f) {
        var val = (s.edits && Object.prototype.hasOwnProperty.call(s.edits, f)) ? s.edits[f]
          : (payload[f] !== undefined ? payload[f] : '');
        var prov = (d.field_provenance || {})[f];
        var input = h('input', {
          class: 'ae-input', type: 'text', value: val === null || val === undefined ? '' : String(val),
          'aria-label': '字段 ' + f, 'data-field': f,
          oninput: function (e) { store.setField(s.slot_index, f, e.target.value); }
        });
        box.appendChild(h('label', {class: 'ae-field'}, [
          h('span', {class: 'ae-field-name', text: f}),
          input,
          prov ? h('span', {class: 'ae-prov', title: '字段来源', text: prov}) : null
        ]));
      });
      var spec = Core.kindSpec(s.kind);
      if (spec.items && spec.items.length) { box.appendChild(renderItems(s, spec)); }
      if (d.diff && d.diff.length) { box.appendChild(renderDiff(d.diff)); }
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

    function renderItems(s, spec) {
      var d = s.action_draft || {};
      var rows = (d.payload && (d.payload.items || d.payload.rows)) || [];
      var tbl = h('table', {class: 'ae-items', 'aria-label': '行明细'});
      var head = h('tr', {}, [h('th', {text: '行'})].concat(spec.items.map(function (f) { return h('th', {text: f}); })).concat([h('th', {text: '操作'})]));
      tbl.appendChild(h('thead', {}, [head]));
      var tb = h('tbody');
      rows.forEach(function (row, idx) {
        var id = row.id !== undefined ? row.id : idx;
        var tr = h('tr', {'data-item-id': String(id)});
        tr.appendChild(h('td', {text: String(id)}));
        spec.items.forEach(function (f) {
          var cur = (s.itemEdits[String(id)] || {})[f];
          var val = cur !== undefined ? cur : (row[f] !== undefined ? row[f] : '');
          tr.appendChild(h('td', {}, [h('input', {
            class: 'ae-input ae-input-num', type: 'text', value: val === null || val === undefined ? '' : String(val),
            'aria-label': '行 ' + id + ' 字段 ' + f,
            oninput: function (e) { store.setItemField(s.slot_index, id, f, e.target.value); }
          })]));
        });
        tr.appendChild(h('td', {}, [h('button', {
          class: 'ae-btn ae-btn-ghost', type: 'button', 'aria-label': '删除行 ' + id,
          onclick: function () { store.deleteItem(s.slot_index, id); render(); }
        }, ['删除'])]));
        tb.appendChild(tr);
      });
      tbl.appendChild(tb);
      var addBtn = h('button', {
        class: 'ae-btn ae-btn-ghost', type: 'button', 'aria-label': '新增一行',
        onclick: function () {
          var row = {};
          spec.items.forEach(function (f) { row[f] = ''; });
          store.addItem(s.slot_index, row);
          render();
        }
      }, ['＋ 新增行']);
      return h('div', {class: 'ae-items-wrap'}, [tbl, addBtn]);
    }

    function renderDiff(diff) {
      return h('table', {class: 'ae-diff', 'aria-label': '变更预览'}, [
        h('thead', {}, [h('tr', {}, [h('th', {text: '字段'}), h('th', {text: '原值'}), h('th', {text: '新值'})])]),
        h('tbody', {}, diff.map(function (d) {
          return h('tr', {}, [h('td', {text: String(d.field || '')}),
            h('td', {text: String(d.before === undefined ? '' : d.before)}),
            h('td', {text: String(d.after === undefined ? '' : d.after)})]);
        }))
      ]);
    }

    function renderClarification(s) {
      var c = s.clarification || {};
      var box = h('div', {class: 'ae-clarify', role: 'group', 'aria-label': '需要补充信息'});
      box.appendChild(h('p', {class: 'ae-question', text: c.question || '需要补充信息后才能生成草稿'}));
      (c.missing_fields || []).forEach(function (f) {
        box.appendChild(h('label', {class: 'ae-field'}, [
          h('span', {class: 'ae-field-name', text: f}),
          h('input', {
            class: 'ae-input', type: 'text', 'aria-label': '补充 ' + f,
            value: (s.answers || {})[f] === undefined ? '' : String(s.answers[f]),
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
          }, [typeof cand === 'string' ? cand : JSON.stringify(cand)]));
        });
        box.appendChild(cands);
      }
      if ((c.suggestions || []).length) {
        var chips = h('div', {class: 'ae-suggestions', 'aria-label': '历史参考建议（需手动采纳）'});
        c.suggestions.forEach(function (sg, i) {
          chips.appendChild(h('button', {
            class: 'ae-btn ae-btn-chip', type: 'button',
            'aria-label': '采纳建议 ' + (sg.field || sg.name || i),
            onclick: function () { store.adoptSuggestion(s.slot_index, i); say('已采纳建议'); render(); }
          }, ['采纳：' + (sg.field || sg.name || '') + ' = ' + (sg.value !== undefined ? sg.value : sg.suggested)]));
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
          h('span', {class: 'ae-conflict-target', text: c.target + ' · ' + c.field}),
          h('span', {class: 'ae-conflict-base', text: '原值：' + String(c.base)}),
          h('span', {class: 'ae-conflict-live', text: '他人：' + String(c.live_by_other)}),
          h('span', {class: 'ae-conflict-mine', text: '我的：' + String(c.yours)}),
          h('button', {class: 'ae-btn', type: 'button', 'aria-label': '保留我的 ' + c.field,
            onclick: function () { store.resolveConflict(s.slot_index, i, 'mine'); render(); }}, ['保留我的']),
          h('button', {class: 'ae-btn', type: 'button', 'aria-label': '采纳最新 ' + c.field,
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
      var dirty = s.dirty || Object.keys(s.edits || {}).length || Object.keys(s.itemEdits || {}).length
        || s.itemAdds.length || Object.keys(s.itemDeletes || {}).length;
      bar.appendChild(h('button', {
        class: 'ae-btn ae-btn-primary', type: 'button', disabled: !dirty && !s.clarification,
        'aria-label': '应用修改并重新签发',
        onclick: function () { doPatch(s.slot_index); }
      }, ['应用修改']));
      bar.appendChild(h('button', {
        class: 'ae-btn', type: 'button', 'aria-label': '刷新并检查并发冲突',
        onclick: function () { doRefresh(s.slot_index); }
      }, ['刷新/检查冲突']));
      var needCode = Core.needsConfirmCode(s);
      if (needCode) {
        bar.appendChild(h('input', {
          class: 'ae-input ae-confirm-code', type: 'text', 'aria-label': 'L3 确认码',
          placeholder: '输入确认码（单号/批量标识）',
          value: s.confirm_code || '',
          oninput: function (e) { store.setConfirmCode(s.slot_index, e.target.value); }
        }));
      }
      var gate = store.canCommit(s.slot_index);
      bar.appendChild(h('button', {
        class: 'ae-btn ae-btn-danger', type: 'button', disabled: !gate.ok,
        'aria-label': '确认执行写入', title: gate.ok ? '' : ('不可提交：' + gate.reason),
        onclick: function () { doCommit(s.slot_index); }
      }, ['确认执行']));
      return bar;
    }

    function doPatch(i) {
      var req = store.buildPatchRequest(i);
      if (!req) { return; }
      say('正在应用修改…');
      Promise.resolve(handlers.onPatch(req)).then(function (resp) {
        var r = store.applyPatchResponse(i, req.patchSeq, resp);
        say(r.status === 'patched' ? '修改已应用并重新签发' : (r.reason === 'stale' ? '已忽略过期响应' : (r.error || r.status)));
        render();
      }).catch(function (e) { store.markFailed(i, e && e.message); render(); });
    }

    function doRefresh(i) {
      var req = store.buildRefreshRequest(i);
      if (!req) { return; }
      say('正在刷新并检查并发冲突…');
      Promise.resolve(handlers.onRefresh(req)).then(function (resp) {
        var r = store.applyRefreshResponse(i, req.patchSeq, resp);
        say(r.status === Core.MERGE_AUTO ? '他人改动不冲突，已自动合并' :
          (r.status === Core.MERGE_CONFLICT ? '存在同行冲突，请选择' :
            (r.status === Core.MERGE_OBSOLETE ? '目标已失效' : (r.error || r.status))));
        render();
      }).catch(function (e) { store.markFailed(i, e && e.message); render(); });
    }

    function doCommit(i) {
      var gate = store.canCommit(i);
      if (!gate.ok) { say('不可提交：' + gate.reason); return; }
      var req = store.buildCommitRequest(i);
      say('正在提交…');
      Promise.resolve(handlers.onCommit(req)).then(function (resp) {
        if (resp && resp.ok) { store.markCommitted(i, resp); say('已写入 ERP'); }
        else { store.markFailed(i, (resp && resp.message) || '提交失败'); say('提交失败，可刷新后重试'); }
        render();
      }).catch(function (e) { store.markFailed(i, e && e.message); render(); });
    }

    var unsub = store.subscribe(function (evt) {
      /* 输入类事件只刷新操作条（按钮可用态/确认码），不整块重绘，避免打断输入与光标 */
      if (evt === 'edit' || evt === 'edit:item' || evt === 'confirm:code') { refreshActions(); }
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
