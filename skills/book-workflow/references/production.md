# 蒸馏与编排调度（0.6）

适用新书籍/人物的可用试用 Skill、批量生产与续跑。默认使用 [production-modules-v2.json](production-modules-v2.json)（`stage-modules/2`）；旧 [production-modules.json](production-modules.json)（`stage-modules/1`）及 0.5.0 扁平指令文件冻结保留，确保在跑的 0.5.x 任务缓存零失效。正式作者分身、已有 book-skill/1、book-skill/2 及程序产物继续按原合同处理，不改标签迁移。

## 蒸馏

先按用户用途选择 knowledge / thought / narrative / expression，可组合；再按材料选体裁模板 argument（论说/思想）/ narrative（文学/叙事）/ serial（网文/连载）/ poetry（诗词/韵文）/ science（科学/专业及其他领域知识），可多选，未指定时按用途取默认。模板决定阅读阶段提取的对象类型、必守边界与默认分块大小（`serial=100,000`、`narrative=15,000`、`argument/science/poetry=10,000` 字；可用 `--chunk-chars` 显式覆写），混合材料可按来源分别登记体裁。不要把文学强改为操作指南，也不要把知识书强改为作者口吻。

全文处理所有已声明正文：正文边界用 `--body-start/--body-end` 声明，边界外内容记入排除范围；OCR、缺页、附录、译注等问题用 `--issue` 登记，替换字符等可检出问题自动记录。v2 产线使用标题优先分块 `smart_chunks`（优先在章节标题边界切分，再依次退到空行与换行），并对大单元（≥20,000 字，如 100K 连载单元）自动缩放 `max_input_chars`、`part_input_chars`、`stage_timeout_seconds.read`、`lease_seconds` 及总预算上限（绝不覆盖显式传入的 `--policy` 字段）。每个单元自动生成回到行号、章节标题、页码或时间码的定位，逐字摘引可选。分窗口读并接续未闭合论证；源文缺章/噪声要报告，不凭记忆填空。

人物材料先明确时期与范围，优先取得完整一手作品/信件/演讲。用 `--sources <清单.json>` 逐份登记 path、role、period 及可选 url、access、retrieved_at；人物来源的 role 必须是 self-account（自述）、work（作品）、others-account（他人评价）或 later-interpretation（后世解释）。没有材料时通过可用搜索工具调研并保存实际正文，不能把搜索摘要或人物姓名当成已蒸馏 Skill。读入所登记材料的全文，来源有限就声明局部人物视角；保留时期差异、矛盾及他人评价与本人作品的区别。

### 阶段模块

0.6.0 阶段模块定义在 [production-modules-v2.json](production-modules-v2.json)（`stage-modules/2`）；0.5.2 阶段模块冻结在 [production-modules.json](production-modules.json)（`stage-modules/1`）。每个模块声明输入、输出合同、来源范围、前置依赖、执行者能力、工具、预算和失败退回目标，并带原创合成范例和失败处理规则。任务包只装载本阶段的模块、所选模板和依赖闭包。一次运行在 init 时固定所用模块集，之后修改仓内文件不会静默改变它；改用新模块集要显式指定 `--prompts` 或新建/派生（`fork`）产线。

