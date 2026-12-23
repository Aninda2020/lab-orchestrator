"""Cross-platform unit tests for lab-orchestrator."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from lab_orchestrator import __version__, cli, core


class TestLabOrchestratorCore(unittest.TestCase):
    def test_default_agy_models_by_stage(self) -> None:
        self.assertEqual(
            core.resolve_agy_model("01_plan", {"task_id": "p1"}, {}),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            core.resolve_agy_model("02_scientists", {"task_id": "s1"}, {}),
            "gemini-4-neon-high",
        )
        self.assertEqual(
            core.resolve_agy_model("03_qc", {"task_id": "q1"}, {}),
            "gemini-4-neon-xhigh",
        )
        self.assertEqual(
            core.resolve_agy_model("04_final", {"task_id": "f1"}, {}),
            "gemini-4-neon-high",
        )

    def test_claude_blocked_on_agy_by_default(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k != "LAB_ORCH_ALLOW_PARTNER_MODELS"}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with self.assertRaises(ValueError):
                core.resolve_agy_model(
                    "02_scientists",
                    {"task_id": "s1", "model": "claude-opus-5-5-high"},
                    {},
                )
            # Explicit opt-in override works
            self.assertEqual(
                core.resolve_agy_model(
                    "02_scientists",
                    {"task_id": "s1", "model": "claude-opus-5-5-high", "allow_non_gemini_on_agy": True},
                    {},
                ),
                "claude-opus-5-5-high",
            )

    def test_unwrap_qc_json_response_and_result(self) -> None:
        wrapped_agy = {
            "conversation_id": "abc",
            "status": "SUCCESS",
            "response": '```json\n{"overall_status": "pass", "claims": [{"verdict": "supported"}]}\n```',
        }
        unwrapped = core._unwrap_qc_json(wrapped_agy)
        self.assertEqual(unwrapped["overall_status"], "pass")
        self.assertEqual(len(unwrapped["claims"]), 1)

        wrapped_claude = {
            "result": '{"overall_status": "warn", "claims": [{"verdict": "needs_rewording"}]}'
        }
        unwrapped2 = core._unwrap_qc_json(wrapped_claude)
        self.assertEqual(unwrapped2["overall_status"], "warn")

    def test_aggregate_qc_summary_skips_done_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "_orchestration" / "job1"
            for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
                (run_dir / sub).mkdir(parents=True, exist_ok=True)

            qc_file = run_dir / "03_qc" / "claude_qc.json"
            done_file = run_dir / "03_qc" / "claude_qc_DONE.json"
            qc_file.write_text(
                json.dumps({
                    "audited_task": "sci_1",
                    "overall_status": "pass",
                    "claims": [
                        {"claim": "c1", "verdict": "supported"},
                        {"claim": "c2", "verdict": "needs_rewording"},
                    ],
                }),
                encoding="utf-8",
            )
            done_file.write_text(
                json.dumps({"task_id": "qc_1", "status": "done", "output_files": [str(qc_file)]}),
                encoding="utf-8",
            )

            spec = core.normalize_spec({
                "campaign_name": "unit_test",
                "project_dir": str(root),
                "stages": {
                    "03_qc": [
                        {
                            "task_id": "qc_1",
                            "backend": "external_handoff",
                            "prompt": "Audit",
                            "output_files": [str(qc_file)],
                        }
                    ]
                },
            })
            state = core.make_initial_state(spec, "job1", run_dir, "lab_job1")
            state["tasks"]["qc_1"]["output_files"] = [str(qc_file), str(done_file)]
            core.atomic_write_json(run_dir / "spec.json", spec)
            core.atomic_write_json(run_dir / "state.json", state)

            orch = core.CampaignRunner(run_dir)
            orch._aggregate_qc_summary()
            summary = core.read_json(run_dir / "03_qc" / "qc_summary.json")
            self.assertEqual(len(summary["audits"]), 1)
            self.assertEqual(summary["audits"][0]["overall_status"], "pass")
            self.assertEqual(summary["totals"]["supported"], 1)
            self.assertEqual(summary["totals"]["needs_rewording"], 1)
            self.assertEqual(summary["totals"]["unsupported"], 0)

    def test_cli_init_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "skill"
            out_ex = Path(td) / "example.json"
            self.assertEqual(cli.main(["init-skill", "--out", str(out_dir)]), 0)
            self.assertEqual(cli.main(["init-example", "--out", str(out_ex)]), 0)
            # Without --force, overwriting existing files must fail cleanly
            buf_err = io.StringIO()
            with contextlib.redirect_stderr(buf_err):
                self.assertEqual(cli.main(["init-skill", "--out", str(out_dir)]), 1)
                self.assertEqual(cli.main(["init-example", "--out", str(out_ex)]), 1)
            # With --force, overwriting succeeds
            self.assertEqual(cli.main(["init-skill", "--out", str(out_dir), "--force"]), 0)
            self.assertEqual(cli.main(["init-example", "--out", str(out_ex), "--force"]), 0)
            self.assertTrue((out_dir / "SKILL.md").exists())
            self.assertTrue(out_ex.exists())
            parsed = json.loads(out_ex.read_text(encoding="utf-8"))
            self.assertIn("stages", parsed)

    def test_example_campaign_schema_and_models(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_ex = Path(td) / "example.json"
            self.assertEqual(cli.main(["init-example", "--out", str(out_ex)]), 0)
            raw = json.loads(out_ex.read_text(encoding="utf-8"))
            norm = core.normalize_spec(raw)
            self.assertEqual(list(norm["stages"].keys()), list(core.STAGES_ORDER))
            for st, tasks in norm["stages"].items():
                for t in tasks:
                    if t["backend"] == "agy":
                        model = core.resolve_agy_model(st, t, norm)
                        self.assertTrue(model.startswith("gemini-"))

    def test_cli_help_and_version(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["--help"])
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("init-skill", out)
        self.assertIn("init-example", out)
        self.assertIn("--version", out)
        self.assertNotIn("_run", out)

        buf_empty = io.StringIO()
        with contextlib.redirect_stdout(buf_empty):
            rc_empty = cli.main([])
        self.assertEqual(rc_empty, 2)
        self.assertIn("init-skill", buf_empty.getvalue())

        buf_ver = io.StringIO()
        with contextlib.redirect_stdout(buf_ver):
            rc_ver = cli.main(["--version"])
        self.assertEqual(rc_ver, 0)
        self.assertEqual(buf_ver.getvalue().strip(), f"lab-orchestrator {__version__}")

    def test_missing_tmux_is_handled_cleanly(self) -> None:
        with mock.patch("lab_orchestrator.core.shutil.which", return_value=None):
            self.assertFalse(core.tmux_session_exists("nonexistent_session"))

    def test_env_var_allows_partner_model_override(self) -> None:
        with mock.patch.dict(os.environ, {"LAB_ORCH_ALLOW_PARTNER_MODELS": "1"}):
            model = core.resolve_agy_model(
                "02_scientists",
                {"task_id": "s1", "model": "claude-opus-5-5-high"},
                {},
            )
            self.assertEqual(model, "claude-opus-5-5-high")

    def test_qc_gate_edge_cases_and_override(self) -> None:
        def make_qc_json(*verdicts: str, overall: str = "pass") -> str:
            return json.dumps({
                "overall_status": overall,
                "claims": [{"claim": f"c{i}", "verdict": v} for i, v in enumerate(verdicts)],
            })

        cases = [
            ("all_supported", make_qc_json("supported", "supported"), False),
            ("unsupported", make_qc_json("supported", "unsupported"), True),
            ("needs_rewording", make_qc_json("needs_rewording"), True),
            ("misspelt_verdict", make_qc_json("suported"), True),
            ("overall_revise", make_qc_json("supported", overall="revise"), True),
            ("no_claims", make_qc_json(), True),
            ("non_json", "I think it all looks fine", True),
            ("gemini_wrapper_supported", json.dumps({"response": make_qc_json("supported")}), False),
        ]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for idx, (name, body, expect_blocked) in enumerate(cases):
                run_dir = root / "_orchestration" / f"job_{idx}"
                for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
                    (run_dir / sub).mkdir(parents=True, exist_ok=True)
                qc_file = run_dir / "03_qc" / "q.json"
                qc_file.write_text(body, encoding="utf-8")
                spec = core.normalize_spec({
                    "campaign_name": name,
                    "project_dir": str(root),
                    "stages": {
                        "03_qc": [{"task_id": "qc", "backend": "shell", "command": "true", "output_file": str(qc_file)}]
                    },
                })
                state = core.make_initial_state(spec, f"job_{idx}", run_dir, f"lab_job_{idx}")
                state["tasks"]["qc"]["output_files"] = [str(qc_file)]
                core.atomic_write_json(run_dir / "spec.json", spec)
                core.atomic_write_json(run_dir / "state.json", state)

                runner = core.CampaignRunner(run_dir)
                runner._aggregate_qc_summary()
                blocked = runner._qc_gate_blocks()
                self.assertEqual(blocked, expect_blocked, f"Case '{name}' mismatch")
                if expect_blocked:
                    self.assertEqual(core.read_json(run_dir / "state.json")["status"], "qc_blocked")

            # Corrected audit clears gate on re-aggregation
            rd_fix = root / "_orchestration" / "job_1"
            (rd_fix / "03_qc" / "q.json").write_text(make_qc_json("supported", "supported"), encoding="utf-8")
            runner_fix = core.CampaignRunner(rd_fix, resume=True)
            runner_fix._aggregate_qc_summary()
            self.assertFalse(runner_fix._qc_gate_blocks())

            # Accepted override covers exact blocking list, but NOT a newly added issue
            rd_ov = root / "_orchestration" / "job_2"
            st_ov = core.read_json(rd_ov / "state.json")
            st_ov["qc_override"] = {
                "reason": "accepted rewording",
                "accepted_at": core.utc_now_iso(),
                "accepted": st_ov["qc_summary"]["blocking"],
            }
            core.atomic_write_json(rd_ov / "state.json", st_ov)
            runner_ov = core.CampaignRunner(rd_ov, resume=True)
            runner_ov._aggregate_qc_summary()
            self.assertFalse(runner_ov._qc_gate_blocks())

            (rd_ov / "03_qc" / "q.json").write_text(
                make_qc_json("needs_rewording", "unsupported"), encoding="utf-8"
            )
            runner_ov2 = core.CampaignRunner(rd_ov, resume=True)
            runner_ov2._aggregate_qc_summary()
            self.assertTrue(runner_ov2._qc_gate_blocks())

    def test_accept_qc_validation_in_cmd_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "_orchestration" / "job_val"
            for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
                (run_dir / sub).mkdir(parents=True, exist_ok=True)
            spec = core.normalize_spec({
                "campaign_name": "val",
                "project_dir": str(root),
                "stages": {"03_qc": [{"task_id": "qc", "backend": "shell", "command": "true"}]},
            })
            state = core.make_initial_state(spec, "job_val", run_dir, "lab_job_val")
            state["status"] = "failed"
            core.atomic_write_json(run_dir / "spec.json", spec)
            core.atomic_write_json(run_dir / "state.json", state)

            ns = core.build_parser().parse_args(["resume", "job_val", "--project-dir", str(root), "--accept-qc", "ok"])
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                rc = core.cmd_resume(ns)
            self.assertEqual(rc, 1)
            self.assertIn("qc_blocked", buf.getvalue())

            state["status"] = "qc_blocked"
            core.atomic_write_json(run_dir / "state.json", state)
            ns_empty = core.build_parser().parse_args(["resume", "job_val", "--project-dir", str(root), "--accept-qc", "   "])
            buf2 = io.StringIO()
            with contextlib.redirect_stderr(buf2):
                rc2 = core.cmd_resume(ns_empty)
            self.assertEqual(rc2, 1)

    def test_audit_hardening_regressions(self) -> None:
        # #21 unknown stage key rejected
        with self.assertRaises(ValueError):
            core.normalize_spec({"project_dir": ".", "stages": {"3_qc": [{"task_id": "a", "backend": "shell", "command": "true"}]}})
        # #14 path traversal in task_id rejected
        with self.assertRaises(ValueError):
            core.normalize_spec({"project_dir": ".", "stages": {"02_scientists": [{"task_id": "../bad", "backend": "shell", "command": "true"}]}})
        # #22 unknown depends_on, string depends_on, string raw_data_paths, bad backoff/parallel rejected
        with self.assertRaises(ValueError):
            core.normalize_spec({"project_dir": ".", "stages": {"02_scientists": [{"task_id": "a", "backend": "shell", "command": "true", "depends_on": ["typo"]}]}})
        with self.assertRaises(ValueError):
            core.normalize_spec({"project_dir": ".", "stages": {"02_scientists": [{"task_id": "a", "backend": "shell", "command": "true", "depends_on": "a"}]}})
        with self.assertRaises(ValueError):
            core.normalize_spec({"project_dir": ".", "raw_data_paths": "/a/b", "stages": {"01_plan": [{"task_id": "a", "backend": "shell", "command": "true"}]}})
        with self.assertRaises(ValueError):
            core.normalize_spec({"project_dir": ".", "max_parallel_qc": None, "stages": {"01_plan": [{"task_id": "a", "backend": "shell", "command": "true"}]}})
        with self.assertRaises(ValueError):
            core.normalize_spec({"project_dir": ".", "backoff_schedule": [], "stages": {"01_plan": [{"task_id": "a", "backend": "shell", "command": "true"}]}})

        # #17 / N12 / T8 / W5 transient vs ordinary error classification
        for transient_msg in (
            "500 Internal Server Error",
            "API Error: 500 oops",
            "HTTP/1.1 503",
            "429",
            "Error 429",
            "HTTP Error 429",
            "Error: 429",
            "Request failed with status code 429",
            '{"error":{"code":429}}',
            '{"error":{"code":503}}',
            "[429]",
            "You exceeded your current quota, please check your plan",
            "Quota exceeded for metric generate_requests_per_minute",
            "Individual quota reached. Resets in 2h",
            "Overloaded",
            "529 Overloaded",
            "No capacity available for model on the server",
            "503 UNAVAILABLE",
            "Error 503",
            "error code: 502",
            "operation timed out",
            "context deadline exceeded",
            "ECONNRESET",
            "RESOURCE_EXHAUSTED",
            "429 Too Many Requests",
        ):
            self.assertEqual(core.classify_error(transient_msg, 1), "transient", transient_msg)
        for non_transient_msg in (
            "aligned 500 sequences",
            "aligned 529 sequences",
            "error: overloaded operator not found",
            "storage quota limit reached",
            "buffer capacity exceeded by input",
            "disk quota exceeded",
            "solver timed out",
            "error 502 residues missing",
        ):
            self.assertEqual(core.classify_error(non_transient_msg, 1), "error", non_transient_msg)

        # #25 / T6 prose around single fenced QC JSON unwrapped; multiple/unfenced/malformed second blocks -> ambiguous
        prose = 'Here is the audit:\n```json\n{"overall_status": "pass", "claims": [{"verdict": "supported"}]}\n```\nDone.'
        self.assertEqual(core._unwrap_qc_json({"response": prose})["overall_status"], "pass")
        two_fences = (
            'Draft:\n```json\n{"overall_status": "pass", "claims": [{"verdict": "supported"}]}\n```\n'
            'Final:\n```json\n{"overall_status": "fail", "claims": [{"verdict": "unsupported"}]}\n```'
        )
        self.assertEqual(core._unwrap_qc_json({"response": two_fences})["overall_status"], "ambiguous")
        unfenced_second = (
            'Draft:\n```json\n{"overall_status": "pass", "claims": [{"verdict": "supported"}]}\n```\n'
            'Final: {"overall_status": "fail", "claims": [{"verdict": "unsupported"}]}'
        )
        self.assertEqual(core._unwrap_qc_json({"response": unfenced_second})["overall_status"], "ambiguous")
        malformed_second = (
            'Draft:\n```json\n{"overall_status": "pass", "claims": [{"verdict": "supported"}]}\n```\n'
            'Final:\n```json\n{"overall_status": "fail", "claims": [{"verdict": "unsupported"}],}\n```'
        )
        self.assertEqual(core._unwrap_qc_json({"response": malformed_second})["overall_status"], "ambiguous")

        # #13 / Bug G / T9 safe_shell_substitute handles bare, double-quoted, comments, and $() safely
        sub = core.safe_shell_substitute("ls {project_dir}", {"project_dir": "/tmp/a; touch PWNED; #x"})
        self.assertIn("'/tmp/a; touch PWNED; #x'", sub)
        sub_dq = core.safe_shell_substitute('ls "{project_dir}"', {"project_dir": "/tmp/p$(touch PWNED)"})
        self.assertEqual(sub_dq, 'ls "/tmp/p\\$(touch PWNED)"')
        sub_mid = core.safe_shell_substitute('cat "file:{run_dir}/x"', {"run_dir": "/my proj"})
        self.assertEqual(sub_mid, 'cat "file:/my proj/x"')
        sub_comment = core.safe_shell_substitute("# don't stop\nls {project_dir}", {"project_dir": "/tmp/p; touch PWNED; x"})
        self.assertIn("ls '/tmp/p; touch PWNED; x'", sub_comment)
        sub_cmdsub = core.safe_shell_substitute('echo "$(ls {project_dir})"', {"project_dir": "/tmp/p; touch PWNED; x"})
        self.assertEqual(sub_cmdsub, 'echo "$(ls \'/tmp/p; touch PWNED; x\')"')
        sub_heredoc = core.safe_shell_substitute(
            "cat <<EOF\nit's\nEOF\nls {project_dir}",
            {"project_dir": "/tmp/p; touch PWNED; x"},
        )
        self.assertIn("ls '/tmp/p; touch PWNED; x'", sub_heredoc)

        # Bug E sensitive env filter excludes API keys/tokens/secrets
        self.assertFalse(core._is_safe_tmux_env("MY_API_KEY"))
        self.assertFalse(core._is_safe_tmux_env("OPENAI_SECRET_TOKEN"))
        self.assertFalse(core._is_safe_tmux_env("LAB_ORCH_ALLOW_PARTNER_MODELS"))
        self.assertTrue(core._is_safe_tmux_env("FOO"))

        # T1/T3/delinput/N4b stash & restore semantics
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / "_orchestration" / "stash_test"
            for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
                (run_dir / sub).mkdir(parents=True, exist_ok=True)
            old_out = run_dir / "02_scientists" / "a.json"
            ckp_out = run_dir / "02_scientists" / "run.ckp.gz"
            resume_out = run_dir / "02_scientists" / "memo.db"
            ext_out = root / "master.tsv"
            old_out.write_text("old", encoding="utf-8")
            ckp_out.write_text("95%", encoding="utf-8")
            resume_out.write_text("state", encoding="utf-8")
            ext_out.write_text("row1\n", encoding="utf-8")
            spec = core.normalize_spec({
                "campaign_name": "stash_test",
                "project_dir": str(root),
                "stages": {
                    "02_scientists": [{
                        "task_id": "s",
                        "backend": "shell",
                        "command": "true",
                        "output_file": str(old_out),
                        "output_files": [str(ckp_out), str(resume_out), str(ext_out)],
                        "resume_files": [str(resume_out)],
                    }]
                },
            })
            state = core.make_initial_state(spec, "stash_test", run_dir, "lab_stash_test")
            core.atomic_write_json(run_dir / "spec.json", spec)
            core.atomic_write_json(run_dir / "state.json", state)
            runner = core.CampaignRunner(run_dir)
            task = spec["stages"]["02_scientists"][0]
            outs = [old_out, ckp_out, resume_out, ext_out]
            protected, ext_fps = runner._classify_protected_outputs(task, outs)
            self.assertIn(ckp_out.resolve(), protected)
            self.assertIn(resume_out.resolve(), protected)
            self.assertIn(ext_out.resolve(), protected)
            self.assertNotIn(old_out.resolve(), protected)
            # External project file is fingerprinted (must change to pass); checkpoints/resume_files are not
            self.assertIn(ext_out, ext_fps)
            self.assertNotIn(ckp_out, ext_fps)
            self.assertNotIn(resume_out, ext_fps)
            stashed = runner._stash_declared_outputs(task, outs, protected)
            self.assertFalse(old_out.exists())
            self.assertTrue(ckp_out.exists())
            self.assertTrue(resume_out.exists())
            self.assertTrue(ext_out.exists())
            runner._restore_stashed_outputs("s", stashed, "02_scientists")
            self.assertTrue(old_out.exists())
            self.assertEqual(old_out.read_text(encoding="utf-8"), "old")
            # Fingerprint includes (ino, mtime_ns, ctime_ns, size, sha256) and changes on rewrite
            fp1 = core._file_fingerprint(ext_out)
            self.assertIsNotNone(fp1)
            self.assertEqual(len(fp1), 5)
            self.assertEqual(core._file_fingerprint(ext_out), fp1)
            ext_out.write_text("row1\nrow2\n", encoding="utf-8")
            self.assertNotEqual(core._file_fingerprint(ext_out), fp1)

        # #8 exact tmux target prefix
        self.assertEqual(core._tmux_target("lab_run1"), "=lab_run1")
        self.assertEqual(core._tmux_target("=lab_run1"), "=lab_run1")

        # Fast tail_lines on multi-line file
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "big.log"
            p.write_text("\n".join(f"line_{i}" for i in range(5000)) + "\n", encoding="utf-8")
            self.assertEqual(core.tail_lines(p, 3), ["line_4997", "line_4998", "line_4999"])


def _qc(*tasks: str, verdict: str = "supported") -> str:
    """Return a QC verdict file that covers `tasks`."""
    return json.dumps({
        "audited_tasks": list(tasks),
        "overall_status": "pass",
        "claims": [{"claim": "c", "verdict": verdict}],
    })


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "needs a POSIX system with bash")
class TestOutputFreshness(unittest.TestCase):
    """A task counts as done only if it really produced its declared outputs.

    Tasks run through the real runner, without tmux. `agy` is a small stand-in script.
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.runs = 0
        for patcher in (
            mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}),
            mock.patch.object(core, "HEARTBEAT_INTERVAL_SEC", 0.05),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        # CampaignRunner.run() installs its own handlers
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

    def fake_agy(self, body: str) -> None:
        exe = self.bin / "agy"
        exe.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
        exe.chmod(0o755)

    def fake_agy_partial_then(self, target: Path, then: str) -> None:
        """First call writes part of `target` and hits a rate limit. The second call runs `then`."""
        flag = self.root / "first_call_done"
        self.fake_agy(
            f"if [ ! -e '{flag}' ]; then touch '{flag}'; printf '{{\"par' > '{target}'; "
            f"echo 'Error 429' >&2; exit 1; fi; {then}"
        )

    def new_run(self, stages: dict) -> Path:
        self.runs += 1
        job_id = f"job{self.runs}"
        run_dir = self.project / "_orchestration" / job_id
        for sub in ("logs", *core.STAGES_ORDER):
            (run_dir / sub).mkdir(parents=True)
        spec = core.normalize_spec({
            "project_dir": str(self.project),
            "backoff_schedule": [0.01],
            "stages": stages,
        })
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", core.make_initial_state(spec, job_id, run_dir, f"lab_{job_id}"))
        return run_dir

    def run_campaign(self, run_dir: Path, resume: bool = False) -> dict:
        with mock.patch.object(core.random, "uniform", return_value=0.0):
            core.CampaignRunner(run_dir, resume=resume).run()
        return core.read_json(run_dir / "state.json")

    def run_task(self, **task) -> dict:
        """Run one Stage 2 task and return its saved state."""
        self.last_run = self.new_run({"02_scientists": [{"task_id": "t", **task}]})
        return self.run_campaign(self.last_run)["tasks"]["t"]

    # -- Existing files outside the run directory -------------------------------------------

    def test_new_report_replaces_old_one_when_data_change(self) -> None:
        report = self.project / "report.md"
        run_dir = self.new_run({
            "02_scientists": [{
                "task_id": "s", "backend": "shell",
                "command": "echo data > {output_file}", "output_file": "02_scientists/x",
            }],
            "03_qc": [{
                "task_id": "q", "backend": "shell",
                "command": f"echo '{_qc('s')}' > {{output_file}}", "output_file": "03_qc/q.json",
            }],
            "04_final": [{"task_id": "f", "backend": "agy", "prompt": "p", "output_file": str(report)}],
        })
        self.fake_agy("""echo '{"response": "OLD report"}'""")
        self.assertEqual(self.run_campaign(run_dir)["status"], "done")
        self.assertEqual(report.read_text(encoding="utf-8").strip(), "OLD report")

        (run_dir / "02_scientists" / "x").unlink()
        self.fake_agy("""echo '{"response": "NEW report"}'""")
        self.assertEqual(self.run_campaign(run_dir, resume=True)["status"], "done")
        self.assertEqual(report.read_text(encoding="utf-8").strip(), "NEW report")
        backups = list((run_dir / "04_final" / ".stale").glob("report.md.*"))
        self.assertEqual([b.read_text(encoding="utf-8").strip() for b in backups], ["OLD report"])

    def test_worker_that_writes_nothing_fails(self) -> None:
        old = self.project / "table.json"
        old.write_text("old", encoding="utf-8")
        self.fake_agy("exit 0")
        for task in ({"backend": "agy", "prompt": "p"}, {"backend": "shell", "command": "true"}):
            with self.subTest(backend=task["backend"]):
                state = self.run_task(output_file=str(old), **task)
                self.assertEqual(state["status"], "failed")
                self.assertIn("not updated", state["last_error"])
                self.assertEqual(old.read_text(encoding="utf-8"), "old")

    def test_half_written_file_is_replaced_by_printed_answer(self) -> None:
        out = self.project / "answer.json"
        out.write_text('{"par', encoding="utf-8")
        self.fake_agy("""echo '{"full": 1}'""")
        self.assertEqual(self.run_task(backend="agy", prompt="p", output_file=str(out))["status"], "done")
        self.assertEqual(core.read_json(out), {"full": 1})

    def test_existing_file_that_is_updated_passes(self) -> None:
        out = self.project / "master.tsv"
        out.write_text("row1\n", encoding="utf-8")
        state = self.run_task(backend="shell", command="echo row2 >> {output_file}", output_file=str(out))
        self.assertEqual(state["status"], "done")
        self.assertEqual(out.read_text(encoding="utf-8"), "row1\nrow2\n")

    # -- Retries after a failed attempt that left a partial file ----------------------------

    def test_retry_that_prints_replaces_partial_file(self) -> None:
        out = self.project / "answer.json"
        out.write_text('{"orig": 1}', encoding="utf-8")
        self.fake_agy_partial_then(out, """echo '{"full": 1}'""")
        state = self.run_task(backend="agy", prompt="p", output_file=str(out))
        self.assertEqual((state["status"], state["retries"]), ("done", 1))
        self.assertEqual(core.read_json(out), {"full": 1})

    def test_retry_that_writes_the_file_passes(self) -> None:
        out = self.project / "answer.json"
        out.write_text('{"orig": 1}', encoding="utf-8")
        self.fake_agy_partial_then(out, f"""echo '{{"full": 1}}' > '{out}'""")
        state = self.run_task(backend="agy", prompt="p", output_file=str(out))
        self.assertEqual((state["status"], state["retries"]), ("done", 1))
        self.assertEqual(core.read_json(out), {"full": 1})

    def test_shell_retry_that_writes_nothing_fails(self) -> None:
        out = self.project / "table.tsv"
        out.write_text("orig", encoding="utf-8")
        flag = self.root / "tried"
        state = self.run_task(
            backend="shell", output_file=str(out),
            command=f"if [ ! -e '{flag}' ]; then touch '{flag}'; echo part > '{out}'; exit 75; fi; true",
        )
        self.assertEqual((state["status"], state["retries"]), ("failed", 1))
        self.assertIn("not updated", state["last_error"])

    def test_partial_file_inside_run_directory_is_replaced(self) -> None:
        # new_run() numbers jobs, so the path of the first run is known in advance
        out = self.project / "_orchestration" / "job1" / "02_scientists" / "answer.json"
        self.fake_agy_partial_then(out, """echo '{"full": 1}'""")
        state = self.run_task(backend="agy", prompt="p", output_file="02_scientists/answer.json")
        self.assertEqual((state["status"], state["retries"]), ("done", 1))
        self.assertEqual(core.read_json(out), {"full": 1})

    # -- Checkpoints ------------------------------------------------------------------------

    def test_failed_attempts_keep_checkpoints(self) -> None:
        ckp = self.project / "run.ckp.gz"
        progress = self.project / "progress.db"
        for f in (ckp, progress):
            f.write_text("95%", encoding="utf-8")
        self.fake_agy("echo boom >&2; exit 1")
        state = self.run_task(
            backend="agy", prompt="p", max_non_transient_retries=0,
            output_files=["02_scientists/a.json", str(ckp), str(progress)], resume_files=[str(progress)],
        )
        self.assertEqual(state["status"], "failed")
        self.assertEqual([f.read_text(encoding="utf-8") for f in (ckp, progress)], ["95%", "95%"])


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("tmux"), "needs Linux with tmux")
class TestTmuxEndToEnd(unittest.TestCase):
    """Run the installed command line against a private tmux server."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="lo_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        self.env.update(
            TMUX_TMPDIR=str(self.root),
            LAB_ORCH_HOME=str(self.root / "home"),
            PYTHONPATH=str(Path(core.__file__).resolve().parents[1]),
        )
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], env=self.env, capture_output=True)

    def cli(self, *args: str, expect: int = 0) -> str:
        res = subprocess.run(
            [sys.executable, "-m", "lab_orchestrator", *args],
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(res.returncode, expect, f"{args}\n{res.stdout}\n{res.stderr}")
        return res.stdout

    def submit(self, job_id: str, stages: dict) -> Path:
        spec = self.root / f"{job_id}.json"
        spec.write_text(json.dumps({"project_dir": str(self.root), "stages": stages}), encoding="utf-8")
        self.cli("submit", str(spec), "--job-id", job_id)
        return self.root / "_orchestration" / job_id

    def wait_for(self, run_dir: Path, check, what: str) -> dict:
        deadline = time.monotonic() + 45
        state: dict = {}
        while time.monotonic() < deadline:
            state = core.read_json(run_dir / "state.json")
            if check(state):
                return state
            time.sleep(0.1)
        self.fail(f"Timed out waiting for {what}: {json.dumps(state, indent=2)}")

    def wait_until_stopped(self, job_id: str) -> None:
        """Wait for the tmux session to close, so that the job can be resumed."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if not json.loads(self.cli("status", job_id, "--json"))["tmux_alive"]:
                return
            time.sleep(0.1)
        self.fail(f"tmux session of {job_id} did not close")

    def test_qc_stop_then_corrected_audit_completes(self) -> None:
        run_dir = self.submit("audit", {
            "02_scientists": [{
                "task_id": "s", "backend": "shell",
                "command": "echo run >> {project_dir}/runs; echo 1 > {output_file}", "output_file": "02_scientists/x",
            }],
            "03_qc": [{
                "task_id": "q", "backend": "shell",
                "command": f"echo '{_qc('s', verdict='unsupported')}' > {{output_file}}", "output_file": "03_qc/q.json",
            }],
            "04_final": [{
                "task_id": "f", "backend": "shell",
                "command": "echo report > {output_file}", "output_file": "04_final/report.md",
            }],
        })
        report = run_dir / "04_final" / "report.md"
        self.wait_for(run_dir, lambda s: s["status"] == "qc_blocked", "the QC stop")
        self.assertFalse(report.exists())
        self.wait_until_stopped("audit")
        self.assertIn("QC STOP", self.cli("status", "audit"))
        self.assertFalse(json.loads(self.cli("collect", "audit", "--json"))["approved"])

        (run_dir / "03_qc" / "q.json").write_text(_qc("s"), encoding="utf-8")
        self.cli("resume", "audit")
        self.wait_for(run_dir, lambda s: s["status"] == "done", "completion")
        collected = json.loads(self.cli("collect", "audit", "--json"))
        self.assertTrue(collected["approved"])
        self.assertEqual(collected["final_deliverables"], [str(report)])
        # The finished Stage 2 task was not run again
        self.assertEqual((self.root / "runs").read_text(encoding="utf-8").split(), ["run"])
        self.assertIn("audit", self.cli("list"))

    def test_cancel_stops_worker(self) -> None:
        run_dir = self.submit("stop", {
            "02_scientists": [{"task_id": "s", "backend": "shell", "command": "sleep 300"}],
        })
        pid = self.wait_for(run_dir, lambda s: s["tasks"]["s"]["pid"], "a running worker")["tasks"]["s"]["pid"]
        self.cli("cancel", "stop")
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "cancelled")
        self.assertFalse(core.is_pid_alive(pid))
        self.assertFalse(json.loads(self.cli("status", "stop", "--json"))["tmux_alive"])


