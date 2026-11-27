# book-workflow

book-workflow 0.6.0 沿两条主线工作：**蒸馏**完整阅读书籍或人物材料，按用途生成知识、思想、叙事或表达 Skill；**编排与调度**管理任务依赖、并发、上下文、预算、恢复和定向返修。使用现有模型，不训练模型参数。交付可迁移的被测原包及中立组合清单，写作侧自行调用和组合。

新任务按用途进入 0.6 试用生产线（兼容 0.5.0/0.5.2 已开跑任务）；正式作者分身、现有 book-skill/1、book-skill/2 和程序四闸继续保持原合同，不因版本更新自动升格。源文全文进入阅读任务，逐字摘引可选；内容哈希不能证明模型已理解。人物包注明材料范围与时期，知识包不强制作者口吻。新生产入口见 [蒸馏与调度操作说明](skills/book-workflow/references/production.md)。

日常提问默认运用已蒸馏的思想直接分析处境，形成原书未写过的解释、判断或建议；问原话、出处、情节或遇到实质来源疑点时再回源。思想核心和应用范例应展示这种运用，引用名句、拼接原文或只列不能推断的事项不算完成。

```mermaid
flowchart LR
    A[完整书籍或已登记人物材料] --> B[全文阅读与按用途重建]
    B --> C[能力核心与完整应用范例]
    C --> D[独立来源复核与构建]
    D --> E[实际应用与迁移验证]
    E --> F[被测原包与组合清单]
    S[编排调度：依赖、预算、并发、缓存、恢复] -.-> B
    S -.-> D
    E -->|定位失败与增量返修| S
```

机械检查在本地执行；思想忠实、迁移推演与口吻需要原文语义复核和实际回答验证，不能由引文命中或字段齐全代替。没有程序的作品可以走思想与叙事路径；程序四闸经核实记不适用。

