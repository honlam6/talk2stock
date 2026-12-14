#!/usr/bin/env python3
"""WP-5 U2：ActionEditorCore 状态机自动化单测（通过 node 执行）。

- 断言 JS 单测全绿且用例数 ≥ 440（v6 E5 硬门槛）；
- 可选：用 jsdom 对 action_editor.js 做 DOM 冒烟（jsdom 不可用时跳过，不影响门槛）。
"""
import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_TEST = os.path.join(ROOT, "tests", "js", "action_editor_core.test.js")
CORE = os.path.join(ROOT, "app", "web", "action_editor_core.js")
VIEW = os.path.join(ROOT, "app", "web", "action_editor.js")
MIN_CASES = 440


def _node():
    return shutil.which("node")


@unittest.skipUnless(_node(), "node 不可用，跳过 JS 状态机单测")
class ActionEditorCoreTest(unittest.TestCase):
    def test_state_machine_suite_green(self):
        proc = subprocess.run([_node(), JS_TEST], capture_output=True, text=True, timeout=120)
        out = (proc.stdout or "") + (proc.stderr or "")
        m = re.search(r"TOTAL (\d+) PASS (\d+) FAIL (\d+)", out)
        self.assertIsNotNone(m, f"未解析到 TOTAL/PASS/FAIL：\n{out[-2000:]}")
        total, passed, failed = (int(x) for x in m.groups())
        self.assertEqual(failed, 0, "JS 状态机存在失败用例：\n" + "\n".join(
            l for l in out.splitlines() if l.startswith("FAIL")))
        self.assertEqual(passed, total)
        self.assertGreaterEqual(total, MIN_CASES, f"JS 单测用例数 {total} < 门槛 {MIN_CASES}")

    def test_core_and_view_files_exist_and_umd(self):
        self.assertTrue(os.path.exists(CORE))
        self.assertTrue(os.path.exists(VIEW))
        with open(CORE, encoding="utf-8") as f:
            src = f.read()
        self.assertIn("module.exports", src, "core 必须 UMD 导出供 Node 与浏览器共用")
        self.assertIn("stripTokens", src)
        self.assertIn("patchSeq", src)

    def test_no_token_persisted_in_view(self):
        """视图层不得把 confirm_token 写进 localStorage。"""
        with open(VIEW, encoding="utf-8") as f:
            src = f.read()
        with open(CORE, encoding="utf-8") as f:
            core_src = f.read()
        self.assertNotIn("localStorage.setItem('t2s_turns'", src)
        self.assertIn("toStorage", core_src)

    def test_dom_smoke_with_jsdom(self):
        env = dict(os.environ)
        node_paths = [os.path.join(ROOT, "node_modules")]
        cur = ROOT
        for _ in range(4):                      # 向上找 node_modules（worktree 场景）
            cur = os.path.dirname(cur)
            node_paths.append(os.path.join(cur, "node_modules"))
        env["NODE_PATH"] = os.pathsep.join([p for p in node_paths if os.path.isdir(p)])
        try:
            probe = subprocess.run(
                [_node(), "-e", "try{require('jsdom');console.log('OK')}catch(e){console.log('NO')}"],
                capture_output=True, text=True, timeout=60, cwd=ROOT, env=env)
            if "OK" not in (probe.stdout or ""):
                self.skipTest("jsdom 不可用，跳过 DOM 冒烟")
        except Exception:
            self.skipTest("jsdom 探测失败")

        script = """
        const {JSDOM} = require('jsdom');
        const fs = require('fs');
        const dom = new JSDOM('<!doctype html><div id="host"></div>', {runScripts: 'outside-only'});
        global.window = dom.window; global.document = dom.window.document; global.self = dom.window;
        const core = require('%s');
        dom.window.ActionEditorCore = core;
        const viewSrc = fs.readFileSync('%s', 'utf8');
        dom.window.eval(viewSrc);
        const ed = dom.window.ActionEditor.mount(document.getElementById('host'), {
          slots: [{action_draft: {kind: 'bill.create', risk: 'L1', payload: {party: '美宜佳'},
                   editable_fields: ['party', 'remark']}}],
          onPatch: () => Promise.resolve({ok: true, status: 'patched',
            action: {kind: 'bill.create', risk: 'L1', payload: {party: '美宜佳'}}, confirm_token: 'T'}),
          onRefresh: () => Promise.resolve({ok: true, merge_status: 'no_concurrent_change'}),
          onCommit: () => Promise.resolve({ok: true})
        });
        const html = document.getElementById('host').innerHTML;
        console.log(JSON.stringify({hasInput: /ae-input/.test(html), hasRisk: /ae-risk/.test(html),
          hasCommit: /确认执行/.test(html), slots: ed.store.slots().length}));
        """ % (CORE.replace("\\", "/"), VIEW.replace("\\", "/"))
        proc = subprocess.run([_node(), "-e", script], capture_output=True, text=True,
                              timeout=120, cwd=ROOT, env=env)
        out = (proc.stdout or "").strip().splitlines()
        self.assertTrue(out, "DOM 冒烟无输出：" + (proc.stderr or "")[-800:])
        data = json.loads(out[-1])
        self.assertTrue(data["hasInput"])
        self.assertTrue(data["hasRisk"])
        self.assertTrue(data["hasCommit"])
        self.assertEqual(data["slots"], 1)


if __name__ == "__main__":
    unittest.main()
