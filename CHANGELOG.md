# Changelog

Notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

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

[0.1.0]: https://github.com/Aninda2020/lab-orchestrator/releases/tag/v0.1.0