| 模块 | 输出 | 说明 |
|---|---|---|
| read | read/3 | 按模板产出类型条目（type/voice/status/reality）、发现、风险标记、限制、待接读关系及 `chapter_coverage`（大单元首中尾章节覆盖声明）；体裁默认分块（`serial=100,000`、`narrative=15,000`、`argument/science/poetry=10,000`）+ 标题优先 `smart_chunks` + 100K 安全预算/超时/租约自动缩放 |
| merge | merge/2 | 汇合下级发现，保留冲突、局限与声音差异；超出单包预算时自动构造 `merge-pre-*` 二级预合并，无需人工降 `merge_fanout` |
| audit-part → audit | audit/1 | 独立会话分层抽查阅读结果，脚本汇总；稳定分箱 + 通过单元缓存（`audit.passed_units`）+ 扩展相邻单元隔离为 `audit-expand-*`，返修不再导致已通过批次整批失活 |
| ledger | L1 材料 | 由脚本生成 overview、阅读底账、类型条目和抽样回执；它们是中间材料，不算 Skill |
| synthesize-plan → synthesize | synthesize-plan/1 → distilled-capability/2 | 单元数超过阈值（默认 `40`，可用策略 `two_stage_synthesize` / `two_stage_synthesize_units` 控制）时启用大书两阶段综合：先规划骨架与核心锚点，再由 Python 按 `primary_evidence` 把核心证据原文切片注入 `primary_context`；能力可选声明 `primary_evidence` 与 `quotes`；思想用途补 episodes 与 habits，表达用途补 PROFILE |
| review-target + review-coverage → review | review-target/1 + review-coverage/1 → python 聚合 | 双轨解耦独立复核：轨 A（`review-target`）按能力及绑定范例/资产闭环核查 `primary_evidence` 原文与全部 `evidence` 发现，轨 B（`review-coverage`）按全书 `reading_findings`（不含原文全文）查遗漏；7 类强制 `blocking`（`contradiction` / `fabricated-or-misanchored` / `qualifier-loss` / `voice-error` / `reality-error` / `core-mechanism-missing` / `example-broken`）与 3 类允许 `advisory`（`extra-evidence-unit` / `wording-polish` / `scope-note`），仅 `blocking` 阻断并路由返修，`advisory` 落入 `review_backlog`；第 2 轮起按依赖闭包指纹增量复核（单轮脏目标超 50% 自动回退全量复核） |
| build | distilled-skill/2 | 由脚本构建单入口包，自动生成 `SKILL.md` 的 Markdown `## 能力路由` 表格与 `references/*.md` 结构化索引，用途资产随包附带 |

用 `--prompts` 显式指向 `production-modules.json`（`stage-modules/1`）或 0.5.0 扁平指令文件启动的任务，以及已在 0.5.x 开跑的任务，继续沿用原固定模块集与结果合同，不静默迁移。

## 初始化与执行

使用主技能的 `$PY/$PLUGIN/$WS` 路径。`$RUN` 通常为 `$WS/books/<slug>/pipeline`；状态存于 `state.json`，`STATUS.md` 只是投影，不覆盖旧 `PIPELINE_STATE.md`。

```bash
$PY "$PLUGIN/bridge/production.py" init --root "$RUN" \
  --source "$SRC" --id <slug> --title <标题> --object book \
  --period <版本或时期> --purpose <用途> --profile thought \
  [--genre argument] [--edition <版本>] [--translator <译者>] \
  [--body-start <正文首句>] [--body-end <正文后首句>] \
  [--chunk-chars <字符数>] [--prompts <模块集JSON>] [--target-tier L2] [--host command]
```

`--target-tier` 取 L1 或 L2：L1 停在内部材料，L2 一直推进到可迁移的试用 Skill。L3 一律拒绝，正式验收继续走旧路线。init 之前先读取现有状态，不重复初始化。

有非交互执行器时，把明确的命令 argv 数组保存为私有 `worker.json`，例如 `["/工作区/.venv/bin/python", "/插件/bridge/host_worker.py"]`（支持 `--adapter codex|claude|agy|custom` 等参数，见下文）。附带的 worker 每次调用都开独立的临时会话，使用当前宿主已配置的认证与模型，不需要另配模型 API。其他宿主可实现同一 JSON 协议。

```bash
$PY "$PLUGIN/bridge/production.py" run --root "$RUN" --worker "$WORKER" --parallel 2
$PY "$PLUGIN/bridge/production.py" status --root "$RUN"
```

`run` 可重复传多个 `--root`，同一命令也用于恢复。没有命令执行器时，当前宿主通过 claim/collect（或下述批量宿主辅助命令）完成语义任务，明确标为宿主协助模式，不称无人值守。确定性步骤（抽查汇总、底账、复核汇总、构建）在 claim 或 collect 时由脚本自动完成，不会交给宿主，也不要求宿主手动调用；status 只刷新状态，不执行任务。

```bash
$PY "$PLUGIN/bridge/production.py" claim --root "$RUN" --owner <当前执行者>
$PY "$PLUGIN/bridge/production.py" collect --root "$RUN" --response <结果JSON> [--check]
```

