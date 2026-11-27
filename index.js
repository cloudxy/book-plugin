import { createHash } from 'node:crypto'
import {
  existsSync,
  readdirSync,
  readFileSync,
  realpathSync,
  statSync,
  watch as fsWatch,
} from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const PLUGIN_NAME = 'dsh-book-workflow'
export const BUILTIN_SKILL_NAMES = [
  'book-workflow',
  'book',
  'book-audit',
  'book-diagram',
]

export const PLUGIN_ROOT = realpathSync(fileURLToPath(new URL('./', import.meta.url)))

function unquoteYamlScalar(value) {
  const trimmed = value.trim()
  const first = trimmed.at(0)
  const last = trimmed.at(-1)

  if (trimmed.length >= 2 && first === last && (first === '"' || first === "'")) {
    return trimmed.slice(1, -1)
  }

  return trimmed
}

function extractFrontmatterField(frontmatter, key) {
  const lines = frontmatter.split(/\r?\n/)
  const pattern = new RegExp(`^${key}:\\s*(.*)$`)
  for (let i = 0; i < lines.length; i += 1) {
    const match = lines[i].match(pattern)
    if (!match) continue
    const raw = match[1].trim()
    if (['>', '>-', '>+', '|', '|-', '|+'].includes(raw)) {
      const folded = raw.startsWith('>')
      const block = []
      for (let j = i + 1; j < lines.length; j += 1) {
        const cont = lines[j]
        if (!cont.trim()) {
          block.push('')
          continue
        }
        if (cont.startsWith(' ') || cont.startsWith('\t')) {
          block.push(folded ? cont.trim() : cont.replace(/^[ \t]+/, ''))
          continue
        }
        break
      }
      while (block.length > 0 && block[block.length - 1] === '') {
        block.pop()
      }
      return folded
        ? block.filter(Boolean).join(' ').trim()
        : block.join('\n').trim()
    }
    return unquoteYamlScalar(raw)
  }
  return null
}

function contentDigest(...parts) {
  const h = createHash('sha256')
  for (const part of parts) {
    h.update(String(part ?? ''))
    h.update('\0')
  }
  return h.digest('hex')
}

export function parseSkillMarkdown(markdown) {
  const match = markdown.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)([\s\S]*)$/)
  if (!match) {
    throw new Error('SKILL.md must begin with YAML frontmatter')
  }

  const [, frontmatter, content] = match
  const skillName = extractFrontmatterField(frontmatter, 'name')
  const description = extractFrontmatterField(frontmatter, 'description')

  if (!skillName || !description) {
    throw new Error('SKILL.md frontmatter must contain name and description')
  }

  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(skillName)) {
    throw new Error(`Invalid DSH skill name: ${skillName}`)
  }

  return {
    name: skillName,
    description,
    content,
  }
}

function isValidSlug(value) {
  return /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(value)
}

function safeRealpath(targetPath) {
  try {
    return realpathSync(targetPath)
  } catch {
    return null
  }
}

function safeIsDir(targetPath) {
  try {
    return statSync(targetPath).isDirectory()
  } catch {
    return false
  }
}

function safeIsFile(targetPath) {
  try {
    return statSync(targetPath).isFile()
  } catch {
    return false
  }
}

function listSkillDirs(rootDir) {
  // Priority order:
  // 1. skills/* (built-in 4 skills + any future skills placed directly under skills/)
  // 2. books/installed-skills/* (distilled book/person skills installed into book-workflow)
  // 3. .agents/skills/* (any additional skills mounted into book-workflow)
  const scanRoots = [
    { dir: path.join(rootDir, 'skills'), origin: 'skills' },
    { dir: path.join(rootDir, 'books', 'installed-skills'), origin: 'installed' },
    { dir: path.join(rootDir, '.agents', 'skills'), origin: 'mounted' },
  ]
  const candidates = []
  for (const { dir, origin } of scanRoots) {
    if (!safeIsDir(dir)) continue
    let entries
    try {
      entries = readdirSync(dir).sort()
    } catch {
      continue
    }
    // Put BUILTIN_SKILL_NAMES first in canonical order for skills/
    if (origin === 'skills') {
      const builtinSet = new Set(BUILTIN_SKILL_NAMES)
      entries = [
        ...BUILTIN_SKILL_NAMES.filter((n) => entries.includes(n)),
        ...entries.filter((n) => !builtinSet.has(n)),
      ]
    }
    for (const entry of entries) {
      if (entry.startsWith('.')) continue
      const fullPath = path.join(dir, entry)
      const resolved = safeRealpath(fullPath)
      if (!resolved || !safeIsDir(resolved)) continue
      const skillFile = path.join(resolved, 'SKILL.md')
      if (!safeIsFile(skillFile)) continue
      candidates.push({ entry, fullPath, resolved, skillFile, origin })
    }
  }
  return candidates
}

