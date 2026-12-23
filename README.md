# lab-orchestrator 🧪

<p align="center">
  <img src="docs/assets/banner.png" alt="lab-orchestrator: a smiling flask with a bow tie conducts four stages. Plan, run, audit, report. Long research campaigns that check their own work. Survives reboots, cross-model audits, stops on failed checks." width="100%">
</p>

<p align="center">
  <a href="https://github.com/Aninda2020/lab-orchestrator/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Aninda2020/lab-orchestrator/ci.yml?branch=main&style=flat-square&label=ci" alt="CI status"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-0B8F7A?style=flat-square" alt="Python 3.10 or newer"></a>
  <a href="#what-you-need"><img src="https://img.shields.io/badge/needs-your%20AI%20tools-B86E00?style=flat-square" alt="Needs your AI tools"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-4655D6?style=flat-square" alt="Apache 2.0 license"></a>
</p>

<p align="center">
  <a href="#what-you-need">What you need</a> ·
  <a href="#installation">Install</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#see-it-work-a-real-example">Example</a> ·
  <a href="#how-it-fits-together">How it works</a> ·
  <a href="#stage-3-qc-stop-qc_blocked">QC stop</a> ·
  <a href="#cli-commands">Commands</a> ·
  <a href="#troubleshooting">Troubleshooting</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

`lab-orchestrator` runs research that takes hours, days, or weeks. You describe the work in one file, start it, and disconnect. AI agents and ordinary programs do the tasks, a separate audit checks their claims against the raw files, and only then is the report written.

