# -*- coding: utf-8 -*-
"""bootstrap.py —— book-workflow 插件的按工作区自举（每个工作区跑一次）

做三件事（全部幂等，重复跑安全）：
  1. 找 Python ≥3.10 并在 <ws>/.venv 建虚拟环境，装受版本区间锁定的核心依赖 PyYAML + PyMuPDF
  2. 检测用户按需自助下载的可选第三方项目（vendor/README.md）：
     - 若本地已装 vendor/html-css-to-image wheel，则自动装入 .venv（无则跳过）
     - 若本地已装 vendor/dsh-distillation-director，则初始化 <ws>/tools/ 与 <ws>/.dsh/（无则跳过）
  3. 打印体检摘要（核心依赖、可选第三方安装状态、node 可用性）与下一步命令

用法：python3 scripts/bootstrap.py <工作区根>
退出码：0=就绪；2=核心环境错误（带指引）。
本脚本刻意兼容 Python 3.9 语法——它可能被系统 python3 调起，
真正跑产线/桥接的是它建出的 .venv（≥3.10）。
"""
import os
import shutil
import subprocess
import sys

MIN_MAJOR, MIN_MINOR = 3, 10
REQUIRED = [('yaml', 'PyYAML>=6.0,<7'), ('fitz', 'PyMuPDF>=1.24,<2')]
PROBE_TIMEOUT = 30
INSTALL_TIMEOUT = 300
# 可选第三方客户端版本（仅当用户自行下载了 vendor/html-css-to-image 时检查/安装）
HCI_VERSION = '0.4.0'
HCI_WHEEL = 'html_css_to_image-%s-py3-none-any.whl' % HCI_VERSION


def hci_matches(vpy):
    code = ('import sys, html_css_to_image as hci; '
            'sys.exit(getattr(hci, "__version__", None) != %r)' % HCI_VERSION)
    try:
        return subprocess.run([vpy, '-c', code], capture_output=True, timeout=PROBE_TIMEOUT).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def candidate_pythons():
    out = []
    env = (os.environ.get('BW_PYTHON') or '').strip()
    if env:
        out.append(env)
    # Prefer PATH interpreters first for cross-platform portability; fall back to Homebrew paths on macOS.
    for minor in range(14, 9, -1):
        out.append('python3.%d' % minor)
    out.append('python3')
    out.append('/opt/homebrew/bin/python3')
    for minor in range(14, 9, -1):
        out.append('/opt/homebrew/bin/python3.%d' % minor)
    return out