export function discoverPluginSkills(rootDir = PLUGIN_ROOT) {
  const seenRealpaths = new Set()
  const usedNames = new Set()
  const discovered = []

  for (const item of listSkillDirs(rootDir)) {
    if (seenRealpaths.has(item.resolved)) continue
    let parsed
    try {
      parsed = parseSkillMarkdown(readFileSync(item.skillFile, 'utf8'))
    } catch (err) {
      // Built-in skills must never fail silently; skip malformed optional installed skills cleanly.
      if (item.origin === 'skills' && BUILTIN_SKILL_NAMES.includes(item.entry)) {
        throw err
      }
      continue
    }

    let registerName = parsed.name
    if (usedNames.has(registerName)) {
      if (isValidSlug(item.entry) && !usedNames.has(item.entry)) {
        registerName = item.entry
      } else {
        continue
      }
    }

    seenRealpaths.add(item.resolved)
    usedNames.add(registerName)
    discovered.push({
      name: registerName,
      frontmatterName: parsed.name,
      description: parsed.description,
      content: parsed.content,
      origin: item.origin,
      builtin: item.origin === 'skills' && BUILTIN_SKILL_NAMES.includes(item.entry),
      resourceBase: {
        kind: 'directory',
        path: item.resolved,
      },
    })
  }

  return discovered
}

export function discoverPluginAgents(rootDir = PLUGIN_ROOT) {
  const scanDirs = [
    path.join(rootDir, 'agents'),
    path.join(rootDir, '.agents', 'agents'),
  ]
  const seenRealpaths = new Set()
  const usedNames = new Set()
  const agents = []

  for (const dir of scanDirs) {
    if (!safeIsDir(dir)) continue
    let entries
    try {
      entries = readdirSync(dir).sort()
    } catch {
      continue
    }
    for (const entry of entries) {
      if (!entry.endsWith('.md') || entry.startsWith('.')) continue
      const fullPath = path.join(dir, entry)
      const resolved = safeRealpath(fullPath)
      if (!resolved || !safeIsFile(resolved) || seenRealpaths.has(resolved)) continue
      const raw = readFileSync(resolved, 'utf8')
      const stem = entry.slice(0, -3).toLowerCase()
      let agentName = stem
      let description = ''
      let content = raw
      const fmMatch = raw.match(/^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)([\s\S]*)$/)
      if (fmMatch) {
        const [, fm, body] = fmMatch
        const fmName = extractFrontmatterField(fm, 'name')
        const fmDesc = extractFrontmatterField(fm, 'description')
        if (fmName) agentName = fmName
        if (fmDesc) description = fmDesc
        content = body
      }
      if (!isValidSlug(agentName) || usedNames.has(agentName)) continue
      seenRealpaths.add(resolved)
      usedNames.add(agentName)
      agents.push({
        name: agentName,
        description: description || `book-workflow agent: ${agentName}`,
        content,
        path: resolved,
      })
    }
  }
  return agents
}

export function loadPluginSkills(rootDir = PLUGIN_ROOT) {
  return discoverPluginSkills(rootDir)
}

export const name = PLUGIN_NAME
export const inject = ['skills']

