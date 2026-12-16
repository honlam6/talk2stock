#!/usr/bin/env python3
"""CI 静态门禁（无网络、无模型、无 ERP）：

用法：
    python3 eval/ci_static_checks.py --mode all
    python3 eval/ci_static_checks.py --mode py     # 全量 py_compile
    python3 eval/ci_static_checks.py --mode js     # node --check 前端内联 JS / 顶层 JS
    python3 eval/ci_static_checks.py --mode grep   # 原生弹框 / data-send 自动提交 grep 门
"""
import argparse
import glob
import os
import py_compile
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "app", "web")
SCAN_DIRS = ("app", "eval", "tests")


def _py_files():
    out = []
    for d in SCAN_DIRS:
        base = os.path.join(ROOT, d)
        for cur, dirs, files in os.walk(base):
            dirs[:] = [x for x in dirs if x != "__pycache__"]
            for fn in files:
                if fn.endswith(".py"):
                    out.append(os.path.join(cur, fn))
    for fn in sorted(glob.glob(os.path.join(ROOT, "*.py"))):
        out.append(fn)
    return sorted(out)


def check_py():
    files = _py_files()
    failed = []
    for path in files:
        try:
            py_compile.compile(path, doraise=True)
        except py_compile.PyCompileError as e:
            failed.append((path, str(e)[:500]))
        except Exception as e:  # noqa: BLE001
            failed.append((path, "%s: %s" % (type(e).__name__, str(e)[:500])))
    print("[py] 编译 %d 个 Python 文件；失败 %d" % (len(files), len(failed)))
    for path, err in failed:
        print("  FAIL", os.path.relpath(path, ROOT), err)
    return not failed


def _web_code_files():
    out = []
    for cur, dirs, files in os.walk(WEB):
        dirs[:] = [x for x in dirs if x != "vendor"]
        for fn in files:
            if fn.endswith((".html", ".js")):
                out.append(os.path.join(cur, fn))
    return sorted(out)


def check_js():
    node = "node"
    if subprocess.run(["which", node], capture_output=True).returncode != 0:
        print("[js] 找不到 node，无法执行 node --check")
        return False
    failed, checked = [], 0
    with tempfile.TemporaryDirectory(prefix="t2s-js-") as tmp:
        for page in sorted(glob.glob(os.path.join(WEB, "*.html"))):
            html = open(page, encoding="utf-8").read()
            scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.S)
            bodies = [s for s in scripts if s.strip()]
            if not bodies:
                continue
            js_path = os.path.join(tmp, os.path.basename(page) + ".js")
            with open(js_path, "w", encoding="utf-8") as f:
                f.write("\n;\n".join(bodies))
            checked += 1
            r = subprocess.run([node, "--check", js_path], capture_output=True, text=True)
            status = "OK" if r.returncode == 0 else "FAIL"
            print("[js] [%s] inline %s" % (status, os.path.relpath(page, ROOT)))
            if r.returncode != 0:
                failed.append((page, (r.stderr or r.stdout)[:500]))
        for js in sorted(glob.glob(os.path.join(WEB, "*.js"))):
            checked += 1
            r = subprocess.run([node, "--check", js], capture_output=True, text=True)
            if r.returncode != 0:
                print("[js] [FAIL] %s" % os.path.relpath(js, ROOT))
                failed.append((js, (r.stderr or r.stdout)[:500]))
        print("[js] node --check 通过 %d/%d；失败 %d" % (checked - len(failed), checked, len(failed)))
        for path, err in failed:
            print("  FAIL", os.path.relpath(path, ROOT), err)
    return not failed


def _strip_comments(text, is_html=False):
    if is_html:
        text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    # 块注释与行注释（保留 URL 中的 ://）
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"(?m)(?<!:)//.*$", "", text)
    return text


def check_grep():
    problems = []
    dialog_re = re.compile(r"(?<![\w$])(prompt|confirm|alert)\s*\(")
    auto_re = [
        (re.compile(r"dataset\.send\b"), "dataset.send 消费 data-send"),
        (re.compile(r"getAttribute\s*\(\s*['\"]data-send['\"]"), "getAttribute('data-send')"),
        (re.compile(r"\[data-send[^\]]*\]"), "[data-send] 选择器"),
        (re.compile(r"data-send\s*=\s*['\"]1['\"]"), "字面量 data-send=\"1\""),
    ]
    for path in _web_code_files():
        raw = open(path, encoding="utf-8").read()
        is_html = path.endswith(".html")
        clean = _strip_comments(raw, is_html=is_html)
        rel = os.path.relpath(path, ROOT)
        for i, line in enumerate(clean.splitlines(), 1):
            m = dialog_re.search(line)
            if m:
                problems.append((rel, i, "原生 %s() 弹框被禁止（应使用自绘 modal）" % m.group(1)))
            for rx, desc in auto_re:
                if rx.search(line):
                    problems.append((rel, i, "疑似 data-send 自动提交：%s" % desc))
            if "data-send" in line and re.search(r"(?:\.click\s*\(|\.send\s*\(|submit\s*\(|autoSend|sendNow)", line):
                problems.append((rel, i, "data-send 与发送/提交调用出现在同一行（疑似自动提交）"))
    print("[grep] 扫描前端文件 %d 个；问题 %d" % (len(_web_code_files()), len(problems)))
    for rel, i, msg in problems:
        print("  FAIL %s:%d %s" % (rel, i, msg))
    return not problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("all", "py", "js", "grep"), default="all")
    args = ap.parse_args()
    results = []
    if args.mode in ("all", "py"):
        results.append(("py", check_py()))
    if args.mode in ("all", "js"):
        results.append(("js", check_js()))
    if args.mode in ("all", "grep"):
        results.append(("grep", check_grep()))
    bad = [n for n, ok in results if not ok]
    print("\n静态门禁汇总：%s" % ("全部通过" if not bad else "失败 " + ",".join(bad)))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
