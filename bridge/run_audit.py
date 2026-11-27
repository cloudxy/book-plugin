# -*- coding: utf-8 -*-
"""run_audit.py —— 组合流水线的审计入口（判态闸）

对已桥接的任务（.work/<task>/，由 bridge/cangjie_to_dsh.py 生成）依次运行：
  0) build_evidence_pack.py   官方证据包构建件（G-68 的输入）
  1) check_pool_coverage.py   G-66 池覆盖闸（精选条目须落 R 层）
  2) check_anchor_consistency.py  G-67 锚一致性闸（日期×引文须在源文窗口内共现）
  3) check_evidence_closure.py    G-68 证据闭包闸（引用 id 闭包 + 池不漂移）
"""
import argparse
import os
import subprocess
import sys
import time

from book_skill_common import (ContractError, bridge_state, procedure_hash,
                               read_json, resolve_ws as _resolve_ws, slug, source_hashes, write_json)

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

ENV = dict(os.environ, PYTHONWARNINGS='ignore::SyntaxWarning')
GATE_TIMEOUT = 300


def resolve_ws(explicit):
    try:
        return _resolve_ws(explicit)
    except ContractError as exc:
        sys.exit('🔴 %s' % exc)


GATES = [
    ('构建件', 'tools/build_evidence_pack.py', '重跑本入口；仍红则查阶段 3/4 的 id 引用映射'),
    ('G-66 池覆盖', 'tools/check_pool_coverage.py', '回炉 cangjie 阶段 1/1.5（补采候选/复核淘汰），重跑桥接'),
    ('G-67 锚一致', 'tools/check_anchor_consistency.py', '回炉 cangjie 阶段 2（R 层引文/日期锚修正），重跑桥接'),
    ('G-68 证据闭包', 'tools/check_evidence_closure.py', '先重跑本入口（重建证据包）；仍红则查阶段 3/4 id 映射'),
    ('图件（svg）', 'bridge/check_diagrams.py', '按 vendor/svg-diagram/SKILL.md 修图或补引用，重跑本入口'),
]

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser(description='dsh 三闸审计入口（组合流水线判态）')
    ap.add_argument('--task', required=True, help='任务 slug（.work/<task>）')
    ap.add_argument('--ws', default=None, help='工作区根（默认自动解析）')
    a = ap.parse_args()
    try:
        task = slug(a.task)
    except ContractError as exc:
        sys.exit('🔴 非法任务名（拒绝路径穿越）：%s' % exc)
    ws = resolve_ws(a.ws)
    tdir = os.path.join(ws, '.work', task)
    if not os.path.isdir(tdir):
        sys.exit('🔴 任务不存在：%s（先跑 bridge/cangjie_to_dsh.py）' % tdir)
    env = dict(ENV, DSH_DISTILL_ROOT=ws, DSH_WORKSPACE_ROOT=ws)
    try:
        manifest = read_json(os.path.join(tdir, 'bridge-manifest.json'))
        inputs = read_json(os.path.join(tdir, 'bridge-inputs.json'))
        if (inputs.get('valid') is not True
                or inputs.get('source') != source_hashes(manifest['source'])
                or inputs.get('procedures') != procedure_hash(manifest['book_dir'])
                or inputs.get('bridge_state') != bridge_state(tdir)):
            raise ContractError('桥接输入或审计副本已变更，请重新桥接')
    except (ContractError, OSError, KeyError) as exc:
        write_json(os.path.join(tdir, 'audit-result.json'), {'status': 'failed', 'error': str(exc)})
        print('🔴 %s' % exc)
        return 1

    def script_path(script):
        if script.startswith('tools/'):
            return os.path.join(ws, *script.split('/'))
        return os.path.join(HERE, os.path.basename(script))

    results = []
    for label, script, remedy in GATES:
        target_script = script_path(script)
        print('\n' + '═' * 72)
        print('▶ %s —— %s' % (label, script))
        print('═' * 72)
        if not os.path.isfile(target_script):
            print('🔴 缺少闸门脚本：%s（如未安装可选 dsh-distillation-director，见 vendor/README.md）' % target_script)
            results.append((label, 127, remedy))
            continue
        cmd = [sys.executable, target_script, '--task', task]
        try:
            r = subprocess.run(cmd, env=env, cwd=ws, timeout=GATE_TIMEOUT)
            rc = r.returncode
        except subprocess.TimeoutExpired:
            print('🔴 %s 超时（>%ds）' % (label, GATE_TIMEOUT))
            rc = 124
        results.append((label, rc, remedy))

    print('\n' + '─' * 72)
    print('判态（任务：%s）' % task)
    print('─' * 72)
    reds = [(l, rem) for l, rc, rem in results if rc != 0]
    for label, rc, _ in results:
        print('  %s %-12s rc=%d' % ('✔' if rc == 0 else '🔴', label, rc))
    verdict = 'PASS' if not reds else 'FAIL(%d)' % len(reds)
    write_json(os.path.join(tdir, 'audit-result.json'), {
        'status': 'passed' if not reds else 'failed', 'task': task,
        'source': inputs['source'], 'procedures': inputs['procedures'],
        'audit_state': bridge_state(tdir, include_evidence=True),
        'gates': {label: rc for label, rc, _ in results},
    })
    if not reds:
        print('\n结论：✔ 程序四闸放行 —— 可编译程序依赖；整书思想与口吻另需语义及实际回答验收')
    else:
        print('\n结论：🔴 %d 闸红 —— 按下述去向回炉后重跑桥接与本入口：' % len(reds))
        for label, remedy in reds:
            print('  · %s ⇒ %s' % (label, remedy))
    with open(os.path.join(tdir, 'audit-verdict.md'), 'a', encoding='utf-8', newline='\n') as fh:
        fh.write('- %s %s（%s）\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), verdict,
                                     '；'.join('%s rc=%d' % (l, rc) for l, rc, _ in results)))
    return 0 if not reds else 1


if __name__ == '__main__':
    sys.exit(main())
