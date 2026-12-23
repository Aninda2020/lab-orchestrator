# lab-orchestrator

<p align="center">
  <img src="docs/assets/banner.png" alt="lab-orchestrator: plan, run, audit, and report. Audited workflows for computational research, with reboot recovery, cross-model audit, and a fail-safe quality gate." width="100%">
</p>

<p align="center">
  <a href="https://github.com/Aninda2020/lab-orchestrator/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/Aninda2020/lab-orchestrator/ci.yml?branch=main&style=flat-square&label=ci" alt="CI status"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-0B8F7A?style=flat-square" alt="Python 3.10 or newer"></a>
  <a href="#supported-platforms"><img src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-B86E00?style=flat-square" alt="Linux, macOS, and Windows"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-4655D6?style=flat-square" alt="Apache 2.0 license"></a>
</p>

<p align="center">
  <a href="#requirements">Requirements</a> ·
  <a href="#installation">Installation</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#operation-through-claude">Use with Claude</a> ·
  <a href="#worked-example">Example</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#stage-3-qc-stop-qc_blocked">Quality control</a> ·
  <a href="#cli-reference">CLI reference</a> ·
  <a href="#troubleshooting">Troubleshooting</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

`lab-orchestrator` is a command-line workflow manager for long-running computational research. It executes a declarative, four-stage campaign (planning, analysis, audit, and reporting) across AI models and native programs, applies an independent audit against the source data before reporting, and preserves state across disconnections and reboots.

## Key features

| Feature | Description |
| :--- | :--- |
| Staged execution | Planning, analysis, audit, and reporting stages defined in a single JSON file, with task dependencies and parallel execution |
| Independent audit | Gemini output is audited by Claude, and Claude output by Gemini, against the source data |
| Fail-safe quality gate | An unsupported claim, or a missing or unreadable audit, blocks the report stage |
| Bounded revision | Optional automated revision and re-audit, with a maximum of 10 audit rounds |
| Durable state | Atomic checkpoints, detached execution, and resumption without repetition of completed tasks |
| Transparent records | Plain-text specifications, logs, audits, and results stored in the project directory |
| Minimal footprint | Python standard library only, with no third-party runtime dependencies |

<p align="center">
  <img src="docs/assets/workflow.png" alt="Four stages. Plan defines tasks, inputs, and checks. Analysis runs on Gemini, Claude Code, a native program, or Claude Science. Audit verifies claims against the source data. Report synthesizes supported claims. Unsupported claims enter optional revision, up to 10 rounds, and unresolved issues require researcher review." width="100%">
</p>

