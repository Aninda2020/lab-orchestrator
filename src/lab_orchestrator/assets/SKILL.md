---
name: lab-orchestrator
description: "Coordinate detached, zero-timeout, multi-day or multi-week 4-tier scientific multi-agent campaigns across Claude Science, Antigravity/Gemini (`agy`), native HPC compute (`shell`), and managed bio-model handoffs (`external_handoff`) via the `lab-orchestrator` CLI."
---

# Lab Orchestrator Skill (4-Tier Scientific Collaboration)

Use `lab-orchestrator` to launch, monitor, cross-audit, and collect multi-day or multi-week research campaigns in shared project directories without hitting chat cell timeouts or losing compute. It runs on Linux, macOS, and Windows. Run every command on the computer that holds the project.

## Conversational Operation

The researcher interacts only through the conversation. Run every command yourself, and do not ask the researcher to open a terminal, start a script, or edit JSON.

1. Clarify the research question, source data, and acceptance criteria.
2. Write the campaign specification, summarize it in plain language, and state which accounts it will use.
3. Run `lab-orchestrator setup --spec <file>` once per computer to install missing requirements. After the researcher approves the installation, add `--yes`. Then run `doctor --spec` and `submit`.
4. Check `status` when asked or on a schedule. Report changes of state, not every check.
5. Complete `external_handoff` tasks, including the Stage 3 audit, when `awaiting_external` appears.
6. Run `collect` and present the audited results, with any limitations.

Only the researcher can sign in to an account, approve software installation, or decide on `--accept-qc`.

Platform notes:

- **Windows:** `submit` starts a detached background process without `tmux`. If `lab-orchestrator` is not on `PATH`, use `python -m lab_orchestrator` (or `py -m lab_orchestrator`).
- **Python tasks:** use the list form `["{python}", "script.py"]`, because `python3` is not available on every Windows installation.

Every model runs strictly under its own standard policies and tools. Collaboration happens through immutable raw data on disk and atomic JSON/Markdown artifacts under `<project_dir>/_orchestration/<job_id>/`.

## Model Routing Policy (Gemini-in-`agy`, Claude-in-Claude-Science)

By default, `lab-orchestrator` keeps Gemini models on backend `agy` and blocks `claude-*` partner models on `agy` (set `allow_non_gemini_on_agy: true` or `LAB_ORCH_ALLOW_PARTNER_MODELS=1` only if you explicitly want to override). Keep Claude models in Claude Science and Gemini models in `agy`:

| Stage | Claude Science (Anthropic stack) | `agy` CLI (Gemini stack) | Native Compute (`shell`) |
| :--- | :--- | :--- | :--- |
| **Tier 1 (`01_plan`)** | Active Claude Science model (Opus / Sonnet) decomposes task and writes `spec.json` | Optional co-planner: `gemini-4-neon-high` | None |
| **Tier 2 (`02_scientists`)** | `host.delegate` specialists and managed bio-models (`Boltz`, `OpenFold3`, `Chai-1`, `Evo2`, `AlphaFold2`, `ProteinMPNN`) via `external_handoff` | Heavy reasoning / ToolUniverse / AlphaGenome / Foldseek / PyMOL / Iris: `gemini-4-neon-high` (or `gemini-4-neon-xhigh`). Faster parallel batches: `gemini-4-carbon-high` | Multi-day HPC runs (`IQ-TREE`, `AleRax`, `MCMCTree`, `HMMER`, `MAFFT`, `Python`, `R`) |
| **Tier 3 (`03_qc`)** | Claude Science Reviewer (`verification_checks` and `host.findings()`) audits `agy` and `shell` outputs against raw files | `gemini-4-neon-xhigh` independently audits Claude Science outputs against raw files | None |
| **Tier 4 (`04_final`)** | Claude Science (`figure-composer`, `paper-narrative`, prose synthesis) | `gemini-4-neon-high` (Iris, `pypubfigs`, PyMOL, Jupyter `.ipynb`) | None |

## Directory Contract

```text
<project_dir>/_orchestration/<job_id>/
├── spec.json          # Immutable campaign specification
├── state.json         # Atomic checkpoint state (status, PID, heartbeats, retries, outputs)
├── logs/              # Live append-only stdout/stderr per task + _orchestrator.log
├── 01_plan/           # Stage 1: Head Scientist / Router JSON plan
├── 02_scientists/     # Stage 2: Parallel Scientist worker outputs + *_REQUEST.md / *_DONE.json
├── 03_qc/             # Stage 3: Adversarial cross-model QC JSON verdicts + qc_summary.json
└── 04_final/          # Stage 4: QC-verified final reports, notebooks, figures, or slides
```

## 1. Pre-Flight Check & Submit Non-Blocking Campaign