**It uses your own AI tools.** It coordinates Gemini through Antigravity CLI (`agy`), Claude Science, Claude Code CLI (`claude`), and any command you can run in a shell. You install and sign in to these yourself. See [What you need](#what-you-need).

**Nobody grades their own work.** Claude checks what Gemini wrote, and Gemini checks what Claude wrote, always against the raw files.

**It stops when something is wrong.** A claim that fails its audit, or an audit that is missing or unreadable, holds the campaign before the report. You can allow a few automatic rounds of revision. After that, only a person may let it continue anyway.

**Small and easy to inspect.** The program itself is plain Python with no extra Python packages, and it saves everything as readable files in your project folder.

<p align="center">
  <img src="docs/assets/workflow.png" alt="Four stages. Plan splits the goal into tasks. Scientists run on Gemini, Claude Code, any shell command, or Claude Science. Audit rechecks every claim against the raw files. If everything passes, Report writes it up. A problem can go back to the scientists for up to 10 optional revision rounds. If it is still there, the campaign waits for a person." width="100%">
</p>

| I want to | Start here |
| :--- | :--- |
| Check what to install and sign in to | [What you need](#what-you-need) |
| Try it in five minutes, without AI tools | [Quickstart](#quickstart) |
| See a real run, from data to report | [Example](#see-it-work-a-real-example) |
| See which model does what | [Default model routing](#default-model-routing-policy) |
| Know what happens when an audit fails | [Stage 3 QC stop](#stage-3-qc-stop-qc_blocked) |
| Run something that takes days | [Disconnects and reboots](#disconnects-and-reboots) · [Checkpoints](#outputs-and-checkpoint-protection-resume_files) |
| Fix a problem | [Troubleshooting](#troubleshooting) |

## What you need

`lab-orchestrator` coordinates other tools. It does not include them, or access to any AI model. Set everything up on **the computer that will run the campaign**: your own machine, or a server or lab workstation that you reach over SSH. For long runs, pick one that stays on.

### Always required

| Requirement | Why | How to get it |
| :--- | :--- | :--- |
| Linux (recommended), macOS, or Windows | Runs the campaign | |
| Python 3.10 or newer | Runs `lab-orchestrator` | [python.org](https://www.python.org/downloads/) |
| `tmux` (for `submit` on Linux/macOS) | Keeps a detached campaign running after you disconnect. `run` and native Windows `submit` work without it | `sudo apt install tmux` or `brew install tmux` |
| `bash` (or PowerShell / Git Bash on Windows) | Runs string-form `shell` tasks. List-form commands need no shell | Already on Linux/macOS; PowerShell is built into Windows (or install Git for Windows for Git Bash) |
| `git` | Lets `pip` install from GitHub | `sudo apt install git`, `brew install git`, or [git-scm.com](https://git-scm.com/) |

### Supported systems

| System | Status |
| :--- | :--- |
| Linux with `tmux` | Supported, and tested from start to finish |
| macOS (with or without `tmux`) | Should work, but a full campaign is not tested on a Mac yet. Use `submit` with `tmux`, or `run` in the foreground without it |
| Linux containers / SLURM / CI without `tmux` | Supported via `lab-orchestrator run` and `resume --foreground` |
| Windows with WSL2 | Expected to work like Linux (install and sign in to `agy` and `claude` inside WSL), not yet tested end-to-end |
| Native Windows (without WSL2) | Supported for `submit`, `run`, `doctor`, `status`, `resume`, `collect`, and `cancel` using Win32 Job Objects, `GetProcessTimes`, `msvcrt` locking, detached `submit` (`windows-detached`), and PowerShell / Git Bash. Tested by the automated Windows suite; a full AI campaign on Windows is not tested yet |

A computer that goes to sleep pauses the campaign, so turn off automatic sleep for long runs.

### AI tools and accounts

For the full workflow, where Gemini and Claude check each other's work, set up Antigravity CLI **and** Claude Science. Claude Code CLI is an extra option. You need only the ones that your campaign uses.

| Tool | Backend | Account or access you need | Set it up |
| :--- | :--- | :--- | :--- |
| **Antigravity CLI (`agy`)**, for Gemini models | `agy` | A Google account with access to the Gemini models in [Default model routing](#default-model-routing-policy) | [Install and sign in](https://antigravity.google/docs/cli/install). Over SSH, use `agy login --no-browser` |
| **Claude Science** | `external_handoff` | A paid Claude plan that includes it. On Team and Enterprise plans, an Owner may need to turn it on | [Overview](https://claude.com/docs/claude-science-in-claude/overview), then [connect this computer](https://claude.com/docs/claude-science-in-claude/your-own-compute) so that it can read and write your project folder |
| **Claude Code CLI (`claude`)** | `claude_cli` | A paid Claude plan or a Claude Console account | [Install and sign in](https://code.claude.com/docs/en/setup) |

Usage counts against your own accounts and their limits. Plans and requirements change, so check the linked pages.

### Programs that your tasks run

Install any program that your `shell` tasks call, such as IQ-TREE, Foldseek, PyMOL, or R, along with the Python packages your own scripts import. A GPU is needed only if one of those programs needs it. If `nvidia-smi` is present, `status` also shows GPU use.

### Check your setup (`doctor`)

Run `lab-orchestrator doctor` to verify Python, `tmux`, GPU telemetry, `agy` login status, `claude` CLI, and (with `--spec`) all campaign data paths, model routing, cross-model QC independence, and required tools/packages:

```bash
lab-orchestrator doctor
lab-orchestrator doctor --spec campaign.json --install-missing
```

`--install-missing` asks for confirmation (`[y/N]`, or pass `--yes`) before running `pip`, `conda`/`mamba`, `brew`, or passwordless `sudo -n apt-get`, and prints manual commands whenever interactive elevation would be required. `submit` and `run` also run a fast preflight check automatically (disable with `--skip-preflight`).

## Installation

Install from GitHub, on the computer that will run the campaign:

```bash
pip install git+https://github.com/Aninda2020/lab-orchestrator.git
lab-orchestrator --version
```

If `pip` stops with `externally-managed-environment`, use `pipx install` with the same address, or install inside a virtual environment.

To work on the code, install an editable copy:

```bash
git clone https://github.com/Aninda2020/lab-orchestrator.git
cd lab-orchestrator
pip install -e .
```

## Quickstart

This example needs no AI tools or accounts (only `tmux` for `submit` on Linux/macOS, or use `run` on any OS, or `submit` directly on native Windows). It runs one computation, waits for you to audit it, and then writes a report.

1. Save this as `campaign.json`:

   ```json
   {
     "campaign_name": "hello_campaign",
     "project_dir": ".",
     "stages": {
       "02_scientists": [
         {
           "task_id": "compute",
           "backend": "shell",
           "command": "echo '{\"mean\": 2.0}' > {output_file}",
           "output_file": "02_scientists/compute.json"
         }
       ],
       "03_qc": [
         {
           "task_id": "audit",
           "backend": "external_handoff",
           "instructions": "Check {scientists_dir}/compute.json against the raw data.",
           "expected_outputs": ["{qc_dir}/audit_qc.json"]
         }
       ],
       "04_final": [
         {
           "task_id": "report",
           "backend": "shell",
           "command": "echo 'The mean is 2.0.' > {output_file}",
           "output_file": "04_final/report.md"
         }
       ]
     }
   }
   ```

2. Submit it and check progress:

   ```bash
   lab-orchestrator submit campaign.json --job-id hello
   lab-orchestrator status hello
   ```

3. When the status shows `awaiting_external`, the campaign is waiting for its audit. In a real campaign, Claude Science would do this. Here, you are the auditor. Look at the result, then write the verdict and a marker that says you are done:

   ```bash
   cd _orchestration/hello
   cat 02_scientists/compute.json
   echo '{"audited_tasks": ["compute"], "overall_status": "pass", "claims": [{"claim": "The mean is 2.0.", "verdict": "supported"}]}' > 03_qc/audit_qc.json
   echo '{"task_id": "audit", "status": "done"}' > 03_qc/audit_DONE.json
   cd ../..
   ```

4. Within about 30 seconds the audit is picked up and the report is written. Collect the results:

   ```bash
   lab-orchestrator collect hello
   ```

To see the campaign stop instead, submit it again with a new job ID and use `"verdict": "unsupported"` in step 3.

**Next steps.** Save a full example that uses `agy` and Claude Science, and a skill file that teaches Claude Science the workflow:

```bash
lab-orchestrator init-example --out ./example_campaign.json
lab-orchestrator init-skill --out ./lab-orchestrator-skill
```

## See it work: a real example

**Question:** does the antibiotic puromycin change how an enzyme works? The data are 23 published measurements of reaction rate, from treated and untreated enzyme.

<p align="center">
  <img src="docs/assets/puromycin.png" alt="Reaction rate against substrate for treated and untreated enzyme. The treated curve levels off higher. Vmax is 212.7 treated and 160.3 untreated, p = 0.00007. Km is 0.064 and 0.048 ppm with overlapping intervals, p = 0.21." width="100%">
</p>
<p align="center"><sub>Shaded bands and bars are 95% confidence intervals.</sub></p>

**Answer:** puromycin raises the enzyme's top speed (Vmax) by about a third. The change in Km, the substrate level that gives half that speed, is not significant, but there are too few data to say that Km stays the same.

A script fitted the data, Gemini interpreted the fit, and Claude refitted everything in different software (R) to check each claim. **Two of Gemini's details were wrong, so the campaign stopped before the report.** Gemini corrected them, the second audit passed, and only then was the report written. The whole run took about 9 minutes.

<p align="center">
  <img src="docs/assets/revision.png" alt="Round 1: four claims pass and two fail. The replicate SD is 9.97, not 9.98, and 0.06 ppm is below Km too. The campaign is qc_blocked and no report is written. Gemini revises using the feedback. Round 2: all six claims are supported, and the report is written." width="100%">
</p>

Everything is in [`examples/puromycin`](examples/puromycin): the data, the campaign file, both audits, and the [final report](examples/puromycin/results/report.md).

## How it fits together

A **campaign** is one JSON file that lists **tasks** in up to four stages. Each stage starts when the one before it has finished. Scientist and audit tasks can run side by side.

| Stage | Its job | Folder |
| :--- | :--- | :--- |
| 1. Plan | Turn the goal into tasks, inputs, and checks | `01_plan/` |
| 2. Scientists | Do the work: analysis, modelling, and long computations | `02_scientists/` |
| 3. Audit (QC) | Check every claim against the raw files | `03_qc/` |
| 4. Report | Write up only the claims that passed | `04_final/` |

Leave out any stage you do not need. Without an audit stage, though, nothing is checked.

<details>
<summary>Detailed diagram: which tool does which job</summary>

```mermaid
flowchart TD
    U["You: Claude Science, Antigravity, or SSH"] --> P["1. Plan<br/>01_plan"]
    P -->|"submit or run"| O["lab-orchestrator<br/>spec.json, state.json, logs"]
    O --> S1["Gemini<br/>agy"]
    O --> S2["Any command<br/>shell"]
    O --> S3["Claude Science<br/>external_handoff"]
    S1 & S2 & S3 --> W["2. Results<br/>02_scientists"]
    W --> Q1["3. Claude audits Gemini and shell work"]
    W --> Q2["3. Gemini audits Claude work"]
    Q1 & Q2 --> D{"Every claim supported?"}
    D -->|yes| R["4. Report<br/>04_final"]
    D -->|"revise"| O
    D -->|"still a problem"| H["qc_blocked<br/>a person decides"]
    R -->|collect| U

    classDef go fill:#12302A,stroke:#3FD6BB,color:#EDF5F2
    classDef gem fill:#1D2347,stroke:#A6B0FF,color:#EDF5F2
    classDef cla fill:#33260F,stroke:#FFC266,color:#EDF5F2
    classDef base fill:#14211E,stroke:#7C8F88,color:#EDF5F2
    class R,O,S2 go
    class S1,Q2 gem
    class S3,Q1,H cla
    class U,P,W,D base
```

</details>

### Disconnects and reboots

<p align="center">
  <img src="docs/assets/resume.png" alt="Submit starts the campaign in tmux. After you disconnect, tasks keep running. If the computer reboots, progress is on disk. One resume command continues and skips finished tasks. Collect shows the checked results. When it waits, status tells you why: qc_blocked, quota_paused, or awaiting_external." width="100%">
</p>

With `submit`, the campaign runs inside `tmux` on Linux/macOS (or as a detached background process on native Windows using `CREATE_BREAKAWAY_FROM_JOB`, with a warning if the terminal's job policy prevents breakaway), so closing your terminal normally does not stop it. A reboot does. Afterwards, run `lab-orchestrator resume <job_id>`. Finished tasks are skipped, and interrupted ones start again.

With `run`, the campaign lives in your terminal. Closing the terminal stops it cleanly, and `resume` continues it. On Linux/macOS, to keep `run` going without `tmux`, start it with `nohup`; on native Windows, use `submit`.

### Backends

Each task names a backend, which is the tool that runs it:

| Backend | Runs | Retries |
| :--- | :--- | :--- |
| `agy` | One Antigravity CLI prompt | Keeps retrying after rate limits and temporary server errors. Other errors get 2 retries by default (`max_non_transient_retries`). |
| `claude_cli` | One Claude Code CLI prompt | Same as `agy` |
| `shell` | A command run directly (list form), by `bash` (Linux/macOS/Git Bash), or by PowerShell (Windows fallback; optional `"shell": "auto" \| "bash" \| "powershell"`) | Only on exit codes 75 and 124 by default (`retry_exit_codes`), or on any failure with `retry_on_failure: true` |
| `external_handoff` | Work done elsewhere, such as in Claude Science | Waits for a `<task_id>_DONE.json` file, with no time limit |

### Run directory

Each campaign lives in `<project_dir>/_orchestration/<job_id>/`:

```text
spec.json          Campaign specification
state.json         Saved progress: status, process IDs, retries, outputs
logs/              One log per task, plus _orchestrator.log
01_plan/  02_scientists/  03_qc/  04_final/
```

Prompts, commands, and paths can use placeholders such as `{project_dir}`, `{run_dir}`, `{scientists_dir}`, `{qc_dir}`, `{final_dir}`, and `{output_file}`. In a revision round, `{iteration}` is the round number and `{qc_feedback_file}` is the path of the latest QC feedback. In `shell` commands they are quoted for you.

In PowerShell commands on Windows, a placeholder inside `'...'` or `"..."` is inserted with the right escaping, and an unquoted placeholder is quoted together with the rest of its word, so `$out={output_file}`, `--out={output_file}`, `-Path:{output_file}`, `{run_dir}/x.json`, `{run_dir}'/my file'`, `{output_file}.bak`, `{run_dir}/a.txt,{run_dir}/b.txt`, and `{ Copy-Item $_ {output_file} }` all work as written. `${name}` keeps its PowerShell meaning (a braced variable), and placeholders in comments are left as they are. PowerShell commands return the exit code of the last native program, so `retry_exit_codes` works the same way as with `bash`. A program that exits 0 but writes to a redirected error stream (`2> log.txt`, `2>&1`) still counts as success, including in Windows PowerShell 5.1. Output is logged as UTF-8, so symbols such as `Δ` and `μ` are kept.

Three PowerShell rules to know (the first two apply because a placeholder always becomes a quoted string):

- To run a program by a path that starts with a placeholder, put `&` in front: `& {run_dir}/tool.exe x`.
- Placeholders are text, so `{iteration}+1` gives `2+1`. For arithmetic, convert first: `([int]{iteration}) + 1`.
- Do not end a command with a step that uses `-ErrorAction Ignore`. PowerShell keeps no record of its error, so in Windows PowerShell 5.1 its failure can be missed after a program that wrote to a redirected error stream. Use `-ErrorAction SilentlyContinue` instead.

### Campaign settings

| Setting | Default | What it does |
| :--- | :--- | :--- |
| `max_iterations` | `1` | Rounds of Stage 2 revision and re-audit before stopping at `qc_blocked` (1 to 10) |
| `enforce_cross_model_qc` | `true` | Stop if a Gemini or Claude result is audited only by its own family |
| `max_retry_minutes` | none | Pause as `quota_paused` after this many minutes of cumulative rate-limit wait time (excluding task runtime). Can also be set per task |
| `required_tools` | `[]` | Programs that must be on `PATH`, or paths (absolute or relative to `project_dir`) to them, before the campaign starts |
| `pip_packages`, `conda_packages` | `[]` | Packages that `doctor --install-missing` can check and install (including version constraints on `pip_packages`, such as `numpy>=1.26`, without spaces) |
| `raw_data_paths` | `[]` | Input files and folders (absolute or relative to `project_dir`) that must exist |

The task settings `target_app` and `model_family` decide who counts as the author or auditor. See [Keep the auditor independent](#keep-the-auditor-independent-enforced-by-default).

## Default Model Routing Policy

By default, `lab-orchestrator` keeps **Gemini models strictly on `agy`** and **Claude models in Claude Science (`external_handoff`) or `claude_cli`**, blocking `claude-*` models on backend `agy` unless explicitly overridden (`allow_non_gemini_on_agy: true` or `LAB_ORCH_ALLOW_PARTNER_MODELS=1`):

| Stage | Claude Science (Anthropic stack) | `agy` CLI (Gemini stack) | Native Compute (`shell`) |
| :--- | :--- | :--- | :--- |
| **Tier 1 (`01_plan`)** | Active Claude Science model (Opus / Sonnet) | Default: `gemini-4-neon-high` | None |
| **Tier 2 (`02_scientists`)** | `host.delegate` specialists and managed bio-models (`external_handoff`) | Default: `gemini-4-neon-high` (or `gemini-4-carbon-high` for faster batches) | Multi-day HPC pipelines (`IQ-TREE`, `AleRax`, `MCMCTree`, `Foldseek`, `PyMOL`, `Python`, `R`) |
| **Tier 3 (`03_qc`)** | Claude Science Reviewer audits `agy` and `shell` outputs | Default: `gemini-4-neon-xhigh` audits Claude outputs | None |
| **Tier 4 (`04_final`)** | Claude Science (`figure-composer`, `paper-narrative`) | Default: `gemini-4-neon-high` (Iris, PyMOL, `.ipynb`) | None |

## Stage 3 QC stop (`qc_blocked`)

<p align="center">
  <img src="docs/assets/status.png" alt="Terminal output of the status command for the puromycin example. The campaign is qc_blocked with 3 unresolved issues, and the report is still pending." width="100%">
</p>
<p align="center"><sub>Real <code>status</code> output from the <a href="examples/puromycin">example</a>, replayed with its saved AI answers. Some lines and columns are left out.</sub></p>

Stage 4 starts only if every audit passes. Otherwise the campaign stops with status `qc_blocked`, and `lab-orchestrator status <job_id>` lists each problem. Any of these stops it:

- a claim whose verdict is not `supported`
- an audit whose `overall_status` is not `pass`
- a missing, unreadable, or ambiguous audit, or one with no claims
- a Stage 2 task that no audit lists in `audited_tasks`
- a Gemini or Claude result audited only by its own family

This is a finding to act on, not a crash. You have two ways to continue:

1. **Correct and re-audit.** Fix the problem, update the audit file, and run `lab-orchestrator resume <job_id>`.
2. **Accept the result as it stands. Human researchers only.**

   ```bash
   lab-orchestrator resume <job_id> --accept-qc "<reason>"
   ```

> **Only a human researcher may run `--accept-qc`, never a model.** This includes agents, scripts, and scheduled jobs acting for a model. A model that meets `qc_blocked` must report the problems and wait.

The reason and the accepted problems are recorded in `state.json` and shown by `status` and `collect`. New problems stop the campaign again. `lab-orchestrator` cannot tell who typed the command, so this is a rule to follow and not a technical lock.

### Audit format and `audited_tasks`

```json
{
  "audited_tasks": ["compute"],
  "overall_status": "pass",
  "claims": [
    {
      "claim": "The mean is 2.0.",
      "verdict": "supported",
      "evidence_file": "/path/to/raw_table.tsv",
      "evidence_lines": "1-20",
      "notes": "Recomputed from the raw file."
    }
  ]
}
```

- `audited_tasks` lists the exact Stage 2 `task_id` values that the audit covers. Every Stage 2 task must appear in at least one audit.
- `verdict` is `supported`, `needs_rewording`, or `unsupported`.
- `overall_status` is `pass`, `revise`, or `fail`.

`lab-orchestrator` checks that each task is listed. It cannot judge how thorough an audit was, so ask for at least one claim per task.

### Keep the auditor independent (enforced by default)

<p align="center">
  <img src="docs/assets/independence.png" alt="Claude may audit Gemini, and Gemini may audit Claude. Gemini auditing Gemini is stopped, even with a script beside it. A script-only check is allowed." width="100%">
</p>

By default (`"enforce_cross_model_qc": true`), `lab-orchestrator` records each task's `author_family` (`gemini`, `claude`, `shell`, or `external`) and **blocks at `qc_blocked` (`same_model_family_audit`)** if a Stage 2 LLM task (`gemini` or `claude`) is audited only by the same model family in Stage 3. Have Claude audit Gemini's work and Gemini audit Claude's, as in the [default model routing](#default-model-routing-policy) and the example from `init-example`. Set `"enforce_cross_model_qc": false` in `spec.json` only if you intentionally want single-family review.

**How each task's family is decided.** `agy` tasks count as `gemini` (or `claude` for an opted-in `claude-*` model), and `claude_cli` tasks count as `claude`. These two cannot be relabelled. A `shell` task counts as `shell` unless it sets `model_family`. An `external_handoff` task uses `model_family` if set, then its `target_app` (recognizing Claude/Anthropic/Opus/Sonnet/Haiku/Fable as `claude` and Gemini/Antigravity as `gemini`, while any other app name counts as `external`). An `external_handoff` auditor whose family is not already fixed as `claude` or `gemini` may declare its family with `"auditor_family"` in its audit file. Set `"target_app": "Claude Science"` on Claude Science handoffs so the check knows who did the work. Adding a `shell` check beside a same-family LLM auditor does not clear `same_model_family_audit`, whereas deterministic `shell`-only audits remain allowed. Each task's executed family is saved when it runs, so editing `spec.json` cannot relabel an existing audit without re-running it.

### Bounded QC revision loop (`max_iterations`)

By default (`"max_iterations": 1`), any Stage 3 QC issue stops immediately at `qc_blocked`. To allow bounded automated revision before stopping, set `"max_iterations": 2` (up to `10`) in `spec.json`:

1. When Stage 3 blocks on round `k`, `lab-orchestrator` archives `02_scientists/` and `03_qc/` into `rounds/round_0k/` (with any project-folder outputs preserved under `rounds/round_0k/external_outputs/`) and writes `03_qc/qc_feedback_round_0k.json`.
2. Flagged Stage 2 tasks re-run with the QC feedback file path injected into `{qc_feedback_file}` (explicitly noting that well-supported negative or null findings are valid `supported` outcomes).
3. Stage 3 re-audits from scratch. If the exact same blocking issues repeat across consecutive rounds (stagnation) or `max_iterations` is reached, the campaign halts at `qc_blocked` (exit code `3`).

### Quota wait pause (`max_retry_minutes`)

By default, transient rate-limit and quota errors retry with exponential backoff indefinitely. Set `"max_retry_minutes": 60` (at campaign or task level) to pause cleanly with status `quota_paused` (exit code `4`) once continuous retry wait reaches that limit. Resume later with `lab-orchestrator resume <job_id>`.

## Outputs and checkpoint protection (`resume_files`)

A task counts as done only if it finishes without an error **and** its declared outputs exist, are not empty, and are new. This keeps old results from passing as fresh ones:

- **Old outputs inside the run directory** are moved to a `.stale/` folder before the task starts, and put back if it fails. Old audit files are never put back.
- **Existing files elsewhere in the project** stay where they are, but the task fails if it does not update them. If an `agy` or `claude_cli` task prints its answer instead of saving it, the answer replaces the old file and a copy of the old one is kept in `.stale/`.
- **Checkpoints** are kept in place, so that long tools can continue. This applies to declared outputs with `.ckp`, `.ckpt`, or `.checkpoint` in their names (such as `run.ckp.gz`) and to any file listed in `resume_files`:

```json
{
  "task_id": "long_run",
  "backend": "shell",
  "command": "my_tool --state {scientists_dir}/progress.db --out {scientists_dir}/result.tsv",
  "output_files": ["{scientists_dir}/result.tsv", "{scientists_dir}/progress.db"],
  "resume_files": ["{scientists_dir}/progress.db"]
}
```

List only true checkpoints, because nothing checks that they were updated. Declare new outputs inside the run directory where you can: if a task overwrites an existing file elsewhere and then fails, the original is not restored.

## CLI commands

| Command | What it does |
| :--- | :--- |
| `doctor [--spec FILE] [--install-missing] [--yes] [--json]` | Run pre-flight environment and campaign dependency checks, optionally installing missing tools/packages |
| `submit <spec.json> [--job-id ID] [--install-missing] [--yes] [--skip-preflight]` | Pre-check and start a detached `tmux` campaign |
| `run <spec.json> [--job-id ID] [--install-missing] [--yes] [--skip-preflight]` | Pre-check and run a campaign in the foreground without `tmux` |
| `status <job_id> [--json] [--tail N]` | Show progress, round number, process health, system load, and recent log lines |
| `resume <job_id> [--foreground] [--force]` | Continue from the last saved state (including `quota_paused`). `--foreground` runs without `tmux`; `--force` stops a running session first |
| `resume <job_id> --accept-qc "<reason>"` | Continue past a QC stop. **Human researchers only** |
| `collect <job_id> [--json]` | Show QC totals and output paths. Files count as approved only when the campaign is `done` |
| `cancel <job_id>` | Stop the session and its worker processes |
| `list` | List known campaigns |
| `init-example --out FILE [--force]` | Write the example campaign |
| `init-skill --out DIR [--force]` | Write the Claude Science skill file |

`status`, `resume`, `collect`, and `cancel` also accept `--project-dir DIR`. The campaign list is kept in `~/.lab-orchestrator`, or in `$LAB_ORCH_HOME` if that is set.

To get updates during a long run, you can schedule a check in Antigravity chat:

```text
/schedule every 15 minutes run `lab-orchestrator status <job_id>` and send a brief update only when a stage finishes, a task enters waiting_retry/awaiting_external/failed, or the tmux session stops
```

## Troubleshooting

| Problem | What to do |
| :--- | :--- |
| `pip` says `externally-managed-environment` | Use `pipx`, or install inside a virtual environment. |
| `agy` or `claude` `binary not found` | Install that tool on the computer that runs the campaign. See [What you need](#what-you-need). |
| A task fails with `not signed in` | Sign in to that tool on the same computer, then run `lab-orchestrator resume <job_id>`. |
| `tmux is not installed or not on PATH` | Install `tmux`, then submit again. |
| Status is `running` but the session is `STOPPED` | The computer restarted or the session was closed. Run `lab-orchestrator resume <job_id>`. |
| Status is `qc_blocked` | The audit found a problem. Read the list in `status`, then see [Stage 3 QC Stop](#stage-3-qc-stop-qc_blocked). |
| `missing QC audit coverage for Stage 2 task` | Add that `task_id` to `audited_tasks` in an audit that really checked it. |
| `same_model_family_audit` | A Gemini or Claude result was audited only by its own family. Add an auditor from the other family, or set `target_app` on a Claude Science handoff. |
| Status is `quota_paused` | A task reached `max_retry_minutes` of rate-limit retries. Run `lab-orchestrator resume <job_id>` when the service recovers. Tasks that depend on it show `Waiting on quota-paused dependency`. |
| `already running in foreground` | That campaign is still running in another terminal. Use `status`, or `resume --force` to stop it and start again. |
| A task stays in `awaiting_external` | Write the files named in its `_REQUEST.md`. The marker needs `"status": "done"`, the right `task_id`, and outputs that exist. |
| A task stays in `waiting_retry` | It hit a service limit or a temporary error and will retry by itself. `status` shows the reason and the wait. |
| `pre-existing output(s) were not updated` | The task finished without changing a file it declared. Check the command, or list the file in `resume_files` if it is a checkpoint. |
| `Refusing Claude model ... on backend 'agy'` | This is the default [routing policy](#default-model-routing-policy). Use `external_handoff` or `claude_cli` for Claude models. |
| A warning that sensitive variables were not forwarded | Set those keys in the environment of the computer that runs the campaign. Do not put them in `spec.json`. |

The full record of a campaign is in `logs/_orchestrator.log`, and each task has its own log beside it.

## Security notes

- A campaign file can run any command as you. Submit only files that you have read.
- Workers run with your account and can read and write your files, including `state.json`.
- `spec.json` and the logs are plain text. Keep passwords and API keys out of them.

## Contributing

Bug reports and fixes are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to set up and test the code, and [CHANGELOG.md](CHANGELOG.md) for what has changed.

## License

Copyright 2026 lab-orchestrator contributors.

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE).