export function apply(ctx, options = {}) {
  const rootDir = options.rootDir ? realpathSync(options.rootDir) : PLUGIN_ROOT
  const enableWatch = options.watch !== false
  const activeSkills = new Map() // name -> { key, dispose }
  const activeAgents = new Map() // name -> { key, dispose }
  const watchers = new Map() // targetDir -> FSWatcher
  let debounceTimer = null

  function registerOneSkill(skill) {
    return ctx.skills.register({
      name: skill.name,
      description: skill.description,
      content: skill.content,
      invocation: {
        modelInvocable: true,
        userInvocable: true,
      },
      provider: PLUGIN_NAME,
      source: 'bundled',
      resourceBase: skill.resourceBase,
    })
  }

  const scheduleSync = () => {
    if (debounceTimer) clearTimeout(debounceTimer)
    debounceTimer = setTimeout(() => {
      debounceTimer = null
      try {
        syncAll()
      } catch {
        // Never crash the host process on transient mid-write filesystem states.
      }
    }, 150)
    if (typeof debounceTimer.unref === 'function') {
      debounceTimer.unref()
    }
  }

  function reconcileWatchers(skillDirs) {
    if (!enableWatch) return
    const desired = new Set([
      path.join(rootDir, 'skills'),
      path.join(rootDir, 'books', 'installed-skills'),
      path.join(rootDir, '.agents', 'skills'),
      path.join(rootDir, 'agents'),
      path.join(rootDir, '.agents', 'agents'),
      ...skillDirs,
    ])
    for (const [dir, w] of watchers.entries()) {
      if (!desired.has(dir) || !existsSync(dir) || !safeIsDir(dir)) {
        try {
          w.close()
        } catch {}
        watchers.delete(dir)
      }
    }
    for (const target of desired) {
      if (watchers.has(target) || !existsSync(target) || !safeIsDir(target)) continue
      try {
        const w = fsWatch(target, { persistent: false }, scheduleSync)
        w.on('error', () => {
          watchers.delete(target)
        })
        watchers.set(target, w)
      } catch {
        // Watching is best-effort; startup scan always succeeds.
      }
    }
  }

  function syncAll() {
    const discoveredSkills = discoverPluginSkills(rootDir)
    const nextSkills = new Map()
    const watchSkillDirs = []
    for (const skill of discoveredSkills) {
      const key = contentDigest(skill.resourceBase.path, skill.description, skill.content)
      nextSkills.set(skill.name, { skill, key })
      watchSkillDirs.push(skill.resourceBase.path)
    }

    // Dispose removed or changed skills
    for (const [skillName, entry] of activeSkills.entries()) {
      const next = nextSkills.get(skillName)
      if (!next || next.key !== entry.key) {
        if (typeof entry.dispose === 'function') entry.dispose()
        activeSkills.delete(skillName)
      }
    }

    // Register new or updated skills
    for (const [skillName, { skill, key }] of nextSkills.entries()) {
      if (activeSkills.has(skillName)) continue
      const dispose = registerOneSkill(skill)
      activeSkills.set(skillName, { key, dispose })
    }

    // If the DSH host exposes an optional agents registry, dynamically sync agents/*.md too.
    if (ctx.agents && typeof ctx.agents.register === 'function') {
      const nextAgents = new Map()
      for (const agent of discoverPluginAgents(rootDir)) {
        const key = contentDigest(agent.path, agent.description, agent.content)
        nextAgents.set(agent.name, { agent, key })
      }
      for (const [agentName, entry] of activeAgents.entries()) {
        const next = nextAgents.get(agentName)
        if (!next || next.key !== entry.key) {
          if (typeof entry.dispose === 'function') entry.dispose()
          activeAgents.delete(agentName)
        }
      }
      for (const [agentName, { agent, key }] of nextAgents.entries()) {
        if (activeAgents.has(agentName)) continue
        const dispose = ctx.agents.register({
          name: agent.name,
          description: agent.description,
          content: agent.content,
          provider: PLUGIN_NAME,
          source: 'bundled',
          resourceBase: { kind: 'directory', path: path.dirname(agent.path) },
        })
        activeAgents.set(agentName, { key, dispose })
      }
    }

    reconcileWatchers(watchSkillDirs)
  }

  syncAll()

  return () => {
    if (debounceTimer) {
      clearTimeout(debounceTimer)
      debounceTimer = null
    }
    for (const w of watchers.values()) {
      try {
        w.close()
      } catch {}
    }
    watchers.clear()
    for (const entry of activeSkills.values()) {
      if (typeof entry.dispose === 'function') entry.dispose()
    }
    activeSkills.clear()
    for (const entry of activeAgents.values()) {
      if (typeof entry.dispose === 'function') entry.dispose()
    }
    activeAgents.clear()
  }
}
