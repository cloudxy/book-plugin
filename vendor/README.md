# 第三方可选开源项目说明与自助安装指引

本仓库**不随仓携带、不代为分发**任何第三方开源项目的源码或制品。

- **核心能力零依赖**：`book-workflow` 0.6.0 主蒸馏产线（`bridge/production.py` 全文阅读、两阶段综合、双轨复核、前置 Lint、实测与组合清单交付）仅依赖 Python ≥ 3.10、`PyYAML` 和 `PyMuPDF`，**无需安装下列任何第三方项目即可完整运行**。
- **按需自行决定**：以下 4 个第三方项目均为**可选扩展**，各自适用不同的开源协议（请特别留意 `dsh-distillation-director` 为 **AGPL-3.0-or-later**）。是否下载、何时安装由使用者自行审阅其上游仓库与开源协议后决定；本目录仅保留本说明与机器可读的元数据清单 [`UPSTREAM.json`](UPSTREAM.json)。

---

## 第三方项目清单

| 项目 | 本地目标路径 | 开源协议 | 用途（不装时的影响） | 上游仓库 | 参考版本 / 提交 |
|---|---|---|---|---|---|
| `cangjie-skill` | `vendor/cangjie-skill/` | **MIT** | 仅为含可执行程序/计算流程的书籍生成程序能力 Bundle（`.cangjie/capabilities/`）；**不装不影响纯知识/思想/叙事/表达蒸馏** | https://github.com/kangarooking/cangjie-skill | `v2.5.0` @ `a28de55` |
| `dsh-distillation-director` | `vendor/dsh-distillation-director/` | **AGPL-3.0-or-later** | 为程序能力 Bundle 提供 G-66/G-67/G-68 程序三闸（经 `bootstrap.py` 装入目标工作区 `tools/`）；**不装时程序三闸不可用，主蒸馏产线不受影响** | https://github.com/winsonpong98-cloud/dsh-distillation-director | `v4.9.26` @ `7b67cc2` |
| `svg-diagram` | `vendor/svg-diagram/` | **MIT** | `/book-diagram` 手绘 SVG 房规规范与 `svg-lint` 图件闸校验（另需 Node.js）；**不装时 SVG 风格 lint 跳过或判未安装，引用完整性检查不受影响** | https://github.com/bybit-exchange/svg-diagram | `c30c9e3` |
| `html-css-to-image` (Python client) | `vendor/html-css-to-image/`（或直接 `pip` 安装） | **MIT** | 可选的书树外 HTML/CSS 栅格出图客户端（需用户自备 `HCTI_API_ID`/`HCTI_API_KEY`）；**不装且无密钥时完全跳过，不进四闸** | https://github.com/htmlcsstoimage/python-client | `0.4.0` @ `b6d33e5` |

---

## 自助安装指引（按需单选）

请先审阅目标项目的上游 `LICENSE`，确认符合你的使用场景后再在插件根目录（`$PLUGIN`）执行对应命令。下载到 `vendor/<项目名>/` 后会被 `.gitignore` 与 `.githooks/pre-commit` 自动忽略，不会进入你的 Git 提交。

### 1. `cangjie-skill`（MIT，可选：程序能力 Bundle）

```bash
git clone https://github.com/kangarooking/cangjie-skill.git vendor/cangjie-skill
git -C vendor/cangjie-skill checkout a28de55ba881b9928956a55048f743f7a9e3b23e
```

### 2. `dsh-distillation-director`（AGPL-3.0-or-later，可选：程序三闸）

> **协议提示**：该项目采用 **AGPL-3.0-or-later**。如你需要程序三闸，请自行从上游下载并与本仓库保持独立的进程级调用边界。

```bash
git clone https://github.com/winsonpong98-cloud/dsh-distillation-director.git vendor/dsh-distillation-director
git -C vendor/dsh-distillation-director checkout 7b67cc2723990473fe86d7005e0e964fb1466f4a
# 随后运行工作区自举，将闸门装入目标工作区的 tools/ 与 .dsh/：
python3 scripts/bootstrap.py <你的工作区根>
```

### 3. `svg-diagram`（MIT，可选：SVG 出图规范与 `svg-lint`）

```bash
git clone https://github.com/bybit-exchange/svg-diagram.git vendor/svg-diagram
git -C vendor/svg-diagram checkout c30c9e3bc9a70f2b77b60c7ea27157de3a88d81a
```

### 4. `html-css-to-image`（MIT，可选：书树外 HTML/CSS 栅格出图）

```bash
# 方式 A：直接装入工作区 .venv（参考固定提交 0.4.0）
.venv/bin/pip install 'git+https://github.com/htmlcsstoimage/python-client.git@b6d33e56525ea670da02dd79b5ec969aedea1ff4'

# 方式 B：克隆源码到 vendor/html-css-to-image/ 供离线构建
git clone https://github.com/htmlcsstoimage/python-client.git vendor/html-css-to-image
git -C vendor/html-css-to-image checkout b6d33e56525ea670da02dd79b5ec969aedea1ff4
```

---

## 安装后核验

```bash
python3 scripts/bootstrap.py <你的工作区根>   # 自动探测已装的可选依赖，未装项优雅跳过
make doctor                                 # 逐项报告本机已安装与未安装的可选组件状态
```
