# Changelog

Notable changes to this project are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Removed

- **macOS support:** macOS is no longer a supported or tested platform. Existing macOS-specific code is unchanged.

## [0.3.0] - 2026-12-23

### Added

- **Native Windows support (without WSL2):**
  - **Win32 Job Objects (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`):** Every worker subprocess on Windows starts suspended, joins a Job Object, and only then resumes, so it cannot start a child process outside the job. `cancel`, `resume --force`, or an unexpected runner exit (including a hard kill) terminates the entire worker process tree while sparing the caller's shell or parent script.
  - **Win32 PID start-time verification (`GetProcessTimes`):** Records and verifies 100-nanosecond process creation timestamps on Windows so reused PIDs are never terminated or misreported as alive in `status`, `list`, `cancel`, or `resume`.
  - **Detached background `submit` on Windows (`windows-detached`):** `lab-orchestrator submit` and `resume` launch detached background runners (`CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB`, without a visible window, with a warning fallback when the outer terminal job restricts breakaway) that survive closing the terminal without requiring `tmux`. Shown as `mode=windows-detached` in `status` and `BG-RUN`/`bg` in `list`. Resuming a Windows-created campaign on Linux/WSL2 migrates cleanly to `tmux`.
  - **Windows file locking, encodings, and stdio:** Protects `jobs_index.json` against concurrent submissions via non-blocking `msvcrt.locking`. Heartbeats skip a locked `state.json` without stopping the worker, and status changes wait up to 5 minutes for antivirus, OneDrive, or indexer locks to clear (logged as a warning). Once Ctrl+C or `cancel` is requested, all remaining saves share a 2-second wait and the final status gets 2 seconds more, finished work is kept in memory until then, and the log says so if the final status could not be saved. Reads UTF-8, UTF-8-BOM, and UTF-16 LE/BE JSON files written by Windows PowerShell, reconfigures CLI stdout/stderr to UTF-8, and runs tasks with UTF-8 output (`PYTHONIOENCODING=utf-8` unless you set it, and UTF-8 console output in PowerShell) so Greek letters and other symbols neither crash a task nor garble its log.
  - **Safe `.cmd` shim handling & Windows `shell` execution:** Unwraps standard npm `.cmd` shims (including the cmd-shim 9 format) to the program they launch (a bundled `.exe`, or `node.exe` with a `.js` script), bypassing `cmd.exe`, and refuses any other `.cmd`/`.bat` launcher (extra arguments, other runtimes, several targets, or targets outside the launcher's folder) for `agy`/`claude_cli` so prompt text can never run as commands. Supports list-form `command` directly (including bare `.cmd` tools on PATH) and string-form `command` via native Git Bash (excluding the System32 WSL stub) or PowerShell (`pwsh` / `powershell`), configurable per task via `"shell": "auto" | "bash" | "powershell"`. PowerShell commands keep native exit codes (a program that exits 0 while writing to a redirected stderr still succeeds in Windows PowerShell 5.1), and placeholders are substituted according to PowerShell parse context (strings, here-strings, sub-expressions, unquoted words with glued quoted parts, arrays, script blocks, comments, and Unicode smart quotes). Adds Windows RAM telemetry via `GlobalMemoryStatusEx` and `os.pathsep`-safe `PATH` construction.
  - **Default install folders:** `agy` is found in `%LOCALAPPDATA%\agy\bin`, the folder used by its Windows installer, even when that folder is not on `PATH`.
  - **`{python}` placeholder:** Expands to the Python interpreter that runs `lab-orchestrator`, which is also where `pip_packages` are installed. The example campaigns use it instead of `python3`, a command that many Windows installations do not provide.
  - **CI and tests:** Added `windows-latest` to GitHub Actions CI and native Windows integration tests covering Job Object process-tree cancellation, `GetProcessTimes` PID verification, concurrent `msvcrt` index locking, detached `submit`/`status`/`list`/`cancel`/`resume`, string-form shell execution, and `doctor`.
- **`lab-orchestrator setup`:** One command installs all missing requirements after a single confirmation (or `--yes`): the Antigravity CLI through its official installer, `tmux` on Linux and macOS, the Claude Code skill, and, with `--spec`, the tools and packages of a campaign. `--install-missing` can now also install `agy` and `claude`.
- **Conversational operation:** The Claude skill now covers Linux, macOS, and Windows, and directs Claude to run every command itself. The README describes operation through the Claude desktop app, Claude Code, and remote connections.
- **Documentation:** Rewrote the README as a structured reference, updated the requirements for each platform and AI tool, added exit codes and additional campaign settings, and revised the diagram text.

## [0.2.0] - 2026-12-23

### Added

- **Pre-flight diagnostics and safe dependency installer (`lab-orchestrator doctor`):** Checks Python >=3.10, `LAB_ORCH_HOME` writability, disk space, `tmux`, GPU telemetry, `agy` / `agy login --status`, `claude` CLI, `raw_data_paths`, Gemini-on-`agy` routing, static cross-model QC independence, `required_tools`, list-form shell `command[0]`, `pip_packages`, and `conda_packages`. With `--install-missing` (prompting `[y/N]` unless `--yes`), safely installs missing dependencies and re-verifies. Fast preflight is also integrated into `submit` and `run` (with `--install-missing`, `--yes`, and `--skip-preflight`).
- **Foreground runner without `tmux` (`lab-orchestrator run <spec.json>` and `resume --foreground`):** Run and resume campaigns directly in the foreground on macOS without `tmux`, inside containers, SLURM allocations, or CI.
- **Enforced cross-model QC independence (`enforce_cross_model_qc: true` default):** Records `author_family` on every task and blocks at `qc_blocked` (`same_model_family_audit`) if a Stage 2 LLM task (`gemini` or `claude`) is audited only by the same model family in Stage 3.
- **Opt-in bounded QC revision loop (`max_iterations`, default `1`, range `1..10`):** When `max_iterations > 1` and Stage 3 blocks, archives Round `k` artifacts to `rounds/round_0k/`, writes `03_qc/qc_feedback_round_0k.json`, feeds critique back to flagged Stage 2 tasks (explicitly noting that well-supported negative or null results are valid `supported` outcomes), and re-runs Stage 3. Stops early at `qc_blocked` on stagnation (identical blocking signature across consecutive rounds) or when `max_iterations` is reached.
- **Quota wait pause (`max_retry_minutes`):** Optional cap on continuous `waiting_retry` time that pauses the campaign cleanly in `status = "quota_paused"` (exit code `4`), resumable via `lab-orchestrator resume <job_id>`.
- **Worked example (`examples/puromycin`):** A real campaign on a public enzyme-kinetics dataset, with its data, campaign file, both audit rounds, and final report.
- New and redrawn README diagrams, including the revision loop and who may audit whom.

### Changed

- Cross-model QC independence is on by default. A v0.1.0 campaign in which `agy` audits `agy` work now stops at preflight with `cross_model_qc`. Add an auditor from the other family, or set `"enforce_cross_model_qc": false`.
- `submit` and `run` check the environment and campaign before starting. Use `--skip-preflight` to skip this.
- `model_family` is accepted only on `shell` and `external_handoff` tasks.
- `pip_packages` entries may not contain spaces, and `required_tools` entries may contain spaces only when they are full paths.

### Fixed

- `cancel` and `resume --force` stop only the runner process, not its whole process group, so a script, SLURM job, or CI step that started `lab-orchestrator run` keeps running, foreground `run` handles `SIGHUP` cleanly when a terminal closes (while respecting `nohup` when `SIGHUP` is already ignored), and `cancel` wakes waiting tasks immediately instead of waiting for `SIGKILL`.
- PID identity verification falls back to `ps -o lstart=` (and `sysctl -n kern.boottime` on macOS) when `/proc` is absent, preventing reused PIDs from being signalled on macOS or misreported as alive in `list`/`status`.
- Between revision rounds, and when an earlier stage runs again, old audit files inside `03_qc/` (and explicitly declared QC outputs outside `03_qc/`, never touching `raw_data_paths`/`raw_inputs` or Stage 1/2 outputs) are archived crash-safely, and project-folder outputs are copied into `rounds/round_0k/external_outputs/` preserving relative paths.
- A task waiting on a quota-paused task in the same stage stays pending instead of failing, so the campaign reports `quota_paused` (exit code `4`), and `max_retry_minutes` counts cumulative retry wait time only (rejecting `NaN`/infinite values).
- Family labels such as `Claude-Opus-5`, `Opus 5`, `Sonnet`, or `Gemini in Antigravity` are recognised as `claude` and `gemini`, unrecognized `target_app` names count as `external`, executed auditor families are persisted so `spec.json` edits cannot relabel old audits, adding a new auditor to `spec.json` and resuming works cleanly, and adding a `shell` check beside a same-family LLM auditor no longer bypasses cross-model QC.
- Preflight resolves relative `raw_data_paths` and list-form `./script` paths against `project_dir`, checks `pip_packages` version constraints, passes `-c conda-forge -c bioconda` for `conda_packages`, and `list` reflects `resume --foreground` mode changes.
- An `agy`, `claude_cli`, or `shell` auditor cannot change its family with `"auditor_family"` in its audit file.
- `same_model_family_audit` stops the campaign at once instead of using up revision rounds.
- Stage 2 `external_handoff` tasks in a revision round get the QC feedback in their request, and their old outputs are archived.
- `collect` leaves out files in `.stale/` folders and reports the round number.
- `resume` refuses to start a second copy of a campaign that is still running in the foreground.
- `cancel` handles `quota_paused` tasks, `resume` resets their retry count, and `status` explains the pause.
- A real failure in one task is no longer reported as `quota_paused` because another task paused.
- `doctor --spec` checks for `bash` when shell tasks use a command string, and treats a missing `agy` sign-in as blocking when the campaign uses `agy`.
- Process checks on Windows no longer send a console interrupt.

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

[0.3.0]: https://github.com/Aninda2020/lab-orchestrator/releases/tag/v0.3.0
[0.2.0]: https://github.com/Aninda2020/lab-orchestrator/releases/tag/v0.2.0
[0.1.0]: https://github.com/Aninda2020/lab-orchestrator/releases/tag/v0.1.0