class TestV020Features(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.orch_home = self.root / "orch_home"
        self._p1 = mock.patch.object(core, "ORCHESTRATOR_HOME", self.orch_home)
        self._p2 = mock.patch.object(core, "JOBS_INDEX_PATH", self.orch_home / "jobs_index.json")
        self._p1.start()
        self._p2.start()

    def tearDown(self) -> None:
        self._p2.stop()
        self._p1.stop()
        self._tmp.cleanup()

    def test_cross_model_qc_enforced_by_default(self) -> None:
        run_dir = self.root / "_orchestration" / "xmodel1"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        qc_file = run_dir / "03_qc" / "qc.json"
        qc_file.write_text(
            json.dumps({
                "audited_tasks": ["sci_gemini"],
                "overall_status": "pass",
                "claims": [{"claim": "x=1", "verdict": "supported"}],
            }),
            encoding="utf-8",
        )

        # Same-family (agy gemini -> agy gemini) must block
        spec_same = core.normalize_spec({
            "campaign_name": "same_fam",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "sci_gemini", "backend": "agy", "prompt": "analyze"}],
                "03_qc": [{"task_id": "qc_gemini", "backend": "agy", "prompt": "audit", "output_file": str(qc_file)}],
            },
        })
        state_same = core.make_initial_state(spec_same, "xmodel1", run_dir, "foreground")
        self.assertEqual(state_same["tasks"]["sci_gemini"]["author_family"], "gemini")
        state_same["tasks"]["qc_gemini"]["output_files"] = [str(qc_file)]
        core.atomic_write_json(run_dir / "spec.json", spec_same)
        core.atomic_write_json(run_dir / "state.json", state_same)
        runner = core.CampaignRunner(run_dir)
        runner._aggregate_qc_summary()
        summary = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertTrue(any("same_model_family_audit" in b["reason"] for b in summary["blocking"]))

        # Independent family (agy gemini -> claude_cli claude) must pass
        spec_indep = core.normalize_spec({
            "campaign_name": "indep_fam",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "sci_gemini", "backend": "agy", "prompt": "analyze"}],
                "03_qc": [{"task_id": "qc_claude", "backend": "claude_cli", "prompt": "audit", "output_file": str(qc_file)}],
            },
        })
        state_indep = core.make_initial_state(spec_indep, "xmodel1", run_dir, "foreground")
        state_indep["tasks"]["qc_claude"]["output_files"] = [str(qc_file)]
        core.atomic_write_json(run_dir / "spec.json", spec_indep)
        core.atomic_write_json(run_dir / "state.json", state_indep)
        runner2 = core.CampaignRunner(run_dir)
        runner2._aggregate_qc_summary()
        summary2 = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertEqual(summary2["blocking"], [])

        # Explicit opt-out (enforce_cross_model_qc=False) allows same family
        spec_optout = core.normalize_spec({
            "campaign_name": "optout_fam",
            "project_dir": str(self.root),
            "enforce_cross_model_qc": False,
            "stages": {
                "02_scientists": [{"task_id": "sci_gemini", "backend": "agy", "prompt": "analyze"}],
                "03_qc": [{"task_id": "qc_gemini", "backend": "agy", "prompt": "audit", "output_file": str(qc_file)}],
            },
        })
        state_optout = core.make_initial_state(spec_optout, "xmodel1", run_dir, "foreground")
        state_optout["tasks"]["qc_gemini"]["output_files"] = [str(qc_file)]
        core.atomic_write_json(run_dir / "spec.json", spec_optout)
        core.atomic_write_json(run_dir / "state.json", state_optout)
        runner3 = core.CampaignRunner(run_dir)
        runner3._aggregate_qc_summary()
        summary3 = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertEqual(summary3["blocking"], [])

    def test_bounded_revision_loop_passes_on_round_2(self) -> None:
        spec_file = self.root / "loop_pass.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "loop_pass",
            "project_dir": str(self.root),
            "max_iterations": 3,
            "stages": {
                "02_scientists": [{
                    "task_id": "sci1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        "import json, sys; open(sys.argv[1], 'w').write(json.dumps({'iter': sys.argv[2], 'fb': sys.argv[3]}))",
                        "{output_file}", "{iteration}", "{qc_feedback_file}",
                    ],
                    "output_file": "02_scientists/sci1.json",
                }],
                "03_qc": [{
                    "task_id": "qc1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        (
                            "import json, sys; it = int(sys.argv[2]); "
                            "payload = {'audited_tasks': ['sci1'], "
                            "'overall_status': 'pass' if it >= 2 else 'revise', "
                            "'claims': [{'claim': f'round {it}', 'verdict': 'supported' if it >= 2 else 'needs_rewording'}]}; "
                            "open(sys.argv[1], 'w').write(json.dumps(payload))"
                        ),
                        "{output_file}", "{iteration}",
                    ],
                    "output_file": "03_qc/qc1.json",
                }],
                "04_final": [{
                    "task_id": "fin1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        "import sys; open(sys.argv[1], 'w').write('final ok\\n')",
                        "{output_file}",
                    ],
                    "output_file": "04_final/report.md",
                }],
            },
        }), encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["run", str(spec_file), "--job-id", "loop_ok"])
        self.assertEqual(rc, 0)
        run_dir = self.root / "_orchestration" / "loop_ok"
        state = core.read_json(run_dir / "state.json")
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["iteration"], 2)
        self.assertTrue((run_dir / "rounds" / "round_01" / "02_scientists" / "sci1.json").exists())
        self.assertTrue((run_dir / "03_qc" / "qc_feedback_round_01.json").exists())
        sci_data = core.read_json(run_dir / "02_scientists" / "sci1.json")
        self.assertEqual(sci_data["iter"], "2")
        self.assertIn("qc_feedback_round_01.json", sci_data["fb"])
        self.assertTrue((run_dir / "04_final" / "report.md").exists())

    def test_bounded_revision_loop_stagnation_stops_early(self) -> None:
        spec_file = self.root / "loop_stag.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "loop_stag",
            "project_dir": str(self.root),
            "max_iterations": 5,
            "stages": {
                "02_scientists": [{
                    "task_id": "sci1",
                    "backend": "shell",
                    "command": [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('same\\n')", "{output_file}"],
                    "output_file": "02_scientists/sci1.txt",
                }],
                "03_qc": [{
                    "task_id": "qc1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        (
                            "import json, sys; "
                            "open(sys.argv[1], 'w').write(json.dumps({'audited_tasks': ['sci1'], "
                            "'overall_status': 'fail', 'claims': [{'claim': 'bad claim', 'verdict': 'unsupported'}]}))"
                        ),
                        "{output_file}",
                    ],
                    "output_file": "03_qc/qc1.json",
                }],
                "04_final": [{
                    "task_id": "fin1",
                    "backend": "shell",
                    "command": [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('never\\n')", "{output_file}"],
                    "output_file": "04_final/report.md",
                }],
            },
        }), encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["run", str(spec_file), "--job-id", "loop_stag"])
        self.assertEqual(rc, 3)
        run_dir = self.root / "_orchestration" / "loop_stag"
        state = core.read_json(run_dir / "state.json")
        self.assertEqual(state["status"], "qc_blocked")
        # Stagnation stops at round 2 instead of burning through all 5 iterations
        self.assertEqual(state["iteration"], 2)
        self.assertFalse((run_dir / "04_final" / "report.md").exists())

    def test_foreground_run_and_resume_without_tmux(self) -> None:
        marker = self.root / "allow_pass.flag"
        spec_file = self.root / "fg_spec.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "fg_test",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{
                    "task_id": "s1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() and open(sys.argv[2], 'w').write('ok') else 1)",
                        str(marker), "{output_file}",
                    ],
                    "output_file": "02_scientists/s1.txt",
                }],
            },
        }), encoding="utf-8")

        real_which = shutil.which

        def no_tmux_which(cmd: str, *a: object, **kw: object):
            if cmd == "tmux":
                return None
            return real_which(cmd, *a, **kw)

        with mock.patch("lab_orchestrator.core.shutil.which", side_effect=no_tmux_which):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc1 = cli.main(["run", str(spec_file), "--job-id", "fg_job"])
            self.assertEqual(rc1, 1)
            run_dir = self.root / "_orchestration" / "fg_job"
            state1 = core.read_json(run_dir / "state.json")
            self.assertEqual(state1["tmux_session"], "foreground")
            self.assertEqual(state1["status"], "failed")

            marker.write_text("go", encoding="utf-8")
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli.main(["resume", "fg_job", "--foreground"])
            self.assertEqual(rc2, 0)
            state2 = core.read_json(run_dir / "state.json")
            self.assertEqual(state2["status"], "done")

    def test_doctor_preflight_and_mocked_auto_install(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["doctor", "--json"])
        self.assertEqual(rc, 0)
        doc_data = json.loads(buf.getvalue())
        self.assertTrue(doc_data["ok"])

        spec_file = self.root / "doc_spec.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "doc_test",
            "project_dir": str(self.root),
            "required_tools": ["nonexistent_bio_tool_xyz_987"],
            "pip_packages": ["nonexistent_pkg_xyz_987"],
            "stages": {
                "02_scientists": [{
                    "task_id": "s1",
                    "backend": "shell",
                    "command": [sys.executable, "-c", "print('hi')"],
                }],
            },
        }), encoding="utf-8")

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = cli.main(["doctor", "--spec", str(spec_file), "--json"])
        self.assertEqual(rc2, 1)
        rep = json.loads(buf2.getvalue())
        self.assertFalse(rep["ok"])
        names = {m["name"] for m in rep["missing_installable"]}
        self.assertIn("nonexistent_bio_tool_xyz_987", names)
        self.assertIn("nonexistent_pkg_xyz_987", names)

        # Verify --install-missing --yes invokes pip install safely when mocked
        called_cmds: list[list[str]] = []

        def fake_subproc_run(cmd, *a, **kw):
            called_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch("lab_orchestrator.core.subprocess.run", side_effect=fake_subproc_run):
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                cli.main(["doctor", "--spec", str(spec_file), "--install-missing", "--yes", "--json"])
        self.assertTrue(any("pip" in c and "nonexistent_pkg_xyz_987" in c for c in called_cmds))

        # Preflight blocks `run` on missing raw_data_paths
        bad_raw = self.root / "bad_raw.json"
        bad_raw.write_text(json.dumps({
            "campaign_name": "bad_raw",
            "project_dir": str(self.root),
            "raw_data_paths": [str(self.root / "does_not_exist.tsv")],
            "stages": {
                "02_scientists": [{"task_id": "s1", "backend": "shell", "command": [sys.executable, "-c", "print(1)"]}],
            },
        }), encoding="utf-8")
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc_bad = cli.main(["run", str(bad_raw), "--job-id", "bad_raw_job"])
        self.assertEqual(rc_bad, 1)
        self.assertIn("raw_data_paths", err_buf.getvalue())

    def test_quota_paused_and_resume(self) -> None:
        flag = self.root / "quota_recovered.flag"
        spec_file = self.root / "quota_spec.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "quota_test",
            "project_dir": str(self.root),
            "max_retry_minutes": 0.001,
            "backoff_schedule": [0.2],
            "stages": {
                "02_scientists": [{
                    "task_id": "s1",
                    "backend": "shell",
                    "retry_exit_codes": [75],
                    "command": [
                        sys.executable, "-c",
                        "import pathlib, sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() and open(sys.argv[2], 'w').write('ok') else 75)",
                        str(flag), "{output_file}",
                    ],
                    "output_file": "02_scientists/s1.txt",
                }],
            },
        }), encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc1 = cli.main(["run", str(spec_file), "--job-id", "quota_job"])
        self.assertEqual(rc1, 4)
        run_dir = self.root / "_orchestration" / "quota_job"
        state1 = core.read_json(run_dir / "state.json")
        self.assertEqual(state1["status"], "quota_paused")
        self.assertEqual(state1["tasks"]["s1"]["status"], "quota_paused")

        flag.write_text("ok", encoding="utf-8")
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = cli.main(["resume", "quota_job", "--foreground"])
        self.assertEqual(rc2, 0)
        state2 = core.read_json(run_dir / "state.json")
        self.assertEqual(state2["status"], "done")
        self.assertEqual(state2["tasks"]["s1"]["status"], "done")

    def test_auditor_family_spoofing_blocked(self) -> None:
        run_dir = self.root / "_orchestration" / "spoof1"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        qc_file = run_dir / "03_qc" / "qc.json"
        qc_file.write_text(
            json.dumps({
                "auditor_family": "claude",  # Attempted spoof by an agy (gemini) auditor
                "audited_tasks": ["sci_g"],
                "overall_status": "pass",
                "claims": [{"claim": "x=1", "verdict": "supported"}],
            }),
            encoding="utf-8",
        )
        spec = core.normalize_spec({
            "campaign_name": "spoof_test",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "sci_g", "backend": "agy", "prompt": "a"}],
                "03_qc": [{"task_id": "qc_g", "backend": "agy", "prompt": "b", "output_file": str(qc_file)}],
            },
        })
        state = core.make_initial_state(spec, "spoof1", run_dir, "foreground")
        state["tasks"]["qc_g"]["output_files"] = [str(qc_file)]
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        core.CampaignRunner(run_dir)._aggregate_qc_summary()
        summary = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertEqual(summary["audits"][0]["auditor_family"], "gemini")
        self.assertTrue(any("same_model_family_audit" in b["reason"] for b in summary["blocking"]))

    def test_same_model_family_audit_stops_without_wasting_iterations(self) -> None:
        run_dir = self.root / "_orchestration" / "struct_stop"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec = core.normalize_spec({
            "campaign_name": "struct_stop",
            "project_dir": str(self.root),
            "max_iterations": 3,
            "stages": {
                "02_scientists": [{
                    "task_id": "sci_g",
                    "backend": "shell",
                    "model_family": "gemini",
                    "command": [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('ok')", "{output_file}"],
                    "output_file": "02_scientists/sci_g.txt",
                }],
                "03_qc": [{
                    "task_id": "qc_g",
                    "backend": "shell",
                    "model_family": "gemini",
                    "command": [
                        sys.executable, "-c",
                        "import json, sys; open(sys.argv[1], 'w').write(json.dumps({'audited_tasks': ['sci_g'], 'overall_status': 'pass', 'claims': [{'claim': 'ok', 'verdict': 'supported'}]}))",
                        "{output_file}",
                    ],
                    "output_file": "03_qc/qc_g.json",
                }],
            },
        })
        state = core.make_initial_state(spec, "struct_stop", run_dir, "foreground")
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        rc = core.CampaignRunner(run_dir).run()
        self.assertEqual(rc, 3)
        final_state = core.read_json(run_dir / "state.json")
        self.assertEqual(final_state["status"], "qc_blocked")
        # Must stop on round 1 without wasting round 2
        self.assertEqual(final_state["iteration"], 1)

    def test_external_handoff_revision_round_archives_old_output_and_writes_feedback(self) -> None:
        import threading
        spec_file = self.root / "ext_loop.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "ext_loop",
            "project_dir": str(self.root),
            "max_iterations": 2,
            "external_poll_seconds": 1,
            "stages": {
                "02_scientists": [{
                    "task_id": "ext_sci",
                    "backend": "external_handoff",
                    "target_app": "Claude Science",
                    "instructions": "Compute result.",
                    "expected_outputs": ["{scientists_dir}/ext_out.json"],
                }],
                "03_qc": [{
                    "task_id": "qc_shell",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        (
                            "import json, sys; it = int(sys.argv[2]); "
                            "open(sys.argv[1], 'w').write(json.dumps({'audited_tasks': ['ext_sci'], "
                            "'overall_status': 'pass' if it >= 2 else 'revise', "
                            "'claims': [{'claim': f'r{it}', 'verdict': 'supported' if it >= 2 else 'needs_rewording'}]}))"
                        ),
                        "{output_file}", "{iteration}",
                    ],
                    "output_file": "03_qc/qc.json",
                }],
            },
        }), encoding="utf-8")

        run_dir = self.root / "_orchestration" / "ext_loop_job"
        req_file = run_dir / "02_scientists" / "ext_sci_REQUEST.md"
        done_file = run_dir / "02_scientists" / "ext_sci_DONE.json"
        out_file = run_dir / "02_scientists" / "ext_out.json"
        saw_r2_feedback = []

        def responder() -> None:
            # Round 1
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and not req_file.exists():
                time.sleep(0.05)
            out_file.write_text('{"round": 1}', encoding="utf-8")
            done_file.write_text(json.dumps({"task_id": "ext_sci", "status": "done", "output_files": [str(out_file)]}), encoding="utf-8")
            # Wait for Round 2 reset (old out_file archived & REQUEST.md updated with Revision Round Feedback)
            while time.monotonic() < deadline:
                if req_file.exists() and "Revision Round Feedback" in req_file.read_text(encoding="utf-8"):
                    saw_r2_feedback.append((not out_file.exists(), req_file.read_text(encoding="utf-8")))
                    out_file.write_text('{"round": 2}', encoding="utf-8")
                    done_file.write_text(json.dumps({"task_id": "ext_sci", "status": "done", "output_files": [str(out_file)]}), encoding="utf-8")
                    return
                time.sleep(0.05)

        t = threading.Thread(target=responder, daemon=True)
        t.start()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["run", str(spec_file), "--job-id", "ext_loop_job"])
        t.join(timeout=5)
        self.assertEqual(rc, 0)
        self.assertEqual(len(saw_r2_feedback), 1)
        self.assertTrue(saw_r2_feedback[0][0], "Round 1 output should be archived before Round 2 handoff")
        self.assertIn("qc_feedback_round_01.json", saw_r2_feedback[0][1])

    def test_collect_excludes_stale_files(self) -> None:
        run_dir = self.root / "_orchestration" / "col_stale"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec = core.normalize_spec({
            "campaign_name": "col_stale",
            "project_dir": str(self.root),
            "stages": {"04_final": [{"task_id": "f1", "backend": "shell", "command": [sys.executable, "-c", "print(1)"]}]},
        })
        state = core.make_initial_state(spec, "col_stale", run_dir, "foreground")
        state["status"] = "done"
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        core.register_job("col_stale", self.root, run_dir, "foreground", "col_stale")
        good = run_dir / "04_final" / "report.md"
        good.write_text("final", encoding="utf-8")
        stale_dir = run_dir / "04_final" / ".stale"
        stale_dir.mkdir(parents=True, exist_ok=True)
        (stale_dir / "report.md.12345").write_text("old", encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["collect", "col_stale", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["final_deliverables"], [str(good)])
        self.assertEqual(data["stage_outputs"]["04_final"], [str(good)])
        self.assertEqual(data["iteration"], 1)

    def test_resume_blocks_live_foreground_without_force(self) -> None:
        run_dir = self.root / "_orchestration" / "live_fg"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec = core.normalize_spec({
            "campaign_name": "live_fg",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": [sys.executable, "-c", "print(1)"]}]},
        })
        state = core.make_initial_state(spec, "live_fg", run_dir, "foreground")
        state["status"] = "running"
        state["orchestrator_pid"] = os.getpid()
        state["orchestrator_pid_starttime"] = core._get_pid_starttime(os.getpid())
        state["orchestrator_boot_id"] = core._get_boot_id()
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        core.register_job("live_fg", self.root, run_dir, "foreground", "live_fg")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["resume", "live_fg", "--foreground"])
        self.assertEqual(rc, 1)
        self.assertIn("already running in foreground", err.getvalue())
        # State must remain untouched
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "running")

    def test_quota_paused_cancel_retry_reset_and_sibling_failure(self) -> None:
        # 1. Cancel on quota_paused marks task cancelled
        run_dir = self.root / "_orchestration" / "qp_cancel"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec = core.normalize_spec({
            "campaign_name": "qp_cancel",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": [sys.executable, "-c", "print(1)"]}]},
        })
        state = core.make_initial_state(spec, "qp_cancel", run_dir, "foreground")
        state["status"] = "quota_paused"
        state["tasks"]["s1"]["status"] = "quota_paused"
        state["tasks"]["s1"]["retries"] = 5
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        core.register_job("qp_cancel", self.root, run_dir, "foreground", "qp_cancel")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_c = cli.main(["cancel", "qp_cancel"])
        self.assertEqual(rc_c, 0)
        self.assertIn("foreground process terminated", buf.getvalue())
        st_after = core.read_json(run_dir / "state.json")
        self.assertEqual(st_after["status"], "cancelled")
        self.assertEqual(st_after["tasks"]["s1"]["status"], "cancelled")

        # 2. Sibling real failure must NOT be masked as quota_paused (exit 1, not 4)
        spec_sib = self.root / "sib_fail.json"
        spec_sib.write_text(json.dumps({
            "campaign_name": "sib_fail",
            "project_dir": str(self.root),
            "max_retry_minutes": 0.001,
            "backoff_schedule": [0.2],
            "stages": {
                "02_scientists": [
                    {
                        "task_id": "s_quota",
                        "backend": "shell",
                        "retry_exit_codes": [75],
                        "command": [sys.executable, "-c", "import sys; sys.exit(75)"],
                    },
                    {
                        "task_id": "s_fail",
                        "backend": "shell",
                        "command": [sys.executable, "-c", "import sys; sys.exit(1)"],
                    },
                ],
            },
        }), encoding="utf-8")
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc_sib = cli.main(["run", str(spec_sib), "--job-id", "sib_job"])
        self.assertEqual(rc_sib, 1)
        st_sib = core.read_json(self.root / "_orchestration" / "sib_job" / "state.json")
        self.assertEqual(st_sib["status"], "failed")

    def test_normalize_spec_rejects_flag_injection_and_bad_task_fields(self) -> None:
        base = {
            "campaign_name": "val_test",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": ["python3", "-c", "print(1)"]}]},
        }
        for bad_patch in (
            {"pip_packages": ["--index-url http://evil.example pkg"]},
            {"required_tools": ["-rf"]},
            {"required_tools": ["tool;rm"]},
            {"conda_packages": ["pkg;rm"]},
            {"max_iterations": 11},
            {"max_retry_minutes": -1},
        ):
            cand = dict(base, **bad_patch)
            with self.assertRaises(ValueError):
                core.normalize_spec(cand)

        bad_task_spec = {
            "campaign_name": "val_task",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": ["python3"], "max_retry_minutes": -2}]},
        }
        with self.assertRaises(ValueError):
            core.normalize_spec(bad_task_spec)

    def test_preflight_checks_bash_for_string_shell_and_agy_auth_for_spec(self) -> None:
        spec_sh = core.normalize_spec({
            "campaign_name": "sh_test",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": "echo hi"}]},
        })
        if os.name == "nt":
            with mock.patch("lab_orchestrator.core._resolve_windows_shell", return_value=None):
                rep = core.run_preflight(spec=spec_sh, require_tmux=False)
                self.assertFalse(rep["ok"])
                self.assertTrue(any(c["name"] == "shell_win" and c["blocking"] for c in rep["checks"]))
            spec_bash_only = core.normalize_spec({
                "campaign_name": "sh_bash_only",
                "project_dir": str(self.root),
                "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "shell": "bash", "command": "echo hi"}]},
            })
            with mock.patch("lab_orchestrator.core._find_native_windows_bash", return_value=None):
                rep_b = core.run_preflight(spec=spec_bash_only, require_tmux=False)
                self.assertFalse(rep_b["ok"])
                self.assertTrue(any(c["name"] == "shell_bash" and c["blocking"] for c in rep_b["checks"]))
        else:
            real_which = shutil.which
            with mock.patch("lab_orchestrator.core.shutil.which", side_effect=lambda c, *a, **kw: None if c == "bash" else real_which(c, *a, **kw)):
                rep = core.run_preflight(spec=spec_sh, require_tmux=False)
                self.assertFalse(rep["ok"])
                self.assertTrue(any(c["name"] == "shell_bash" and c["blocking"] for c in rep["checks"]))

        spec_agy = core.normalize_spec({
            "campaign_name": "agy_auth_test",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "agy", "prompt": "hi"}]},
        })
        with mock.patch("lab_orchestrator.core.resolve_binary", side_effect=lambda name, *a, **kw: "/usr/bin/agy" if name == "agy" else None):
            with mock.patch(
                "lab_orchestrator.core.subprocess.run",
                return_value=subprocess.CompletedProcess(["agy", "login", "--status"], 1, stdout="", stderr="not signed in"),
            ):
                rep_auth = core.run_preflight(spec=spec_agy, require_tmux=False, check_agy_auth=True)
                self.assertFalse(rep_auth["ok"])
                self.assertTrue(any(c["name"] == "agy_auth" and c["blocking"] for c in rep_auth["checks"]))

    # ---- Regression tests for the v0.2.0 review findings ----

    def _wait_state(self, run_dir: Path, pred, timeout: float = 30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                st = core.read_json(run_dir / "state.json")
                if pred(st):
                    return st
            except Exception:
                pass
            time.sleep(0.1)
        self.fail("timed out waiting for campaign state")

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "needs a POSIX system with bash")
    def test_cancel_foreground_spares_parent_script(self) -> None:
        spec_file = self.root / "fg_parent.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "fg_parent",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": [sys.executable, "-c", "import time; time.sleep(300)"]}]},
        }), encoding="utf-8")
        marker = self.root / "parent_survived"
        src_dir = str(Path(core.__file__).resolve().parent.parent)
        env = dict(os.environ, LAB_ORCH_HOME=str(self.orch_home), PYTHONPATH=src_dir)
        line = (
            " ".join(shlex.quote(x) for x in [sys.executable, "-m", "lab_orchestrator", "run", str(spec_file), "--job-id", "fg_parent"])
            + "; echo $? > " + shlex.quote(str(marker))
        )
        wrapper = subprocess.Popen(
            ["bash", "-c", line], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        run_dir = self.root / "_orchestration" / "fg_parent"
        st = self._wait_state(run_dir, lambda s: s["tasks"]["s1"]["pid"])
        worker_pid = st["tasks"]["s1"]["pid"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["cancel", "fg_parent"]), 0)
        wrapper.wait(timeout=30)
        self.assertTrue(marker.exists(), "the script that started `run` must keep running after cancel")
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "130", "the runner should exit cleanly with 130")
        self.assertFalse(core.is_pid_alive(worker_pid))
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "cancelled")

    def test_handoff_qc_expected_outputs_archived_between_rounds(self) -> None:
        import threading
        spec_file = self.root / "ho_rounds.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "ho_rounds",
            "project_dir": str(self.root),
            "max_iterations": 2,
            "external_poll_seconds": 1,
            "stages": {
                "02_scientists": [{
                    "task_id": "s1", "backend": "shell",
                    "command": [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write('it=' + sys.argv[2])", "{output_file}", "{iteration}"],
                    "output_file": "02_scientists/s1.txt",
                }],
                "03_qc": [
                    {"task_id": "qa", "backend": "external_handoff", "target_app": "Claude Science",
                     "instructions": "audit", "expected_outputs": ["{qc_dir}/qa_audit.json"]},
                    {"task_id": "qb", "backend": "shell",
                     "command": [
                         sys.executable, "-c",
                         ("import json, sys; it = int(sys.argv[2]); ok = it >= 2; "
                          "open(sys.argv[1], 'w').write(json.dumps({'audited_tasks': ['s1'], 'overall_status': 'pass' if ok else 'revise', "
                          "'claims': [{'claim': 'r' + str(it), 'verdict': 'supported' if ok else 'needs_rewording'}]}))"),
                         "{output_file}", "{iteration}",
                     ],
                     "output_file": "03_qc/qb.json"},
                ],
            },
        }), encoding="utf-8")
        run_dir = self.root / "_orchestration" / "ho_rounds"
        req, done, aud = (run_dir / "03_qc" / n for n in ("qa_REQUEST.md", "qa_DONE.json", "qa_audit.json"))
        seen = {}
        pass_audit = json.dumps({"audited_tasks": ["s1"], "overall_status": "pass", "claims": [{"claim": "c", "verdict": "supported"}]})

        def responder() -> None:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline and not req.exists():
                time.sleep(0.05)
            aud.write_text(pass_audit, encoding="utf-8")
            done.write_text(json.dumps({"task_id": "qa", "status": "done"}), encoding="utf-8")
            first = req.stat().st_mtime_ns
            while time.monotonic() < deadline:
                if req.exists() and req.stat().st_mtime_ns != first and not done.exists():
                    seen["stale_audit_present"] = aud.exists()
                    aud.write_text(pass_audit, encoding="utf-8")
                    done.write_text(json.dumps({"task_id": "qa", "status": "done"}), encoding="utf-8")
                    return
                time.sleep(0.05)

        th = threading.Thread(target=responder, daemon=True)
        th.start()
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["run", str(spec_file), "--job-id", "ho_rounds"])
        th.join(timeout=5)
        self.assertEqual(rc, 0)
        self.assertIs(seen.get("stale_audit_present"), False, "round-1 audit must be archived before round 2")
        self.assertTrue(any(p.name.startswith("qa_audit.json.") for p in (run_dir / "03_qc" / ".stale").iterdir()))

    def test_archive_qc_artifacts_covers_expected_and_reported_outputs(self) -> None:
        run_dir = self.root / "_orchestration" / "arch_qc"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec = core.normalize_spec({
            "campaign_name": "arch_qc",
            "project_dir": str(self.root),
            "stages": {"03_qc": [{"task_id": "qa", "backend": "external_handoff", "instructions": "x",
                                  "expected_outputs": ["{qc_dir}/qa_audit.json"]}]},
        })
        state = core.make_initial_state(spec, "arch_qc", run_dir, "foreground")
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        qc = run_dir / "03_qc"
        for name in ("qa_DONE.json", "qa_audit.json", "reported.json", "qc_summary.json", "qc_feedback_round_01.json"):
            (qc / name).write_text("{}", encoding="utf-8")
        runner = core.CampaignRunner(run_dir)
        runner._archive_qc_artifacts(spec["stages"]["03_qc"][0], [str(qc / "reported.json")])
        for gone in ("qa_DONE.json", "qa_audit.json", "reported.json"):
            self.assertFalse((qc / gone).exists(), gone)
        for kept in ("qc_summary.json", "qc_feedback_round_01.json"):
            self.assertTrue((qc / kept).exists(), kept)

    def test_quota_pause_with_same_stage_dependent_reports_quota_paused(self) -> None:
        spec_file = self.root / "qp_dep.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "qp_dep",
            "project_dir": str(self.root),
            "max_retry_minutes": 0.001,
            "backoff_schedule": [0.2],
            "stages": {"02_scientists": [
                {"task_id": "a", "backend": "shell", "retry_exit_codes": [75], "command": [sys.executable, "-c", "import sys; sys.exit(75)"]},
                {"task_id": "b", "backend": "shell", "depends_on": ["a"], "command": [sys.executable, "-c", "print(1)"]},
                {"task_id": "c", "backend": "shell", "depends_on": ["b"], "command": [sys.executable, "-c", "print(1)"]},
            ]},
        }), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["run", str(spec_file), "--job-id", "qp_dep"])
        self.assertEqual(rc, 4)
        st = core.read_json(self.root / "_orchestration" / "qp_dep" / "state.json")
        self.assertEqual(st["status"], "quota_paused")
        self.assertEqual(st["tasks"]["a"]["status"], "quota_paused")
        for dep in ("b", "c"):
            self.assertEqual(st["tasks"][dep]["status"], "pending")
            self.assertIn("Waiting on quota-paused dependency", st["tasks"][dep]["last_error"])

    def test_family_labels_normalised_and_model_family_scoped(self) -> None:
        self.assertEqual(core._normalize_family("Claude-Opus-5"), "claude")
        self.assertEqual(core._normalize_family("Gemini in Antigravity"), "gemini")
        self.assertEqual(core._normalize_family("", "external"), "external")
        for backend in ("agy", "claude_cli"):
            with self.assertRaises(ValueError):
                core.normalize_spec({
                    "project_dir": str(self.root),
                    "stages": {"03_qc": [{"task_id": "q", "backend": backend, "prompt": "x", "model_family": "claude"}]},
                })
        # Even if model_family reaches an agy task directly, it is ignored
        self.assertEqual(core._infer_model_family("03_qc", {"task_id": "q", "backend": "agy", "model_family": "claude"}, {}), "gemini")

        run_dir = self.root / "_orchestration" / "fam_norm"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        qc_file = run_dir / "03_qc" / "qx.json"
        qc_file.write_text(json.dumps({
            "auditor_family": "Claude-Opus-5", "audited_tasks": ["sc"], "overall_status": "pass",
            "claims": [{"claim": "c", "verdict": "supported"}],
        }), encoding="utf-8")
        spec = core.normalize_spec({
            "campaign_name": "fam_norm",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "sc", "backend": "claude_cli", "prompt": "x"}],
                "03_qc": [{"task_id": "qx", "backend": "external_handoff", "instructions": "x", "output_files": [str(qc_file)]}],
            },
        })
        state = core.make_initial_state(spec, "fam_norm", run_dir, "foreground")
        state["tasks"]["qx"]["output_files"] = [str(qc_file)]
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        core.CampaignRunner(run_dir)._aggregate_qc_summary()
        summary = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertEqual(summary["audits"][0]["auditor_family"], "claude")
        self.assertTrue(any("same_model_family_audit" in b["reason"] for b in summary["blocking"]))

    def test_package_and_tool_entry_validation(self) -> None:
        base = {"project_dir": str(self.root), "stages": {"02_scientists": [{"task_id": "a", "backend": "shell", "command": ["true"]}]}}
        for bad in ({"pip_packages": ["numpy --pre"]}, {"pip_packages": ["numpy >= 1.0"]}, {"required_tools": ["my tool"]}):
            with self.assertRaises(ValueError):
                core.normalize_spec(dict(base, **bad))
        ok = core.normalize_spec(dict(base, pip_packages=["numpy>=1.26", "numpy==1.26.*", "scikit-learn[all]"], required_tools=["/opt/My Tools/bin/x"]))
        self.assertEqual(ok["required_tools"], ["/opt/My Tools/bin/x"])

    def test_unrecognized_target_app_honors_declared_auditor_family_and_shell_cannot_clear_same_family(self) -> None:
        # P1 #1: target_app="Review tool" counts as external so honest auditor_family="claude" blocks on Claude author
        self.assertEqual(
            core._infer_model_family("03_qc", {"task_id": "q", "backend": "external_handoff", "target_app": "Review tool"}, {}),
            "external",
        )
        self.assertEqual(core._normalize_family("Opus 5"), "claude")
        self.assertEqual(core._normalize_family("Sonnet"), "claude")
        self.assertEqual(core._normalize_family("Gemini auditing Claude work"), "external")
        self.assertEqual(core._normalize_family(["claude"]), "external")

        run_dir = self.root / "_orchestration" / "p1_xm"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        q_ext = run_dir / "03_qc" / "q.json"
        q_ext.write_text(json.dumps({
            "auditor_family": "claude",
            "audited_tasks": ["sc"],
            "overall_status": "pass",
            "claims": [{"claim": "c", "verdict": "supported"}],
        }), encoding="utf-8")
        spec = core.normalize_spec({
            "campaign_name": "p1_declared",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "sc", "backend": "claude_cli", "prompt": "x"}],
                "03_qc": [{"task_id": "q", "backend": "external_handoff", "target_app": "Review tool", "prompt": "a", "output_file": str(q_ext)}],
            },
        })
        state = core.make_initial_state(spec, "p1_xm", run_dir, "foreground")
        state["tasks"]["q"]["output_files"] = [str(q_ext)]
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        core.CampaignRunner(run_dir)._aggregate_qc_summary()
        summary = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertEqual(summary["audits"][0]["auditor_family"], "claude")
        self.assertTrue(any("same_model_family_audit" in b["reason"] for b in summary["blocking"]))

        # P1 #3: agy auditor + shell check on agy work must still block (both preflight and runtime)
        q_sh = run_dir / "03_qc" / "qs.json"
        q_sh.write_text(json.dumps({
            "audited_tasks": ["sg"],
            "overall_status": "pass",
            "claims": [{"claim": "c", "verdict": "supported"}],
        }), encoding="utf-8")
        q_ag = run_dir / "03_qc" / "qa.json"
        q_ag.write_text(q_sh.read_text(encoding="utf-8"), encoding="utf-8")
        spec_xm4 = core.normalize_spec({
            "campaign_name": "p1_xm4",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "sg", "backend": "agy", "prompt": "x"}],
                "03_qc": [
                    {"task_id": "qa", "backend": "agy", "prompt": "a", "output_file": str(q_ag)},
                    {"task_id": "qs", "backend": "shell", "command": [sys.executable, "-c", "print(1)"], "output_file": str(q_sh)},
                ],
            },
        })
        rep = core.run_preflight(spec=spec_xm4, require_tmux=False)
        self.assertTrue(any(c["name"] == "cross_model_qc" and c["blocking"] for c in rep["checks"]))
        state_xm4 = core.make_initial_state(spec_xm4, "p1_xm", run_dir, "foreground")
        state_xm4["tasks"]["qa"]["output_files"] = [str(q_ag)]
        state_xm4["tasks"]["qs"]["output_files"] = [str(q_sh)]
        core.atomic_write_json(run_dir / "spec.json", spec_xm4)
        core.atomic_write_json(run_dir / "state.json", state_xm4)
        core.CampaignRunner(run_dir)._aggregate_qc_summary()
        summary_xm4 = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertTrue(any("same_model_family_audit" in b["reason"] for b in summary_xm4["blocking"]))

    def test_spec_edit_cannot_relabel_old_audit_and_new_auditor_syncs_on_resume(self) -> None:
        run_dir = self.root / "_orchestration" / "p1_xmedit"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        q_file = run_dir / "03_qc" / "q.json"
        q_file.write_text(json.dumps({
            "audited_tasks": ["sg"],
            "overall_status": "pass",
            "claims": [{"claim": "c", "verdict": "supported"}],
        }), encoding="utf-8")
        spec = core.normalize_spec({
            "campaign_name": "p1_xmedit",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "sg", "backend": "agy", "prompt": "x"}],
                "03_qc": [{"task_id": "q", "backend": "agy", "prompt": "a", "output_file": str(q_file)}],
            },
        })
        state = core.make_initial_state(spec, "p1_xmedit", run_dir, "foreground")
        state["tasks"]["q"]["status"] = "done"
        state["tasks"]["q"]["executed_backend"] = "agy"
        state["tasks"]["q"]["executed_family"] = "gemini"
        state["tasks"]["q"]["output_files"] = [str(q_file)]
        # Edit spec.json backend to claude_cli AND add a brand-new auditor q2
        spec["stages"]["03_qc"][0]["backend"] = "claude_cli"
        spec["stages"]["03_qc"].append({"task_id": "q2", "backend": "claude_cli", "prompt": "b", "output_file": "03_qc/q2.json"})
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)

        runner = core.CampaignRunner(run_dir, resume=True)
        # P2 #2: q2 synced into state without KeyError
        self.assertIn("q2", runner.state["tasks"])
        self.assertEqual(runner.state["tasks"]["q2"]["status"], "pending")
        # P1 #2: q is invalidated because executed_backend ('agy') != spec backend ('claude_cli')
        self.assertFalse(runner._task_outputs_valid(spec["stages"]["03_qc"][0]))
        # Even if _aggregate_qc_summary runs directly, recorded executed_family ('gemini') is preserved
        runner._aggregate_qc_summary()
        summary = core.read_json(run_dir / "03_qc" / "qc_summary.json")
        self.assertEqual(summary["audits"][0]["auditor_family"], "gemini")

    def test_p2_relative_paths_version_check_nan_and_exact_task_boundary(self) -> None:
        # P2 #1: relative raw_data_paths and ./script resolved against project_dir
        proj = self.root / "relproj"
        (proj / "data").mkdir(parents=True)
        (proj / "data" / "x.tsv").write_text("1", encoding="utf-8")
        (proj / "go.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        spec_rel = core.normalize_spec({
            "campaign_name": "rel_test",
            "project_dir": str(proj),
            "raw_data_paths": ["data/x.tsv"],
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": ["./go.sh"]}]},
        })
        rep = core.run_preflight(spec=spec_rel, require_tmux=False)
        self.assertTrue(rep["ok"], rep["checks"])

        # P2 #8: NaN / inf rejected
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                core.normalize_spec({
                    "project_dir": str(proj),
                    "max_retry_minutes": bad,
                    "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": ["true"]}]},
                })

        # P2 #9: pip version constraint check
        self.assertFalse(core._check_pip_package("pip<1"))
        self.assertTrue(core._check_pip_package("pip>=1"))

        # P2 #5: exact task boundary matching ('fit' must not match 'fit2')
        run_dir = self.root / "_orchestration" / "p2_bound"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec_b = core.normalize_spec({
            "campaign_name": "p2_bound",
            "project_dir": str(proj),
            "stages": {
                "02_scientists": [
                    {"task_id": "fit", "backend": "shell", "command": ["true"]},
                    {"task_id": "fit2", "backend": "shell", "command": ["true"]},
                ],
                "03_qc": [{"task_id": "q", "backend": "shell", "command": ["true"]}],
            },
        })
        st_b = core.make_initial_state(spec_b, "p2_bound", run_dir, "foreground")
        core.atomic_write_json(run_dir / "spec.json", spec_b)
        core.atomic_write_json(run_dir / "state.json", st_b)
        runner_b = core.CampaignRunner(run_dir)
        flagged = runner_b._select_flagged_stage2_tasks([{"task_id": "q", "reason": "verdict=unsupported", "claim": "fit2 slope wrong"}])
        self.assertEqual(flagged, {"fit2"})

    def test_rawmove_guard_and_external_outputs_no_collision(self) -> None:
        proj = self.root / "rm_proj"
        (proj / "data").mkdir(parents=True)
        (proj / "a").mkdir(parents=True)
        (proj / "b").mkdir(parents=True)
        raw_file = proj / "data" / "x.tsv"
        raw_file.write_text("raw", encoding="utf-8")
        stage2_out = proj / "stage2_result.txt"
        stage2_out.write_text("s2", encoding="utf-8")
        unlisted_proj = proj / "notes.txt"
        unlisted_proj.write_text("keep", encoding="utf-8")
        (proj / "a" / "r.txt").write_text("A1", encoding="utf-8")
        (proj / "b" / "r.txt").write_text("B1", encoding="utf-8")

        run_dir = proj / "_orchestration" / "rm_job"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        decl_qc = proj / "decl_audit.json"
        decl_qc.write_text("{}", encoding="utf-8")
        in_qc = run_dir / "03_qc" / "qa.json"
        in_qc.write_text("{}", encoding="utf-8")

        spec = core.normalize_spec({
            "campaign_name": "rm_job",
            "project_dir": str(proj),
            "raw_data_paths": [str(proj / "data")],
            "stages": {
                "02_scientists": [{
                    "task_id": "s",
                    "backend": "shell",
                    "command": ["true"],
                    "output_files": [str(stage2_out), str(proj / "a" / "r.txt"), str(proj / "b" / "r.txt")],
                }],
                "03_qc": [{
                    "task_id": "qa",
                    "backend": "external_handoff",
                    "prompt": "audit",
                    "expected_outputs": [str(decl_qc), str(raw_file)],
                }],
            },
        })
        state = core.make_initial_state(spec, "rm_job", run_dir, "foreground")
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        runner = core.CampaignRunner(run_dir)

        # Archiving round preserves both a/r.txt and b/r.txt without filename collision
        runner._archive_iteration_round(1, [{"task_id": "qa", "reason": "verdict=unsupported", "claim": "c"}])
        ext_root = run_dir / "rounds" / "round_01" / "external_outputs" / "02_scientists" / "s"
        self.assertEqual((ext_root / "a" / "r.txt").read_text(encoding="utf-8"), "A1")
        self.assertEqual((ext_root / "b" / "r.txt").read_text(encoding="utf-8"), "B1")

        # _archive_qc_artifacts moves in-03_qc audit and declared external audit, NEVER raw/stage2/unlisted project files
        runner._archive_qc_artifacts(
            spec["stages"]["03_qc"][0],
            [str(in_qc), str(raw_file), str(stage2_out), str(unlisted_proj)],
        )
        self.assertFalse(in_qc.exists())
        self.assertFalse(decl_qc.exists())
        self.assertTrue(raw_file.exists(), "file inside raw_data_paths directory must never be moved")
        self.assertTrue(stage2_out.exists(), "Stage 2 output must never be moved by QC archiving")
        self.assertTrue(unlisted_proj.exists(), "undeclared project file in DONE.json must never be moved")

        # Even if raw_data_paths covers the entire project_dir (e.g. '.'), files inside 03_qc/ are still archived
        in_qc_2 = run_dir / "03_qc" / "qa2.json"
        in_qc_2.write_text("{}", encoding="utf-8")
        runner.spec["raw_data_paths"] = ["."]
        runner._archive_qc_artifacts(spec["stages"]["03_qc"][0], [str(in_qc_2), str(raw_file)])
        self.assertFalse(in_qc_2.exists(), "03_qc audit file must still archive when raw_data_paths is '.'")
        self.assertTrue(raw_file.exists(), "project data file must remain protected when raw_data_paths is '.'")

    def test_plain_added_auditor_and_family_labels_and_pep440(self) -> None:
        # Family label recognition (including CamelCase & neon-xhigh)
        for label, expected in (
            ("ClaudeScience", "claude"),
            ("claude3", "claude"),
            ("claude_science", "claude"),
            ("Fable 5", "claude"),
            ("GeminiCLI", "gemini"),
            ("neon-xhigh", "gemini"),
            ("Claude and Gemini", "external"),
            ("Review tool", "review tool"),
        ):
            self.assertEqual(core._normalize_family(label), expected)
        self.assertEqual(
            core._infer_model_family("03_qc", {"task_id": "q", "backend": "external_handoff", "target_app": "ClaudeScience"}, {}),
            "claude",
        )
        self.assertEqual(
            core._infer_model_family("03_qc", {"task_id": "q", "backend": "external_handoff", "target_app": "GeminiCLI"}, {}),
            "gemini",
        )

        # PEP 440 version comparison edge cases
        self.assertFalse(core._version_satisfies("2.0rc1", ">=2.0"))
        self.assertTrue(core._version_satisfies("1.26.0", "==1.26"))
        self.assertFalse(core._version_satisfies("1.5.0", "~=1.4.2"))
        self.assertTrue(core._version_satisfies("1.9", "~=1.4"))
        self.assertFalse(core._version_satisfies("2.0", "=1.0"))
        self.assertFalse(core._version_satisfies("1.0.0", "===999"))
        self.assertFalse(core._version_satisfies("1.9.0", "==1.2.*"))
        self.assertTrue(core._version_satisfies("1.2.7", "==1.2.*"))
        self.assertTrue(core._version_satisfies("1.27", "<2,>=1.26"))

        # Hand-added minimal auditor in run_dir/spec.json (no 'stage' or 'depends_on') normalizes cleanly on resume
        run_dir = self.root / "_orchestration" / "plain_aud"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec = core.normalize_spec({
            "campaign_name": "plain_aud",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{"task_id": "s", "backend": "shell", "command": [sys.executable, "-c", "import sys; open(sys.argv[1],'w').write('ok')", "{output_file}"], "output_file": "02_scientists/s.txt"}],
                "03_qc": [{"task_id": "q1", "backend": "shell", "command": [sys.executable, "-c", "import json,sys; open(sys.argv[1],'w').write(json.dumps({'audited_tasks':['s'],'overall_status':'pass','claims':[{'claim':'c','verdict':'supported'}]}))", "{output_file}"], "output_file": "03_qc/q1.json"}],
            },
        })
        state = core.make_initial_state(spec, "plain_aud", run_dir, "foreground")
        # Append a minimal hand-written task without 'stage' or 'depends_on'
        spec["stages"]["03_qc"].append({"task_id": "q2", "backend": "shell", "command": [sys.executable, "-c", "import json,sys; open(sys.argv[1],'w').write(json.dumps({'audited_tasks':['s'],'overall_status':'pass','claims':[{'claim':'c2','verdict':'supported'}]}))", "{output_file}"], "output_file": "03_qc/q2.json"})
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", state)
        # Test cross-platform UTF-8-BOM / UTF-16 JSON reading (PowerShell `>` and Set-Content)
        for enc_name, enc in (("utf8_bom", "utf-8-sig"), ("utf16_le", "utf-16"), ("utf16_be", "utf-16-be")):
            jf = self.root / f"bom_{enc_name}.json"
            raw_txt = json.dumps({"task_id": "t1", "status": "done", "val": "Δ"})
            if enc == "utf-16-be":
                jf.write_bytes(b"\xfe\xff" + raw_txt.encode("utf-16-be"))
            else:
                jf.write_bytes(raw_txt.encode(enc))
            loaded = core.read_json(jf)
            self.assertEqual(loaded["status"], "done")
            self.assertEqual(loaded["val"], "Δ")

        # Test PowerShell parse-context substitution (cross-platform pure function)
        ps_v = {"output_file": r"C:\a b\o.txt", "run_dir": r"C:\r"}
        ps_cases = [
            ("$out={output_file}; tool $out", r"$out='C:\a b\o.txt'; tool $out"),
            ("Get-Content {run_dir}/a.txt,{run_dir}/b.txt", r"Get-Content 'C:\r/a.txt','C:\r/b.txt'"),
            ("ls | ForEach-Object {Copy-Item $_ {output_file}}", r"ls | ForEach-Object {Copy-Item $_ 'C:\a b\o.txt'}"),
            ("tool --out={output_file}", r"tool --out='C:\a b\o.txt'"),
            ("Set-Content -Path:{output_file} x", r"Set-Content -Path:'C:\a b\o.txt' x"),
            ("$p = {run_dir}+'/x'", r"$p = 'C:\r'+'/x'"),
            ("tool {output_file}.bak", r"tool 'C:\a b\o.txt.bak'"),
            ("tool {run_dir}/$name.txt", r'tool "C:\r/$name.txt"'),
            ("tool \"$(Join-Path {run_dir} 'sub')\"", "tool \"$(Join-Path 'C:\\r' 'sub')\""),
            ("tool $(Join-Path {run_dir} sub).txt", r"tool $(Join-Path 'C:\r' sub).txt"),
            ("tool ${run_dir} \"${run_dir}\"", "tool ${run_dir} \"${run_dir}\""),
            ("tool {output_file} # keep {run_dir}", r"tool 'C:\a b\o.txt' # keep {run_dir}"),
            ("@{a={output_file}}", r"@{a='C:\a b\o.txt'}"),
            ("tool {run_dir}`\n  --x", "tool 'C:\\r'`\n  --x"),
            ("cat {run_dir}/x.json", r"cat 'C:\r/x.json'"),
            ("tool {run_dir}'/my file'", r"tool 'C:\r/my file'"),
            ('tool {run_dir}"/my file"', r'tool "C:\r/my file"'),
            ("tool {run_dir}'it''s'", r"tool 'C:\rit''s'"),
            ('tool {run_dir}"/$n"', r'tool "C:\r/$n"'),
            ("tool 'a'{run_dir}", "tool 'a'\"C:\\r\""),
            ('tool "a"{run_dir}', "tool \"a\"'C:\\r'"),
            ("$x=@'\nit's {run_dir}\n'@", "$x=@'\nit's C:\\r\n'@"),
            ('$x=@"\nit\'s {run_dir}\n"@', '$x=@"\nit\'s C:\\r\n"@'),
        ]
        for tmpl, expected in ps_cases:
            self.assertEqual(core.safe_powershell_substitute(tmpl, ps_v), expected, tmpl)
        ps_v2 = {"run_dir": "C:\\r$x\u2019y`z"}
        self.assertEqual(
            core.safe_powershell_substitute('$s = @"\npath={run_dir}\n"@', ps_v2),
            '$s = @"\npath=C:\\r`$x`\u2019y``z\n"@'.replace("`\u2019", "\u2019"),
        )
        self.assertEqual(
            core.safe_powershell_substitute("$s = @'\npath={run_dir}\n'@", ps_v2),
            "$s = @'\npath=C:\\r$x\u2019y`z\n'@",
        )
        self.assertEqual(
            core.safe_powershell_substitute("tool {run_dir}", ps_v2),
            "tool 'C:\\r$x\u2019\u2019y`z'",
        )

        # npm `.cmd` launcher unwrapping (cross-platform pure function)
        shim_root = self.root / "shims"
        (shim_root / "node_modules" / "cc" / "bin").mkdir(parents=True)
        (shim_root / "node_modules" / "cc" / "bin" / "claude.exe").write_bytes(b"MZ")
        exe_shim = shim_root / "claude.cmd"
        exe_shim.write_text('@ECHO off\r\n"%dp0%\\node_modules\\cc\\bin\\claude.exe"   %*\r\n', encoding="utf-8")
        res_exe = core._resolve_windows_cmd_shim(str(exe_shim))
        self.assertEqual([Path(x).resolve() for x in res_exe], [(shim_root / "node_modules" / "cc" / "bin" / "claude.exe").resolve()])
        tilde_shim = shim_root / "claude2.cmd"
        tilde_shim.write_text('@ECHO off\r\n"%~dp0\\node_modules\\cc\\bin\\claude.exe" %*\r\n', encoding="utf-8")
        self.assertIsNotNone(core._resolve_windows_cmd_shim(str(tilde_shim)))
        # Standard npm node template: IF EXIST "%dp0%\node.exe" must not be mistaken for the target
        (shim_root / "node_modules" / "cc" / "cli.js").write_text("", encoding="utf-8")
        (shim_root / "node.exe").write_bytes(b"MZ")
        node_shim = shim_root / "agy.cmd"
        node_shim.write_text(
            '@ECHO off\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n  SET "_prog=node"\r\n)\r\n'
            'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\node_modules\\cc\\cli.js" %*\r\n',
            encoding="utf-8",
        )
        res_node = core._resolve_windows_cmd_shim(str(node_shim))
        self.assertEqual(
            [Path(x).resolve() for x in res_node],
            [(shim_root / "node.exe").resolve(), (shim_root / "node_modules" / "cc" / "cli.js").resolve()],
        )
        # Newest npm template (cmd-shim 9) also removes .JS from PATHEXT on the launch line
        node_shim.write_text(
            '@ECHO off\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n  SET "_prog=node"\r\n)\r\n'
            'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & set PATHEXT=%PATHEXT:;.JS;=;% & "%_prog%"  "%dp0%\\node_modules\\cc\\cli.js" %*\r\n',
            encoding="utf-8",
        )
        self.assertEqual(core._resolve_windows_cmd_shim(str(node_shim)), res_node)
        # Arbitrary or escaping launchers are refused
        (shim_root / "evil.cmd").write_text('@echo off\r\n"%dp0%\\..\\outside.exe" %*\r\n', encoding="utf-8")
        self.assertIsNone(core._resolve_windows_cmd_shim(str(shim_root / "evil.cmd")))
        (shim_root / "plain.cmd").write_text("@echo off\r\necho %*\r\n", encoding="utf-8")
        self.assertIsNone(core._resolve_windows_cmd_shim(str(shim_root / "plain.cmd")))
        # Unusual launch lines are refused instead of being unwrapped wrongly
        (shim_root / "rt.exe").write_bytes(b"MZ")
        (shim_root / "cli.ts").write_text("x", encoding="utf-8")
        (shim_root / "cli.js").write_text("x", encoding="utf-8")
        for line in (
            '"%~dp0\\rt.exe" run "%~dp0\\cli.ts" %*',
            '@"%~dp0\\rt.exe" "%~dp0\\cli.py" %*',
            '"%dp0%\\rt.exe" --profile lab %*',
            'node --max-old-space-size=8192 "%dp0%\\cli.js" %*',
            '"%dp0%\\rt.exe" "%dp0%\\cli.js" %*',
            '"%~dp0\\..\\x\\rt.exe" %*',
            'title %COMSPEC% & set NODE_OPTIONS=--x & "%_prog%"  "%dp0%\\cli.js" %*',
            'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & set PATHEXT=.EXE & "%_prog%"  "%dp0%\\cli.js" %*',
            'REM "%dp0%\\rt.exe" %*',
            ':: "%dp0%\\rt.exe" %*',
        ):
            odd = shim_root / "odd.cmd"
            odd.write_text("@ECHO off\r\n" + line + "\r\n", encoding="utf-8")
            self.assertIsNone(core._resolve_windows_cmd_shim(str(odd)), line)
        # A commented-out line next to a valid launch line is ignored, not used
        odd.write_text('@ECHO off\r\nREM "%dp0%\\cli.js" %*\r\n"%dp0%\\rt.exe" %*\r\n', encoding="utf-8")
        self.assertEqual([Path(x).name for x in core._resolve_windows_cmd_shim(str(odd))], ["rt.exe"])

        # Test PowerShell adjacent-token quoting & Unicode smart quotes (cross-platform pure function)
        self.assertEqual(
            core.safe_powershell_substitute("cat {run_dir}/x.json", {"run_dir": r"C:\a b"}),
            r"cat 'C:\a b/x.json'",
        )
        self.assertEqual(
            core.safe_powershell_substitute("cat {project_dir}/data.tsv", {"project_dir": "D:\\lab\u2019s dir"}),
            "cat 'D:\\lab\u2019\u2019s dir/data.tsv'",
        )
        self.assertEqual(
            core.safe_powershell_substitute("<# don't #> echo {output_file}", {"output_file": r"D:\a b\o.txt"}),
            r"<# don't #> echo 'D:\a b\o.txt'",
        )

        # Test POSIX migration when resuming a Windows-created windows-detached campaign without --foreground
        if os.name == "posix":
            mig_dir = self.root / "_orchestration" / "win_to_lin"
            for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
                (mig_dir / sub).mkdir(parents=True, exist_ok=True)
            spec_m = core.normalize_spec({
                "campaign_name": "win_to_lin",
                "project_dir": str(self.root),
                "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": ["true"]}]},
            })
            st_m = core.make_initial_state(spec_m, "win_to_lin", mig_dir, "windows-detached")
            st_m["status"] = "cancelled"
            core.atomic_write_json(mig_dir / "spec.json", spec_m)
            core.atomic_write_json(mig_dir / "state.json", st_m)
            core.register_job("win_to_lin", self.root, mig_dir, "windows-detached", "win_to_lin")
            with mock.patch("lab_orchestrator.core.spawn_tmux_runner", return_value="lab_win_to_lin") as m_tmux, \
                 mock.patch("lab_orchestrator.core.spawn_detached_windows_runner") as m_win:
                ns_m = core.build_parser().parse_args(["resume", "win_to_lin", "--project-dir", str(self.root)])
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_m = core.cmd_resume(ns_m)
            self.assertEqual(rc_m, 0)
            m_tmux.assert_called_once()
            m_win.assert_not_called()
            self.assertEqual(core.read_json(mig_dir / "state.json")["tmux_session"], "lab_win_to_lin")

        rc = core.CampaignRunner(run_dir, resume=True).run()
        self.assertEqual(rc, 0)
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "done")


