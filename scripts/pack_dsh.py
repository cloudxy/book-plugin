# -*- coding: utf-8 -*-
"""pack_dsh.py —— 打包并校验 dsh-book-workflow DSH 插件发布包（.tgz）。

支持两种打包模式：
  1. 默认（公开纯净发行包）：严格按白名单打包插件本体（4 个内置技能 + commands/bridge/scripts + vendor 说明清单 + 可选 agents/），
     绝不带入任何第三方开源项目源码（vendor/*/）以及 books/、.work/、tests/、.venv/、__pycache__、.lock、.env 等私有或临时内容；
     可安全发布到 GitHub Release，供任意机器 `dsh plugin add <tgz>` 一键导入。
  2. `--include-installed`（个人全量便携包）：在插件本体之外，把本机已安装进入 book-workflow 的蒸馏 Skill
     （`books/installed-skills/*` 及 `skills/` 下额外技能，仅取 Skill 包自身，不带原始书稿与 pipeline 状态）
     与 `agents/*.md` 一并打包为 `dist/dsh-book-workflow-<version>-full.tgz`，实现跨机一次 `dsh plugin add` 全部就位。

用法：
  python3 scripts/pack_dsh.py                                       # 公开纯净包（dist/dsh-book-workflow-<ver>.tgz）
  python3 scripts/pack_dsh.py --also-latest                         # 同时输出固定别名 dist/dsh-book-workflow.tgz
  python3 scripts/pack_dsh.py --include-installed                   # 含本机已安装蒸馏 Skill 的私人便携包
  python3 scripts/pack_dsh.py --verify-tgz <file.tgz> [--allow-installed]
  python3 scripts/pack_dsh.py --verify-dir <dir> [--allow-installed]

本脚本刻意兼容 Python 3.9+ 且零第三方依赖。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

PLUGIN_NAME = 'dsh-book-workflow'
BUILTIN_SKILLS = ('book-workflow', 'book', 'book-audit', 'book-diagram')

ROOT_FILES = (
    'package.json',
    'cordis.patch.yml',
    'index.js',
    'plugin.json',
    'README.md',
    'AGENTS.md',
    'vendor/README.md',
    'vendor/UPSTREAM.json',
)

INCLUDE_DIRS = (
    'skills/book',
    'skills/book-audit',
    'skills/book-diagram',
    'skills/book-workflow',
    'commands',
    'bridge',
    'scripts',
)

OPTIONAL_DIRS = (
    'agents',
)

VENDOR_ALLOWED_FILES = frozenset({
    'vendor/README.md',
    'vendor/UPSTREAM.json',
})

REQUIRED_FILES = (
    'package.json',
    'cordis.patch.yml',
    'index.js',
    'plugin.json',
    'skills/book-workflow/SKILL.md',
    'skills/book-workflow/references/production.md',
    'skills/book-workflow/references/production-modules.json',
    'skills/book-workflow/references/production-modules-v2.json',
    'skills/book/SKILL.md',
    'skills/book-audit/SKILL.md',
    'skills/book-diagram/SKILL.md',
    'commands/book.md',
    'commands/book-audit.md',
    'commands/book-diagram.md',
    'bridge/production.py',
    'bridge/book_skill_common.py',
    'scripts/bootstrap.py',
    'scripts/pack_dsh.py',
    'scripts/install_dsh.py',
    'vendor/README.md',
    'vendor/UPSTREAM.json',
)

FORBIDDEN_DIR_NAMES = frozenset({
    '__pycache__', '.git', '.venv', 'node_modules', 'books', '.work',
    'tests', '.tests', '.dsh', '.zcode', '.idea', '.video_agent', 'dist',
})

FORBIDDEN_FILE_NAMES = frozenset({
    '.DS_Store', '.lock', '.env', 'worker.json',
})

FORBIDDEN_SUFFIXES = ('.pyc', '.pyo', '.tgz', '.local.json', '.private.json')
SLUG_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _unquote_yaml_scalar(val):
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


def _extract_frontmatter_field(frontmatter, key):
    """Extract a top-level YAML scalar (single-line or > / | block scalar) from frontmatter."""
    lines = frontmatter.splitlines()
    pat = re.compile(r'^%s:\s*(.*)$' % re.escape(key))
    for idx, line in enumerate(lines):
        m = pat.match(line)
        if not m:
            continue
        raw = m.group(1).strip()
        if raw in ('>', '>-', '>+', '|', '|-', '|+'):
            folded = raw.startswith('>')
            block = []
            for cont in lines[idx + 1:]:
                if not cont.strip():
                    block.append('')
                    continue
                if cont[0] in (' ', '\t'):
                    block.append(cont.strip() if folded else cont.lstrip(' \t'))
                    continue
                break
            while block and block[-1] == '':
                block.pop()
            if folded:
                return ' '.join(part for part in block if part).strip()
            return '\n'.join(block).strip()
        return _unquote_yaml_scalar(raw)
    return None


def parse_skill_frontmatter(skill_md_path):
    """Parse name & description from SKILL.md YAML frontmatter; returns (name, description) or None."""
    try:
        with open(skill_md_path, encoding='utf-8') as f:
            txt = f.read()
    except Exception:
        return None
    m = re.match(r'^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)', txt)
    if not m:
        return None
    fm = m.group(1)
    sname = _extract_frontmatter_field(fm, 'name')
    desc = _extract_frontmatter_field(fm, 'description')
    if not sname or not desc:
        return None
    if not SLUG_RE.match(sname) or not desc:
        return None
    return sname, desc


def discover_skills(root, include_installed=True):
    """Discover built-in + (optionally) locally installed distilled skills in book-workflow.

    Returns list of dicts: {name, dir_name, realpath, origin, builtin}.
    """
    root = os.path.abspath(root)
    scan_roots = [(os.path.join(root, 'skills'), 'skills')]
    if include_installed:
        scan_roots.append((os.path.join(root, 'books', 'installed-skills'), 'installed'))
        scan_roots.append((os.path.join(root, '.agents', 'skills'), 'mounted'))

    seen_real = set()
    used_names = set()
    found = []
    for base, origin in scan_roots:
        if not os.path.isdir(base):
            continue
        entries = sorted(os.listdir(base))
        if origin == 'skills':
            entries = ([n for n in BUILTIN_SKILLS if n in entries]
                       + [n for n in entries if n not in BUILTIN_SKILLS])
        for entry in entries:
            if entry.startswith('.'):
                continue
            if origin == 'skills' and not include_installed and entry not in BUILTIN_SKILLS:
                continue
            full = os.path.join(base, entry)
            try:
                real = os.path.realpath(full)
            except OSError:
                continue
            if not os.path.isdir(real) or real in seen_real:
                continue
            skill_md = os.path.join(real, 'SKILL.md')
            if not os.path.isfile(skill_md):
                continue
            parsed = parse_skill_frontmatter(skill_md)
            if not parsed:
                continue
            fm_name, desc = parsed
            reg_name = fm_name
            if reg_name in used_names:
                if SLUG_RE.match(entry) and entry not in used_names:
                    reg_name = entry
                else:
                    continue
            seen_real.add(real)
            used_names.add(reg_name)
            found.append({
                'name': reg_name,
                'frontmatter_name': fm_name,
                'dir_name': entry,
                'description': desc,
                'realpath': real,
                'origin': origin,
                'builtin': (origin == 'skills' and entry in BUILTIN_SKILLS),
            })
    return found


def discover_agents(root):
    """Discover optional agent definitions under agents/*.md or .agents/agents/*.md."""
    root = os.path.abspath(root)
    seen_real = set()
    used_names = set()
    found = []
    for base in (os.path.join(root, 'agents'), os.path.join(root, '.agents', 'agents')):
        if not os.path.isdir(base):
            continue
        for entry in sorted(os.listdir(base)):
            if not entry.endswith('.md') or entry.startswith('.'):
                continue
            full = os.path.join(base, entry)
            real = os.path.realpath(full)
            if not os.path.isfile(real) or real in seen_real:
                continue
            agent_name = entry[:-3].lower()
            try:
                with open(real, encoding='utf-8') as f:
                    raw = f.read()
                fm_m = re.match(r'^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)', raw)
                if fm_m:
                    fm_name = _extract_frontmatter_field(fm_m.group(1), 'name')
                    if fm_name:
                        agent_name = fm_name
            except OSError:
                continue
            if not SLUG_RE.match(agent_name) or agent_name in used_names:
                continue
            seen_real.add(real)
            used_names.add(agent_name)
            found.append({'name': agent_name, 'filename': entry, 'realpath': real})
    return found


def is_forbidden_relpath(relpath, allow_installed_skills=False, is_dir=False):
    """Return a reason string if relpath must NEVER enter a distributed DSH plugin package."""
    raw = relpath.replace('\\', '/')
    if raw.startswith('/'):
        return 'absolute path'
    raw_parts = [p for p in raw.split('/') if p]
    if '..' in raw_parts:
        return 'path traversal'
    norm = raw.lstrip('./').rstrip('/')
    parts = [p for p in norm.split('/') if p]
    if not parts:
        return 'empty path'
    if '..' in parts:
        return 'path traversal'
    if parts[0] == 'tools':
        return 'workspace runtime tools/'
    if parts[0] == 'vendor':
        if is_dir:
            if len(parts) > 1:
                return 'third-party vendor source %s (must not be redistributed)' % norm
        elif norm not in VENDOR_ALLOWED_FILES:
            return 'third-party vendor source %s (must not be redistributed)' % norm
    dir_parts = parts if is_dir else parts[:-1]
    if parts[0] in FORBIDDEN_DIR_NAMES:
        return 'forbidden directory %s' % parts[0]
    for seg in dir_parts:
        if seg in FORBIDDEN_DIR_NAMES:
            return 'forbidden directory %s' % seg
    if not is_dir:
        base = parts[-1]
        if base in FORBIDDEN_FILE_NAMES or (base.startswith('.env.') and base != '.env.example'):
            return 'forbidden file %s' % base
        for suf in FORBIDDEN_SUFFIXES:
            if base.endswith(suf):
                return 'forbidden suffix %s' % suf
    if parts[0] == 'skills' and len(parts) >= 2 and parts[1] not in BUILTIN_SKILLS:
        if not allow_installed_skills:
            return 'non-builtin installed skill skills/%s' % parts[1]
    if parts[0] in ('.agents', '.claude', '.grok'):
        return 'host mount directory %s' % parts[0]
    return None


def _walk_into(abs_dir, rel_prefix, entries, allow_installed_skills=False):
    for cur, dirs, files in os.walk(abs_dir):
        dirs[:] = sorted(d for d in dirs if d not in FORBIDDEN_DIR_NAMES)
        for fname in sorted(files):
            abs_f = os.path.join(cur, fname)
            if os.path.islink(abs_f):
                continue
            sub = os.path.relpath(abs_f, abs_dir).replace('\\', '/')
            rel = '%s/%s' % (rel_prefix, sub)
            if is_forbidden_relpath(rel, allow_installed_skills=allow_installed_skills):
                continue
            entries[rel] = abs_f


def collect_files(root, include_installed=False):
    """Collect sorted (relpath, abspath) pairs strictly under the allowlist.

    When include_installed=True, locally installed distilled skills (books/installed-skills/* etc.)
    are materialized cleanly under skills/<slug>/ (only the skill package files, never raw books).
    """
    entries = {}
    for rel in ROOT_FILES:
        abs_p = os.path.join(root, rel)
        if not os.path.isfile(abs_p):
            raise RuntimeError('missing required root file: %s' % rel)
        entries[rel] = abs_p

    for drel in INCLUDE_DIRS:
        abs_d = os.path.join(root, drel)
        if not os.path.isdir(abs_d):
            raise RuntimeError('missing required directory: %s' % drel)
        _walk_into(abs_d, drel, entries, allow_installed_skills=include_installed)

    for drel in OPTIONAL_DIRS:
        abs_d = os.path.join(root, drel)
        if os.path.isdir(abs_d):
            _walk_into(abs_d, drel, entries, allow_installed_skills=include_installed)

    if include_installed:
        for sk in discover_skills(root, include_installed=True):
            if sk['builtin']:
                continue
            target_slug = sk['dir_name'] if SLUG_RE.match(sk['dir_name']) else sk['name']
            if target_slug in BUILTIN_SKILLS:
                continue
            _walk_into(sk['realpath'], 'skills/%s' % target_slug, entries, allow_installed_skills=True)

    return sorted(entries.items())


def verify_plugin_dir(plugin_dir, require_node=False, allow_installed_skills=True):
    """Verify plugin directory metadata, required files, and live Node ESM import + apply(ctx)."""
    plugin_dir = os.path.abspath(plugin_dir)
    errors = []
    notes = []

    pj_path = os.path.join(plugin_dir, 'package.json')
    if not os.path.isfile(pj_path):
        return False, ['missing package.json'], notes
    try:
        with open(pj_path, encoding='utf-8') as f:
            pkg = json.load(f)
    except Exception as e:
        return False, ['invalid package.json: %s' % e], notes

    if pkg.get('name') != PLUGIN_NAME:
        errors.append('package.json name=%r != %r' % (pkg.get('name'), PLUGIN_NAME))
    version = pkg.get('version')
    if not isinstance(version, str) or not version.strip():
        errors.append('package.json version missing')
    if pkg.get('type') != 'module':
        errors.append('package.json type must be "module"')
    if pkg.get('main') != './index.js':
        errors.append('package.json main must be "./index.js"')
    patch_rel = ((pkg.get('dsh') or {}).get('bundle') or {}).get('patch')
    if patch_rel != './cordis.patch.yml':
        errors.append('package.json dsh.bundle.patch must be "./cordis.patch.yml" (got %r)' % patch_rel)

    for rel_manifest in (
        'plugin.json',
        '.claude-plugin/plugin.json',
        '.zcode-plugin/plugin.json',
    ):
        mpath = os.path.join(plugin_dir, rel_manifest)
        if os.path.isfile(mpath):
            try:
                with open(mpath, encoding='utf-8') as f:
                    mjson = json.load(f)
                if mjson.get('version') != version:
                    errors.append('version mismatch: package.json=%r vs %s=%r' % (version, rel_manifest, mjson.get('version')))
            except Exception as e:
                errors.append('invalid %s: %s' % (rel_manifest, e))

    mkt_path = os.path.join(plugin_dir, '.claude-plugin', 'marketplace.json')
    if os.path.isfile(mkt_path):
        try:
            with open(mkt_path, encoding='utf-8') as f:
                mkt = json.load(f)
            for pitem in (mkt.get('plugins') or []):
                if isinstance(pitem, dict) and pitem.get('version') != version:
                    errors.append(
                        'version mismatch: package.json=%r vs .claude-plugin/marketplace.json=%r'
                        % (version, pitem.get('version'))
                    )
        except Exception as e:
            errors.append('invalid .claude-plugin/marketplace.json: %s' % e)

    patch_path = os.path.join(plugin_dir, 'cordis.patch.yml')
    if not os.path.isfile(patch_path):
        errors.append('missing cordis.patch.yml')
    else:
        with open(patch_path, encoding='utf-8') as f:
            patch_txt = f.read()
        if PLUGIN_NAME not in patch_txt or 'book-workflow' not in patch_txt:
            errors.append('cordis.patch.yml must insert id book-workflow / name %s' % PLUGIN_NAME)

    for rel in REQUIRED_FILES:
        if not os.path.isfile(os.path.join(plugin_dir, rel)):
            errors.append('missing required file: %s' % rel)

    expected_skills = discover_skills(plugin_dir, include_installed=True)
    expected_names = [s['name'] for s in expected_skills]

    node = shutil.which('node')
    idx = os.path.join(plugin_dir, 'index.js')
    if not node:
        if require_node:
            errors.append('node not found in PATH')
        else:
            notes.append('node not found; skipped JS import check')
    elif os.path.isfile(idx):
        rc = subprocess.run([node, '--check', idx], capture_output=True, text=True, timeout=30)
        if rc.returncode != 0:
            errors.append('node --check index.js failed: %s' % (rc.stderr or rc.stdout).strip())
        else:
            smoke_js = (
                "import { pathToFileURL } from 'node:url';\n"
                "import path from 'node:path';\n"
                "import fs from 'node:fs';\n"
                "const mod = await import(pathToFileURL(process.argv[1]).href);\n"
                "if (mod.name !== process.argv[2]) throw new Error('bad name: ' + mod.name);\n"
                "if (!Array.isArray(mod.inject) || !mod.inject.includes('skills')) throw new Error('missing inject skills');\n"
                "if (typeof mod.apply !== 'function') throw new Error('missing apply');\n"
                "const registered = [];\n"
                "let disposed = 0;\n"
                "const cleanup = mod.apply({\n"
                "  skills: {\n"
                "    register(spec) { registered.push(spec); return () => { disposed += 1; }; }\n"
                "  }\n"
                "}, { watch: false });\n"
                "const root = fs.realpathSync(path.dirname(process.argv[1]));\n"
                "const builtins = new Set(['book-workflow', 'book', 'book-audit', 'book-diagram']);\n"
                "for (const s of registered) {\n"
                "  if (!s.name || !s.description || !s.content) throw new Error('incomplete skill: ' + s.name);\n"
                "  if (s.provider !== process.argv[2]) throw new Error('bad provider: ' + s.provider);\n"
                "  const skillMd = path.join(s.resourceBase.path, 'SKILL.md');\n"
                "  if (!fs.existsSync(skillMd)) throw new Error('missing SKILL.md at ' + skillMd);\n"
                "  if (builtins.has(s.name)) {\n"
                "    const derivedRoot = fs.realpathSync(path.resolve(skillMd, '..', '..', '..'));\n"
                "    if (derivedRoot !== root) throw new Error('parents[2] mismatch: ' + derivedRoot + ' !== ' + root);\n"
                "  }\n"
                "}\n"
                "if (typeof cleanup === 'function') cleanup();\n"
                "console.log(JSON.stringify({ names: registered.map(s => s.name), disposed }));\n"
            )
            r = subprocess.run([node, '--input-type=module', '-e', smoke_js, idx, PLUGIN_NAME],
                               capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                errors.append('node ESM import/apply failed: %s' % (r.stderr or r.stdout).strip())
            else:
                try:
                    info = json.loads(r.stdout.strip())
                    reg_names = info.get('names', [])
                    if not set(BUILTIN_SKILLS).issubset(set(reg_names)):
                        errors.append('missing built-in skills in apply(): %r' % (reg_names,))
                    elif not allow_installed_skills and sorted(reg_names) != sorted(BUILTIN_SKILLS):
                        errors.append('unexpected extra skills in public package: %r' % (reg_names,))
                    elif sorted(reg_names) != sorted(expected_names):
                        errors.append('index.js skills %r != discovered %r' % (sorted(reg_names), sorted(expected_names)))
                    elif info.get('disposed') != len(reg_names):
                        errors.append('disposer count mismatch: %r != %d' % (info.get('disposed'), len(reg_names)))
                    else:
                        notes.append('ESM import & apply OK (%d skills): %s' % (len(reg_names), ', '.join(reg_names)))
                except Exception as e:
                    errors.append('invalid node smoke output: %s' % e)

    return len(errors) == 0, errors, notes


def verify_tgz(tgz_path, require_node=False, allow_installed_skills=False):
    """Unpack tgz into an isolated temp directory and run full integrity + forbidden-file + Node checks."""
    tgz_path = os.path.abspath(tgz_path)
    if not os.path.isfile(tgz_path):
        return False, ['tgz not found: %s' % tgz_path], []
    errors = []
    notes = []
    tmp = tempfile.mkdtemp(prefix='dsh-book-workflow-verify-')
    try:
        with tarfile.open(tgz_path, 'r:gz') as tf:
            members = tf.getmembers()
            file_count = 0
            for m in members:
                raw_name = m.name.replace('\\', '/')
                if raw_name.startswith('/') or '..' in [p for p in raw_name.split('/') if p]:
                    errors.append('tar member has unsafe path: %s' % m.name)
                    continue
                name = raw_name.lstrip('./')
                if not (name == 'package' or name.startswith('package/')):
                    errors.append('tar member outside package/: %s' % m.name)
                    continue
                rel = name[len('package/'):] if name.startswith('package/') else ''
                if not rel:
                    continue
                if m.issym() or m.islnk():
                    errors.append('tar archive must not contain symlinks/hardlinks: %s' % rel)
                    continue
                if not (m.isfile() or m.isdir()):
                    errors.append('tar archive contains unsupported special member: %s' % rel)
                    continue
                reason = is_forbidden_relpath(
                    rel, allow_installed_skills=allow_installed_skills, is_dir=m.isdir()
                )
                if reason:
                    errors.append('forbidden tar member %s (%s)' % (rel, reason))
                    continue
                if m.isfile():
                    file_count += 1
            if errors:
                return False, errors, notes
            try:
                tf.extractall(tmp, filter='data')
            except TypeError:
                tf.extractall(tmp)
        pkg_dir = os.path.join(tmp, 'package')
        ok, dir_errors, dir_notes = verify_plugin_dir(
            pkg_dir, require_node=require_node, allow_installed_skills=allow_installed_skills
        )
        errors.extend(dir_errors)
        notes.append('tgz files=%d bytes=%d sha256=%s' % (
            file_count, os.path.getsize(tgz_path), sha256_file(tgz_path)[:16]))
        notes.extend(dir_notes)
        return ok and not errors, errors, notes
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def pack(root, out_path=None, also_latest=False, require_node=False, include_installed=False):
    """Build deterministic npm/DSH .tgz from root and verify the unpacked archive."""
    root = os.path.abspath(root)
    ok_src, src_errors, _ = verify_plugin_dir(root, require_node=require_node, allow_installed_skills=True)
    if not ok_src:
        raise RuntimeError('source validation failed:\n  - ' + '\n  - '.join(src_errors))

    with open(os.path.join(root, 'package.json'), encoding='utf-8') as f:
        pkg = json.load(f)
    version = pkg['version']
    if out_path is None:
        suffix = '-full' if include_installed else ''
        out_path = os.path.join(root, 'dist', '%s-%s%s.tgz' % (PLUGIN_NAME, version, suffix))
    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    files = collect_files(root, include_installed=include_installed)
    tmp_tgz = out_path + '.tmp.%d' % os.getpid()
    try:
        with tarfile.open(tmp_tgz, 'w:gz', format=tarfile.PAX_FORMAT) as tf:
            for rel, abs_f in files:
                st = os.stat(abs_f)
                ti = tarfile.TarInfo(name='package/' + rel)
                ti.size = st.st_size
                ti.mtime = int(st.st_mtime)
                ti.mode = 0o755 if (st.st_mode & stat.S_IXUSR) else 0o644
                ti.uid = 0
                ti.gid = 0
                ti.uname = ''
                ti.gname = ''
                with open(abs_f, 'rb') as fh:
                    tf.addfile(ti, fh)
        os.replace(tmp_tgz, out_path)
    finally:
        if os.path.exists(tmp_tgz):
            os.remove(tmp_tgz)

    ok_tgz, tgz_errors, notes = verify_tgz(
        out_path, require_node=require_node, allow_installed_skills=include_installed
    )
    if not ok_tgz:
        raise RuntimeError('packed archive failed verification:\n  - ' + '\n  - '.join(tgz_errors))

    latest_path = None
    if also_latest:
        alias = '%s-full.tgz' if include_installed else '%s.tgz'
        latest_path = os.path.join(os.path.dirname(out_path), alias % PLUGIN_NAME)
        if os.path.abspath(latest_path) != out_path:
            tmp_latest = latest_path + '.tmp.%d' % os.getpid()
            try:
                shutil.copy2(out_path, tmp_latest)
                os.replace(tmp_latest, latest_path)
            finally:
                if os.path.exists(tmp_latest):
                    os.remove(tmp_latest)

    return {
        'name': PLUGIN_NAME,
        'version': version,
        'include_installed': bool(include_installed),
        'tgz': out_path,
        'latest_tgz': latest_path,
        'files': len(files),
        'bytes': os.path.getsize(out_path),
        'sha256': sha256_file(out_path),
        'notes': notes,
    }


def main():
    ap = argparse.ArgumentParser(description='打包并校验 dsh-book-workflow DSH 插件包（.tgz）')
    ap.add_argument('--root', default=repo_root(), help='插件仓库根（默认当前仓库）')
    ap.add_argument('--out', default=None, help='输出 .tgz 路径')
    ap.add_argument('--also-latest', action='store_true', help='同时输出固定名别名 .tgz')
    ap.add_argument('--include-installed', action='store_true',
                    help='将本机已安装进入 book-workflow 的蒸馏 Skill 一并打入私人便携包（不带原书稿与 pipeline）')
    ap.add_argument('--verify-tgz', default=None, help='只解包校验指定 .tgz')
    ap.add_argument('--verify-dir', default=None, help='只校验指定插件目录')
    ap.add_argument('--allow-installed', action='store_true', help='校验时允许包含额外已安装 Skill')
    ap.add_argument('--require-node', action='store_true', help='无 node 时报错而非跳过 JS 导入检查')
    ap.add_argument('--json', action='store_true', dest='as_json', help='以 JSON 输出结果')
    args = ap.parse_args()

    try:
        if args.verify_dir:
            ok, errs, notes = verify_plugin_dir(
                args.verify_dir, require_node=args.require_node, allow_installed_skills=True
            )
            payload = {'ok': ok, 'dir': os.path.abspath(args.verify_dir), 'errors': errs, 'notes': notes}
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                if ok:
                    print('✔ 插件目录校验通过：%s' % payload['dir'])
                    for n in notes:
                        print('  - %s' % n)
                else:
                    print('🔴 插件目录校验失败：%s' % payload['dir'])
                    for e in errs:
                        print('  - %s' % e)
            return 0 if ok else 1

        if args.verify_tgz:
            ok, errs, notes = verify_tgz(
                args.verify_tgz, require_node=args.require_node, allow_installed_skills=args.allow_installed
            )
            payload = {'ok': ok, 'tgz': os.path.abspath(args.verify_tgz), 'errors': errs, 'notes': notes}
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                if ok:
                    print('✔ DSH 插件包解包校验通过：%s' % payload['tgz'])
                    for n in notes:
                        print('  - %s' % n)
                else:
                    print('🔴 DSH 插件包校验失败：%s' % payload['tgz'])
                    for e in errs:
                        print('  - %s' % e)
            return 0 if ok else 1

        info = pack(
            args.root, out_path=args.out, also_latest=args.also_latest,
            require_node=args.require_node, include_installed=args.include_installed,
        )
        if args.as_json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            kind = '私人全量便携包（含已安装蒸馏 Skill）' if info['include_installed'] else '公开纯净发行包'
            print('✔ 已生成并校验 DSH %s：%s' % (kind, info['tgz']))
            if info['latest_tgz']:
                print('  别名包：%s' % info['latest_tgz'])
            print('  版本：%s ｜ 文件数：%d ｜ 大小：%d B ｜ sha256：%s' % (
                info['version'], info['files'], info['bytes'], info['sha256'][:16]))
            for n in info['notes']:
                print('  - %s' % n)
            print('\n一键导入 DSH：')
            print('  dsh plugin add %s' % info['tgz'])
            print('或直接运行本机一键安装/同步器：')
            print('  python3 scripts/install_dsh.py')
        return 0
    except Exception as e:
        if args.as_json:
            print(json.dumps({'ok': False, 'error': str(e)}, ensure_ascii=False, indent=2))
        else:
            print('🔴 打包/校验失败：%s' % e, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
