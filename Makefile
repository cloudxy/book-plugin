PY := .venv/bin/python
CANGJIE := vendor/cangjie-skill/scripts/cangjie.py
SVG_LINT := vendor/svg-diagram/tools/svg-lint/bin/svg-lint.mjs

.PHONY: doctor gates-selftest e2e thinking-test pipeline-test production-test vendor-test production-run production-status production-cycle production-metrics production-sync production-claim-batch production-collect-dir production-refit production-release production-prune portfolio bridge audit compile thinking-audit candidate eval-preflight eval-report publish lint-svg new-book dsh-pack dsh-pack-full dsh-install dsh-register-skill dsh-verify

doctor: gates-selftest
	@echo "—— 架构适应度闸门（循环依赖 / 版本一致 / 路径 / 超时）——"
	@$(PY) scripts/arch_check.py
	@echo "—— cangjie-skill（可选程序能力）——"
	@if [ -f "$(CANGJIE)" ]; then \
		$(PY) $(CANGJIE) doctor; \
	else echo "ℹ cangjie-skill 未安装（可选；如需程序能力 Bundle 请按 vendor/README.md 自行下载）"; fi
	@echo "—— svg-diagram（可选图件闸依赖）——"
	@if [ -f "$(SVG_LINT)" ] && command -v node >/dev/null 2>&1; then \
		node --version; \
		node $(SVG_LINT) vendor/svg-diagram/gallery/01-architecture-skill-loading.svg; \
	elif [ ! -f "$(SVG_LINT)" ]; then echo "ℹ svg-diagram 未安装（可选；如需 SVG 房规与 svg-lint 请按 vendor/README.md 自行下载）"; \
	else echo "▲ node 缺失：图件闸 svg-lint 判不适用（引用完整性检查不受影响）"; fi
	@echo "—— dsh 安装态（可选）——"
	@if [ -f tools/check_install_state.py ]; then \
		$(PY) tools/check_install_state.py || true; \
	else echo "ℹ dsh-distillation-director 未安装（可选程序三闸；见 vendor/README.md）"; fi
	@echo "—— html-css-to-image（可选出图，无密钥不调用）——"
	@$(PY) bridge/render_html_image.py --check || echo "ℹ html-css-to-image 未安装（可选，不影响主产线；见 vendor/README.md）"

gates-selftest:
	@if [ -f tools/_bandid.py ]; then \
		$(PY) tools/_bandid.py && \
		$(PY) tools/check_pool_coverage.py --selftest && \
		$(PY) tools/check_anchor_consistency.py --selftest && \
		$(PY) tools/check_evidence_closure.py --selftest; \
	else echo "ℹ tools/ 未初始化（可选 dsh 程序三闸未安装，跳过三闸自证；见 vendor/README.md）"; fi

# 回归运行器：unittest discover 收 tests/test_*.py（含全隔离的 test_gates_e2e）。
# 分项 target 用 -k 按模块名过滤；全部零额外依赖（stdlib unittest）。
e2e:
	@$(PY) -B -m unittest discover -s tests -p 'test_*.py'

vendor-test:
	@if [ -d vendor/cangjie-skill/tests ]; then \
		$(PY) -B -m unittest discover -s tests -p 'test_*.py' -k vendor && \
		$(PY) -B -m unittest discover -s vendor/cangjie-skill/tests; \
	else echo "ℹ vendor/cangjie-skill 未安装，跳过其上游测试"; fi
	@if [ -d vendor/html-css-to-image/tests ]; then \
		$(PY) -B -m unittest discover -s vendor/html-css-to-image/tests; \
	else echo "ℹ vendor/html-css-to-image 未安装，跳过其上游测试"; fi
	@if [ -d vendor/svg-diagram/tools/svg-lint/test ]; then \
		(cd vendor/svg-diagram && node --test 'tools/svg-lint/test/**/*.test.mjs'); \
	else echo "ℹ vendor/svg-diagram 未安装，跳过其上游测试"; fi

production-test:
	@$(PY) -B -m unittest discover -s tests -p 'test_*.py' -k production

production-run:
	@test -n "$(RUN)" && test -n "$(WORKER)" || (echo "用法: make production-run RUN=books/<slug>/pipeline WORKER=<argv.json>"; exit 2)
	@$(PY) bridge/production.py run --root "$(RUN)" --worker "$(WORKER)" --parallel "$(if $(PARALLEL),$(PARALLEL),2)"

production-status:
	@test -n "$(RUN)" || (echo "用法: make production-status RUN=books/<slug>/pipeline"; exit 2)
	@$(PY) bridge/production.py status --root "$(RUN)"