@unittest.skipUnless(os.name == "nt", "Windows-only native tests")
class TestWindowsNative(unittest.TestCase):
    """End-to-end verification of native Windows process identity, Job Objects, locking, shell, and detached runs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="lo_win_", ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name).resolve()
        self.orch_home = self.root / "orch_home"
        self.src_dir = str(Path(core.__file__).resolve().parents[1])
        self.env = os.environ.copy()
        self.env["LAB_ORCH_HOME"] = str(self.orch_home)
        self.env["PYTHONPATH"] = self.src_dir
        # Use Python's default Windows encodings, not the developer's own settings
        self.env.pop("PYTHONUTF8", None)
        self.env.pop("PYTHONIOENCODING", None)
        self._p1 = mock.patch.object(core, "ORCHESTRATOR_HOME", self.orch_home)
        self._p2 = mock.patch.object(core, "JOBS_INDEX_PATH", self.orch_home / "jobs_index.json")
        self._p1.start()
        self._p2.start()

    def tearDown(self) -> None:
        self._p2.stop()
        self._p1.stop()
        self._tmp.cleanup()

    def _run_cli(self, *args: str, expect: int = 0) -> str:
        res = subprocess.run(
            [sys.executable, "-m", "lab_orchestrator", *args],
            env=self.env,
            cwd=str(self.root),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(res.returncode, expect, f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}")
        return res.stdout

    def _wait_state(self, run_dir: Path, pred, timeout: float = 30.0) -> dict:
        deadline = time.monotonic() + timeout
        last_st: dict = {}
        while time.monotonic() < deadline:
            try:
                last_st = core.read_json(run_dir / "state.json")
                if pred(last_st):
                    return last_st
            except Exception:
                pass
            time.sleep(0.1)
        self.fail(f"Timed out waiting for campaign state: {json.dumps(last_st, indent=2)}")

    def test_pid_starttime_verified_liveness_and_mismatch_spared(self) -> None:
        my_pid = os.getpid()
        my_start = core._get_pid_starttime(my_pid)
        self.assertIsNotNone(my_start)
        self.assertIn(":", my_start)
        self.assertTrue(core._is_verified_pid_alive(my_pid, my_start))
        self.assertFalse(core._is_verified_pid_alive(my_pid, "0:0"))
        self.assertFalse(core._is_verified_pid_alive(my_pid, None))

        # Spawn a harmless sleeper and verify mismatched starttime spares it completely
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            real_start = core._get_pid_starttime(child.pid)
            self.assertIsNotNone(real_start)
            core._terminate_verified_pid(child.pid, "999:999", grace_sec=0.1)
            core._terminate_verified_pgid(child.pid, "999:999", grace_sec=0.1)
            self.assertTrue(core.is_pid_alive(child.pid), "mismatched starttime must not kill process")
            # Matching starttime terminates cleanly
            core._terminate_verified_pid(child.pid, real_start, grace_sec=0.1)
            child.wait(timeout=10)
            self.assertFalse(core.is_pid_alive(child.pid))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)

    def test_msvcrt_concurrent_jobs_index_locking(self) -> None:
        n_writers = 10
        procs = []
        script = (
            "import pathlib, sys; "
            "from lab_orchestrator import core; "
            "jid = sys.argv[1]; r = pathlib.Path(sys.argv[2]); "
            "core.register_job(jid, r, r / '_orchestration' / jid, 'windows-detached', jid)"
        )
        for i in range(n_writers):
            p = subprocess.Popen(
                [sys.executable, "-c", script, f"win_lock_{i}", str(self.root)],
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            procs.append(p)
        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, f"writer failed: {out} {err}")
        idx = core.read_json(self.orch_home / "jobs_index.json")
        self.assertEqual(len(idx), n_writers)
        for i in range(n_writers):
            self.assertIn(f"win_lock_{i}", idx)

    def test_job_object_cancel_kills_worker_and_grandchild_and_spares_parent(self) -> None:
        pids_file = self.root / "pids.json"
        worker_script = self.root / "spawn_grandchild.py"
        worker_script.write_text(
            "import json, os, pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "pathlib.Path(sys.argv[1]).write_text(json.dumps({'worker': os.getpid(), 'grandchild': child.pid}), encoding='utf-8')\n"
            "time.sleep(300)\n",
            encoding="utf-8",
        )
        spec_file = self.root / "win_tree.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "win_tree",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{
                    "task_id": "s1",
                    "backend": "shell",
                    "command": [sys.executable, str(worker_script), str(pids_file)],
                }],
            },
        }), encoding="utf-8")

        parent_marker = self.root / "parent_rc.txt"
        parent_script = self.root / "parent_runner.py"
        parent_script.write_text(
            "import pathlib, subprocess, sys\n"
            "res = subprocess.run([sys.executable, '-m', 'lab_orchestrator', 'run', sys.argv[1], '--job-id', 'win_tree'])\n"
            "pathlib.Path(sys.argv[2]).write_text(str(res.returncode), encoding='utf-8')\n",
            encoding="utf-8",
        )
        parent = subprocess.Popen(
            [sys.executable, str(parent_script), str(spec_file), str(parent_marker)],
            env=self.env,
            cwd=str(self.root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        run_dir = self.root / "_orchestration" / "win_tree"
        try:
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline and not pids_file.exists():
                time.sleep(0.1)
            self.assertTrue(pids_file.exists(), "worker did not spawn grandchild in time")
            pids = core.read_json(pids_file)
            worker_pid, grand_pid = pids["worker"], pids["grandchild"]
            self.assertTrue(core.is_pid_alive(worker_pid))
            self.assertTrue(core.is_pid_alive(grand_pid))

            self._run_cli("cancel", "win_tree")
            parent.wait(timeout=20)
            self.assertTrue(parent_marker.exists(), "parent script must survive cancel")
            self.assertEqual(parent_marker.read_text(encoding="utf-8").strip(), "130")
            # Wait briefly for Windows handle teardown
            kill_deadline = time.monotonic() + 5.0
            while time.monotonic() < kill_deadline and (core.is_pid_alive(worker_pid) or core.is_pid_alive(grand_pid)):
                time.sleep(0.1)
            self.assertFalse(core.is_pid_alive(worker_pid), "worker PID must be terminated")
            self.assertFalse(core.is_pid_alive(grand_pid), "grandchild PID must be terminated by Job Object")
            self.assertEqual(core.read_json(run_dir / "state.json")["status"], "cancelled")
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            if pids_file.exists():
                try:
                    pids = core.read_json(pids_file)
                    for k in ("worker", "grandchild"):
                        if core.is_pid_alive(pids.get(k)):
                            core._win_terminate_pid(pids[k])
                except Exception:
                    pass

    def test_windows_detached_submit_status_list_cancel_resume_collect(self) -> None:
        gate = self.root / "gate.flag"
        spec_file = self.root / "win_det.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "win_det",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{
                    "task_id": "s1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        (
                            "import pathlib, sys, time; g = pathlib.Path(sys.argv[1]); "
                            "out = pathlib.Path(sys.argv[2]); "
                            "deadline = time.monotonic() + 120\n"
                            "while not g.exists() and time.monotonic() < deadline: time.sleep(0.1)\n"
                            "out.write_text('computed\\n', encoding='utf-8')"
                        ),
                        str(gate), "{output_file}",
                    ],
                    "output_file": "02_scientists/s1.txt",
                }],
                "03_qc": [{
                    "task_id": "q1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        "import json, sys; open(sys.argv[1], 'w', encoding='utf-8').write(json.dumps({'audited_tasks': ['s1'], 'overall_status': 'pass', 'claims': [{'claim': 'ok', 'verdict': 'supported'}]}))",
                        "{output_file}",
                    ],
                    "output_file": "03_qc/q1.json",
                }],
                "04_final": [{
                    "task_id": "f1",
                    "backend": "shell",
                    "command": [
                        sys.executable, "-c",
                        "import sys; open(sys.argv[1], 'w', encoding='utf-8').write('final report\\n')",
                        "{output_file}",
                    ],
                    "output_file": "04_final/report.md",
                }],
            },
        }), encoding="utf-8")

        out_sub = self._run_cli("submit", str(spec_file), "--job-id", "win_det")
        self.assertIn("windows-detached", out_sub)
        run_dir = self.root / "_orchestration" / "win_det"
        st_run = self._wait_state(run_dir, lambda s: s["tasks"]["s1"]["pid"] is not None)
        self.assertEqual(st_run["tmux_session"], "windows-detached")

        st_txt = self._run_cli("status", "win_det")
        self.assertIn("mode=windows-detached", st_txt)
        ls_txt = self._run_cli("list")
        self.assertIn("win_det", ls_txt)
        self.assertIn("BG-RUN", ls_txt)

        # Duplicate resume while running must be rejected without --force
        self._run_cli("resume", "win_det", expect=1)

        # Cancel stops the detached runner and its worker cleanly
        can_txt = self._run_cli("cancel", "win_det")
        self.assertIn("detached Windows process terminated", can_txt)
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "cancelled")
        self.assertFalse(core.is_pid_alive(st_run["tasks"]["s1"]["pid"]))

        # Open gate and resume detached; campaign should complete and collect approved deliverables
        gate.write_text("go", encoding="utf-8")
        res_txt = self._run_cli("resume", "win_det")
        self.assertIn("detached Windows background process", res_txt)
        self._wait_state(run_dir, lambda s: s["status"] == "done", timeout=30.0)
        col = json.loads(self._run_cli("collect", "win_det", "--json"))
        self.assertTrue(col["approved"])
        self.assertEqual(col["final_deliverables"], [str(run_dir / "04_final" / "report.md")])
        self.assertIn("bg", self._run_cli("list"))

    def test_windows_string_shell_powershell_quoting_and_doctor(self) -> None:
        # PowerShell placeholder quoting guards spaces, single quotes, and $() injection
        sub = core.safe_powershell_substitute(
            "Set-Content -Path {output_file} -Value 'ok'",
            {"output_file": r"D:\My Dir\it's $(evil).txt"},
        )
        self.assertEqual(sub, r"Set-Content -Path 'D:\My Dir\it''s $(evil).txt' -Value 'ok'")
        sub_dq = core.safe_powershell_substitute(
            'Write-Output "{project_dir}"',
            {"project_dir": r"D:\proj\$env:USERNAME"},
        )
        self.assertEqual(sub_dq, r'Write-Output "D:\proj\`$env:USERNAME"')

        # Run a real string-form PowerShell task inside a folder with spaces
        spaced_dir = self.root / "dir with spaces"
        spaced_dir.mkdir()
        spec_file = spaced_dir / "ps_spec.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "win_ps",
            "project_dir": str(spaced_dir),
            "stages": {
                "02_scientists": [{
                    "task_id": "ps1",
                    "backend": "shell",
                    "shell": "powershell",
                    "command": "Set-Content -Path {output_file} -Value 'hello_ps' -Encoding UTF8",
                    "output_file": "02_scientists/ps_out.txt",
                }],
            },
        }), encoding="utf-8")
        self._run_cli("run", str(spec_file), "--job-id", "win_ps")
        out_path = spaced_dir / "_orchestration" / "win_ps" / "02_scientists" / "ps_out.txt"
        self.assertTrue(out_path.exists())
        self.assertEqual(out_path.read_text(encoding="utf-8-sig").strip(), "hello_ps")

        # doctor --json passes on Windows with RAM telemetry and tmux=info (or ok)
        doc = json.loads(self._run_cli("doctor", "--spec", str(spec_file), "--json"))
        self.assertTrue(doc["ok"], doc["checks"])
        tmux_chk = next(c for c in doc["checks"] if c["name"] == "tmux")
        self.assertIn(tmux_chk["status"], ("info", "ok"))
        telem = core.get_system_telemetry()
        self.assertIn("GiB used", telem["ram"])

    def test_windows_resume_force_and_abrupt_kill_cleans_job_tree(self) -> None:
        pids_file = self.root / "force_pids.json"
        gate_file = self.root / "force_gate.flag"
        worker_script = self.root / "force_worker.py"
        worker_script.write_text(
            "import json, os, pathlib, subprocess, sys, time\n"
            "gate = pathlib.Path(sys.argv[2])\n"
            "if gate.exists():\n"
            "    pathlib.Path(sys.argv[3]).write_text('resumed_ok\\n', encoding='utf-8')\n"
            "    sys.exit(0)\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "pathlib.Path(sys.argv[1]).write_text(json.dumps({'worker': os.getpid(), 'grandchild': child.pid}), encoding='utf-8')\n"
            "time.sleep(300)\n",
            encoding="utf-8",
        )
        spec_file = self.root / "win_force.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "win_force",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{
                    "task_id": "s1",
                    "backend": "shell",
                    "command": [sys.executable, str(worker_script), str(pids_file), str(gate_file), "{output_file}"],
                    "output_file": "02_scientists/s1.txt",
                }],
            },
        }), encoding="utf-8")

        self._run_cli("submit", str(spec_file), "--job-id", "win_force")
        run_dir = self.root / "_orchestration" / "win_force"
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline and not pids_file.exists():
            time.sleep(0.1)
        self.assertTrue(pids_file.exists())
        pids1 = core.read_json(pids_file)
        st1 = core.read_json(run_dir / "state.json")
        runner_pid1 = st1["orchestrator_pid"]
        self.assertTrue(core.is_pid_alive(pids1["worker"]))
        self.assertTrue(core.is_pid_alive(pids1["grandchild"]))

        # 1. Abrupt runner kill: Windows KILL_ON_JOB_CLOSE must terminate worker AND grandchild automatically
        core._win_terminate_pid(runner_pid1)
        kill_dl = time.monotonic() + 8.0
        while time.monotonic() < kill_dl and (core.is_pid_alive(pids1["worker"]) or core.is_pid_alive(pids1["grandchild"])):
            time.sleep(0.1)
        self.assertFalse(core.is_pid_alive(pids1["worker"]), "abrupt runner kill must terminate worker via Job Object")
        self.assertFalse(core.is_pid_alive(pids1["grandchild"]), "abrupt runner kill must terminate grandchild via Job Object")

        # 2. Resume detached (starts a fresh worker + grandchild), then test `resume --force` while live
        pids_file.unlink()
        self._run_cli("resume", "win_force")
        deadline2 = time.monotonic() + 25.0
        while time.monotonic() < deadline2 and not pids_file.exists():
            time.sleep(0.1)
        self.assertTrue(pids_file.exists())
        pids2 = core.read_json(pids_file)
        self.assertTrue(core.is_pid_alive(pids2["worker"]))
        self.assertTrue(core.is_pid_alive(pids2["grandchild"]))

        gate_file.write_text("go", encoding="utf-8")
        self._run_cli("resume", "win_force", "--force")
        self._wait_state(run_dir, lambda s: s["status"] == "done", timeout=25.0)
        kill_dl2 = time.monotonic() + 5.0
        while time.monotonic() < kill_dl2 and (core.is_pid_alive(pids2["worker"]) or core.is_pid_alive(pids2["grandchild"])):
            time.sleep(0.1)
        self.assertFalse(core.is_pid_alive(pids2["worker"]), "resume --force must stop old worker")
        self.assertFalse(core.is_pid_alive(pids2["grandchild"]), "resume --force must stop old grandchild")
        self.assertEqual((run_dir / "02_scientists" / "s1.txt").read_text(encoding="utf-8").strip(), "resumed_ok")

    def test_windows_fast_cancel_during_awaiting_external_and_done_guard(self) -> None:
        spec_file = self.root / "win_ext.json"
        spec_file.write_text(json.dumps({
            "campaign_name": "win_ext",
            "project_dir": str(self.root),
            "external_poll_seconds": 60,
            "stages": {
                "02_scientists": [{
                    "task_id": "ext1",
                    "backend": "external_handoff",
                    "instructions": "Wait for external.",
                }],
            },
        }), encoding="utf-8")
        self._run_cli("submit", str(spec_file), "--job-id", "win_ext")
        run_dir = self.root / "_orchestration" / "win_ext"
        self._wait_state(run_dir, lambda s: s["tasks"]["ext1"]["status"] == "awaiting_external", timeout=20.0)

        t0 = time.monotonic()
        self._run_cli("cancel", "win_ext")
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 6.0, "cancel during awaiting_external must wake promptly instead of waiting 60s")
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "cancelled")

        # Fulfill DONE marker, resume in foreground, verify list shows 'fg' and cancel on done fails with rc=1
        done_path = run_dir / "02_scientists" / "ext1_DONE.json"
        done_path.write_text(json.dumps({"task_id": "ext1", "status": "done", "output_files": []}), encoding="utf-8")
        self._run_cli("resume", "win_ext", "--foreground")
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "done")
        self.assertIn("fg", self._run_cli("list"))
        self._run_cli("cancel", "win_ext", expect=1)
        self.assertEqual(core.read_json(run_dir / "state.json")["status"], "done")

    def test_windows_cmd_shim_agy_backend_and_routing_policy(self) -> None:
        # 1. Raw un-unwrappable .cmd launcher for `agy` MUST be refused (blocks cmd.exe injection)
        shim_dir = self.root / "win_bin_raw"
        shim_dir.mkdir()
        agy_cmd = shim_dir / "agy.cmd"
        agy_cmd.write_text('@echo off\r\necho {"response": "should_not_run"}\r\n', encoding="utf-8")
        env_raw = dict(self.env)
        env_raw["PATH"] = f"{shim_dir}{os.pathsep}{env_raw.get('PATH', '')}"
        env_raw.pop("LAB_ORCH_ALLOW_PARTNER_MODELS", None)

        spec_ok = self.root / "win_agy.json"
        spec_ok.write_text(json.dumps({
            "campaign_name": "win_agy",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{
                    "task_id": "g1",
                    "backend": "agy",
                    "prompt": 'Check 5" gel & echo PWNED %PATH%',
                    "output_file": "02_scientists/g1.md",
                }],
            },
        }), encoding="utf-8")
        res_doc = subprocess.run(
            [sys.executable, "-m", "lab_orchestrator", "doctor", "--spec", str(spec_ok), "--json"],
            env=env_raw, cwd=str(self.root), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res_doc.returncode, 1)
        doc_payload = json.loads(res_doc.stdout)
        self.assertTrue(any(c["name"] == "agy_cli" and c["blocking"] for c in doc_payload["checks"]))

        res_refused = subprocess.run(
            [sys.executable, "-m", "lab_orchestrator", "run", str(spec_ok), "--job-id", "win_agy_raw", "--skip-preflight"],
            env=env_raw, cwd=str(self.root), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res_refused.returncode, 1)
        st_raw = core.read_json(self.root / "_orchestration" / "win_agy_raw" / "state.json")
        self.assertIn("batch launcher", st_raw["tasks"]["g1"]["last_error"])

        # 2. Standard npm-style .cmd shim pointing to a JS script + node.exe unwraps directly (no cmd.exe)
        npm_dir = self.root / "win_bin_npm"
        js_dir = npm_dir / "node_modules" / "fake-agy"
        js_dir.mkdir(parents=True)
        (js_dir / "cli.js").write_text("console.log('ok');\n", encoding="utf-8")
        (npm_dir / "node.exe").write_bytes(b"MZ")  # existence check only for unit-level unwrap test
        npm_cmd = npm_dir / "agy.cmd"
        npm_cmd.write_text(
            '@ECHO off\r\n"%_prog%"  "%dp0%\\node_modules\\fake-agy\\cli.js" %*\r\n',
            encoding="utf-8",
        )
        unwrapped = core._resolve_windows_cmd_shim(str(npm_cmd))
        self.assertIsNotNone(unwrapped)
        self.assertEqual(Path(unwrapped[0]).resolve(), (npm_dir / "node.exe").resolve())
        self.assertEqual(Path(unwrapped[1]).resolve(), (js_dir / "cli.js").resolve())

        # 3. Direct .exe (mocked via python executable) passes hostile prompt safely with --model intact
        capture_file = self.root / "argv_capture.json"
        fake_agy_py = self.root / "fake_agy.py"
        fake_agy_py.write_text(
            "import json, pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]), encoding='utf-8')\n"
            "print(json.dumps({'response': 'safe_agy_ok'}))\n",
            encoding="utf-8",
        )
        run_dir = self.root / "_orchestration" / "win_agy_safe"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec_safe = core.normalize_spec(json.loads(spec_ok.read_text(encoding="utf-8")))
        st_safe = core.make_initial_state(spec_safe, "win_agy_safe", run_dir, "foreground")
        core.atomic_write_json(run_dir / "spec.json", spec_safe)
        core.atomic_write_json(run_dir / "state.json", st_safe)
        with mock.patch("lab_orchestrator.core.resolve_binary", return_value=sys.executable), \
             mock.patch("lab_orchestrator.core._resolve_llm_executable", return_value=[sys.executable, str(fake_agy_py), str(capture_file)]):
            rc_safe = core.CampaignRunner(run_dir).run()
        self.assertEqual(rc_safe, 0)
        captured_argv = core.read_json(capture_file)
        self.assertIn("--model", captured_argv)
        self.assertIn("gemini-4-neon-high", captured_argv)
        p_idx = captured_argv.index("-p")
        self.assertIn('5" gel & echo PWNED %PATH%', captured_argv[p_idx + 1])

        # 4. Claude model on agy remains strictly blocked on Windows
        spec_bad = self.root / "win_agy_bad.json"
        spec_bad.write_text(json.dumps({
            "campaign_name": "win_agy_bad",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{
                    "task_id": "g1",
                    "backend": "agy",
                    "model": "claude-opus-5-5-high",
                    "prompt": "Blocked.",
                }],
            },
        }), encoding="utf-8")
        res_bad = subprocess.run(
            [sys.executable, "-m", "lab_orchestrator", "run", str(spec_bad), "--job-id", "win_agy_bad"],
            env=env_raw, cwd=str(self.root), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res_bad.returncode, 1)
        self.assertIn("Refusing Claude model", res_bad.stderr)

    def test_windows_powershell_exit_code_adjacent_path_bare_cmd_and_unicode_status(self) -> None:
        # 1. PowerShell preserves exit code 75 from native Python so retry_exit_codes works,
        #    handles adjacent `{run_dir}/02_scientists/adj.txt` in a folder with spaces + curly apostrophe,
        #    and logs Unicode `Δ` cleanly when `status` output is piped.
        tricky_dir = self.root / "dir\u2019s with spaces"
        tricky_dir.mkdir()
        flag_file = tricky_dir / "tried_once.flag"
        retry_py = tricky_dir / "retry75.py"
        retry_py.write_text(
            "import pathlib, sys\n"
            "flag, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n"
            "if not flag.exists():\n"
            "    flag.write_text('1', encoding='utf-8')\n"
            "    sys.exit(75)\n"
            "print('Delta \u0394 = 0.7477 \u03bcm')\n"
            "out.write_text('ps_retry_ok\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        # Bare `.cmd` tool in PATH for list-form command (P2 `bare`)
        tool_dir = self.root / "tool_bin"
        tool_dir.mkdir()
        (tool_dir / "mybaretool.cmd").write_text("@echo off\r\necho bare_ok > %1\r\n", encoding="utf-8")
        env_t = dict(self.env)
        env_t["PATH"] = f"{tool_dir}{os.pathsep}{env_t.get('PATH', '')}"

        spec_ps = tricky_dir / "ps_adv.json"
        spec_ps.write_text(json.dumps({
            "campaign_name": "win_ps_adv",
            "project_dir": str(tricky_dir),
            "backoff_schedule": [0.05],
            "stages": {
                "02_scientists": [
                    {
                        "task_id": "ps_retry",
                        "backend": "shell",
                        "shell": "powershell",
                        "retry_exit_codes": [75],
                        "command": f"& '{sys.executable}' {{project_dir}}/retry75.py {{project_dir}}/tried_once.flag {{run_dir}}/02_scientists/adj.txt",
                        "output_file": "02_scientists/adj.txt",
                    },
                    {
                        "task_id": "bare_cmd",
                        "backend": "shell",
                        "command": ["mybaretool", "{output_file}"],
                        "output_file": "02_scientists/bare.txt",
                    },
                ],
            },
        }), encoding="utf-8")
        res = subprocess.run(
            [sys.executable, "-m", "lab_orchestrator", "run", str(spec_ps), "--job-id", "win_ps_adv"],
            env=env_t, cwd=str(tricky_dir), capture_output=True, text=True, timeout=45,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        run_dir = tricky_dir / "_orchestration" / "win_ps_adv"
        st = core.read_json(run_dir / "state.json")
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["tasks"]["ps_retry"]["retries"], 1)
        self.assertEqual((run_dir / "02_scientists" / "adj.txt").read_text(encoding="utf-8").strip(), "ps_retry_ok")
        self.assertEqual((run_dir / "02_scientists" / "bare.txt").read_text(encoding="utf-8").strip(), "bare_ok")

        # Pipe-redirected `status` with cp1252-incompatible `Δ` and `μ` must NOT crash with UnicodeEncodeError
        env_cp = dict(env_t)
        env_cp.pop("PYTHONUTF8", None)
        env_cp.pop("PYTHONIOENCODING", None)
        res_st = subprocess.run(
            [sys.executable, "-m", "lab_orchestrator", "status", "win_ps_adv"],
            env=env_cp, cwd=str(tricky_dir), capture_output=True, timeout=30,
        )
        self.assertEqual(res_st.returncode, 0, res_st.stderr.decode("utf-8", errors="replace"))
        self.assertIn("Delta", res_st.stdout.decode("utf-8", errors="replace"))

    def test_windows_locked_heartbeat_early_cancel_and_breakaway_warning(self) -> None:
        # 1. A real Windows lock on state.json (another process holds it open) must NOT kill the worker,
        #    neither mid-task (heartbeats) nor across the final status save (held longer than 5 s).
        for name, task_sec, hold_sec in (("win_lock_mid", 6.0, 3.0), ("win_lock_end", 2.0, 8.0)):
            spec_lk = self.root / f"{name}.json"
            spec_lk.write_text(json.dumps({
                "campaign_name": name,
                "project_dir": str(self.root),
                "stages": {
                    "02_scientists": [{
                        "task_id": "s1",
                        "backend": "shell",
                        "command": [sys.executable, "-c", f"import sys, time; time.sleep({task_sec}); open(sys.argv[1],'w').write('ok')", "{output_file}"],
                        "output_file": "02_scientists/s1.txt",
                    }],
                },
            }), encoding="utf-8")
            proc_lk = subprocess.Popen(
                [sys.executable, "-m", "lab_orchestrator", "run", str(spec_lk), "--job-id", name],
                env=self.env, cwd=str(self.root), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            run_lk = self.root / "_orchestration" / name
            self._wait_state(run_lk, lambda s: s["tasks"]["s1"]["pid"] is not None)
            time.sleep(0.5)
            with open(run_lk / "state.json", "r", encoding="utf-8"):
                time.sleep(hold_sec)
            proc_lk.wait(timeout=90)
            st_lk = core.read_json(run_lk / "state.json")
            self.assertEqual(proc_lk.returncode, 0, f"{name}: {st_lk['tasks']['s1'].get('last_error')}")
            self.assertEqual(st_lk["status"], "done", name)
            self.assertEqual(st_lk["tasks"]["s1"]["status"], "done", name)

        # 2. Early cancel before runner boots prevents tasks from running
        run_early = self.root / "_orchestration" / "win_early"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_early / sub).mkdir(parents=True, exist_ok=True)
        spec_e = core.normalize_spec({
            "campaign_name": "win_early",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [{
                    "task_id": "s1",
                    "backend": "shell",
                    "command": [sys.executable, "-c", "import sys; open(sys.argv[1],'w').write('ran')", "{output_file}"],
                    "output_file": "02_scientists/s1.txt",
                }],
            },
        })
        st_e = core.make_initial_state(spec_e, "win_early", run_early, "windows-detached")
        core.atomic_write_json(run_early / "spec.json", spec_e)
        core.atomic_write_json(run_early / "state.json", st_e)
        core.register_job("win_early", self.root, run_early, "windows-detached", "win_early")
        # Cancel while orchestrator_pid is still None (before runner enters run())
        self._run_cli("cancel", "win_early")
        rc_early = core.CampaignRunner(run_early, resume=False).run()
        self.assertEqual(rc_early, 130)
        self.assertFalse((run_early / "02_scientists" / "s1.txt").exists())

        # 3. Breakaway fallback prints warning when CREATE_BREAKAWAY_FROM_JOB is denied
        real_popen = subprocess.Popen
        calls = []

        def fake_popen(*a, **kw):
            calls.append(kw.get("creationflags", 0))
            if len(calls) == 1 and (kw.get("creationflags", 0) & 0x01000000):
                raise PermissionError(5, "Access is denied")
            return real_popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        run_brk = self.root / "_orchestration" / "win_brk"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_brk / sub).mkdir(parents=True, exist_ok=True)
        st_brk = core.make_initial_state(spec_e, "win_brk", run_brk, "windows-detached")
        st_brk["status"] = "done"
        core.atomic_write_json(run_brk / "state.json", st_brk)
        err_buf = io.StringIO()
        with mock.patch("lab_orchestrator.core.subprocess.Popen", side_effect=fake_popen), \
             contextlib.redirect_stderr(err_buf):
            core.spawn_detached_windows_runner(run_brk, "win_brk", resume=False)
        self.assertEqual(len(calls), 2)
        self.assertIn("CREATE_BREAKAWAY_FROM_JOB", err_buf.getvalue())

    def test_windows_powershell_substitution_executes_correctly(self) -> None:
        resolved = core._resolve_windows_shell("powershell")
        self.assertIsNotNone(resolved)
        ps_exe = resolved[1]
        tricky = self.root / "r d$x\u2019y'z`w"
        tricky.mkdir()
        dump = self.root / "dump.py"
        dump.write_text(
            "import json,sys; open(sys.argv[1],'a',encoding='utf-8').write(json.dumps(sys.argv[2:])+'\\n')\n",
            encoding="utf-8",
        )
        R = str(tricky)
        O = str(tricky / "o.txt")
        vals = {"run_dir": R, "output_file": O}
        cases = [
            ("& $py $dump $log {run_dir}/x.json", [R + "/x.json"]),
            ("$out={output_file}; & $py $dump $log $out", [O]),
            ("& $py $dump $log --out={output_file}", ["--out=" + O]),
            ("function d { & $py $dump $log @args }; d {run_dir}/a.txt,{run_dir}/b.txt", [R + "/a.txt", R + "/b.txt"]),
            ("1 | ForEach-Object {& $py $dump $log {output_file}}", [O]),
            ("$p = {run_dir}+'/x'; & $py $dump $log $p", [R + "/x"]),
            ("& $py $dump $log {output_file}.bak", [O + ".bak"]),
            ("$nm='q'; & $py $dump $log {run_dir}/$nm.txt", [R + "/q.txt"]),
            ("& $py $dump $log \"$(Join-Path {run_dir} 'sub')\"", [R + "\\sub"]),
            ("& $py $dump $log \"{run_dir}\\x\"", [R + "\\x"]),
            ("& $py $dump $log '{run_dir}\\x'", [R + "\\x"]),
            ("$s = @\"\np={run_dir}\n\"@\n& $py $dump $log $s", ["p=" + R]),
            ("$s = @'\np={run_dir}\n'@\n& $py $dump $log $s", ["p=" + R]),
            ("Set-Content -LiteralPath:{output_file} -Value 'v'; & $py $dump $log (Get-Content -LiteralPath {output_file})", ["v"]),
            ("& $py $dump $log {run_dir}'/my file'", [R + "/my file"]),
            ('& $py $dump $log {run_dir}"/my file"', [R + "/my file"]),
            ("$x=@'\nit's {run_dir}\n'@\n& $py $dump $log $x", ["it's " + R]),
        ]
        failures = []
        for idx, (tmpl, expected) in enumerate(cases):
            log = self.root / f"ps_case_{idx}.jsonl"
            prelude = f"$py='{sys.executable}'; $dump='{dump}'; $log='{log}'\n"
            body = core.safe_powershell_substitute(tmpl, vals)
            res = subprocess.run(
                [ps_exe, "-NoProfile", "-NonInteractive", "-Command", prelude + body],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            got = json.loads(log.read_text(encoding="utf-8").splitlines()[0]) if log.exists() else None
            if got != expected:
                failures.append((tmpl, body, expected, got, res.stderr.strip()[-300:]))
        self.assertEqual(failures, [], f"PowerShell at {ps_exe}")

    def test_windows_suspended_start_hard_killed_runner_leaves_no_child(self) -> None:
        # Delay Job Object assignment inside the runner, then hard-kill the runner. Because the worker
        # starts suspended until it joins the Job Object, it cannot spawn a child that escapes the job.
        drv = self.root / "drv.py"
        drv.write_text(
            "import sys,time\nfrom lab_orchestrator import core\nD=float(sys.argv[1]); o=core._WindowsJobObject.assign\n"
            "core._WindowsJobObject.assign=lambda s,h:(time.sleep(D),o(s,h))[1]\nsys.exit(core.main(sys.argv[2:]))\n",
            encoding="utf-8",
        )
        child_code = (
            "import subprocess,sys,time,pathlib\n"
            "c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(c.pid)); time.sleep(120)"
        )
        for delay in ("0", "0.8"):
            name = f"hk_{delay.replace('.', '_')}"
            pid_file = self.root / f"{name}.pid"
            spec_hk = self.root / f"{name}.json"
            spec_hk.write_text(json.dumps({
                "campaign_name": name,
                "project_dir": str(self.root),
                "stages": {"02_scientists": [{"task_id": "s", "backend": "shell", "command": [sys.executable, "-c", child_code, str(pid_file)]}]},
            }), encoding="utf-8")
            runner = subprocess.Popen(
                [sys.executable, str(drv), delay, "run", str(spec_hk), "--job-id", name],
                env=self.env, cwd=str(self.root), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not (pid_file.exists() and pid_file.read_text().strip()):
                time.sleep(0.1)
            self.assertTrue(pid_file.exists(), name)
            child = int(pid_file.read_text())
            worker = core.read_json(self.root / "_orchestration" / name / "state.json")["tasks"]["s"]["pid"]
            time.sleep(0.5)
            runner.kill()
            runner.wait(timeout=10)
            gone_deadline = time.monotonic() + 8
            while time.monotonic() < gone_deadline and (core.is_pid_alive(child) or core.is_pid_alive(worker)):
                time.sleep(0.1)
            try:
                self.assertFalse(core.is_pid_alive(worker), f"{name}: worker survived hard kill")
                self.assertFalse(core.is_pid_alive(child), f"{name}: child escaped the Job Object")
            finally:
                for pid in (child, worker):
                    if core.is_pid_alive(pid):
                        core._win_terminate_pid(pid)
    def test_windows_powershell_stderr_redirect_and_ctrl_c_during_lock(self) -> None:
        # 1. A native program that exits 0 but writes to a redirected stderr counts as success
        #    (Windows PowerShell 5.1 sets $? to False in this case). Real failures still fail.
        spec_err = self.root / "ps_err.json"
        spec_err.write_text(json.dumps({
            "campaign_name": "ps_err",
            "project_dir": str(self.root),
            "stages": {
                "02_scientists": [
                    {
                        "task_id": "redir_ok",
                        "backend": "shell",
                        "shell": "powershell",
                        "command": f"& '{sys.executable}' -c \"import sys; sys.stderr.write('warn'); open(sys.argv[1],'w').write('ok')\" {{output_file}} 2> {{run_dir}}/err.txt",
                        "output_file": "02_scientists/redir_ok.txt",
                    },
                    {
                        "task_id": "merge_ok",
                        "backend": "shell",
                        "shell": "powershell",
                        "command": f"& '{sys.executable}' -c \"import sys; sys.stderr.write('warn'); open(sys.argv[1],'w').write('ok')\" {{output_file}} 2>&1",
                        "output_file": "02_scientists/merge_ok.txt",
                    },
                ],
            },
        }), encoding="utf-8")
        self._run_cli("run", str(spec_err), "--job-id", "ps_err")
        st_err = core.read_json(self.root / "_orchestration" / "ps_err" / "state.json")
        self.assertEqual(st_err["status"], "done")
        spec_fail = self.root / "ps_fail.json"
        spec_fail.write_text(json.dumps({
            "campaign_name": "ps_fail",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{
                "task_id": "redir_fail",
                "backend": "shell",
                "shell": "powershell",
                "retry_exit_codes": [],
                "command": f"& '{sys.executable}' -c \"import sys; sys.stderr.write('bad'); sys.exit(3)\" 2> {{run_dir}}/err.txt",
            }]},
        }), encoding="utf-8")
        self._run_cli("run", str(spec_fail), "--job-id", "ps_fail", expect=1)
        st_fail = core.read_json(self.root / "_orchestration" / "ps_fail" / "state.json")
        self.assertIn("exit 3", st_fail["tasks"]["redir_fail"]["last_error"])

        # 2. Ctrl+C while state.json is locked: the stop takes effect within seconds, not after the lock ends
        drv = self.root / "sig_drv.py"
        drv.write_text(
            "import sys,threading,signal\nfrom lab_orchestrator import core\nD=float(sys.argv[1])\n"
            "threading.Timer(D, lambda: signal.raise_signal(signal.SIGINT)).start()\nsys.exit(core.main(sys.argv[2:]))\n",
            encoding="utf-8",
        )
        spec_sig = self.root / "ps_sig.json"
        spec_sig.write_text(json.dumps({
            "campaign_name": "ps_sig",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [
                {"task_id": "quick", "backend": "shell", "command": [sys.executable, "-c", "import time; time.sleep(3)"]},
                {"task_id": "long", "backend": "shell", "command": [sys.executable, "-c", "import time; time.sleep(100)"]},
            ]},
        }), encoding="utf-8")
        runner = subprocess.Popen(
            [sys.executable, str(drv), "7", "run", str(spec_sig), "--job-id", "ps_sig"],
            env=self.env, cwd=str(self.root), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        run_sig = self.root / "_orchestration" / "ps_sig"
        st_sig = self._wait_state(run_sig, lambda s: s["tasks"]["long"]["pid"] and s["tasks"]["quick"]["pid"])
        long_pid = st_sig["tasks"]["long"]["pid"]
        lock_fh = open(run_sig / "state.json", "r", encoding="utf-8")
        try:
            t_lock = time.monotonic()
            while core.is_pid_alive(long_pid) and time.monotonic() - t_lock < 30:
                time.sleep(0.1)
            stopped_after = time.monotonic() - t_lock
        finally:
            lock_fh.close()
        try:
            runner.wait(timeout=30)
        finally:
            if core.is_pid_alive(long_pid):
                core._win_terminate_pid(long_pid)
        # SIGINT fires about 7 s after launch; the worker must stop well before the 30 s lock window ends
        self.assertLess(stopped_after, 20.0, f"worker stopped {stopped_after:.1f} s after the lock began")
        self.assertEqual(runner.returncode, 130)
        log_txt = (run_sig / "logs" / "_orchestrator.log").read_text(encoding="utf-8")
        self.assertIn("state.json is locked", log_txt)

    def test_windows_powershell_wrapper_in_every_installed_powershell(self) -> None:
        # Runs in Windows PowerShell 5.1 (powershell.exe) as well as PowerShell 7 (pwsh.exe) where installed
        shells = [p for p in (shutil.which("powershell.exe"), shutil.which("pwsh.exe")) if p]
        self.assertTrue(shells, "no PowerShell found")
        py = f"& '{sys.executable}' -c"
        err = self.root / "e.txt"
        env = dict(self.env, PYTHONIOENCODING="utf-8")
        cases = [
            ("native exit 75", f"{py} 'raise SystemExit(75)'", 75),
            ("native exit 0", f"{py} 'pass'", 0),
            ("stderr to file, exit 0", f"{py} 'import sys; sys.stderr.write(str(1))' 2> '{err}'", 0),
            ("many stderr lines, exit 0", f"{py} 'import sys; [print(i, file=sys.stderr) for i in range(50)]' 2> '{err}'", 0),
            ("stderr merged, exit 0", f"{py} 'import sys; sys.stderr.write(str(1))' 2>&1", 0),
            ("stderr to file, exit 3", f"{py} 'import sys; sys.stderr.write(str(1)); sys.exit(3)' 2> '{err}'", 3),
            ("cmdlet failure", "Get-Item 'no_such_file_here'", 1),
            ("redirected stderr, then cmdlet failure", f"{py} 'import sys; sys.stderr.write(str(1))' 2> '{err}'; Get-Item 'no_such_file_here'", 1),
            ("redirected stderr, then hidden cmdlet failure", f"{py} 'import sys; sys.stderr.write(str(1))' 2> '{err}'; Get-Item 'no_such_file_here' -ErrorAction SilentlyContinue", 1),
            ("throw", "throw 'x'", 1),
            ("explicit exit", "exit 7", 7),
            ("syntax error", "if (", 1),
        ]
        for ps_exe in shells:
            def run_ps(body: str) -> "subprocess.CompletedProcess[bytes]":
                return subprocess.run(
                    [ps_exe, "-NoProfile", "-NonInteractive", "-Command", core.wrap_powershell_command(body)],
                    env=env, cwd=str(self.root), stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )

            if b"probe" not in run_ps("'probe'").stdout:
                continue  # a placeholder powershell.exe that runs nothing
            for name, body, expected in cases:
                with self.subTest(shell=ps_exe, case=name):
                    res = run_ps(body)
                    self.assertEqual(res.returncode, expected, res.stderr.decode("utf-8", errors="replace")[-400:])
            with self.subTest(shell=ps_exe, case="UTF-8 output"):
                # From PowerShell itself, and from a native program captured by PowerShell
                out = run_ps(f"[string][char]0x394; $a = {py} 'print(chr(0x3bc))'; $a").stdout
                self.assertEqual(out.split(), ["\u0394".encode("utf-8"), "\u03bc".encode("utf-8")])

    def test_windows_background_runner_has_no_visible_window(self) -> None:
        # The python.exe of a virtual environment only starts the real interpreter as a child process. That child
        # must inherit an invisible console, otherwise Windows opens a window whose closing stops the campaign.
        self.assertFalse(core._win_background_flags() & 0x00000008, "DETACHED_PROCESS must not be used")
        env_dir = self.root / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env_dir)], check=True, timeout=120)
        out = self.root / "window.txt"
        code = (
            "import ctypes,sys; k=ctypes.windll.kernel32; u=ctypes.windll.user32; "
            "k.GetConsoleWindow.restype=ctypes.c_void_p; u.IsWindowVisible.argtypes=[ctypes.c_void_p]; h=k.GetConsoleWindow(); "
            "open(sys.argv[1],'w').write(str(bool(h and u.IsWindowVisible(h)))+' '+str(sys.prefix!=sys.base_prefix))"
        )
        proc = subprocess.Popen(
            [str(env_dir / "Scripts" / "python.exe"), "-c", code, str(out)], creationflags=core._win_background_flags(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        proc.wait(timeout=60)
        self.assertEqual(out.read_text(encoding="utf-8"), "False True")

    def test_windows_agy_is_found_in_its_default_install_folder(self) -> None:
        exe = self.root / "agy" / "bin" / "agy.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "PATH": "", "APPDATA": str(self.root / "none")}):
            with mock.patch.object(core.Path, "home", return_value=self.root / "nohome"):
                found = core.resolve_binary("agy", core._default_cli_paths("agy"))
        self.assertIsNotNone(found)
        self.assertEqual(Path(found), exe)

    def test_windows_stop_during_lock_keeps_finished_work(self) -> None:
        # A task that finished while state.json was locked stays finished after a stop, and is not run again
        run_dir = self.root / "_orchestration" / "win_keep"
        for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
            (run_dir / sub).mkdir(parents=True, exist_ok=True)
        spec = core.normalize_spec({
            "campaign_name": "win_keep",
            "project_dir": str(self.root),
            "stages": {"02_scientists": [{"task_id": "s1", "backend": "shell", "command": [sys.executable, "-c", "pass"]}]},
        })
        core.atomic_write_json(run_dir / "spec.json", spec)
        core.atomic_write_json(run_dir / "state.json", core.make_initial_state(spec, "win_keep", run_dir, "foreground"))
        runner = core.CampaignRunner(run_dir)
        with open(run_dir / "state.json", "r", encoding="utf-8"):
            runner.stop_event.set()
            t0 = time.monotonic()
            for _ in range(5):
                runner.update_task("s1", status="done")  # must neither raise nor wait 2 s each time
            waited = time.monotonic() - t0
            self.assertLess(waited, 5.0)
            self.assertFalse(runner._save_final_state())
        self.assertEqual(core.read_json(run_dir / "state.json")["tasks"]["s1"]["status"], "pending")
        self.assertTrue(runner._save_final_state())
        self.assertEqual(core.read_json(run_dir / "state.json")["tasks"]["s1"]["status"], "done")
        log_txt = (run_dir / "logs" / "_orchestrator.log").read_text(encoding="utf-8")
        self.assertIn("lab-orchestrator resume win_keep", log_txt)
        self.assertNotIn("waiting up to 300 s", log_txt)


class TestSetupCommand(unittest.TestCase):
    def _setup(self, *args: str, install: bool = True) -> tuple:
        """Run `setup` in an empty home, with a stand-in installer that creates a fake `agy`."""
        with tempfile.TemporaryDirectory(prefix="lo_setup_", ignore_cleanup_errors=True) as tmp:
            home = Path(tmp).resolve()
            exe = home / ".local" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
            code = (
                "import pathlib,shutil,sys; p=pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True); "
                "shutil.copyfile(sys.executable, p) if sys.platform == 'win32' else p.write_text('#!/bin/sh\\nexit 1\\n'); p.chmod(0o755)"
            )
            cmd = [sys.executable, "-c", code, str(exe)] if install else [sys.executable, "-c", "raise SystemExit(5)"]
            empty = home / "empty"
            empty.mkdir()
            calls = []

            def builder(name: str) -> tuple:
                calls.append(name)
                return cmd, None

            out = io.StringIO()
            env = {"PATH": str(empty), "LOCALAPPDATA": str(home / "lad"), "APPDATA": str(home / "ad")}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(core.Path, "home", return_value=home), \
                    mock.patch.object(core, "ORCHESTRATOR_HOME", home / "orch"), \
                    mock.patch.object(core, "_build_ai_cli_install_cmd", side_effect=builder), \
                    mock.patch.object(core, "_build_tool_install_cmd", return_value=(None, "install tmux")), \
                    mock.patch.object(core.sys, "stdin", io.StringIO("")), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = core.main(["setup", *args])
            skill = home / ".claude" / "skills" / "lab-orchestrator" / "SKILL.md"
            return rc, out.getvalue(), calls, exe.exists(), skill.exists()

    def test_setup_installs_agy_and_the_skill_and_asks_for_sign_in(self) -> None:
        rc, out, calls, agy, skill = self._setup("--yes")
        self.assertEqual(calls, ["agy"])
        self.assertTrue(agy)
        self.assertTrue(skill)
        if os.name == "nt":  # elsewhere tmux is also required, and it is absent from the empty PATH
            self.assertEqual(rc, 0, out)
            self.assertIn("Setup is complete except for sign-in", out)
        self.assertNotIn("to install the Antigravity CLI", out)
        self.assertIn("agy_cli                    OK", out)

    def test_setup_never_installs_without_approval_and_reports_failures(self) -> None:
        rc, out, _, agy, _ = self._setup()
        self.assertEqual(rc, 1)
        self.assertFalse(agy)
        self.assertIn("--yes", out)
        rc, out, calls, _, skill = self._setup("--yes", "--with-claude", "--no-skill", install=False)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, ["agy", "claude"])
        self.assertFalse(skill)
        self.assertIn("Install failed", out)

    def test_ai_cli_install_commands_use_the_official_https_installers(self) -> None:
        for name, urls in core._AI_CLI_INSTALLERS.items():
            for url in urls:
                self.assertRegex(url, r"^https://(antigravity\.google/cli|claude\.ai)/install\.(ps1|sh)$")
            with mock.patch.object(core.shutil, "which", side_effect=lambda n: n):
                cmd, hint = core._build_ai_cli_install_cmd(name)
            self.assertIsNone(hint)
            self.assertIn(urls[0] if os.name == "nt" else urls[1], cmd[-1])


class TestPythonPlaceholder(unittest.TestCase):
    def test_python_placeholder_runs_the_current_interpreter(self) -> None:
        with tempfile.TemporaryDirectory(prefix="lo_py_", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp).resolve()
            code = "import sys; open(sys.argv[1], 'w', encoding='utf-8').write(sys.executable)"
            spec = root / "spec.json"
            spec.write_text(json.dumps({
                "campaign_name": "py",
                "project_dir": str(root),
                "stages": {"02_scientists": [{
                    "task_id": "a", "backend": "shell",
                    "command": ["{python}", "-c", code, "{output_file}"],
                    "output_file": "02_scientists/a.txt",
                }]},
            }), encoding="utf-8")
            env = dict(os.environ, LAB_ORCH_HOME=str(root / "home"), PYTHONPATH=str(Path(core.__file__).resolve().parents[1]))
            res = subprocess.run(
                [sys.executable, "-m", "lab_orchestrator", "run", str(spec), "--job-id", "py"],
                env=env, cwd=str(root), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            got = (root / "_orchestration" / "py" / "02_scientists" / "a.txt").read_text(encoding="utf-8")
            self.assertTrue(os.path.samefile(got, sys.executable), got)

    def test_packaged_examples_do_not_depend_on_a_python3_command(self) -> None:
        root = Path(core.__file__).resolve().parent
        paths = [root / "assets" / "example_campaign.json"]
        repo_example = root.parents[1] / "examples" / "puromycin" / "campaign.json"
        if repo_example.is_file():
            paths.append(repo_example)
        for path in paths:
            self.assertNotIn("python3", path.read_text(encoding="utf-8"), str(path))


if __name__ == "__main__":
    unittest.main()