本仓库既是工作区，也是插件开发现场。共同源为 [cloudxy/book-plugin](https://github.com/cloudxy/book-plugin)，六端共用仓内源文件，改完开新会话刷新。接入、许可证与维护纪律见 [AGENTS.md](AGENTS.md)。

0.6 CLI：`bridge/production.py init/run/status/sync/claim/collect/refit/release/prune-requests/fork/export-reading-notes/retry/policy/unblock`，以及 `evaluate/cycle/attach/repair/deliver/metrics/failures/record`；宿主命令通过私有 JSON argv 配置。`bridge/host_worker.py` 支持 `--adapter codex|claude|agy|custom`、`--binary`、`--model`、`--custom-cmd`；无命令执行器时由当前宿主通过 `claim --batch` / `collect --dir [--check]` / `refit`（`bridge/production_host_ops.py`）协助执行。确定性前置质量闸门由 `bridge/production_lint.py` 执行；L3 评测前静态覆盖预检由独立的 `bridge/eval_preflight.py` 提供（不修改正式引擎）。构建完成后仍待实测：评测开跑前经 `production_eval.py preflight` 静检，支持按用例并发与 quota 无损暂停续跑；失败按归因退回阅读或综合定向返修，通过后 `deliver` 才导出已测 Skill 及组合清单；`metrics` 与 `record` 分项记录产能和交付证据。默认阶段模块、体裁分块与用途资产见 `skills/book-workflow/references/production-modules-v2.json`（旧 `production-modules.json` 冻结保留以兼容 0.5.2 任务）。原 `l1_extract.py` / `export_portfolio.py` 保留为旧素材实验兼容，不是本次交付入口。

## 六端使用

| CLI | 全流程 | 只审计 | 只出图 |
|---|---|---|---|
| Codex | `$book <原文路径>` | `$book-audit --task <slug>` | `$book-diagram <描述>` |
| Kimi | `/skill:book <原文路径>` | `/skill:book-audit --task <slug>` | `/skill:book-diagram <描述>` |
| Claude / Grok / ZCode | `/book <原文路径>` | `/book-audit --task <slug>` | `/book-diagram <描述>` |
| DSH（DeepSeek Harness） | `make dsh-install`（有 `dsh` CLI 自动链接导入，无 CLI 自动同步 `~/.dsh/skills/` + `~/.dsh/AGENTS.md`）；或 `make dsh-pack` / `make dsh-pack-full` → `dsh plugin add <tgz>` | 触发 `book-audit` | 触发 `book-diagram` |

也可直接描述“拆书并审计”“补蒸馏思想与文风”或“继续”。Codex 显示插件命名空间时，按 `/skills` 使用完整名称，如 `$book-workflow:book`。Claude、Codex、Kimi、Grok 在本目录的新会话使用项目挂载；ZCode 通过 `plugins.dirs` 直接注册本目录，其他机器克隆仓库后注册自己的克隆；DSH 入口（`package.json` + `cordis.patch.yml` + `index.js`）会**动态发现并监听** `book-workflow` 内的全部内置技能、已安装进 `book-workflow` 的蒸馏 Skill（`books/installed-skills/` 等）以及未来新增的技能与 `agents/*.md`——安装 `book-workflow` 即自动纳入其中全部技能与 agent，新蒸馏完成后可执行 `make dsh-register-skill SKILL=<包目录>` 一步安装进 `book-workflow` 并同步到 DSH（私有已安装 Skill 仍被 git 忽略，公开包 `make dsh-pack` 仅含 4 个内置技能，私人跨机便携包用 `make dsh-pack-full`）。

首次使用按宿主完成项目信任。技能本体是 [skills/book-workflow/SKILL.md](skills/book-workflow/SKILL.md)，快捷技能只转到 commands。解析软链后定位插件根，不从挂载路径推算脚本位置。

## 运行路径

1. **整书阅读。** 固定原文版本、译者和范围，独立建立重要思想、论证、分歧和表达样态的覆盖底账。缺原文不蒸馏，污染与未核实章节单独登记。
2. **联合重建。** 记录完整论证或场景，提出作者习惯假设并寻找竞争解释和反证，区分局部与跨情境倾向。写作者画像、可变推演与写作路径及连贯联合核心；范例展示新问题求解和关键条件改变。没有真实命题关系就留空，不为小说凑哲学体系。
3. **程序与出图（可选）。** 如需为含可执行程序的书籍生成程序 Bundle 或手绘 SVG，可按 [第三方安装指引](vendor/README.md) 自行决定是否安装 `cangjie-skill`、`dsh-distillation-director` 或 `svg-diagram`；不安装不影响思想、叙事与知识蒸馏主产线。
4. **来源核查。** 引文与上下文逐字匹配，独立复核语义、说话者、关系、核心、表达、范例和覆盖。程序另走桥接与四闸。
5. **候选和实测。** 候选入口内嵌作者定向、联合核心及表达机制，按需展开模型和范例。干净会话实答未见任务，比较无Skill、实际旧版、充分检索、摘要模仿和新版，关键题复跑及材料移除仅作诊断。匿名评审保留完整回答并绑定实际输出。
6. **验收和发布。** 作者认知、作者表达、忠实、推演与效用分别达标，适用项低于2不能平均通过。正式15组覆盖运行习惯、路径和表达的正常/变化情境，用户审阅后发布同一原包。分别报告阅读、重建、运行、实际验收与发布状态。

新整书产品初版只有一个发现入口。程序调用索引未命中，不代表思想不适用；原 single 编译器“一张卡、未命中即停”的总路由不进入整书组合包。用户明确选择原程序 single/pack 时，保留该模式，其通过结果只描述程序能力。

## 文件与边界

```text
skills/book-workflow/
  SKILL.md                             主运行合同
  references/production.md             0.6 蒸馏与编排调度操作说明
  references/production-modules-v2.json 0.6.0 默认阶段模块（stage-modules/2；v1 冻结保留）
  references/distill-thinking.md       思想、叙事、证据和范例的实际格式（正式路径）
  references/evaluate-and-publish.md   真实回答、评审与发布协议（正式路径）
commands/                              book、book-audit、book-diagram
bridge/
  production.py / production_stages.py 0.6 产线编排、阶段模块、两阶段综合与双轨增量复核
  production_lint.py                   确定性前置质量与溯源闸门（零模型调用）
  production_host_ops.py               官方宿主批量领取、试校验、回收与休眠续租协议
  production_eval.py / production_loop.py 试用实测预检、并发/暂停、归因返修与交付记录
  host_worker.py                       多宿主 CLI 执行器（codex/claude/agy/custom）
  eval_preflight.py                    L3 评测开跑前独立静态覆盖预检（不改 LEGACY_ENGINE）
  distill_skill.py / skill_portfolio.py 按用途单入口构建与中立组合清单
  thinking_audit.py                    逐字/结构核验及哈希绑定的语义评审（正式路径）
  build_book_skill.py                  candidate / verify / publish / procedures（正式路径）
  eval_book_skill.py                   prepare / collect / score-structural / report（正式路径）
  book_skill_common.py                 版本、输入与交付包合同
  author_persona.py                    完整片段、作者习惯、路径联结与生成画像
  cangjie_to_dsh.py                    程序桥接与逐字回源
  run_audit.py                         原四闸及绑定输入的机器回执
  check_diagrams.py                    SVG 引用与 lint
  render_html_image.py                 可选栅格出图
scripts/bootstrap.py               按工作区自举，幂等
tests/                             合同/回归/闸门 e2e（全临时目录隔离）、COVERAGE.md 映射与原创合成夹具
docs/                              设计与验收方法，不作为技能加载
vendor/                            仅保留第三方可选开源项目说明与安装指引（README.md + UPSTREAM.json），不随仓分发源码
books/ .work/                      私有源文、蒸馏、候选、回答与评审
tools/ .dsh/ .venv/                自举生成的工作区运行件
```

书籍产物：

```text
books/<slug>/
  BOOK_OVERVIEW.md  coverage-audit.md  PIPELINE_STATE.md
  thinking/model.yaml  thinking/EXAMPLES.md
  thinking/CORE.md                  生成视图，不手改
  reading/episodes.yaml             完整构思片段，参与输入哈希
  AUTHOR_PROFILE.md                 生成画像，不手改
  expression/PROFILE.md
  evidence/anchors.yaml
  .cangjie/capabilities/            有程序时存在
  eval/                            保留题、实际回答和评审不进入运行包
```

`books/`、`.work/`、`.venv/`、`tools/`、`.dsh/`、`tests/`、`dist/` 以及第三方源码目录 `vendor/*/`（仅保留 `vendor/README.md` 与 `vendor/UPSTREAM.json`）均不进远端。候选与正式包不默认复制整书；短证据和上下文元数据随包，查全文可配置用户的本地来源。编译与验收清单绑定输入和文件哈希，修改后旧通过记录失效。

## 环境与命令

核心运行仅需 Python ≥3.10、`PyYAML` 与 `PyMuPDF`；Node 及 `cangjie-skill` / `dsh-distillation-director` / `svg-diagram` / `html-css-to-image` 均为**可选第三方项目**（不随仓分发源码，协议与自助下载命令见 [`vendor/README.md`](vendor/README.md) 与 [`vendor/UPSTREAM.json`](vendor/UPSTREAM.json)）。工作区自举：

```bash
python3 scripts/bootstrap.py <工作区根>
make doctor
make e2e                 # 本地 unittest discover 全量回归（测试架构见 docs/designs/testing/test-architecture.md）
```

本次变更见 [0.6.0 更新记录](docs/releases/0.6.0.md)，前版变更见 [0.5.2 记录](docs/releases/0.5.2.md) 与 [0.5.1 记录](docs/releases/0.5.1.md)。若你已自行下载上述可选第三方并希望跑其上游测试（另需 `jsonschema`）：

```bash
.venv/bin/python -m pip install 'jsonschema>=4,<5'
make vendor-test         # 仅对本机已安装的可选第三方运行上游测试，未安装项自动跳过
```

拆书本身由宿主按技能读取原文和写入思想内容，CLI 不会用正则自动生成书的思想。文件合同见 [重建指南](skills/book-workflow/references/distill-thinking.md)。

```bash
# 来源与结构通过后，生成待独立复核的逐项模板；退出3表示待复核
.venv/bin/python bridge/thinking_audit.py --book-dir books/<slug> --source <原文> --ws . --prepare-review books/<slug>/eval/source-review.json

# 独立语义复核完成后
make thinking-audit BOOK=books/<slug> SRC=<原文> REVIEW=<评审.json>

# 有程序时先桥接和四闸；无程序须有范围依据并经独立复核
make bridge BOOK=books/<slug> SRC=<原文>
make audit TASK=<slug>

# 新整书路径：候选、实际回答与独立评审、发布
make candidate BOOK=books/<slug> SRC=<原文> REVIEW=<评审.json>
.venv/bin/python bridge/eval_book_skill.py prepare --candidate <候选目录> --suite <cases.yaml> --run-dir <评测目录>
.venv/bin/python bridge/eval_book_skill.py collect --run-dir <评测目录> --case C02-01 --answer <真实回答.json>
.venv/bin/python bridge/eval_book_skill.py blind --run-dir <评测目录> --out-dir <匿名评审目录>
make eval-report RUN=<评测目录>
make publish CANDIDATE=<候选目录> ACCEPTANCE=<评测目录/acceptance.json> OUT=<安装目标>

# 用户明确选择的原程序 single/pack；同样检查当前四闸回执
make compile BOOK=books/<slug> OUT=<目标> OUTPUT=single
```

prepare 只准备盲测输入；collect 只收集实际输出；score-structural 只查结构；report 才汇总独立语义与用户表达审阅。退出0表示该命令范围完成，退出1失败，report 或 thinking-audit 退出3表示待完成。完整评分协议见 [评测与发布](skills/book-workflow/references/evaluate-and-publish.md)。

## 出图与程序四闸

SVG 先读 `vendor/svg-diagram/SKILL.md`，使用房规字体、语义配色、盒距与曲线，lint error 清零。能力图放 Bundle `resources/` 并显式声明，overview/digest 图放 `assets/` 相对引用。

```bash
make lint-svg FILE=<图.svg>
```

四闸分别检查 G-66 池覆盖、G-67 日期锚、G-68 证据闭包、SVG 引用及 lint；各自不能证明整书思想和口吻已通过。回源/G-67 修 R 层，G-66 补采或复核淘汰，G-68 重建证据包及查 id 映射，图件失败修图补引用。

html-css-to-image 是可选栅格客户端，只在用户自行安装且显式配置 `HCTI_API_ID` 与 `HCTI_API_KEY` 时处理书树外 HTML/CSS；未安装或无密钥时不调用，不进四闸。全部第三方可选项目的许可证与自助安装方式见 [`vendor/README.md`](vendor/README.md)。

## 版本与验证范围

0.4.0默认使用book-skill/2、book-eval/2，新增完整推演片段、作者画像、习惯与可变路径，以及作者认知/表达的答文证据。v1仍按原合同读取与构建，包会标thinking-v1，不能因插件升级自动获得作者分身身份。迁移须补读、重建并重新核查，旧安装保留快照。

合同回归使用原创合成夹具，验证来源漂移、路径断链、作者低分、缺目标覆盖及旧评审复用会被拦截；这些测试不代表真实书籍已经完成作者分身验收。

真实书籍试点在私有目录进行，范围、实际输出、失败及用户口吻状态分别记录。旧书不会因插件升级自动完成思想和文风补蒸馏。设计背景、完整示例和15组验收方法见 [docs/README.md](docs/README.md)。
