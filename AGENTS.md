# AGENTS.md — book-workflow 工作区

book-workflow：知识蒸馏闭环工作流插件，v0.6.0。**双主线：按用途蒸馏书籍/人物 Skill；编排调度完整阅读、综合、复核、实测、恢复与组合清单交付。** 不涉及模型参数训练。正式作者分身继续按既有完整构思、习惯与路径联合重建及验收合同运行。程序能力继续由 cangjie-skill 生成、dsh 三闸+图件闸核验；svg-diagram 负责房规 SVG。html-css-to-image 0.4.0 源码快照 可选，无密钥不调用、不进四闸。本目录是插件开发现场，skills/commands/bridge/vendor 只在这里更新；zcode 经 `~/.zcode/cli/config.json` 的 `plugins.dirs` 直接加载。上游 https://github.com/cloudxy/book-plugin 是唯一共同源；其他机器克隆、注册并 git pull 后开新会话加载更新。

## 目录

```
book-workflow/
├── docs/                   仓库文档，不加载为技能。导航见 docs/README.md
│   └── designs/            思想推演、作者分身设计及验收方法
├── skills/book-workflow/   工作流权威定义（思想/叙事、程序、审计、候选、实测与发布）
├── skills/book*/          book / book-audit / book-diagram 快捷技能，转到 commands/
├── commands/               三个斜杠命令：book（全流程）、book-audit（只审计）、book-diagram（只出图）
├── bridge/                 桥接/审计/构建/产线：production.py / production_lint.py / production_host_ops.py / production_eval.py / host_worker.py / eval_preflight.py；正式路径 thinking_audit.py / build_book_skill.py / eval_book_skill.py 及程序四闸与出图入口
├── scripts/                bootstrap.py（工作区自举）、pack_dsh.py（DSH 插件打包/解包校验）、install_dsh.py（DSH 一键导入安装与装机态核验）
├── vendor/                 仅保留第三方可选开源依赖说明（README.md + UPSTREAM.json），不随仓分发第三方源码（用户按需自行下载）
├── tests/                  本地回归测试与合成夹具（仅本机运行 `make e2e`，不进远端）
├── tools/ .dsh/            闸门套装（bootstrap 装入本工作区的运行件，可重建）
├── books/ .work/           蒸馏产物与审计任务（私有，不进远端）
├── .claude/ .agents/ .grok/ 各 CLI 项目级软链 → 仓内 skills/commands
├── package.json cordis.patch.yml index.js
│                           DSH 插件入口（`dsh-book-workflow`，支持 `dsh plugin add <tgz>` 一键导入）
├── .zcode-plugin/ .claude-plugin/ plugin.json .agents/plugins/marketplace.json
│                           打包清单：zcode / claude+grok / 通用 / codex 市场四种宿主格式
└── Makefile README.md      开发入口（doctor/e2e/dsh-pack/dsh-install/bridge/audit/compile）与工作流文档
```

## 六端接入（共用仓内源文件）

| CLI | 挂载点 | 入口 |
|---|---|---|
| claude | `.claude/skills`、`.claude/commands`（软链） | `/book`、`/book-audit`、`/book-diagram` |
| codex | `AGENTS.md` + `.agents/skills` | `$book`、`$book-audit`、`$book-diagram`、`$book-workflow`；`/skills` 查看 |
| kimi | `AGENTS.md` + `.agents/skills` | `/skill:book`、`/skill:book-audit`、`/skill:book-diagram`、`/skill:book-workflow` |
| grok | `AGENTS.md` + `.grok/skills`（原生入口） | `/book`、`/book-audit`、`/book-diagram`、`/book-workflow` |
| zcode | 本目录（`plugins.dirs` 直注册；其他机器可克隆到 `~/.zcode/local-plugins/book-workflow` 再注册该克隆） | `/book`、`/book-audit`、`/book-diagram` |
| dsh | `package.json` + `cordis.patch.yml` + `index.js`（动态发现并监听内置技能 + `books/installed-skills/` 已安装蒸馏技能 + `agents/*.md`；`make dsh-install` 一键安装同步，`make dsh-pack` / `make dsh-pack-full` 打包 `.tgz` 供 `dsh plugin add`） | `book-workflow`、`book`、`book-audit`、`book-diagram` 及全部已安装蒸馏技能与新增 agent |

项目级入口随仓库存在；在本目录启动相应 CLI 的新会话，完成宿主首次要求的项目信任后即可使用。四端均可直接描述“拆书/蒸馏并审计”，按 `skills/book-workflow/SKILL.md` 执行。Claude 通过 `CLAUDE.md` 引入本文件。更改入口后开新会话刷新发现结果。

Codex 若显示插件命名空间，按 `/skills` 中的完整名称调用，例如 `$book-workflow:book`（本机当前发现名），仍是仓内同一份技能。

快捷技能仅转到 `commands/`；全部命令先读取主技能，再按全流程／只审计／只出图限定范围。解析软链后定位仓库根，不从 `.agents`、`.claude`、`.grok` 挂载路径推算脚本位置。跨工作区使用时，技能会先跑 `scripts/bootstrap.py` 自举目标工作区（幂等）。