claim 返回实际任务包及完整输入。响应须含 task_id、claim_token、result、executor:{session_id,host,model}；usage 记录实际用量，未知值不编造。按 instruction 和 output_contract 返回 result，不能把任务包抄成结果。抽查与复核必须由未参与生成的独立会话执行。

## 效率、质量闸门与收敛（0.6.0）

### 确定性前置质量闸门（`bridge/production_lint.py`）

v2 产线（`lint_gate: true`）在 `read`、`merge`、`synthesize` 回收前自动运行零模型调用、零网络的前置质量闸门，按防误报原则拦截可确定检出的硬缺陷：

- **`read`**：拦截未完成占位符（待续 / 未完待续 / TODO / TBD / FIXME / 括号内「略」，不误伤「战略」「策略」等正常词）、`findings` 句中截断、大单元（≥40,000 字且未声明空白/噪声）极短产出（`<400` 字）及章节覆盖告警、重复条目告警。
- **`merge`**：拦截占位符与截断、非空下级 `conflicts` / `limitations` / `open_connections` 被整体清零（`open_connections` 在 `findings` 已说明闭合时降级为告警）、漏引 `covered_units` 单元 ID、过度压缩（`<12%`）。
- **`synthesize`**：拦截全对象占位符、`evidence` / `primary_evidence` 重复及 `primary_evidence` 非子集、显式 `quotes` 单元越界或原文失配、行文引文在全书他处可证错锚或显式/长引文查无出处（严格跳过 `examples` 合成迁移例以避免误报），以及 `voice=author` 与底层读出声源全非作者的冲突告警。

未通过时不会把坏产物传给下游，而是立即生成定向修复反馈写入任务 `feedback` 并退回本阶段重做，计入 `lint_rejections`。

### 编排与容错升级

- **持续补位并发调度**：`production.py run` 基于 `FIRST_COMPLETED` 持续补位，任一任务结束立即拉起下一个就绪任务，不等待整批最慢任务。
- **全局 `quota` 熔断与冷却**：识别宿主额度耗尽（`usage limit` / `quota exceeded` / `credit balance` 等），停止继续派发且**不消耗**任务的语义尝试次数与瞬时重试次数；`state["cooldown_until"]` 仅在宿主报错中可解析出重置时间时写入（无重置时间戳时当次 `run()` 仍立即熔断，恢复需人工判断冷却后重跑）。
- **优雅释放租约**：`run` 收到 `SIGINT` / `SIGTERM` 时停止派发并自动释放本进程未提交的运行中租约、回滚对应未提交尝试与调用计数；也可手动执行：
  ```bash
  $PY "$PLUGIN/bridge/production.py" release --root "$RUN" [--owner <执行者>] [--task <task_id>]
  ```
- **活跃时间防休眠误判**：单次任务计入预算的活跃时间 `usage.active_seconds` 以阶段超时上限封顶，防止机器休眠导致的墙钟跨度误触 `max_seconds` 停机；子进程独立进程组超时终止，避免孤儿进程。
- **紧凑落盘与历史清理**：v2 `request.json` 默认紧凑落盘；可运行 `prune-requests` 将已被覆盖的非获胜历史尝试压缩为轻量元数据存根（保留当前活动与获胜尝试完整文件）：
  ```bash
  $PY "$PLUGIN/bridge/production.py" prune-requests --root "$RUN"
  ```

### 多宿主执行器（`bridge/host_worker.py`）

`worker.json` 中的 argv 可按目标宿主配置适配器、可执行路径与模型名：

```bash
# 例：["/工作区/.venv/bin/python", "/插件/bridge/host_worker.py", "--adapter", "claude", "--model", "<模型名>"]
$PY "$PLUGIN/bridge/host_worker.py" \
  [--adapter codex|claude|agy|custom] [--binary <可执行文件>] \
  [--model <模型名>] [--custom-cmd '<JSON argv 数组>']
```

- `--adapter` 支持 `codex`（默认，亦可读环境变量 `BOOK_WORKER_ADAPTER`）、`claude`、`agy`、`custom`（须同时传 `--custom-cmd` 或设置 `BOOK_WORKER_CUSTOM_CMD`）。
- 真实解析 CLI 事件流中的模型名与工具事件；在 `--loading host` 下识别 `.agents/skills/`、`.claude/skills/`、`.grok/skills/` 下的命令读取、原生读文件与技能加载事件。