```bash
lab-orchestrator doctor --spec /path/to/campaign_spec.json
lab-orchestrator submit /path/to/campaign_spec.json
# Or run in the foreground without tmux (macOS, containers, SLURM):
lab-orchestrator run /path/to/campaign_spec.json
```

`submit` runs a fast preflight check and returns immediately (<1s) with `job_id` and `run_dir` (and, on Linux and macOS, `tmux attach -t lab_<job_id>`). Pass `--install-missing` to install declared `required_tools`, `pip_packages`, or `conda_packages` safely before launch. `run` and `resume <job_id> --foreground` work without tmux. Use `--skip-preflight` only when you know why a check fails. Never poll in a tight shell loop or sleep in a notebook cell.

## 2. Check Status or Resume

```bash
lab-orchestrator status <job_id>
lab-orchestrator status <job_id> --json
lab-orchestrator resume <job_id>
```

For long-running resumable tools, checkpoint files containing `.ckp`, `.ckpt`, or `.checkpoint` in their filename (e.g. `run.ckp.gz`) and any paths declared in a task's `resume_files` list are automatically preserved across retries and resumes.

## 3. Complete `external_handoff` Tasks

When a task pauses in `awaiting_external`, read `<run_dir>/<stage>/<task_id>_REQUEST.md`, execute the managed bio-model or specialist workflow, write all declared outputs, and atomically write `<run_dir>/<stage>/<task_id>_DONE.json`:

```json
{
  "task_id": "<task_id>",
  "status": "done",
  "completed_at": "2026-12-22T22:00:00Z",
  "output_files": ["/abs/path/to/output.json"],
  "summary": "Brief factual summary grounded in saved files."
}
```

## 4. Stage 3 Cross-Model QC Audit

Recompute every number, control, and claim directly from raw files on disk and write `<run_dir>/03_qc/<task_id>_qc.json`:

```json
{
  "audited_tasks": ["gemini_analysis", "hpc_compute"],
  "overall_status": "pass",
  "claims": [
    {
      "claim": "Primary quantitative claim verified against raw data.",
      "verdict": "supported",
      "evidence_file": "/abs/path/to/raw_table.tsv",
      "evidence_lines": "1-20",
      "notes": "Independently recomputed from raw file."
    }
  ]
}
```

Allowed `verdict` values: `"supported"`, `"needs_rewording"`, `"unsupported"`.

When the Stage 3 QC task runs via `external_handoff`, atomically write `<run_dir>/03_qc/<task_id>_DONE.json` with `"status": "done"` and `"output_files": ["<run_dir>/03_qc/<task_id>_qc.json"]` so the orchestrator aggregates `qc_summary.json` (automatically skipping `*_DONE.json`) and advances to Stage 4 if QC passes.

### Stage 3 QC Stop (`qc_blocked`), Cross-Model Independence & Bounded Revision

- **Cross-model QC independence (`enforce_cross_model_qc: true` default):** A Stage 2 LLM task (`gemini` or `claude`) cannot be approved solely by an auditor from the same model family (`same_model_family_audit`), even if a `shell` check is also present. Deterministic `shell`-only audits remain allowed.
- **Model family:** `agy` tasks count as Gemini and `claude_cli` tasks as Claude, always. Set `"target_app": "Claude Science"` on Claude Science handoffs. An `external_handoff` auditor with an unrecognized `target_app` or non-Claude/Gemini `model_family` counts as `external` and should write `"auditor_family": "claude"` (or `"gemini"`) in its audit JSON.
- **QC Stop (`qc_blocked`, exit code `3`):** If any audited claim has a verdict other than `"supported"`, `overall_status` is not `"pass"`, a Stage 2 task is missing from `audited_tasks`, a same-family audit conflict occurs, a QC JSON file is unreadable, or zero claims are found, the campaign halts before Stage 4. To continue, either correct the analysis/audit and run `lab-orchestrator resume <job_id>`, or ask the researcher to review and run `lab-orchestrator resume <job_id> --accept-qc "<reason>"`. Models must never invoke `--accept-qc` on their own.
- **Opt-in bounded revision loop (`max_iterations`, default `1`, range `1..10`):** When `max_iterations > 1`, blocked rounds are archived to `rounds/round_0k/` with feedback written to `03_qc/qc_feedback_round_0k.json`, flagged Stage 2 tasks re-run (well-supported negative or null findings are valid `"supported"` outcomes), and Stage 3 re-audits. The loop stops early at `qc_blocked` on stagnation or when `max_iterations` is reached.
- **Quota wait pause (`max_retry_minutes`):** Optional cap on continuous retry wait that pauses cleanly in `quota_paused` (exit code `4`), resumable via `lab-orchestrator resume <job_id>`.

## 5. Collect Approved Deliverables

```bash
lab-orchestrator collect <job_id>
lab-orchestrator cancel <job_id>
```