production-cycle:
	@test -n "$(RUN)" && test -n "$(WORKER)" && test -n "$(SUITE)" && test -n "$(CONTEXT)" || (echo "用法: make production-cycle RUN=books/<slug>/pipeline WORKER=<argv.json> SUITE=<suite.json> CONTEXT=<source-context.json>"; exit 2)
	@$(PY) bridge/production.py cycle --root "$(RUN)" --worker "$(WORKER)" --suite "$(SUITE)" --source-context "$(CONTEXT)"

production-metrics:
	@test -n "$(RUN)" || (echo "用法: make production-metrics RUN=books/<slug>/pipeline"; exit 2)
	@$(PY) bridge/production.py metrics --root "$(RUN)"

production-sync:
	@test -n "$(RUN)" || (echo "用法: make production-sync RUN=books/<slug>/pipeline"; exit 2)
	@$(PY) bridge/production.py sync --root "$(RUN)"

production-claim-batch:
	@test -n "$(RUN)" && test -n "$(OWNER)" || (echo "用法: make production-claim-batch RUN=books/<slug>/pipeline OWNER=<执行者> [BATCH=4] [KIND=read] [OUT=<目录>] [FORMAT=prompt|json]"; exit 2)
	@$(PY) bridge/production.py claim --root "$(RUN)" --owner "$(OWNER)" --batch "$(if $(BATCH),$(BATCH),4)" $(if $(KIND),--kind "$(KIND)") $(if $(OUT),--out-dir "$(OUT)") $(if $(FORMAT),--format "$(FORMAT)")

production-collect-dir:
	@test -n "$(RUN)" && test -n "$(DIR)" || (echo "用法: make production-collect-dir RUN=books/<slug>/pipeline DIR=<host_ops目录> [CHECK=1] [HOST=assisted] [MODEL=<模型>]"; exit 2)
	@$(PY) bridge/production.py collect --root "$(RUN)" --dir "$(DIR)" $(if $(CHECK),--check) $(if $(HOST),--executor-host "$(HOST)") $(if $(MODEL),--executor-model "$(MODEL)")

production-refit:
	@test -n "$(RUN)" && test -n "$(OUT)" && test -n "$(OWNER)" || (echo "用法: make production-refit RUN=books/<slug>/pipeline OUT=<host_ops目录> OWNER=<执行者> [CHECK=1] [HOST=assisted] [MODEL=<模型>]"; exit 2)
	@$(PY) bridge/production.py refit --root "$(RUN)" --out-dir "$(OUT)" --owner "$(OWNER)" $(if $(CHECK),--check) $(if $(HOST),--executor-host "$(HOST)") $(if $(MODEL),--executor-model "$(MODEL)")

production-release:
	@test -n "$(RUN)" || (echo "用法: make production-release RUN=books/<slug>/pipeline [OWNER=<执行者>] [TASK=<task_id>]"; exit 2)
	@$(PY) bridge/production.py release --root "$(RUN)" $(if $(OWNER),--owner "$(OWNER)") $(if $(TASK),--task "$(TASK)")

production-prune:
	@test -n "$(RUN)" || (echo "用法: make production-prune RUN=books/<slug>/pipeline"; exit 2)
	@$(PY) bridge/production.py prune-requests --root "$(RUN)"

portfolio:
	@test -n "$(OUT)" || (echo "用法: make portfolio OUT=<独立交付目录>"; exit 2)
	@$(PY) bridge/skill_portfolio.py export --ws "$(CURDIR)" --out "$(OUT)"

pipeline-test:
	@$(PY) -B -m unittest discover -s tests -p 'test_*.py' -k pipeline

thinking-test:
	@$(PY) -B -m unittest discover -s tests -p 'test_*.py' -k thinking -k persona

bridge:
	@test -n "$(BOOK)" && test -n "$(SRC)" || (echo "用法: make bridge BOOK=books/<slug> SRC=<原文.txt|md|pdf> [TASK=<slug>]"; exit 2)
	@$(PY) bridge/cangjie_to_dsh.py --book-dir "$(BOOK)" --source "$(SRC)" --ws "$(CURDIR)" $(if $(TASK),--task "$(TASK)")

audit:
	@test -n "$(TASK)" || (echo "用法: make audit TASK=<slug>"; exit 2)
	@$(PY) bridge/run_audit.py --task "$(TASK)" --ws "$(CURDIR)"

compile:
	@test -n "$(BOOK)" && test -n "$(OUT)" || (echo "用法: make compile BOOK=books/<slug> OUT=<安装目标>  # 仅判态全绿后使用"; exit 2)
	@$(PY) bridge/build_book_skill.py procedures --book-dir "$(BOOK)" --ws "$(CURDIR)" --out "$(OUT)" --output "$(if $(OUTPUT),$(OUTPUT),auto)" $(if $(TASK),--task "$(TASK)") $(if $(SRC),--source "$(SRC)")