### 官方宿主辅助接口（`bridge/production_host_ops.py`）

无非交互命令执行器时，直接用官方批量协议替代私有临时脚本；支持前缀缓存友好提示词排版、大 `merge` / `synthesize` 多文件分件拼装（写 `<tid>.done` 后自动拼装与归档）和零副作用试校验：

```bash
# 批量领取就绪任务并输出可读提示词（或原始 JSON）与 claimed.json 台账
$PY "$PLUGIN/bridge/production.py" claim --root "$RUN" --owner <id> --batch 4 \
  [--kind read] [--out-dir <host_ops目录>] [--format prompt|json]

# 单条或整目录零副作用试校验（--check 不改 state.json）与正式批量回收
$PY "$PLUGIN/bridge/production.py" collect --root "$RUN" --response <结果.json> --check
$PY "$PLUGIN/bridge/production.py" collect --root "$RUN" --dir <host_ops目录> [--check] \
  [--executor-host <宿主> --executor-model <模型> --executor-session-prefix <前缀>]

# 休眠或重启后清理过期租约、预检磁盘已有结果并自动续租回收
$PY "$PLUGIN/bridge/production.py" refit --root "$RUN" --out-dir <host_ops目录> --owner <id> \
  [--check] [--executor-host <宿主> --executor-model <模型>]
```

`claim --batch N` 实际单次领取上限同时受 `policy.parallel` 并发额度约束。

### 资产复用与 L3 只读联动（严守 L3 边界）

```bash
# 从已有产线派生新产线，按原文哈希/范围/单元哈希/合同/Lint 复用已读单元
$PY "$PLUGIN/bridge/production.py" fork --from <旧产线> --to <新产线> \
  [--no-reuse-reads] [--prompts <模块集JSON>] [--policy <策略JSON>]

# 只读导出 L1/L2 阅读笔记供 L3 作者分身参考（绝不修改源产线，不构成 L3 验收）
$PY "$PLUGIN/bridge/production.py" export-reading-notes --root "$RUN" --out-dir <笔记目录>

# L3 评测开跑前独立静态覆盖预检（检查 15 组、5 必含保留组、author_targets 正/变覆盖，不改 LEGACY_ENGINE）
$PY "$PLUGIN/bridge/eval_preflight.py" --candidate <L3候选目录> --suite <cases.yaml> \
  [--mode acceptance|diagnostic]
```

- `fork --reuse-reads` 按 `(source_text_sha256, start, end, sha256)` 严格精确匹配并校验目标模块合同与前置 Lint；从 0.5.2（旧段落切分）派生到 0.6.0（`smart_chunks` 标题优先切分）时，因章节切点变化而范围不同的单元会安全跳过并重读，0.5.0 缺失 `entries` 的旧阅读单元计入 `skipped_legacy`，绝不伪造复用。
- `export-reading-notes` 仅作只读参考导出，导出目录附带边界声明，**不构成 L3 正式验收**；正式作者分身仍须独立完成 `thinking_audit`、独立语义复核、15 组实测与用户口吻审阅。

## 编排、预算与恢复

缓存键由任务输入、依赖输出、该阶段模块和所选模板决定，不包含调度器源码或全局版本号。只修改代码不会让已完成的阅读失效。0.5.0 留下的缓存键先用旧算法逐项核对，核对一致才换成新键；核对不上的重新计算，迁移结果写入事件。

失败按类别处理：
- **额度耗尽（`quota`）**：立即全局熔断（仅当宿主报错可解析出重置时间时写入 `cooldown_until`，否则需人工判断冷却后重跑），不消耗语义尝试次数或瞬时重试次数。
- **暂时性错误（`transient`）**（容量不足、限流、5xx、连接问题、租约过期）：按指数退避重试，不消耗语义尝试次数，`run` 会等退避期结束再继续（`--no-wait` 可不等待直接退出）。
- **超时（`timeout`）**：消耗尝试次数。
- **超出宿主输入上限（`structural`）**：复核、抽查或 v2 可拆分 `merge` 会自动降低已知上限并重新分批/预合并；阅读、综合或不可拆任务则阻塞并说明原因。
- **合同不符（`contract`）与前置质量闸门未过（`lint`）**：消耗尝试次数；`lint` 会附带结构化错误清单写入 `feedback` 供本阶段定向修复。

