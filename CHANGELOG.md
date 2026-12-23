# Changelog

Notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-23

### Added

- **Pre-flight diagnostics and safe dependency installer (`lab-orchestrator doctor`):** Checks Python >=3.10, `LAB_ORCH_HOME` writability, disk space, `tmux`, GPU telemetry, `agy` / `agy login --status`, `claude` CLI, `raw_data_paths`, Gemini-on-`agy` routing, static cross-model QC independence, `required_tools`, list-form shell `command[0]`, `pip_packages`, and `conda_packages`. With `--install-missing` (prompting `[y/N]` unless `--yes`), safely installs missing dependencies and re-verifies. Fast preflight is also integrated into `submit` and `run` (with `--install-missing`, `--yes`, and `--skip-preflight`).
- **Foreground runner without `tmux` (`lab-orchestrator run <spec.json>` and `resume --foreground`):** Run and resume campaigns directly in the foreground on macOS without `tmux`, inside containers, SLURM allocations, or CI.
- **Enforced cross-model QC independence (`enforce_cross_model_qc: true` default):** Records `author_family` on every task and blocks at `qc_blocked` (`same_model_family_audit`) if a Stage 2 LLM task (`gemini` or `claude`) is audited only by the same model family in Stage 3.
- **Opt-in bounded QC revision loop (`max_iterations`, default `1`, range `1..10`):** When `max_iterations > 1` and Stage 3 blocks, archives Round `k` artifacts to `rounds/round_0k/`, writes `03_qc/qc_feedback_round_0k.json`, feeds critique back to flagged Stage 2 tasks (explicitly noting that well-supported negative or null results are valid `supported` outcomes), and re-runs Stage 3. Stops early at `qc_blocked` on stagnation (identical blocking signature across consecutive rounds) or when `max_iterations` is reached.
- **Quota wait pause (`max_retry_minutes`):** Optional cap on continuous `waiting_retry` time that pauses the campaign cleanly in `status = "quota_paused"` (exit code `4`), resumable via `lab-orchestrator resume <job_id>`.

## [0.1.0] - 2026-12-23

First public release.

### Added

- Four-stage campaigns (`01_plan`, `02_scientists`, `03_qc`, `04_final`) that run in a detached `tmux` session with no time limit.
- Backends `agy`, `claude_cli`, `shell`, and `external_handoff`.
- Commands `submit`, `status`, `resume`, `collect`, `cancel`, `list`, `init-example`, and `init-skill`.
- Default model routing that keeps Gemini models on `agy` and blocks `claude-*` models there unless explicitly overridden.
- Stage 3 QC stop (`qc_blocked`), with a recorded `--accept-qc` override reserved for human researchers.
- Audit coverage check: every Stage 2 task must be listed in an audit's `audited_tasks`.
- Automatic retries for rate limits and temporary server errors, with increasing waits.

### Reliability

- Old or partly written outputs never count as new work, including after a failed attempt.
- Checkpoints (`.ckp`, `.ckpt`, `.checkpoint`) and files listed in `resume_files` are kept across retries and resumes.
- When an earlier stage runs again, later stages and their audits are redone.
- `cancel` and `resume` stop only processes that belong to the campaign.
- Sensitive environment variables are not forwarded to `tmux` or written to the run directory.

[0.2.0]: https://github.com/Aninda2020/lab-orchestrator/releases/tag/v0.2.0
[0.1.0]: https://github.com/Aninda2020/lab-orchestrator/releases/tag/v0.1.0