## 常用意图

```text
/book 拆《某书》：~/Books/某书.txt
/book 蒸馏这个播客转写稿并审计
/book 继续                    ← 断点续跑（读 books/<slug>/PIPELINE_STATE.md）
/book-audit --task <slug>     ← 只审计已有产物
/book-diagram 给复利能力卡画流程图
```

判态口径：新整书路径先完成思想/叙事来源与独立语义核查，适用的程序 Bundle 再过原四闸；构建私有候选后实跑回答并独立评审，用户口吻审阅完成才发布原候选。待运行/待复核不得写通过。四闸全绿只放行程序依赖编译，不能证明整书思想与口吻已验收。程序红项沿原映射回炉；思想、表达或范例红项定向修对应来源。完整流程见 [README.md](README.md) 与 `skills/book-workflow/SKILL.md`。

0.6 试用线（兼容 0.5.0/0.5.2 旧任务）按 `skills/book-workflow/references/production.md`，默认使用 `skills/book-workflow/references/production-modules-v2.json`（`production-modules.json` 冻结保兼容）：`bridge/production.py` 负责任务执行、分块、双轨增量复核与状态，`production_lint.py` 负责零模型调用前置质量闸门，`production_host_ops.py` 提供官方宿主协助批量领取/试校验/回收/续租协议，`distill_skill.py` 构建按用途的单入口包，`production_eval.py` 留真实应用预检、并发评测与独立评审，`skill_portfolio.py` 交付被测原包和中立清单，`eval_preflight.py` 为 L3 评测提供独立静态覆盖预检（不改 `LEGACY_ENGINE`）。`books/<slug>/pipeline/state.json` 是新线状态源；不覆盖旧 `PIPELINE_STATE.md`，不把试用通过或笔记导出当成正式分身通过。全文读取必需，逐字锚点在新线可选。旧素材实验脚本保留兼容，不作为 Skill 产线完成证据。

## 维护纪律

- **单一事实源**：skills/commands/bridge/vendor 只在本目录改；五端挂载点全是软链或清单，改完即更新，无副本同步。
- **同步走 GitHub**：上游 `cloudxy/book-plugin`；改动 `git pull → commit → push`（pre-commit 钩子兜底拦截私有内容）。其他机器是否克隆、克隆到哪里，由各机器自定。
- **第三方可选依赖管理**：本仓库**不直接存放或分发**任何第三方开源项目源码，`vendor/` 仅保留 `vendor/README.md`（安装指引）与 `vendor/UPSTREAM.json`（参考提交与协议清单）；使用者审阅许可证后自行决定是否下载到 `vendor/<名>/`（已被 `.gitignore`/`.zcodeignore`/`.githooks/pre-commit` 忽略并拦截）。更新参考版本时同步 `vendor/UPSTREAM.json` 与 `vendor/README.md`，运行 `make doctor && make e2e` 回归。
- **回归**：`make e2e`（unittest discover 全量：闸门 e2e + thinking/persona/pipeline/production/vendor 合同 + 覆盖映射闸）+ `make doctor`。合成结构测试不能冒充真实书籍或人物 Skill 的效果通过；真实产物及验收记录留私有目录。测试分层、不变量与决策记录见 [docs/designs/testing/test-architecture.md](docs/designs/testing/test-architecture.md)；新增 bridge 模块须同步 `tests/COVERAGE.md`，否则 `make e2e` 红。

### 第三方可选项目说明（不随仓分发，见 `vendor/README.md`）

| 第三方项目 | 许可证 | 边界（均由用户自行决定是否下载） |
|---|---|---|
| cangjie-skill | MIT | 可选：仅为含可执行程序/流程的书籍生成程序能力 Bundle；不装不影响主蒸馏产线 |
| svg-diagram | MIT | 可选：`/book-diagram` 房规与 `svg-lint`；不装不影响主蒸馏产线 |
| dsh-distillation-director | **AGPL-3.0-or-later** | 可选：程序能力三闸；**不随仓分发其源码**，用户若需使用请按 `vendor/README.md` 自行下载并通过独立进程级调用组合 |
| html-css-to-image | MIT | 可选：书树外 HTML/CSS 栅格出图客户端；未安装或无密钥时不调用、不进四闸 |

## 私有内容与第三方源码守卫（硬约束）

书稿原文、蒸馏产物、已安装到项目中的蒸馏 Skill、本地测试目录、本地打包件、第三方开源依赖源码、本机配置与审计任务均**不进远端仓库**：`books/`、`.work/`、`.venv/`、`tools/`、`.dsh/`、`.zcode/`、`tests/`、`.tests/`、`dist/`、`*.tgz`、`.lock`、`.env*`、`worker.json`、`*.local.json`、`*.private.json`、`vendor/*`（除 `vendor/README.md`、`vendor/UPSTREAM.json` 之外）以及 `.agents/skills/`、`.claude/skills/`、`.grok/skills/`、`skills/` 下除插件自身四个技能（`book`、`book-audit`、`book-diagram`、`book-workflow`）之外的全部已安装 Skill 均已在 `.gitignore`/`.zcodeignore` 忽略，并由 `.githooks/pre-commit` 兜底拦截。