def version_of(cmd):
    try:
        r = subprocess.run([cmd, '-c', 'import sys;print("%d.%d"%sys.version_info[:2])'],
                           capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        if r.returncode == 0:
            return tuple(int(x) for x in r.stdout.strip().split('.'))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def find_python():
    for c in candidate_pythons():
        if os.path.isfile(c) or shutil.which(c):
            v = version_of(c)
            if v and (v[0], v[1]) >= (MIN_MAJOR, MIN_MINOR):
                return os.path.abspath(c) if os.path.isfile(c) else shutil.which(c), v
    return None, None


def main():
    if len(sys.argv) != 2:
        print('用法: python3 scripts/bootstrap.py <工作区根>')
        return 2
    ws = os.path.abspath(sys.argv[1])
    if not os.path.isdir(ws):
        print('🔴 工作区目录不存在：%s' % ws)
        return 2
    here = os.path.dirname(os.path.abspath(__file__))
    plugin = os.path.dirname(here)

    vpy = os.path.join(ws, '.venv', 'bin', 'python')
    py, v = find_python()
    if not py:
        print('🔴 未找到 Python ≥%d.%d —— 请安装 Python ≥3.10 或设 BW_PYTHON 指向解释器'
              % (MIN_MAJOR, MIN_MINOR))
        return 2
    if not os.path.isfile(vpy):
        print('▶ 用 %s（%d.%d）建 .venv …' % (py, v[0], v[1]))
        r = subprocess.run([py, '-m', 'venv', os.path.join(ws, '.venv')], timeout=INSTALL_TIMEOUT)
        if r.returncode != 0:
            print('🔴 venv 创建失败（rc=%d）' % r.returncode)
            return 2
    miss = []
    for mod, pkg in REQUIRED:
        r = subprocess.run([vpy, '-c', 'import %s' % mod], capture_output=True, timeout=PROBE_TIMEOUT)
        if r.returncode != 0:
            miss.append(pkg)
    if miss:
        print('▶ 安装核心依赖：%s …' % '、'.join(miss))
        r = subprocess.run([os.path.join(ws, '.venv', 'bin', 'pip'), 'install',
                            '--quiet', '--disable-pip-version-check'] + miss,
                           timeout=INSTALL_TIMEOUT)
        if r.returncode != 0:
            print('🔴 依赖安装失败：%s' % '、'.join(miss))
            return 2

    hci_status = '未安装（可选，按需见 vendor/README.md）'
    if hci_matches(vpy):
        hci_status = '已安装 %s（可选）' % HCI_VERSION
    else:
        wheel = os.path.join(plugin, 'vendor', 'html-css-to-image', 'dist', HCI_WHEEL)
        if os.path.isfile(wheel):
            print('▶ 安装本地可选 html-css-to-image %s …' % HCI_VERSION)
            r = subprocess.run([os.path.join(ws, '.venv', 'bin', 'pip'), 'install',
                                '--quiet', '--disable-pip-version-check', wheel],
                               timeout=INSTALL_TIMEOUT)
            if r.returncode != 0 or not hci_matches(vpy):
                print('▲ 可选 html-css-to-image 安装失败（不影响主蒸馏产线）')
            else:
                hci_status = '已安装 %s（可选）' % HCI_VERSION

    cfg = os.path.join(ws, '.dsh', 'gate-kit', 'workspace.json')
    dsh_vendor = os.path.join(plugin, 'vendor', 'dsh-distillation-director')
    init_ws_script = os.path.join(dsh_vendor, 'scripts', 'gates', 'init_workspace.py')
    if not (os.path.isfile(cfg) and os.path.isdir(os.path.join(ws, 'tools'))):
        if os.path.isfile(init_ws_script):
            print('▶ 检测到本地已下载 dsh-distillation-director，装入程序三闸套装 …')
            r = subprocess.run([vpy, init_ws_script, ws, '--plugin', dsh_vendor], timeout=INSTALL_TIMEOUT)
            if r.returncode != 0:
                print('🔴 init_workspace 失败（rc=%d）' % r.returncode)
                return 2
    n_tools = len([f for f in os.listdir(os.path.join(ws, 'tools'))
                   if f.endswith('.py')]) if os.path.isdir(os.path.join(ws, 'tools')) else 0
    if n_tools > 0 and os.path.isfile(cfg):
        dsh_status = '已就绪（tools/ 下 %d 个 py 件）' % n_tools
    else:
        dsh_status = '未安装（可选程序三闸，主蒸馏产线不受影响；见 vendor/README.md）'

    cangjie_ok = os.path.isfile(os.path.join(plugin, 'vendor', 'cangjie-skill', 'scripts', 'cangjie.py'))
    svg_ok = os.path.isfile(os.path.join(plugin, 'vendor', 'svg-diagram', 'tools', 'svg-lint', 'bin', 'svg-lint.mjs'))

    node = shutil.which('node')
    print('✔ 工作区就绪：%s' % ws)
    print('   venv python：%s（PyYAML/PyMuPDF 齐）' % vpy)
    print('   可选第三方状态（均由用户按需自行下载，详见 vendor/README.md）：')
    print('     - cangjie-skill（MIT）：%s' % ('已安装' if cangjie_ok else '未安装（可选）'))
    print('     - dsh-distillation-director（AGPL-3.0）：%s' % dsh_status)
    print('     - svg-diagram（MIT）：%s' % ('已安装' if svg_ok else '未安装（可选）'))
    print('     - html-css-to-image（MIT）：%s' % hci_status)
    print('   node：%s%s' % (node or '未找到',
                             '（可用）' if node else '（图件闸 svg-lint 将判不适用）'))
    print('\n下一步（脚本不在工作区内，务必带 --ws）:')
    print('  0.6 新书籍/人物试用线：先读 references/production.md，使用 bridge/production.py init/run/status。')
    print('  production 以 --root 定位私有 pipeline，不覆盖旧状态；实测后由 skill_portfolio.py 交付原包及清单。')
    print('  正式整书作者分身按 skills/book-workflow/SKILL.md 重建思想、叙事与完整范例：')
    print('  思想核查: %s %s --book-dir %s/books/<slug> --source <原文> --ws %s'
          % (vpy, os.path.join(plugin, 'bridge', 'thinking_audit.py'), ws, ws))
    if cangjie_ok and n_tools > 0:
        print('  下列桥接/四闸只用于存在程序 Bundle 的书：')
        print('  桥接: %s %s --book-dir %s/books/<slug> --source <原文> --task <slug> --ws %s'
              % (vpy, os.path.join(plugin, 'bridge', 'cangjie_to_dsh.py'), ws, ws))
        print('  审计: %s %s --task <slug> --ws %s'
              % (vpy, os.path.join(plugin, 'bridge', 'run_audit.py'), ws))
    return 0


if __name__ == '__main__':
    sys.exit(main())