thinking-audit:
	@test -n "$(BOOK)" && test -n "$(SRC)" || (echo "用法: make thinking-audit BOOK=books/<slug> SRC=<原文> [REVIEW=<独立评审.json>]"; exit 2)
	@$(PY) bridge/thinking_audit.py --book-dir "$(BOOK)" --source "$(SRC)" --ws "$(CURDIR)" $(if $(REVIEW),--review "$(REVIEW)")

candidate:
	@test -n "$(BOOK)" && test -n "$(SRC)" || (echo "用法: make candidate BOOK=books/<slug> SRC=<原文> [REVIEW=<独立评审.json>]"; exit 2)
	@$(PY) bridge/build_book_skill.py candidate --book-dir "$(BOOK)" --source "$(SRC)" --ws "$(CURDIR)" $(if $(REVIEW),--review "$(REVIEW)") $(if $(TASK),--task "$(TASK)")

eval-preflight:
	@test -n "$(CANDIDATE)" && test -n "$(SUITE)" || (echo "用法: make eval-preflight CANDIDATE=<候选目录> SUITE=<suite.json|cases.yaml> [PRODUCTION=<产线目录>] [MODE=acceptance|diagnostic]"; exit 2)
	@case "$(SUITE)" in \
		*.json) $(PY) bridge/production_eval.py preflight --candidate "$(CANDIDATE)" --suite "$(SUITE)" $(if $(PRODUCTION),--production "$(PRODUCTION)") ;; \
		*) $(PY) bridge/eval_preflight.py --candidate "$(CANDIDATE)" --suite "$(SUITE)" $(if $(MODE),--mode "$(MODE)") ;; \
	esac

eval-report:
	@test -n "$(RUN)" || (echo "用法: make eval-report RUN=<评测目录>"; exit 2)
	@$(PY) bridge/eval_book_skill.py report --run-dir "$(RUN)"

publish:
	@test -n "$(CANDIDATE)" && test -n "$(ACCEPTANCE)" && test -n "$(OUT)" || (echo "用法: make publish CANDIDATE=<候选> ACCEPTANCE=<验收记录> OUT=<安装目标>"; exit 2)
	@$(PY) bridge/build_book_skill.py publish --candidate "$(CANDIDATE)" --acceptance "$(ACCEPTANCE)" --out "$(OUT)"

lint-svg:
	@test -n "$(FILE)" || (echo "用法: make lint-svg FILE=<路径.svg>（可多文件）"; exit 2)
	@node $(SVG_LINT) $(FILE)

new-book:
	@test -n "$(BOOK)" || (echo "用法: make new-book BOOK=<slug> [TITLE=<书名>]"; exit 2)
	@mkdir -p books/$(BOOK)
	@if [ ! -f books/$(BOOK)/PIPELINE_STATE.md ]; then \
		printf '# PIPELINE_STATE\n\n当前阶段: 0（Adler 整书理解，未开始）\n已完成: （无）\n书名: $(TITLE)\n' \
			> books/$(BOOK)/PIPELINE_STATE.md; \
		echo "已建 books/$(BOOK)/（PIPELINE_STATE.md 就绪，阶段 0 待开始）"; \
		else echo "books/$(BOOK)/ 已存在，跳过（不覆盖断点续跑状态）"; fi

dsh-pack:
	@python3 scripts/pack_dsh.py --also-latest

dsh-pack-full:
	@python3 scripts/pack_dsh.py --include-installed --also-latest

dsh-install:
	@python3 scripts/install_dsh.py $(if $(MODE),--mode "$(MODE)") $(if $(PROFILE),--profile "$(PROFILE)") $(if $(WS),--ws "$(WS)") $(if $(BOOTSTRAP_WS),--bootstrap-ws "$(BOOTSTRAP_WS)") $(if $(LINK),--link) $(if $(INCLUDE_INSTALLED),--include-installed)

dsh-register-skill:
	@test -n "$(SKILL)" || (echo "用法: make dsh-register-skill SKILL=<已验收Skill目录> [SLUG=<名称>]"; exit 2)
	@python3 scripts/install_dsh.py --register-skill "$(SKILL)" $(if $(SLUG),--slug "$(SLUG)") $(if $(WS),--ws "$(WS)")

dsh-verify:
	@python3 scripts/install_dsh.py --verify $(if $(PROFILE),--profile "$(PROFILE)") $(if $(WS),--ws "$(WS)")