调用跨过机器休眠时，按墙钟截止时间结束；结果回来时，只要租约没被别人重新领取就照常收下，被重新领取的迟到结果私存，不覆盖新结果，运行器也不会因此退出。

默认并发 2，v2 默认每个输入版本最多 3 次语义尝试（v1 保留 2 次），暂时性错误最多重试 6 次；v2 `init` 会结合书长与体裁分块自动推算 `max_calls`、`max_total_input_chars`、`max_seconds` 与大单元 `stage_timeout_seconds.read` / `lease_seconds`。各阶段有各自的超时（`stage_timeout_seconds`），单包上限 `max_input_chars`，分批大小 `part_input_chars`，宿主上限 `host_max_input_chars`；两阶段综合可通过 `two_stage_synthesize`（`true`/`false`/`null`）与 `two_stage_synthesize_units`（默认 `40`）显式控制。`status` 的 `forecast` 字段估计剩余调用和输入，列出预算缺口，便于开跑前确定预算。达到限额时保存断点并报告，不缩小用户范围，也不无限重试。

调整策略只用命令，不手改状态文件；已耗用的预算不会被重置：

```bash
$PY "$PLUGIN/bridge/production.py" policy --root "$RUN" --set max_calls=400 --reason "<依据>"
$PY "$PLUGIN/bridge/production.py" unblock --root "$RUN" --task <id> --reason "<依据>" [--accept-gaps]
$PY "$PLUGIN/bridge/production.py" retry --root "$RUN" --task <id> --feedback "<具体缺口>"
```

这三条命令都记为人工干预。不能用它们改变分块方式；分块变了要新建产线或用 `fork --no-reuse-reads`。`--accept-gaps` 只用于抽查后仍不通过的单元：它们作为声明缺口写进综合的 limits，不会被当作通过。

原文变更后运行 `sync`，失效受影响的阅读单元及其下游，未变单元继续复用，复用情况写入缓存事件。包损坏时先把旧包隔离，再从有效材料重新构建，不覆写损坏证据。

## 失败归因与定向返修

每个失败都追到能修复它的最小阶段，只重跑这个阶段及其下游：

| 来源 | 退回位置 |
|---|---|
| 前置质量闸门（`lint`）检出占位符、截断、丢清单、大单元漏读或引文错锚 | 当阶段定向重做（附结构化错误反馈） |
| 抽查判单元不忠实、丢限定、声音错或漏关键机制 | 该单元重读，同时把相邻单元隔离加入 `audit-expand-*` 下一轮抽查 |
| 复核 `blocking` repairs 指明原文限定、反例或后果没进入阅读结果 | 对应阅读单元 |
| 复核 `blocking` repairs 指出跨段汇合错误 | 对应合并任务 |
| 复核 `blocking` repairs 指出关系方向、声音、条件或范例问题 | 综合（第 2 轮起仅对脏目标增量复核；纯 `advisory` 记入 `review_backlog` 不阻断） |
| 评测归因 read | 相关能力的证据单元重读，再重新综合 |
| 评测归因 synthesize / examples | 综合（核心、触发、条件与完整范例） |
| 评测归因 build（包内有内容却没被加载使用） | 记为工作流问题（入口、索引、资源或加载方式），不改单本书 |
| 评测归因 evaluation | 记为评审器校准问题 |
| 评测归因 unknown | 先退回综合；同一用例再次失败时改退回阅读 |

返修轮次由 `max_repair_rounds` 限定，默认 2。超过后对应任务阻塞并列出缺口，不报完成。每次自动返修都写入运行记录。后续另一次评测的同一用例通过，该归因记为 confirmed-by-rerun；仍不通过则记为 not-confirmed。

## 实际运用、迁移和组合清单