> **Scope.** `lab-orchestrator` coordinates external tools. `lab-orchestrator setup` installs the command-line tools that it requires. Accounts and AI models are not included. See [Requirements](#requirements).

## Requirements

`lab-orchestrator setup` installs missing components automatically. They must be present on the computer that executes the campaign: a workstation, a server, or a personal computer. Automatic sleep should be disabled for long campaigns, because a suspended computer suspends the campaign.

### Core requirements

| Component | Version | Required for | Source |
| :--- | :--- | :--- | :--- |
| Python | 3.10 or newer (3.10 to 3.13 tested) | All functions | [python.org](https://www.python.org/downloads/) |
| `pip` or `pipx` | Any current release | Installation | Included with most Python distributions |
| `git` | Any current release | Installation from GitHub | [git-scm.com](https://git-scm.com/) |
| `tmux` | Any current release | `submit` on Linux and macOS | `sudo apt install tmux` or `brew install tmux` |
| `bash` | Any current release | String-form `shell` commands on Linux and macOS | Included with the operating system |
| PowerShell or Git Bash | Windows PowerShell 5.1, PowerShell 7, or [Git for Windows](https://git-scm.com/downloads/win) | String-form `shell` commands on Windows | PowerShell 5.1 is included with Windows |
| Free disk space | At least 0.1 GiB (1 GiB or more recommended) | State, logs, and results | Verified by `doctor` |

The package has no third-party Python dependencies.

### Supported platforms

| Platform | Execution modes | Validation status |
| :--- | :--- | :--- |
| Linux | `submit` (`tmux`), `run` | Fully supported. Automated tests and complete AI campaigns |
| Linux containers, SLURM, and CI | `run`, `resume --foreground` | Supported without `tmux` |
| Windows (native) | `submit` (detached process), `run` | Supported. Automated tests only. A complete AI campaign has not yet been validated |
| Windows with WSL2 | As for Linux | Expected to be compatible. Not yet validated |
| macOS | `submit` (`tmux`), `run` | Supported. Automated tests only. A complete AI campaign has not yet been validated |

### AI tools and accounts

Only the tools referenced by a campaign are required. The complete cross-audited workflow uses Antigravity CLI together with Claude Science or Claude Code CLI.

| Tool | Backend | Account | System requirements | Setup |
| :--- | :--- | :--- | :--- | :--- |
| Antigravity CLI (`agy`). The Antigravity desktop application does not include it | `agy` | Google account with access to the [default Gemini models](#default-model-routing-policy). Google Workspace accounts require administrator enablement | See the vendor documentation | [Installation and sign-in](https://antigravity.google/docs/cli/install). Remote sessions: `agy login --no-browser` |
| Claude Science (beta) | `external_handoff` | Claude Pro, Max, Ultra, Team, or Enterprise. Team and Enterprise plans require activation by an Owner | Access to the project directory through [a connected computer](https://claude.com/docs/claude-science-in-claude/your-own-compute) | [Overview](https://claude.com/docs/claude-science-in-claude/overview) |
| Claude Code CLI (`claude`) | `claude_cli` | Claude Pro, Max, Ultra, Team, or Enterprise, or a Claude Console account | macOS 13, Windows 10 1809, Ubuntu 20.04, Debian 10, or Alpine 3.19, or newer. 4 GB of RAM | [Installation and sign-in](https://code.claude.com/docs/en/setup) |

Usage is charged to the respective accounts and is subject to their limits. Vendor requirements were last verified in December 2026 and may change.

### Optional components

| Component | Required when |
| :--- | :--- |
| Scientific software (for example IQ-TREE, Foldseek, PyMOL, or R) | A `shell` task invokes the program |
| Python packages for analysis scripts | A task script imports them. Declare them in `pip_packages` or `conda_packages` |
| NVIDIA GPU and driver | A task program requires a GPU. If `nvidia-smi` is available, `status` reports GPU use |
| Node.js (Windows) | `agy` or `claude` was installed through npm as a JavaScript program |

### Environment verification

```bash
lab-orchestrator doctor
lab-orchestrator doctor --spec campaign.json --install-missing
```

| Scope | Checks |
| :--- | :--- |
| Environment | Python version, state directory, disk space, `tmux`, GPU telemetry, `agy` installation and sign-in, `claude` installation |
| Campaign (`--spec`) | Data paths, model routing, auditor independence, required tools, and Python packages |

- `--install-missing` requests confirmation (`[y/N]`, or `--yes`) before using `pip`, `conda` or `mamba`, `brew`, or passwordless `sudo -n apt-get`. Commands that require interactive elevation are printed for manual execution.
- `submit` and `run` perform a preflight check automatically. `--skip-preflight` disables it.

## Installation

```bash
pip install git+https://github.com/Aninda2020/lab-orchestrator.git
lab-orchestrator setup
agy login
```

| Command | Function |
| :--- | :--- |
| `pip install` | Installs `lab-orchestrator`. No other Python packages are required |
| `lab-orchestrator setup` | Installs all missing requirements after one confirmation: the Antigravity CLI (`agy`), `tmux` on Linux and macOS, and the skill for Claude Code. With `--spec campaign.json`, it also installs the tools and packages declared by that campaign |
| `agy login` | Signs in to the Google account. This step requires the account holder |

| Option of `setup` | Effect |
| :--- | :--- |
| `--yes` | Installs without a confirmation prompt, for unattended use |
| `--with-claude` | Also installs the Claude Code CLI |
| `--no-agy`, `--no-skill` | Omits the respective component |

`agy` and `claude` are installed by the official installers of their vendors, in the folder of the current user and without administrator rights. Installation of `tmux` uses Homebrew, or `apt-get` with passwordless `sudo`. Otherwise, the required command is displayed.

If `agy` is not recognized immediately after installation, open a new terminal or use the full command displayed by `setup`.

If `pip` reports `externally-managed-environment`, use `pipx install` with the same address, or install within a virtual environment.

Development installation:

```bash
git clone https://github.com/Aninda2020/lab-orchestrator.git
cd lab-orchestrator
pip install -e .
```

## Quickstart

This minimal campaign requires no AI tools or accounts. It performs one computation, waits for an audit, and writes a report. On Linux and macOS, `submit` requires `tmux`. `run` is the foreground alternative on all platforms.

1. Save the following specification as `campaign.json`:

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
           "instructions": "Verify {scientists_dir}/compute.json against the source data.",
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

2. Submit the campaign and inspect its progress:

   ```bash
   lab-orchestrator submit campaign.json --job-id hello
   lab-orchestrator status hello
   ```

3. At status `awaiting_external`, record the audit verdict and the completion marker. In a production campaign, Claude Science performs this step.

   ```bash
   cd _orchestration/hello
   cat 02_scientists/compute.json
   echo '{"audited_tasks": ["compute"], "overall_status": "pass", "claims": [{"claim": "The mean is 2.0.", "verdict": "supported"}]}' > 03_qc/audit_qc.json
   echo '{"task_id": "audit", "status": "done"}' > 03_qc/audit_DONE.json
   cd ../..
   ```

4. Collect the results. The audit is detected within approximately 30 seconds, after which the report is written.

   ```bash
   lab-orchestrator collect hello
   ```

To observe the quality gate, submit the campaign under a new job ID and set `"verdict": "unsupported"` in step 3.

Templates for a complete campaign and for the Claude Science skill:

```bash
lab-orchestrator init-example --out ./example_campaign.json
lab-orchestrator init-skill --out ./lab-orchestrator-skill
```

## Operation through Claude

After installation, campaigns can be operated entirely in conversation. Claude writes the specification, runs the commands, monitors progress, performs the assigned audit, and presents the results.

| Interface | Campaign runs on | Connection |
| :--- | :--- | :--- |
| Claude desktop app, **Code** tab | The same computer (Windows, macOS, or Linux) | [**Local** environment](https://code.claude.com/docs/en/desktop-quickstart) with the project folder selected |
| Claude Code CLI | The same computer | `claude`, started in the project directory |
| Claude on the web or mobile | A remote Linux computer or Apple silicon Mac | [SSH or remote control](https://claude.com/docs/claude-science-in-claude/your-own-compute) |

The skill for Claude Code is installed by `lab-orchestrator setup`.

Example request:

```text
Use lab-orchestrator to test whether treatment changes Vmax or Km in data/kinetics.csv. Analyze with Gemini, audit the claims independently, and report the results.
```

Account sign-in, software installation approval, and acceptance of QC issues (`--accept-qc`) remain with the researcher. Depending on the permission mode, Claude may request approval before running a command.

## Worked example

**Research question.** Does puromycin treatment alter the Michaelis–Menten parameters of galactosyltransferase?

**Data.** Reaction velocity (counts per minute per minute, counts/min/min) was measured at six substrate concentrations (0.02 to 1.10 ppm) in puromycin-treated (n = 12) and untreated (n = 11) enzyme. The measurements were reported by Treloar (1974) and are distributed with R as the `Puromycin` dataset.

**Statistical analysis.** The Michaelis–Menten model was fitted by nonlinear least squares, with separate maximal velocity (<i>V</i><sub>max</sub>) and Michaelis constant (<i>K</i><sub>m</sub>) for each group and a common residual variance. Parameters were compared between groups by extra sum-of-squares F tests.

<p align="center">
  <img src="docs/assets/puromycin.png" alt="Reaction velocity against substrate concentration for puromycin-treated and untreated enzyme, with Michaelis-Menten fits. Vmax is 212.7 treated and 160.3 untreated counts/min/min, p = 7.1e-5. Km is 0.064 and 0.048 ppm, p = 0.21." width="100%">
</p>
<p align="center"><sub>Points: individual measurements. Curves: fitted model with pointwise 95% confidence bands. Error bars: 95% profile-likelihood confidence intervals.</sub></p>

| Parameter | Puromycin-treated | Untreated | Difference | F(1, 19) | <i>p</i> |
| :--- | :--- | :--- | :--- | :--- | :--- |
| <i>V</i><sub>max</sub> (counts/min/min) | 212.7 ± 6.6 | 160.3 ± 6.9 | +52.4 ± 9.6 (95% CI 31.3 to 73.1) | 25.52 | 7.1 × 10<sup>−5</sup> |
| <i>K</i><sub>m</sub> (ppm) | 0.064 ± 0.008 | 0.048 ± 0.008 | +0.016 ± 0.011 (95% CI −0.010 to 0.042) | 1.72 | 0.21 |

Values are estimates ± standard error.

**Interpretation.**

- <i>V</i><sub>max</sub> was 32.7% higher in puromycin-treated enzyme.
- No statistically significant difference in <i>K</i><sub>m</sub> was detected. The confidence interval includes both a decrease and a substantial increase, so equivalence cannot be concluded.
- A higher <i>V</i><sub>max</sub> may reflect a greater catalytic rate constant or a greater concentration of active enzyme. These data do not distinguish between the two.
- The dataset does not identify independent enzyme preparations, so variability between preparations cannot be assessed.

**Campaign record.**

| Step | Performed by | Outcome |
| :--- | :--- | :--- |
| Parameter estimation | Python script (`shell`) | <i>V</i><sub>max</sub> and <i>K</i><sub>m</sub> with standard errors and F tests |
| Interpretation | Gemini (`agy`) | Five quantitative claims |
| Audit, round 1 | Claude, by independent refit in R | Two of six audited claims required rewording. Reporting was blocked |
| Revision and audit, round 2 | Gemini, then Claude | Six of six claims supported |
| Report | Gemini (`agy`) | Generated after approval. Total duration: approximately 9 minutes |

<p align="center">
  <img src="docs/assets/revision.png" alt="Round 1: four claims supported and two requiring correction. The replicate standard deviation is 9.97, not 9.98, and 0.06 ppm is also below the Km of treated enzyme. The campaign is qc_blocked and the report is withheld. Round 2: six of six claims supported, and the report is generated." width="100%">
</p>

The data, campaign specification, audits, and [final report](examples/puromycin/results/report.md) are available in [`examples/puromycin`](examples/puromycin).

## Architecture

A **campaign** is a JSON specification containing **tasks** in up to four sequential stages. Tasks within the analysis and audit stages may run in parallel.

| Stage | Function | Directory |
| :--- | :--- | :--- |
| 1. Plan | Decomposition of the objective into tasks, inputs, and checks | `01_plan/` |
| 2. Analysis | Data analysis, modeling, and long computations | `02_scientists/` |
| 3. Audit (QC) | Verification of claims against the source data | `03_qc/` |
| 4. Report | Synthesis of supported claims | `04_final/` |

Each stage is optional. Omission of the audit stage disables verification.

<details>
<summary>Component diagram</summary>

```mermaid
flowchart TD
    U["User: Claude Science, Antigravity, or SSH"] --> P["1. Plan<br/>01_plan"]
    P -->|"submit or run"| O["lab-orchestrator<br/>spec.json, state.json, logs"]
    O --> S1["Gemini<br/>agy"]
    O --> S2["Native program<br/>shell"]
    O --> S3["Claude Science<br/>external_handoff"]
    S1 & S2 & S3 --> W["2. Results<br/>02_scientists"]
    W --> Q1["3. Claude audits Gemini and shell output"]
    W --> Q2["3. Gemini audits Claude output"]
    Q1 & Q2 --> D{"All claims supported?"}
    D -->|yes| R["4. Report<br/>04_final"]
    D -->|"revise"| O
    D -->|"unresolved"| H["qc_blocked<br/>researcher review"]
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

### Backends

| Backend | Executes | Retry behavior |
| :--- | :--- | :--- |
| `agy` | One Antigravity CLI prompt | Unlimited for rate limits and transient server errors. Two retries for other errors by default (`max_non_transient_retries`) |
| `claude_cli` | One Claude Code CLI prompt | Same as `agy` |
| `shell` | A command: list form directly, string form through `bash` or PowerShell (`"shell": "auto" \| "bash" \| "powershell"` on Windows) | Exit codes 75 and 124 by default (`retry_exit_codes`), or any failure with `retry_on_failure: true` |
| `external_handoff` | Work performed externally, for example in Claude Science | Waits for `<task_id>_DONE.json` without a time limit |

### Run directory

Location: `<project_dir>/_orchestration/<job_id>/`

```text
spec.json          Campaign specification
state.json         Checkpoint: status, process IDs, retries, outputs
logs/              One log per task, plus _orchestrator.log
01_plan/  02_scientists/  03_qc/  04_final/
```

### Disconnections and reboots

<p align="center">
  <img src="docs/assets/resume.png" alt="Submit starts a detached campaign. Tasks continue after disconnection. After a reboot, one resume command continues from disk and skips completed tasks. Collect returns the audited results. Status reports the reason for any pause: qc_blocked, quota_paused, or awaiting_external." width="100%">
</p>

| Event | `submit` (detached) | `run` (foreground) |
| :--- | :--- | :--- |
| Terminal closed | Continues, in `tmux` on Linux and macOS or as a detached process on Windows | Stops cleanly |
| Computer rebooted | Stops | Stops |
| Recovery | `lab-orchestrator resume <job_id>` | `lab-orchestrator resume <job_id>` |

- On resumption, completed tasks are skipped and interrupted tasks restart.
- On Windows, some terminals terminate all child processes on closure. `submit` displays a warning when this restriction applies.
- On Linux and macOS, `nohup` keeps `run` active without `tmux`.

### Campaign settings

| Setting | Default | Description |
| :--- | :--- | :--- |
| `max_iterations` | `1` | Maximum audit rounds, including the first (1 to 10) |
| `enforce_cross_model_qc` | `true` | Blocks Gemini or Claude output audited only by the same model family |
| `max_retry_minutes` | None | Cumulative rate-limit wait before `quota_paused`. Also available per task |
| `max_parallel_scientists` | `4` | Concurrent Stage 2 tasks |
| `max_parallel_qc` | `2` | Concurrent Stage 3 tasks |
| `external_poll_seconds` | `30` | Polling interval for `external_handoff` completion markers |
| `backoff_schedule` | `[30, 60, 300, 900, 1800]` | Retry delays in seconds |
| `raw_data_paths` | `[]` | Input files and directories that must exist (absolute, or relative to `project_dir`) |
| `required_tools` | `[]` | Programs that must be available on `PATH` or at the given path |
| `pip_packages`, `conda_packages` | `[]` | Packages verified by `doctor` and installed by `--install-missing`. `pip_packages` accepts version constraints without spaces, such as `numpy>=1.26` |

### Placeholders

Prompts, commands, and paths accept the following placeholders. Values in `shell` commands are quoted automatically.

| Category | Placeholders |
| :--- | :--- |
| Directories | `{project_dir}`, `{run_dir}`, `{stage_dir}`, `{plan_dir}`, `{scientists_dir}`, `{qc_dir}`, `{final_dir}`, `{logs_dir}` |
| Files | `{output_file}`, `{raw_files}`, `{qc_feedback_file}` (most recent QC feedback) |
| Programs | `{python}` (Python interpreter that runs `lab-orchestrator`, and the installation target of `pip_packages`) |
| Identifiers | `{job_id}`, `{campaign_name}`, `{stage}`, `{task_id}`, `{iteration}` (revision round) |

Python scripts should be started with `{python}`, for example `["{python}", "analysis.py"]`, because the command name `python3` is not available on every Windows installation.

<details>
<summary>PowerShell commands on Windows</summary>

| Topic | Behavior |
| :--- | :--- |
| Quoting | Placeholders within `'...'` or `"..."` are escaped. Unquoted placeholders are quoted together with the rest of the word |
| Supported forms | `$out={output_file}`, `--out={output_file}`, `-Path:{output_file}`, `{run_dir}/x.json`, `{run_dir}'/my file'`, `{output_file}.bak`, `{run_dir}/a.txt,{run_dir}/b.txt`, `{ Copy-Item $_ {output_file} }` |
| Unchanged text | `${name}` (PowerShell variable) and placeholders in comments |
| Exit code | Exit code of the last native program, compatible with `retry_exit_codes` |
| Redirected errors | Exit code 0 with `2> log.txt` or `2>&1` is treated as success, including in Windows PowerShell 5.1 |
| Encoding | Output is recorded as UTF-8, which preserves symbols such as `Δ` and `μ` |

Restrictions:

- **Program paths** that begin with a placeholder require the call operator: `& {run_dir}/tool.exe x`.
- **Arithmetic** requires conversion, because placeholders are strings: `([int]{iteration}) + 1`.
- **`-ErrorAction Ignore`** should not be used in the final step of a command. In Windows PowerShell 5.1, the failure may remain undetected after a program that wrote to a redirected error stream. Use `-ErrorAction SilentlyContinue`.

</details>

## Default model routing policy

Gemini models run exclusively on `agy`. Claude models run in Claude Science (`external_handoff`) or on `claude_cli`. `claude-*` models on `agy` are refused unless explicitly permitted (`allow_non_gemini_on_agy: true` or `LAB_ORCH_ALLOW_PARTNER_MODELS=1`).

| Stage | Claude Science (Anthropic stack) | `agy` CLI (Gemini stack) | Native Compute (`shell`) |
| :--- | :--- | :--- | :--- |
| **Tier 1 (`01_plan`)** | Active Claude Science model (Opus / Sonnet) | Default: `gemini-4-neon-high` | None |
| **Tier 2 (`02_scientists`)** | `host.delegate` specialists and managed bio-models (`external_handoff`) | Default: `gemini-4-neon-high` (or `gemini-4-carbon-high` for faster batches) | Multi-day HPC pipelines (`IQ-TREE`, `AleRax`, `MCMCTree`, `Foldseek`, `PyMOL`, `Python`, `R`) |
| **Tier 3 (`03_qc`)** | Claude Science Reviewer audits `agy` and `shell` outputs | Default: `gemini-4-neon-xhigh` audits Claude outputs | None |
| **Tier 4 (`04_final`)** | Claude Science (`figure-composer`, `paper-narrative`) | Default: `gemini-4-neon-high` (Iris, PyMOL, `.ipynb`) | None |

## Stage 3 QC stop (`qc_blocked`)

<p align="center">
  <img src="docs/assets/status.png" alt="Terminal output of the status command for the puromycin example. The campaign is qc_blocked with 3 unresolved issues, and the report is pending." width="100%">
</p>
<p align="center"><sub><code>status</code> output from the <a href="examples/puromycin">worked example</a>, replayed with its saved AI responses. Some lines and columns are omitted.</sub></p>

Stage 4 starts only after every audit passes. The following conditions block the campaign:

- A claim with a verdict other than `supported`
- An audit with an `overall_status` other than `pass`
- A missing, unreadable, ambiguous, or empty audit
- A Stage 2 task absent from `audited_tasks` in every audit
- Gemini or Claude output audited only by the same model family

`lab-orchestrator status <job_id>` lists each issue. Two resolutions are available:

| Resolution | Procedure | Authorized user |
| :--- | :--- | :--- |
| Correction and re-audit | Correct the issue, update the audit file, and run `lab-orchestrator resume <job_id>` | Any |
| Documented acceptance | `lab-orchestrator resume <job_id> --accept-qc "<reason>"` | Human researchers only |

> **Only a human researcher may run `--accept-qc`, never a model.** This restriction includes agents, scripts, and scheduled jobs acting on behalf of a model. A model that encounters `qc_blocked` must report the issues and wait.

The reason and the accepted issues are recorded in `state.json` and displayed by `status` and `collect`. New issues block the campaign again. This restriction is a usage policy and is not technically enforced, because the command cannot identify its operator.

### Audit format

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
      "notes": "Recomputed from the source data."
    }
  ]
}
```

| Field | Values |
| :--- | :--- |
| `audited_tasks` | Exact Stage 2 `task_id` values covered by the audit. Every Stage 2 task must appear in at least one audit |
| `verdict` | `supported`, `needs_rewording`, or `unsupported` |
| `overall_status` | `pass`, `revise`, or `fail` |

Coverage is verified automatically. The depth of an audit is not, so audit instructions should require at least one claim per task.

### Auditor independence

<p align="center">
  <img src="docs/assets/independence.png" alt="Claude may audit Gemini, and Gemini may audit Claude. Gemini auditing Gemini is blocked, even with an accompanying script. A script-only check is permitted." width="100%">
</p>

With `"enforce_cross_model_qc": true` (default), a Gemini or Claude task audited only by the same model family is blocked as `same_model_family_audit`. Set the value to `false` only when single-family review is intended.

| Backend | Recorded family |
| :--- | :--- |
| `agy` | `gemini`, or `claude` for an explicitly permitted `claude-*` model. Cannot be relabelled |
| `claude_cli` | `claude`. Cannot be relabelled |
| `shell` | `shell`, unless `model_family` is set |
| `external_handoff` | `model_family` if set, otherwise derived from `target_app`. Unrecognized applications are recorded as `external` |

- Claude Science handoffs should specify `"target_app": "Claude Science"`.
- An `external_handoff` auditor without a fixed family may declare `"auditor_family"` in its audit file.
- A `shell` check alongside a same-family auditor does not satisfy the requirement. Deterministic audits performed only by `shell` tasks are permitted.
- The family is recorded at execution. Later changes to `spec.json` do not relabel an existing audit.

### Revision loop (`max_iterations`)

With `max_iterations` set to 2 or more (maximum 10), a blocked audit triggers automated revision:

1. **Archive.** `02_scientists/` and `03_qc/` are copied to `rounds/round_0k/`, and feedback is written to `03_qc/qc_feedback_round_0k.json`.
2. **Revision.** Flagged Stage 2 tasks run again with `{qc_feedback_file}`. Supported negative and null results are valid outcomes.
3. **Re-audit.** Stage 3 runs again in full. Repetition of identical issues, or exhaustion of `max_iterations`, results in `qc_blocked`.

### Quota pause (`max_retry_minutes`)

Rate-limit and quota errors are retried indefinitely by default. With `max_retry_minutes` set, for example to `60`, the campaign pauses as `quota_paused` when the cumulative wait reaches the limit. `lab-orchestrator resume <job_id>` continues the campaign.

## Output and checkpoint protection (`resume_files`)

A task is complete only if it exits successfully **and** its declared outputs exist, are non-empty, and are newly written.

| Existing file | Handling |
| :--- | :--- |
| Output within the run directory | Moved to `.stale/` before execution and restored on failure. Previous audit files are never restored |
| Output elsewhere in the project | Retained in place. The task fails if the file is not updated. If an `agy` or `claude_cli` task returns its output as text, the text replaces the file and a copy is kept in `.stale/` |
| Checkpoint (`.ckp`, `.ckpt`, or `.checkpoint` in the name, or listed in `resume_files`) | Retained in place for continuation |

```json
{
  "task_id": "long_run",
  "backend": "shell",
  "command": "my_tool --state {scientists_dir}/progress.db --out {scientists_dir}/result.tsv",
  "output_files": ["{scientists_dir}/result.tsv", "{scientists_dir}/progress.db"],
  "resume_files": ["{scientists_dir}/progress.db"]
}
```

- `resume_files` should list genuine checkpoints only, because updates to these files are not verified.
- New outputs should be declared within the run directory. A file overwritten elsewhere by a failed task is not restored.

## CLI reference

| Command | Description |
| :--- | :--- |
| `setup [--spec FILE] [--with-claude] [--no-agy] [--no-skill] [--yes]` | Install all missing requirements |
| `doctor [--spec FILE] [--install-missing] [--yes] [--json]` | Verify the environment and campaign dependencies |
| `submit <spec.json> [--job-id ID] [--install-missing] [--yes] [--skip-preflight]` | Start a detached campaign |
| `run <spec.json> [--job-id ID] [--install-missing] [--yes] [--skip-preflight]` | Run a campaign in the foreground |
| `status <job_id> [--json] [--tail N]` | Display progress, process health, system load, and recent log entries |
| `resume <job_id> [--foreground] [--force]` | Continue from the last checkpoint. `--force` stops an active session first |
| `resume <job_id> --accept-qc "<reason>"` | Continue after documented acceptance of QC issues. **Human researchers only** |
| `collect <job_id> [--json]` | Display QC totals and output paths. Outputs are approved only at status `done` |
| `cancel <job_id>` | Stop the campaign and its worker processes |
| `list` | List registered campaigns |
| `init-example --out FILE [--force]` | Write the example campaign |
| `init-skill --out DIR [--force]` | Write the Claude Science skill |

`status`, `resume`, `collect`, and `cancel` also accept `--project-dir DIR`. The campaign index is stored in `~/.lab-orchestrator`, or in `$LAB_ORCH_HOME` if set.

Exit codes of `run` and `resume --foreground`:

| Code | Campaign status |
| :--- | :--- |
| `0` | `done` |
| `1` | `failed`, or an invalid specification or failed preflight check |
| `3` | `qc_blocked` |
| `4` | `quota_paused` |
| `130` | `cancelled` or interrupted |

Scheduled monitoring from Antigravity chat:

```text
/schedule every 15 minutes run `lab-orchestrator status <job_id>` and send a brief update only when a stage finishes, a task enters waiting_retry/awaiting_external/failed, or the session stops
```

## Troubleshooting

| Message or status | Resolution |
| :--- | :--- |
| `externally-managed-environment` | Install with `pipx` or within a virtual environment |
| `agy` or `claude` not found | Run `lab-orchestrator setup` on the computer that executes the campaign. The desktop applications do not include these command-line tools. See [AI tools and accounts](#ai-tools-and-accounts) |
| `not signed in` | Sign in on the same computer, then run `lab-orchestrator resume <job_id>` |
| `tmux` `is not installed or not on PATH` | Run `lab-orchestrator setup`, or use `run` |
| `running` with session `STOPPED` | The session ended or the computer restarted. Run `lab-orchestrator resume <job_id>` |
| `state.json is locked` (Windows) | Another program holds the file. The campaign waits up to 5 minutes. Close the program, and run `resume` if the campaign has stopped |
| `qc_blocked` | Review the issues listed by `status`. See [Stage 3 QC stop](#stage-3-qc-stop-qc_blocked) |
| `missing QC audit coverage for Stage 2 task` | Add the `task_id` to `audited_tasks` in an audit that verified the task |
| `same_model_family_audit` | Add an auditor from the other model family, or set `target_app` on a Claude Science handoff |
| `quota_paused` | Run `lab-orchestrator resume <job_id>` after the service recovers |
| `Campaign ... is already running` | The campaign is active in another session. Use `status`, or `resume --force` to restart it |
| `awaiting_external` | Provide the files named in `_REQUEST.md`. The marker requires `"status": "done"`, the correct `task_id`, and existing outputs |
| `waiting_retry` | A service limit or transient error occurred. The task retries automatically |
| `pre-existing output(s) were not updated` | The task did not modify a declared file. Correct the command, or list a genuine checkpoint in `resume_files` |
| `Refusing Claude model ... on backend 'agy'` | Use `external_handoff` or `claude_cli`. See [Default model routing policy](#default-model-routing-policy) |
| Sensitive variables not forwarded | Define the keys in the environment of the executing computer, not in `spec.json` |

Campaign events are recorded in `logs/_orchestrator.log`, and task output in one log per task.

## Security considerations

- Campaign specifications execute arbitrary commands with the privileges of the current user. Review every specification before submission.
- Worker processes can read and modify all files accessible to the current user, including `state.json`.
- Specifications and logs are stored as plain text and must not contain passwords or API keys.

## Contributing

Bug reports and contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for development guidelines and [CHANGELOG.md](CHANGELOG.md) for the release history.

## License

Copyright 2026 lab-orchestrator contributors. Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE).
