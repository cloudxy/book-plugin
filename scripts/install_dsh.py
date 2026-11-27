# -*- coding: utf-8 -*-
"""install_dsh.py —— dsh-book-workflow 一键导入安装、动态同步与装机态核验工具。

设计原则：
  蒸馏出的书籍/人物 Skill 一旦安装进入 book-workflow（`books/installed-skills/` 或 `skills/`），
  就成为 book-workflow 的一部分。把 book-workflow 安装到 DSH 后，其中的全部技能与 agent
  （含后续新增/新蒸馏安装的技能与 agent）一并纳入 DSH，无需逐个手配。

支持两条官方 DSH 接入路径（自动探测，也可 `--mode` 显式指定）：
  1. plugin 模式（本机存在 `dsh` CLI 时首选）：
     - 默认 `--link`：直接 `dsh plugin add <book-workflow 源码目录>`，由 `index.js` 在启动与运行时
       动态扫描并监听 `skills/`、`books/installed-skills/`、`.agents/skills/`、`agents/`，
       后续新增任何技能/agent 自动生效。
     - 指定 `--tgz` 或 `--from-tgz`：打包并导入 `.tgz`（可配 `--include-installed` 携带已安装蒸馏 Skill）。
  2. skills 模式（桌面端/Web 端无 `dsh` CLI，沿用 `~/.dsh/skills/` + `~/.dsh/AGENTS.md` 规范）：
     - 动态发现 book-workflow 内全部技能（4 个内置技能 + 全部已安装蒸馏 Skill + 未来新增技能）并同步软链至
       `<DSH_HOME>/skills/`（或 `--ws <工作区>/.dsh/skills/`）；记录托管清单以自动清理失效项，绝不触碰 `ncc*` 等其他技能。
     - 同步更新 `<DSH_HOME>/AGENTS.md` 内受控区块（保留既有 `ncc-workflow` 等内容），声明 `<PLUGIN_ROOT>`、Python 路径与动态发现的 `agents/*.md`。

另提供 `--register-skill <skill_dir> [--slug <name>]`：
  一条命令将新蒸馏完成的 Skill 安装进 book-workflow（`books/installed-skills/` + `.agents/.claude/.grok/skills/`）
  并自动同步到 DSH。

本脚本兼容 Python 3.9+，零第三方依赖。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import pack_dsh  # noqa: E402

PLUGIN_NAME = pack_dsh.PLUGIN_NAME
BUILTIN_SKILLS = pack_dsh.BUILTIN_SKILLS
LEDGER_FILENAME = '.book-workflow-dsh.json'
AGENTS_MD_START = '<!-- book-workflow:start -->'
AGENTS_MD_END = '<!-- book-workflow:end -->'


def detect_dsh_home(explicit=None):
    for cand in (explicit, os.environ.get('DSH_HOME'), os.path.join(os.path.expanduser('~'), '.dsh')):
        if cand:
            return os.path.abspath(os.path.expanduser(cand))
    return os.path.abspath(os.path.join(os.path.expanduser('~'), '.dsh'))


def detect_dsh_bin(explicit=None):
    cands = [explicit, os.environ.get('DSH_BIN'), 'dsh']
    for c in cands:
        if not c:
            continue
        if os.path.sep in c:
            if os.path.isfile(c) and os.access(c, os.X_OK):
                return os.path.abspath(c)
        else:
            hit = shutil.which(c)
            if hit:
                return hit
    return None


def detect_profile_dir(dsh_home, profile=None):
    profiles_root = os.path.join(dsh_home, 'profiles')
    if profile:
        return os.path.join(profiles_root, profile)
    if os.path.isdir(os.path.join(profiles_root, 'web')):
        return os.path.join(profiles_root, 'web')
    if os.path.isdir(profiles_root):
        entries = sorted(d for d in os.listdir(profiles_root)
                         if os.path.isdir(os.path.join(profiles_root, d)))
        if entries:
            return os.path.join(profiles_root, entries[0])
    return os.path.join(profiles_root, 'web')


def target_skills_dir(dsh_home, ws=None):
    if ws:
        return os.path.join(os.path.abspath(ws), '.dsh', 'skills')
    return os.path.join(dsh_home, 'skills')


def _read_json_safe(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _atomic_write_text(path, content):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.pending-', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _write_json(path, data):
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def _is_under_any(target, roots):
    try:
        real_target = os.path.realpath(target)
    except OSError:
        return False
    for r in roots:
        if not r:
            continue
        try:
            real_r = os.path.realpath(r)
            if os.path.commonpath([real_target, real_r]) == real_r:
                return True
        except (OSError, ValueError):
            continue
    return False


def _ledger_path(dsh_home, ws=None):
    base = os.path.join(os.path.abspath(ws), '.dsh') if ws else dsh_home
    return os.path.join(base, LEDGER_FILENAME)


def _render_agents_md_block(repo_dir, skills, agents):
    vpy = os.path.join(repo_dir, '.venv', 'bin', 'python')
    py_hint = vpy if os.path.isfile(vpy) else 'python3'
    builtin = [s['name'] for s in skills if s['builtin']]
    installed = [s['name'] for s in skills if not s['builtin']]
    lines = [
        AGENTS_MD_START,
        '## book-workflow 插件',
        '',
        'book-workflow 安装在 `%s`，其内置技能及已安装进 book-workflow 的蒸馏技能均经 DSH 动态加载（同步命令：`python3 %s/scripts/install_dsh.py`）。' % (repo_dir, repo_dir),
        '',
        '- 内置技能：%s' % ('、'.join('`%s`' % n for n in builtin) or '（无）'),
        '- 已安装蒸馏技能（%d 项）：%s' % (len(installed), '、'.join('`%s`' % n for n in installed) if installed else '（暂无，后续新蒸馏并安装进 book-workflow 后自动纳入）'),
        '- 技能文本中的 `$PLUGIN` 指 `%s`；`skills/`、`commands/`、`bridge/`、`scripts/`、`vendor/` 均在该目录下。' % repo_dir,
        '- 运行本插件 Python 脚本时优先使用 `%s`（Python ≥3.10）。' % py_hint,
    ]
    if agents:
        lines.append('- 已发现自定义 agent（%d 项）：%s；若宿主无专用角色类型，用通用子代理先读 `%s/agents/<name>.md` 再执行。' % (
            len(agents), '、'.join('`%s`' % a['name'] for a in agents), repo_dir))
    lines.append(AGENTS_MD_END)
    return '\n'.join(lines) + '\n'


def sync_dsh_agents_md(dsh_home, repo_dir, skills, agents, remove=False, dry_run=False):
    path = os.path.join(dsh_home, 'AGENTS.md')
    existing = ''
    if os.path.isfile(path):
        with open(path, encoding='utf-8') as f:
            existing = f.read()

    pattern = re.compile(
        re.escape(AGENTS_MD_START) + r'[\s\S]*?' + re.escape(AGENTS_MD_END) + r'\n?',
        re.M,
    )
    if remove:
        if not existing or not pattern.search(existing):
            return {'path': path, 'changed': False}
        updated = pattern.sub('', existing).rstrip() + '\n'
        if not dry_run:
            _atomic_write_text(path, updated)
        return {'path': path, 'changed': True, 'removed': True}

    block = _render_agents_md_block(repo_dir, skills, agents)
    if pattern.search(existing):
        updated = pattern.sub(lambda _: block, existing)
    elif existing.strip():
        updated = existing.rstrip() + '\n\n' + block
    else:
        updated = '# DSH 用户级指令\n\n' + block

    changed = updated != existing
    if changed and not dry_run:
        _atomic_write_text(path, updated)
    return {'path': path, 'changed': changed}


def check_plugin_registration(profile_dir):
    """Check Layer 2 (package.json dependencies + dsh.profile.bundles) and Layer 1 (node_modules)."""
    pj_path = os.path.join(profile_dir, 'package.json')
    manifest = _read_json_safe(pj_path)
    if manifest is None:
        return {
            'status': 'not-applicable',
            'profile_dir': profile_dir,
            'installed_dir': None,
            'in_dependencies': False,
            'in_bundles': False,
            'problems': ['profile package.json 不存在：%s' % pj_path],
        }
    deps = manifest.get('dependencies') or {}
    bundles = ((manifest.get('dsh') or {}).get('profile') or {}).get('bundles') or []
    in_deps = PLUGIN_NAME in deps
    in_bundles = PLUGIN_NAME in bundles
    mod_dir = os.path.join(profile_dir, 'node_modules', PLUGIN_NAME)
    installed_dir = mod_dir if os.path.isdir(mod_dir) else None
    problems = []
    if in_deps and not in_bundles:
        problems.append('dependencies 已含 %s 但 dsh.profile.bundles 缺失（引擎不会装载）；请用 `dsh plugin add` 重装' % PLUGIN_NAME)
    if in_bundles and not in_deps:
        problems.append('dsh.profile.bundles 含 %s 但 dependencies 缺失' % PLUGIN_NAME)
    if (in_deps or in_bundles) and not installed_dir:
        problems.append('profile 已登记 %s 但 node_modules/%s 不存在' % (PLUGIN_NAME, PLUGIN_NAME))
    if installed_dir:
        ok_dir, dir_errs, _ = pack_dsh.verify_plugin_dir(installed_dir)
        if not ok_dir:
            problems.extend('落盘校验失败: %s' % e for e in dir_errs)
    if not in_deps and not in_bundles and not installed_dir:
        status = 'not-installed'
    elif not problems and in_deps and in_bundles and installed_dir:
        status = 'pass'
    else:
        status = 'fail'
    return {
        'status': status,
        'profile_dir': profile_dir,
        'installed_dir': installed_dir,
        'in_dependencies': in_deps,
        'in_bundles': in_bundles,
        'problems': problems,
    }


def check_skills_mount(skills_dir, repo_dir, include_installed=True):
    """Check whether all discovered book-workflow skills are mounted cleanly in skills_dir."""
    expected = pack_dsh.discover_skills(repo_dir, include_installed=include_installed)
    present = []
    missing = []
    broken = []
    for sk in expected:
        mount_name = sk['name']
        dst = os.path.join(skills_dir, mount_name)
        skill_md = os.path.join(dst, 'SKILL.md')
        if os.path.islink(dst):
            real_dst = os.path.realpath(dst)
            if not os.path.isfile(os.path.join(real_dst, 'SKILL.md')):
                broken.append({'name': mount_name, 'path': dst, 'reason': 'broken symlink -> %s' % os.readlink(dst)})
            else:
                present.append({'name': mount_name, 'path': dst, 'mode': 'symlink', 'target': real_dst, 'builtin': sk['builtin']})
        elif os.path.isdir(dst):
            if not os.path.isfile(skill_md):
                broken.append({'name': mount_name, 'path': dst, 'reason': 'directory missing SKILL.md'})
            else:
                present.append({'name': mount_name, 'path': dst, 'mode': 'copy', 'target': dst, 'builtin': sk['builtin']})
        else:
            missing.append(mount_name)

    if broken:
        status = 'fail'
    elif expected and len(present) == len(expected):
        status = 'pass'
    elif present:
        status = 'partial'
    else:
        status = 'not-installed'
    return {
        'status': status,
        'skills_dir': skills_dir,
        'expected_count': len(expected),
        'present': present,
        'missing': missing,
        'broken': broken,
    }


def verify_state(repo_dir, dsh_home, profile=None, ws=None, include_installed=True):
    ok_src, src_errs, src_notes = pack_dsh.verify_plugin_dir(repo_dir)
    profile_dir = detect_profile_dir(dsh_home, profile)
    skills_dir = target_skills_dir(dsh_home, ws)
    plugin_layer = check_plugin_registration(profile_dir)
    skills_layer = check_skills_mount(skills_dir, repo_dir, include_installed=include_installed)
    agents = pack_dsh.discover_agents(repo_dir)
    overall_ok = (
        ok_src
        and plugin_layer['status'] != 'fail'
        and skills_layer['status'] not in ('fail', 'partial')
        and (plugin_layer['status'] == 'pass' or skills_layer['status'] == 'pass')
    )
    return {
        'ok': overall_ok,
        'dsh_bin': detect_dsh_bin(),
        'dsh_home': dsh_home,
        'source_ok': ok_src,
        'source_errors': src_errs,
        'source_notes': src_notes,
        'discovered_skills': [s['name'] for s in pack_dsh.discover_skills(repo_dir, include_installed=include_installed)],
        'discovered_agents': [a['name'] for a in agents],
        'plugin_layer': plugin_layer,
        'skills_layer': skills_layer,
    }


def install_plugin_mode(repo_dir, dsh_bin, dsh_home, profile=None, tgz=None,
                        use_link=False, include_installed=False, dry_run=False):
    if not dsh_bin:
        raise RuntimeError(
            '未找到 `dsh` CLI（已检查 --dsh-bin / DSH_BIN / PATH）。\n'
            '请先安装 DSH CLI，或使用 `--mode skills` 将全部技能同步到 ~/.dsh/skills/。'
        )
    if use_link and tgz:
        raise RuntimeError('--link 与 --tgz 不能同时指定')

    if use_link:
        ok_src, errs, _ = pack_dsh.verify_plugin_dir(repo_dir)
        if not ok_src:
            raise RuntimeError('插件源目录校验失败：\n  - ' + '\n  - '.join(errs))
        target_arg = os.path.abspath(repo_dir)
    elif tgz:
        target_arg = os.path.abspath(tgz)
        ok, errs, _ = pack_dsh.verify_tgz(target_arg, allow_installed_skills=True)
        if not ok:
            raise RuntimeError('指定的 .tgz 未通过校验：\n  - ' + '\n  - '.join(errs))
    elif dry_run:
        with open(os.path.join(repo_dir, 'package.json'), encoding='utf-8') as f:
            ver = json.load(f)['version']
        suffix = '-full' if include_installed else ''
        target_arg = os.path.join(repo_dir, 'dist', '%s-%s%s.tgz' % (PLUGIN_NAME, ver, suffix))
    else:
        info = pack_dsh.pack(repo_dir, include_installed=include_installed)
        target_arg = info['tgz']

    cmd = [dsh_bin, 'plugin', 'add', target_arg]
    if profile:
        cmd.extend(['--profile', profile])
    env = dict(os.environ)
    if dsh_home:
        env['DSH_HOME'] = dsh_home

    if dry_run:
        return {'mode': 'plugin', 'dry_run': True, 'target': target_arg, 'tgz': None if use_link else target_arg, 'command': cmd}

    r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    if r.returncode != 0:
        raise RuntimeError('`%s` 执行失败（rc=%d）：\n%s' % (
            ' '.join(cmd), r.returncode, (r.stderr or r.stdout).strip()))

    profile_dir = detect_profile_dir(dsh_home, profile)
    reg = check_plugin_registration(profile_dir)
    if reg['status'] == 'fail':
        raise RuntimeError('dsh plugin add 返回 0 但装机态复核未通过：\n  - ' + '\n  - '.join(reg['problems']))

    return {
        'mode': 'plugin',
        'dry_run': False,
        'target': target_arg,
        'tgz': None if use_link else target_arg,
        'command': cmd,
        'stdout': r.stdout.strip(),
        'registration': reg,
    }


def _copy_self_contained_plugin(repo_dir, dest_dir, include_installed=True):
    """Copy allowlisted plugin files (+ optionally installed skills) into dest_dir with rollback-safe swap."""
    parent = os.path.dirname(os.path.abspath(dest_dir))
    os.makedirs(parent, exist_ok=True)
    base = os.path.basename(dest_dir)
    tmp_dir = tempfile.mkdtemp(prefix=base + '.tmp.', dir=parent)
    backup_dir = None
    try:
        for rel, abs_f in pack_dsh.collect_files(repo_dir, include_installed=include_installed):
            out_f = os.path.join(tmp_dir, rel)
            os.makedirs(os.path.dirname(out_f), exist_ok=True)
            shutil.copy2(abs_f, out_f)
        if os.path.exists(dest_dir):
            backup_dir = tempfile.mkdtemp(prefix=base + '.bak.', dir=parent)
            os.rmdir(backup_dir)
            os.replace(dest_dir, backup_dir)
        try:
            os.replace(tmp_dir, dest_dir)
        except Exception:
            if backup_dir and os.path.exists(backup_dir) and not os.path.exists(dest_dir):
                os.replace(backup_dir, dest_dir)
                backup_dir = None
            raise
        if backup_dir and os.path.exists(backup_dir):
            shutil.rmtree(backup_dir, ignore_errors=True)
    finally:
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


def install_skills_mode(repo_dir, skills_dir, dsh_home=None, ws=None, copy=False,
                        include_installed=True, sync_agents_md=True, dry_run=False):
    ok_src, errs, _ = pack_dsh.verify_plugin_dir(repo_dir)
    if not ok_src:
        raise RuntimeError('插件源目录校验失败：\n  - ' + '\n  - '.join(errs))

    source_root = repo_dir
    copied_plugin_root = None
    if copy:
        base_home = dsh_home or os.path.dirname(os.path.abspath(skills_dir))
        copied_plugin_root = os.path.join(base_home, 'plugins', PLUGIN_NAME)
        source_root = copied_plugin_root
        if not dry_run:
            os.makedirs(os.path.dirname(copied_plugin_root), exist_ok=True)
            _copy_self_contained_plugin(repo_dir, copied_plugin_root, include_installed=include_installed)

    skills = pack_dsh.discover_skills(source_root if not dry_run else repo_dir, include_installed=include_installed)
    agents = pack_dsh.discover_agents(source_root if not dry_run else repo_dir)
    current_names = [s['name'] for s in skills]

    lpath = _ledger_path(dsh_home or os.path.dirname(os.path.abspath(skills_dir)), ws=ws)
    prev_ledger = _read_json_safe(lpath) or {}
    prev_managed = set(prev_ledger.get('managed_skills') or [])

    pruned = []
    actions = []
    if not dry_run:
        os.makedirs(skills_dir, exist_ok=True)

    # Prune previously managed skills that were removed from book-workflow (never touch unrelated skills!).
    for stale_name in sorted(prev_managed - set(current_names)):
        stale_dst = os.path.join(skills_dir, stale_name)
        if os.path.islink(stale_dst) or os.path.exists(stale_dst):
            if not dry_run:
                if os.path.islink(stale_dst) or os.path.isfile(stale_dst):
                    os.unlink(stale_dst)
                else:
                    shutil.rmtree(stale_dst)
            pruned.append(stale_name)

    known_roots = [repo_dir, source_root, prev_ledger.get('repo_root'), prev_ledger.get('copied_plugin_root')]
    # Preflight unmanaged collision guard before mutating skills_dir.
    for sk in skills:
        mount_name = sk['name']
        dst = os.path.join(skills_dir, mount_name)
        if not (os.path.islink(dst) or os.path.exists(dst)):
            continue
        managed = mount_name in prev_managed
        points_to_known = os.path.islink(dst) and _is_under_any(dst, known_roots)
        if not managed and not points_to_known:
            raise RuntimeError(
                '目标技能路径已存在且不受 book-workflow 托管，拒绝覆盖：%s（请先手动移走或重命名）' % dst
            )

    for sk in skills:
        mount_name = sk['name']
        src = sk['realpath']
        dst = os.path.join(skills_dir, mount_name)
        action = {
            'skill': mount_name,
            'builtin': sk['builtin'],
            'src': src,
            'dst': dst,
            'method': 'copy+symlink' if copy else 'symlink',
        }
        if not dry_run:
            if os.path.islink(dst) or os.path.isfile(dst):
                os.unlink(dst)
            elif os.path.isdir(dst):
                shutil.rmtree(dst)
            os.symlink(src, dst)
        actions.append(action)

    agents_md_result = None
    if sync_agents_md and dsh_home and not ws:
        agents_md_result = sync_dsh_agents_md(
            dsh_home, source_root, skills, agents, remove=False, dry_run=dry_run
        )

    if not dry_run:
        _write_json(lpath, {
            'plugin': PLUGIN_NAME,
            'repo_root': source_root,
            'skills_dir': skills_dir,
            'managed_skills': current_names,
            'managed_agents': [a['name'] for a in agents],
            'copied_plugin_root': copied_plugin_root,
        })

    verified = None if dry_run else check_skills_mount(skills_dir, source_root, include_installed=include_installed)
    if verified and verified['status'] != 'pass':
        raise RuntimeError('技能挂载后核验未通过：%r' % (verified,))
    return {
        'mode': 'skills',
        'dry_run': dry_run,
        'skills_dir': skills_dir,
        'copied_plugin_root': copied_plugin_root,
        'skills_count': len(skills),
        'builtin_count': sum(1 for s in skills if s['builtin']),
        'installed_count': sum(1 for s in skills if not s['builtin']),
        'agents': [a['name'] for a in agents],
        'pruned': pruned,
        'actions': actions,
        'agents_md': agents_md_result,
        'verified': verified,
    }


def register_skill_into_workflow(repo_dir, skill_dir, slug=None, copy_skill=False,
                                 sync_dsh=True, dsh_home=None, dsh_bin=None, profile=None, ws=None, dry_run=False):
    """Install a distilled skill into book-workflow (books/installed-skills + CLI mounts) and auto-sync DSH."""
    repo_dir = os.path.abspath(repo_dir)
    src = os.path.realpath(os.path.abspath(skill_dir))
    skill_md = os.path.join(src, 'SKILL.md')
    if not os.path.isfile(skill_md):
        raise RuntimeError('技能目录缺少 SKILL.md：%s' % src)
    parsed = pack_dsh.parse_skill_frontmatter(skill_md)
    if not parsed:
        raise RuntimeError('SKILL.md frontmatter 缺少合法的 name 或 description：%s' % skill_md)
    fm_name, _ = parsed
    target_slug = slug or fm_name
    if not pack_dsh.SLUG_RE.match(target_slug):
        raise RuntimeError('非法技能名：%r' % target_slug)
    if target_slug in BUILTIN_SKILLS:
        raise RuntimeError('禁止覆盖插件内置技能：%s' % target_slug)

    installed_base = os.path.join(repo_dir, 'books', 'installed-skills')
    installed_dst = os.path.join(installed_base, target_slug)
    mounts = [
        os.path.join(repo_dir, '.agents', 'skills', target_slug),
        os.path.join(repo_dir, '.claude', 'skills', target_slug),
        os.path.join(repo_dir, '.grok', 'skills', target_slug),
    ]
    if not dry_run:
        os.makedirs(installed_base, exist_ok=True)
        if os.path.islink(installed_dst) or os.path.isfile(installed_dst):
            os.unlink(installed_dst)
        elif os.path.isdir(installed_dst):
            shutil.rmtree(installed_dst)
        if copy_skill:
            shutil.copytree(src, installed_dst, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.DS_Store'))
        else:
            os.symlink(src, installed_dst)

        for m in mounts:
            os.makedirs(os.path.dirname(m), exist_ok=True)
            if os.path.islink(m) or os.path.isfile(m):
                os.unlink(m)
            elif os.path.isdir(m):
                shutil.rmtree(m)
            rel_target = os.path.relpath(installed_dst, os.path.dirname(m))
            os.symlink(rel_target, m)

    dsh_sync = None
    plugin_layer = None
    if sync_dsh and dsh_home:
        if dsh_bin or profile:
            profile_dir = detect_profile_dir(dsh_home, profile)
            plugin_layer = check_plugin_registration(profile_dir)
        sdir = target_skills_dir(dsh_home, ws)
        # If DSH skills dir or ledger already exists (or explicit sync requested), sync immediately.
        if os.path.isdir(dsh_home) or ws:
            dsh_sync = install_skills_mode(
                repo_dir, sdir, dsh_home=dsh_home, ws=ws, copy=False,
                include_installed=True, sync_agents_md=True, dry_run=dry_run,
            )

    return {
        'slug': target_slug,
        'frontmatter_name': fm_name,
        'source': src,
        'installed': installed_dst,
        'mounts': mounts,
        'dry_run': dry_run,
        'dsh_sync': dsh_sync,
        'plugin_layer': plugin_layer,
    }


def uninstall_dsh(mode, dsh_bin, dsh_home, profile=None, ws=None, dry_run=False):
    removed = {'mode': mode, 'dry_run': dry_run, 'plugin': None, 'skills': [], 'copied_plugin_root': None, 'agents_md': None}
    if mode in ('auto', 'plugin') and dsh_bin:
        cmd = [dsh_bin, 'plugin', 'remove', PLUGIN_NAME]
        if profile:
            cmd.extend(['--profile', profile])
        env = dict(os.environ, DSH_HOME=dsh_home)
        if dry_run:
            removed['plugin'] = {'command': cmd, 'dry_run': True}
        else:
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
            removed['plugin'] = {'command': cmd, 'returncode': r.returncode, 'output': (r.stdout + r.stderr).strip()}
    if mode in ('auto', 'skills'):
        sdir = target_skills_dir(dsh_home, ws)
        lpath = _ledger_path(dsh_home, ws=ws)
        ledger = _read_json_safe(lpath) or {}
        ledger_managed = set(ledger.get('managed_skills') or [])
        managed = list(dict.fromkeys(list(BUILTIN_SKILLS) + list(ledger_managed)))
        for name in managed:
            dst = os.path.join(sdir, name)
            if os.path.islink(dst) or os.path.exists(dst):
                # Never delete an unmanaged real directory on uninstall.
                if not os.path.islink(dst) and name not in ledger_managed:
                    continue
                if not dry_run:
                    if os.path.islink(dst) or os.path.isfile(dst):
                        os.unlink(dst)
                    else:
                        shutil.rmtree(dst)
                removed['skills'].append(dst)
        copied_root = os.path.join(dsh_home, 'plugins', PLUGIN_NAME)
        if os.path.isdir(copied_root):
            if not dry_run:
                shutil.rmtree(copied_root)
            removed['copied_plugin_root'] = copied_root
        if not ws:
            removed['agents_md'] = sync_dsh_agents_md(dsh_home, '', [], [], remove=True, dry_run=dry_run)
        if os.path.isfile(lpath) and not dry_run:
            os.unlink(lpath)
    return removed


def main():
    ap = argparse.ArgumentParser(description='dsh-book-workflow 一键导入安装、动态同步与装机态核验')
    ap.add_argument('--root', default=pack_dsh.repo_root(), help='插件仓库根')
    ap.add_argument('--mode', choices=('auto', 'plugin', 'skills'), default='auto',
                    help='安装模式：auto（有 dsh CLI 走 plugin，否则走 skills）、plugin、skills')
    ap.add_argument('--dsh-bin', default=None, help='显式指定 dsh 可执行文件路径')
    ap.add_argument('--home', default=None, help='DSH_HOME 目录（默认 ~/.dsh）')
    ap.add_argument('--profile', default=None, help='DSH profile 名称（默认 web）')
    ap.add_argument('--ws', default=None, help='skills 模式下安装到 <ws>/.dsh/skills/ 而非 <DSH_HOME>/skills/')
    ap.add_argument('--tgz', default=None, help='plugin 模式下直接使用已有 .tgz')
    ap.add_argument('--link', action='store_true', help='plugin 模式下直接链接当前仓库目录（后续新增技能/agent 自动生效）')
    ap.add_argument('--include-installed', action='store_true',
                    help='plugin 打包模式下把已安装蒸馏 Skill 一并打入私人便携包')
    ap.add_argument('--builtin-only', action='store_true',
                    help='skills 模式下仅装入 4 个内置技能（默认同时同步全部已安装进 book-workflow 的蒸馏 Skill）')
    ap.add_argument('--copy', action='store_true', help='skills 模式下复制独立插件副本后再软链')
    ap.add_argument('--no-agents-md', action='store_true', help='skills 模式下不更新 <DSH_HOME>/AGENTS.md 受控区块')
    ap.add_argument('--register-skill', default=None,
                    help='将新蒸馏完成的 Skill 目录安装进 book-workflow 并自动同步到 DSH')
    ap.add_argument('--slug', default=None, help='配合 --register-skill 指定安装目录名（默认取 SKILL.md frontmatter name）')
    ap.add_argument('--bootstrap-ws', default=None, help='安装完成后顺带对目标工作区运行 bootstrap.py')
    ap.add_argument('--verify', action='store_true', help='仅只读核验装机态，不做修改')
    ap.add_argument('--uninstall', action='store_true', help='卸载 dsh-book-workflow（不触碰其他插件/技能）')
    ap.add_argument('--dry-run', action='store_true', help='预览操作但不落盘')
    ap.add_argument('--json', action='store_true', dest='as_json', help='以 JSON 输出结果')
    args = ap.parse_args()

    repo_dir = os.path.abspath(args.root)
    dsh_home = detect_dsh_home(args.home)
    dsh_bin = detect_dsh_bin(args.dsh_bin)
    include_installed_skills = not args.builtin_only

    try:
        if args.register_skill:
            res = register_skill_into_workflow(
                repo_dir, args.register_skill, slug=args.slug, copy_skill=args.copy,
                sync_dsh=True, dsh_home=dsh_home, dsh_bin=dsh_bin, profile=args.profile,
                ws=args.ws, dry_run=args.dry_run,
            )
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print('✔ 已安装蒸馏技能 `%s` 至 book-workflow 并同步 DSH（dry_run=%s）' % (res['slug'], args.dry_run))
                print('  - workflow: %s' % res['installed'])
                if res['dsh_sync']:
                    print('  - DSH skills: %s（共 %d 项）' % (res['dsh_sync']['skills_dir'], res['dsh_sync']['skills_count']))
            return 0

        if args.verify:
            report = verify_state(repo_dir, dsh_home, profile=args.profile, ws=args.ws,
                                  include_installed=include_installed_skills)
            if args.as_json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print('=== dsh-book-workflow 装机态核验 ===')
                print('  DSH_HOME：%s ｜ dsh CLI：%s' % (dsh_home, report['dsh_bin'] or '未找到'))
                print('  插件源：%s ｜ 发现技能 %d 项：%s' % (
                    'PASS' if report['source_ok'] else 'FAIL',
                    len(report['discovered_skills']),
                    ', '.join(report['discovered_skills'])))
                if report['discovered_agents']:
                    print('  发现自定义 agent（%d 项）：%s' % (
                        len(report['discovered_agents']), ', '.join(report['discovered_agents'])))
                print('  ①/② 插件登记层（%s）：%s' % (
                    report['plugin_layer']['profile_dir'], report['plugin_layer']['status']))
                for p in report['plugin_layer']['problems']:
                    print('     - %s' % p)
                print('  ③ 技能目录层（%s）：%s（已装 %d/%d）' % (
                    report['skills_layer']['skills_dir'], report['skills_layer']['status'],
                    len(report['skills_layer']['present']), report['skills_layer']['expected_count']))
                for b in report['skills_layer']['broken']:
                    print('     - %s: %s' % (b['name'], b['reason']))
                print('  结论：%s' % ('✔ 已就绪' if report['ok'] else '⚠ 未完成安装或存在缺陷'))
            return 0 if report['ok'] else 2

        if args.uninstall:
            res = uninstall_dsh(args.mode, dsh_bin, dsh_home, profile=args.profile, ws=args.ws, dry_run=args.dry_run)
            if args.as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print('✔ 卸载完成（dry_run=%s）：移除技能 %d 项' % (args.dry_run, len(res['skills'])))
            return 0

        chosen = args.mode
        if chosen == 'auto':
            chosen = 'plugin' if dsh_bin else 'skills'

        if chosen == 'plugin':
            # Default to live repo link if neither --tgz nor --include-installed is explicitly requested,
            # or use --tgz / pack when distributing archive.
            use_link = args.link or (not args.tgz and not args.include_installed)
            result = install_plugin_mode(
                repo_dir, dsh_bin, dsh_home, profile=args.profile,
                tgz=args.tgz, use_link=use_link,
                include_installed=args.include_installed, dry_run=args.dry_run,
            )
        else:
            sdir = target_skills_dir(dsh_home, args.ws)
            result = install_skills_mode(
                repo_dir, sdir, dsh_home=dsh_home, ws=args.ws, copy=args.copy,
                include_installed=include_installed_skills,
                sync_agents_md=not args.no_agents_md, dry_run=args.dry_run,
            )

        if args.bootstrap_ws and not args.dry_run:
            boot_py = os.path.join(repo_dir, 'scripts', 'bootstrap.py')
            r = subprocess.run([sys.executable, boot_py, os.path.abspath(args.bootstrap_ws)], timeout=300)
            if r.returncode != 0:
                raise RuntimeError('bootstrap.py 失败（rc=%d）' % r.returncode)
            result['bootstrapped_ws'] = os.path.abspath(args.bootstrap_ws)

        if args.as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            if result['mode'] == 'plugin':
                print('✔ 已通过 dsh plugin add 导入安装：%s' % result['target'])
            else:
                print('✔ 已同步 %d 项技能至：%s（内置 %d + 已安装蒸馏技能 %d，dry_run=%s）' % (
                    result['skills_count'], result['skills_dir'],
                    result['builtin_count'], result['installed_count'], args.dry_run))
                for a in result['actions']:
                    tag = '内置' if a['builtin'] else '蒸馏'
                    print('  - [%s] %s -> %s' % (tag, a['dst'], a['src']))
                if result['pruned']:
                    print('  - 已清理移除项：%s' % ', '.join(result['pruned']))
                if result.get('agents_md') and result['agents_md'].get('changed'):
                    print('  - 已更新：%s（受控区块）' % result['agents_md']['path'])
            print('提示：新开 DSH 会话即可使用全部 book-workflow 技能；后续在 book-workflow 内新装技能后运行 `make dsh-install`（或 `--register-skill`）即可自动同步。')
        return 0
    except Exception as e:
        if args.as_json:
            print(json.dumps({'ok': False, 'error': str(e)}, ensure_ascii=False, indent=2))
        else:
            print('🔴 安装失败：%s' % e, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