构建结果为 `distilled-skill/2`，默认 `trial-unverified`。运行包只有入口（含自动生成的 `## 能力路由` 表格与 `references/*.md` 索引）、能力、范例、用途资产及必要元数据；不包含试题、评分依据、完整书稿、会话或本机绝对路径（包括 `/tmp`、`/Volumes`、`C:\` 等）。试用验收记录在包外，与内容哈希绑定；不能手改标签升级为 L3。

独立出题，保存 `production-eval/1` 的 cases：每例含 id、group、turns、rubric、targets（能力ID）、condition（normal/changed）、held_out，可选 deliverable（explanation/calculation/plan/judgment/narrative/expression）。初始覆盖 direct/combine/changed/correction/deliver/boundary 六类；每项能力覆盖正常和变化，至少一个 changed 保留题。知识包不出 expression 交付题。试题不得进入生成提示或运行包。

0.6.0 在 `bridge/production_eval.py` 提供开跑前静态预检、骨架生成、自动源文提取、按用例并发与宿主辅助评测批次：

```bash
# 按包能力生成合法 production-eval/1 骨架（替换全部 [TODO: ...] 后再测）与无本地路径的源文上下文
$PY "$PLUGIN/bridge/production_eval.py" scaffold-suite --candidate <候选目录> [--out <suite.json>]
$PY "$PLUGIN/bridge/production_eval.py" build-source-context --production "$RUN" --candidate <候选目录> [--out <source-context.json>]

# 开跑前静态覆盖预检（prepare 与 production.py evaluate 默认强检，--allow-incomplete 仅显式豁免诊断）
$PY "$PLUGIN/bridge/production_eval.py" preflight --candidate <候选目录> --suite <suite.json> [--production "$RUN"]
$PY "$PLUGIN/bridge/production_eval.py" prepare --candidate <候选目录> --suite <suite.json> \
  --run <评测目录> --source-context <source-context.json> [--production "$RUN"] [--loading inline|host] [--allow-incomplete]

# 按用例并发执行（单用例多轮严格串行；遇 quota 落盘 pause.json 无损暂停，恢复后重跑续跑）
$PY "$PLUGIN/bridge/production_eval.py" run --run <评测目录> --worker "$WORKER" --parallel 2

# 宿主辅助评测批次领取与目录回收
$PY "$PLUGIN/bridge/production_eval.py" claim-batch --run <评测目录> --out-dir <批次目录> [--count 4] [--kind auto|answer|review]
$PY "$PLUGIN/bridge/production_eval.py" collect-dir --run <评测目录> --in-dir <批次目录>
```

产线闭环入口：

```bash
$PY "$PLUGIN/bridge/production.py" cycle --root "$RUN" --suite "$SUITE" \
  --source-context "$SOURCE_CONTEXT" --worker "$WORKER" [--loading host] [--max-rounds 2] [--parallel 2]
