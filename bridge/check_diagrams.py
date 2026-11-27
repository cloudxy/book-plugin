# -*- coding: utf-8 -*-
"""check_diagrams.py —— 图件闸（组合流水线第四闸）

对桥接任务对应的书树（books/<slug>/，路径记于 .work/<task>/bridge-manifest.json）：
  1) 引用完整：书树 .md 文件里引用的每个 *.svg 路径都必须存在（多基解析）——缺件 🔴
  2) 孤儿图：书树里存在但未被任何 .md 引用的 .svg ——黄牌警示（不计红）
  3) 风格合规：书树里每个 .svg 过 vendor/svg-diagram 的 svg-lint——error 🔴；
     warning 默认黄牌（--strict 升红；出图规范见 vendor/svg-diagram/SKILL.md）
  4) node 缺失 / 无 manifest / 无图 ⇒ 判"不适用"，rc=0
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

from book_skill_common import ContractError, resolve_ws as _resolve_ws, slug

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

REF_RE = re.compile(r'[\w./-]+\.svg')
SVG_LINT_TIMEOUT = 120


def walk_files(root, exts):
    """os.walk 遍历（含 .cangjie 等点开头目录）。"""
    out = []
    for dirpath, _dirs, files in os.walk(root):
        if '.git' in dirpath.split(os.sep):
            continue
        for f in files:
            if os.path.splitext(f)[1].lower() in exts:
                out.append(os.path.join(dirpath, f))
    return sorted(out)


def resolve_ws(explicit):
    try:
        return _resolve_ws(explicit)
    except ContractError as exc:
        sys.exit('🔴 %s' % exc)


def main():
    ap = argparse.ArgumentParser(description='图件闸：svg 引用完整 + svg-lint 风格合规')
    ap.add_argument('--task', required=True)
    ap.add_argument('--strict', action='store_true', help='svg-lint warning 也计红')
    ap.add_argument('--ws', default=None)
    a = ap.parse_args()
    try:
        task = slug(a.task)
    except ContractError as exc:
        sys.exit('🔴 非法任务名（拒绝路径穿越）：%s' % exc)
    ws = resolve_ws(a.ws)
    tdir = os.path.join(ws, '.work', task)

    mf = os.path.join(tdir, 'bridge-manifest.json')
    if not os.path.isfile(mf):
        print('▲ 无 bridge-manifest.json（非桥接任务）——图件闸不适用')
        return 0
    with open(mf, encoding='utf-8') as fh:
        book_dir = json.loads(fh.read()).get('book_dir', '')
    if not book_dir or not os.path.isdir(book_dir):
        print('🔴 manifest 记录的书目录不存在：%s' % book_dir)
        return 1

    md_files = walk_files(book_dir, {'.md'})
    svg_files = walk_files(book_dir, {'.svg'})
    if not svg_files:
        print('✔ %s：书树无 svg 图件（判不适用——有图时本闸自动生效）' % task)
        return 0

    caps_dir = os.path.join(book_dir, '.cangjie', 'capabilities')
    findings = []
    used = set()
    for mf_path in md_files:
        with open(mf_path, encoding='utf-8', errors='replace') as fh:
            body = fh.read()
        for ref in REF_RE.findall(body):
            for base in (os.path.dirname(mf_path), caps_dir, book_dir):
                cand = os.path.normpath(os.path.join(base, ref))
                if os.path.isfile(cand):
                    used.add(os.path.abspath(cand))
                    break
            else:
                findings.append('引用缺件：%s 引用的 %s 不存在（相对 md 目录/capabilities/书根 均未找到）'
                                % (os.path.relpath(mf_path, book_dir), ref))

    orphans = [f for f in svg_files if os.path.abspath(f) not in used]

    node = shutil.which('node')
    warnings_n = 0

    def _find_linter():
        cands = [os.path.join(ws, 'vendor', 'svg-diagram', 'tools', 'svg-lint', 'bin', 'svg-lint.mjs'),
                 os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              'vendor', 'svg-diagram', 'tools', 'svg-lint', 'bin', 'svg-lint.mjs')]
        return next((c for c in cands if os.path.isfile(c)), None)

    linter = _find_linter()
    if not node:
        print('▲ 未找到 node —— svg-lint 判不适用（装 node 后本项自动生效）；引用完整性检查照常执行')
    elif linter is None:
        findings.append('svg-lint 不在场（$WS/vendor 与插件 vendor 均无）——图件闸无法判风格合规，'
                        '检查插件包完整性')
    else:
        try:
            r = subprocess.run([node, linter, '--json'] + svg_files,
                               capture_output=True, text=True, timeout=SVG_LINT_TIMEOUT)
        except subprocess.TimeoutExpired:
            findings.append('svg-lint 运行超时（>%ds）' % SVG_LINT_TIMEOUT)
            r = None
        if r is not None:
            try:
                rep = json.loads(r.stdout or '{}')
            except ValueError:
                rep = None
            if r.returncode not in (0, 1) or not isinstance(rep, dict):
                findings.append('svg-lint 未能运行（rc=%d，输出不可解析）：%s'
                                % (r.returncode, (r.stderr or '')[:120]))
            elif not rep.get('files'):
                findings.append('svg-lint 未产出任何文件报告（图 %d 件送检）——环境异常，按未跑处理' % len(svg_files))
            else:
                for fentry in rep.get('files', []):
                    errs = [x for x in fentry.get('findings', []) if x.get('severity') == 'error']
                    warns = [x for x in fentry.get('findings', []) if x.get('severity') == 'warning']
                    warnings_n += len(warns)
                    rel = os.path.relpath(fentry['file'], book_dir)
                    if errs:
                        findings.append('svg-lint error ×%d：%s（%s）' % (
                            len(errs), rel, '；'.join(x.get('code', '?') for x in errs[:3])))
                    elif warns and a.strict:
                        findings.append('svg-lint warning ×%d（--strict）：：%s（%s）' % (
                            len(warns), rel, '；'.join(x.get('code', '?') for x in warns[:3])))

    for f in orphans:
        print('⚠ 孤儿图（无 .md 引用）：%s' % os.path.relpath(f, book_dir))
    if warnings_n and not a.strict:
        print('⚠ svg-lint warning ×%d（默认黄牌；--strict 升红）' % warnings_n)

    if findings:
        print('🔴 %s：%d 处' % (task, len(findings)))
        for x in findings[:12]:
            print('   · ' + x)
        print('合计 findings：%d' % len(findings))
        return 1
    print('✔ %s：0 处（图 %d／引用完整／lint error 0%s）' % (
        task, len(svg_files), '／warning %d' % warnings_n if warnings_n else ''))
    return 0


if __name__ == '__main__':
    sys.exit(main())
