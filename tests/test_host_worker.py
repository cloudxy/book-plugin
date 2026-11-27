# -*- coding: utf-8 -*-
"""host_worker 信封合同：用假 codex 可执行件注入 PATH，全程无真实 CLI/网络。

被测不变量：packet 经 stdin 进、结果/executor/usage JSON 经 stdout 出；
schema 只在有结构化合同时附带；CLI 失败必须非零退出。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST_WORKER = ROOT / "bridge" / "host_worker.py"

FAKE_CODEX = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 假 codex CLI：按 mode 控制文件回放事件，并记录收到的参数。
import json, os, sys
argv = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
record = {"argv": argv, "schema_attached": "--output-schema" in argv, "schema": None}
if record["schema_attached"]:
    i = argv.index("--output-schema")
    record["schema"] = json.loads(open(argv[i + 1], encoding="utf-8").read())
json.dump(record, open(os.path.join(here, "argv-record.json"), "w", encoding="utf-8"))
mode = open(os.path.join(here, "mode"), encoding="utf-8").read().strip()
if mode == "fail":
    sys.stderr.write("synthetic CLI failure")
    raise SystemExit(3)
target = argv[argv.index("--output-last-message") + 1]
project = argv[argv.index("--cd") + 1]
record["project_files"] = sorted(os.path.relpath(os.path.join(r, f), project) for r, _, fs in os.walk(project) for f in fs)
record["prompt"] = sys.stdin.read()
json.dump(record, open(os.path.join(here, "argv-record.json"), "w", encoding="utf-8"))
open(target, "w", encoding="utf-8").write(json.dumps(
    {"covered_units": ["u1"], "findings": "synthetic observation",
     "limitations": [], "open_connections": []}))
print("not-json-noise")
print(json.dumps({"type": "thread.started", "thread_id": "th-syn-1"}))
if mode == "host":
    print(json.dumps({"type": "item.completed", "item": {"type": "command_execution",
          "command": "bash -lc 'cat .agents/skills/demo/SKILL.md && cat .agents/skills/demo/references/abilities.md'"}}))
else:
    print(json.dumps({"type": "item.completed", "item": {"type": "command_execution"}}))
print(json.dumps({"type": "turn.completed", "usage": {"total_tokens": 42}}))
'''


class HostWorkerEnvelope(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-host-worker-test-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.bin = self.ws / "bin"
        self.bin.mkdir()
        fake = self.bin / "codex"
        fake.write_text(FAKE_CODEX, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}")

    def set_mode(self, mode):
        (self.bin / "mode").write_text(mode, encoding="utf-8")

    def run_worker(self, packet):
        return subprocess.run([sys.executable, "-B", str(HOST_WORKER)],
                              input=json.dumps(packet, ensure_ascii=False), text=True,
                              capture_output=True, env=self.env)

    def record(self):
        return json.loads((self.bin / "argv-record.json").read_text(encoding="utf-8"))

    def test_synthesize_packet_attaches_schema_and_parses_events(self):
        self.set_mode("ok")
        result = self.run_worker({"stage": "synthesize", "source_units": ["u1"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertEqual(envelope["result"]["findings"], "synthetic observation")
        self.assertEqual(envelope["executor"]["host"], "codex-cli")
        self.assertEqual(envelope["executor"]["session_id"], "th-syn-1")
        self.assertEqual(envelope["executor"]["observed_tool_events"], ["command_execution"])
        self.assertEqual(envelope["usage"], {"total_tokens": 42})
        self.assertTrue(envelope["executor"]["structured_output"])
        record = self.record()
        self.assertTrue(record["schema_attached"])
        self.assertIn("examples", record["schema"]["properties"])   # synthesize 合同含 examples

    def test_host_loading_installs_skill_without_inlining_it(self):
        self.set_mode("host")
        skill = self.ws / "run" / "relocated" / "skill"
        (skill / "references").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: demo\n---\nSECRET-INLINE-MARKER", encoding="utf-8")
        (skill / "references" / "abilities.md").write_text("abilities", encoding="utf-8")
        packet = {"loading": "host", "skill_dir": "relocated/skill", "skill_name": "demo", "instruction": "answer",
                  "conversation": [{"role": "user", "content": "question"}]}
        result = subprocess.run([sys.executable, "-B", str(HOST_WORKER)], input=json.dumps(packet), text=True,
                                capture_output=True, env=self.env, cwd=self.ws / "run")
        self.assertEqual(result.returncode, 0, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertEqual(envelope["executor"]["observed_reads"], ["SKILL.md", "references/abilities.md"])
        record = self.record()
        self.assertIn(".agents/skills/demo/SKILL.md", record["project_files"])
        self.assertNotIn("SECRET-INLINE-MARKER", record["prompt"])
        self.assertNotIn("relocated/skill", record["prompt"])

    def test_unknown_stage_sends_no_schema(self):
        self.set_mode("ok")
        result = self.run_worker({"stage": "unstructured"})
        self.assertEqual(result.returncode, 0, result.stderr)
        envelope = json.loads(result.stdout)
        self.assertFalse(envelope["executor"]["structured_output"])
        self.assertFalse(self.record()["schema_attached"])

    def test_cli_failure_exits_nonzero_without_envelope(self):
        self.set_mode("fail")
        result = self.run_worker({"stage": "read"})
        self.assertEqual(result.returncode, 3)          # 透传 CLI 退出码
        self.assertNotIn('"result"', result.stdout)


FAKE_CODEX_WITH_MODEL = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json, os, sys
argv = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
record = {"argv": argv}
json.dump(record, open(os.path.join(here, "codex-model-record.json"), "w", encoding="utf-8"))
mode = open(os.path.join(here, "mode"), encoding="utf-8").read().strip()
target = argv[argv.index("--output-last-message") + 1]
sys.stdin.read()
open(target, "w", encoding="utf-8").write(json.dumps({"answer": "ok"}))
if mode == "event-model":
    print(json.dumps({"type": "thread.started", "thread_id": "th-m-1", "model": "gpt-5.4-codex"}))
elif mode == "session-meta-model":
    print(json.dumps({"type": "session.meta", "session_id": "sm-1", "payload": {"model": "o3-real"}}))
else:
    print(json.dumps({"type": "thread.started", "thread_id": "th-m-2"}))
print(json.dumps({"type": "turn.completed", "usage": {"total_tokens": 17}}))
'''

FAKE_CLAUDE = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json, os, sys
argv = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
cwd = os.getcwd()
record = {
    "argv": argv,
    "schema_attached": "--json-schema" in argv,
    "schema": json.loads(argv[argv.index("--json-schema") + 1]) if "--json-schema" in argv else None,
    "project_files": sorted(os.path.relpath(os.path.join(r, f), cwd) for r, _, fs in os.walk(cwd) for f in fs),
    "prompt": sys.stdin.read(),
}
json.dump(record, open(os.path.join(here, "claude-record.json"), "w", encoding="utf-8"))
mode = open(os.path.join(here, "claude-mode"), encoding="utf-8").read().strip()
if mode == "fail":
    sys.stderr.write("synthetic claude failure")
    raise SystemExit(7)
if mode == "is-error":
    print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "session_id": "cl-err", "result": "boom"}))
    raise SystemExit(0)
print(json.dumps({"type": "system", "subtype": "init", "session_id": "cl-syn-1", "model": "claude-sonnet-4-6"}))
if mode == "host":
    print(json.dumps({
        "type": "assistant",
        "session_id": "cl-syn-1",
        "message": {
            "model": "claude-sonnet-4-6",
            "content": [
                {"type": "tool_use", "id": "tu-1", "name": "Skill", "input": {"skill": "demo"}},
                {"type": "tool_use", "id": "tu-2", "name": "Read", "input": {"file_path": os.path.join(cwd, ".claude/skills/demo/references/abilities.md")}},
            ],
        },
    }))
    payload = {"answer": "claude host answer"}
else:
    print(json.dumps({
        "type": "assistant",
        "session_id": "cl-syn-1",
        "message": {
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": json.dumps({"covered_units": ["u1"], "findings": "claude ok", "limitations": [], "open_connections": []})}],
        },
    }))
    payload = {"covered_units": ["u1"], "findings": "claude ok", "limitations": [], "open_connections": []}
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": "cl-syn-1",
    "result": json.dumps(payload),
    "usage": {"input_tokens": 120, "output_tokens": 35},
}))
'''

FAKE_AGY = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json, os, sys
argv = sys.argv[1:]
here = os.path.dirname(os.path.abspath(__file__))
cwd = os.getcwd()
record = {
    "argv": argv,
    "schema_attached": "--json-schema" in argv,
    "schema": json.loads(argv[argv.index("--json-schema") + 1]) if "--json-schema" in argv else None,
    "project_files": sorted(os.path.relpath(os.path.join(r, f), cwd) for r, _, fs in os.walk(cwd) for f in fs),
    "prompt": sys.stdin.read(),
}
json.dump(record, open(os.path.join(here, "agy-record.json"), "w", encoding="utf-8"))
mode = open(os.path.join(here, "agy-mode"), encoding="utf-8").read().strip()
if mode == "fail":
    sys.stderr.write("synthetic agy failure")
    raise SystemExit(5)
if mode == "single-json":
    print(json.dumps({
        "conversation_id": "agy-conv-9",
        "model": "gemini-3-pro",
        "usage": {"prompt_tokens": 80, "completion_tokens": 20},
        "result": {"covered_units": ["u1"], "findings": "agy single json", "limitations": [], "open_connections": []},
    }))
    raise SystemExit(0)
print(json.dumps({"type": "session.started", "conversation_id": "agy-syn-1", "model": "gemini-3-pro"}))
if mode == "host":
    print(json.dumps({
        "type": "tool_use",
        "name": "read_file",
        "arguments": json.dumps({"Path": os.path.join(cwd, ".agents/skills/demo/SKILL.md")}),
    }))
    print(json.dumps({
        "type": "file_read",
        "path": ".agents/skills/demo/references/abilities.md",
    }))
    print(json.dumps({
        "type": "result",
        "conversation_id": "agy-syn-1",
        "structured_output": {"answer": "agy host answer"},
        "usage": {"total_tokens": 99},
    }))
else:
    print(json.dumps({
        "type": "result",
        "conversation_id": "agy-syn-1",
        "result": json.dumps({"covered_units": ["u1"], "findings": "agy ok", "limitations": [], "open_connections": []}),
        "usage": {"total_tokens": 64},
    }))
'''

FAKE_CUSTOM = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
cwd = os.getcwd()
packet = json.loads(sys.stdin.read())
schema_file = os.environ.get("BOOK_WORKER_SCHEMA_FILE")
record = {
    "packet": packet,
    "schema_present": bool(schema_file and os.path.isfile(schema_file)),
    "model_env": os.environ.get("BOOK_WORKER_MODEL"),
    "project_files": sorted(os.path.relpath(os.path.join(r, f), cwd) for r, _, fs in os.walk(cwd) for f in fs),
}
json.dump(record, open(os.path.join(here, "custom-record.json"), "w", encoding="utf-8"))
if packet.get("fail_me"):
    sys.stderr.write("custom failure")
    raise SystemExit(9)
if packet.get("loading") == "host":
    print(json.dumps({
        "result": {"answer": "custom host answer"},
        "executor": {"host": "custom-bridge", "model": "custom-m1", "session_id": "cu-1"},
        "events": [{"type": "read_file", "path": ".agents/skills/demo/SKILL.md"}],
        "usage": {"total_tokens": 11},
    }))
else:
    print(json.dumps({"covered_units": ["u1"], "findings": "custom raw", "limitations": [], "open_connections": []}))
'''


class HostWorkerMultiAdapterAndReads(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="book-host-multi-test-")
        self.addCleanup(self.temp.cleanup)
        self.ws = Path(self.temp.name)
        self.bin = self.ws / "bin"
        self.bin.mkdir()
        self.env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}")
        self.env.pop("BOOK_WORKER_ADAPTER", None)

    def _install_bin(self, name, script):
        path = self.bin / name
        path.write_text(script, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return path

    def _make_relocated_skill(self):
        skill = self.ws / "run" / "relocated" / "skill"
        (skill / "references").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: demo\n---\nSECRET-INLINE-MARKER", encoding="utf-8")
        (skill / "references" / "abilities.md").write_text("abilities", encoding="utf-8")
        return {
            "loading": "host",
            "skill_dir": "relocated/skill",
            "skill_name": "demo",
            "instruction": "answer",
            "conversation": [{"role": "user", "content": "question"}],
        }

    def test_codex_reports_real_model_from_events_and_cli_flag(self):
        self._install_bin("codex", FAKE_CODEX_WITH_MODEL)

        # 1. Event-exposed model in thread.started
        (self.bin / "mode").write_text("event-model", encoding="utf-8")
        res = subprocess.run([sys.executable, "-B", str(HOST_WORKER)],
                             input=json.dumps({"stage": "unstructured"}), text=True,
                             capture_output=True, env=self.env)
        self.assertEqual(res.returncode, 0, res.stderr)
        env1 = json.loads(res.stdout)
        self.assertEqual(env1["executor"]["model"], "gpt-5.4-codex")
        self.assertEqual(env1["executor"]["session_id"], "th-m-1")

        # 2. Event-exposed model in session.meta payload
        (self.bin / "mode").write_text("session-meta-model", encoding="utf-8")
        res2 = subprocess.run([sys.executable, "-B", str(HOST_WORKER)],
                              input=json.dumps({"stage": "unstructured"}), text=True,
                              capture_output=True, env=self.env)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        env2 = json.loads(res2.stdout)
        self.assertEqual(env2["executor"]["model"], "o3-real")
        self.assertEqual(env2["executor"]["session_id"], "sm-1")

        # 3. No event model -> --model forwarded to CLI and recorded in executor.model
        (self.bin / "mode").write_text("no-model", encoding="utf-8")
        res3 = subprocess.run([sys.executable, "-B", str(HOST_WORKER), "--model", "gpt-5-mini"],
                              input=json.dumps({"stage": "unstructured"}), text=True,
                              capture_output=True, env=self.env)
        self.assertEqual(res3.returncode, 0, res3.stderr)
        env3 = json.loads(res3.stdout)
        self.assertEqual(env3["executor"]["model"], "gpt-5-mini")
        rec = json.loads((self.bin / "codex-model-record.json").read_text(encoding="utf-8"))
        self.assertIn("--model", rec["argv"])
        self.assertIn("gpt-5-mini", rec["argv"])

    def test_observed_reads_recognizes_native_tools_and_multi_host_prefixes(self):
        sys.path.insert(0, str(ROOT / "bridge"))
        from host_worker import observed_reads

        events = [
            {"type": "command_execution", "command": "cat .claude/skills/demo/SKILL.md && cat .grok/skills/demo/references/r1.md"},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/tmp/ws/.claude/skills/demo/references/abilities.md"}},
            {"type": "tool_use", "name": "read_file", "arguments": json.dumps({"Path": "/tmp/ws/.agents/skills/demo/references/examples.md"})},
            {"type": "file_read", "path": ".grok/skills/demo/references/profile.md"},
            {"type": "view_file", "target": "/tmp/ws/.agents/skills/demo/references/model.yaml"},
            {"type": "tool_use", "name": "Skill", "input": {"skill": "demo"}},
            {"type": "skill_load", "skill": "demo"},
            # Negative noise: other skills and unrelated paths must not be included
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/tmp/ws/.claude/skills/other/SKILL.md"}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/etc/hosts"}},
            {"type": "tool_use", "name": "Skill", "input": {"skill": "other"}},
        ]
        self.assertEqual(
            observed_reads(events, "demo"),
            [
                "SKILL.md",
                "references/abilities.md",
                "references/examples.md",
                "references/model.yaml",
                "references/profile.md",
                "references/r1.md",
            ],
        )

        # Skill-load alone should mark SKILL.md
        self.assertEqual(observed_reads([{"type": "skill_load", "skill": "demo"}], "demo"), ["SKILL.md"])
        # Unrelated skill must yield empty
        self.assertEqual(
            observed_reads([{"type": "tool_use", "name": "Read", "input": {"file_path": "/tmp/ws/.claude/skills/other/SKILL.md"}}], "demo"),
            [],
        )

    def test_claude_adapter_envelope_schema_host_loading_and_failure(self):
        self._install_bin("claude", FAKE_CLAUDE)

        # Standard structured packet via env var BOOK_WORKER_ADAPTER
        (self.bin / "claude-mode").write_text("ok", encoding="utf-8")
        env = dict(self.env, BOOK_WORKER_ADAPTER="claude")
        res = subprocess.run([sys.executable, "-B", str(HOST_WORKER), "--model", "sonnet"],
                             input=json.dumps({"stage": "synthesize", "source_units": ["u1"]}),
                             text=True, capture_output=True, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        envelope = json.loads(res.stdout)
        self.assertEqual(envelope["result"]["findings"], "claude ok")
        self.assertEqual(envelope["executor"]["host"], "claude-cli")
        self.assertEqual(envelope["executor"]["model"], "claude-sonnet-4-6")
        self.assertEqual(envelope["executor"]["session_id"], "cl-syn-1")
        self.assertEqual(envelope["usage"], {"input_tokens": 120, "output_tokens": 35})
        self.assertTrue(envelope["executor"]["structured_output"])
        rec = json.loads((self.bin / "claude-record.json").read_text(encoding="utf-8"))
        self.assertTrue(rec["schema_attached"])
        self.assertIn("-p", rec["argv"])
        self.assertIn("stream-json", rec["argv"])
        self.assertIn("--verbose", rec["argv"])
        self.assertIn("--model", rec["argv"])

        # Host loading: dual mounts .claude/skills and .agents/skills, no inline leak, observes Read + Skill
        (self.bin / "claude-mode").write_text("host", encoding="utf-8")
        packet = self._make_relocated_skill()
        res_host = subprocess.run([sys.executable, "-B", str(HOST_WORKER), "--adapter", "claude"],
                                  input=json.dumps(packet), text=True, capture_output=True,
                                  env=self.env, cwd=self.ws / "run")
        self.assertEqual(res_host.returncode, 0, res_host.stderr)
        env_host = json.loads(res_host.stdout)
        self.assertEqual(env_host["result"]["answer"], "claude host answer")
        self.assertEqual(env_host["executor"]["observed_tool_events"], ["Skill", "Read"])
        self.assertEqual(env_host["executor"]["observed_reads"], ["SKILL.md", "references/abilities.md"])
        rec_host = json.loads((self.bin / "claude-record.json").read_text(encoding="utf-8"))
        self.assertIn(".claude/skills/demo/SKILL.md", rec_host["project_files"])
        self.assertIn(".agents/skills/demo/SKILL.md", rec_host["project_files"])
        self.assertNotIn("SECRET-INLINE-MARKER", rec_host["prompt"])
        self.assertNotIn("relocated/skill", rec_host["prompt"])

        # Non-zero CLI failure exits non-zero without envelope
        (self.bin / "claude-mode").write_text("fail", encoding="utf-8")
        res_fail = subprocess.run([sys.executable, "-B", str(HOST_WORKER), "--adapter", "claude"],
                                  input=json.dumps({"stage": "read"}), text=True, capture_output=True, env=self.env)
        self.assertEqual(res_fail.returncode, 7)
        self.assertNotIn('"result"', res_fail.stdout)

        # is_error result exits non-zero without envelope
        (self.bin / "claude-mode").write_text("is-error", encoding="utf-8")
        res_err = subprocess.run([sys.executable, "-B", str(HOST_WORKER), "--adapter", "claude"],
                                 input=json.dumps({"stage": "read"}), text=True, capture_output=True, env=self.env)
        self.assertNotEqual(res_err.returncode, 0)
        self.assertNotIn('"result"', res_err.stdout)

    def test_agy_adapter_envelope_schema_host_loading_and_failure(self):
        fake_agy = self._install_bin("custom-agy-bin", FAKE_AGY)

        # Stream-json with --binary override and schema
        (self.bin / "agy-mode").write_text("ok", encoding="utf-8")
        res = subprocess.run(
            [sys.executable, "-B", str(HOST_WORKER), "--adapter", "agy", "--binary", str(fake_agy), "--model", "gemini-3-pro"],
            input=json.dumps({"stage": "read"}), text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        envelope = json.loads(res.stdout)
        self.assertEqual(envelope["result"]["findings"], "agy ok")
        self.assertEqual(envelope["executor"]["host"], "agy-cli")
        self.assertEqual(envelope["executor"]["model"], "gemini-3-pro")
        self.assertEqual(envelope["executor"]["session_id"], "agy-syn-1")
        self.assertEqual(envelope["usage"], {"total_tokens": 64})
        self.assertTrue(envelope["executor"]["structured_output"])
        rec = json.loads((self.bin / "agy-record.json").read_text(encoding="utf-8"))
        self.assertTrue(rec["schema_attached"])

        # Single-JSON output format
        (self.bin / "agy-mode").write_text("single-json", encoding="utf-8")
        res_single = subprocess.run(
            [sys.executable, "-B", str(HOST_WORKER), "--adapter", "agy", "--binary", str(fake_agy)],
            input=json.dumps({"stage": "unstructured"}), text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(res_single.returncode, 0, res_single.stderr)
        env_single = json.loads(res_single.stdout)
        self.assertEqual(env_single["result"]["findings"], "agy single json")
        self.assertEqual(env_single["executor"]["session_id"], "agy-conv-9")
        self.assertEqual(env_single["executor"]["model"], "gemini-3-pro")
        self.assertFalse(env_single["executor"]["structured_output"])

        # Host loading: mounts .agents/skills, observes read_file & file_read, no inline leak
        (self.bin / "agy-mode").write_text("host", encoding="utf-8")
        packet = self._make_relocated_skill()
        res_host = subprocess.run(
            [sys.executable, "-B", str(HOST_WORKER), "--adapter", "agy", "--binary", str(fake_agy)],
            input=json.dumps(packet), text=True, capture_output=True, env=self.env, cwd=self.ws / "run",
        )
        self.assertEqual(res_host.returncode, 0, res_host.stderr)
        env_host = json.loads(res_host.stdout)
        self.assertEqual(env_host["result"]["answer"], "agy host answer")
        self.assertEqual(env_host["executor"]["observed_tool_events"], ["read_file", "file_read"])
        self.assertEqual(env_host["executor"]["observed_reads"], ["SKILL.md", "references/abilities.md"])
        rec_host = json.loads((self.bin / "agy-record.json").read_text(encoding="utf-8"))
        self.assertIn(".agents/skills/demo/SKILL.md", rec_host["project_files"])
        self.assertNotIn("SECRET-INLINE-MARKER", rec_host["prompt"])
        self.assertNotIn("relocated/skill", rec_host["prompt"])

        # Non-zero CLI failure exits non-zero without envelope
        (self.bin / "agy-mode").write_text("fail", encoding="utf-8")
        res_fail = subprocess.run(
            [sys.executable, "-B", str(HOST_WORKER), "--adapter", "agy", "--binary", str(fake_agy)],
            input=json.dumps({"stage": "read"}), text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(res_fail.returncode, 5)
        self.assertNotIn('"result"', res_fail.stdout)

    def test_custom_adapter_protocol_host_loading_and_failure(self):
        fake_custom = self._install_bin("custom-worker", FAKE_CUSTOM)
        custom_argv = json.dumps([str(fake_custom)])

        # Standard packet returning raw result JSON
        res = subprocess.run(
            [sys.executable, "-B", str(HOST_WORKER), "--adapter", "custom", "--custom-cmd", custom_argv, "--model", "my-custom-m"],
            input=json.dumps({"stage": "read"}), text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        env1 = json.loads(res.stdout)
        self.assertEqual(env1["result"]["findings"], "custom raw")
        self.assertEqual(env1["executor"]["host"], "custom-cli")
        self.assertEqual(env1["executor"]["model"], "my-custom-m")
        self.assertTrue(env1["executor"]["structured_output"])
        rec1 = json.loads((self.bin / "custom-record.json").read_text(encoding="utf-8"))
        self.assertTrue(rec1["schema_present"])
        self.assertEqual(rec1["model_env"], "my-custom-m")

        # Host loading returning envelope with events
        packet = self._make_relocated_skill()
        res_host = subprocess.run(
            [sys.executable, "-B", str(HOST_WORKER), "--adapter", "custom", "--custom-cmd", custom_argv],
            input=json.dumps(packet), text=True, capture_output=True, env=self.env, cwd=self.ws / "run",
        )
        self.assertEqual(res_host.returncode, 0, res_host.stderr)
        env_host = json.loads(res_host.stdout)
        self.assertEqual(env_host["result"]["answer"], "custom host answer")
        self.assertEqual(env_host["executor"]["host"], "custom-bridge")
        self.assertEqual(env_host["executor"]["model"], "custom-m1")
        self.assertEqual(env_host["executor"]["observed_reads"], ["SKILL.md"])

        # Failure exit code propagates
        res_fail = subprocess.run(
            [sys.executable, "-B", str(HOST_WORKER), "--adapter", "custom", "--custom-cmd", custom_argv],
            input=json.dumps({"stage": "unstructured", "fail_me": True}), text=True, capture_output=True, env=self.env,
        )
        self.assertEqual(res_fail.returncode, 9)
        self.assertNotIn('"result"', res_fail.stdout)


if __name__ == "__main__":
    unittest.main()