```

`cycle` 依次执行产线运行、评测、归因、定向返修、再评测，直到通过或返修轮次用完；它不会把没通过的评测报成通过。单独执行时用 `evaluate`（支持 `--parallel N`、`--allow-incomplete`，不带 `--worker` 时只准备评测目录）、`attach`（登记另行完成的评测）和 `repair`。评测只绑定当前构建；生成与复核过本包的会话都不能参与答题评审。

评分维度按用途选择：基础维度是 fidelity、application、utility；思想用途加 cognition（作者认知），表达用途加 expression（表达）。不适用的维度在配置里写明理由。任何维度低于 2 或出现严重失败时，评审必须给出阶段归因。保留题失败默认不反馈给产线；如果用 `repair --use-held-out` 反馈了，这些题记为已消费，后续评测要换新的保留题。

`--loading host` 把被测包放进新项目的宿主技能目录（如 `.agents/skills/`、Claude 适配器同步放 `.claude/skills/`），不把内容内联进提示，由宿主自己发现并加载。加载情况以宿主工具事件里观察到的读取路径为准，入口没被加载的用例判失败，并归因到 build。默认的 inline 模式由脚本把包内容附进提示，只能证明搬目录后内容可用，不能证明宿主能发现。只验证过某一个宿主，就只报告该宿主。

```bash
$PY "$PLUGIN/bridge/production.py" deliver --root "$RUN" --ws "$WS" --out "$OUT" [--replace]
$PY "$PLUGIN/bridge/skill_portfolio.py" plan --ws "$WS" --id <slug> --object person --title <名称> --note <缺什么>
$PY "$PLUGIN/bridge/skill_portfolio.py" verify "$OUT"
```

必交原被测包和 `PORTFOLIO.json`（skill-portfolio/2）。清单每项包含：对象、标题、时期/版本、用途、触发条件、输入、输出、能力（含声音）、限制、依赖、来源范围、包版本与 build_id、内容哈希，以及已测的用例、宿主和加载方式。尚未构建的书籍或人物用 `plan` 登记为 pending，不计入可用 Skill 数。整体复制目录即可迁移，book 不写入 ncc 的特定目录。替换已有导出时用 `--replace`，旧版本会留快照。

## 记录与交付

```bash
$PY "$PLUGIN/bridge/production.py" metrics --root "$RUN"
$PY "$PLUGIN/bridge/production.py" failures --root "$RUN"
$PY "$PLUGIN/bridge/production.py" record --root "$RUN" --regression <make e2e 输出> --portfolio "$OUT" [--baseline <同范围基线产线>]
```

`metrics` 分项报告：首个可用 Skill 的耗时、记录到的墙钟时间、累计任务时间（`task_seconds`）与封顶活跃任务时间（`active_task_seconds`）、调用次数、输入字符、token、评测成本、人工干预（按种类）、自动返修（按来源）、额度暂停次数（`quota_pauses`）、前置质量闸门拒收次数（`lint_rejections`）、非阻断复核建议积压数（`review_backlog`）、各阶段一次通过率、重复调用原因、失败类别、缓存复用及并发设置。费用不明时保持未知，0.5.0 的旧记录只报告当时实际记下的内容。

要比较产能，先跑同一来源、同一用途、同一档位的串行基线（`--parallel 1`），再与自动线比较；墙钟时间与费用分开报告。`record` 写出七项分开取证的交付记录：代码已实现、合同回归、Skill 在声明范围内可用、组合清单可用、原包迁移后运行通过、产能收益已观察、L3 已验收。任何一项都不能由另一项推定。

## 工作流改进

单书问题只修该书的材料或候选。跨书重复出现的问题，才改工作流本身的阶段模块或调度策略。`workflow_optimizer.py` 同时支持 `stage-modules/1` 与 `stage-modules/2`（默认 `--base` 为 `production-modules-v2.json`）候选实验。

```bash
$PY "$PLUGIN/bridge/workflow_optimizer.py" failures --root <书A> --root <书B>
$PY "$PLUGIN/bridge/workflow_optimizer.py" propose --base "$PLUGIN/skills/book-workflow/references/production-modules-v2.json" \
  --feedback <汇总.json> --worker "$WORKER" --out <私有实验目录>
$PY "$PLUGIN/bridge/production.py" init ... --prompts <实验目录>/modules.json
$PY "$PLUGIN/bridge/workflow_optimizer.py" compare ... --split held-out-source --out <对照.json>
$PY "$PLUGIN/bridge/workflow_optimizer.py" experience add|promote|reject --ledger <私有账本.json> ...
```

`failures` 汇总多书中已归因到阶段的失败，只有在两本及以上书中出现的问题才成为工作流候选。`propose` 每次只改一个模块的一处：一条指令、一个合成范例或一条失败处理规则；候选版本号带标记，不自动采纳。经验账本按 ACE 方式增量记录规则、适用条件、反例、用于调优的书和用于验证的书。规则只有在未参与调优的书上用相同候选模块做 held-out 对照、且质量不退步之后，才能升为全局规则；否则保留为书级或类型级建议。通过验证的规则走正常版本更新进入 `production-modules-v2.json`，并提升 version。账本、对照和实验都留在私有目录。

这是小规模反馈搜索加经验账本，不声称完整实现 MIPRO 或 GEPA。质量、墙钟时间、累计任务时间、实际 token 与人工干预分别报告，包含失败和优化器自身的调用，不承诺固定提速倍数。

方法依据：[nuwa](https://github.com/alchaincyf/nuwa-skill/blob/7c7edfeb9d90a28b1f79e7847e1ba27a698cdc24/SKILL.md) 的人物框架与跨情境验证；[GEPA](https://arxiv.org/abs/2507.19457) 的反馈驱动文本优化；[ACE](https://arxiv.org/abs/2510.04618) 的增量上下文策略。以上都是本仓的适配实现，不代表上游效果认证。cangjie 及四闸继续负责适用的程序产物，没有修改 vendor 源码。
